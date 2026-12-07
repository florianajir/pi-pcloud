/**
 * A person's photos of this day a year ago, from their own Immich: the
 * immich_on_this_day tool when they ask, and their morning job, answered by
 * before_agent_reply with the photos and a caption written here, so it never
 * reaches the model and a day without photos costs nothing.
 *
 * Each agent uses its person's own API key, picked by agent id, never by
 * anything the model says; no key file, no tool. The model gets text only:
 * the photos go to the person, never to the cloud model.
 */

import { existsSync } from "node:fs";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import path from "node:path";

// Under media/, which openclaw-sync.py keeps out of Forgejo and prunes weekly.
const FETCH_DIR = "media/immich";
const REQUEST_MS = 30_000;
const PAGE_SIZE = 1000;
const MAX_PAGES = 3;
const MAX_PHOTOS = 4;
const MAX_ALBUMS = 3;
// A day without photos a year ago looks one year further back, up to this.
const MAX_YEARS_BACK = 10;
// Shots this close together are one moment: only the best of them is sent.
const BURST_MS = 10 * 60 * 1000;
const SCREENSHOT = /screenshot|screen_shot|capture d.[ée]cran/i;
const EXTENSIONS = { "image/jpeg": ".jpg", "image/webp": ".webp", "image/png": ".png" };

function keyFileFor(config, agentId) {
  if (!config?.keyDir || !agentId || !(config.agents ?? []).includes(agentId)) return null;
  const file = path.join(config.keyDir, agentId);
  return existsSync(file) ? file : null;
}

function textResult(text, details = {}) {
  return { content: [{ type: "text", text }], details };
}

function today(timezone, now = new Date()) {
  return new Intl.DateTimeFormat("en-CA", { timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit" }).format(
    now,
  );
}

export function yearsBefore(day, years) {
  const [year, month, date] = day.split("-");
  const leap = (y) => (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0;
  const target = Number(year) - years;
  return `${target}-${month}-${month === "02" && date === "29" && !leap(target) ? "28" : date}`;
}

function isDay(text) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) return false;
  const time = Date.parse(`${text}T00:00:00Z`);
  return Number.isFinite(time) && new Date(time).toISOString().startsWith(text);
}

function shiftDays(day, days) {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString();
}

function namedPeople(asset) {
  return (asset.people ?? []).filter((person) => person.name && !person.isHidden).map((person) => person.name);
}

function isScreenshot(asset) {
  if (SCREENSHOT.test(asset.originalFileName ?? "")) return true;
  return asset.originalMimeType === "image/png" && !asset.exifInfo?.make;
}

function score(asset) {
  return (
    (asset.isFavorite ? 100 : 0) +
    (asset.exifInfo?.rating ?? 0) * 10 +
    namedPeople(asset).length * 3 +
    (asset.exifInfo?.city ? 1 : 0)
  );
}

function takenAt(asset) {
  return Date.parse(asset.localDateTime);
}

/** The best photos of one local day, at most one per moment, in the order they were taken. */
export function pickBest(assets, day, limit = MAX_PHOTOS) {
  const candidates = assets
    .filter((asset) => String(asset.localDateTime ?? "").startsWith(day) && !isScreenshot(asset))
    .sort((a, b) => score(b) - score(a) || takenAt(a) - takenAt(b));
  const picked = [];
  for (const asset of candidates) {
    if (picked.length === limit) break;
    if (picked.some((other) => Math.abs(takenAt(other) - takenAt(asset)) < BURST_MS)) continue;
    picked.push(asset);
  }
  return picked.sort((a, b) => takenAt(a) - takenAt(b));
}

function place(exif) {
  const parts = [exif?.city || exif?.state, exif?.country].filter(Boolean);
  return [...new Set(parts)].join(", ");
}

class Immich {
  constructor(baseUrl, key) {
    this.baseUrl = baseUrl;
    this.key = key;
  }

  static async open(config, keyFile) {
    return new Immich(config.baseUrl, (await readFile(keyFile, "utf8")).trim());
  }

