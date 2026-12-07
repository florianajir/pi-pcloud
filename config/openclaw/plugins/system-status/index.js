/**
 * system_status: the household server's live status, read from the stack's
 * system-tools (config/system-tools/app.py), so the assistant measures the
 * Raspberry Pi instead of guessing. Without it, asked about "the server", the
 * model reports session_status, which describes only OpenClaw itself.
 *
 * Everyone gets the machine's vital signs. The diagnostic topics name every
 * container, quote their logs, list each person's devices and when they were
 * last online: only the admins' own agents get those, never the family room's,
 * whose replies the whole room reads.
 *
 * The topic is a plain string: agentgateway hands tool schemas to Gemini as
 * they are, and Gemini rejects some JSON-Schema keywords.
 */

const ENVELOPE_MODULE = "/app/dist/run-external-content.runtime.js";
const REQUEST_MS = 20_000;

const TOPICS = {
  overview: "one line each of uptime, CPU, RAM, disk and containers",
  disk: "free space per filesystem",
  cpu: "usage, load, temperature and clock",
  memory: "RAM, swap and memory pressure",
  uptime: "uptime, boot time and the host clock",
};
const ADMIN_TOPICS = {
  anomalies: "only the readings outside their threshold, or that none are",
  services: "which containers are not running or not healthy",
  restarts: "what restarted, how often, and with which exit code",
  errors: "the last log lines of whatever is failing",
  backups: "the last backup per plan, whether it worked, when the next runs",
  devices: "the tailnet devices, their owner, which are online",
};
// Text the household does not write: log lines, and device names anyone on
// the tailnet picks.
const UNTRUSTED = new Set(["errors", "devices"]);

function textResult(text, details = {}) {
  return { content: [{ type: "text", text }], details };
}

async function wrapUntrusted(text, topic) {
  const { buildSafeExternalPrompt } = await import(ENVELOPE_MODULE);
  return buildSafeExternalPrompt({ content: text, source: "unknown", subject: `server ${topic}` });
}

function statusTool({ url, topics }) {
  const listed = Object.entries(topics)
    .map(([name, what]) => `${name} (${what})`)
    .join(", ");
  return {
    name: "system_status",
    label: "Server status",
    description:
      `Live health of the household server, the Raspberry Pi this assistant and the family's services run on. When someone asks how the server, the Pi or the machine is doing ("état du serveur"), answer from this tool: session_status describes only the assistant itself. Topics: ${listed}. ` +
      "Report the figures it returns and nothing else: never estimate one it did not give.",
    parameters: {
      type: "object",
      properties: {
        topic: { type: "string", description: `One of: ${Object.keys(topics).join(", ")}. Use overview when unsure.` },
      },
      required: ["topic"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const topic = String(params?.topic ?? "").trim().toLowerCase();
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
