/**
 * iCalendar text and the household's wall-clock time, for the calendar tools
 * in index.js. No I/O here.
 *
 * Events are read through CalDAV's expand (RFC 4791, 9.6.5): Nextcloud has
 * already turned recurrences into occurrences and every timed value into UTC,
 * and only whole days stay dates. Events are written on the household's clock.
 */

const PRODID = "PRODID:-//pi-pcloud//Family assistant//EN";
const HOUR_MS = 3_600_000;
const DAY_MS = 24 * HOUR_MS;
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const DAY_AND_TIME = /^(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})(?::\d{2})?$/;
const DATE_VALUE = /^(\d{4})(\d{2})(\d{2})$/;
const DATE_TIME_VALUE = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)$/;
const DURATION = /^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$/;
const WEEKDAY = new Intl.DateTimeFormat("en-US", { weekday: "short", timeZone: "UTC" });

// --- The household's clock ---

/** Minutes east of UTC that `timeZone` is at `epoch`. */
export function offsetMinutes(timeZone, epoch) {
  const name =
    new Intl.DateTimeFormat("en-US", { timeZone, timeZoneName: "longOffset" })
      .formatToParts(new Date(epoch))
      .find((part) => part.type === "timeZoneName")?.value ?? "";
  const match = /([+-])(\d{2}):(\d{2})/.exec(name);
  if (!match) return 0;
  return (match[1] === "-" ? -1 : 1) * (Number(match[2]) * 60 + Number(match[3]));
}

/** The instant a wall-clock day and "HH:MM" are in `timeZone`. */
export function zonedEpoch(timeZone, day, time = "00:00") {
  const [year, month, date] = day.split("-").map(Number);
  const [hour, minute] = time.split(":").map(Number);
  const wall = Date.UTC(year, month - 1, date, hour, minute);
  const guess = wall - offsetMinutes(timeZone, wall) * 60_000;
  return wall - offsetMinutes(timeZone, guess) * 60_000;
}

/** The wall-clock day and "HH:MM" of `epoch` in `timeZone`. */
export function wallClock(timeZone, epoch) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-CA", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    })
      .formatToParts(new Date(epoch))
      .map((part) => [part.type, part.value]),
  );
  return { day: `${parts.year}-${parts.month}-${parts.day}`, time: `${parts.hour}:${parts.minute}` };
}

export function today(timeZone) {
  return wallClock(timeZone, Date.now()).day;
}

export function isDay(text) {
  if (!DAY.test(text)) return false;
  const time = Date.parse(`${text}T00:00:00Z`);
  return Number.isFinite(time) && new Date(time).toISOString().startsWith(text);
}

export function shiftDay(day, days) {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}

export function dayLabel(day) {
  return `${WEEKDAY.format(new Date(`${day}T12:00:00Z`))} ${day}`;
}

/** { day } from "YYYY-MM-DD", { day, time } from "YYYY-MM-DD HH:MM"; null otherwise. */
export function parseWhen(text) {
  const value = String(text ?? "").trim();
  if (isDay(value)) return { day: value };
  const match = DAY_AND_TIME.exec(value);
  if (!match || !isDay(match[1]) || Number(match[2]) > 23 || Number(match[3]) > 59) return null;
  return { day: match[1], time: `${match[2].padStart(2, "0")}:${match[3]}` };
}

export function compactUtc(epoch) {
  return new Date(epoch).toISOString().replace(/[-:]/g, "").replace(/\.\d{3}/, "");
}

/** How the tools show an occurrence's time, on the household's clock. */
export function when(occurrence, timeZone) {
  if (occurrence.allDay) {
    const last = shiftDay(occurrence.endDay, -1);
    const days = last > occurrence.startDay ? `${dayLabel(occurrence.startDay)} to ${dayLabel(last)}` : dayLabel(occurrence.startDay);
    return `${days}, all day`;
  }
  const start = wallClock(timeZone, occurrence.start);
  const end = wallClock(timeZone, occurrence.end);
  if (occurrence.end <= occurrence.start) return `${dayLabel(start.day)} ${start.time}`;
  if (start.day === end.day) return `${dayLabel(start.day)} ${start.time}-${end.time}`;
  return `${dayLabel(start.day)} ${start.time} to ${dayLabel(end.day)} ${end.time}`;
}

