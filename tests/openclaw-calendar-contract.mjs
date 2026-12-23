// The assistant's calendar tools (config/openclaw/plugins/nextcloud) against
// the Nextcloud the stack runs: the default calendar it names, events written
// on the household's clock and read back expanded at the same time, recurring
// ones included, and no tool for an agent without an account. And the family
// room's agent: the calendar tools alone, on the Family calendar everyone
// shares, and what Nextcloud lets it see of a calendar a member shares.
//
// It adds events to the first person's calendars, so it runs in CI only, where
// that account is a throwaway: inside the gateway, once the bootstrap minted
// the app password, fed on stdin.
//   docker compose exec -T openclaw node --input-type=module < tests/openclaw-calendar-contract.mjs

import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";

const PLUGIN = "/opt/household-plugins/nextcloud/index.js";
const MANIFEST = "/opt/household-plugins/nextcloud/openclaw.plugin.json";
const ICALENDAR = "/opt/household-plugins/nextcloud/icalendar.js";
const CONFIG = "/home/node/.openclaw/openclaw.json";
// Not CI's UTC: a zone with clock changes, so a wrong offset shows.
const ZONE = "Europe/Paris";

const rendered = JSON.parse(readFileSync(CONFIG, "utf8")).plugins.entries.nextcloud.config;
const [agent] = Object.keys(rendered.accounts);
const [room] = Object.keys(rendered.calendarAccounts);
if (!agent) {
  console.error("no person has a Nextcloud account in the rendered config");
  process.exit(1);
}

if (!room) {
  console.error("the family room's agent has no Nextcloud account in the rendered config");
  process.exit(1);
}

async function toolsFor(timezone) {
  const factories = {};
  const plugin = (await import(PLUGIN)).default;
  plugin.register({
    pluginConfig: { ...rendered, timezone },
    registerTool: (factory, { names }) => (factories[names[0]] = factory),
  });
  return (agentId, name) => factories[name]({ agentId, workspaceDir: "/tmp" });
}

const paris = await toolsFor(ZONE);
const utc = await toolsFor("UTC");

async function call(tools, name, params, agentId = agent) {
  try {
    const result = await tools(agentId, name).execute("contract", params);
    return { text: result.content.map((item) => item.text ?? "").join("\n"), details: result.details };
  } catch (error) {
    return { error: String(error.message) };
  }
}

function authorization() {
  const secret = readFileSync(path.join(rendered.tokenDir, agent), "utf8").trim();
  return `Basic ${Buffer.from(`${rendered.accounts[agent]}:${secret}`).toString("base64")}`;
}

async function stored(eventUrl) {
  const response = await fetch(eventUrl, { headers: { Authorization: authorization() } });
  return response.ok ? (await response.text()).replace(/\r\n[ \t]/g, "") : "";
}

// An event written straight over CalDAV, as another app would, with what the
// tools never set: a recurrence, a visibility.
async function putEvent(eventUrl, { title, start, end, extra }) {
  const uid = randomUUID();
  const href = new URL(`${uid}.ics`, eventUrl).href;
  const ics = [
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "PRODID:-//pi-pcloud//contract//EN",
    "BEGIN:VEVENT",
    `UID:${uid}`,
    "DTSTAMP:20300101T000000Z",
    `DTSTART:${start}`,
    `DTEND:${end}`,
    extra,
    `SUMMARY:${title}`,
    "END:VEVENT",
    "END:VCALENDAR",
    "",
  ].join("\r\n");
  const response = await fetch(href, {
    method: "PUT",
    headers: { Authorization: authorization(), "Content-Type": "text/calendar; charset=utf-8" },
    body: ics,
  });
  return response.status;
}

