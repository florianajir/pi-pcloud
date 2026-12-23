// The workflow config/n8n/google-drive-to-paperless.json, run by the pinned
// n8n against the Paperless the stack runs, with a stand-in for Google Drive.
// Dependabot merges the bumps of both on a green build, and nothing else
// executes the template: a release that changes a node, an expression or an
// endpoint it uses fails here rather than at the next poll.
//
// Three things differ from the file: the folders, a manual trigger beside the
// schedule (`n8n execute` needs one), and one document per page, so that the
// pagination runs. Its Code node runs in n8n's own runner, not n8n-runners.
//
// It writes into Paperless and into n8n's volume, so it runs in CI only: in a
// container of n8n's image where www.googleapis.com is the loopback address,
// fed on stdin. See the step in .github/workflows/ci.yml.

import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import https from "node:https";

const PAPERLESS = "http://paperless:8000/api";
const HEADERS = {
  authorization: `Token ${process.env.PAPERLESS_TOKEN}`,
  accept: "application/json; version=10",
  "content-type": "application/json",
};
const DRIVE_TOKEN = "contract-drive-token";
// The template waits up to 30 minutes for a task status it does not know. Two
// polls at this limit still end, with n8n's output, before the CI step does.
const N8N_MS = 100_000;
const RUN = Date.now();
// A new one each time: n8n keeps what a workflow remembers between polls.
const WORKFLOW_ID = String(RUN);

const FOLDERS = [
  { name: "Inbox", folderId: "contract-inbox", mode: "move", backfill: true },
  { name: "Archive", folderId: "contract-archive", mode: "keep", backfill: true },
  { name: "Later", folderId: "contract-later", mode: "keep", backfill: false },
];

// --- Google Drive ------------------------------------------------------------

const drive = new Map();
const unexpected = [];

function put(id, folderId, text, extra = {}) {
  const content = Buffer.from(`${text} ${RUN}\n`);
  drive.set(id, { id, folderId, content, trashed: false, downloads: 0, ...drive.get(id), ...extra, content });
}

const checksum = (content) => createHash("sha256").update(content).digest("hex");
const fileId = (id) => `${id}-${RUN}`;

function listing(query) {
  const folderId = /'([^']+)' in parents/.exec(query.get("q"))?.[1];
  const untrashed = query.get("q")?.includes("trashed = false");
  const files = [...drive.values()].filter((file) => file.folderId === folderId && !(untrashed && file.trashed));
  // One file per page, and as Google does, only the fields asked for.
  const page = Number(query.get("pageToken") ?? 0);
  const fields = query.get("fields") ?? "";
  const everything = fields.includes("files(*)");
  return {
    files: files.slice(page, page + 1).map((file) => ({
      id: fileId(file.id),
      name: `${file.id}.txt`,
      mimeType: "text/plain",
      ...(everything && { parents: [file.folderId], sha256Checksum: checksum(file.content) }),
    })),
    ...(files.length > page + 1 && fields.includes("nextPageToken") && { nextPageToken: String(page + 1) }),
  };
}

async function answer(request) {
  const url = new URL(request.url, "https://www.googleapis.com");
  if (request.headers.authorization !== `Bearer ${DRIVE_TOKEN}`) return [401, {}];
  if (request.method === "GET" && url.pathname === "/drive/v3/files") return [200, listing(url.searchParams)];
  const file = [...drive.values()].find((known) => url.pathname === `/drive/v3/files/${fileId(known.id)}`);
  if (file && request.method === "GET") {
    if (url.searchParams.get("alt") !== "media") return [200, { name: `${file.id}.txt`, mimeType: "text/plain" }];
    file.downloads += 1;
    return file.broken ? [403, { error: { code: 403, message: "refused" } }] : [200, file.content];
  }
  if (file && request.method === "PATCH") {
    let body = "";
    for await (const chunk of request) body += chunk;
    file.trashed = JSON.parse(body).trashed === true;
    return [200, { id: fileId(file.id) }];
  }
  unexpected.push(`${request.method} ${url.pathname}`);
  return [404, {}];
}

const server = https.createServer({ cert: readFileSync("/tls/cert"), key: readFileSync("/tls/key") }, async (request, response) => {
  const [status, body] = await answer(request);
  const raw = Buffer.isBuffer(body);
  response.writeHead(status, { "content-type": raw ? "text/plain" : "application/json" });
  response.end(raw ? body : JSON.stringify(body));
});
await new Promise((resolve) => server.listen(443, resolve));

// --- n8n and Paperless -------------------------------------------------------

function n8n(...args) {
  return new Promise((resolve) => {
    const child = spawn("n8n", args, { stdio: ["ignore", "pipe", "pipe"], timeout: N8N_MS, killSignal: "SIGKILL" });
    let output = "";
    for (const stream of [child.stdout, child.stderr]) stream.on("data", (chunk) => (output += chunk));
    child.on("close", (code, signal) => resolve({ code: code ?? signal, output }));
  });
}

async function setUp(command, name, value) {
  const file = `/tmp/${name}.json`;
  writeFileSync(file, JSON.stringify(value));
  const { code, output } = await n8n(command, `--input=${file}`);
  if (code !== 0) throw new Error(`n8n ${command} exited ${code}: ${output.slice(-1500)}`);
}