// --- Reading ---

function unfold(text) {
  return String(text).replace(/\r?\n[ \t]/g, "").split(/\r?\n/);
}

function parseLine(line) {
  let colon = -1;
  let quoted = false;
  for (let index = 0; index < line.length; index += 1) {
    if (line[index] === '"') quoted = !quoted;
    else if (line[index] === ":" && !quoted) {
      colon = index;
      break;
    }
  }
  if (colon < 0) return null;
  return { name: line.slice(0, colon).split(";")[0].toUpperCase(), value: line.slice(colon + 1) };
}

/** Each VEVENT's own properties - not its alarms' - by name, the first of each. */
export function parseEvents(ics) {
  const events = [];
  let event = null;
  let nested = 0;
  for (const line of unfold(ics)) {
    const property = parseLine(line);
    if (!property) continue;
    const component = property.value.trim().toUpperCase();
    if (!event) {
      if (property.name === "BEGIN" && component === "VEVENT") event = {};
      continue;
    }
    if (property.name === "END" && component === "VEVENT" && nested === 0) {
      events.push(event);
      event = null;
    } else if (property.name === "BEGIN") {
      nested += 1;
    } else if (property.name === "END") {
      nested -= 1;
    } else if (nested === 0 && !(property.name in event)) {
      event[property.name] = property.value;
    }
  }
  return events;
}

function unescapeText(value) {
  return String(value ?? "")
    .replace(/\\([\\;,nN])/g, (_, char) => (char === "n" || char === "N" ? "\n" : char))
    .trim();
}

// A date-time without Z is read on the household's clock: expand leaves none.
function dateValue(value, timeZone) {
  const text = String(value ?? "").trim();
  const date = DATE_VALUE.exec(text);
  if (date) return { day: `${date[1]}-${date[2]}-${date[3]}` };
  const dateTime = DATE_TIME_VALUE.exec(text);
  if (!dateTime) return null;
  const [, year, month, day, hour, minute, second, utc] = dateTime;
  if (utc) return { epoch: Date.UTC(+year, +month - 1, +day, +hour, +minute, +second) };
  return { epoch: zonedEpoch(timeZone, `${year}-${month}-${day}`, `${hour}:${minute}`) };
}

function durationMs(value) {
  const match = DURATION.exec(String(value ?? "").trim());
  if (!match) return 0;
  const [weeks, days, hours, minutes, seconds] = match.slice(2).map((part) => Number(part) || 0);
  const total = (((weeks * 7 + days) * 24 + hours) * 60 + minutes) * 60_000 + seconds * 1000;
  return match[1] === "-" ? -total : total;
}

/** An expanded VEVENT as the tools show it, or null when it has no start. */
export function occurrence(event, timeZone) {
  const start = dateValue(event.DTSTART, timeZone);
  if (!start) return null;
  const end = dateValue(event.DTEND, timeZone);
  const details = {
    title: unescapeText(event.SUMMARY) || "(no title)",
    location: unescapeText(event.LOCATION),
    notes: unescapeText(event.DESCRIPTION),
    cancelled: String(event.STATUS ?? "").trim().toUpperCase() === "CANCELLED",
  };
  if (start.day) {
    const days = Math.max(1, Math.round(durationMs(event.DURATION) / DAY_MS));
    const endDay = end?.day > start.day ? end.day : shiftDay(start.day, days);
    return { ...details, allDay: true, startDay: start.day, endDay, sortKey: zonedEpoch(timeZone, start.day) };
  }
  const endEpoch = end?.epoch ?? start.epoch + durationMs(event.DURATION);
  return { ...details, allDay: false, start: start.epoch, end: Math.max(endEpoch, start.epoch), sortKey: start.epoch };
}

// --- Writing ---

function escapeText(value) {
  return String(value)
    .replace(/[\\;,]/g, (char) => `\\${char}`)
    .replace(/\r\n|\r|\n/g, "\\n")
    .replace(/[\u0000-\u0008\u000b-\u001f\u007f]/g, "");
}

