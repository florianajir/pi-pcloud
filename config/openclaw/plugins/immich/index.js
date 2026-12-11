/**
 * A person's photos, from their own Immich: immich_search finds them by what
 * they show, and immich_on_this_day gives the best of a day a year ago; their
 * morning job is answered by before_agent_reply with the photos and a caption
 * written here, so it never reaches the model and a day without photos costs
 * nothing.
 *
 * Each agent uses its person's own API key, picked by agent id, never by
 * anything the model says; no key file, no tool. The model gets text only:
 * the photos go to the person, never to the cloud model, and a search's are
 * sent by the tool itself, with a caption written here.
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
const MAX_FOUND = 10;
const MAX_NAMES_SHOWN = 5;
const MAX_PLACES = 3;
const MAX_COMPANIONS = 3;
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

function fold(text) {
  return String(text).normalize("NFD").replace(/\p{M}/gu, "").toLowerCase().trim();
}

function place(exif) {
  const parts = [exif?.city || exif?.state, exif?.country].filter(Boolean);
  return [...new Set(parts)].join(", ");
}

/** The values these photos show most often, at most `limit`, in the order the day first met them. */
function mostSeen(assets, valuesOf, limit) {
  const counts = new Map();
  for (const asset of [...assets].sort((a, b) => takenAt(a) - takenAt(b))) {
    for (const value of new Set(valuesOf(asset).filter(Boolean))) counts.set(value, (counts.get(value) ?? 0) + 1);
  }
  const top = [...counts.keys()].sort((a, b) => counts.get(b) - counts.get(a)).slice(0, limit);
  return [...counts.keys()].filter((value) => top.includes(value));
}

// Immich links no account to its owner's face: the person named as the
// account, by its first name, or as the account plus a surname, is taken to be them.
function isAccountOwner(personName, accountName) {
  const account = fold(accountName ?? "");
  const person = fold(personName);
  return account !== "" && ([account, account.split(/\s+/)[0]].includes(person) || person.split(/\s+/)[0] === account);
}

// Names and places come from Immich as typed: the reply is Markdown.
function escapeMarkdown(text) {
  return String(text).replace(/[\\`*_[\]<>]/g, "\\$&");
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
      throw new Error(
        "Immich's API key lacks a permission: it needs asset.read, asset.view, album.read, person.read and user.read.",
      );
    }
    if (!response.ok) throw new Error(`Immich answered ${response.status} for ${method} ${pathAndQuery.split("?")[0]}.`);
    return response;
  }

  async me() {
    const user = await (await this.request("/users/me")).json();
    if (!user?.id) throw new Error("Immich did not say whose API key this is.");
    return user;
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

  async peopleNamed(name) {
    const people = await (await this.request(`/search/person?name=${encodeURIComponent(name)}`)).json();
    return (people ?? []).filter((person) => person.name && !person.isHidden);
  }

  async smartSearch(query, filter) {
    const response = await this.request("/search/smart", {
      method: "POST",
      body: { query, filter, withExif: true, size: MAX_FOUND },
    });
    return (await response.json())?.assets?.items ?? [];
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
    morning: ({ years, places, people, list }) => {
      const span = years === 1 ? "a year" : `${years} years`;
      const where = places.length ? ` in ${list(places)}` : "";
      const who = people.length ? ` with ${list(people)}` : "";
      return where || who ? `${years === 1 ? "A year" : span} ago, you were${where}${who}.` : `Your photos from ${span} ago`;
    },
    day: (date) => `See the photos from ${date}`,
    found: (query) => `Your photos closest to "${query}"`,
    with: (names) => ` with ${names}`,
    period: {
      both: (from, to) => ` from ${from} to ${to}`,
      from: (day) => ` since ${day}`,
      to: (day) => ` until ${day}`,
    },
    search: (url) => `The whole search in Immich: ${url}`,
  },
  fr: {
    morning: ({ years, places, people, list }) => {
      const span = years === 1 ? "un an" : `${years} ans`;
      // "à Le Havre" contracts to "au Havre", "à Les Herbiers" to "aux Herbiers".
      const at = (name) => (/^Les? /.test(name) ? name.replace(/^Le /, "au ").replace(/^Les /, "aux ") : `à ${name}`);
      const where = places.length ? ` ${list(places.map(at))}` : "";
      const who = people.length ? ` avec ${list(people)}` : "";
      return where || who ? `Il y a ${span}, tu étais${where}${who}.` : `Tes photos d'il y a ${span}`;
    },
    day: (date) => `Voir les photos de la journée du ${date}`,
    found: (query) => `Tes photos les plus proches de « ${query} »`,
    with: (names) => ` avec ${names}`,
    period: {
      both: (from, to) => ` du ${from} au ${to}`,
      from: (day) => ` depuis le ${day}`,
      to: (day) => ` jusqu'au ${day}`,
    },
    search: (url) => `Toute la recherche dans Immich : ${url}`,
  },
};

