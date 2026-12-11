// One Durable Object per user. It owns that user's queue and every job's state.
//
// Why per user rather than one coordinator: ordering is a per-user promise
// ("a second request from the same user waits"), and per-user instances give
// that without a global bottleneck or cross-user head-of-line blocking. Each
// instance serialises its own requests, so two enqueues cannot race.
//
// Exactly one dispatch per job: the job records <kind>_dispatched before the
// GitHub call and the flag is persisted first. A crash after the flag but
// before the call is recovered by the alarm, which re-dispatches only while the
// job has not advanced and attempts < 3. The Action dedupes on job_id, so even
// that retry cannot produce two downloads.
//
// Retry-safe callbacks: states only move forward. An event whose state is
// behind the job's current state is ignored, and the Telegram edit is skipped
// when the text is unchanged, so a duplicate post changes nothing.

import { t } from "./strings.js";


// ---------------------------------------------------------------- formatting
function fmtBytes(n) {
  if (!n) return "";
  if (n >= 1073741824) return (n / 1073741824).toFixed(2) + "GB";
  if (n >= 1048576) return Math.round(n / 1048576) + "MB";
  if (n >= 1024) return Math.round(n / 1024) + "KB";
  return n + "B";
}
function fmtSpeed(bps) {
  if (!bps) return "";
  if (bps >= 1048576) return (bps / 1048576).toFixed(1) + "MB/s";
  if (bps >= 1024) return Math.round(bps / 1024) + "KB/s";
  return bps + "B/s";
}
function fmtEta(s) {
  if (s === null || s === undefined) return "";
  const m = Math.floor(s / 60), sec = Math.max(0, Math.round(s % 60));
  return `${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
}
function bar(pct) {
  const filled = Math.max(0, Math.min(10, Math.round((pct / 100) * 10)));
  return "\u2593".repeat(filled) + "\u2591".repeat(10 - filled);
}

const RANK = { queued: 0, probing: 1, ready: 2, series: 2, downloading: 3, uploading: 4, done: 5, failed: 5 };
const TERMINAL = new Set(["done", "failed"]);
const MAX_ATTEMPTS = 3;
const RETRY_AFTER_MS = 120000;

export class JobQueue {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.storage = state.storage;
  }

  async load() {
    return (await this.storage.get("data")) || { jobs: {}, order: [] };
  }

  async save(data) {
    await this.storage.put("data", data);
  }

  async json(body, status = 200) {
    return new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json; charset=utf-8" },
    });
  }

  async tg(method, payload) {
    const res = await fetch(`https://api.telegram.org/bot${this.env.TELEGRAM_BOT_TOKEN}/${method}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    return res.json();
  }

  async github(eventType, payload) {
    const res = await fetch(`https://api.github.com/repos/${this.env.GITHUB_REPO}/dispatches`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${this.env.GITHUB_TOKEN}`,
        accept: "application/vnd.github+json",
        "content-type": "application/json",
        "user-agent": "dowupl-worker",
      },
      body: JSON.stringify({ event_type: eventType, client_payload: payload }),
    });
    return res.status;
  }

  // ---------------------------------------------------------------- queue
  async enqueue(job) {
    const data = await this.load();
    if (data.jobs[job.id]) return { job: data.jobs[job.id], created: false };

    const sent = await this.tg("sendMessage", {
      chat_id: job.chat_id,
      text: t(job.lang, "processing"),
    });
    job.message_id = sent?.result?.message_id ?? null;
    job.state = "queued";
    job.created = Date.now();
    job.updated = job.created;
    data.jobs[job.id] = job;
    data.order.push(job.id);
    await this.save(data);

    await this.pump(data);
    return { job, created: true };
  }

  // The head of the queue is the only job allowed to run.
  async pump(data) {
    const now = Date.now();
    for (const id of data.order) {
      const job = data.jobs[id];
      // "series" is a menu the user is browsing, not work in flight: it must
      // not hold the queue behind it.
      if (!job || TERMINAL.has(job.state) || job.state === "series") continue;
      // A job that has not moved in 15 minutes must not block the user forever.
      if (job.updated && now - job.updated > 15 * 60 * 1000) {
        job.state = "failed";
        job.updated = now;
        await this.save(data);
        await this.editMessage(job, t(job.lang || "ar", "failed"));
        continue;
      }
      if (job.state === "queued" && !job.probe_dispatched) {
        job.probe_dispatched = true;
        job.probe_attempts = (job.probe_attempts || 0) + 1;
        job.updated = Date.now();
        await this.save(data);
        const status = await this.github(job.kind === "series" ? "dowupl_series" : "dowupl_probe", {
          job_id: job.id,
          url: job.url,
          chat_id: job.chat_id,
          user_id: job.user_id,
          lang: job.lang,
        });
        if (status >= 200 && status < 300) {
          job.state = "probing";
          job.updated = Date.now();
          await this.save(data);
        } else {
          job.probe_dispatched = false;
          await this.save(data);
        }
        await this.scheduleRetry(data);
      }
      return; // only the head runs
    }
    await this.scheduleRetry(data);
  }

  async scheduleRetry(data) {
    const now = Date.now();
    const stuck = Object.values(data.jobs).some(
      (j) =>
        !TERMINAL.has(j.state) &&
        ((j.probe_dispatched && j.state === "queued") ||
          (j.download_dispatched && j.state === "ready")) &&
        now - j.updated > RETRY_AFTER_MS &&
        (j.probe_attempts || 0) <= MAX_ATTEMPTS &&
        (j.download_attempts || 0) <= MAX_ATTEMPTS,
    );
    const pending = Object.values(data.jobs).some((j) => !TERMINAL.has(j.state));
    if (stuck || pending) {
      const current = await this.storage.getAlarm();
      if (current === null) await this.storage.setAlarm(now + RETRY_AFTER_MS);
    }
  }

  async alarm() {
    const data = await this.load();
    const now = Date.now();
    for (const job of Object.values(data.jobs)) {
      if (TERMINAL.has(job.state)) continue;
      if (job.state === "queued" && job.probe_dispatched && now - job.updated > RETRY_AFTER_MS) {
        if ((job.probe_attempts || 0) < MAX_ATTEMPTS) {
          job.probe_dispatched = false;
          job.updated = now;
          await this.save(data);
        }
      }
      if (job.state === "ready" && job.download_dispatched && now - job.updated > RETRY_AFTER_MS) {
        if ((job.download_attempts || 0) < MAX_ATTEMPTS) {
          job.download_dispatched = false;
          job.updated = now;
          await this.save(data);
        }
      }
    }
    await this.pump(data);
  }

  // ---------------------------------------------------------------- events
  async event(jobId, nextState, patch) {
    const data = await this.load();
    const job = data.jobs[jobId];
    if (!job) return { applied: false, reason: "unknown_job" };

    const cur = RANK[job.state] ?? 0;
    const next = RANK[nextState] ?? 0;
    if (next < cur) return { applied: false, reason: "stale", job };

    Object.assign(job, patch || {});
    job.state = nextState;
    job.updated = Date.now();

    const text = this.textFor(job, nextState);
    if (text && job.message_id && text !== job.last_text) {
      job.last_text = text;
      await this.save(data);
      await this.editMessage(job, text);
    } else {
      await this.save(data);
    }

    if (nextState === "downloading" && !job.download_dispatched) {
      job.download_dispatched = true;
      job.download_attempts = (job.download_attempts || 0) + 1;
      await this.save(data);
      const status = await this.github("dowupl_download", {
        job_id: job.id,
        url: job.url,
        chat_id: job.chat_id,
        user_id: job.user_id,
        quality: job.quality,
        lang: job.lang,
      });
      if (!(status >= 200 && status < 300)) {
        job.download_dispatched = false;
        await this.save(data);
      }
    }

    if (TERMINAL.has(nextState)) await this.pump(data);
    return { applied: true, job };
  }

  textFor(job, state) {
    const lang = job.lang;
    const p = job.progress || {};
    if (state === "downloading") {
      const head = t(lang, "downloading", { quality: job.quality || "" });
      if (p.pct === undefined) return head;
      const bits = [fmtBytes(p.size), fmtSpeed(p.speed), p.eta ? fmtEta(p.eta) + " left" : ""]
        .filter(Boolean)
        .join(" · ");
      return `${head}\n${bar(p.pct)} ${p.pct}%${bits ? "\n" + bits : ""}`;
    }
    if (state === "uploading") {
      // tdlight exposes no upload progress, so this is deliberately a state,
      // not a percentage: an honest "uploading" beats a bar stuck at 0%.
      const head = t(lang, "uploading");
      const bits = [fmtBytes(job.bytes), job.parts > 1 ? `${job.part || 1}/${job.parts}` : ""]
        .filter(Boolean)
        .join(" · ");
      return bits ? `${head}\n${bits}` : head;
    }
    if (state === "done") {
      return t(lang, "done", { quality: job.quality || "", size: fmtBytes(job.bytes) });
    }
    if (state === "series") {
      const head = job.title || "";
      return `${head}\n\n${t(lang, "choose_episode")}`;
    }
    if (state === "ready") {
      const head = [job.title, job.duration_s ? `${Math.round(job.duration_s)}s` : null]
        .filter(Boolean)
        .join("  ·  ");
      return `${head}\n\n${t(lang, "choose_quality")}`;
    }
    if (state === "downloading") return t(lang, "downloading", { quality: job.quality || "" });
    if (state === "done") return t(lang, "done");
    if (state === "failed") return t(lang, "failed");
    return null;
  }

  async editMessage(job, text) {
    const payload = { chat_id: job.chat_id, message_id: job.message_id, text };
    if (job.state === "series" && Array.isArray(job.episodes) && job.episodes.length) {
      const buttons = job.episodes.slice(0, 60).map((e, i) => ({
        text: e.label || String(i + 1),
        callback_data: `e:${job.id}:${i}`,
      }));
      const rows = [];
      for (let i = 0; i < buttons.length; i += 4) rows.push(buttons.slice(i, i + 4));
      payload.reply_markup = { inline_keyboard: rows };
    }
    if (job.state === "ready" && Array.isArray(job.formats) && job.formats.length) {
      const row = job.formats.map((f) => ({
        text: f.label || `${f.height}p`,
        callback_data: `q:${job.id}:${f.height}`,
      }));
      payload.reply_markup = { inline_keyboard: [row] };
    }
    await this.tg("editMessageText", payload);
  }

  // ---------------------------------------------------------------- entry
  async fetch(request) {
    const body = await request.json().catch(() => ({}));
    if (body.op === "enqueue") return this.json(await this.enqueue(body.job));
    if (body.op === "event") return this.json(await this.event(body.job_id, body.state, body.patch));
    if (body.op === "get") {
      const data = await this.load();
      return this.json({ job: data.jobs[body.job_id] || null });
    }
    if (body.op === "state") {
      const data = await this.load();
      return this.json({ jobs: data.jobs, order: data.order });
    }
    return this.json({ error: "unknown op" }, 400);
  }
}
