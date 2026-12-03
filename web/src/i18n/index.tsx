import { Fragment, createContext, useCallback, useContext, useMemo, useState } from "react";
import { EN, ZH, type MessageKey } from "./messages";
import { setTrLang } from "./text";

export { tr, trText, TEXT_EN, getTrLang, setTrLang, auditActionMsgid } from "./text";

export type Lang = "zh" | "en";

/** 语言偏好落盘的键（与主题的 `theme` 同一套 localStorage）。 */
export const LANG_STORAGE_KEY = "coding2api.lang";

function isLang(value: unknown): value is Lang {
  return value === "zh" || value === "en";
}

/**
 * 初始语言：localStorage > 浏览器语言（`en*` 判英文）> 中文。
 * 存储被禁用（隐私模式）时静默跳过，不阻断渲染。
 */
export function detectLang(): Lang {
  try {
    const stored = localStorage.getItem(LANG_STORAGE_KEY);
    if (isLang(stored)) return stored;
  } catch {
    // 存储不可用：退回浏览器语言判定
  }
  return (navigator.language || "").toLowerCase().startsWith("en") ? "en" : "zh";
}

/** 当前界面语言对应的请求头值：后端据此返回对应语言的提示文案（COD-43）。 */
export function acceptLanguageHeader(): string {
  return detectLang() === "en" ? "en-US" : "zh-CN";
}

/** 写入语言偏好；存储不可用时只影响「下次刷新记住」，本次切换照常生效。 */
export function saveLang(lang: Lang): void {
  try {
    localStorage.setItem(LANG_STORAGE_KEY, lang);
  } catch {
    // 隐私模式 / 存储被禁用
  }
}

function warnDev(message: string): void {
  if (import.meta.env.DEV) console.warn(message);
}

/**
 * 单条文案的语言选择：英文缺项时**回落英文 key 本身**，绝不回落中文。
 *
 * 验收口径（COD-44）：切到英文后界面不得出现中文。英文缺项时宁可露出 key
 * （便于定位漏译），也不要把中文塞给英文用户；开发态 console.warn 提醒补译。
 * 导出的目的是让测试能覆盖「英文缺项」这条分支（表里两侧同键，正常路径走不到）。
 */
export function pickMessage(
  key: string,
  zh: string,
  en: string | undefined,
  lang: Lang,
): string {
  if (lang !== "en") return zh;
  if (en) return en;
  warnDev(`[i18n] 缺失英文文案，回落 key：${key}`);
  return key;
}

/** `t()` 的实现体：未知 key 在开发态告警并渲染空串。 */
export function translate(key: MessageKey, lang: Lang): string {
  const zh = (ZH as Record<string, string | undefined>)[key];
  if (zh === undefined) {
    warnDev(`[i18n] 未定义的文案 key：${key}`);
    return "";
  }
  return pickMessage(key, zh, (EN as Record<string, string | undefined>)[key], lang);
}

export interface I18n {
  lang: Lang;
  setLang: (lang: Lang) => void;
  t: (key: MessageKey) => string;
}

/**
 * 默认值固定中文：没有 Provider 的组件（单测直接渲染子组件）仍渲染中文，
 * 与引入 i18n 之前完全一致；生产入口在 main.tsx 挂 Provider（按 localStorage /
 * 浏览器语言决定初始语言）。
 */
const I18nContext = createContext<I18n>({
  lang: "zh",
  setLang: () => {},
  t: (key) => translate(key, "zh"),
});

export function I18nProvider({
  children,
  initial,
}: {
  children: React.ReactNode;
  initial?: Lang;
}) {
  const [lang, setLangState] = useState<Lang>(() => initial ?? detectLang());
  // 同步「就地文案」翻译器（tr）的当前语言；语言切换时整树重挂（下方 keyed Fragment）
  // 让直接调用 tr 的组件也能重新求值。
  setTrLang(lang);
  const setLang = useCallback((next: Lang) => {
    setLangState(next);
    saveLang(next);
  }, []);
  const value = useMemo<I18n>(
    () => ({ lang, setLang, t: (key: MessageKey) => translate(key, lang) }),
    [lang, setLang],
  );
  return (
    <I18nContext.Provider value={value}>
      <Fragment key={lang}>{children}</Fragment>
    </I18nContext.Provider>
  );
}

/** 取当前语言与 `t()`。语言变化会通过 context 触发订阅者重渲染。 */
export function useI18n(): I18n {
  return useContext(I18nContext);
}

export type { MessageKey };
