/**
 * A person's documents, from Paperless-ngx's full-text index:
 * paperless_search finds them by their text, scans included, and
 * paperless_document reads one. Read-only.
 *
 * Each agent uses its person's own API token, picked by agent id, never by
 * anything the model says, so Paperless's permissions apply; no token file, no
 * tool. The tokens are handed over by scripts/paperless-bootstrap.py and read
 * at call time, from a directory outside every workspace. A document's text is
 * whatever was scanned or mailed in: it reaches the model inside OpenClaw's
 * untrusted-content envelope.
 *
 * Every parameter is a plain string: Gemini rejects some JSON-Schema keywords.
 */

import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";

// The envelope OpenClaw wraps web results in, from its plugin SDK, resolved from
// the image's package: a bare import finds no `openclaw` from this directory.
const openclaw = createRequire("/app/package.json");
const ENVELOPE_MODULE = "openclaw/plugin-sdk/security-runtime";
// The REST API version these calls and fields were written against: a release
// that drops it answers 406 rather than a shape the tools misread.
const ACCEPT = "application/json; version=10";
const REQUEST_MS = 30_000;
const MAX_FOUND = 8;
const MAX_EXCERPT_CHARS = 300;
const MAX_TEXT_CHARS = 20_000;
const SEARCH_FIELDS = "id,title,created,correspondent,document_type,tags,__search_hit__";
const ENTITIES = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " };

function tokenFileFor(config, agentId) {
  if (!config?.tokenDir || !agentId || !(config.agents ?? []).includes(agentId)) return null;
  const file = path.join(config.tokenDir, agentId);
  return existsSync(file) ? file : null;
}

function textResult(text, details = {}) {
  return { content: [{ type: "text", text }], details };
}

async function wrapUntrusted(text, subject) {
  const { wrapExternalContent } = await import(openclaw.resolve(ENVELOPE_MODULE));
  return wrapExternalContent(text, { source: "unknown", subject });
}

/**
 * Paperless's search highlight, as plain text on one line. Tantivy escapes the text and adds
 * only <b> marks, so those are the only tags to drop; the result goes to the model, never to HTML.
 */
export function plainExcerpt(highlights) {
  const text = String(highlights ?? "")
    .replace(/<\/?b>/g, "")
    .replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (entity, name) => {
      if (name[0] !== "#") return ENTITIES[name.toLowerCase()] ?? entity;
      const code = name[1].toLowerCase() === "x" ? parseInt(name.slice(2), 16) : Number(name.slice(1));
      return Number.isFinite(code) && code <= 0x10ffff ? String.fromCodePoint(code) : entity;
    })
    .replace(/\s+/g, " ")
    .trim();
  return text.length > MAX_EXCERPT_CHARS ? `${text.slice(0, MAX_EXCERPT_CHARS)}…` : text;
}

class Paperless {
  constructor(baseUrl, token) {
    this.baseUrl = String(baseUrl).replace(/\/$/, "");
    this.token = token;
  }

  static async open(config, tokenFile) {
    return new Paperless(config.baseUrl, (await readFile(tokenFile, "utf8")).trim());
  }

  async get(pathname, query = {}) {
    const url = new URL(`${this.baseUrl}/api${pathname}`);
    for (const [name, value] of Object.entries(query)) url.searchParams.set(name, String(value));
    const response = await fetch(url, {
      headers: { authorization: `Token ${this.token}`, accept: ACCEPT },
      signal: AbortSignal.timeout(REQUEST_MS),
    });
    if (response.status === 401) throw new Error("Paperless refused the person's token; it may have been regenerated.");
    if (response.status === 403) {
      const message = "The person may not view documents in Paperless: an administrator grants it in its settings.";
      throw Object.assign(new Error(message), { status: 403 });
    }
    if (response.status === 404) return null;
    if (!response.ok) throw new Error(`Paperless answered ${response.status} for ${pathname}.`);
    return response.json();
  }

  /** id -> name for the tags, correspondents or document types listed. */
  async names(kind, ids) {
    const wanted = [...new Set(ids.filter((id) => id != null))];
    if (wanted.length === 0) return new Map();
    let page;
    try {
      page = await this.get(`/${kind}/`, { id__in: wanted.join(","), page_size: wanted.length });
    } catch (error) {
      // Viewing tags, correspondents and types is a permission of its own: a
      // person granted only documents still gets their search, without names.
      if (error.status === 403) return new Map();
      throw error;
    }
    return new Map((page?.results ?? []).map((item) => [item.id, item.name]));
  }
}

function documentLink(config, id) {
  return config.webUrl ? `${String(config.webUrl).replace(/\/$/, "")}/documents/${id}/details` : "";
}