// The calendar an event is in, shared read-only with the family room's account
// as Nextcloud Calendar does it.
async function shareWithRoom(eventUrl) {
  const response = await fetch(new URL(".", eventUrl).href, {
    method: "POST",
    headers: { Authorization: authorization(), "Content-Type": "application/xml" },
    body: `<oc:share xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><oc:set>
<d:href>principal:principals/users/${rendered.calendarAccounts[room]}</d:href></oc:set></oc:share>`,
  });
  return response.status;
}

const added = {
  summer: await call(paris, "calendar_add_event", {
    title: "CI dentist, room 2; floor 1",
    start: "2030-07-04 14:00",
    location: "12 rue X",
    notes: "line one\nline two",
  }),
  winter: await call(paris, "calendar_add_event", { title: "CI school", start: "2030-01-10 09:30", end: "10:15" }),
  allDay: await call(paris, "calendar_add_event", { title: "CI trip", start: "2030-01-10", end: "2030-01-11" }),
  acrossClockChange: await call(paris, "calendar_add_event", {
    title: "CI night shift",
    start: "2030-10-27 01:00",
    end: "2030-10-27 04:00",
  }),
  unknownCalendar: await call(paris, "calendar_add_event", { title: "x", start: "2030-01-10", calendar: "No such calendar" }),
};
const defaultCalendar = added.summer.details?.calendar ?? "";
const personal = added.summer.details?.url;
if (!personal) {
  console.log(`no calendar: an event could not be added\n${JSON.stringify(added, null, 2)}`);
  process.exit(1);
}
const swimming = { title: "CI swimming", start: "20300304T170000Z", end: "20300304T180000Z", extra: "RRULE:FREQ=WEEKLY;COUNT=3" };
const weekly = await putEvent(personal, swimming);
const hours = { start: "20300512T080000Z", end: "20300512T090000Z" };
const classified = [
  await putEvent(personal, { ...hours, title: "CI secret", extra: "CLASS:PRIVATE" }),
  await putEvent(personal, { ...hours, title: "CI doctor", extra: "CLASS:CONFIDENTIAL" }),
];
const summerIcs = await stored(personal);
const { vtimezone } = await import(ICALENDAR);
const rules = (zone) => vtimezone(zone, 2030).filter((line) => line.startsWith("RRULE:"));
const read = {
  summer: await call(paris, "calendar_events", { from: "2030-07-04", days: "0" }),
  summerInUtc: await call(utc, "calendar_events", { from: "2030-07-04", days: "1" }),
  winter: await call(paris, "calendar_events", { from: "2030-01-10", days: "1" }),
  tripSecondDay: await call(paris, "calendar_events", { from: "2030-01-11", days: "1" }),
  dayAfterTrip: await call(paris, "calendar_events", { from: "2030-01-12", days: "1" }),
  clockChange: await call(paris, "calendar_events", { from: "2030-10-27", days: "1" }),
  weekly: await call(paris, "calendar_events", { from: "2030-03-01", days: "31" }),
};

const family = {
  added: await call(paris, "calendar_add_event", { title: "CI family dinner", start: "2030-05-10 19:00" }, room),
  addedByMember: await call(paris, "calendar_add_event", { title: "CI school fair", start: "2030-05-11 10:00", calendar: "Family" }),
  seenByMember: await call(paris, "calendar_events", { from: "2030-05-10", days: "1" }),
  seenByRoom: await call(paris, "calendar_events", { from: "2030-05-10", days: "3" }, room),
  shared: await shareWithRoom(personal),
  seenOnceShared: await call(paris, "calendar_events", { from: "2030-05-10", days: "3" }, room),
};
const offeredToRoom = JSON.parse(readFileSync(MANIFEST, "utf8")).contracts.tools.filter((name) => paris(room, name));

