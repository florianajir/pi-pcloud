// The workflow config/n8n/bank-to-yuvomi.json, published in the pinned n8n
// against the Yuvomi and the ntfy the stack runs, with a stand-in for Enable
// Banking. Dependabot merges their bumps on a green build, and nothing else
// executes the template: a release that changes a node, an expression or an
// endpoint it uses fails here rather than one morning.
//
// Three things differ from the file: the settings, Enable Banking's address, and
// a webhook that starts what the schedule does. Its Code nodes run in n8n's own
// runner, not n8n-runners.
//
// It writes into Yuvomi, so it runs in CI only: in a container of n8n's image,
// fed on stdin. See the step in .github/workflows/ci.yml.

import { spawn } from "node:child_process";
import { generateKeyPairSync, verify } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import http from "node:http";
import { setTimeout as sleep } from "node:timers/promises";

const YUVOMI = "http://yuvomi:3000/api/v1/budget";
const N8N = "http://127.0.0.1:5678";
const BANKING_PORT = 8080;
const CONNECT_URL = `${process.env.N8N_WEBHOOK_URL}webhook/bank-to-yuvomi`;
const APPLICATION_ID = "00000000-0000-4000-8000-000000000000";
const RUN = Date.now();
const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const day = (ago) => new Date(RUN - ago * 86_400_000).toISOString().slice(0, 10);

const CASES = [];
const reads = [];
let log = "";

function report(error) {
  for (const [rule, holds] of CASES) console.log(`${holds ? "ok" : "no"} n8n: ${rule}`);
  const failed = error || CASES.some(([, holds]) => !holds);
  if (failed) console.log(log.slice(-6000), JSON.stringify(reads), error ?? "");
  process.exit(failed ? 1 : 0);
}
process.on("uncaughtException", report);

// --- Enable Banking ----------------------------------------------------------

const held = { current: [], savings: [] };
let asked;
let sessions = 0;
let ended = false;
let lists = 0;
let references = 0;

function transaction(name, amount, ago, extra = {}) {
  references += 1;
  return {
    entry_reference: `reference-${references}`,
    transaction_amount: { currency: "EUR", amount: String(Math.abs(amount)) },
    credit_debit_indicator: amount < 0 ? "DBIT" : "CRDT",
    [amount < 0 ? "creditor" : "debtor"]: { name },
    status: "BOOK",
    booking_date: day(ago),
    remittance_information: [`CARD ${name}`],
    ...extra,
  };
}

function signed(request) {
  const [header, claims, signature] = (request.headers.authorization ?? "").replace("Bearer ", "").split(".");
  if (!signature || !verify("RSA-SHA256", `${header}.${claims}`, publicKey, Buffer.from(signature, "base64url"))) return false;
  const [{ alg, kid }, { iss, aud, iat, exp }] = [header, claims].map((part) => JSON.parse(Buffer.from(part, "base64url")));
  const names = [alg, kid, iss, aud].join() === ["RS256", APPLICATION_ID, "enablebanking.com", "api.enablebanking.com"].join();
  return names && exp > iat && exp - iat <= 86_400;
}

async function bodyOf(request) {
  let body = "";
  for await (const chunk of request) body += chunk;
  return JSON.parse(body);
}

