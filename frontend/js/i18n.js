// Lightweight JSON-based i18n runtime (zero external dependencies).

export const DEFAULT_LANGUAGE = "zh-CN";

export const SUPPORTED_LANGUAGES = [
  { code: "zh-CN", label: "简体中文" },
  { code: "zh-TW", label: "繁體中文" },
  { code: "en", label: "English" },
  { code: "ja", label: "日本語" },
  { code: "ko", label: "한국어" },
  { code: "ru", label: "Русский" },
  { code: "es", label: "Español" },
  { code: "de", label: "Deutsch" },
  { code: "fr", label: "Français" },
];

const SUPPORTED_SET = new Set(SUPPORTED_LANGUAGES.map((item) => item.code));
const localeCache = new Map(); // lang -> Record<string, string>
const inflightLoads = new Map(); // lang -> Promise<Record<string, string>>
const pluralRulesCache = new Map(); // lang -> Intl.PluralRules
const listeners = new Set();

let currentLang = DEFAULT_LANGUAGE;

export function normalizeLanguage(lang) {
  if (typeof lang === "string") {
    const cleaned = lang.trim();
    if (SUPPORTED_SET.has(cleaned)) return cleaned;
  }
  return DEFAULT_LANGUAGE;
}

export function getLanguage() {
  return currentLang;
}

async function fetchLocale(lang) {
  const code = normalizeLanguage(lang);
  if (localeCache.has(code)) return localeCache.get(code);
  if (inflightLoads.has(code)) return inflightLoads.get(code);

  const p = fetch(`/static/locales/${encodeURIComponent(code)}.json`, { cache: "no-cache" })
    .then((resp) => {
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return resp.json();
    })
    .then((data) => {
      const dict = data && typeof data === "object" ? data : {};
      localeCache.set(code, dict);
      return dict;
    })
    .catch(() => {
      const fallback = localeCache.get(code) || {};
      localeCache.set(code, fallback);
      return fallback;
    })
    .finally(() => {
      inflightLoads.delete(code);
    });

  inflightLoads.set(code, p);
  return p;
}

function interpolate(template, vars) {
  if (!vars || typeof template !== "string") return String(template ?? "");
  return template.replace(/\{([a-zA-Z0-9_]+)\}/g, (match, name) => {
    if (Object.prototype.hasOwnProperty.call(vars, name) && vars[name] != null) {
      return String(vars[name]);
    }
    return match;
  });
}

export function t(key, vars = null) {
  const activeDict = localeCache.get(currentLang);
  const baseDict = localeCache.get(DEFAULT_LANGUAGE);
  let raw;
  if (activeDict && Object.prototype.hasOwnProperty.call(activeDict, key)) {
    raw = activeDict[key];
  } else if (baseDict && Object.prototype.hasOwnProperty.call(baseDict, key)) {
    raw = baseDict[key];
  } else {
    raw = key;
  }
  return interpolate(raw, vars);
}

function selectPluralSuffix(lang, n) {
  if (typeof Intl !== "undefined" && typeof Intl.PluralRules === "function" && Number.isFinite(n)) {
    try {
      let rules = pluralRulesCache.get(lang);
      if (!rules) {
        rules = new Intl.PluralRules(lang);
        pluralRulesCache.set(lang, rules);
      }
      return rules.select(n) === "one" ? "_one" : "_other";
    } catch (_) {}
  }
  return n === 1 ? "_one" : "_other";
}

export function tPlural(baseKey, count, vars = null) {
  const n = Number(count);
  const suffix = selectPluralSuffix(currentLang, n);
  const candidateKey = `${baseKey}${suffix}`;
  const activeDict = localeCache.get(currentLang);
  const baseDict = localeCache.get(DEFAULT_LANGUAGE);
  const hasPlural =
    (activeDict && Object.prototype.hasOwnProperty.call(activeDict, candidateKey)) ||
    (baseDict && Object.prototype.hasOwnProperty.call(baseDict, candidateKey));
  const resolvedKey = hasPlural ? candidateKey : baseKey;
  return t(resolvedKey, { count: n, ...(vars || {}) });
}

export function applyI18n(root = document) {
  if (!root || typeof root.querySelectorAll !== "function") return;
  root.querySelectorAll("[data-i18n]").forEach((node) => {
    const key = node.getAttribute("data-i18n");
    if (key) node.textContent = t(key);
  });
  root.querySelectorAll("[data-i18n-title]").forEach((node) => {
    const key = node.getAttribute("data-i18n-title");
    if (key) node.setAttribute("title", t(key));
  });
  root.querySelectorAll("[data-i18n-aria-label]").forEach((node) => {
    const key = node.getAttribute("data-i18n-aria-label");
    if (key) node.setAttribute("aria-label", t(key));
  });
  root.querySelectorAll("[data-i18n-placeholder]").forEach((node) => {
    const key = node.getAttribute("data-i18n-placeholder");
    if (key) node.setAttribute("placeholder", t(key));
  });
}

export function onLanguageChange(fn) {
  if (typeof fn !== "function") return () => {};
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export async function initI18n(lang = DEFAULT_LANGUAGE) {
  const code = normalizeLanguage(lang);
  if (code === DEFAULT_LANGUAGE) {
    await fetchLocale(DEFAULT_LANGUAGE);
  } else {
    await Promise.all([fetchLocale(DEFAULT_LANGUAGE), fetchLocale(code)]);
  }
  currentLang = code;
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = code;
  }
  if (typeof document !== "undefined") {
    applyI18n(document);
  }
  return code;
}

export async function setLanguage(lang, { notify = true } = {}) {
  const code = normalizeLanguage(lang);
  if (!localeCache.has(DEFAULT_LANGUAGE)) {
    await fetchLocale(DEFAULT_LANGUAGE);
  }
  if (code !== DEFAULT_LANGUAGE && !localeCache.has(code)) {
    await fetchLocale(code);
  }
  const prev = currentLang;
  currentLang = code;
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = code;
  }
  if (typeof document !== "undefined") {
    applyI18n(document);
  }
  if (notify && prev !== code) {
    for (const fn of listeners) {
      try {
        fn(code, prev);
      } catch (_) {}
    }
    try {
      window.dispatchEvent(new CustomEvent("framescale:languagechange", { detail: { language: code, prev } }));
    } catch (_) {}
  }
  return code;
}
