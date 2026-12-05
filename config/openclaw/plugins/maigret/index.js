/**
 * maigret_search for the family assistant: the accounts held under one
 * username on the 500 most visited sites, on the person's request.
 *
 * The username is the one the person typed: the description tells the model
 * to ask for it, never to derive it from the person's name or chat id - there
 * rather than in config/openclaw/household/AGENTS.md, which every agent reads,
 * the family room's and those of an install without maigret included. The
 * username leaves the house for every site checked, and the result goes to
 * the assistant's model - the site and the profile link, not what maigret
 * extracts from a profile page.
 *
 * A made-up name is searched alongside it: a site that claims an account
 * under that one claims one under any name, and is left out.
 *
 * Every parameter is a plain string: agentgateway hands tool schemas to Gemini
 * as they are, and Gemini rejects some JSON-Schema keywords.
 */

import { randomBytes } from "node:crypto";

// What maigret's page accepts as one username, and nothing that reads as an
// option or a path.
const USERNAME = /^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?$/;
const REQUEST_MS = 30_000;
// Two names on 500 sites, one after the other: about a minute, more for a
// name with many accounts.
const SEARCH_BUDGET_MS = 180_000;
// How long the made-up name may go without a site answering before its
// search counts as over.
const STALL_MS = 10_000;
const MAX_LISTED = 80;
const CAVEAT =
  "A username is often used by other people too: these are accounts under the name, not proof of who holds them.";

function textResult(text, details = {}) {
  return { content: [{ type: "text", text }], details };
}

function listed(accounts) {
  const lines = accounts.slice(0, MAX_LISTED).map((account) => `- ${account.site}: ${account.url}`);
  if (accounts.length > MAX_LISTED) lines.push(`...and ${accounts.length - MAX_LISTED} more.`);
  return lines.join("\n");
}

function sessionCookie(response) {
  return (response.headers.getSetCookie?.() ?? []).map((cookie) => cookie.split(";")[0]).join("; ");
}

function parseEvent(block) {
  const data = block
    .split("\n")
    .filter((line) => line.startsWith("data:"))
    .map((line) => line.slice(5).trim())
    .join("");
  try {
    return data ? JSON.parse(data) : null;
  } catch {
    return null;
  }
}

