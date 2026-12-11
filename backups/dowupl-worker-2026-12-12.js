var __defProp = Object.defineProperty;
var __name = (target, value) => __defProp(target, "name", { value, configurable: true });

// strings.json
var strings_default = {
  ar: {
    start: "\u0623\u0647\u0644\u0627\u064B \u{1F44B} \u0627\u0628\u0639\u062A\u0644\u064A \u0623\u064A \u0644\u064A\u0646\u0643 \u0648\u0623\u0646\u0627 \u0647\u0646\u0632\u0651\u0644\u0647\u0648\u0644\u0643.",
    help: "/start \u2014 \u0627\u0644\u0628\u062F\u0627\u064A\u0629\n/help \u2014 \u0627\u0644\u0645\u0633\u0627\u0639\u062F\u0629\n/lang \u2014 \u062A\u063A\u064A\u064A\u0631 \u0627\u0644\u0644\u063A\u0629\n\u0648\u0627\u0628\u0639\u062A \u0623\u064A \u0644\u064A\u0646\u0643 \u0639\u0644\u0649 \u0637\u0648\u0644.",
    lang_prompt: "\u0627\u062E\u062A\u0627\u0631 \u0627\u0644\u0644\u063A\u0629 / Choose your language",
    lang_set: "\u062A\u0645 \u0636\u0628\u0637 \u0627\u0644\u0644\u063A\u0629 \u0639\u0644\u0649 \u0627\u0644\u0639\u0631\u0628\u064A\u0629.",
    processing: "\u23F3 Your request is processing...",
    unsupported: "\u0645\u0634 \u0642\u0627\u062F\u0631 \u0623\u0642\u0631\u0627 \u0627\u0644\u0644\u064A\u0646\u0643 \u062F\u0647 / Can't read that link",
    not_a_link: "\u0645\u0634 \u0642\u0627\u062F\u0631 \u0623\u0642\u0631\u0627 \u0627\u0644\u0644\u064A\u0646\u0643 \u062F\u0647 / Can't read that link",
    error: "\u062D\u0635\u0644\u062A \u0645\u0634\u0643\u0644\u0629 / Something went wrong",
    busy: "\u23F3 Your request is processing...",
    probing_failed: "\u062D\u0635\u0644\u062A \u0645\u0634\u0643\u0644\u0629 / Something went wrong",
    choose_quality: "\u0627\u062E\u062A\u0627\u0631 \u0627\u0644\u062C\u0648\u062F\u0629 / Choose the quality",
    choose_episode: "\u0627\u062E\u062A\u0627\u0631 \u0627\u0644\u062D\u0644\u0642\u0629 / Choose the episode",
    downloading: "\u2B07\uFE0F Downloading {quality}",
    uploading: "\u2B06\uFE0F Uploading",
    done: "\u2705 \u062A\u0645 \xB7 {quality} \xB7 {size}",
    failed: "\u062D\u0635\u0644\u062A \u0645\u0634\u0643\u0644\u0629 / Something went wrong",
    too_large: "\u0627\u0644\u062D\u062F \u0662 \u062C\u064A\u062C\u0627\u060C \u0627\u062E\u062A\u0627\u0631 \u062C\u0648\u062F\u0629 \u0623\u0635\u063A\u0631 / Over the 2GB limit, pick a smaller quality",
    cancelled: "\u0627\u062A\u0644\u063A\u0649 / Cancelled"
  },
  en: {
    start: "Send me any link and I'll fetch it for you.",
    help: "/start \u2014 start\n/help \u2014 this message\n/lang \u2014 change language\nOr just send any link.",
    lang_prompt: "\u0627\u062E\u062A\u0627\u0631 \u0627\u0644\u0644\u063A\u0629 / Choose your language",
    lang_set: "Language set to English.",
    processing: "\u23F3 Your request is processing...",
    unsupported: "\u0645\u0634 \u0642\u0627\u062F\u0631 \u0623\u0642\u0631\u0627 \u0627\u0644\u0644\u064A\u0646\u0643 \u062F\u0647 / Can't read that link",
    not_a_link: "\u0645\u0634 \u0642\u0627\u062F\u0631 \u0623\u0642\u0631\u0627 \u0627\u0644\u0644\u064A\u0646\u0643 \u062F\u0647 / Can't read that link",
    error: "\u062D\u0635\u0644\u062A \u0645\u0634\u0643\u0644\u0629 / Something went wrong",
    busy: "\u23F3 Your request is processing...",
    probing_failed: "\u062D\u0635\u0644\u062A \u0645\u0634\u0643\u0644\u0629 / Something went wrong",
    choose_quality: "\u0627\u062E\u062A\u0627\u0631 \u0627\u0644\u062C\u0648\u062F\u0629 / Choose the quality",
    choose_episode: "\u0627\u062E\u062A\u0627\u0631 \u0627\u0644\u062D\u0644\u0642\u0629 / Choose the episode",
    downloading: "\u2B07\uFE0F Downloading {quality}",
    uploading: "\u2B06\uFE0F Uploading",
    done: "\u2705 \u062A\u0645 \xB7 {quality} \xB7 {size}",
    failed: "\u062D\u0635\u0644\u062A \u0645\u0634\u0643\u0644\u0629 / Something went wrong",
    too_large: "\u0627\u0644\u062D\u062F \u0662 \u062C\u064A\u062C\u0627\u060C \u0627\u062E\u062A\u0627\u0631 \u062C\u0648\u062F\u0629 \u0623\u0635\u063A\u0631 / Over the 2GB limit, pick a smaller quality",
    cancelled: "\u0627\u062A\u0644\u063A\u0649 / Cancelled"
  }
};

