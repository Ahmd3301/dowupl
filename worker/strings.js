// Every user-visible string lives here, in both languages, once.

export const STRINGS = {
  ar: {
    start:
      "أهلاً بك في DowUplBot 👋\n\n" +
      "أرسل رابط حلقة أو فيلم وسأعرض لك الجودات المتاحة.\n\n" +
      "/help للمساعدة\n" +
      "/lang لتغيير اللغة",
    help:
      "طريقة الاستخدام:\n" +
      "1. أرسل رابط الحلقة أو الفيلم.\n" +
      "2. انتظر حتى أفحص الرابط.\n" +
      "3. اختر الجودة من الأزرار.\n" +
      "4. سأرسل لك الملف عندما يجهز.\n\n" +
      "/lang لتغيير اللغة.",
    lang_prompt: "اختر اللغة:",
    lang_set: "تم ضبط اللغة على العربية.",
    processing: "جاري فحص الرابط…",
    unsupported: "هذا الرابط غير مدعوم حالياً. المدعوم الآن: Krmzy فقط.",
    not_a_link: "أرسل رابطاً يبدأ بـ http.",
    error: "حدث خطأ أثناء المعالجة. حاول مرة أخرى.",
    busy: "هناك طلب قيد التنفيذ بالفعل. انتظر حتى ينتهي.",
    probing_failed: "تعذّر فحص الرابط. حاول مرة أخرى.",
    choose_quality: "اختر الجودة:",
    downloading: "جاري تحميل الجودة {quality}…",
    done: "تم. الملف جاهز.",
    failed: "فشل التحميل. حاول مرة أخرى.",
  },
  en: {
    start:
      "Welcome to DowUplBot 👋\n\n" +
      "Send me an episode or movie link and I'll show the available qualities.\n\n" +
      "/help for help\n" +
      "/lang to change the language",
    help:
      "How to use it:\n" +
      "1. Send the episode or movie link.\n" +
      "2. Wait while I check the link.\n" +
      "3. Pick a quality from the buttons.\n" +
      "4. I'll send the file when it's ready.\n\n" +
      "/lang to change the language.",
    lang_prompt: "Choose your language:",
    lang_set: "Language set to English.",
    processing: "Checking the link…",
    unsupported: "That link isn't supported yet. Supported right now: Krmzy only.",
    not_a_link: "Send a link that starts with http.",
    error: "Something went wrong while processing. Try again.",
    busy: "A request is already running. Wait for it to finish.",
    probing_failed: "I couldn't check that link. Try again.",
    choose_quality: "Choose the quality:",
    downloading: "Downloading {quality}…",
    done: "Done. The file is ready.",
    failed: "The download failed. Try again.",
  },
};

export function t(lang, key, vars = {}) {
  const table = STRINGS[lang] || STRINGS.ar;
  let s = table[key] ?? STRINGS.ar[key] ?? key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(`{${k}}`, String(v));
  return s;
}
