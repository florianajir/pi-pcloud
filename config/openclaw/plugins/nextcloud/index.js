/**
 * The family assistant's window on each person's own Nextcloud: their files,
 * through CalDAV their calendars and through CardDAV their address books,
 * their own and those shared with them.
 *
 * Every tool acts as the person whose agent calls it: the account and its app
 * password are picked from the calling agent's id, never from anything the
 * model says, so one person's agent cannot reach another's files, calendars or
 * contacts. The app passwords are minted by scripts/openclaw-bootstrap.py and
 * read here at call time, from a directory outside every workspace. Nothing is
 * ever deleted, moved, shared or overwritten: files and events are only added,
 * contacts only read.
 *
 * The family room's agent has an account of its own, listed apart
 * (calendarAccounts), and gets the calendar tools alone: the whole room reads
 * its replies.
 *
 * Every parameter is a plain string: agentgateway hands tool schemas to Gemini
 * as they are, and Gemini rejects JSON-Schema keywords such as
 * exclusiveMinimum - which once failed every request of every agent.
 */

import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import { mkdir, readFile, realpath, stat, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";

import {
  compactUtc,
  dayLabel,
  eventEnd,
  eventIcs,
  isDay,
  occurrence,
  parseEvents,
  parseWhen,
  shiftDay,
  today,
  when,
  zonedEpoch,
} from "./icalendar.js";

// From the OpenClaw image, through its package's export map rather than its build
// layout, which moves between releases; the PDF extractor stays an internal path,
// its SDK subpath exporting only types. A miss fails the tool, not the gateway.
const openclaw = createRequire("/app/package.json");
const XML_MODULE = "linkedom";
const ENVELOPE_MODULE = "openclaw/plugin-sdk/security-runtime";
const PDF_MODULE = "/app/dist/extensions/document-extract/document-extractor.runtime.js";

// Under media/, which openclaw-sync.py keeps out of Forgejo and prunes weekly.
const FETCH_DIR = "media/nextcloud";
const MAX_FETCH_BYTES = 20 * 1024 * 1024;
const MAX_SAVE_BYTES = 50 * 1024 * 1024;
const MAX_INLINE_IMAGE_BYTES = 5 * 1024 * 1024;
const MAX_TEXT_CHARS = 60_000;
const MAX_LISTED = 200;
const MAX_FOUND = 25;
const MAX_SEARCH_WORDS = 4;
const PDF_MAX_PAGES = 20;
const PDF_MAX_PAGE_IMAGES = 5;
const IMAGE_TYPES = new Set(["image/jpeg", "image/png", "image/gif", "image/webp"]);
const TEXT_EXTENSIONS = new Set([".txt", ".md", ".csv", ".json", ".xml", ".html", ".yaml", ".yml", ".ics", ".vcf"]);
// OpenClaw stores an attachment as <name>---<uuid>.<ext>.
const SAVED_MEDIA_SUFFIX = /---[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?=\.[^./]+$|$)/i;
const PROPFIND_BODY = `<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:"><d:prop>
<d:resourcetype/><d:getcontentlength/><d:getlastmodified/><d:getcontenttype/>
</d:prop></d:propfind>`;
const CALENDARS_BODY = `<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>
<d:displayname/><d:resourcetype/><d:current-user-privilege-set/><c:supported-calendar-component-set/>
</d:prop></d:propfind>`;
const DEFAULT_CALENDAR_BODY = `<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>
<c:schedule-default-calendar-URL/>
</d:prop></d:propfind>`;
// Expanded by Nextcloud: one VEVENT per occurrence of a recurring event.
const eventsQuery = (start, end) => `<?xml version="1.0"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:prop><c:calendar-data><c:expand start="${start}" end="${end}"/></c:calendar-data></d:prop>
<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">
<c:time-range start="${start}" end="${end}"/>
</c:comp-filter></c:comp-filter></c:filter>
</c:calendar-query>`;
// Any of them lets the person add an event to a calendar (RFC 3744).
const ADD_PRIVILEGES = ["all", "write", "bind"];
const DEFAULT_DAYS = 7;
const MAX_DAYS = 92;
const MAX_EVENTS = 150;
const MAX_FIELD_SHOWN = 200;
const MAX_NOTES_SHOWN = 300;
const MAX_TITLE_CHARS = 200;
const MAX_NOTES_CHARS = 2000;
const ADDRESS_BOOKS_BODY = `<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:"><d:prop><d:displayname/><d:resourcetype/></d:prop></d:propfind>`;
// Every card as jCard, cut down to what the answer shows: Nextcloud keeps a
// contact's photo inline, and it would weigh more than the rest of the book.
const CARD_PROPERTIES = ["FN", "N", "NICKNAME", "ORG", "TITLE", "TEL", "EMAIL", "ADR", "BDAY", "NOTE", "CATEGORIES"];
const CARDS_QUERY = `<?xml version="1.0"?>
<card:addressbook-query xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
<d:prop><card:address-data content-type="application/vcard+json">
${CARD_PROPERTIES.map((name) => `<card:prop name="${name}"/>`).join("")}
</card:address-data></d:prop>
</card:addressbook-query>`;
const UNLABELLED_TYPES = new Set(["pref", "voice", "internet", "x-internet"]);
const MIN_NUMBER_DIGITS = 4;
const MAX_COUNTRY_CODE_DIGITS = 3;
const MAX_CONTACTS = 25;

// How the calendar tools speak of the account they act with.
const PERSON = {
  holder: "the person",
  calendars: "their own and those shared with them, such as a family calendar",
  target: "their default calendar, or one they name, such as a family calendar shared with them",
};
const FAMILY_ROOM = {
  holder: "the family room",
  calendars: "the Family calendar, which every member has in their own Nextcloud, and those a member chose to share with the room",
  target: "the Family calendar by default, or one a member shares with the room",
};

function accountFor(config, agentId, toolName) {
  const user = config?.accounts?.[agentId];
  const roomUser = CALENDAR_TOOLS.has(toolName) ? config?.calendarAccounts?.[agentId] : undefined;
  if (!(user || roomUser) || !config.tokenDir) return null;
  const secretFile = path.join(config.tokenDir, agentId);
  return existsSync(secretFile) ? { user: user || roomUser, secretFile, wording: user ? PERSON : FAMILY_ROOM } : null;
}

function remoteSegments(value) {
  const segments = String(value ?? "")
    .replaceAll("\\", "/")
    .split("/")
    .filter((segment) => segment !== "" && segment !== ".");
  if (segments.some((segment) => segment === ".." || /[\u0000-\u001f]/.test(segment))) {
    throw new Error("A Nextcloud path cannot contain '..' or control characters.");
  }
  return segments;
}

function folded(text) {
  return text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
}

function originalName(file) {
  return path.basename(file).replace(SAVED_MEDIA_SUFFIX, "");
}

function withCopyNumber(name, number) {
  const extension = path.extname(name);
  return `${name.slice(0, name.length - extension.length)} (${number})${extension}`;
}

function localName(element) {
  return element.tagName.split(":").pop();
}

// By local name, whatever prefix the server picked. querySelectorAll, because
// linkedom's getElementsByTagName("*") finds nothing in an XML document.
function byLocalName(node, name) {
  return [...node.querySelectorAll("*")].filter((element) => localName(element) === name);
}

function firstText(node, name) {
  return byLocalName(node, name)[0]?.textContent?.trim() ?? "";
}

async function parseXml(xml) {
  const { DOMParser } = await import(openclaw.resolve(XML_MODULE));
  return new DOMParser().parseFromString(xml, "text/xml");
}

function samePath(href, other) {
  const normal = (value) => {
    try {
      return decodeURIComponent(new URL(value, "http://nextcloud").pathname).replace(/\/+$/, "");
    } catch {
      return value;
    }
  };
  return Boolean(href && other) && normal(href) === normal(other);
}

function textResult(text, details = {}) {
  return { content: [{ type: "text", text }], details };
}

class Nextcloud {
  constructor(baseUrl, user, secret) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.user = user;
    this.authorization = `Basic ${Buffer.from(`${user}:${secret}`).toString("base64")}`;
  }

  static async open(config, account) {
    const secret = (await readFile(account.secretFile, "utf8")).trim();
    return new Nextcloud(config.baseUrl, account.user, secret);
  }

  fileUrl(segments) {
    const encoded = segments.map(encodeURIComponent).join("/");
    return `${this.baseUrl}/remote.php/dav/files/${encodeURIComponent(this.user)}/${encoded}`;
  }

  async request(method, url, { headers = {}, body } = {}) {
    const response = await fetch(url, {
      method,
      headers: { Authorization: this.authorization, ...headers },
      body,
      redirect: "manual",
      signal: AbortSignal.timeout(60_000),
    });
    if (response.status === 401) {
      throw new Error("Nextcloud refused the assistant's app password; it may have been revoked.");
    }
    return response;
  }

  async describe(segments) {
    const response = await this.request("PROPFIND", this.fileUrl(segments), {
      headers: { Depth: "0", "Content-Type": "application/xml" },
      body: PROPFIND_BODY,
    });
    if (response.status === 404) return null;
    if (response.status !== 207) throw new Error(`Nextcloud answered ${response.status} reading "${segments.join("/")}".`);
    const [entry] = await this.parseEntries(await response.text());
    return entry ?? null;
  }

  async list(segments) {
    const response = await this.request("PROPFIND", this.fileUrl(segments), {
      headers: { Depth: "1", "Content-Type": "application/xml" },
      body: PROPFIND_BODY,
    });
    if (response.status === 404) throw new Error(`There is no folder "${segments.join("/") || "/"}".`);
    if (response.status !== 207) throw new Error(`Nextcloud answered ${response.status} listing "${segments.join("/")}".`);
    // The first entry is the folder itself.
    return (await this.parseEntries(await response.text())).slice(1);
  }

  async parseEntries(xml) {
    return byLocalName(await parseXml(xml), "response").map((response) => {
      const href = firstText(response, "href").replace(/\/+$/, "");
      return {
        name: decodeURIComponent(href.split("/").pop() ?? ""),
        folder: byLocalName(response, "collection").length > 0,
        size: Number(firstText(response, "getcontentlength")) || 0,
        modified: firstText(response, "getlastmodified"),
        type: firstText(response, "getcontenttype"),
      };
    });
  }

  // RFC 6638's default calendar: the one the person picked in Nextcloud
  // Calendar's settings. Asking for it is also what makes Nextcloud create a
  // "Personal" calendar for an account that has none yet.
  async defaultCalendarHref() {
    const url = `${this.baseUrl}/remote.php/dav/principals/users/${encodeURIComponent(this.user)}/`;
    const response = await this.request("PROPFIND", url, {
      headers: { Depth: "0", "Content-Type": "application/xml" },
      body: DEFAULT_CALENDAR_BODY,
    });
    if (response.status !== 207) throw new Error(`Nextcloud answered ${response.status} looking up the default calendar.`);
    const [property] = byLocalName(await parseXml(await response.text()), "schedule-default-calendar-URL");
    return property ? firstText(property, "href") : "";
  }

  /** The event calendars the person sees, their own and those shared with them, the default first. */
  async calendars() {
    const defaultHref = await this.defaultCalendarHref();
    const url = `${this.baseUrl}/remote.php/dav/calendars/${encodeURIComponent(this.user)}/`;
    const response = await this.request("PROPFIND", url, {
      headers: { Depth: "1", "Content-Type": "application/xml" },
      body: CALENDARS_BODY,
    });
    if (response.status !== 207) throw new Error(`Nextcloud answered ${response.status} listing the calendars.`);
    const calendars = [];
    for (const entry of byLocalName(await parseXml(await response.text()), "response")) {
      const [type] = byLocalName(entry, "resourcetype");
      if (!type || byLocalName(type, "calendar").length === 0) continue;
      const components = byLocalName(entry, "comp").map((comp) => comp.getAttribute("name"));
      if (components.length > 0 && !components.includes("VEVENT")) continue;
      const href = firstText(entry, "href");
      const granted = new Set(byLocalName(entry, "privilege").flatMap((privilege) => [...privilege.children].map(localName)));
      calendars.push({
        href: href.endsWith("/") ? href : `${href}/`,
        name: firstText(entry, "displayname") || decodeURIComponent(href.replace(/\/+$/, "").split("/").pop() ?? ""),
        writable: ADD_PRIVILEGES.some((privilege) => granted.has(privilege)),
        isDefault: samePath(href, defaultHref),
      });
    }
    return calendars.sort((a, b) => Number(b.isDefault) - Number(a.isDefault));
  }

  async events(calendar, start, end) {
    const response = await this.request("REPORT", new URL(calendar.href, this.baseUrl).href, {
      headers: { Depth: "1", "Content-Type": "application/xml" },
      body: eventsQuery(compactUtc(start), compactUtc(end)),
    });
    if (response.status !== 207) throw new Error(`Nextcloud answered ${response.status} reading the calendar "${calendar.name}".`);
    return byLocalName(await parseXml(await response.text()), "calendar-data").flatMap((data) => parseEvents(data.textContent));
  }

  async addEvent(calendar, uid, ics) {
    const url = new URL(`${encodeURIComponent(uid)}.ics`, new URL(calendar.href, this.baseUrl)).href;
    // If-None-Match: a new event, never one that replaces another.
    const response = await this.request("PUT", url, {
      headers: { "Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*" },
      body: ics,
    });
    if (response.status !== 201) throw new Error(`Nextcloud answered ${response.status} adding the event.`);
    return url;
  }

  /** The address books the person sees: their own, those shared with them, and Nextcloud's generated ones. */
  async addressBooks() {
    const url = `${this.baseUrl}/remote.php/dav/addressbooks/users/${encodeURIComponent(this.user)}/`;
    const response = await this.request("PROPFIND", url, {
      headers: { Depth: "1", "Content-Type": "application/xml" },
      body: ADDRESS_BOOKS_BODY,
    });
    if (response.status !== 207) throw new Error(`Nextcloud answered ${response.status} listing the address books.`);
    const books = [];
    for (const entry of byLocalName(await parseXml(await response.text()), "response")) {
      const [type] = byLocalName(entry, "resourcetype");
      if (!type || byLocalName(type, "addressbook").length === 0) continue;
      const href = firstText(entry, "href");
      books.push({
        href: href.endsWith("/") ? href : `${href}/`,
        name: firstText(entry, "displayname") || decodeURIComponent(href.replace(/\/+$/, "").split("/").pop() ?? ""),
      });
    }
    return books;
  }

  async contacts(book) {
    const response = await this.request("REPORT", new URL(book.href, this.baseUrl).href, {
      headers: { Depth: "1", "Content-Type": "application/xml" },
      body: CARDS_QUERY,
    });
    if (response.status !== 207) throw new Error(`Nextcloud answered ${response.status} reading the address book "${book.name}".`);
    return byLocalName(await parseXml(await response.text()), "address-data")
      .map((data) => {
        try {
          return parseCard(JSON.parse(data.textContent));
        } catch {
          return null;
        }
      })
      .filter(Boolean);
  }

  async search(query) {
    const words = [...new Set(query.split(/\s+/).filter(Boolean))].slice(0, MAX_SEARCH_WORDS);
    if (words.length === 0) throw new Error("Give at least one word to look for.");
    // Nextcloud matches one term against file names only. Each word is asked
    // for on its own, and a result is kept when every word appears somewhere
    // in its path - so "spec énergie" finds Documents/Énergie/Spec.pdf.
    const found = new Map();
    for (const word of words) {
      const url = `${this.baseUrl}/ocs/v2.php/search/providers/files/search?term=${encodeURIComponent(word)}&limit=100`;
      const response = await this.request("GET", url, {
        headers: { "OCS-APIRequest": "true", Accept: "application/json" },
      });
      if (response.status !== 200) throw new Error(`Nextcloud search answered ${response.status}.`);
      for (const entry of (await response.json())?.ocs?.data?.entries ?? []) {
        const entryPath = String(entry?.attributes?.path ?? "");
        if (entryPath) found.set(entryPath, String(entry?.icon ?? "").includes("folder"));
      }
    }
    const wanted = words.map(folded);
    return [...found]
      .filter(([entryPath]) => wanted.every((word) => folded(entryPath).includes(word)))
      .slice(0, MAX_FOUND)
      .map(([entryPath, folder]) => ({ path: entryPath, folder }));
  }

  async ensureFolders(segments) {
    for (let depth = 1; depth <= segments.length; depth += 1) {
      const response = await this.request("MKCOL", this.fileUrl(segments.slice(0, depth)));
      // 405: it already exists.
      if (response.status !== 201 && response.status !== 405) {
        throw new Error(`Nextcloud answered ${response.status} creating "${segments.slice(0, depth).join("/")}".`);
      }
    }
  }

  async freeName(segments) {
    const folder = segments.slice(0, -1);
    const name = segments[segments.length - 1];
    for (let number = 1; number <= 100; number += 1) {
      const candidate = [...folder, number === 1 ? name : withCopyNumber(name, number)];
      if ((await this.describe(candidate)) === null) return candidate;
    }
    throw new Error(`Too many files named "${name}" in that folder.`);
  }
}