function wordsFor(config) {
  return WORDS[(config.locale || "en").slice(0, 2).toLowerCase()] ?? WORDS.en;
}

/** The line over a search's photos: what was asked, with whom and when, in the stack's language. */
function searchCaption(config, query, { from, to, people }) {
  const locale = config.locale || "en";
  const words = wordsFor(config);
  const dates = new Intl.DateTimeFormat(locale, { dateStyle: "long", timeZone: "UTC" });
  const day = (text) => dates.format(new Date(`${text}T12:00:00Z`));
  const names = new Intl.ListFormat(locale, { type: "conjunction" }).format(people);
  let period = "";
  if (from && to) period = words.period.both(day(from), day(to));
  else if (from) period = words.period.from(day(from));
  else if (to) period = words.period.to(day(to));
  return `${words.found(query)}${people.length ? words.with(names) : ""}${period}`;
}

/** An asset's preview, written under the workspace's media/ for the channel to send. */
async function savePreview(immich, workspaceDir, folder, assetId) {
  const { buffer, extension } = await immich.preview(assetId);
  const relative = path.posix.join(FETCH_DIR, folder, `${assetId}${extension}`);
  const absolute = path.join(workspaceDir, relative);
  await mkdir(path.dirname(absolute), { recursive: true });
  await writeFile(absolute, buffer);
  return { relative, absolute };
}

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
  // The search also returns what partners share into the timeline: only the person's own photos count.
  const me = await immich.me();
  let day = days[0];
  let taken = [];
  let best = [];
  for (day of days) {
    const around = await immich.photosAround(day);
    taken = around.filter((asset) => asset.ownerId === me.id && String(asset.localDateTime ?? "").startsWith(day));
    best = pickBest(taken, day);
    if (best.length) break;
  }
  const photos = [];
  for (const asset of best) {
    const { relative, absolute } = await savePreview(immich, workspaceDir, day, asset.id);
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
  return {
    day,
    years: days.indexOf(day) + 1,
    taken: taken.length,
    photos,
    places: mostSeen(taken, (asset) => [asset.exifInfo?.city], MAX_PLACES),
    people: mostSeen(
      taken,
      (asset) => namedPeople(asset).filter((name) => !isAccountOwner(name, me.name)),
      MAX_COMPANIONS,
    ),
  };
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

function peopleNames(value) {
  const list = Array.isArray(value) ? value : String(value ?? "").split(",");
  return list.map((name) => String(name).trim()).filter(Boolean);
}

function startsAWordOf(fullName, start) {
  return ` ${fold(fullName)}`.includes(` ${fold(start)}`);
}

/** Each name as one person Immich knows, or what to tell the person instead. */
async function whoAre(immich, wanted) {
  const ids = new Set();
  for (const name of wanted) {
    // Immich matches by trigram similarity: "Marie" also finds a lone "Maria".
    const found = (await immich.peopleNamed(name)).filter((person) => startsAWordOf(person.name, name));
    const exact = found.filter((person) => fold(person.name) === fold(name));
    const candidates = exact.length ? exact : found;
    if (candidates.length === 1) {
      ids.add(candidates[0].id);
      continue;
    }
    if (candidates.length === 0) {
      return { problem: `Immich knows no one named "${name}". Ask the person how they are named in Immich, or search without them.` };
    }
    const shown = [...new Set(candidates.map((person) => person.name))].slice(0, MAX_NAMES_SHOWN);
    return {
      problem: exact.length
        ? `Immich has ${exact.length} people named "${name}": they can be merged on Immich's People page. Search without them meanwhile.`
        : `Several people in Immich match "${name}": ${shown.join(", ")}. Ask which one.`,
    };
  }
  // Immich wants as many distinct people as ids: a person named twice would match no photo.
  return { ids: [...ids] };
}

function photoLink(config, asset) {
  return config.webUrl ? `${config.webUrl}/photos/${encodeURIComponent(asset.id)}` : "";
}

/** The same search in Immich's web app, which reads it from the URL. */
function searchLink(config, query, takenAt, ids) {
  if (!config.webUrl) return "";
  const search = {
    query,
    ...(takenAt?.gte ? { takenAfter: takenAt.gte } : {}),
    // The web app's takenBefore is inclusive: the last millisecond of the day, not the next midnight.
    ...(takenAt?.lt ? { takenBefore: new Date(Date.parse(takenAt.lt) - 1).toISOString() } : {}),
    ...(ids.length ? { personIds: ids } : {}),
  };
  return `${config.webUrl}/search?query=${encodeURIComponent(JSON.stringify(search))}`;
}

function searchTool({ config, keyFile, workspaceDir }) {
  return {
    name: "immich_search",
    label: "Immich: search photos",
    description:
      "Find the person's photos and videos in their own Immich by what they show, described in any language " +
      '("la plage au coucher du soleil", "un gâteau d\'anniversaire"), optionally between two dates and with people ' +
      `Immich recognised, by name. Sends the person the ${MAX_PHOTOS} closest itself, with a link to the whole ` +
      `search, and gives you when and where for the ${MAX_FOUND} closest: never the photos, which you do not see.`,
    // The reply is the photos and a caption written here: no model step after it.
    canDeliverSourceReply: true,
    // OpenClaw delivers a tool's reply only from a direct call (its docs/plugins/tool-plugins.md):
    // through Tool Search's dispatcher the reply goes back to the model, photos unsent.
    catalogMode: "direct-only",
    parameters: {
      type: "object",
      properties: {
        query: { type: "string", description: "What the photos show, in the person's words." },
        from: { type: "string", description: "Taken on or after this day, YYYY-MM-DD. Left out: no lower bound." },
        to: { type: "string", description: "Taken on or before this day, YYYY-MM-DD. Left out: no upper bound." },
        people: {
          type: "array",
          items: { type: "string" },
          description: "Names of people who must all be in the photos, as Immich names them. Left out: anyone.",
        },
      },
      required: ["query"],
      additionalProperties: false,
    },
    async execute(_id, params) {
      const query = String(params?.query ?? "").trim();
      if (!query) throw new Error('Say what the photos show, in the person\'s words: "la plage", "Noël chez mamie".');
      const from = String(params?.from ?? "").trim();
      const to = String(params?.to ?? "").trim();
      for (const day of [from, to]) {
        if (day && !isDay(day)) throw new Error(`"${day}" is not a date: give it as YYYY-MM-DD.`);
      }
      if (from && to && from > to) throw new Error(`${from} comes after ${to}: give the earlier day as from.`);
      const immich = await Immich.open(config, keyFile);
      const wanted = peopleNames(params?.people);
      const { ids = [], problem } = await whoAre(immich, wanted);
      if (problem) return textResult(problem, { count: 0 });
      // takenAt is UTC: a photo near midnight may land a day off the one named.
      const takenAt = from || to ? { ...(from ? { gte: shiftDays(from, 0) } : {}), ...(to ? { lt: shiftDays(to, 1) } : {}) } : null;
      const filter = {
        visibility: { eq: "timeline" },
        ...(takenAt ? { takenAt } : {}),
        ...(ids.length ? { personIds: { all: ids } } : {}),
      };
      const found = await immich.smartSearch(query, filter);
      const scope = [
        from && to ? `taken from ${from} to ${to}` : from ? `taken from ${from}` : to ? `taken until ${to}` : "",
        wanted.length ? `with ${wanted.join(" and ")}` : "",
      ].filter(Boolean);
      const asked = `"${query}"${scope.length ? `, ${scope.join(", ")}` : ""}`;
      if (found.length === 0) return textResult(`No photo found for ${asked}. Say so in one line.`, { count: 0 });
      const lines = found.map((asset, index) => {
        const facts = [
          String(asset.localDateTime ?? "").slice(0, 16).replace("T", " "),
          place(asset.exifInfo),
          asset.type === "VIDEO" ? "a video" : "",
          asset.isFavorite ? "a favourite" : "",
          photoLink(config, asset),
        ].filter(Boolean);
        return `${index + 1}. ${facts.join(" - ")}`;
      });
      const all = searchLink(config, query, takenAt, ids);
      // A video's preview is a still: videos stay links.
      const photos = found.filter((asset) => asset.type !== "VIDEO").slice(0, MAX_PHOTOS);
      const sent = [];
      let failure;
      for (const asset of photos) {
        try {
          // One folder a day, which openclaw-sync.py prunes after a week like the days' own.
          const { absolute } = await savePreview(immich, workspaceDir, `search-${today(config.timezone)}`, asset.id);
          sent.push({ rank: found.indexOf(asset) + 1, absolute });
        } catch (error) {
          // A preview Immich has not made yet costs that photo, not the search.
          failure ??= error;
        }
      }
      if (photos.length && sent.length === 0) throw failure;
      const result = textResult(
        [
          `The ${found.length} photos closest to ${asked}, best first:`,
          ...lines,
          ...(all ? [`The whole search in Immich: ${all}`] : []),
          sent.length
            ? `Sent to the person as photos: ${sent.map((photo) => photo.rank).join(", ")}, with the link to the ` +
              "whole search. These are the closest matches, not sure ones, and you have not seen them: describe " +
              "nothing beyond these facts."
            : "These are the closest matches, not sure ones, and you have not seen them: give the person the " +
              "links and the when and where, and describe nothing else.",
        ].join("\n"),
        { count: found.length },
      );
      if (sent.length) {
        const caption = searchCaption(config, query, { from, to, people: wanted });
        result.details.sourceReply = {
          text: [caption, ...(all ? [wordsFor(config).search(all)] : [])].join("\n"),
          mediaUrls: sent.map((photo) => photo.absolute),
        };
      }
      return result;
    },
  };
}

/**
 * The morning message, written here rather than by the model: where the day
 * was spent and with whom, then its date as a link to the rest of the day.
 */
export async function morningReply({ config, keyFile, workspaceDir }) {
  const { day, years, photos, places, people } = await bestOfDays({
    config,
    keyFile,
    workspaceDir,
    days: pastYears(config.timezone),
  });
  if (photos.length === 0) return { handled: true, reason: `immich: no photo on this day in ${MAX_YEARS_BACK} years` };
  const locale = config.locale || "en";
  const words = wordsFor(config);
  const list = (items) => new Intl.ListFormat(locale, { type: "conjunction" }).format(items);
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "long", timeZone: "UTC" }).format(new Date(`${day}T12:00:00Z`));
  const link = dayLink(config, photos[0]);
  const line = words.morning({ years, places: places.map(escapeMarkdown), people: people.map(escapeMarkdown), list });
  return {
    handled: true,
    reply: {
      // Markdown, which the Matrix channel sends as HTML: the date is the link's text.
      text: [line, ...(link ? [`[${words.day(date)}](${link})`] : [])].join("\n"),
      mediaUrls: photos.map((photo) => photo.absolute),
    },
  };
}

export default {
  id: "immich",
  name: "Immich",
  description: "Search the person's photos, and their photos from a year ago, in their own Immich.",
  register(api) {
    api.registerTool(
      (ctx) => {
        const keyFile = keyFileFor(api.pluginConfig, ctx?.agentId);
        if (!keyFile || !ctx?.workspaceDir) return null;
        return searchTool({ config: api.pluginConfig, keyFile, workspaceDir: ctx.workspaceDir });
      },
      { names: ["immich_search"] },
    );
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