async function enableBanking(request) {
  if (!signed(request)) return [401, { code: 401, error: "UNAUTHORIZED_ACCESS", message: "Unauthorized access" }];
  const url = new URL(request.url, "https://api.enablebanking.com");
  const route = `${request.method} ${url.pathname}`;
  if (route === "POST /auth") {
    asked = await bodyOf(request);
    return [200, { url: `https://bank.example.com/?state=${asked.state}`, authorization_id: "contract" }];
  }
  if (route === "POST /sessions") {
    if ((await bodyOf(request)).code !== "contract-code") return [422, { code: 422, error: "WRONG_AUTHORIZATION_CODE" }];
    sessions += 1;
    ended = false;
    // A new session names the same accounts anew; only their hash stays.
    const account = (name, iban) => ({
      uid: `${name}-${sessions}`, name, account_id: { iban }, identification_hash: `hash-of-${name}`,
    });
    const accounts = [account("current", "FR7600000000000000000001234"), account("savings", "FR7600000000000000000005678")];
    return [200, { session_id: "contract", access: asked.access, accounts }];
  }
  const [, name, session] = /^GET \/accounts\/(\w+)-(\d+)\/transactions$/.exec(route) ?? [];
  if (held[name] && Number(session) === sessions) {
    if (ended) return [401, { code: 401, error: "EXPIRED_SESSION", message: "Session is expired" }];
    reads.push({ name, ...Object.fromEntries(url.searchParams) });
    // One per page, after an empty one: the API says that a page may be empty.
    const page = Number(url.searchParams.get("continuation_key") ?? 0);
    const more = page < held[name].length;
    if (!more) lists += 1;
    return [200, { transactions: page ? [held[name][page - 1]] : [], continuation_key: more ? String(page + 1) : null }];
  }
  throw new Error(`Enable Banking has no stand-in for ${route}`);
}

const server = http.createServer(async (request, response) => {
  const [status, body] = await enableBanking(request);
  response.writeHead(status, { "content-type": "application/json" });
  response.end(JSON.stringify(body));
});
await new Promise((resolve) => server.listen(BANKING_PORT, resolve));

// --- n8n, Yuvomi and ntfy ----------------------------------------------------

function start(...args) {
  const child = spawn("n8n", args, { stdio: ["ignore", "pipe", "pipe"] });
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (chunk) => (log += chunk));
  return new Promise((resolve) => child.on("close", resolve));
}

async function n8n(...args) {
  const code = await start(...args);
  if (code !== 0) throw new Error(`n8n ${args[0]} exited ${code}`);
}

async function until(holds, what) {
  for (let tries = 0; tries < 80; tries += 1) {
    if (await holds()) return;
    await sleep(500);
  }
  throw new Error(`${what}: not after 40 seconds`);
}

async function open(path) {
  const response = await fetch(`${N8N}/webhook/${path}`, { redirect: "manual" });
  return { status: response.status, location: response.headers.get("location"), text: await response.text() };
}

const run = () => open("contract-run");

/** The Connect address: to the bank, or back from it with what it answers. */
async function connect(answer = "") {
  const page = await open(`bank-to-yuvomi${answer}`);
  // It answers before its run ends, which is when n8n saves what it remembers.
  await sleep(1000);
  return page;
}

/** Back with an access, until the import that follows has read both accounts. */
async function fromBank() {
  const before = lists;
  const page = await connect(`?code=contract-code&state=${asked.state}`);
  await until(() => lists >= before + 2, "both accounts read");
  await sleep(1000);
  return page;
}

async function notifications() {
  const headers = { authorization: `Bearer ${process.env.NTFY_TOKEN}` };
  const response = await fetch(`http://ntfy/monitoring/json?poll=1&since=${Math.floor(RUN / 1000)}`, { headers });
  if (!response.ok) throw new Error(`ntfy: ${response.status} ${await response.text()}`);
  const messages = (await response.text()).split("\n").filter(Boolean).map((line) => JSON.parse(line));
  return messages.filter(({ title }) => title === "Bank import");
}

/** A run that has to fail, with what it then told the administrators. */
async function failingRun() {
  const before = (await notifications()).length;
  const { status } = await run();
  await until(async () => (await notifications()).length > before, "a notification");
  return { status, ...(await notifications()).at(-1) };
}

