// The assistant's document tools (config/openclaw/plugins/paperless) against
// the Paperless the stack runs: the token paperless-bootstrap.py handed over
// is accepted from the gateway, by service name, and a document is found by a
// word of its text and read back, through the API version and fields the
// tools read. A Paperless release that changes them fails here rather than at
// a person's first question.
//
// It uploads a document into the first person's account, so it runs in CI
// only, where that account is a throwaway: inside the gateway, once the
// bootstrap handed the token over, fed on stdin.
//   docker compose exec -T openclaw node --input-type=module < tests/openclaw-paperless-contract.mjs

import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";

const PLUGIN = "/opt/household-plugins/paperless/index.js";
const CONFIG = "/home/node/.openclaw/openclaw.json";
const ACCEPT = "application/json; version=10";
const WORD = `zebracontract${Date.now()}`;
const CONSUME_MS = 180_000;

const rendered = JSON.parse(readFileSync(CONFIG, "utf8")).plugins.entries.paperless?.config;
const agent = rendered && readdirSync(rendered.tokenDir).find((name) => rendered.agents.includes(name));
if (!agent) {
  console.error("no person has a Paperless token, or the plugin is not in the rendered config");
  process.exit(1);
}
const token = readFileSync(path.join(rendered.tokenDir, agent), "utf8").trim();
const headers = { authorization: `Token ${token}`, accept: ACCEPT };

async function api(pathname, init = {}) {
  const response = await fetch(`${rendered.baseUrl}/api${pathname}`, { ...init, headers });
  if (!response.ok) throw new Error(`${init.method ?? "GET"} ${pathname}: ${response.status} ${await response.text()}`);
  return response.json();
}

// As a person drops a file: Paperless queues it and answers the task's id.
async function upload() {
  const form = new FormData();
  const text = `Facture d'électricité\nMontant TTC 84,20 EUR\nRéférence ${WORD}\n`;
  form.append("document", new Blob([text], { type: "text/plain" }), "facture.txt");
  form.append("title", "Facture contrat CI");
  const taskId = await api("/documents/post_document/", { method: "POST", body: form });
  const deadline = Date.now() + CONSUME_MS;
  while (Date.now() < deadline) {
    const page = await api(`/tasks/?task_id=${encodeURIComponent(taskId)}`);
    const task = (page.results ?? page)[0];
    if (task?.status?.toLowerCase() === "success") return task.related_document_ids?.[0];
    if (task?.status?.toLowerCase() === "failure") throw new Error(`the upload failed: ${JSON.stringify(task.result_data)}`);
    await new Promise((resolve) => setTimeout(resolve, 3000));
  }
  throw new Error(`the upload was not consumed within ${CONSUME_MS / 1000} s`);
}

const factories = {};
(await import(PLUGIN)).default.register({
  pluginConfig: rendered,
  registerTool: (factory, { names }) => (factories[names[0]] = factory),
});

async function run(name, params) {
  try {
    const result = await factories[name]({ agentId: agent, workspaceDir: "/tmp" }).execute("contract", params);
    return { text: result.content.map((item) => item.text ?? "").join("\n"), details: result.details };
  } catch (error) {
    return { error: String(error.message) };
  }
}

let id;
let uploadError;
try {
  id = await upload();
} catch (error) {
  uploadError = String(error.message);
}
const found = await run("paperless_search", { query: WORD });
const read = id ? await run("paperless_document", { document: String(id) }) : { error: "no document id" };
const missing = await run("paperless_document", { document: "999999" });
const has = (result, ...parts) => !result.error && parts.every((part) => result.text.includes(part));

const CASES = {
  "the gateway's token is accepted, and the upload consumed": () => Boolean(id) && !uploadError,
  // The reply repeats the query, so the excerpt is checked by the word beside it.
  "a word of the text finds the document, with an excerpt and a link": () =>
    has(found, `"Facture contrat CI" (document ${id})`, "Référence", `${rendered.webUrl}/documents/${id}/details`) &&
    found.details.count === 1,
  "the document's text is read back": () => has(read, `(document ${id})`, "84,20 EUR", "EXTERNAL_UNTRUSTED_CONTENT"),
  "a document that is not there says so": () => has(missing, "no document 999999"),
};

let failed = 0;
for (const [rule, holds] of Object.entries(CASES)) {
  let ok = false;
  try {
    ok = holds();
  } catch {
    ok = false;
  }
  console.log(`${ok ? "ok" : "no"} paperless: ${rule}`);
  if (!ok) failed += 1;
}
if (failed) {
  console.log(JSON.stringify({ uploadError, id, found, read, missing }, null, 2));
  process.exit(1);
}
