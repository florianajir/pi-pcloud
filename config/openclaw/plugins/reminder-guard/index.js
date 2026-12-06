/**
 * Lets the assistant set reminders without giving it a way to write anywhere
 * else.
 *
 * An automation job may name its own destination - another room, another
 * person's DM, a webhook - and its delivery honours no
 * tools.message.crossContext, which is what keeps the message tool in its
 * conversation. So a job either leaves its route to OpenClaw, which delivers
 * it into the conversation that created it, or names a family member, whose
 * DM with the bot receives it. Nor may a job run as another agent or inside
 * another session.
 *
 * A reminder for someone else is rewritten here: it runs isolated and without
 * tools, so the run that writes to them sees neither the creator's
 * conversation nor their files, and its prompt names the creator, so the
 * recipient knows who it is from. Updates cannot retarget a job or change what
 * it runs, since the stored job is not visible here: remove and add instead.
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
// What an update may change on a job it cannot see.
const UPDATE_FIELDS = new Set(["name", "description", "schedule", "enabled", "deleteAfterRun", "activeHours", "delivery"]);
const DELIVERY_FIELDS = new Set(["mode", "bestEffort"]);
const ROUTE_FIELDS = new Set(["channel", "to"]);
const DELIVERY_MODES = new Set(["announce", "none"]);
const SESSION_TARGETS = new Set(["current", "isolated"]);
const PAYLOAD_KINDS = new Set(["agentTurn", "systemEvent"]);
const SCHEDULE_KINDS = new Set(["at", "every", "cron"]);
const REFUSED_ACTIONS = new Set(["next_check"]);
const HOUR_MS = 3_600_000;
// The minute field of a cron expression, as one fixed minute.
const FIXED_MINUTE = /^\d{1,2}$/;
// The forms the Matrix plugin accepts for a user target.
const USER_TARGET_PREFIX = /^(matrix:)?(user:)?/i;

const isRecord = (value) => typeof value === "object" && value !== null && !Array.isArray(value);

class Refusal extends Error {}

function refuse(problem) {
  throw new Refusal(problem);
}

function checkSchedule(schedule) {
  if (schedule === undefined) return;
  if (!isRecord(schedule) || !SCHEDULE_KINDS.has(schedule.kind)) refuse("schedule.kind must be at, every or cron");
  if (schedule.kind === "every" && !(Number(schedule.everyMs) >= HOUR_MS)) {
    refuse("a recurring reminder may fire at most once an hour (everyMs >= 3600000)");
  }
  if (schedule.kind === "cron") {
    const fields = String(schedule.expr ?? "").trim().split(/\s+/);
    // A 6-field expression starts with seconds.
    const minute = fields.length === 6 ? fields[1] : fields[0];
    if (fields.length === 6 && !FIXED_MINUTE.test(fields[0])) refuse("a cron expression may not repeat within a minute");
    if (!FIXED_MINUTE.test(minute ?? "")) refuse("a cron expression must name one fixed minute: at most hourly");
  }
}

function checkDelivery(delivery, allowRoute) {
  if (delivery === undefined) return;
  if (!isRecord(delivery)) refuse("delivery must be an object");
  const allowed = allowRoute ? new Set([...DELIVERY_FIELDS, ...ROUTE_FIELDS]) : DELIVERY_FIELDS;
  const extra = Object.keys(delivery).filter((key) => !allowed.has(key));
  if (extra.length) refuse(`these delivery fields are not allowed here: ${extra.join(", ")}`);
  if (delivery.mode !== undefined && !DELIVERY_MODES.has(delivery.mode)) refuse("delivery.mode must be announce or none");
}

function checkJob(job, fields, action) {
  if (!isRecord(job) || Object.keys(job).length === 0) {
    refuse(`put the job's fields in a non-empty \`job\` object (action ${action})`);
  }
  const unknown = Object.keys(job).filter((key) => !fields.has(key));
  if (unknown.length) refuse(`these job fields are not allowed in ${action}: ${unknown.join(", ")}`);
  if (job.sessionTarget !== undefined && !SESSION_TARGETS.has(job.sessionTarget)) {
    refuse("sessionTarget must be current or isolated");
  }
  if (job.payload !== undefined && !(isRecord(job.payload) && PAYLOAD_KINDS.has(job.payload.kind))) {
    refuse("payload.kind must be agentTurn or systemEvent");
  }
  checkSchedule(job.schedule);
  checkDelivery(job.delivery, action === "add");
}

const firstName = (person) => person.name.trim().split(/\s+/)[0].toLowerCase();

/** Who `to` names, by Matrix ID, account name, full name, or a first name only one person has. */
function personNamed(to, people) {
  const wanted = to.trim().replace(USER_TARGET_PREFIX, "").toLowerCase();
  const exact = people.find(
    (person) =>
      person.matrixId.toLowerCase() === wanted ||
      person.matrixId.slice(1).split(":")[0].toLowerCase() === wanted ||
      person.name.trim().toLowerCase() === wanted,
  );
  if (exact) return exact;
  const byFirstName = people.filter((person) => firstName(person) === wanted);
  return byFirstName.length === 1 ? byFirstName[0] : null;
}