async function yuvomi(path, body) {
  const response = await fetch(`${YUVOMI}${path}`, {
    method: body ? "POST" : "GET",
    headers: { authorization: `Bearer ${process.env.YUVOMI_TOKEN}`, "content-type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`Yuvomi, ${path}: ${response.status} ${await response.text()}`);
  return (await response.json()).data;
}

async function entriesOf(account) {
  const months = new Set([day(0), day(20)].map((date) => date.slice(0, 7)));
  const lists = await Promise.all([...months].map((month) => yuvomi(`?month=${month}&account_id=${account.id}`)));
  return lists.flat().sort((a, b) => a.title.localeCompare(b.title));
}

const inShort = (entries) => entries.map(({ title, amount }) => `${title} ${amount}`).join(", ");

const current = await yuvomi("/accounts", { name: `Contract current ${RUN}` });
const savings = await yuvomi("/accounts", { name: `Contract savings ${RUN}` });
// Not the household's language, which is what Yuvomi answers in by itself.
const LANGUAGE = "de";
const categories = await yuvomi(`/categories?lang=${LANGUAGE}`);
const [ruled, spent] = categories.filter(({ type }) => type === "expense").slice(-2);
// Not the first one, which Yuvomi puts by itself.
const part = ruled.subcategories.at(-1);
const received = categories.findLast(({ type }) => type === "income");

const template = readFileSync("/workflow.json", "utf8");
const workflow = JSON.parse(template.replaceAll("https://api.enablebanking.com", `http://127.0.0.1:${BANKING_PORT}`));
workflow.id = String(RUN);
workflow.nodes.find(({ name }) => name === "Settings").parameters.jsonOutput = JSON.stringify({
  applicationId: APPLICATION_ID,
  bank: { name: "Contract Bank", country: "FR" },
  consentDays: 180,
  since: day(20),
  currency: "EUR",
  accounts: [{ lastFour: "5678", yuvomiAccount: savings.name }, { lastFour: "1234", yuvomiAccount: current.name }],
  language: LANGUAGE,
  categories: [{ words: ["florist", "GROCER"], category: `${ruled.label} > ${part.label}` }],
  otherwise: { spent: spent.label, received: received.label },
});
workflow.nodes.push({
  id: "now", name: "Now", type: "n8n-nodes-base.webhook", typeVersion: 2, position: [0, 0], webhookId: "contract-run",
  parameters: { path: "contract-run", responseMode: "responseNode", options: {} },
});
workflow.connections.Now = workflow.connections["Every morning"];
const bearer = (id, name, token) => ({ id, name, type: "httpHeaderAuth", data: { name: "Authorization", value: `Bearer ${token}` } });
const key = { keyType: "pemKey", privateKey: privateKey.export({ type: "pkcs8", format: "pem" }), algorithm: "RS256" };
const credentials = [
  { id: "contract-bank", name: "Enable Banking key", type: "jwtAuth", data: key },
  bearer("contract-yuvomi", "Yuvomi API token", process.env.YUVOMI_TOKEN),
  bearer("contract-ntfy", "ntfy access token", process.env.NTFY_TOKEN),
];

start("start").then((code) => report(new Error(`n8n stopped: ${code}`)));
await until(() => fetch(`${N8N}/healthz/readiness`).then(({ ok }) => ok, () => false), "n8n ready");
// Only a started n8n creates the key that encrypts credentials, and it takes in
// what the command line publishes.
for (const [kind, content] of Object.entries({ credentials, workflow })) {
  writeFileSync(`/tmp/${kind}.json`, JSON.stringify(content));
  await n8n(`import:${kind}`, `--input=/tmp/${kind}.json`);
}
await n8n("publish:workflow", `--id=${workflow.id}`);
await until(async () => (await run()).status !== 404, "the workflow published");

// --- One bank, from its connection to the renewal ----------------------------

const early = await failingRun();
CASES.push(["before a bank is connected, a run fails and says so", early.status === 500 && early.message.startsWith("No bank is connected")]);

held.savings = [transaction("Interest", 4, 4), transaction("Withdrawal", -30, 4)];
held.current = [
  transaction("Grocer", -12.5, 2),
  transaction("Bakery", -3.2, 2),
  transaction("Bakery", -3.2, 2),
  transaction("Kiosk", -2, 1, { entry_reference: null }),
  transaction("Kiosk", -2, 1, { entry_reference: null }),
  transaction("Employer", 1500, 15),
  transaction("Abroad", -12, 6, { transaction_amount: { currency: "USD", amount: "12" } }),
  transaction("Pending", -9, 0, { status: "PDNG" }),
  transaction("Too old", -9, 25),
  transaction("", -7, 3, { creditor: null, remittance_information: ["DIRECT DEBIT"] }),
];
const IMPORTED = "Abroad (-12 USD) 0, Bakery -3.2, Bakery -3.2, DIRECT DEBIT -7, Employer 1500, Grocer -12.5, Kiosk -2, Kiosk -2";

const toBank = await connect();
const forged = await open("bank-to-yuvomi?code=contract-code&state=forged");
CASES.push(["an answer to another request opens no session", forged.status === 500 && sessions === 0]);
const lure = "Someone else wrote this";
await open(`bank-to-yuvomi?error=access_denied&error_description=${encodeURIComponent(lure)}`);
const cancelled = await connect(`?error=access_denied&error_description=Cancelled&state=${asked.state}`);
const back = await fromBank();
CASES.push(
  ["the Connect address leads to the bank's page", toBank.status < 400 && toBank.location === `https://bank.example.com/?state=${asked.state}`],
  ["  for the bank of the settings, to come back to that address", asked.aspsp.name === "Contract Bank" && asked.redirect_url === CONNECT_URL],
  ["  which then names the accounts", back.status === 200 && back.text.includes("current, 1234") && back.text.includes("savings, 5678")],
);
await until(async () => (await entriesOf(current)).length >= 8, "the first import");
await sleep(1000);
const first = await entriesOf(current);
const entryOf = (title) => first.find((entry) => entry.title === title);
const categoryOf = (title) => entryOf(title)?.category;
CASES.push(
  ["the import follows, with the booked transactions since the date set, equal ones included", inShort(first) === IMPORTED],
  ["  the other account's in its own", inShort(await entriesOf(savings)) === "Interest 4, Withdrawal -30"],
  ["  each in the category and subcategory of its rule", categoryOf("Grocer") === ruled.key && entryOf("Grocer").subcategory === part.key],
  ["  or in the one for the rest", categoryOf("Bakery") === spent.key && categoryOf("Abroad (-12 USD)") === spent.key && categoryOf("Employer") === received.key],
);

const second = await run();
CASES.push(["a second run adds nothing", second.status === 200 && inShort(await entriesOf(current)) === IMPORTED]);

held.current.unshift(transaction("Bakery", -3.2, 2), transaction("Kiosk", -2, 1, { entry_reference: null }));
await run();
const GROWN = IMPORTED.replace("Bakery -3.2", "Bakery -3.2, Bakery -3.2").replace("Kiosk -2", "Kiosk -2, Kiosk -2");
CASES.push(
  ["a third purchase equal to two others is added, once", inShort(await entriesOf(current)) === GROWN],
  ["  by a run that reads the last days alone", reads[0].date_from === day(20) && reads.at(-1).date_from === day(10)],
);

ended = true;
const over = await failingRun();
CASES.push(["when the authorization ends, ntfy gives the address that renews it", over.click === CONNECT_URL]);
await connect();
await fromBank();
const renewed = await run();
CASES.push(["  and the import then goes on where it was", renewed.status === 200 && sessions === 2 && inShort(await entriesOf(current)) === GROWN]);

held.current.unshift(transaction("Impossible", -1, 0, { booking_date: "9999-99-99" }), transaction("Florist", -20, 0));
const refused = await failingRun();
await run();
const florists = (await entriesOf(current)).filter(({ title }) => title === "Florist");
CASES.push(
  ["a transaction that Yuvomi refuses fails the run", refused.status === 500 && refused.message.startsWith("Yuvomi did not take 1 transaction")],
  ["  the others are added, and not again by the next run", florists.length === 1],
);
const said = (await notifications()).map(({ message }) => message);
CASES.push(
  ["a refusal at the bank is notified", cancelled.status === 500 && said.some((message) => message.startsWith("The bank gave no access: Cancelled"))],
  ["  but not the text of an answer nobody asked for", !said.some((message) => message.includes(lure))],
);
report();
