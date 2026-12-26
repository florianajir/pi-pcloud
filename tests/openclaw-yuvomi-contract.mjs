// The assistant's household tools (config/openclaw/plugins/yuvomi) against the
// Yuvomi the stack runs: the token yuvomi-bootstrap.py handed over is accepted
// from the gateway, by service name, items, chores and meals are added, read
// back and ticked off through the fields the tools use, and that token opens
// nothing else. A Yuvomi release that changes any of it fails here rather than
// at a person's first question.
//
// It writes to the household's lists, so it runs in CI only: inside the
// gateway, once the bootstrap handed the token over, fed on stdin.
//   docker compose exec -T openclaw node --input-type=module < tests/openclaw-yuvomi-contract.mjs

import { readFileSync } from "node:fs";

const PLUGIN = "/opt/household-plugins/yuvomi/index.js";
const CONFIG = "/home/node/.openclaw/openclaw.json";
const LIST = "Contract";
const DAY = "2026-03-31";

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
async function get(pathname) {
  const headers = { authorization: `Bearer ${token}` };
  const response = await fetch(`${rendered.baseUrl}/api/v1${pathname}`, { headers });
  return { status: response.status, body: await response.json().catch(() => null) };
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
  const statuses = closed.map(({ status }) => status);
  console.log(JSON.stringify({ ...said, planned, meals, unknown, statuses }, null, 2));
  process.exit(1);
}