// strings.js
function t(lang, key, vars = {}) {
  const table = strings_default[lang] || strings_default.ar;
  let s = table[key] ?? strings_default.ar[key] ?? key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(`{${k}}`, String(v));
  return s;
}
__name(t, "t");

// index.js
var DEDUPE_TTL = 60 * 15;
var LANG_TTL = 60 * 60 * 24 * 365;
var JOB_TTL = 60 * 60 * 24;
function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8" }
  });
}
__name(json, "json");
function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let out = 0;
  for (let i = 0; i < a.length; i += 1) out |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return out === 0;
}
__name(constantTimeEqual, "constantTimeEqual");
async function tg(env, method, payload) {
  const res = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload)
  });
  return res.json().catch(() => ({}));
}
__name(tg, "tg");
async function getLang(env, userId) {
  return await env.DOWUPL_KV.get(`lang:${userId}`) || "ar";
}
__name(getLang, "getLang");
async function setLang(env, userId, lang) {
  await env.DOWUPL_KV.put(`lang:${userId}`, lang, { expirationTtl: LANG_TTL });
}
__name(setLang, "setLang");
async function saveJob(env, job) {
  await env.DOWUPL_KV.put(`job:${job.id}`, JSON.stringify(job), { expirationTtl: JOB_TTL });
}
__name(saveJob, "saveJob");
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
__name(loadJob, "loadJob");
async function dispatch(env, eventType, payload) {
  const res = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/dispatches`, {
    method: "POST",
    headers: {
      authorization: `Bearer ${env.GITHUB_TOKEN}`,
      accept: "application/vnd.github+json",
      "content-type": "application/json",
      "user-agent": "dowupl-worker"
    },
    body: JSON.stringify({ event_type: eventType, client_payload: payload })
  });
  return res.status;
}
__name(dispatch, "dispatch");
function payloadFor(job, extra = {}) {
  return {
    job_id: job.id,
    url: job.url,
    chat_id: job.chat_id,
    message_id: job.message_id,
    lang: job.lang,
    ...extra
  };
}
__name(payloadFor, "payloadFor");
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
            { text: "\u0627\u0644\u0639\u0631\u0628\u064A\u0629", callback_data: "lang:ar" },
            { text: "English", callback_data: "lang:en" }
          ]
        ]
      }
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
  const sent = await tg(env, "sendMessage", { chat_id: chatId, text: t(lang, "processing") });
  const job = {
    id: crypto.randomUUID(),
    url: text,
    chat_id: chatId,
    message_id: sent?.result?.message_id ?? null,
    lang
  };
  await saveJob(env, job);
  const status = await dispatch(env, "dowupl_job", payloadFor(job));
  if (!(status >= 200 && status < 300)) {
    await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: job.message_id,
      text: t(lang, "failed")
    });
    return { handled: "dispatch_failed", job_id: job.id, status };
  }
  return { handled: "queued", job_id: job.id, status };
}
__name(handleMessage, "handleMessage");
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
      text: t(langCode, "lang_set")
    });
    return { handled: "lang_callback", lang: langCode };
  }
  const [kind, jobId, arg, ep] = data.split(":");
  const job = await loadJob(env, jobId);
  if (!job) {
    await tg(env, "editMessageText", {
      chat_id: chatId,
      message_id: cq.message?.message_id ?? null,
      text: t(lang, "failed")
    });
    return { handled: "unknown_job", job_id: jobId };
  }
  const extra = {};
  if (kind === "e") extra.episode = Number(arg);
  if (kind === "q") {
    extra.quality = arg;
    if (ep !== void 0 && ep !== "") extra.episode = Number(ep);
  }
  const status = await dispatch(env, kind === "q" ? "dowupl_download" : "dowupl_job", payloadFor(job, extra));
  if (!(status >= 200 && status < 300)) {
    await tg(env, "editMessageText", {
      chat_id: job.chat_id,
      message_id: job.message_id,
      text: t(job.lang, "failed")
    });
    return { handled: "dispatch_failed", job_id: jobId, status };
  }
  return { handled: kind === "q" ? "quality_chosen" : "episode_chosen", job_id: jobId, extra };
}
__name(handleCallback, "handleCallback");
var index_default = {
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
    if (update.update_id !== void 0) {
      const seen = await env.DOWUPL_KV.get(`u:${update.update_id}`);
      if (seen) return json({ ok: true, handled: "duplicate" });
      await env.DOWUPL_KV.put(`u:${update.update_id}`, "1", { expirationTtl: DEDUPE_TTL });
    }
    try {
      if (update.message) return json({ ok: true, ...await handleMessage(env, update.message) });
      if (update.callback_query) return json({ ok: true, ...await handleCallback(env, update.callback_query) });
      return json({ ok: true, handled: "ignored" });
    } catch (err) {
      return json({ ok: true, handled: "error", error: String(err).slice(0, 200) });
    }
  }
};
export {
  index_default as default
};
//# sourceMappingURL=index.js.map