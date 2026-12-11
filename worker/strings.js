// The Worker's copy of the strings, read from strings.json so the Action can
// use the exact same file (dowupl/strings.py loads it) instead of keeping a
// second copy that could drift.

import STRINGS from "./strings.json";

export { STRINGS };

export function t(lang, key, vars = {}) {
  const table = STRINGS[lang] || STRINGS.ar;
  let s = table[key] ?? STRINGS.ar[key] ?? key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(`{${k}}`, String(v));
  return s;
}
