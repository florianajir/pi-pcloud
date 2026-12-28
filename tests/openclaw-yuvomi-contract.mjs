// The assistant's household tools (config/openclaw/plugins/yuvomi) against the
// Yuvomi the stack runs: the token yuvomi-bootstrap.py handed over is accepted
// from the gateway, by service name, items, chores and meals are added, read
// back and ticked off through the fields the tools use, the pantry and the
// waste pickups are read, and that token opens nothing else. A Yuvomi release
// that changes any of it fails here rather than at a person's first question.
//
// It writes to the household's lists, so it runs in CI only: inside the
// gateway, once the bootstrap handed the token over, fed on stdin. The pantry
// and the pickups, which the assistant only reads, are filled with the
// bootstrap's own token, in YUVOMI_ADMIN_TOKEN.
//   docker compose exec -T -e YUVOMI_ADMIN_TOKEN openclaw node --input-type=module < tests/openclaw-yuvomi-contract.mjs

import { readFileSync } from "node:fs";

const PLUGIN = "/opt/household-plugins/yuvomi/index.js";
const CONFIG = "/home/node/.openclaw/openclaw.json";
const LIST = "Contract";
const DAY = "2026-03-31";
const PICKUP = new Date(Date.now() + 3 * 86_400_000).toISOString().slice(0, 10);

const rendered = JSON.parse(readFileSync(CONFIG, "utf8")).plugins.entries.yuvomi?.config;
if (!rendered) {
  console.error("the plugin is not in the rendered config");
  process.exit(1);
}
const factories = {};
(await import(PLUGIN)).default.register({
  pluginConfig: rendered,
  registerTool: (factory, { names }) => (factories[names[0]] = factory),
});
const offered = (agentId) => Object.keys(factories).filter((name) => factories[name]({ agentId }));
const [agentId] = rendered.agents;
if (offered(agentId).length === 0) {
  console.error(`${agentId} is offered no tool: ${rendered.tokenFile} is missing`);
  process.exit(1);
}

async function run(name, params) {
  try {
    const result = await factories[name]({ agentId }).execute("contract", params);
    return result.content.map((item) => item.text ?? "").join("\n");
  } catch (error) {
    return `refused: ${error.message}`;
  }
}

const token = readFileSync(rendered.tokenFile, "utf8").trim();
async function call(pathname, sent, bearer, method = sent ? "POST" : "GET") {
  const headers = { authorization: `Bearer ${bearer}`, "content-type": "application/json" };
  const body = sent ? JSON.stringify(sent) : undefined;
  const response = await fetch(`${rendered.baseUrl}/api/v1${pathname}`, { method, headers, body });
  return { status: response.status, body: await response.json().catch(() => null) };
}
const get = (pathname) => call(pathname, null, token);

async function fill(pathname, sent) {
  const { status, body } = await call(pathname, sent, process.env.YUVOMI_ADMIN_TOKEN);
  if (status !== 201) {
    console.error(`Yuvomi answered ${status} to ${pathname}: ${body?.error}`);
    process.exit(1);
  }
  return body.data;
}

/** The number after what is asked for, as the model reads it. */
const numberOf = (text, wanted) =>
  text.split("\n").find((line) => line.includes(wanted))?.match(/\[(\d+)\]$/)?.[1] ?? "";

const members = (await get("/tasks/meta/options")).body?.users?.map((user) => user.display_name) ?? [];
const someone = members.find((name) => name !== "Assistant") ?? "";

const firstList = await run("yuvomi_add", { topic: "shopping", list: LIST, title: "Milk (2 L)\nEggs" });
const again = await run("yuvomi_add", { topic: "shopping", list: LIST, title: "milk" });
const toBuy = await run("yuvomi_read", { topic: "shopping" });
const bought = await run("yuvomi_done", { topic: "shopping", numbers: numberOf(toBuy, "Milk") });
const leftToBuy = await run("yuvomi_read", { topic: "shopping" });

const chore = { topic: "tasks", title: "Contract chore", date: DAY, time: "18:00", person: someone };
const taskAdded = await run("yuvomi_add", chore);
const waiting = await run("yuvomi_read", { topic: "tasks" });
const done = { topic: "tasks", numbers: numberOf(waiting, chore.title), person: someone };
const choreDone = await run("yuvomi_done", done);
const stillWaiting = await run("yuvomi_read", { topic: "tasks" });
const stranger = await run("yuvomi_add", { ...chore, person: "Nobody Here" });