const has = (result, ...parts) => !result.error && parts.every((part) => result.text.includes(part));
const CASES = {
  "only the agent of a person with an account gets the calendar tools": () =>
    Boolean(paris(agent, "calendar_events")) &&
    Boolean(paris(agent, "calendar_add_event")) &&
    !paris("stranger", "calendar_events") &&
    !paris("stranger", "calendar_add_event"),
  "the family room's agent gets the calendar tools and no other": () =>
    offeredToRoom.join() === "calendar_events,calendar_add_event",
  "the room's events go to the Family calendar, which a member sees": () =>
    family.added.details?.calendar === "Family" && has(family.seenByMember, "Fri 2030-05-10 19:00-20:00: CI family dinner"),
  "a member's event in the Family calendar reaches the room": () => has(family.seenByRoom, "CI school fair"),
  "the room sees nothing of a member's own calendar": () =>
    classified.join() === "201,201" && has(family.seenByRoom, "2 event(s)") && !has(family.seenByRoom, "CI doctor"),
  "shared read-only, it shows a confidential event as busy and hides a private one": () =>
    family.shared === 200 &&
    has(family.seenOnceShared, "3 event(s)", "Sun 2030-05-12 10:00-11:00: Busy") &&
    !has(family.seenOnceShared, "CI doctor") &&
    !has(family.seenOnceShared, "CI secret"),
  "an event goes to the calendar Nextcloud names as the default": () =>
    Boolean(defaultCalendar) && has(read.summer, `${defaultCalendar} (default for new events)`),
  "a summer time is read back as written, commas and semicolons intact": () =>
    has(read.summer, "Thu 2030-07-04 14:00-15:00: CI dentist, room 2; floor 1, at 12 rue X", "line one line two"),
  "zero days asks for one": () => has(read.summer, "on Thu 2030-07-04"),
  "the stored event carries the zone's real clock changes": () =>
    summerIcs.includes("DTSTART;TZID=Europe/Paris:20300704T140000") &&
    summerIcs.includes("RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU") &&
    summerIcs.includes("RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU"),
  "another hemisphere's and a zone without clock changes' rules": () =>
    JSON.stringify(rules("America/New_York")) ===
      JSON.stringify(["RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU", "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU"]) &&
    JSON.stringify(rules("Australia/Sydney")) ===
      JSON.stringify(["RRULE:FREQ=YEARLY;BYMONTH=4;BYDAY=1SU", "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=1SU"]) &&
    rules("Asia/Tokyo").length === 0,
  "Nextcloud reads it as summer time in the household's zone": () => has(read.summerInUtc, "Thu 2030-07-04 12:00-13:00"),
  "a winter time, with an end given as a time": () => has(read.winter, "Thu 2030-01-10 09:30-10:15: CI school"),
  "a two-day event spans both days, and not the next": () =>
    has(read.winter, "Thu 2030-01-10 to Fri 2030-01-11, all day: CI trip") &&
    has(read.tripSecondDay, "CI trip") &&
    !has(read.dayAfterTrip, "CI trip"),
  "an event across a clock change keeps both ends": () => has(read.clockChange, "Sun 2030-10-27 01:00-04:00: CI night shift"),
  "every occurrence of a recurring event, on the household's clock": () =>
    weekly === 201 &&
    has(read.weekly, "Mon 2030-03-04 18:00-19:00: CI swimming", "Mon 2030-03-11 18:00-19:00", "Mon 2030-03-18 18:00-19:00"),
  "an unknown calendar is refused, naming those the person can use as untrusted content": () =>
    Boolean(
      added.unknownCalendar.error?.includes("Nothing was added") &&
        added.unknownCalendar.error.includes(defaultCalendar) &&
        added.unknownCalendar.error.includes("EXTERNAL_UNTRUSTED_CONTENT"),
    ),
};

let failed = 0;
for (const [rule, holds] of Object.entries(CASES)) {
  let ok = false;
  try {
    ok = holds();
  } catch {
    ok = false;
  }
  console.log(`${ok ? "ok" : "no"} calendar: ${rule}`);
  if (!ok) failed += 1;
}
if (failed) {
  console.log(JSON.stringify({ added, weekly, read, classified, family, offeredToRoom }, null, 2));
  process.exit(1);
}