/** The family member a delivery names, or null when it names no route. */
function recipientOf(delivery, people) {
  if (!delivery || !Object.keys(delivery).some((key) => ROUTE_FIELDS.has(key))) return null;
  if (delivery.channel !== undefined && delivery.channel !== "matrix") refuse("delivery.channel can only be matrix");
  const person = personNamed(String(delivery.to ?? ""), people);
  if (!person) {
    const family = people.map((candidate) => `${candidate.name} (${candidate.matrixId})`).join(", ");
    refuse(`delivery.to must name one of ${family}, or be left out to remind this conversation`);
  }
  return person;
}

function forSomeoneElse(job, creator, recipient) {
  const reminder = String(job.payload?.message ?? "").trim();
  if (job.payload?.kind !== "agentTurn" || !reminder) {
    refuse("a reminder for someone else needs payload.kind agentTurn and the reminder in payload.message");
  }
  const message =
    `${creator.name} asked you to remind ${recipient.name} of this: ${reminder}\n` +
    `Write the reminder to ${recipient.name}, in the language it is written in, and say that it comes from ` +
    `${creator.name}. Add nothing else.`;
  return {
    ...job,
    sessionTarget: "isolated",
    toolsAllow: [],
    payload: { kind: "agentTurn", message },
    delivery: { ...job.delivery, mode: "announce", channel: "matrix", to: recipient.matrixId },
  };
}

/** The params to run with; throws a Refusal. */
function guard(params, people, agentId) {
  const action = String(params.action ?? "");
  if (REFUSED_ACTIONS.has(action)) refuse(`${action} is not available here`);
  if (action === "update") checkJob(params.job, UPDATE_FIELDS, action);
  if (action !== "add") return params;
  checkJob(params.job, JOB_FIELDS, action);
  const recipient = recipientOf(params.job.delivery, people);
  if (!recipient) return params;
  const creator = people.find((person) => person.agent === agentId);
  if (!creator) refuse("only a family member's own assistant can remind someone else");
  if (recipient === creator) {
    const { delivery: _route, ...job } = params.job;
    const { channel, to, ...delivery } = params.job.delivery;
    // OpenClaw refuses an empty delivery object.
    return { ...params, job: Object.keys(delivery).length ? { ...job, delivery } : job };
  }
  return { ...params, job: forSomeoneElse(params.job, creator, recipient) };
}

export default {
  id: "reminder-guard",
  name: "reminder-guard",
  description: "Keeps reminders in their conversation or a family member's DM, at most hourly.",
  register(api) {
    const people = Array.isArray(api.pluginConfig?.people) ? api.pluginConfig.people : [];
    api.on(
      "before_tool_call",
      (event, ctx) => {
        const params = isRecord(event.params) ? event.params : {};
        try {
          const guarded = guard(params, people, ctx?.agentId);
          return guarded === params ? undefined : { params: guarded };
        } catch (error) {
          if (!(error instanceof Refusal)) throw error;
          return { block: true, blockReason: `Automation refused: ${error.message}.` };
        }
      },
      { matcher: ["automations"], priority: 100 },
    );
  },
};
