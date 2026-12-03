import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageToggle } from "@/components/LanguageToggle";
import {
  I18nProvider,
  LANG_STORAGE_KEY,
  detectLang,
  pickMessage,
  saveLang,
  translate,
  useI18n,
} from "@/i18n";
import { EN, ZH } from "@/i18n/messages";
import type { MessageKey } from "@/i18n";

function Probe() {
  const { t } = useI18n();
  return <span data-testid="probe">{t("nav.credentials")}</span>;
}

afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("t() 与文案表", () => {
  it("中英键集合完全一致（无缺键 / 多键）", () => {
    expect(Object.keys(EN).sort()).toEqual(Object.keys(ZH).sort());
  });

  it("同一 key 命中 zh 与 en", () => {
    expect(translate("nav.credentials", "zh")).toBe("凭证管理");
    expect(translate("nav.credentials", "en")).toBe("Credentials");
    expect(translate("credentials.title", "en")).toBe("Credentials");
  });

  it("英文缺项回落 key 本身并告警，绝不回落中文", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(pickMessage("nav.missing", "兜底中文", undefined, "en")).toBe("nav.missing");
    expect(pickMessage("nav.missing", "兜底中文", "", "en")).toBe("nav.missing");
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("nav.missing"));
    // 中文界面永远用中文源串，不受缺项影响
    expect(pickMessage("nav.missing", "兜底中文", undefined, "zh")).toBe("兜底中文");
    expect(pickMessage("nav.credentials", "中文", "English", "zh")).toBe("中文");
    expect(pickMessage("nav.credentials", "中文", "English", "en")).toBe("English");
  });

  it("未知 key 告警且不把 key 名渲染到界面（开发态 console.warn）", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(translate("nav.not-exists" as MessageKey, "en")).toBe("");
    expect(warn).toHaveBeenCalledWith(expect.stringContaining("nav.not-exists"));
  });
});

describe("语言偏好", () => {
  it("按 localStorage > 浏览器语言 的顺序判定，默认中文", () => {
    localStorage.clear();
    const setNavigatorLanguage = (value: string) =>
      Object.defineProperty(window.navigator, "language", { value, configurable: true });

    setNavigatorLanguage("en-US");
    expect(detectLang()).toBe("en");
    setNavigatorLanguage("zh-CN");
    expect(detectLang()).toBe("zh");
    setNavigatorLanguage("de-DE");
    expect(detectLang()).toBe("zh");

    saveLang("en");
    expect(localStorage.getItem(LANG_STORAGE_KEY)).toBe("en");
    setNavigatorLanguage("zh-CN");
    // 已选语言优先于浏览器语言
    expect(detectLang()).toBe("en");
  });

  it("存储不可用时静默回落浏览器语言 / 切换照常生效", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    Object.defineProperty(window.navigator, "language", { value: "en-GB", configurable: true });
    expect(detectLang()).toBe("en");
    expect(() => saveLang("zh")).not.toThrow();
    expect(setItem).toHaveBeenCalled();
  });
});

describe("切换语言", () => {
  it("切换后重渲染为英文并持久化到 localStorage", async () => {
    render(
      <I18nProvider initial="zh">
        <Probe />
        <LanguageToggle />
      </I18nProvider>,
    );
    expect(screen.getByTestId("probe")).toHaveTextContent("凭证管理");

    await userEvent.click(screen.getByRole("button", { name: "切换语言（中/英）" }));
    expect(screen.getByTestId("probe")).toHaveTextContent("Credentials");
    expect(localStorage.getItem(LANG_STORAGE_KEY)).toBe("en");
    // 按钮本身也随语言切换文案
    expect(screen.getByRole("button", { name: "Switch language (Chinese/English)" })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Switch language (Chinese/English)" }));
    expect(screen.getByTestId("probe")).toHaveTextContent("凭证管理");
    expect(localStorage.getItem(LANG_STORAGE_KEY)).toBe("zh");
  });

  it("未指定 initial 时按浏览器语言决定初始语言", () => {
    Object.defineProperty(window.navigator, "language", { value: "en-US", configurable: true });
    render(
      <I18nProvider>
        <Probe />
      </I18nProvider>,
    );
    expect(screen.getByTestId("probe")).toHaveTextContent("Credentials");
  });

  it("没有 Provider 时回落中文（单测直接渲染子组件的既有行为）", () => {
    render(<Probe />);
    expect(screen.getByTestId("probe")).toHaveTextContent("凭证管理");
  });
});
