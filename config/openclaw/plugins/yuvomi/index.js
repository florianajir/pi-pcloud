/**
 * What the household keeps in Yuvomi: its shopping lists, its chores, its
 * meals, its pantry and its waste pickups. yuvomi_read shows them, yuvomi_add
 * adds to the first three, yuvomi_done ticks off what is bought or done.
 *
 * Every agent uses the same token, the family room's included: Yuvomi shares
 * all this with the whole household. It belongs to an account of the
 * assistant's own, so a task someone keeps private stays out of reach, and it
 * opens nothing else: neither the calendar, the budget nor the documents.
 * scripts/yuvomi-bootstrap.py hands it over; it is read at call time, from a
 * directory outside every workspace. No token file, no tool.
 *
 * Every parameter is a plain string: Gemini rejects some JSON-Schema keywords.
 */

import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";

// The envelope OpenClaw wraps web results in, from its plugin SDK, resolved from
// the image's package: a bare import finds no `openclaw` from this directory.
const openclaw = createRequire("/app/package.json");
const ENVELOPE_MODULE = "openclaw/plugin-sdk/security-runtime";
const REQUEST_MS = 30_000;
const MAX_LINES = 100;
const MEALS = ["breakfast", "lunch", "dinner", "snack"];
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const TIME = /^\d{2}:\d{2}$/;

function textResult(text, details = {}) {
  return { content: [{ type: "text", text }], details };
}

async function wrapUntrusted(text, subject) {
  const { wrapExternalContent } = await import(openclaw.resolve(ENVELOPE_MODULE));
  return wrapExternalContent(text, { source: "unknown", subject });
}

const given = (params, name) => String(params?.[name] ?? "").trim();
const sameName = (a, b) => a.trim().toLowerCase() === b.trim().toLowerCase();
const quoted = (names) => names.map((name) => `"${name}"`).join(", ");

function oneOf(params, name, values) {
  const value = given(params, name).toLowerCase();
  if (!values.includes(value)) throw new Error(`"${value}" is not a ${name}: give one of ${values.join(", ")}.`);
  return value;
}

function dateFrom(params, required) {
  const date = given(params, "date");
  if (!date && !required) return "";
  if (!DAY.test(date)) throw new Error(`"${date}" is not a date: give it as 2026-03-31.`);
  return date;
}

class Yuvomi {
  constructor(baseUrl, token) {
    this.baseUrl = String(baseUrl).replace(/\/$/, "");
    this.token = token;
  }

  static async open(config) {
    return new Yuvomi(config.baseUrl, (await readFile(config.tokenFile, "utf8")).trim());
  }