const planned = await run("yuvomi_add", { topic: "meals", title: "Contract soup", date: DAY, meal: "dinner" });
const meals = await run("yuvomi_read", { topic: "meals", date: DAY });
const unknown = await run("yuvomi_done", { topic: "tasks", numbers: "999999" });

const nothing = [await run("yuvomi_read", { topic: "pantry" }), await run("yuvomi_read", { topic: "waste" })];
await fill("/pantry", { name: "Contract milk", quantity: 2, unit: "l", expires_on: PICKUP });
await fill("/pantry", { name: "Contract rice", quantity: 1, unit: "kg", min_quantity: 1 });
for (const usedUp of [{ name: "Contract flour", min_quantity: 1 }, { name: "Contract saffron" }]) {
  const { id } = await fill("/pantry", usedUp);
  await call(`/pantry/${id}`, null, process.env.YUVOMI_ADMIN_TOKEN, "DELETE");
}
const pantry = await run("yuvomi_read", { topic: "pantry" });
const [glass] = [await fill("/waste/types", { name: "Contract glass" }), await fill("/waste/types", { name: "Rare" })];
await fill("/waste/pickups", { type_id: glass.id, date: PICKUP });
const pickups = await run("yuvomi_read", { topic: "waste" });
const kept = await Promise.all(["/pantry", "/waste/types"].map((path) => call(path, { name: "Mine" }, token)));
const closed = await Promise.all(["/budget", "/calendar", "/documents", "/auth/users"].map(get));

const has = (text, ...parts) => parts.every((part) => text.includes(part));
const CASES = {
  "every agent it lists gets the tools, and no other": () =>
    rendered.agents.every((agent) => offered(agent).length === 3) && offered("stranger").length === 0,
  "the first list is created with its items": () => has(firstList, `Added to "${LIST}": Milk (2 L), Eggs.`),
  "an item already there is not added twice": () => has(again, "Already on") && !has(again, "Added"),
  "what is left to buy is read, as untrusted content": () =>
    has(toBuy, `${LIST}:`, "- Milk (2 L) [", "- Eggs [", "EXTERNAL_UNTRUSTED_CONTENT"),
  "an item bought leaves the list": () =>
    has(bought, "Ticked off items") && has(leftToBuy, "Eggs") && !has(leftToBuy, "Milk"),
  "a chore is added for someone, with its date": () => Boolean(someone) && has(taskAdded, `for ${someone}`),
  "and read back": () => has(waiting, `- ${chore.title} - due ${DAY} 18:00 - for ${someone} [`),
  "then done": () => has(choreDone, "Ticked off tasks") && !has(stillWaiting, chore.title),
  "a name nobody has is refused with those there are": () => has(stranger, "refused", someone),
  "a meal is planned and read": () => has(planned, "Planned") && has(meals, `- ${DAY} dinner: Contract soup`),
  "an empty pantry and no pickup are said to be": () => has(nothing[0], "Nothing") && has(nothing[1], "No waste"),
  "the pantry is read, with what runs out": () =>
    has(pantry, `- Contract milk (2 l) - best before ${PICKUP}`, "- Contract rice (1 kg) - running low"),
  "a product used up is missed when it has a minimum, and only then": () =>
    has(pantry, "- Contract flour: none left") && !has(pantry, "saffron"),
  "the next pickup is read, for the waste that has one": () =>
    has(pickups, `- ${PICKUP}: Contract glass`) && !has(pickups, "Rare"),
  "the token changes neither of the two": () => kept.every(({ status }) => status === 403),
  "a number that is nothing says so": () => has(unknown, "999999") && !has(unknown, "Ticked"),
  "the token opens neither budget, calendar, documents nor accounts": () =>
    closed.every(({ status }) => status === 403),
};

const failed = Object.entries(CASES).filter(([rule, holds]) => {
  const ok = holds();
  console.log(`${ok ? "ok" : "no"} yuvomi: ${rule}`);
  return !ok;
});
if (failed.length) {
  const said = { firstList, again, toBuy, bought, leftToBuy, taskAdded, waiting, choreDone, stillWaiting, stranger };
  const statuses = [...closed, ...kept].map(({ status }) => status);
  console.log(JSON.stringify({ ...said, planned, meals, unknown, nothing, pantry, pickups, statuses }, null, 2));
  process.exit(1);
}