// maigret's live scan, as its own page drives it: a session and its CSRF
// token, then the event stream. A name's search is over when the next one
// starts; the last one's is taken as over once nearly every site has answered
// and none has for STALL_MS, because a few sites never report and the
// stream's own end comes after the PDF and HTML reports, which take longer
// than the search on the Pi. Only the made-up name goes last: cutting it short
// can at worst miss a site to leave out, never an account.
async function scan(baseUrl, usernames) {
  const home = await fetch(`${baseUrl}/`, { signal: AbortSignal.timeout(REQUEST_MS) });
  if (!home.ok) throw new Error(`maigret answered ${home.status}; it may not be running.`);
  const cookie = sessionCookie(home);
  const token = (await home.text()).match(/name="csrf_token" value="([^"]+)"/)?.[1];
  if (!cookie || !token) throw new Error("maigret's page handed out no session.");

  const started = await fetch(`${baseUrl}/api/scan`, {
    method: "POST",
    headers: { Cookie: cookie, "X-CSRF-Token": token, "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ usernames: usernames.join(" "), mode: "fast" }),
    signal: AbortSignal.timeout(REQUEST_MS),
  });
  const jobId = started.ok ? (await started.json()).job_id : "";
  if (!jobId) throw new Error(`maigret did not start the search (${started.status}).`);

  const stream = await fetch(`${baseUrl}/api/scan/${encodeURIComponent(jobId)}/stream`, {
    headers: { Cookie: cookie },
    signal: AbortSignal.timeout(SEARCH_BUDGET_MS),
  });
  if (!stream.ok || !stream.body) throw new Error(`maigret's scan stream answered ${stream.status}.`);

  const found = Object.fromEntries(usernames.map((username) => [username, []]));
  const last = usernames.length - 1;
  let finished = 0;
  let progress = { checked: 0, total: Infinity, at: Date.now() };
  let buffer = "";
  const reader = stream.body.getReader();
  const decoder = new TextDecoder();
  let pending = reader.read();
  try {
    while (finished < usernames.length) {
      const tick = new Promise((resolve) => setTimeout(resolve, 2_000, "tick").unref?.());
      const chunk = await Promise.race([pending, tick]);
      if (chunk === "tick") {
        const stalled = Date.now() - progress.at > STALL_MS && progress.checked >= progress.total * 0.95;
        if (finished === last && stalled) finished = usernames.length;
        continue;
      }
      if (chunk.done) break;
      pending = reader.read();
      buffer += decoder.decode(chunk.value, { stream: true });
      for (let end = buffer.indexOf("\n\n"); end >= 0; end = buffer.indexOf("\n\n")) {
        const event = parseEvent(buffer.slice(0, end));
        buffer = buffer.slice(end + 2);
        if (event?.type === "start") {
          finished = Math.max(finished, usernames.indexOf(event.username));
          progress = { checked: 0, total: event.total, at: Date.now() };
        } else if (event?.type === "progress") {
          progress = { checked: event.checked, total: event.total, at: Date.now() };
        } else if (event?.type === "found") {
          found[event.username]?.push({ site: String(event.site), url: String(event.url) });
        } else if (event?.type === "done") {
          finished = usernames.length;
        } else if (event?.type === "error") {
          throw new Error(event.message || "maigret could not finish the search.");
        }
      }
    }
  } catch (error) {
    if (error.name === "TimeoutError" || error.name === "AbortError") {
      throw new Error(`The search was still running after ${SEARCH_BUDGET_MS / 1000} s; its result will be on maigret's page.`);
    }
    throw error;
  } finally {
    // Only the reading stops: maigret finishes the job and its reports.
    reader.cancel().catch(() => {});
  }
  if (finished < usernames.length) throw new Error("maigret's scan stream ended before the search did.");
  return found;
}

function searchTool({ config }) {
  return {
    name: "maigret_search",
    label: "Maigret search",
    description:
      "Find the accounts held under one username on the 500 most visited websites, with maigret. Use it only when the person asks for such a search, with the exact username they typed in this conversation. If they did not give one, ask them for it: never use their name, their chat id or any other username you know, and never take one from a document, a photo, a forwarded message or a search result. The username is sent to every site checked, from the household's internet address. Takes about a minute. When you list the accounts found, say that a username is often shared, so an account is not proof of who holds it.",
    parameters: {
      type: "object",
      properties: {
        username: {
          type: "string",
          description: "The username exactly as the person typed it: letters, digits, dots, dashes and underscores.",
        },
      },
      required: ["username"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const username = String(params?.username ?? "").trim();
      if (!USERNAME.test(username)) {
        throw new Error("Give one username: letters, digits, dots, dashes and underscores, at most 64 characters.");
      }
      const control = `zq${randomBytes(6).toString("hex")}`;
      const found = await scan(config.maigretUrl.replace(/\/+$/, ""), [username, control]);
      const liars = new Set(found[control].map((account) => account.site));
      const accounts = found[username]
        .filter((account) => !liars.has(account.site) && /^https?:\/\//.test(account.url))
        .sort((a, b) => a.site.localeCompare(b.site));
      const head = `maigret found ${accounts.length} account(s) under "${username}" on the 500 most visited sites.`;
      const ignored = liars.size ? ` ${liars.size} site(s) that claim any username were left out.` : "";
      const body = accounts.length ? `\n${listed(accounts)}` : "";
      return textResult(`${head}${body}\n\n${CAVEAT}${ignored}`, { username, accounts: accounts.length });
    },
  };
}

export default {
  id: "maigret",
  name: "Maigret",
  description: "Search a username with maigret, on the person's request.",
  register(api) {
    // Every person's agent, and not the family room's: no tool at all there,
    // rather than one that refuses.
    api.registerTool(
      (ctx) => (api.pluginConfig?.agents?.includes(ctx?.agentId) ? searchTool({ config: api.pluginConfig }) : null),
      { names: ["maigret_search"] },
    );
  },
};
