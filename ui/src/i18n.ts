/** Lightweight bilingual helper (zh-CN / en) for Antigravity-ColabHub UI. */

export type UiLocale = "zh" | "en";

let currentLocale: UiLocale = "zh";

export function getLocale(): UiLocale {
  return currentLocale;
}

export function setLocale(loc: string | undefined | null): UiLocale {
  const norm = String(loc || "").trim().toLowerCase();
  currentLocale = norm.startsWith("en") ? "en" : "zh";
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = currentLocale === "en" ? "en" : "zh-CN";
  }
  return currentLocale;
}

export function isEn(): boolean {
  return currentLocale === "en";
}

/** Return localized string based on active UI locale (Chinese or English). */
export function t(zh: string, en: string): string {
  return currentLocale === "en" ? en : zh;
}
