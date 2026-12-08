// The assistant's contacts tool (config/openclaw/plugins/nextcloud) against
// the Nextcloud the stack runs: cards written as other apps write them, found
// by any word of theirs, accents and case aside, or by part of a number, read
// back without their photo, and no tool for an agent without an account.
//
// It adds an address book to the first person's account, so it runs in CI
// only, where that account is a throwaway: inside the gateway, once the
// bootstrap minted the app password, fed on stdin.
//   docker compose exec -T openclaw node --input-type=module < tests/openclaw-contacts-contract.mjs

import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";

const PLUGIN = "/opt/household-plugins/nextcloud/index.js";
const CONFIG = "/home/node/.openclaw/openclaw.json";
const PHOTO = "Q0ktcGhvdG8tYnl0ZXM";

const rendered = JSON.parse(readFileSync(CONFIG, "utf8")).plugins.entries.nextcloud.config;
const [agent] = Object.keys(rendered.accounts);
if (!agent) {
  console.error("no person has a Nextcloud account in the rendered config");
  process.exit(1);
}

const factories = {};
(await import(PLUGIN)).default.register({
  pluginConfig: rendered,
  registerTool: (factory, { names }) => (factories[names[0]] = factory),
});
const tool = (agentId) => factories.contacts_search({ agentId, workspaceDir: "/tmp" });

async function search(query) {
  try {
    const result = await tool(agent).execute("contract", { query });
    return { text: result.content.map((item) => item.text ?? "").join("\n"), details: result.details };
  } catch (error) {
    return { error: String(error.message) };
  }
}

const secret = readFileSync(path.join(rendered.tokenDir, agent), "utf8").trim();
const authorization = `Basic ${Buffer.from(`${rendered.accounts[agent]}:${secret}`).toString("base64")}`;
const book = `${rendered.baseUrl}/remote.php/dav/addressbooks/users/${encodeURIComponent(rendered.accounts[agent])}/ci-${randomUUID()}/`;

// Extended MKCOL (RFC 5689), as a CardDAV client creates an address book.
async function createBook() {
  const response = await fetch(book, {
    method: "MKCOL",
    headers: { Authorization: authorization, "Content-Type": "application/xml" },
    body: `<?xml version="1.0"?>
<d:mkcol xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav"><d:set><d:prop>
<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype><d:displayname>CI contacts</d:displayname>
</d:prop></d:set></d:mkcol>`,
  });
  return response.status;
}

async function putCard(lines) {
  const uid = randomUUID();
  const response = await fetch(`${book}${uid}.vcf`, {
    method: "PUT",
    headers: { Authorization: authorization, "Content-Type": "text/vcard; charset=utf-8" },
    body: ["BEGIN:VCARD", ...lines, `UID:${uid}`, "END:VCARD", ""].join("\r\n"),
  });
  return response.status;
}

const created = await createBook();
const written = [
  // vCard 3.0 with an Apple-style grouped number and an inline photo.
  await putCard([
    "VERSION:3.0",
    "FN:Jean Martin",
    "N:Martin;Jean;;;",
    "ORG:Plomberie Martin",
    "item1.TEL;TYPE=CELL:+33 6 12 34 56 78",
    "EMAIL;TYPE=INTERNET,WORK:jean@plomberie.example",
    "ADR;TYPE=WORK:;;12 rue des Lilas;Lyon;;69003;France",
    "NOTE:Plombier\\, vient le mardi",
    `PHOTO;ENCODING=b;TYPE=JPEG:${PHOTO}`,
  ]),
  await putCard([
    "VERSION:4.0",
    "FN:Hélène Lefèvre",
    "N:Lefèvre;Hélène;;;",
    "NICKNAME:Lili",
    "TEL;TYPE=home;VALUE=uri:tel:01-23-45-67-89",
    "BDAY:19800512",
    "CATEGORIES:Famille,Amis",
  ]),
];

// The plugin asks for named properties only, so that Nextcloud leaves inline
// photos out of what it sends: a bump that ignores card:prop shows here.
async function rawCards() {
  const response = await fetch(book, {
    method: "REPORT",
    headers: { Authorization: authorization, Depth: "1", "Content-Type": "application/xml" },
    body: `<?xml version="1.0"?>
<card:addressbook-query xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
<d:prop><card:address-data content-type="application/vcard+json"><card:prop name="TEL"/></card:address-data></d:prop>
</card:addressbook-query>`,
  });
  return response.status === 207 ? await response.text() : "";
}
const raw = await rawCards();

const found = {
  trade: await search("plomb"),
  accents: await search("HELENE lefevre"),
  nickname: await search("lili"),
  group: await search("famille"),
  national: await search("06 12 34 56 78"),
  international: await search("+33612345678"),
  partial: await search("67 89"),
  leadingZero: await search("0612"),
  postalCode: await search("69003"),
  everyWord: await search("martin lyon"),
  notEveryWord: await search("martin paris"),
  nobody: await search("zzz-nobody"),
  empty: await search(""),
};

const has = (result, ...parts) => !result.error && parts.every((part) => result.text.includes(part));
const CASES = {
  "only the agent of a person with an account gets contacts_search": () =>
    Boolean(tool(agent)) && !tool("family") && !tool("stranger"),
  "the test's address book and cards are accepted": () => created === 201 && written.every((status) => status === 201),
  "a word from the company or the note finds the card, with what it holds": () =>
    has(
      found.trade,
      "Jean Martin - Plomberie Martin [CI contacts]",
      "+33 6 12 34 56 78 (cell)",
      "jean@plomberie.example (work)",
      "12 rue des Lilas, 69003 Lyon, France (work)",
      "note: Plombier, vient le mardi",
    ),
  "Nextcloud sends only the properties asked for, never the photo": () =>
    raw.includes("Jean Martin") && raw.includes("12 34 56 78") && !raw.includes(PHOTO) && !raw.includes("Plomberie"),
  "the photo never reaches the answer": () => has(found.trade, "Jean Martin") && !found.trade.text.includes(PHOTO),
  "accents and case aside": () => has(found.accents, "Hélène Lefèvre", "01-23-45-67-89 (home)", "birthday: 1980-05-12"),
  "a nickname and a group find the card": () =>
    has(found.nickname, 'Hélène Lefèvre "Lili"') && has(found.group, "Hélène Lefèvre", "groups: Famille, Amis"),
  "a number finds its owner, with or without the country code, or in part": () =>
    has(found.national, "Jean Martin") &&
    has(found.international, "Jean Martin") &&
    has(found.partial, "Hélène Lefèvre") &&
    !found.partial.text.includes("Jean Martin") &&
    has(found.leadingZero, "Jean Martin"),
  "a number that is no phone's finds a postal code": () => has(found.postalCode, "Jean Martin"),
  "every word must match": () => has(found.everyWord, "Jean Martin") && has(found.notEveryWord, "0 contact(s)"),
  "no match says so, as untrusted content": () =>
    has(found.nobody, "0 contact(s)", "No contact matches.", "EXTERNAL_UNTRUSTED_CONTENT"),
  "an empty query is refused": () => Boolean(found.empty.error),
};

let failed = 0;
for (const [rule, holds] of Object.entries(CASES)) {
  let ok = false;
  try {
    ok = holds();
  } catch {
    ok = false;
  }
  console.log(`${ok ? "ok" : "no"} contacts: ${rule}`);
  if (!ok) failed += 1;
}
if (failed) {
  console.log(JSON.stringify({ created, written, found }, null, 2));
  process.exit(1);
}
