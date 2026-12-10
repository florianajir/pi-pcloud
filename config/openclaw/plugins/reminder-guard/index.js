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
 * recipient knows who it is from. One exception, accepted: one whose text is
 * the morning photos' marker gets the creator's photos of the day from
 * config/openclaw/plugins/immich. Updates cannot retarget a job or change what
 * it runs, since the stored job is not visible here: remove and add instead.
 *
 * Every run is a model turn on the family's shared free quota, so a recurring
 * job fires at most hourly, and nothing re-arms itself (pacing, next_check).
 *
 * The model gets times wrong - local time labelled UTC, a day off - so a
 * one-shot may give a delay (`in: "10m"`), turned into a time here from the
 * gateway's clock, and a time is read in the home time zone, or in the zone
 * the person named (`tz`), which OpenClaw takes only on a cron job: one with
 * an offset is refused. A missing sessionTarget, which OpenClaw requires,
 * becomes isolated, and every refusal of an add shows the shape expected.
 *
 * Allowlists of the job's and the payload's fields rather than denylists: a
 * release that adds a way to route a job is refused here until it is
 * reviewed. Refusing here also keeps the turn's plan usable: OpenClaw spends
 * the plan's slot on an add it rejects itself; one blocked here leaves the
 * slot for the retry.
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
const PAYLOAD_FIELDS = new Set(["kind", "message", "text", "includeReasoning"]);
const SCHEDULE_KINDS = new Set(["at", "every", "cron"]);
// run fires a job on demand: no reminder needs it, and a job made to run at
// once is the model reaching for a command line it does not have.
const REFUSED_ACTIONS = new Set(["next_check", "run"]);
const HOUR_MS = 3_600_000;
// The minute field of a cron expression, as one fixed minute.
const FIXED_MINUTE = /^\d{1,2}$/;
const DURATION = /^(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?$/i;
const HAS_OFFSET = /(?:Z|[+-]\d{2}:?\d{2})$/i;
const LOCAL_TIME = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?$/;
const JOB_SHAPE =
  'job: {"name": "...", "schedule": {"kind": "at", "in": "10m"} or {"kind": "at", "at": "YYYY-MM-DDTHH:MM"} ' +
  '(home time, or add "tz": "<zone>"), "payload": {"kind": "agentTurn", "message": "..."}}, plus "delivery": {"to": "<name>"} ' +
  "for another family member";
// The forms the Matrix plugin accepts for a user target.
const USER_TARGET_PREFIX = /^(matrix:)?(user:)?/i;

const isRecord = (value) => typeof value === "object" && value !== null && !Array.isArray(value);

class Refusal extends Error {}

function refuse(problem) {
  throw new Refusal(problem);
}

/** How far a wall-clock time in timeZone is ahead of UTC at utcMs. */
function zoneOffsetMs(utcMs, timeZone) {
  const format = new Intl.DateTimeFormat("en-US", {
    timeZone,
    hourCycle: "h23",
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "numeric",
    minute: "numeric",
    second: "numeric",
  });
  const part = Object.fromEntries(format.formatToParts(new Date(utcMs)).map(({ type, value }) => [type, Number(value)]));
  const wall = Date.UTC(part.year, part.month - 1, part.day, part.hour, part.minute, part.second);
  return wall - Math.floor(utcMs / 1000) * 1000;
}

function durationMs(text) {
  const match = DURATION.exec(String(text).trim());
  const [days, hours, minutes] = (match ?? []).slice(1).map((value) => Number(value ?? 0));
  const total = ((days * 24 + hours) * 60 + minutes) * 60_000;
  if (!match || !(total > 0)) refuse(`schedule.in must be a delay such as "10m", "2h" or "1d"`);
  return total;
}

function homeTimeToIso(at, timeZone) {
  const match = LOCAL_TIME.exec(at.trim());
  if (!match) refuse('schedule.at must be "YYYY-MM-DDTHH:MM" in home time');
  const [year, month, day, hour, minute, second] = match.slice(1).map((value) => Number(value ?? 0));
  const wall = Date.UTC(year, month - 1, day, hour, minute, second);
  // Twice, so a time just across a DST change takes that side's offset.
  const first = wall - zoneOffsetMs(wall, timeZone);
  return new Date(wall - zoneOffsetMs(first, timeZone)).toISOString();
}

function checkZone(zone) {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: zone });
  } catch {
    refuse(`schedule.tz must be a time zone such as "America/New_York", not ${JSON.stringify(zone)}`);
  }
}

