// dowupl-edge: the whole DowUplBot flow inside Cloudflare Workers, no GitHub Actions.
//
// One script, deployed four times:
//   dowupl-edge     the front door: Telegram webhook, extraction, probe, and the
//                   Durable Object that sequences a download
//   dowupl-edge-1..3 the part runners: one contiguous range of parts each, reached
//                   over service bindings so every part gets its own subrequest budget
//
// Nothing here buffers a file. A "part" is a contiguous run of whole HLS segments;
// the runner computes its exact byte length from the segments' own Content-Length
// (HEAD) and then streams the segments straight into the multipart body it sends to
// the Bot API, with a Content-Length it already knows.
//
// The free plan allows 50 subrequests and 6 simultaneous connections per invocation.
// One part costs one HEAD per segment plus one GET per segment, so a part is capped
// at PART_SEG_MAX segments (44) and each part is handled as two runner invocations:
// measure, then upload. That, not Telegram's 50MB cap, is what sizes a part.

const STRINGS = {"ar": {"start": "أهلاً 👋 ابعتلي أي لينك وأنا هنزّلهولك.", "help": "/start — البداية\n/help — المساعدة\n/lang — تغيير اللغة\nوابعت أي لينك على طول.", "lang_prompt": "اختار اللغة / Choose your language", "lang_set": "تم ضبط اللغة على العربية.", "processing": "⏳ Your request is processing...", "unsupported": "مش قادر أقرا اللينك ده / Can't read that link", "not_a_link": "مش قادر أقرا اللينك ده / Can't read that link", "error": "حصلت مشكلة / Something went wrong", "busy": "⏳ Your request is processing...", "probing_failed": "حصلت مشكلة / Something went wrong", "choose_quality": "اختار الجودة / Choose the quality", "choose_episode": "اختار الحلقة / Choose the episode", "downloading": "⬇️ Downloading {quality}", "uploading": "⬆️ Uploading", "done": "✅ تم · {quality} · {size}", "failed": "حصلت مشكلة / Something went wrong", "too_large": "الحد ٢ جيجا، اختار جودة أصغر / Over the 2GB limit, pick a smaller quality", "cancelled": "اتلغى / Cancelled"}, "en": {"start": "Send me any link and I'll fetch it for you.", "help": "/start — start\n/help — this message\n/lang — change language\nOr just send any link.", "lang_prompt": "اختار اللغة / Choose your language", "lang_set": "Language set to English.", "processing": "⏳ Your request is processing...", "unsupported": "مش قادر أقرا اللينك ده / Can't read that link", "not_a_link": "مش قادر أقرا اللينك ده / Can't read that link", "error": "حصلت مشكلة / Something went wrong", "busy": "⏳ Your request is processing...", "probing_failed": "حصلت مشكلة / Something went wrong", "choose_quality": "اختار الجودة / Choose the quality", "choose_episode": "اختار الحلقة / Choose the episode", "downloading": "⬇️ Downloading {quality}", "uploading": "⬆️ Uploading", "done": "✅ تم · {quality} · {size}", "failed": "حصلت مشكلة / Something went wrong", "too_large": "الحد ٢ جيجا، اختار جودة أصغر / Over the 2GB limit, pick a smaller quality", "cancelled": "اتلغى / Cancelled"}};

const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36";
const HOME = "https://krmzy.org";
const PACK = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ";

const PART_SEG_MAX = 44;                       // 44 HEADs, then 45 GETs: fits in 50
const PART_BYTES_MAX = 49 * 1024 * 1024;       // under Telegram's 50MB upload cap
const PROBE_SAMPLES = 36;                      // HEADs per variant for the size estimate
const MAX_PARTS_PER_ALARM = 3;                 // 3 measure + 3 upload = 6 connections
const DEDUPE_TTL = 60 * 15;
const LANG_TTL = 60 * 60 * 24 * 365;

const RX_PACK = /eval\(function\(p,a,c,k,e,d\)[\s\S]*?\}\('([\s\S]*?)',(\d+),(\d+),'([\s\S]*?)'\.split/;
const RX_EPISODE_ABS = /https?:\/\/krmzy\.org\/episode\/[^"'\\]+?\//g;
const RX_EPISODE_REL = /["'](\/episode\/[^"'\\]+?\/)["']/g;
const RX_QESEN = /qesen\.net\/krmzi\?post=([A-Za-z0-9+/=]+)/;
const RX_H1 = /<h1[^>]*>([\s\S]*?)<\/h1>/i;

// ---------------------------------------------------------------- small tools
function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json; charset=utf-8" } });
}
function t(lang, key, vars) {
  const table = STRINGS[lang] || STRINGS.ar;
  let s = table[key] || STRINGS.ar[key] || key;
  for (const [k, v] of Object.entries(vars || {})) s = s.split("{" + k + "}").join(String(v));
  return s;
}
function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let out = 0;
  for (let i = 0; i < a.length; i += 1) out |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return out === 0;
}
function fmtBytes(n) {
  if (!n) return "";
  if (n >= 1073741824) return (n / 1073741824).toFixed(2) + "GB";
  if (n >= 1048576) return Math.round(n / 1048576) + "MB";
  if (n >= 1024) return Math.round(n / 1024) + "KB";
  return n + "B";
}
function fmtDuration(seconds) {
  if (!seconds) return "";
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60);
  return h ? h + "h" + String(m).padStart(2, "0") + "m" : m + "m" + String(total % 60).padStart(2, "0") + "s";
}
function bar(pct) {
  const filled = Math.max(0, Math.min(10, Math.round((pct / 100) * 10)));
  return "\u2593".repeat(filled) + "\u2591".repeat(10 - filled);
}
async function tg(env, method, payload) {
  const res = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  return res.json().catch(() => ({}));
}

