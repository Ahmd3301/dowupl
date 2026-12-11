// Every user-visible string lives here, in both languages, once.
// The approved copy from the product spec, 11 Dec 2026. Some lines are the same
// in both languages by design; the AR/EN split is kept so either can be edited
// without touching code.

export const STRINGS = {
  ar: {
    start: "أهلاً 👋 ابعتلي أي لينك وأنا هنزّلهولك.",
    help:
      "/start — البداية\n" +
      "/help — المساعدة\n" +
      "/lang — تغيير اللغة\n" +
      "وابعت أي لينك على طول.",
    lang_prompt: "اختار اللغة / Choose your language",
    lang_set: "تم ضبط اللغة على العربية.",
    processing: "⏳ Your request is processing...",
    unsupported: "مش قادر أقرا اللينك ده / Can't read that link",
    not_a_link: "مش قادر أقرا اللينك ده / Can't read that link",
    error: "حصلت مشكلة / Something went wrong",
    busy: "⏳ Your request is processing...",
    probing_failed: "حصلت مشكلة / Something went wrong",
    choose_quality: "اختار الجودة / Choose the quality",
    choose_episode: "اختار الحلقة / Choose the episode",
    downloading: "⬇️ Downloading {quality}",
    uploading: "⬆️ Uploading",
    done: "✅ تم · {quality} · {size}",
    failed: "حصلت مشكلة / Something went wrong",
    too_large: "الحد ٢ جيجا، اختار جودة أصغر / Over the 2GB limit, pick a smaller quality",
    cancelled: "اتلغى / Cancelled",
  },
  en: {
    start: "Send me any link and I'll fetch it for you.",
    help:
      "/start — start\n" +
      "/help — this message\n" +
      "/lang — change language\n" +
      "Or just send any link.",
    lang_prompt: "اختار اللغة / Choose your language",
    lang_set: "Language set to English.",
    processing: "⏳ Your request is processing...",
    unsupported: "مش قادر أقرا اللينك ده / Can't read that link",
    not_a_link: "مش قادر أقرا اللينك ده / Can't read that link",
    error: "حصلت مشكلة / Something went wrong",
    busy: "⏳ Your request is processing...",
    probing_failed: "حصلت مشكلة / Something went wrong",
    choose_quality: "اختار الجودة / Choose the quality",
    choose_episode: "اختار الحلقة / Choose the episode",
    downloading: "⬇️ Downloading {quality}",
    uploading: "⬆️ Uploading",
    done: "✅ تم · {quality} · {size}",
    failed: "حصلت مشكلة / Something went wrong",
    too_large: "الحد ٢ جيجا، اختار جودة أصغر / Over the 2GB limit, pick a smaller quality",
    cancelled: "اتلغى / Cancelled",
  },
};

export function t(lang, key, vars = {}) {
  const table = STRINGS[lang] || STRINGS.ar;
  let s = table[key] ?? STRINGS.ar[key] ?? key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(`{${k}}`, String(v));
  return s;
}