async function wrapUntrusted(text, subject) {
  const { wrapExternalContent } = await import(openclaw.resolve(ENVELOPE_MODULE));
  return wrapExternalContent(text.slice(0, MAX_TEXT_CHARS), { source: "unknown", subject });
}

async function extractPdf(buffer) {
  const { extractPdfContent } = await import(openclaw.resolve(PDF_MODULE));
  return extractPdfContent(
    { buffer: new Uint8Array(buffer), maxPages: PDF_MAX_PAGES, minTextChars: 200, maxPixels: 4_000_000 },
    { throwIfCancelled() {}, runNativeSection: (section) => section() },
  );
}

function searchTool({ config, account }) {
  return {
    name: "nextcloud_search",
    label: "Nextcloud search",
    description:
      "Find files and folders by name in the person's own Nextcloud. Matches names and folder paths, not the text inside documents. Returns paths to use with nextcloud_fetch or nextcloud_list.",
    parameters: {
      type: "object",
      properties: { query: { type: "string", description: "Words from the file or folder name, e.g. \"facture edf\"." } },
      required: ["query"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const found = await (await Nextcloud.open(config, account)).search(String(params?.query ?? ""));
      if (found.length === 0) return textResult("Nothing in Nextcloud has a name with all of those words.", { found: [] });
      const lines = found.map((entry) => `${entry.path}${entry.folder ? " (folder)" : ""}`);
      return textResult(`Found in Nextcloud:\n${lines.join("\n")}`, { found });
    },
  };
}

function listTool({ config, account }) {
  return {
    name: "nextcloud_list",
    label: "Nextcloud list",
    description: "List a folder of the person's own Nextcloud. Leave folder empty for the top level.",
    parameters: {
      type: "object",
      properties: { folder: { type: "string", description: "Folder path, e.g. \"Documents/Impôts\"." } },
      additionalProperties: false,
    },
    async execute(_id, params) {
      const segments = remoteSegments(params?.folder);
      const entries = await (await Nextcloud.open(config, account)).list(segments);
      const shown = entries.slice(0, MAX_LISTED).map((entry) =>
        entry.folder ? `${entry.name}/` : `${entry.name} (${entry.size} bytes, ${entry.modified})`,
      );
      const more = entries.length > MAX_LISTED ? `\n… and ${entries.length - MAX_LISTED} more` : "";
      const where = segments.join("/") || "the top level";
      return textResult(
        shown.length ? `In ${where}:\n${shown.join("\n")}${more}` : `${where} is empty.`,
        { count: entries.length },
      );
    },
  };
}

function fetchTool({ config, account, workspaceDir }) {
  return {
    name: "nextcloud_fetch",
    label: "Nextcloud fetch",
    description:
      "Fetch a file from the person's own Nextcloud: you get the text of a PDF or text file, or see an image, and a copy is placed in your workspace that the message tool can send to the person.",
    parameters: {
      type: "object",
      properties: { path: { type: "string", description: "File path in Nextcloud, as nextcloud_search or nextcloud_list gave it." } },
      required: ["path"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const segments = remoteSegments(params?.path);
      if (segments.length === 0) throw new Error("Give the path of a file.");
      const nextcloud = await Nextcloud.open(config, account);
      const entry = await nextcloud.describe(segments);
      if (!entry) throw new Error(`There is no file "${segments.join("/")}" in Nextcloud.`);
      if (entry.folder) throw new Error(`"${segments.join("/")}" is a folder; use nextcloud_list.`);
      if (entry.size > MAX_FETCH_BYTES) throw new Error(`That file is ${entry.size} bytes, over the ${MAX_FETCH_BYTES}-byte limit.`);
      const response = await nextcloud.request("GET", nextcloud.fileUrl(segments));
      if (response.status !== 200) throw new Error(`Nextcloud answered ${response.status} fetching it.`);
      const buffer = Buffer.from(await response.arrayBuffer());

      const name = segments[segments.length - 1];
      const relative = path.posix.join(FETCH_DIR, randomUUID(), name);
      await mkdir(path.dirname(path.join(workspaceDir, relative)), { recursive: true });
      await writeFile(path.join(workspaceDir, relative), buffer);

      const remote = segments.join("/");
      const type = (entry.type || response.headers.get("content-type") || "").split(";")[0].trim();
      const content = [
        {
          type: "text",
          text: `Fetched "${remote}" (${buffer.length} bytes). To give the file to the person, send it with the message tool, filePath "${relative}".`,
        },
      ];
      const extension = path.extname(name).toLowerCase();
      if (IMAGE_TYPES.has(type) && buffer.length <= MAX_INLINE_IMAGE_BYTES) {
        content.push({ type: "image", data: buffer.toString("base64"), mimeType: type });
      } else if (type === "application/pdf" || extension === ".pdf") {
        const pdf = await extractPdf(buffer);
        if (pdf.text?.trim()) content.push({ type: "text", text: await wrapUntrusted(pdf.text, `Nextcloud file ${remote}`) });
        for (const image of (pdf.images ?? []).slice(0, PDF_MAX_PAGE_IMAGES)) content.push(image);
      } else if (type.startsWith("text/") || TEXT_EXTENSIONS.has(extension)) {
        content.push({ type: "text", text: await wrapUntrusted(buffer.toString("utf8"), `Nextcloud file ${remote}`) });
      }
      return { content, details: { path: remote, workspacePath: relative, bytes: buffer.length } };
    },
  };
}

function saveTool({ config, account, workspaceDir }) {
  return {
    name: "nextcloud_save",
    label: "Nextcloud save",
    description:
      "Save a file from your workspace into the person's own Nextcloud - an attachment they sent (the path it arrived with) or a note you wrote. Missing folders are created; an existing file is never replaced, the new one gets a number instead.",
    parameters: {
      type: "object",
      properties: {
        file: { type: "string", description: "Path of the file in your workspace." },
        destination: {
          type: "string",
          description: "Nextcloud folder, ending with \"/\" (e.g. \"Documents/Factures/\"), or a full file path.",
        },
      },
      required: ["file", "destination"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const workspace = await realpath(workspaceDir);
      const source = await realpath(path.resolve(workspace, String(params?.file ?? ""))).catch(() => null);
      if (!source || !source.startsWith(workspace + path.sep)) {
        throw new Error("Only a file inside your workspace can be saved.");
      }
      const info = await stat(source);
      if (!info.isFile()) throw new Error("That path is not a file.");
      if (info.size > MAX_SAVE_BYTES) throw new Error(`That file is ${info.size} bytes, over the ${MAX_SAVE_BYTES}-byte limit.`);

      const nextcloud = await Nextcloud.open(config, account);
      const destination = String(params?.destination ?? "");
      let target = remoteSegments(destination);
      const intoFolder =
        target.length === 0 || /[\\/]$/.test(destination) || (await nextcloud.describe(target))?.folder === true;
      if (intoFolder) target = [...target, originalName(source)];
      await nextcloud.ensureFolders(target.slice(0, -1));
      target = await nextcloud.freeName(target);
      // If-None-Match closes the gap between freeName's check and this write:
      // a file that appeared meanwhile is refused (412), never replaced.
      const response = await nextcloud.request("PUT", nextcloud.fileUrl(target), {
        headers: { "If-None-Match": "*" },
        body: await readFile(source),
      });
      if (response.status === 412) {
        throw new Error(`A file named "${target.join("/")}" appeared while saving; nothing was replaced, try again.`);
      }
      if (response.status !== 201) {
        throw new Error(`Nextcloud answered ${response.status} saving it.`);
      }
      return textResult(`Saved in the person's Nextcloud as "${target.join("/")}".`, { path: target.join("/") });
    },
  };
}

function clip(text, max) {
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

function calendarList(calendars) {
  const described = calendars.map((calendar) => {
    const notes = [calendar.isDefault && "default for new events", !calendar.writable && "read-only"].filter(Boolean);
    const name = clip(calendar.name, MAX_FIELD_SHOWN);
    return notes.length ? `${name} (${notes.join(", ")})` : name;
  });
  return `Calendars: ${described.join("; ")}`;
}

function eventLine(event, timeZone) {
  const title = clip(event.cancelled ? `(cancelled) ${event.title}` : event.title, MAX_FIELD_SHOWN);
  const place = event.location ? `, at ${clip(event.location, MAX_FIELD_SHOWN)}` : "";
  const line = `- ${when(event, timeZone)}: ${title}${place} [${clip(event.calendar, MAX_FIELD_SHOWN)}]`;
  const notes = event.notes.replace(/\s+/g, " ");
  return notes ? `${line}\n  ${clip(notes, MAX_NOTES_SHOWN)}` : line;
}

// Within wrapUntrusted's cut, so the model is told what it does not see
// rather than handed a listing that stops mid-way.
function boundedListing(head, entries, { max, none, narrower }) {
  const lines = [...head];
  let size = lines.join("\n").length;
  let shown = 0;
  for (const entry of entries) {
    if (shown === max || size + entry.length + 1 > MAX_TEXT_CHARS - 200) break;
    lines.push(entry);
    size += entry.length + 1;
    shown += 1;
  }
  if (entries.length === 0) lines.push(none);
  if (shown < entries.length) lines.push(`… and ${entries.length - shown} more: ${narrower}.`);
  return { text: lines.join("\n"), shown };
}

function eventsTool({ config, account }) {
  const { holder, calendars: scope } = account.wording;
  return {
    name: "calendar_events",
    label: "Calendar events",
    description:
      `What is planned (agenda, appointments) in ${holder}'s Nextcloud calendars - ${scope} - over a run of days, recurring events included. Also names the calendars, for calendar_add_event. Every parameter is optional: by default, the next seven days.`,
    parameters: {
      type: "object",
      properties: {
        from: { type: "string", description: "First day, YYYY-MM-DD. Default: today." },
        days: { type: "string", description: `How many days from it, 1 to ${MAX_DAYS}. Default: ${DEFAULT_DAYS}.` },
      },
      additionalProperties: false,
    },
    async execute(_id, params) {
      const timeZone = config.timezone;
      const from = String(params?.from ?? "").trim() || today(timeZone);
      if (!isDay(from)) throw new Error('Give "from" as YYYY-MM-DD, or leave it out for today.');
      const asked = Number.parseInt(String(params?.days ?? ""), 10);
      const days = Math.min(Math.max(Number.isNaN(asked) ? DEFAULT_DAYS : asked, 1), MAX_DAYS);
      const until = shiftDay(from, days);
      const start = zonedEpoch(timeZone, from);
      const end = zonedEpoch(timeZone, until);

      const nextcloud = await Nextcloud.open(config, account);
      const calendars = await nextcloud.calendars();
      // One calendar that does not answer - a share revoked meanwhile - must
      // not hide the others.
      const results = await Promise.allSettled(calendars.map((calendar) => nextcloud.events(calendar, start, end)));
      const unread = calendars.filter((_, index) => results[index].status === "rejected");
      if (calendars.length > 0 && unread.length === calendars.length) throw results[0].reason;
      // The server matches a whole day in UTC; on the household's clock it
      // can fall just outside the days asked for.
      const events = results
        .flatMap((result, index) =>
          result.status === "fulfilled"
            ? result.value.map((event) => {
                const found = occurrence(event, timeZone);
                return found && { ...found, calendar: calendars[index].name };
              })
            : [],
        )
        .filter((event) => event && (!event.allDay || (event.endDay > from && event.startDay < until)))
        .sort((a, b) => a.sortKey - b.sortKey);

      const head = [calendarList(calendars)];
      if (unread.length) {
        head.push(`Could not be read, try again later: ${unread.map((calendar) => clip(calendar.name, MAX_FIELD_SHOWN)).join("; ")}`);
      }
      const listing = boundedListing(
        [...head, ""],
        events.map((event) => eventLine(event, timeZone)),
        { max: MAX_EVENTS, none: "No events.", narrower: "ask for fewer days" },
      );
      const period = days === 1 ? `on ${dayLabel(from)}` : `from ${dayLabel(from)} to ${dayLabel(shiftDay(until, -1))}`;
      const count = listing.shown < events.length ? `${events.length} event(s), ${listing.shown} shown,` : `${events.length} event(s)`;
      return textResult(
        `${count} ${period}, times in ${timeZone}:\n${await wrapUntrusted(listing.text, "Nextcloud calendars")}`,
        { count: events.length, calendars: calendars.map((calendar) => calendar.name) },
      );
    },
  };
}

// A shared calendar is named by its owner: its name reaches the model only
// inside the untrusted-content envelope.
async function calendarRefusal(problem, calendars, holder) {
  const names = calendars.filter((calendar) => calendar.writable).map((calendar) => clip(calendar.name, MAX_FIELD_SHOWN));
  const choices = names.length ? `\n${await wrapUntrusted(names.join("\n"), "Nextcloud calendars")}` : " none.";
  return new Error(`${problem} Nothing was added. The calendars ${holder} can add events to:${choices}`);
}

async function pickCalendar(calendars, wanted, holder) {
  if (!wanted) {
    const writable = calendars.filter((candidate) => candidate.writable);
    const calendar = writable.find((candidate) => candidate.isDefault) ?? writable[0];
    if (!calendar) throw await calendarRefusal("There is no calendar to add an event to.", calendars, holder);
    return calendar;
  }
  const key = folded(wanted);
  const exact = calendars.filter((calendar) => folded(calendar.name) === key);
  const matches = exact.length ? exact : calendars.filter((calendar) => folded(calendar.name).includes(key));
  if (matches.length !== 1) {
    throw await calendarRefusal(`${matches.length ? "Several" : "No"} calendars match "${wanted}".`, calendars, holder);
  }
  if (!matches[0].writable) {
    throw await calendarRefusal(`The calendar matching "${wanted}" is read-only for ${holder}.`, calendars, holder);
  }
  return matches[0];
}

function addEventTool({ config, account }) {
  const { holder, target } = account.wording;
  return {
    name: "calendar_add_event",
    label: "Add calendar event",
    description:
      `Add an event to one of ${holder}'s Nextcloud calendars, on the household's clock: ${target}. Everyone who shares that calendar sees it. An event sends no message: for that, set a reminder. Existing events are never changed or deleted.`,
    parameters: {
      type: "object",
      properties: {
        title: { type: "string", description: 'What it is, e.g. "Dentist".' },
        start: { type: "string", description: '"YYYY-MM-DD HH:MM", or "YYYY-MM-DD" for an all-day event.' },
        end: {
          type: "string",
          description:
            '"YYYY-MM-DD HH:MM", or "HH:MM" the same day; for an all-day event, its last day. Default: one hour after the start, or a single day.',
        },
        location: { type: "string", description: "Where, if the person said." },
        notes: { type: "string", description: "Details worth keeping, if any." },
        calendar: {
          type: "string",
          description: `A calendar's name as calendar_events gives it. Default: ${holder}'s default calendar.`,
        },
      },
      required: ["title", "start"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const timeZone = config.timezone;
      const title = String(params?.title ?? "").trim().slice(0, MAX_TITLE_CHARS);
      if (!title) throw new Error("Give the event a title.");
      const start = parseWhen(params?.start);
      if (!start) throw new Error('Give "start" as "YYYY-MM-DD HH:MM", or "YYYY-MM-DD" for an all-day event.');
      const end = eventEnd(start, params?.end, timeZone);

      const nextcloud = await Nextcloud.open(config, account);
      const wanted = String(params?.calendar ?? "").trim();
      const calendar = await pickCalendar(await nextcloud.calendars(), wanted, holder);
      const uid = randomUUID();
      const location = String(params?.location ?? "").trim().slice(0, MAX_TITLE_CHARS);
      const notes = String(params?.notes ?? "").trim().slice(0, MAX_NOTES_CHARS);
      const url = await nextcloud.addEvent(calendar, uid, eventIcs({ uid, title, start, end, location, notes, timeZone }));

      const added = start.time
        ? { allDay: false, start: zonedEpoch(timeZone, start.day, start.time), end: zonedEpoch(timeZone, end.day, end.time) }
        : { allDay: true, startDay: start.day, endDay: shiftDay(end.day, 1) };
      const clock = start.time ? ` (${timeZone})` : "";
      const where = wanted ? `the calendar matching "${wanted}"` : `${holder}'s default calendar`;
      return textResult(`Added "${title}" to ${where}: ${when(added, timeZone)}${clock}.`, {
        calendar: calendar.name,
        url,
      });
    },
  };
}

// A jCard value (RFC 7095) is an array for a structured property (N, ADR,
// ORG), and a multi-valued one (CATEGORIES) has several.
function cardTexts(property) {
  return property
    .slice(3)
    .flat(Infinity)
    .map((value) => String(value ?? "").trim())
    .filter(Boolean);
}

function cardTypes(params) {
  const type = params?.type;
  return (Array.isArray(type) ? type : String(type ?? "").split(","))
    .map((value) => String(value).trim().toLowerCase())
    .filter((value) => value && !UNLABELLED_TYPES.has(value));
}

function postalAddress(value) {
  const part = (index) => [value?.[index] ?? ""].flat().join(" ").trim();
  const [box, extended, street, locality, region, code, country] = [0, 1, 2, 3, 4, 5, 6].map(part);
  return [box, extended, street, [code, locality].filter(Boolean).join(" "), region, country].filter(Boolean).join(", ");
}

function parseCard(jcard) {
  if (!Array.isArray(jcard) || jcard[0] !== "vcard" || !Array.isArray(jcard[1])) return null;
  const card = { name: "", names: [], nicknames: [], orgs: [], titles: [], phones: [], emails: [], addresses: [], birthday: "", notes: [], groups: [] };
  for (const property of jcard[1]) {
    if (!Array.isArray(property)) continue;
    const [name, params] = property;
    const texts = cardTexts(property);
    if (texts.length === 0) continue;
    const labelled = (value) => ({ value, types: cardTypes(params) });
    if (name === "fn") card.name ||= texts.join(" ");
    else if (name === "n") card.names.push(...texts);
    else if (name === "nickname") card.nicknames.push(...texts);
    else if (name === "org") card.orgs.push(texts.join(", "));
    else if (name === "title") card.titles.push(...texts);
    else if (name === "tel") card.phones.push(labelled(texts.join(" ").replace(/^tel:/i, "")));
    else if (name === "email") card.emails.push(labelled(texts.join(" ").replace(/^mailto:/i, "")));
    else if (name === "adr" && postalAddress(property[3])) card.addresses.push(labelled(postalAddress(property[3])));
    else if (name === "bday") card.birthday ||= texts[0];
    else if (name === "note") card.notes.push(...texts);
    else if (name === "categories") card.groups.push(...texts);
  }
  card.name ||= card.orgs[0] || card.emails[0]?.value || "(no name)";
  return card;
}

const significantDigits = (text) => text.replace(/\D/g, "").replace(/^0+/, "");

// A number is matched on its digits, without the leading zeros of a national
// prefix, so "06 12 34 56 78" and "+33 6 12 34 56 78" find each other. A
// number that is no phone's still finds a postal code or a note.
function cardMatches(card, query) {
  if (/^\+?[\d\s().\/-]+$/.test(query) && query.replace(/\D/g, "").length >= MIN_NUMBER_DIGITS) {
    const wanted = significantDigits(query);
    const ownsNumber = card.phones.some(({ value }) => {
      const digits = significantDigits(value);
      return (
        (wanted !== "" && digits.includes(wanted)) ||
        (digits.length >= MIN_NUMBER_DIGITS && wanted.length - digits.length <= MAX_COUNTRY_CODE_DIGITS && wanted.endsWith(digits))
      );
    });
    if (ownsNumber) return true;
  }
  const haystack = folded(
    [
      card.name,
      ...card.names,
      ...card.nicknames,
      ...card.orgs,
      ...card.titles,
      ...card.emails.map(({ value }) => value),
      ...card.addresses.map(({ value }) => value),
      ...card.notes,
      ...card.groups,
    ].join("\n"),
  );
  return folded(query)
    .split(/\s+/)
    .filter(Boolean)
    .every((word) => haystack.includes(word));
}

function contactText(card) {
  const about = [...card.orgs, ...card.titles].join(", ");
  const nicknames = card.nicknames.map((nickname) => `"${clip(nickname, MAX_FIELD_SHOWN)}"`).join(" ");
  const head = [clip(card.name, MAX_FIELD_SHOWN), nicknames, about && `- ${clip(about, MAX_FIELD_SHOWN)}`].filter(Boolean);
  const lines = [`- ${head.join(" ")} [${clip(card.book, MAX_FIELD_SHOWN)}]`];
  const labelled = (items) =>
    items
      .map(({ value, types }) => clip(types.length ? `${value} (${types.join(", ")})` : value, MAX_FIELD_SHOWN))
      .join("; ");
  if (card.phones.length) lines.push(`  phone: ${labelled(card.phones)}`);
  if (card.emails.length) lines.push(`  email: ${labelled(card.emails)}`);
  if (card.addresses.length) lines.push(`  address: ${labelled(card.addresses)}`);
  if (card.birthday) lines.push(`  birthday: ${clip(card.birthday, MAX_FIELD_SHOWN)}`);
  if (card.groups.length) lines.push(`  groups: ${clip(card.groups.join(", "), MAX_FIELD_SHOWN)}`);
  if (card.notes.length) lines.push(`  note: ${clip(card.notes.join(" ").replace(/\s+/g, " "), MAX_NOTES_SHOWN)}`);
  return lines.join("\n");
}

function contactsTool({ config, account }) {
  return {
    name: "contacts_search",
    label: "Contacts search",
    description:
      "Look someone up in the person's Nextcloud contacts - their own address books and those shared with them: phone numbers, emails, postal addresses, birthday, note. Search by name, company, trade or a word from the note (part of a word is enough: \"plomb\" finds plombier and plomberie), or by part of a phone number to find whose it is. Read-only.",
    parameters: {
      type: "object",
      properties: {
        query: { type: "string", description: 'A name, a company, a trade or part of a phone number, e.g. "plomb" or "06 12 34".' },
      },
      required: ["query"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const query = String(params?.query ?? "").trim();
      if (!query) throw new Error("Give a name, a company, a trade or part of a phone number to look for.");

      const nextcloud = await Nextcloud.open(config, account);
      const books = await nextcloud.addressBooks();
      // One address book that does not answer - a share revoked meanwhile -
      // must not hide the others.
      const results = await Promise.allSettled(books.map((book) => nextcloud.contacts(book)));
      const unread = books.filter((_, index) => results[index].status === "rejected");
      if (books.length > 0 && unread.length === books.length) throw results[0].reason;
      const found = results
        .flatMap((result, index) =>
          result.status === "fulfilled"
            ? result.value.filter((card) => cardMatches(card, query)).map((card) => ({ ...card, book: books[index].name }))
            : [],
        )
        .sort((a, b) => folded(a.name).localeCompare(folded(b.name)));

      const head = unread.length
        ? [`Could not be read, try again later: ${unread.map((book) => clip(book.name, MAX_FIELD_SHOWN)).join("; ")}`, ""]
        : [];
      const listing = boundedListing(head, found.map(contactText), {
        max: MAX_CONTACTS,
        none: "No contact matches.",
        narrower: "narrow the search",
      });
      const count = listing.shown < found.length ? `${found.length} contact(s), ${listing.shown} shown,` : `${found.length} contact(s)`;
      return textResult(
        `${count} matching "${query}":\n${await wrapUntrusted(listing.text, "Nextcloud contacts")}`,
        { count: found.length, addressBooks: books.length },
      );
    },
  };
}

const CALENDAR_TOOLS = new Set(["calendar_events", "calendar_add_event"]);
const TOOLS = {
  nextcloud_search: searchTool,
  nextcloud_list: listTool,
  nextcloud_fetch: fetchTool,
  nextcloud_save: saveTool,
  calendar_events: eventsTool,
  calendar_add_event: addEventTool,
  contacts_search: contactsTool,
};

export default {
  id: "nextcloud",
  name: "Nextcloud",
  description: "Files, calendars and contacts in the person's own Nextcloud, as that person.",
  register(api) {
    for (const [name, build] of Object.entries(TOOLS)) {
      api.registerTool(
        (ctx) => {
          // No account for this tool means no tool at all, rather than one
          // that fails.
          const account = accountFor(api.pluginConfig, ctx?.agentId, name);
          if (!account || !ctx?.workspaceDir) return null;
          return build({ config: api.pluginConfig, account, workspaceDir: ctx.workspaceDir });
        },
        { names: [name] },
      );
    }
  },
};