// ---------------------------------------------------------------- krmzy (port of dowupl/krmzy.py)
function baseN(n, b) {
  if (n === 0) return "0";
  let s = "";
  while (n > 0) { s = PACK[n % b] + s; n = Math.floor(n / b); }
  return s;
}
function unpackAll(html) {
  let hay = html;
  const rx = new RegExp(RX_PACK.source, "g");
  let m;
  while ((m = rx.exec(html)) !== null) {
    const p = m[1], a = Number(m[2]), c = Number(m[3]), k = m[4].split("|");
    let out = p;
    let i = c;
    while (i > 0) {
      i -= 1;
      const key = i < k.length ? k[i] : "";
      if (key) out = out.replace(new RegExp("\\b" + baseN(i, a).replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\b", "g"), () => key);
    }
    hay += "\n" + out;
  }
  return hay;
}
function cleanUrl(u) {
  return u.replace(/\\\//g, "/").replace(/\\u0026/g, "&").replace(/&#x2F;/g, "/").replace(/&amp;/g, "&").trim();
}
function htmlUnescape(s) {
  return s.replace(/&quot;/g, '"').replace(/&#34;/g, '"').replace(/&#x27;/g, "'").replace(/&#39;/g, "'")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&#x2F;/g, "/").replace(/&#47;/g, "/").replace(/&amp;/g, "&");
}
function b64ToText(s) {
  const bin = atob(s);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
  return new TextDecoder().decode(bytes);
}
function pad4(s) { return s + "=".repeat((4 - (s.length % 4)) % 4); }

// No Accept-Language anywhere: the artrk edges bind the m3u8 token to it.
async function page(url, referer) {
  const res = await fetch(url, {
    headers: {
      "user-agent": UA,
      "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
      "cache-control": "max-age=0",
      "referer": referer || HOME + "/",
    },
    redirect: "follow",
  });
  return { status: res.status, text: await res.text() };
}

function episodeNumber(url) {
  const m = /-(\d+)\/?$/.exec(String(url).trim().replace(/\/+$/, ""));
  return m ? Number(m[1]) : 0;
}
function qesenPayload(html) {
  const m = RX_QESEN.exec(html);
  if (!m) throw new Error("qesen payload missing");
  return JSON.parse(b64ToText(pad4(m[1])));
}
function embedInfo(name, sid) {
  const n = String(name || "").trim(), nl = n.toLowerCase(), id = String(sid || "").trim();
  if (nl.includes("estream") || nl.includes("turk") || nl.includes("arabveturk"))
    return { label: "Turk", embed: `https://arabveturk.com/embed-${id}.html`, referer: "https://arabveturk.com/", family: "JW" };
  if (nl.includes("arab"))
    return { label: "Arab HD", embed: `https://arabhd.onl/embed-${id}.html`, referer: "https://arabhd.onl/", family: "JW" };
  if (nl.includes("red"))
    return { label: "Red HD", embed: `https://iplayerhls.com/e/${id}`, referer: "https://iplayerhls.com/", family: "RED" };
  if (nl.includes("pro"))
    return { label: "Pro HD", embed: `https://embedo.co/e/${id}`, referer: "https://embedo.co/", family: "GENERIC" };
  if (nl.includes("box"))
    return { label: "Box", embed: `https://youdboox.com/embed-${id}.html`, referer: "https://youdboox.com/", family: "GENERIC" };
  if (nl.includes("now"))
    return { label: "Now", embed: `https://extreamnow.org/embed-${id}.html`, referer: "https://extreamnow.org/", family: "GENERIC" };
  if (id.startsWith("http")) return { label: n || "Direct", embed: id, referer: HOME + "/", family: "DIRECT" };
  return { label: n || "Unknown", embed: id, referer: HOME + "/", family: "NONE" };
}
async function krmzyServers(episodeUrl) {
  const { status, text } = await page(episodeUrl);
  if (status !== 200) throw new Error(`episode page HTTP ${status}`);
  const payload = qesenPayload(text);
  const out = [];
  for (const s of payload.servers || []) {
    if (!s || typeof s !== "object") continue;
    const e = embedInfo(s.name || s.nName, s.id || s.ID);
    out.push(e);
  }
  const counts = {};
  for (const e of out) {
    counts[e.label] = (counts[e.label] || 0) + 1;
    if (counts[e.label] > 1) e.label = e.label + " " + counts[e.label];
  }
  return out;
}
async function serverMaster(server) {
  if (server.family === "DIRECT") {
    if (server.embed.includes(".m3u8") || server.embed.includes(".mp4")) return server.embed;
    throw new Error("direct entry is not a media URL");
  }
  if (!["JW", "RED", "GENERIC"].includes(server.family)) throw new Error(`${server.label}: no resolver for ${server.family}`);
  const { status, text } = await page(server.embed, server.referer);
  if (status !== 200) throw new Error(`${server.label} embed HTTP ${status}`);
  const hay = unpackAll(text);
  if (server.family === "RED") {
    for (const key of ["hls2", "hls3", "hls4", "hls"]) {
      const m = new RegExp('"' + key + '"\\s*:\\s*"([^"]+?\\.m3u8[^"]*)"', "i").exec(hay);
      if (m) return cleanUrl(m[1]);
    }
  }
  const m = /file\s*:\s*"([^"]+?\.m3u8[^"]*)"/i.exec(hay) || /https?:\/\/[^\s"']+?\.m3u8[^\s"']*/i.exec(hay);
  if (!m) throw new Error(`${server.label}: no m3u8 after unpacking (${hay.length}B)`);
  return cleanUrl(m[1] || m[0]);
}
function parseVariants(text, base) {
  const out = [];
  let pending = null;
  let duration = 0;
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (line.startsWith("#EXT-X-STREAM-INF")) {
      const attrs = line.includes(":") ? line.slice(line.indexOf(":") + 1) : "";
      const v = { url: "", bandwidth: null, width: null, height: null };
      for (const part of attrs.split(",")) {
        const [k, val] = part.split("=");
        if (!k || val === undefined) continue;
        const key = k.trim().toUpperCase();
        if (key === "BANDWIDTH") v.bandwidth = Number(val.trim()) || null;
        if (key === "RESOLUTION") { const mm = /(\d+)x(\d+)/.exec(val.trim()); if (mm) { v.width = Number(mm[1]); v.height = Number(mm[2]); } }
      }
      pending = v;
    } else if (line.startsWith("#EXTINF")) {
      const n = parseFloat(line.slice(line.indexOf(":") + 1).split(",")[0]);
      if (!isNaN(n)) duration += n;
    } else if (line && !line.startsWith("#") && pending) {
      pending.url = new URL(line, base).toString();
      out.push(pending);
      pending = null;
    }
  }
  return { variants: out, duration: duration || null };
}
function parseMedia(text, base) {
  const segs = [];
  let duration = 0;
  let pending = null;
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (line.startsWith("#EXTINF")) {
      const n = parseFloat(line.slice(line.indexOf(":") + 1).split(",")[0]);
      pending = isNaN(n) ? null : n;
    } else if (line && !line.startsWith("#")) {
      segs.push(new URL(line, base).toString());
      duration += pending || 0;
      pending = null;
    }
  }
  return { segs, duration: duration || null };
}
function seriesSlug(seriesUrl) {
  const path = new URL(seriesUrl).pathname.replace(/\/+$/, "");
  return decodeURIComponent(path.split("/").pop() || "");
}
async function ownEpisodes(seriesUrl) {
  const { status, text } = await page(seriesUrl);
  if (status !== 200) throw new Error(`series page HTTP ${status}`);
  const urls = [];
  for (const m of text.matchAll(RX_EPISODE_ABS)) urls.push(m[0].replace(/\\\//g, "/"));
  for (const m of text.matchAll(RX_EPISODE_REL)) urls.push("https://krmzy.org" + m[1]);
  const slug = seriesSlug(seriesUrl);
  const seen = new Set();
  const own = [];
  for (const u of urls) {
    if (!slug || !decodeURIComponent(u).includes(slug)) continue;
    if (seen.has(u)) continue;
    seen.add(u);
    own.push(u);
  }
  own.sort((a, b) => episodeNumber(a) - episodeNumber(b));
  return own;
}
async function seriesName(url) {
  const { status, text } = await page(url);
  if (status !== 200) return "";
  const m = RX_H1.exec(text);
  if (!m) return "";
  return htmlUnescape(m[1].replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim());
}
function isSeries(url) { try { return new URL(url).pathname.includes("/series/"); } catch { return false; } }
function platformFor(url) {
  try {
    const u = new URL(url);
    if (u.hostname.endsWith("krmzy.org")) return "krmzy";
    if (/\.m3u8(\?|$)/i.test(u.pathname + u.search)) return "hls";
    return "unsupported";
  } catch { return "unsupported"; }
}

// ---------------------------------------------------------------- runner rpc
async function rpc(env, which, body) {
  const binding = which === 1 ? env.R1 : which === 2 ? env.R2 : env.R3;
  if (!binding) throw new Error("runner " + which + " is not bound");
  const res = await binding.fetch("https://runner/_rpc", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
  const data = await res.json().catch(() => ({ ok: false, error: "runner returned " + res.status }));
  if (!data.ok) throw new Error("runner: " + (data.error || "unknown"));
  return data;
}

// Measure one variant: playlist, then HEAD a spread sample of segments and scale.
async function measureVariant(env, which, variantUrl, referer) {
  return rpc(env, which, { op: "measure_variant", url: variantUrl, referer, samples: PROBE_SAMPLES });
}

// ---------------------------------------------------------------- probe (extraction + sizes)
async function probeUrl(env, url, episode) {
  const platform = platformFor(url);
  let target = url;
  let title = "";
  if (platform === "krmzy") {
    if (isSeries(url)) {
      const eps = await ownEpisodes(url);
      if (!eps.length) throw new Error("no episode of this series on its page");
      if (episode === undefined || episode === null) {
        const name = (await seriesName(url)) || "Krmzy";
        return { kind: "episodes", title: name, episodes: eps };
      }
      const match = eps.find((u) => episodeNumber(u) === Number(episode));
      if (!match) throw new Error(`episode ${episode} is not on this series page`);
      target = match;
    }
    const servers = await krmzyServers(target);
    if (!servers.length) throw new Error("no servers in the episode payload");
    const errors = [];
    let chosen = null, master = null;
    for (const s of servers) {
      try { master = await serverMaster(s); chosen = s; break; } catch (e) { errors.push(s.label + ": " + e.message); }
    }
    if (!master) throw new Error("no server resolved: " + errors.join("; "));
    const mp = await page(master, chosen.referer);
    if (mp.status !== 200) throw new Error(`master HTTP ${mp.status}`);
    const { variants, duration } = parseVariants(mp.text, master);
    let rungs = variants;
    if (!rungs.length) rungs = [{ url: master, bandwidth: null, height: null }];
    title = (await seriesName(target).catch(() => "")) || chosen.label;
    const rows = [];
    const which = [1, 2, 3];
    const measured = await Promise.all(rungs.slice(0, 4).map((v, i) => measureVariant(env, which[i % 3], v.url, chosen.referer)));
    for (let i = 0; i < measured.length; i += 1) {
      const m = measured[i], v = rungs[i];
      if (!m.segments) continue;
      rows.push({
        height: v.height || m.height || 0,
        width: v.width || null,
        bytes: m.bytes,
        bytes_exact: false,
        segments: m.segments,
        seg_bytes_avg: m.avg,
        duration_s: m.duration || duration || null,
        url: v.url,
        referer: chosen.referer,
        server: chosen.label,
      });
    }
    if (!rows.length) throw new Error("no variant could be measured");
    return { kind: "qualities", title, duration_s: duration || rows[0].duration_s, rows, server: chosen.label };
  }
  if (platform === "hls") {
    const referer = new URL(url).origin + "/";
    const m = await rpc(env, 1, { op: "measure_variant", url, referer, samples: PROBE_SAMPLES });
    if (!m.segments) throw new Error("no segments in the playlist");
    return {
      kind: "qualities", title: new URL(url).hostname, duration_s: m.duration,
      rows: [{ height: m.height || 0, bytes: m.bytes, bytes_exact: false, segments: m.segments, seg_bytes_avg: m.avg, duration_s: m.duration, url, referer, server: "direct" }],
      server: "direct",
    };
  }
  throw new Error("unsupported link");
}

// Split a media playlist into parts: whole contiguous segments, at most
// PART_SEG_MAX of them and at most PART_BYTES_MAX bytes.
function planParts(playlist, avg) {
  const perPart = Math.max(1, Math.min(PART_SEG_MAX, Math.floor(PART_BYTES_MAX / Math.max(1, avg))));
  const parts = [];
  for (let i = 0; i < playlist.segs.length; i += perPart) {
    parts.push({ index: parts.length, segs: playlist.segs.slice(i, i + perPart), bytes: 0, state: "pending", sent: 0, seconds: 0 });
  }
  return parts;
}

// ---------------------------------------------------------------- Durable Object: one job
export class Job {
  constructor(state, env) {
    this.state = state;
    this.env = env;
  }

  async load() { return (await this.state.storage.get("job")) || null; }
  async save(job) { await this.state.storage.put("job", job); }

  async fetch(request) {
    const url = new URL(request.url);
    const body = request.method === "POST" ? await request.json().catch(() => ({})) : {};
    if (url.pathname === "/probe") return this.probe(body);
    if (url.pathname === "/start") return this.start(body);
    if (url.pathname === "/state") return json({ ok: true, job: await this.load() });
    return json({ ok: false, error: "unknown" }, 404);
  }

  async probe(body) {
    const existing = await this.load();
    const job = { ...(existing || {}), ...body, phase: "probing" };
    job.created = job.created || Date.now();
    await this.save(job);
    try {
      const result = await probeUrl(this.env, job.url, job.episode);
      job.probe = result;
      if (result.kind === "episodes") {
        job.phase = "choosing_episode";
        await this.save(job);
        const buttons = result.episodes.filter((u) => episodeNumber(u)).map((u) => ({
          text: "الحلقة " + episodeNumber(u),
          callback_data: `e:${job.id}:${episodeNumber(u)}`,
        }));
        const rows = [];
        for (let i = 0; i < buttons.length; i += 4) rows.push(buttons.slice(i, i + 4));
        await tg(this.env, "editMessageText", {
          chat_id: job.chat_id, message_id: job.message_id,
          text: `${result.title}\n\n${t(job.lang, "choose_episode")}`,
          reply_markup: { inline_keyboard: rows },
        });
        return json({ ok: true, kind: "episodes", episodes: result.episodes.length });
      }
      job.phase = "choosing_quality";
      await this.save(job);
      const head = [result.title, fmtDuration(result.duration_s)].filter(Boolean).join("  ·  ");
      const suffix = job.episode === undefined || job.episode === null ? "" : ":" + job.episode;
      const row = result.rows.map((r) => ({
        text: (r.height ? r.height + "p" : "file") + (r.bytes ? " · " + fmtBytes(r.bytes) : ""),
        callback_data: `q:${job.id}:${r.height || 0}${suffix}`,
      }));
      await tg(this.env, "editMessageText", {
        chat_id: job.chat_id, message_id: job.message_id,
        text: `${head}\n\n${t(job.lang, "choose_quality")}`,
        reply_markup: { inline_keyboard: [row] },
      });
      return json({ ok: true, kind: "qualities", rows: result.rows.length, sizes: result.rows.map((r) => r.bytes), server: result.server });
    } catch (err) {
      job.phase = "failed";
      job.error = String(err && err.message || err).slice(0, 300);
      await this.save(job);
      await tg(this.env, "editMessageText", { chat_id: job.chat_id, message_id: job.message_id, text: t(job.lang, "failed") });
      return json({ ok: false, error: job.error });
    }
  }

  async start(body) {
    const job = await this.load();
    if (!job) return json({ ok: false, error: "no job" }, 404);
    if (job.phase === "running" || job.phase === "done") return json({ ok: true, phase: job.phase, duplicate: true });
    const rows = (job.probe && job.probe.rows) || [];
    const height = Number(body.height || 0);
    const row = rows.find((r) => Number(r.height || 0) === height) || rows[rows.length - 1];
    if (!row) return json({ ok: false, error: "no such quality" }, 400);
    const label = row.height ? row.height + "p" : "file";
    job.quality = row;
    job.label = label;
    job.phase = "planning";
    await this.save(job);
    try {
      const mp = await page(row.url, row.referer);
      if (mp.status !== 200) throw new Error("playlist HTTP " + mp.status);
      const playlist = parseMedia(mp.text, row.url);
      if (!playlist.segs.length) throw new Error("the playlist has no segments");
      job.parts = planParts(playlist, row.seg_bytes_avg);
      job.all_parts = job.parts.length;
      if (body.max_parts) { job.parts = job.parts.slice(0, Number(body.max_parts)); job.test = true; }
      job.total_parts = job.parts.length;
      job.duration_s = playlist.duration || row.duration_s || null;
      job.segments = playlist.segs.length;
      job.phase = "running";
      job.started = Date.now();
      job.sent_bytes = 0;
      await this.save(job);
      await this.edit(job, t(job.lang, "downloading", { quality: label }) + "\n" + bar(0) + " 0% · 0/" + job.total_parts);
      await this.state.storage.setAlarm(Date.now() + 10);
      return json({ ok: true, parts: job.total_parts, segments: job.segments, phase: job.phase });
    } catch (err) {
      job.phase = "failed";
      job.error = String(err && err.message || err).slice(0, 300);
      await this.save(job);
      await this.edit(job, t(job.lang, "failed"));
      return json({ ok: false, error: job.error });
    }
  }

  async edit(job, text) {
    if (!job.message_id) return;
    if (text === job.last_text) return;
    const r = await tg(this.env, "editMessageText", { chat_id: job.chat_id, message_id: job.message_id, text, reply_markup: { inline_keyboard: [] } });
    if (r && r.ok) job.last_text = text;
  }

  async alarm() {
    let job = await this.load();
    if (!job || job.phase !== "running") return;
    const pending = job.parts.filter((p) => p.state === "pending" || p.state === "measuring").slice(0, MAX_PARTS_PER_ALARM);
    if (!pending.length) return this.finish(job);
    const results = await Promise.all(pending.map((part) =>
      this.runPart(job, part).then((r) => r).catch((e) => ({ index: part.index, error: String((e && e.message) || e).slice(0, 300) }))));
    job = await this.load();
    const bad = results.find((r) => r.error);
    if (bad) {
      const failedPart = job.parts.find((p) => p.index === bad.index);
      if (failedPart && !failedPart.retried) {
        // One retry from the source: a segment stream is idempotent, so a
        // truncated part costs one more pass, not a lost file.
        failedPart.retried = true;
        await this.save(job);
        await this.state.storage.setAlarm(Date.now() + 10);
        return;
      }
      job.phase = "failed";
      job.error = bad.error;
      await this.save(job);
      await this.edit(job, t(job.lang, "failed"));
      return;
    }
    for (const r of results) {
      const target = job.parts.find((p) => p.index === r.index);
      if (!target) continue;
      target.state = "done";
      target.bytes = r.bytes;
      target.sent = r.sent;
      target.seconds = r.seconds;
      target.file_id = r.file_id || null;
      target.kind = r.kind || null;
      target.played = r.played || null;
    }
    job.sent_bytes = job.parts.reduce((a, p) => a + (p.sent || 0), 0);
    const doneParts = job.parts.filter((p) => p.state === "done").length;
    job.done_parts = doneParts;
    await this.save(job);
    const pct = (doneParts / job.total_parts) * 100;
    const line = `${t(job.lang, "downloading", { quality: job.label })}\n${bar(pct)} ${Math.round(pct)}% · ${doneParts}/${job.total_parts}` +
      (job.sent_bytes ? " · " + fmtBytes(job.sent_bytes) : "");
    await this.edit(job, line);
    if (job.parts.some((p) => p.state !== "done")) {
      await this.state.storage.setAlarm(Date.now() + 10);
    } else {
      await this.finish(job);
    }
  }

  async runPart(job, part) {
    const which = (part.index % 3) + 1;
    const measured = await rpc(this.env, which, { op: "measure", segs: part.segs, referer: job.quality.referer });
    if (!measured.total) throw new Error("part " + part.index + ": no segment length");
    const caption = [job.probe && job.probe.title, `part ${part.index + 1}/${job.total_parts}`].filter(Boolean).join(" · ");
    const started = Date.now();
    const sent = await rpc(this.env, which, {
      op: "upload",
      chat_id: job.chat_id,
      segs: part.segs,
      referer: job.quality.referer,
      total: measured.total,
      index: part.index,
      count: job.total_parts,
      caption,
      duration: job.duration_s,
      width: job.quality.width,
      height: job.quality.height,
      // A concatenated MPEG-TS part is a valid MPEG-TS stream; Telegram's edge
      // drops a part whose filename extension it does not know (".ts" gets an
      // empty 400), so the part is named .mp4 and the bytes are untouched.
      ext: "mp4",
    });
    return {
      index: part.index,
      bytes: measured.total,
      sent: sent.bytes || measured.total,
      seconds: Math.round(((Date.now() - started) / 100) / 10),
      file_id: sent.file_id || null,
      kind: sent.kind || null,
      played: sent.played || null,
    };
  }

  async finish(job) {
    job.phase = "done";
    job.finished = Date.now();
    await this.save(job);
    const total = job.parts.reduce((a, p) => a + (p.sent || 0), 0);
    const doneText = t(job.lang, "done", { quality: job.label, size: fmtBytes(total) }) +
      (job.test ? ` (test run: ${job.total_parts} of ${job.all_parts} parts)` : "");
    await this.edit(job, doneText);
  }
}

// ---------------------------------------------------------------- runner side
function segHeaders(referer) {
  return { "user-agent": UA, "accept": "*/*", "referer": referer || HOME + "/", "cache-control": "max-age=0" };
}
async function segLength(url, referer) {
  try {
    const r = await fetch(url, { method: "HEAD", headers: segHeaders(referer) });
    const cl = r.headers.get("content-length");
    if (r.status === 200 && cl && /^\d+$/.test(cl) && Number(cl) > 0) return Number(cl);
  } catch (e) { /* fall through to the range probe */ }
  try {
    const r = await fetch(url, { headers: { ...segHeaders(referer), range: "bytes=0-0" } });
    const total = (r.headers.get("content-range") || "").split("/").pop();
    if (r.status === 206 && total && /^\d+$/.test(total)) { if (r.body) await r.body.cancel(); return Number(total); }
    if (r.body) await r.body.cancel();
  } catch (e) { /* unknown */ }
  return null;
}
async function mapLimit(items, limit, fn) {
  const out = new Array(items.length);
  let next = 0;
  const workers = new Array(Math.min(limit, items.length)).fill(0).map(async () => {
    while (true) {
      const i = next++;
      if (i >= items.length) return;
      out[i] = await fn(items[i], i);
    }
  });
  await Promise.all(workers);
  return out;
}
function boundary() {
  return "----dowupl" + Math.random().toString(36).slice(2) + Date.now().toString(36);
}
function enc(s) { return new TextEncoder().encode(s); }

function multipartStream(segs, referer, pre, tail, window) {
  const width = Math.max(1, Math.min(6, window || 1));
  let started = false;
  let index = -1;
  let reader = null;
  const queue = [];           // in-flight segment responses, in playlist order
  const pump = () => {
    while (queue.length < width && index + 1 < segs.length) {
      index += 1;
      queue.push(fetch(segs[index], { headers: segHeaders(referer) }));
    }
  };
  return new ReadableStream({
    async pull(controller) {
      if (!started) { started = true; controller.enqueue(pre); return; }
      if (reader) {
        const { done, value } = await reader.read();
        if (!done) { controller.enqueue(value); return; }
        reader = null;
      }
      pump();
      if (queue.length) {
        const res = await queue.shift();
        if (!res.ok || !res.body) throw new Error("segment HTTP " + res.status);
        reader = res.body.getReader();
        return;
      }
      controller.enqueue(tail);
      controller.close();
    },
  });
}

async function doUpload(env, p) {
  const B = boundary();
  const field = (n, v) => `--${B}\r\nContent-Disposition: form-data; name="${n}"\r\n\r\n${v}\r\n`;
  let pre = "";
  const fields = {
    chat_id: p.chat_id,
    caption: p.caption,
    supports_streaming: "true",
    duration: p.duration ? Math.round(p.duration) : undefined,
    width: p.width || undefined,
    height: p.height || undefined,
  };
  for (const [k, v] of Object.entries(fields)) if (v !== undefined && v !== null && v !== "") pre += field(k, v);
  const fieldName = p.field || (p.method === "sendDocument" ? "document" : "video");
  const ext = p.ext || "ts";
  pre += `--${B}\r\nContent-Disposition: form-data; name="${fieldName}"; filename="part-${String(p.index + 1).padStart(2, "0")}.${ext}"\r\nContent-Type: video/mp2t\r\n\r\n`;
  const tail = `\r\n--${B}--\r\n`;
  const preB = enc(pre), tailB = enc(tail);
  const length = preB.length + p.total + tailB.length;
  const started = Date.now();
  const send = async (declared) => {
    const headers = { "content-type": `multipart/form-data; boundary=${B}` };
    if (declared) headers["content-length"] = String(length);
    return fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${p.method || "sendVideo"}`, {
      method: "POST", headers, body: multipartStream(p.segs, p.referer, preB, tailB, p.window || 4), duplex: "half",
    });
  };
  let mode = "content-length";
  let res;
  try {
    res = await send(true);
  } catch (err) {
    mode = "chunked";
    res = await send(false);
  }
  const text = await res.text();
  let data = {};
  try { data = JSON.parse(text); } catch { data = { ok: false, description: text.slice(0, 200) }; }
  const seconds = (Date.now() - started) / 1000;
  if (!data.ok) {
    return { ok: false, error: data.description || "telegram " + res.status, body: text.slice(0, 300), status: res.status, seconds: Math.round(seconds * 10) / 10, declared: length };
  }
  const result = data.result || {};
  const video = result.video || null;
  const document = result.document || null;
  return {
    ok: true,
    kind: video ? "video" : "document",
    file_id: (video || document || {}).file_id || null,
    bytes: (video || document || {}).file_size || null,
    declared: length,
    length_mode: mode,
    wire: "the Workers runtime sends a streaming body chunked, so the declared length is not on the wire",
    seconds: Math.round(seconds * 10) / 10,
    mb_s: Math.round((length / 1048576 / Math.max(0.001, seconds)) * 100) / 100,
    played: video ? { duration: video.duration, width: video.width, height: video.height, mime: video.mime_type, has_thumb: !!video.thumb, thumb_file_id: video.thumb ? video.thumb.file_id : null } : null,
    message_id: result.message_id || null,
    result,
  };
}

async function handleRpc(env, body) {
  if (body.op === "measure") {
    const started = Date.now();
    const lengths = await mapLimit(body.segs, 6, (u) => segLength(u, body.referer));
    const known = lengths.filter((n) => n);
    const total = known.reduce((a, b) => a + b, 0);
    return json({ ok: true, total, known: known.length, count: lengths.length, ms: Date.now() - started, lengths });
  }
  if (body.op === "measure_variant") {
    const started = Date.now();
    const { status, text } = await page(body.url, body.referer);
    if (status !== 200) return json({ ok: false, error: "playlist HTTP " + status });
    const playlist = parseMedia(text, body.url);
    if (!playlist.segs.length) return json({ ok: false, error: "no segments" });
    const n = Math.min(body.samples || 24, playlist.segs.length);
    const step = Math.max(1, Math.floor(playlist.segs.length / n));
    const picks = [];
    for (let i = 0; i < playlist.segs.length && picks.length < n; i += step) picks.push(playlist.segs[i]);
    const lengths = await mapLimit(picks, 6, (u) => segLength(u, body.referer));
    const known = lengths.filter((x) => x);
    if (!known.length) return json({ ok: false, error: "no segment length" });
    const avg = known.reduce((a, b) => a + b, 0) / known.length;
    const height = null;
    return json({
      ok: true, segments: playlist.segs.length, sampled: known.length, avg,
      bytes: Math.round(avg * playlist.segs.length), duration: playlist.duration, height, ms: Date.now() - started,
    });
  }
  if (body.op === "upload") {
    try {
      return json({ ok: true, ...(await doUpload(env, body)) });
    } catch (err) {
      return json({ ok: false, error: String(err && err.message || err).slice(0, 300) });
    }
  }
  if (body.op === "throughput") {
    const started = Date.now();
    let bytes = 0;
    const one = async (u) => {
      const r = await fetch(u, { headers: segHeaders(body.referer) });
      if (!r.ok) throw new Error("segment HTTP " + r.status);
      const buf = await r.arrayBuffer();
      bytes += buf.byteLength;
    };
    if (body.window && body.window > 1) {
      await mapLimit(body.segs, body.window, one);
    } else {
      for (const u of body.segs) await one(u);
    }
    const ms = Date.now() - started;
    return json({ ok: true, bytes, segments: body.segs.length, window: body.window || 1, ms, mb_s: Math.round((bytes / 1048576 / Math.max(0.001, ms / 1000)) * 100) / 100 });
  }
  if (body.op === "echo") {
    // Stream a part to an echo service instead of Telegram: proves the body
    // arrived with the declared length and byte count without sending anything.
    const B = boundary();
    const pre = `--${B}\r\nContent-Disposition: form-data; name="marker"\r\n\r\ndowupl-edge\r\n--${B}\r\nContent-Disposition: form-data; name="file"; filename="part.ts"\r\nContent-Type: video/mp2t\r\n\r\n`;
    const tail = `\r\n--${B}--\r\n`;
    const preB = enc(pre), tailB = enc(tail);
    const length = preB.length + body.total + tailB.length;
    const started = Date.now();
    const res = await fetch("https://httpbin.org/anything", {
      method: "POST",
      headers: { "content-type": `multipart/form-data; boundary=${B}`, "content-length": String(length) },
      body: multipartStream(body.segs, body.referer, preB, tailB, body.window || 4),
      duplex: "half",
    });
    const data = await res.json().catch(() => ({}));
    return json({
      ok: res.ok, status: res.status, declared: length,
      echoed_headers: data.headers || null,
      file_bytes: data.files ? String(data.files.file || "").length : null,
      marker: data.form ? data.form.marker : null,
      seconds: Math.round(((Date.now() - started) / 1000) * 10) / 10,
    });
  }
  return json({ ok: false, error: "unknown op" }, 400);
}

// ---------------------------------------------------------------- webhook
async function getLang(env, userId) { return (await env.DOWUPL_EDGE.get(`lang:${userId}`)) || "ar"; }
async function setLang(env, userId, lang) { await env.DOWUPL_EDGE.put(`lang:${userId}`, lang, { expirationTtl: LANG_TTL }); }

async function handleMessage(env, msg) {
  const chatId = msg.chat.id;
  const userId = (msg.from && msg.from.id) || chatId;
  const lang = await getLang(env, userId);
  const text = (msg.text || "").trim();

  if (text === "/start" || text.startsWith("/start ")) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "start") });
    return { handled: "start", message_id: (r.result || {}).message_id || null };
  }
  if (text === "/help" || text.startsWith("/help ")) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "help") });
    return { handled: "help", message_id: (r.result || {}).message_id || null };
  }
  if (text === "/lang" || text.startsWith("/lang ")) {
    const r = await tg(env, "sendMessage", {
      chat_id: chatId, text: t(lang, "lang_prompt"),
      reply_markup: { inline_keyboard: [[{ text: "العربية", callback_data: "lang:ar" }, { text: "English", callback_data: "lang:en" }]] },
    });
    return { handled: "lang", message_id: (r.result || {}).message_id || null };
  }
  if (text.startsWith("/")) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "help") });
    return { handled: "unknown_command", message_id: (r.result || {}).message_id || null };
  }
  if (!/^https?:\/\//i.test(text)) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "not_a_link") });
    return { handled: "not_a_link", message_id: (r.result || {}).message_id || null };
  }
  const sent = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "processing") });
  const job = {
    id: crypto.randomUUID(), url: text, chat_id: chatId,
    message_id: (sent.result || {}).message_id || null, lang,
  };
  const stub = env.JOB.get(env.JOB.idFromName(job.id));
  const res = await stub.fetch("https://job/probe", { method: "POST", body: JSON.stringify(job) });
  const data = await res.json().catch(() => ({}));
  return { handled: "queued", job_id: job.id, probe: data };
}

async function handleCallback(env, cq) {
  await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });
  const data = cq.data || "";
  const chatId = cq.message && cq.message.chat && cq.message.chat.id;
  const userId = (cq.from && cq.from.id) || chatId;
  const lang = await getLang(env, userId);

  if (data.startsWith("lang:")) {
    const code = data.slice(5) === "en" ? "en" : "ar";
    await setLang(env, userId, code);
    await tg(env, "editMessageText", { chat_id: chatId, message_id: (cq.message || {}).message_id || null, text: t(code, "lang_set") });
    return { handled: "lang_callback", lang: code };
  }
  const [kind, jobId, arg, ep, mp] = data.split(":");
  if (!jobId) return { handled: "bad_callback" };
  const stub = env.JOB.get(env.JOB.idFromName(jobId));
  if (kind === "q") {
    const res = await stub.fetch("https://job/start", { method: "POST", body: JSON.stringify({ height: Number(arg), episode: ep === undefined || ep === "" ? undefined : Number(ep), max_parts: mp === undefined || mp === "" ? undefined : Number(mp) }) });
    const out = await res.json().catch(() => ({}));
    return { handled: "quality_chosen", job_id: jobId, extra: out };
  }
  if (kind === "e") {
    const res = await stub.fetch("https://job/probe", {
      method: "POST",
      body: JSON.stringify({ id: jobId, chat_id: chatId, message_id: (cq.message || {}).message_id || null, lang, episode: Number(arg) }),
    });
    const out = await res.json().catch(() => ({}));
    return { handled: "episode_chosen", job_id: jobId, extra: out };
  }
  return { handled: "ignored" };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === "/_rpc" && request.method === "POST") {
      return handleRpc(env, await request.json().catch(() => ({})));
    }
    if (url.pathname === "/_state" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      const stub = env.JOB.get(env.JOB.idFromName(body.id));
      return stub.fetch("https://job/state");
    }
    if (url.pathname === "/_selftest" && request.method === "POST") {
      if (!constantTimeEqual(request.headers.get("x-telegram-bot-api-secret-token") || "", env.TELEGRAM_SECRET || "-")) {
        return new Response("forbidden", { status: 401 });
      }
      return handleRpc(env, await request.json().catch(() => ({})));
    }
    if (request.method !== "POST" || url.pathname !== "/tg") {
      return new Response("ok", { status: 200 });
    }
    if (!constantTimeEqual(request.headers.get("x-telegram-bot-api-secret-token") || "", env.TELEGRAM_SECRET || "-")) {
      return new Response("forbidden", { status: 401 });
    }
    let update;
    try { update = await request.json(); } catch { return new Response("ok", { status: 200 }); }

    if (update.update_id !== undefined) {
      const seen = await env.DOWUPL_EDGE.get(`u:${update.update_id}`);
      if (seen) return json({ ok: true, handled: "duplicate" });
      await env.DOWUPL_EDGE.put(`u:${update.update_id}`, "1", { expirationTtl: DEDUPE_TTL });
    }
    try {
      if (update.message) return json({ ok: true, ...(await handleMessage(env, update.message)) });
      if (update.callback_query) return json({ ok: true, ...(await handleCallback(env, update.callback_query)) });
      return json({ ok: true, handled: "ignored" });
    } catch (err) {
      return json({ ok: true, handled: "error", error: String(err && err.message || err).slice(0, 200) });
    }
  },
};
