/**
 * system_status: the household server's status, from the stack's system-tools.
 * Diagnostic topics only for the admins' own agents, never the family room's,
 * whose replies the whole room reads. The topic is a plain string: Gemini
 * rejects some JSON-Schema keywords. It is optional, because the model calls
 * a deferred tool with no arguments first and spends a request on the refusal.
 */

import { createRequire } from "node:module";

// The envelope OpenClaw wraps web results in, from its plugin SDK, resolved from
// the image's package: a bare import finds no `openclaw` from this directory.
const openclaw = createRequire("/app/package.json");
const ENVELOPE_MODULE = "openclaw/plugin-sdk/security-runtime";
const REQUEST_MS = 20_000;

export const TOPICS = {
  overview: "one line each of uptime, CPU, RAM, disk and containers",
  disk: "free space per filesystem",
  cpu: "usage, load, temperature and clock",
  memory: "RAM, swap and memory pressure",
  uptime: "uptime, boot time and the host clock",
};
export const ADMIN_TOPICS = {
  anomalies: "only the readings outside their threshold, or that none are",
  services: "which containers are not running or not healthy",
  restarts: "what restarted, how often, and with which exit code",
  backups: "the last backup per plan, whether it worked, when the next runs",
  devices: "the tailnet devices, their owner, which are online",
};
// system-tools' `errors` stays off: a crashing service's log tail can hold a
// connection string, and every tool result goes to the cloud model.
export const WITHHELD = ["errors"];
// Device names, which anyone on the tailnet picks.
const UNTRUSTED = new Set(["devices"]);

function textResult(text, details = {}) {
  return { content: [{ type: "text", text }], details };
}

async function wrapUntrusted(text, topic) {
  const { wrapExternalContent } = await import(openclaw.resolve(ENVELOPE_MODULE));
  return wrapExternalContent(text, { source: "unknown", subject: `server ${topic}` });
}

function statusTool({ url, topics }) {
  const listed = Object.entries(topics)
    .map(([name, what]) => `${name} (${what})`)
    .join(", ");
  return {
    name: "system_status",
    label: "Server status",
    description:
      `Live status of the household server, the Raspberry Pi: "état du serveur", CPU, temperature, RAM, disk. session_status covers only the assistant. Topics: ${listed}. ` +
      "Report the figures it returns and nothing else: never estimate one it did not give.",
    parameters: {
      type: "object",
      properties: {
        topic: { type: "string", description: `One of: ${Object.keys(topics).join(", ")}. overview when left out.` },
      },
      additionalProperties: false,
    },
    async execute(_id, params) {
      const topic = String(params?.topic || "overview").trim().toLowerCase();
      if (!Object.hasOwn(topics, topic)) {
        throw new Error(`Unknown topic "${topic}". Use one of: ${Object.keys(topics).join(", ")}.`);
      }
      const response = await fetch(`${url}/status/${topic}`, { signal: AbortSignal.timeout(REQUEST_MS) });
      if (!response.ok) throw new Error(`system-tools answered ${response.status} for ${topic}.`);
      const text = (await response.text()).trim();
      return textResult(UNTRUSTED.has(topic) ? await wrapUntrusted(text, topic) : text, { topic });
    },
  };
}

export default {
  id: "system-status",
  name: "System status",
  description: "The household server's live status, from the stack's system-tools.",
  register(api) {
    const { url, agents = [], adminAgents = [] } = api.pluginConfig ?? {};
    const base = String(url ?? "").replace(/\/$/, "");
    api.registerTool(
      (ctx) => {
        if (!agents.includes(ctx?.agentId)) return null;
        const topics = adminAgents.includes(ctx.agentId) ? { ...TOPICS, ...ADMIN_TOPICS } : TOPICS;
        return statusTool({ url: base, topics });
      },
      { names: ["system_status"] },
    );
  },
};