function searchTool({ config, tokenFile }) {
  return {
    name: "paperless_search",
    label: "Paperless: search documents",
    description:
      "Search the household's archived documents (invoices, contracts, payslips, letters, scans) by the words " +
      'in them, not only their names: "facture EDF", "attestation assurance habitation". Whole words; a phrase ' +
      'in double quotes; created:2024 or tag:Santé narrow it. Gives for the ' +
      `${MAX_FOUND} best matches their title, date, tags, an excerpt around the words and a link. ` +
      "paperless_document reads one in full.",
    parameters: {
      type: "object",
      properties: {
        query: { type: "string", description: "Words that appear in the document, in its language." },
      },
      required: ["query"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const query = String(params?.query ?? "").trim();
      if (!query) throw new Error('Give words the document contains: "facture EDF", "bulletin de salaire mars".');
      const paperless = await Paperless.open(config, tokenFile);
      const page = await paperless.get("/documents/", { query, page_size: MAX_FOUND, fields: SEARCH_FIELDS });
      const found = page?.results ?? [];
      if (found.length === 0) return textResult(`No document contains "${query}". Say so in one line.`, { count: 0 });
      const [tags, correspondents, types] = await Promise.all([
        paperless.names("tags", found.flatMap((doc) => doc.tags ?? [])),
        paperless.names("correspondents", found.map((doc) => doc.correspondent)),
        paperless.names("document_types", found.map((doc) => doc.document_type)),
      ]);
      const lines = found.map((doc, index) => {
        const tagNames = (doc.tags ?? []).map((id) => tags.get(id)).filter(Boolean);
        const facts = [
          `"${doc.title}" (document ${doc.id})`,
          doc.created,
          correspondents.get(doc.correspondent),
          types.get(doc.document_type),
          tagNames.length ? `tags: ${tagNames.join(", ")}` : "",
          documentLink(config, doc.id),
        ].filter(Boolean);
        const excerpt = plainExcerpt(doc.__search_hit__?.highlights);
        return `${index + 1}. ${facts.join(" - ")}${excerpt ? `\n   ${excerpt}` : ""}`;
      });
      const more = page.count > found.length ? ` of ${page.count}` : "";
      return textResult(
        `The ${found.length}${more} documents that best match "${query}", best first:\n` +
          (await wrapUntrusted(lines.join("\n"), "Paperless documents")),
        { count: page.count ?? found.length },
      );
    },
  };
}

function documentTool({ config, tokenFile }) {
  return {
    name: "paperless_document",
    label: "Paperless: read a document",
    description:
      "The text of one archived document, by the number paperless_search gave, to answer from it (an amount, a " +
      "date, a contract number) rather than only point at it.",
    parameters: {
      type: "object",
      properties: {
        document: { type: "string", description: "The document's number, from paperless_search." },
      },
      required: ["document"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const id = String(params?.document ?? "").trim();
      if (!/^\d+$/.test(id)) throw new Error(`"${id}" is not a document number: use the one paperless_search gave.`);
      const paperless = await Paperless.open(config, tokenFile);
      const doc = await paperless.get(`/documents/${id}/`, { fields: "id,title,created,page_count,content" });
      if (!doc) return textResult(`There is no document ${id} the person may read.`, { found: false });
      const text = String(doc.content ?? "").trim();
      const cut = text.length > MAX_TEXT_CHARS;
      const pages = doc.page_count ? `, ${doc.page_count} pages` : "";
      const link = documentLink(config, doc.id);
      const heading = `Document ${doc.id}${pages}${link ? ` - ${link}` : ""}`;
      // The title is anyone's too, the imported file's name by default: inside the envelope.
      const title = `"${doc.title}" (document ${doc.id}), ${doc.created}`;
      const subject = `Paperless document ${doc.id}`;
      if (!text) {
        return textResult(
          `${heading}\nPaperless found no text in it: give the person the link.\n` +
            (await wrapUntrusted(title, subject)),
        );
      }
      return textResult(
        `${heading}${cut ? `\nOnly its first ${MAX_TEXT_CHARS} characters, of ${text.length}:` : ""}\n` +
          (await wrapUntrusted(`${title}\n${text.slice(0, MAX_TEXT_CHARS)}`, subject)),
        { found: true, cut },
      );
    },
  };
}

const TOOLS = { paperless_search: searchTool, paperless_document: documentTool };

export default {
  id: "paperless",
  name: "Paperless",
  description: "Search and read the household's archived documents in Paperless-ngx, with the person's own token.",
  register(api) {
    for (const [name, build] of Object.entries(TOOLS)) {
      api.registerTool(
        (ctx) => {
          const tokenFile = tokenFileFor(api.pluginConfig, ctx?.agentId);
          return tokenFile ? build({ config: api.pluginConfig, tokenFile }) : null;
        },
        { names: [name] },
      );
    }
  },
};
