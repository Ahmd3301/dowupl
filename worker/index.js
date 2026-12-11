// DowUplBot front door.
//
// The Worker owns the webhook and the commands. Everything about a job - queue
// position, state, the Telegram message it edits - lives in the user's Durable
// Object (see queue.js). The Action posts back to /action, which is the only
// path that can move a job forward.

import { STRINGS, t } from "./strings.js";

// The Durable Object class must be exported from the entrypoint.
export { JobQueue } from "./queue.js";

const SUPPORTED_HOSTS = ["krmzy"];
const DEDUPE_TTL = 60 * 15;
const LANG_TTL = 60 * 60 * 24 * 365;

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
  return res.json();
}

function isSeries(url) {
  try {
    return /\/series\//i.test(new URL(url).pathname);
  } catch {
    return false;
  }
}

function isSupported(url) {
  try {
    const host = new URL(url).hostname.toLowerCase();
    return SUPPORTED_HOSTS.some((h) => host.includes(h));
  } catch {
    return false;
  }
}

async function userQueue(env, userId) {
  const id = env.JOBS.idFromName(`user:${userId}`);
  return env.JOBS.get(id);
}

async function getLang(env, userId) {
  return (await env.DOWUPL_KV.get(`lang:${userId}`)) || "ar";
}

async function setLang(env, userId, lang) {
  await env.DOWUPL_KV.put(`lang:${userId}`, lang, { expirationTtl: LANG_TTL });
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

  const stub = await userQueue(env, userId);
  const kind = isSeries(text) ? "series" : "episode";
  const job = { id: crypto.randomUUID(), user_id: userId, chat_id: chatId, url: text, lang, kind };
  const res = await stub.fetch("https://queue/enqueue", {
    method: "POST",
    body: JSON.stringify({ op: "enqueue", job }),
  });
  const out = await res.json();
  return { handled: kind === "series" ? "series_queued" : "queued", job_id: out.job?.id, message_id: out.job?.message_id ?? null };
}

async function handleCallback(env, cq) {
  await tg(env, "answerCallbackQuery", { callback_query_id: cq.id });

  const data = cq.data || "";
  const chatId = cq.message?.chat?.id;
  const userId = cq.from?.id ?? chatId;
  const messageId = cq.message?.message_id ?? null;
  const lang = await getLang(env, userId);

  if (data.startsWith("lang:")) {
    const langCode = data.slice(5) === "en" ? "en" : "ar";
    await setLang(env, userId, langCode);
    await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: messageId,
      text: t(langCode, "lang_set"),
    });
    return { handled: "lang_callback", lang: langCode };
  }

  if (data.startsWith("e:")) {
    const [, jobId, idx] = data.split(":");
    const stub = await userQueue(env, userId);
    const res = await stub.fetch("https://queue/get", { method: "POST", body: JSON.stringify({ op: "get", job_id: jobId }) });
    const out = await res.json();
    const ep = (out.job?.episodes || [])[Number(idx)];
    if (!ep) {
      await tg(env, "editMessageText", { chat_id: chatId, message_id: messageId, text: t(lang, "error") });
      return { handled: "episode_missing", job_id: jobId };
    }
    const job = { id: crypto.randomUUID(), user_id: userId, chat_id: chatId, url: ep.url, lang, kind: "episode" };
    const r2 = await stub.fetch("https://queue/enqueue", { method: "POST", body: JSON.stringify({ op: "enqueue", job }) });
    const o2 = await r2.json();
    await tg(env, "editMessageText", { chat_id: chatId, message_id: messageId, text: t(lang, "processing") });
    return { handled: "episode_queued", job_id: o2.job?.id, episode: ep.label };
  }

  if (data.startsWith("q:")) {
    const [, jobId, quality] = data.split(":");
    const stub = await userQueue(env, userId);
    const res = await stub.fetch("https://queue/event", {
      method: "POST",
      body: JSON.stringify({
        op: "event",
        job_id: jobId,
        state: "downloading",
        patch: { quality },
      }),
    });
    const out = await res.json();
    if (!out.applied) {
      await tg(env, "editMessageText", { chat_id: chatId, message_id: messageId, text: t(lang, "error") });
      return { handled: "quality_rejected", job_id: jobId, reason: out.reason };
    }
    return { handled: "quality_chosen", job_id: jobId, quality };
  }

  return { handled: "callback_ignored", data };
}

// ------------------------------------------------------------------ entry
export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // The Action posts results here. Authenticated separately from Telegram.
    if (request.method === "POST" && url.pathname === "/action") {
      const secret = request.headers.get("x-dowupl-action-secret") || "";
      if (!constantTimeEqual(secret, env.ACTION_SECRET)) {
        return new Response("forbidden", { status: 401 });
      }
      const body = await request.json().catch(() => ({}));
      if (!body.job_id || !body.user_id || !body.state) return json({ ok: false, error: "bad request" }, 400);
      const stub = await userQueue(env, body.user_id);
      const res = await stub.fetch("https://queue/event", {
        method: "POST",
        body: JSON.stringify({
          op: "event",
          job_id: body.job_id,
          state: body.state,
          patch: body.patch || {},
        }),
      });
      const out = await res.json();
      return json({ ok: true, applied: out.applied, reason: out.reason });
    }

    // The Action can re-read a job's durable state (protected like /action).
    if (request.method === "GET" && url.pathname === "/job") {
      const secret = request.headers.get("x-dowupl-action-secret") || "";
      if (!constantTimeEqual(secret, env.ACTION_SECRET)) return new Response("forbidden", { status: 401 });
      const jobId = url.searchParams.get("job_id") || "";
      const userId = url.searchParams.get("user_id") || "";
      if (!jobId || !userId) return json({ ok: false, error: "bad request" }, 400);
      const stub = await userQueue(env, userId);
      const res = await stub.fetch("https://queue/get", { method: "POST", body: JSON.stringify({ op: "get", job_id: jobId }) });
      return json({ ok: true, ...(await res.json()) });
    }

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