  /** The answer, or null when there is no such list, item or task. */
  async call(method, pathname, body) {
    const response = await fetch(`${this.baseUrl}/api/v1${pathname}`, {
      method,
      headers: { authorization: `Bearer ${this.token}`, "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(REQUEST_MS),
    });
    if (response.status === 401) throw new Error("Yuvomi refused the assistant's token; it may have been revoked.");
    if (response.status === 404) return null;
    if (!response.ok) {
      const { error, reason } = await response.json().catch(() => ({}));
      // With a reason, it is the member's rights that refuse: a new token would not help.
      if (response.status === 403 && !reason) {
        throw new Error("The assistant's token does not open this in Yuvomi: an administrator replaces it (docs/AI.md).");
      }
      const refusal = new Error(`Yuvomi answered ${response.status}${error ? `: ${error}` : ""}`);
      throw Object.assign(refusal, { status: response.status });
    }
    return response.json();
  }

  async lists() {
    return (await this.call("GET", "/shopping")).data;
  }

  /** What is still to buy on a list. */
  async toBuy(list) {
    const items = (await this.call("GET", `/shopping/${list.id}/items`))?.data ?? [];
    return items.filter((item) => !item.is_checked);
  }

  /** The list the family's tasks share with Nextcloud, for people's phones, once Yuvomi is connected to it. */
  async sharedTasks(ending) {
    const { caldav } = (await this.call("GET", "/tasks/sync-targets")).data;
    const list = caldav.find(({ listUrl }) => listUrl.endsWith(ending));
    return list && `caldav:${list.accountId}|${list.listUrl}`;
  }

  /** The member a name means: in full, or by its beginning when only one starts so. */
  async member(name) {
    const { users } = await this.call("GET", "/tasks/meta/options");
    const exact = users.filter((user) => sameName(user.display_name, name));
    const close = users.filter((user) => user.display_name.toLowerCase().startsWith(name.toLowerCase()));
    const [found, another] = exact.length ? exact : close;
    if (found && !another) return found;
    throw new Error(`Nobody in Yuvomi is clearly "${name}": it has ${quoted(users.map((user) => user.display_name))}.`);
  }
}

const READ = {
  async shopping(yuvomi) {
    const lists = await yuvomi.lists();
    const parts = await Promise.all(
      lists.map(async (list) => {
        const items = await yuvomi.toBuy(list);
        const lines = items.map((item) =>
          [`- ${item.name}`, item.quantity && `(${item.quantity})`, item.notes && `- ${item.notes}`, `[${item.id}]`]
            .filter(Boolean)
            .join(" "),
        );
        return [`${list.name}:${lines.length ? "" : " nothing to buy"}`, ...lines];
      }),
    );
    return parts.flat();
  },

  async tasks(yuvomi) {
    const { data } = await yuvomi.call("GET", "/tasks?status=open&status=in_progress");
    return data.flatMap((task) => {
      const facts = [
        `- ${task.title}`,
        task.due_date && `due ${task.due_date}${task.due_time ? ` ${task.due_time}` : ""}`,
        task.assigned_users?.length && `for ${task.assigned_users.map((user) => user.display_name).join(", ")}`,
        task.status === "in_progress" && "in progress",
        task.is_recurring && "repeats",
      ];
      const steps = (task.subtasks ?? []).filter((step) => step.status !== "done");
      return [
        `${facts.filter(Boolean).join(" - ")} [${task.id}]`,
        ...steps.map((step) => `  - ${step.title} [${step.id}]`),
      ];
    });
  },

  async meals(yuvomi, params) {
    const day = dateFrom(params, false);
    const { data } = await yuvomi.call("GET", `/meals${day ? `?week=${day}` : ""}`);
    return data.map((meal) =>
      [`- ${meal.date} ${meal.meal_type}: ${meal.title}`, meal.cook_name && `cooked by ${meal.cook_name}`, meal.notes]
        .filter(Boolean)
        .join(" - "),
    );
  },

  async pantry(yuvomi) {
    const { data, products } = await yuvomi.call("GET", "/pantry");
    const low = products.filter(({ min_quantity: least, total_quantity: left }) => least !== null && left <= least);
    const stock = data.map((item) =>
      [
        `- ${item.name} (${item.quantity}${item.unit ? ` ${item.unit}` : ""})`,
        // In German for the places Yuvomi comes with: only its pages translate them.
        item.location_name && `in ${item.location_name}`,
        item.expires_on && `best before ${item.expires_on}`,
        low.some((product) => product.id === item.product_id) && "running low",
        item.notes,
      ]
        .filter(Boolean)
        .join(" - "),
    );
    // Yuvomi keeps a product nobody stocks any more, or renamed: only a minimum says it is missed.
    const gone = products.filter((product) => product.batch_count === 0 && product.min_quantity > 0);
    return [...stock, ...gone.map((product) => `- ${product.name}: none left`)];
  },

  async waste(yuvomi) {
    const { data } = await yuvomi.call("GET", "/waste/occurrences/next");
    const pickups = data.filter(({ next }) => next).map(({ type, next }) => `- ${next.date_key}: ${type.name}`);
    return pickups.sort();
  },
};

const NOTHING = {
  shopping: "There is no shopping list in Yuvomi yet.",
  tasks: "No task is waiting in Yuvomi.",
  meals: "No meal is planned in Yuvomi that week.",
  pantry: "Nothing is listed in Yuvomi's pantry.",
  waste: "No waste pickup is planned in Yuvomi.",
};

const ADD = {
  async shopping(yuvomi, params) {
    const wanted = given(params, "list");
    const lists = await yuvomi.lists();
    let list = wanted
      ? lists.find((candidate) => sameName(candidate.name, wanted))
      : lists.find((candidate) => candidate.accepts_new_items);
    if (!list && lists.length === 0) {
      if (!wanted) throw new Error("There is no shopping list yet: name the first in list, in the person's language.");
      list = (await yuvomi.call("POST", "/shopping", { name: wanted })).data;
    }
    if (!list) throw new Error(`No shopping list takes this: there are ${quoted(lists.map(({ name }) => name))}.`);
    const there = (await yuvomi.toBuy(list)).map((item) => item.name);
    const [added, skipped] = [[], []];
    for (const line of given(params, "title").split("\n").map((text) => text.trim()).filter(Boolean)) {
      const [, name, quantity] = /^(.+?)\s*\(([^()]+)\)$/.exec(line) ?? [null, line, null];
      if (there.some((other) => sameName(other, name))) {
        skipped.push(name);
        continue;
      }
      await yuvomi.call("POST", `/shopping/${list.id}/items`, { name, quantity });
      there.push(name);
      added.push(line);
    }
    return [
      added.length && `Added to "${list.name}": ${added.join(", ")}.`,
      skipped.length && `Already on "${list.name}", left as they were: ${skipped.join(", ")}.`,
    ];
  },

  async tasks(yuvomi, params, config) {
    const [due, time] = [dateFrom(params, false), given(params, "time")];
    if (time && !(due && TIME.test(time))) throw new Error("A time is given as 18:00, with the date it goes with.");
    const person = given(params, "person");
    const member = person ? await yuvomi.member(person) : null;
    const task = {
      title: given(params, "title"),
      due_date: due || null,
      due_time: time || null,
      sync_target: await yuvomi.sharedTasks(config.taskList),
    };
    const { data } = await yuvomi.call("POST", "/tasks", member ? { ...task, assigned_to: [member.id] } : task);
    const facts = [
      `Added the task "${data.title}" [${data.id}]`,
      due && `due ${due}${time ? ` ${time}` : ""}`,
      member && `for ${member.display_name}`,
    ];
    return [`${facts.filter(Boolean).join(", ")}.`];
  },

  async meals(yuvomi, params) {
    const meal = {
      date: dateFrom(params, true),
      meal_type: oneOf(params, "meal", MEALS),
      title: given(params, "title"),
    };
    await yuvomi.call("POST", "/meals", meal);
    return [`Planned "${meal.title}" for ${meal.meal_type} on ${meal.date}.`];
  },
};

function readTool(config) {
  return {
    name: "yuvomi_read",
    label: "Yuvomi: read the household's lists",
    description:
      "What the household still has to buy (shopping), its chores waiting (tasks: due date, who they are for), " +
      "its meals planned for a week (meals), the food it has in stock (pantry), or the next pickup of each kind of " +
      "waste, to know which bin to take out (waste). The number in brackets is what yuvomi_done takes.",
    parameters: {
      type: "object",
      properties: {
        topic: { type: "string", description: "shopping, tasks, meals, pantry or waste." },
        date: { type: "string", description: "For meals: a day of the week wanted, 2026-03-31. Default: this week." },
      },
      required: ["topic"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const topic = oneOf(params, "topic", Object.keys(READ));
      const lines = await READ[topic](await Yuvomi.open(config), params);
      if (lines.length === 0) return textResult(NOTHING[topic], { count: 0 });
      const more = lines.length > MAX_LINES ? `\nOnly the first ${MAX_LINES} lines; the rest is in Yuvomi.` : "";
      return textResult(
        `From Yuvomi, ${config.webUrl}:${more}\n` +
          (await wrapUntrusted(lines.slice(0, MAX_LINES).join("\n"), `Yuvomi ${topic}`)),
        { count: lines.length },
      );
    },
  };
}

function addTool(config) {
  return {
    name: "yuvomi_add",
    label: "Yuvomi: add to the household's lists",
    description:
      "Add items to the household's shopping list, a chore to its tasks, or a meal to its plan. Everyone in the " +
      "household sees it. A dated event or a reminder is not a task: use the calendar or a reminder.",
    parameters: {
      type: "object",
      properties: {
        topic: { type: "string", description: "shopping, tasks or meals." },
        title: {
          type: "string",
          description: 'The task or the dish. For shopping, an item per line, quantity in parentheses: "Milk (2 L)".',
        },
        list: { type: "string", description: "For shopping: the list's name, when there are several." },
        date: { type: "string", description: "For meals, the day; for tasks, when it is due, if it is: 2026-03-31." },
        time: { type: "string", description: "For tasks: the time it is due, 18:00, with a date." },
        person: { type: "string", description: "For tasks: the name of whoever it is for, if anyone in particular." },
        meal: { type: "string", description: "For meals: breakfast, lunch, dinner or snack." },
      },
      required: ["topic", "title"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const topic = oneOf(params, "topic", Object.keys(ADD));
      if (!given(params, "title")) throw new Error("Say what to add, in title.");
      const said = await ADD[topic](await Yuvomi.open(config), params, config);
      return textResult(said.filter(Boolean).join("\n"));
    },
  };
}

function doneTool(config) {
  return {
    name: "yuvomi_done",
    label: "Yuvomi: tick off the household's lists",
    description: "Tick off items that were bought (shopping) or chores that were done (tasks).",
    parameters: {
      type: "object",
      properties: {
        topic: { type: "string", description: "shopping or tasks." },
        numbers: { type: "string", description: 'The numbers yuvomi_read gave in brackets: "3" or "3, 5".' },
        person: { type: "string", description: "For tasks: the name of whoever did them." },
      },
      required: ["topic", "numbers"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const topic = oneOf(params, "topic", ["shopping", "tasks"]);
      const numbers = given(params, "numbers").split(/[\s,]+/);
      if (!numbers.every((number) => /^\d+$/.test(number))) {
        throw new Error(`"${given(params, "numbers")}" are not numbers yuvomi_read gave.`);
      }
      const yuvomi = await Yuvomi.open(config);
      const person = topic === "tasks" ? given(params, "person") : "";
      const doer = person ? { done_by_user_id: (await yuvomi.member(person)).id } : {};
      const [done, unknown, refused] = [[], [], []];
      for (const number of numbers) {
        try {
          const answer =
            topic === "tasks"
              ? await yuvomi.call("PATCH", `/tasks/${number}/status`, { status: "done", ...doer })
              : await yuvomi.call("PATCH", `/shopping/items/${number}`, { is_checked: true });
          (answer ? done : unknown).push(number);
        } catch (error) {
          // That task alone: one a phone repeats by a rule Yuvomi cannot follow.
          if (error.status !== 409) throw error;
          refused.push(`${number} (${error.message})`);
        }
      }
      const said = [
        done.length && `Ticked off ${topic === "tasks" ? "tasks" : "items"} ${done.join(", ")}.`,
        unknown.length && `Nothing there has the number ${unknown.join(", ")}: read the ${topic} again.`,
        refused.length && `Not ticked off: ${refused.join(", ")}.`,
      ];
      return textResult(said.filter(Boolean).join("\n"), { done: done.length });
    },
  };
}

const TOOLS = { yuvomi_read: readTool, yuvomi_add: addTool, yuvomi_done: doneTool };

export default {
  id: "yuvomi",
  name: "Yuvomi",
  description: "The household's shopping lists, chores, meals, pantry and waste pickups in Yuvomi.",
  register(api) {
    const config = api.pluginConfig;
    for (const [name, build] of Object.entries(TOOLS)) {
      api.registerTool(
        (ctx) => (config?.agents?.includes(ctx?.agentId) && existsSync(config.tokenFile) ? build(config) : null),
        { names: [name] },
      );
    }
  },
};