  async request(pathAndQuery, { method = "GET", body } = {}) {
    const response = await fetch(`${this.baseUrl}/api${pathAndQuery}`, {
      method,
      headers: { "x-api-key": this.key, ...(body ? { "content-type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(REQUEST_MS),
    });
    if (response.status === 401) throw new Error("Immich refused the person's API key; it may have been deleted.");
    if (response.status === 403) {
      throw new Error("Immich's API key lacks a permission: it needs asset.read, asset.view and album.read.");
    }
    if (!response.ok) throw new Error(`Immich answered ${response.status} for ${method} ${pathAndQuery.split("?")[0]}.`);
    return response;
  }

  async photosAround(day) {
    const assets = [];
    let cursor;
    for (let page = 0; page < MAX_PAGES; page += 1) {
      const response = await this.request("/search/metadata", {
        method: "POST",
        body: {
          // A day either side: takenAt is UTC, the day is the photographer's.
          filter: {
            takenAt: { gte: shiftDays(day, -1), lt: shiftDays(day, 2) },
            type: { eq: "IMAGE" },
            visibility: { eq: "timeline" },
          },
          withExif: true,
          withPeople: true,
          size: PAGE_SIZE,
          ...(cursor ? { cursor } : {}),
        },
      });
      const found = (await response.json())?.assets ?? {};
      assets.push(...(found.items ?? []));
      cursor = found.nextCursor;
      if (!cursor) break;
    }
    return assets;
  }

  async albumsOf(assetId) {
    const albums = await (await this.request(`/albums?assetId=${encodeURIComponent(assetId)}`)).json();
    return (albums ?? []).map((album) => album.albumName).filter(Boolean).slice(0, MAX_ALBUMS);
  }

  async preview(assetId) {
    const response = await this.request(`/assets/${encodeURIComponent(assetId)}/thumbnail?size=preview`);
    const type = (response.headers.get("content-type") ?? "").split(";")[0].trim();
    return { buffer: Buffer.from(await response.arrayBuffer()), extension: EXTENSIONS[type] ?? ".jpg" };
  }
}

// What a morning job created by openclaw-bootstrap.py carries as its message.
// before_agent_reply answers it with the photos themselves, without the model.
export const MORNING_MARKER = "[immich:on-this-day]";
const WORDS = {
  en: {
    header: (date, years) => `Your photos from ${date}, ${years === 1 ? "a year" : `${years} years`} ago`,
    with: "with",
    album: (name) => `“${name}”`,
    more: (url) => `The whole day in Immich: ${url}`,
  },
  fr: {
    header: (date, years) => `Tes photos du ${date}, il y a ${years === 1 ? "un an" : `${years} ans`}`,
    with: "avec",
    album: (name) => `« ${name} »`,
    more: (url) => `Toute la journée dans Immich : ${url}`,
  },
};

/** Immich's timeline, scrolled to this photo among the rest of its day (the web app's `at`). */
function dayLink(config, photo) {
  return config.webUrl ? `${config.webUrl}/photos?at=${encodeURIComponent(photo.id)}` : "";
}

/**
 * The best photos of the first of these days that has any, their previews
 * written into the workspace, and what Immich knows of each.
 */
async function bestOfDays({ config, keyFile, workspaceDir, days }) {
  const immich = await Immich.open(config, keyFile);
  let day = days[0];
  let all = [];
  let best = [];
  for (day of days) {
    all = await immich.photosAround(day);
    best = pickBest(all, day);
    if (best.length) break;
  }
  const taken = all.filter((asset) => String(asset.localDateTime ?? "").startsWith(day)).length;
  const photos = [];
  for (const asset of best) {
    const { buffer, extension } = await immich.preview(asset.id);
    const relative = path.posix.join(FETCH_DIR, day, `${asset.id}${extension}`);
    const absolute = path.join(workspaceDir, relative);
    await mkdir(path.dirname(absolute), { recursive: true });
    await writeFile(absolute, buffer);
    photos.push({
      id: asset.id,
      relative,
      absolute,
      time: String(asset.localDateTime).slice(11, 16),
      people: namedPeople(asset),
      place: place(asset.exifInfo),
      albums: await immich.albumsOf(asset.id),
      favourite: Boolean(asset.isFavorite),
    });
  }
  return { day, years: days.indexOf(day) + 1, taken, photos };
}

/** This day one year back, then two, up to MAX_YEARS_BACK. */
function pastYears(timezone) {
  const now = today(timezone);
  return Array.from({ length: MAX_YEARS_BACK }, (_, index) => yearsBefore(now, index + 1));
}

function onThisDayTool({ config, keyFile, workspaceDir }) {
  return {
    name: "immich_on_this_day",
    label: "Immich: on this day",
    description:
      "The best photos the person took on this day a year ago - or the latest year before with any, up to ten " +
      "years back - or on a date they name, from their own Immich, " +
      "with who is in each, where, and which album, and a copy to send them. Their morning photos are an " +
      `automation job whose message is ${MORNING_MARKER}: change its schedule to move it, remove it to stop ` +
      "it, and add one with exactly that message to start it again; it costs no model call.",
    parameters: {
      type: "object",
      properties: {
        date: { type: "string", description: "A day as YYYY-MM-DD. Left out: this day in past years." },
      },
      additionalProperties: false,
    },
    async execute(_id, params) {
      const asked = String(params?.date ?? "").trim();
      if (asked && !isDay(asked)) throw new Error(`"${asked}" is not a date: give it as YYYY-MM-DD.`);
      const days = asked ? [asked] : pastYears(config.timezone);
      const { day, taken, photos } = await bestOfDays({ config, keyFile, workspaceDir, days });
      if (photos.length === 0) {
        const when = asked ? `on ${asked}` : `on this day in the last ${MAX_YEARS_BACK} years`;
        return textResult(`The person took no photo ${when}. Say so in one line.`, { count: 0 });
      }
      const lines = photos.map((photo, index) => {
        const facts = [
          photo.time,
          photo.people.length ? `with ${photo.people.join(", ")}` : "",
          photo.place ? `in ${photo.place}` : "",
          ...photo.albums.map((album) => `album "${album}"`),
          photo.favourite ? "a favourite" : "",
        ].filter(Boolean);
        return `${index + 1}. ${facts.join(" - ")} - filePath "${photo.relative}"`;
      });
      return textResult(
        [
          `${photos.length} of the ${taken} photos taken on ${day}:`,
          ...lines,
          "Send each one with the message tool and its filePath, captioned in one short line from these facts " +
            "only: who, where, which album or event. You have not seen the photos, so describe nothing else. " +
            "Open the first caption with the date.",
          ...(dayLink(config, photos[0]) ? [`Then give this link to the whole day in Immich: ${dayLink(config, photos[0])}`] : []),
        ].join("\n"),
        { day, count: photos.length },
      );
    },
  };
}

/** The morning message, written here rather than by the model: the date, then one line per photo. */
export async function morningReply({ config, keyFile, workspaceDir }) {
  const { day, years, photos } = await bestOfDays({ config, keyFile, workspaceDir, days: pastYears(config.timezone) });
  if (photos.length === 0) return { handled: true, reason: `immich: no photo on this day in ${MAX_YEARS_BACK} years` };
  const locale = config.locale || "en";
  const words = WORDS[locale.slice(0, 2).toLowerCase()] ?? WORDS.en;
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "long", timeZone: "UTC" }).format(new Date(`${day}T12:00:00Z`));
  const lines = photos.map((photo, index) => {
    const facts = [
      photo.time,
      photo.people.length ? `${words.with} ${photo.people.join(", ")}` : "",
      photo.place,
      ...photo.albums.map(words.album),
      photo.favourite ? "★" : "",
    ].filter(Boolean);
    return `${index + 1}. ${facts.join(" · ")}`;
  });
  const link = dayLink(config, photos[0]);
  return {
    handled: true,
    reply: {
      text: [words.header(date, years), ...lines, ...(link ? [words.more(link)] : [])].join("\n"),
      mediaUrls: photos.map((photo) => photo.absolute),
    },
  };
}

export default {
  id: "immich",
  name: "Immich",
  description: "The person's photos from a year ago, from their own Immich.",
  register(api) {
    api.registerTool(
      (ctx) => {
        const keyFile = keyFileFor(api.pluginConfig, ctx?.agentId);
        if (!keyFile || !ctx?.workspaceDir) return null;
        return onThisDayTool({ config: api.pluginConfig, keyFile, workspaceDir: ctx.workspaceDir });
      },
      { names: ["immich_on_this_day"] },
    );
    // A morning job never reaches the model: on a day without photos it stays
    // silent, and an error is logged rather than handed to the model to explain.
    api.on(
      "before_agent_reply",
      async (event, ctx) => {
        if (!String(event?.cleanedBody ?? "").includes(MORNING_MARKER)) return undefined;
        const keyFile = keyFileFor(api.pluginConfig, ctx?.agentId);
        if (!keyFile || !ctx?.workspaceDir) return { handled: true, reason: "immich: no key for this agent" };
        try {
          return await morningReply({ config: api.pluginConfig, keyFile, workspaceDir: ctx.workspaceDir });
        } catch (error) {
          api.logger?.warn?.(`immich: morning photos for ${ctx.agentId} failed: ${error.message}`);
          return { handled: true, reason: `immich: ${error.message}` };
        }
      },
      { eligibleTriggers: ["cron"] },
    );
  },
};