/**
 * The schedule as OpenClaw takes it: a one-shot's delay, or its time without
 * an offset, made absolute - in the zone the person named, else at home. A cron
 * job without tz runs on the gateway's clock, which compose sets to TIMEZONE.
 */
function normalizeSchedule(schedule, timeZone, now) {
  if (!isRecord(schedule)) return schedule;
  if (schedule.tz !== undefined) checkZone(schedule.tz);
  if (schedule.kind === "cron") return schedule;
  const { in: delay, tz, ...rest } = schedule;
  // An interval has no clock to read a zone on.
  if (schedule.kind !== "at") return rest;
  if (delay !== undefined) return { ...rest, at: new Date(now + durationMs(delay)).toISOString() };
  if (typeof schedule.at !== "string") return rest;
  if (HAS_OFFSET.test(schedule.at.trim())) {
    refuse('schedule.at takes the time on the family\'s clock, with no "Z" and no offset; use "in" for a delay');
  }
  return { ...rest, at: homeTimeToIso(schedule.at, tz ?? timeZone) };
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
  const extra = Object.keys(job.payload ?? {}).filter((key) => !PAYLOAD_FIELDS.has(key));
  if (extra.length) refuse(`these payload fields are not allowed: ${extra.join(", ")}`);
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

function withoutRoute(job) {
  const { delivery: _route, ...rest } = job;
  const { channel, to, ...delivery } = job.delivery;
  // OpenClaw refuses an empty delivery object.
  return Object.keys(delivery).length ? { ...rest, delivery } : rest;
}

function guardAdd(job, people, agentId) {
  checkJob(job, JOB_FIELDS, "add");
  if (!isRecord(job.payload)) refuse('the reminder goes in payload: {"kind": "agentTurn", "message": "..."}');
  const ready = { sessionTarget: "isolated", ...job };
  const recipient = recipientOf(job.delivery, people);
  if (!recipient) return ready;
  const creator = people.find((person) => person.agent === agentId);
  if (!creator) refuse("only a family member's own assistant can remind someone else");
  return recipient === creator ? withoutRoute(ready) : forSomeoneElse(ready, creator, recipient);
}

/** The params to run with; throws a Refusal. */
function guard(params, { people, timeZone, agentId, now }) {
  const action = String(params.action ?? "");
  if (REFUSED_ACTIONS.has(action)) refuse(`${action} is not available here`);
  if (action !== "add" && action !== "update") return params;
  const job = isRecord(params.job) ? { ...params.job } : params.job;
  const normalize = () => {
    if (isRecord(job) && job.schedule !== undefined) job.schedule = normalizeSchedule(job.schedule, timeZone, now);
  };
  if (action === "update") {
    normalize();
    checkJob(job, UPDATE_FIELDS, action);
    return { ...params, job };
  }
  try {
    normalize();
    return { ...params, job: guardAdd(job, people, agentId) };
  } catch (error) {
    if (error instanceof Refusal) refuse(`${error.message}. Expected ${JOB_SHAPE}`);
    throw error;
  }
}

export default {
  id: "reminder-guard",
  name: "reminder-guard",
  description: "Keeps reminders in their conversation or a family member's DM, at most hourly.",
  register(api) {
    const people = Array.isArray(api.pluginConfig?.people) ? api.pluginConfig.people : [];
    const timeZone = api.pluginConfig?.timezone || "UTC";
    api.on(
      "before_tool_call",
      (event, ctx) => {
        const params = isRecord(event.params) ? event.params : {};
        try {
          const guarded = guard(params, { people, timeZone, agentId: ctx?.agentId, now: Date.now() });
          return JSON.stringify(guarded) === JSON.stringify(params) ? undefined : { params: guarded };
        } catch (error) {
          if (!(error instanceof Refusal)) throw error;
          return { block: true, blockReason: `Automation refused: ${error.message}.` };
        }
      },
      { matcher: ["automations"], priority: 100 },
    );
  },
};
