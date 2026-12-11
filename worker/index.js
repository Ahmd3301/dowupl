// DowUplBot front door.
//
// The Worker receives the update, answers it, dispatches one GitHub Actions run
// and stops. It never learns the outcome: the Action owns every edit after the
// first "processing" message, so there is no queue, no state machine and no
// callback endpoint here. What stays is the webhook secret check, update dedupe,
// the AR/EN strings, each user's language, and one KV entry per job
// (job:<id> -> {url, chat_id, message_id, lang}) so a button tap knows which link
// and which message it belongs to.
//
// Two requests from the same user are two independent Action runs.

import { t } from "./strings.js";

const SUPPORTED_HOSTS = ["krmzy", "topcin"];
const DEDUPE_TTL = 60 * 15;
const LANG_TTL = 60 * 60 * 24 * 365;
const JOB_TTL = 60 * 60 * 24;

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8" },
  });
}

function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let out = 0;
  for (let i = 0; i < a.length; i += 1) out |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return out === 0;
}

async function tg(env, method, payload) {
  const res = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  return res.json().catch(() => ({}));
}

function isSupported(url) {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return SUPPORTED_HOSTS.some((h) => host.includes(h));
  } catch {
    return false;
  }
}

async function getLang(env, userId) {
  return (await env.DOWUPL_KV.get(`lang:${userId}`)) || "ar";
}

async function setLang(env, userId, lang) {
  await env.DOWUPL_KV.put(`lang:${userId}`, lang, { expirationTtl: LANG_TTL });
}

async function saveJob(env, job) {
  await env.DOWUPL_KV.put(`job:${job.id}`, JSON.stringify(job), { expirationTtl: JOB_TTL });
}

async function loadJob(env, jobId) {
  if (!jobId) return null;
  const raw = await env.DOWUPL_KV.get(`job:${jobId}`);
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

// Fire and forget: the run reports to Telegram itself, so a dispatch that
// returns 204 is the whole of this Worker's knowledge about the job.
async function dispatch(env, eventType, payload) {
  const res = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/dispatches`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${env.GITHUB_TOKEN}`,
      accept: "application/vnd.github+json",
      "content-type": "application/json",
      "user-agent": "dowupl-worker",
    },
    body: JSON.stringify({ event_type: eventType, client_payload: payload }),
  });
  return res.status;
}

function payloadFor(job, extra = {}) {
  return {
    job_id: job.id,
    url: job.url,
    chat_id: job.chat_id,
    message_id: job.message_id,
    lang: job.lang,
    ...extra,
  };
}

// ------------------------------------------------------------------ commands
async function handleMessage(env, msg) {
  const chatId = msg.chat.id;
  const userId = msg.from?.id ?? chatId;
  const lang = await getLang(env, userId);
  const text = (msg.text || "").trim();

  if (text === "/start" || text.startsWith("/start ")) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "start") });
    return { handled: "start", message_id: r?.result?.message_id ?? null };
  }

  if (text === "/help" || text.startsWith("/help ")) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "help") });
    return { handled: "help", message_id: r?.result?.message_id ?? null };
  }

  if (text === "/lang" || text.startsWith("/lang ")) {
    const r = await tg(env, "sendMessage", {
      chat_id: chatId,
      text: t(lang, "lang_prompt"),
      reply_markup: {
        inline_keyboard: [
          [
            { text: "العربية", callback_data: "lang:ar" },
            { text: "English", callback_data: "lang:en" },
          ],
        ],
      },
    });
    return { handled: "lang", message_id: r?.result?.message_id ?? null };
  }

  if (text.startsWith("/")) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "help") });
    return { handled: "unknown_command", message_id: r?.result?.message_id ?? null };
  }

  if (!/^https?:\/\//i.test(text)) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "not_a_link") });
    return { handled: "not_a_link", message_id: r?.result?.message_id ?? null };
  }

  if (!isSupported(text)) {
    const r = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "unsupported") });
    return { handled: "unsupported", message_id: r?.result?.message_id ?? null };
  }

  const sent = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "processing") });
  const job = {
    id: crypto.randomUUID(),
    url: text,
    chat_id: chatId,
    message_id: sent?.result?.message_id ?? null,
    lang,
  };
  await saveJob(env, job);
  const status = await dispatch(env, "dowupl_job", payloadFor(job));
  if (!(status >= 200 && status < 300)) {
    // The run never started, so nothing will ever edit this message. Saying so
    // is the one thing the Worker still knows about the job.
    await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: job.message_id,
      text: t(lang, "failed"),
    });
    return { handled: "dispatch_failed", job_id: job.id, status };
  }
  return { handled: "queued", job_id: job.id, status };
}

async function handleCallback(env, cq) {
  await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });

  const data = cq.data || "";
  const chatId = cq.message?.chat?.id;
  const userId = cq.from?.id ?? chatId;
  const lang = await getLang(env, userId);

  if (data.startsWith("lang:")) {
    const langCode = data.slice(5) === "en" ? "en" : "ar";
    await setLang(env, userId, langCode);
    await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: cq.message?.message_id ?? null,
      text: t(langCode, "lang_set"),
    });
    return { handled: "lang_callback", lang: langCode };
  }

  // e:<job>:<episode number>  a tap on the episode menu
  // q:<job>:<height>[:<num>]  a tap on a quality button
  //
  // The number, not a list index: the site adds episodes, and an index that
  // shifts between rendering the menu and the tap would silently hand the user
  // the episode next to the one they pressed.
  const [kind, jobId, arg, ep] = data.split(":");
  const job = await loadJob(env, jobId);
  if (!job) {
    await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: cq.message?.message_id ?? null,
      text: t(lang, "failed"),
    });
    return { handled: "unknown_job", job_id: jobId };
  }

  const extra = {};
  if (kind === "e") extra.episode = Number(arg);
  if (kind === "q") {
    extra.quality = arg;
    if (ep !== undefined && ep !== "") extra.episode = Number(ep);
  }
  const status = await dispatch(env, kind === "q" ? "dowupl_download" : "dowupl_job", payloadFor(job, extra));
  if (!(status >= 200 && status < 300)) {
    await tg(env, "editMessageText", {
      chat_id: job.chat_id,
      message_id: job.message_id,
      text: t(job.lang, "failed"),
    });
    return { handled: "dispatch_failed", job_id: jobId, status };
  }
  return { handled: kind === "q" ? "quality_chosen" : "episode_chosen", job_id: jobId, extra };
}

// ------------------------------------------------------------------ entry
export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method !== "POST" || url.pathname !== "/tg") {
      return new Response("ok", { status: 200 });
    }

    const secret = request.headers.get("x-telegram-bot-api-secret-token") || "";
    if (!constantTimeEqual(secret, env.TELEGRAM_SECRET)) {
      return new Response("forbidden", { status: 401 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("ok", { status: 200 });
    }

    if (update.update_id !== undefined) {
      const seen = await env.DOWUPL_KV.get(`u:${update.update_id}`);
      if (seen) return json({ ok: true, handled: "duplicate" });
      await env.DOWUPL_KV.put(`u:${update.update_id}`, "1", { expirationTtl: DEDUPE_TTL });
    }

    try {
      if (update.message) return json({ ok: true, ...(await handleMessage(env, update.message)) });
      if (update.callback_query) return json({ ok: true, ...(await handleCallback(env, update.callback_query)) });
      return json({ ok: true, handled: "ignored" });
    } catch (err) {
      // Always 200: a non-200 makes Telegram retry the same update forever.
      return json({ ok: true, handled: "error", error: String(err).slice(0, 200) });
    }
  },
};