async function paperless(pathname, init) {
  const response = await fetch(`${PAPERLESS}${pathname}`, { headers: HEADERS, ...init });
  if (!response.ok) throw new Error(`${init?.method ?? "GET"} ${pathname}: ${response.status} ${await response.text()}`);
  return response.json();
}

function workflow() {
  const template = JSON.parse(readFileSync("/workflow.json", "utf8"));
  const parameters = (name) => template.nodes.find((node) => node.name === name).parameters;
  parameters("Folders").jsonOutput = JSON.stringify({ folders: FOLDERS });
  parameters("Paperless documents").queryParameters.parameters.find(({ name }) => name === "page_size").value = "1";
  template.nodes.push({ id: "manual", name: "Manual", type: "n8n-nodes-base.manualTrigger", typeVersion: 1, position: [0, 0], parameters: {} });
  template.connections.Manual = template.connections["Every 15 minutes"];
  return { ...template, id: WORKFLOW_ID };
}

/** What Paperless holds: every content's checksum, and each Drive file's own document. */
async function archive(field) {
  const { results } = await paperless("/documents/?fields=id,custom_fields,versions&page_size=1000");
  return {
    has: (id) => results.some((doc) => doc.versions.some((version) => version.checksum === checksum(drive.get(id).content))),
    documentOf: (id) => results.filter((doc) => doc.custom_fields.some((value) => value.field === field.id && value.value === fileId(id))),
  };
}

// --- Two polls ---------------------------------------------------------------

const [field] = (await paperless("/custom_fields/?name__iexact=Google%20Drive%20file%20ID")).results;
const linked =
  field ??
  (await paperless("/custom_fields/", {
    method: "POST",
    body: JSON.stringify({ name: "Google Drive file ID", data_type: "string" }),
  }));

await setUp("import:credentials", "credentials", [
  {
    id: "contract-paperless",
    name: "Paperless API token",
    type: "httpHeaderAuth",
    data: { name: "Authorization", value: HEADERS.authorization },
  },
  {
    id: "contract-drive",
    name: "Google Drive",
    type: "googleDriveOAuth2Api",
    data: { clientId: "contract", clientSecret: "contract", oauthTokenData: { access_token: DRIVE_TOKEN, token_type: "Bearer" } },
  },
]);
await setUp("import:workflow", "workflow", workflow());

put("scan", "contract-inbox", "A scanned invoice");
put("copy", "contract-inbox", "A scanned invoice");
put("letter", "contract-archive", "A letter nobody edits");
put("note", "contract-archive", "A note, first draft");
put("old", "contract-later", "A file from before the first poll");
put("binned", "contract-archive", "A file already in the Drive trash", { trashed: true });
const first = await n8n("execute", `--id=${WORKFLOW_ID}`);
const before = await archive(linked);
const firstNote = before.documentOf("note")[0]?.id;

const CASES = [
  ["the first poll succeeds", first.code === 0],
  ["a file in a move folder is imported, then trashed in Drive", before.has("scan") && drive.get("scan").trashed],
  ["  its duplicate is trashed too, with no second document", drive.get("copy").trashed && before.documentOf("copy").length === 0],
  ["a file in a keep folder is imported and stays in Drive", before.has("note") && !drive.get("note").trashed],
  ["  its document carries the Drive file ID", before.documentOf("note").length === 1],
  ["a file in the Drive trash is left out", !before.has("binned") && drive.get("binned").downloads === 0],
  ["without backfill, a file already there is left out", !before.has("old") && drive.get("old").downloads === 0],
];

put("note", "contract-archive", "A note, second draft");
put("new", "contract-later", "A file dropped after the first poll");
put("refused", "contract-archive", "A file Drive refuses to serve", { broken: true });
const second = await n8n("execute", `--id=${WORKFLOW_ID}`);
const after = await archive(linked);
// From the first file on: the output also quotes the expression behind the message.
const left = /Left in Drive: (\w+\/[^"\n]*)/.exec(second.output)?.[1] ?? "";

CASES.push(
  ["an edited file becomes a version of the same document", after.has("note") && after.documentOf("note")[0]?.id === firstNote],
  ["a file whose content Paperless holds is not downloaded again", drive.get("letter").downloads === 1],
  ["without backfill, a later file is imported, the first still left out", after.has("new") && !after.has("old")],
  [
    "a refused download fails the poll, naming that file alone",
    second.code !== 0 && left.startsWith("Archive/refused.txt (") && left.split(".txt (").length === 2,
  ],
  ["Drive got no request the stand-in does not know", unexpected.length === 0],
);
server.close();

let failed = 0;
for (const [rule, holds] of CASES) {
  console.log(`${holds ? "ok" : "no"} n8n: ${rule}`);
  if (!holds) failed += 1;
}
if (failed) {
  const state = [...drive.values()].map(({ id, trashed, downloads }) => ({ id, trashed, downloads }));
  console.log(JSON.stringify({ unexpected, drive: state }, null, 2));
  for (const [name, { code, output }] of Object.entries({ first, second })) {
    console.log(`--- the ${name} poll exited ${code}\n${output.slice(-4000)}`);
  }
  process.exit(1);
}
