/**
 * Lets the assistant set reminders without giving it a way to write anywhere
 * else.
 *
 * An automation job may name its own destination - another room, another
 * person's DM, a webhook - and its delivery honours no
 * tools.message.crossContext, which is what keeps the message tool in its
 * conversation. So a job is refused unless it leaves its route to OpenClaw,
 * which delivers it into the conversation that created it. Nor may a job run
 * as another agent or inside another session.
 *
 * Every run is a model turn on the family's shared free quota, so a recurring
 * job fires at most hourly, and nothing re-arms itself (pacing, next_check).
 *
 * An allowlist of the job's fields rather than a denylist: a release that adds
 * a way to route a job is refused here until it is reviewed.
 */

const JOB_FIELDS = new Set([
  "name",
  "description",
  "schedule",
  "payload",
  "sessionTarget",
  "delivery",
  "enabled",
  "deleteAfterRun",
  "activeHours",
  "toolsAllow",
]);
const DELIVERY_FIELDS = new Set(["mode", "bestEffort"]);
const DELIVERY_MODES = new Set(["announce", "none"]);
const SESSION_TARGETS = new Set(["current", "isolated"]);
const PAYLOAD_KINDS = new Set(["agentTurn", "systemEvent"]);
const SCHEDULE_KINDS = new Set(["at", "every", "cron"]);
const REFUSED_ACTIONS = new Set(["next_check"]);
const HOUR_MS = 3_600_000;
// The minute field of a cron expression, as one fixed minute.
const FIXED_MINUTE = /^\d{1,2}$/;

const isRecord = (value) => typeof value === "object" && value !== null && !Array.isArray(value);

function scheduleProblem(schedule) {
  if (schedule === undefined) return null;
  if (!isRecord(schedule) || !SCHEDULE_KINDS.has(schedule.kind)) {
    return "schedule.kind must be at, every or cron";
  }
  if (schedule.kind === "every" && !(Number(schedule.everyMs) >= HOUR_MS)) {
    return "a recurring reminder may fire at most once an hour (everyMs >= 3600000)";
  }
  if (schedule.kind === "cron") {
    const fields = String(schedule.expr ?? "").trim().split(/\s+/);
    // A 6-field expression starts with seconds.
    const minute = fields.length === 6 ? fields[1] : fields[0];
    if (fields.length === 6 && !FIXED_MINUTE.test(fields[0])) return "a cron expression may not repeat within a minute";
    if (!FIXED_MINUTE.test(minute ?? "")) return "a cron expression must name one fixed minute: at most hourly";
  }
  return null;
}

function jobProblem(job, action) {
  if (!isRecord(job) || Object.keys(job).length === 0) {
    return `put the job's fields in a non-empty \`job\` object (action ${action})`;
  }
  const unknown = Object.keys(job).filter((key) => !JOB_FIELDS.has(key));
  if (unknown.length) return `these job fields are not allowed here: ${unknown.join(", ")}`;
  if (job.delivery !== undefined) {
    const delivery = job.delivery;
    if (!isRecord(delivery)) return "delivery must be an object";
    const route = Object.keys(delivery).filter((key) => !DELIVERY_FIELDS.has(key));
    if (route.length) {
      return `a reminder is always delivered to this conversation; remove delivery.${route.join(", delivery.")}`;
    }
    if (delivery.mode !== undefined && !DELIVERY_MODES.has(delivery.mode)) return "delivery.mode must be announce or none";
  }
  if (job.sessionTarget !== undefined && !SESSION_TARGETS.has(job.sessionTarget)) {
    return "sessionTarget must be current or isolated";
  }
  if (job.payload !== undefined && !(isRecord(job.payload) && PAYLOAD_KINDS.has(job.payload.kind))) {
    return "payload.kind must be agentTurn or systemEvent";
  }
  return scheduleProblem(job.schedule);
}

export default {
  id: "reminder-guard",
  name: "reminder-guard",
  description: "Keeps reminders in the conversation that asked for them, at most hourly.",
  register(api) {
    api.on(
      "before_tool_call",
      (event) => {
        const params = isRecord(event.params) ? event.params : {};
        const action = String(params.action ?? "");
        let problem = null;
        if (REFUSED_ACTIONS.has(action)) problem = `${action} is not available here`;
        else if (action === "add" || action === "update") problem = jobProblem(params.job, action);
        if (!problem) return undefined;
        return { block: true, blockReason: `Automation refused: ${problem}.` };
      },
      { matcher: ["automations"], priority: 100 },
    );
  },
};
