/**
 * immich_on_this_day: the best photos a person took on this day a year ago,
 * from their own Immich, with what Immich knows of each - who is in it, where,
 * which album - and a copy the message tool can send.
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

export function aYearBefore(day) {
  const [year, month, date] = day.split("-");
  return `${Number(year) - 1}-${month}-${month === "02" && date === "29" ? "28" : date}`;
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
    this.baseUrl = baseUrl.replace(/\/+$/, "");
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

function onThisDayTool({ config, keyFile, workspaceDir }) {
  return {
    name: "immich_on_this_day",
    label: "Immich: on this day",
    description:
      "The best photos the person took on this day a year ago (or on a date they name), from their own Immich, " +
      "with who is in each, where, and which album, and a copy to send them. For a photo every morning, set a " +
      "daily reminder whose message asks for this.",
    parameters: {
      type: "object",
      properties: {
        date: { type: "string", description: "A day as YYYY-MM-DD. Left out: this day a year ago." },
      },
      additionalProperties: false,
    },
    async execute(_id, params) {
      const asked = String(params?.date ?? "").trim();
      if (asked && !/^\d{4}-\d{2}-\d{2}$/.test(asked)) throw new Error("Give the date as YYYY-MM-DD.");
      const day = asked || aYearBefore(today(config.timezone));
      const immich = await Immich.open(config, keyFile);
      const all = await immich.photosAround(day);
      const taken = all.filter((asset) => String(asset.localDateTime ?? "").startsWith(day)).length;
      const best = pickBest(all, day);
      if (best.length === 0) {
        return textResult(
          `The person took no photo on ${day}. Say so in one line - or, in a scheduled run nobody is waiting on, reply NO_REPLY.`,
          { day, count: 0 },
        );
      }
      const lines = [];
      for (const [index, asset] of best.entries()) {
        const { buffer, extension } = await immich.preview(asset.id);
        const relative = path.posix.join(FETCH_DIR, day, `${asset.id}${extension}`);
        await mkdir(path.dirname(path.join(workspaceDir, relative)), { recursive: true });
        await writeFile(path.join(workspaceDir, relative), buffer);
        const facts = [
          String(asset.localDateTime).slice(11, 16),
          namedPeople(asset).length ? `with ${namedPeople(asset).join(", ")}` : "",
          place(asset.exifInfo) ? `in ${place(asset.exifInfo)}` : "",
          ...(await immich.albumsOf(asset.id)).map((album) => `album "${album}"`),
          asset.isFavorite ? "a favourite" : "",
        ].filter(Boolean);
        lines.push(`${index + 1}. ${facts.join(" - ")} - filePath "${relative}"`);
      }
      return textResult(
        [
          `${best.length} of the ${taken} photos taken on ${day}:`,
          ...lines,
          "Send each one with the message tool and its filePath, captioned in one short line from these facts " +
            "only: who, where, which album or event. You have not seen the photos, so describe nothing else. " +
            "Open the first caption with the date.",
        ].join("\n"),
        { day, count: best.length },
      );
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
  },
};