// RFC 5545 folds lines at 75 octets, never inside a character.
function fold(line) {
  const lines = [];
  let current = "";
  let octets = 0;
  for (const char of line) {
    const size = Buffer.byteLength(char);
    if (octets + size > 75) {
      lines.push(current);
      current = " ";
      octets = 1;
    }
    current += char;
    octets += size;
  }
  lines.push(current);
  return lines.join("\r\n");
}

function offsetText(minutes) {
  const absolute = Math.abs(minutes);
  const pad = (number) => String(number).padStart(2, "0");
  return `${minutes < 0 ? "-" : "+"}${pad(Math.floor(absolute / 60))}${pad(absolute % 60)}`;
}

function wallValue(when) {
  return `${when.day.replaceAll("-", "")}T${when.time.replace(":", "")}00`;
}

/**
 * One new event, as a VCALENDAR. A timed one carries the household's TZID, so
 * calendar apps show and edit it on that clock, and the VTIMEZONE RFC 5545
 * requires with it holds only the zone's offset at the event: Nextcloud and
 * the apps that know the zone by name use their own rules. An end across a
 * clock change, which that single offset would get wrong, is written in UTC.
 */
export function eventIcs({ uid, title, start, end, location, notes, timeZone }) {
  const calendar = ["BEGIN:VCALENDAR", "VERSION:2.0", PRODID, "CALSCALE:GREGORIAN"];
  const event = ["BEGIN:VEVENT", `UID:${uid}`, `DTSTAMP:${compactUtc(Date.now())}`];
  if (start.time) {
    const offset = offsetMinutes(timeZone, zonedEpoch(timeZone, start.day, start.time));
    const endEpoch = zonedEpoch(timeZone, end.day, end.time);
    calendar.push(
      "BEGIN:VTIMEZONE",
      `TZID:${timeZone}`,
      "BEGIN:STANDARD",
      "DTSTART:19700101T000000",
      `TZOFFSETFROM:${offsetText(offset)}`,
      `TZOFFSETTO:${offsetText(offset)}`,
      "END:STANDARD",
      "END:VTIMEZONE",
    );
    event.push(
      `DTSTART;TZID=${timeZone}:${wallValue(start)}`,
      offsetMinutes(timeZone, endEpoch) === offset ? `DTEND;TZID=${timeZone}:${wallValue(end)}` : `DTEND:${compactUtc(endEpoch)}`,
    );
  } else {
    event.push(
      `DTSTART;VALUE=DATE:${start.day.replaceAll("-", "")}`,
      `DTEND;VALUE=DATE:${shiftDay(end.day, 1).replaceAll("-", "")}`,
    );
  }
  event.push(`SUMMARY:${escapeText(title)}`);
  if (location) event.push(`LOCATION:${escapeText(location)}`);
  if (notes) event.push(`DESCRIPTION:${escapeText(notes)}`);
  event.push("END:VEVENT");
  return `${[...calendar, ...event, "END:VCALENDAR"].map(fold).join("\r\n")}\r\n`;
}

/**
 * A new event's end from what the model gave: "YYYY-MM-DD HH:MM", or "HH:MM"
 * on the start's day; for an all-day event, its last day. Without one, an
 * hour after a timed start, or the start's day. Throws what to fix.
 */
export function eventEnd(start, text, timeZone) {
  const value = String(text ?? "").trim();
  if (!start.time) {
    if (!value) return { day: start.day };
    const end = parseWhen(value);
    if (!end || end.time || end.day < start.day) {
      throw new Error('For an all-day event, give "end" as its last day, YYYY-MM-DD, or leave it out.');
    }
    return end;
  }
  const startEpoch = zonedEpoch(timeZone, start.day, start.time);
  if (!value) return wallClock(timeZone, startEpoch + HOUR_MS);
  const end = parseWhen(/^\d{1,2}:\d{2}$/.test(value) ? `${start.day} ${value}` : value);
  if (!end?.time || zonedEpoch(timeZone, end.day, end.time) <= startEpoch) {
    throw new Error('Give "end" as "YYYY-MM-DD HH:MM" or "HH:MM", after the start, or leave it out for one hour.');
  }
  return end;
}
