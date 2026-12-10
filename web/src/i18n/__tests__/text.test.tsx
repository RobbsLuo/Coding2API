import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { I18nProvider, TEXT_EN, tr, trText, setTrLang } from "@/i18n";
import { Pagination } from "@/components/Pagination";

const CJK = /[\u4e00-\u9fff]/;

afterEach(() => {
  setTrLang("zh");
});

describe("就地文案翻译（源串即 msgid）", () => {
  it("tr 按当前语言取词，英文缺项回落中文", () => {
    setTrLang("zh");
    expect(tr("上一页")).toBe("上一页");
    setTrLang("en");
    expect(tr("上一页")).toBe("Previous");
    expect(tr("此 key 不存在")).toBe("此 key 不存在");
  });

  it("tr 支持 {0} 位置参数", () => {
    setTrLang("en");
    expect(tr("保留 {0} 天", [30])).toBe("kept 30 days");
  });

  it("trText 对含插值的动态串做短语替换", () => {
    setTrLang("en");
    expect(trText("第 2 / 3 页")).toBe("Page 2 / 3");
    expect(trText("输入 100 · 输出 200")).toBe("Input 100 · Output 200");
  });

  it("英文词条表不含中文残留", () => {
    const offenders = Object.entries(TEXT_EN).filter(([, en]) => CJK.test(en));
    expect(offenders).toEqual([]);
  });

  // COD-161 回归：tr() 只做 {0} 占位替换，不解析 markdown，
  // 所以中文 msgid 与英文词条里都不允许出现 `**` 这类标记（否则界面原样显示星号）。
  it("词条表与中文 msgid 都不含 markdown 粗体记号", () => {
    const offenders = [
      ...Object.keys(TEXT_EN)
        .filter((zh) => zh.includes("**"))
        .map((zh) => `msgid: ${zh}`),
      ...Object.entries(TEXT_EN)
        .filter(([, en]) => en.includes("**"))
        .map(([zh]) => `en: ${zh}`),
    ];
    expect(offenders).toEqual([]);
  });

  // 回归：tr() 的 msgid 只要缺英文译文，英文界面就会露出中文。
  // 直接扫源码里的 tr("…") 字面量（而不是渲染结果），漏译一处就红。
  it("源码里每个 tr() 的 msgid 都有英文译文", () => {
    setTrLang("en");
    const sources = import.meta.glob("../../**/*.{ts,tsx}", {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;
    const missing: string[] = [];
    for (const [file, src] of Object.entries(sources)) {
      if (file.includes("__tests__") || file.includes(".test.")) continue;
      // 去掉块注释与整行注释，避免把注释里的示例文案当成待翻译项
      const code = src
        .replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, " "))
        .split("\n")
        .filter((line) => !/^\s*(\/\/|\*)/.test(line))
        .join("\n");
      for (const m of code.matchAll(/\btr\(\s*(["'])((?:[^"'\\]|\\.)*)\1/g)) {
        // 源码里的转义（如 \" ）要先还原成运行时字符串，才能和词条表对齐
        const msgid = m[2].replace(/\\(["'`\\])/g, "$1");
        if (!(msgid in TEXT_EN)) {
          missing.push(`${file}: ${msgid}`);
          continue;
        }
        // 有译文也可能仍是中文（漏译成原串），英文渲染必须无中日韩字符
        if (CJK.test(tr(msgid))) missing.push(`${file}: 译后仍是中文 ${msgid}`);
      }
    }
    expect(missing).toEqual([]);
  });

  // 回归：上面那条只查 tr("…") 字面量，但 trText(`…${x}…`) 的模板实参同样会渲染到界面。
  // 这里把模板里的插值换成 {0} 后，既要求有英文译文，也要求译文在英文下不再含中文。
  it("源码里每个 trText() 的模板串都有英文译文且译后无中文", () => {
    const sources = import.meta.glob("../../**/*.{ts,tsx}", {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;
    setTrLang("en");
    const missing: string[] = [];
    for (const [file, src] of Object.entries(sources)) {
      if (file.includes("__tests__") || file.includes(".test.")) continue;
      const code = src
        .replace(/\/\*[\s\S]*?\*\//g, (m) => m.replace(/[^\n]/g, " "))
        .split("\n")
        .filter((line) => !/^\s*(\/\/|\*)/.test(line))
        .join("\n");
      for (const m of code.matchAll(/\btrText\(\s*`((?:[^`\\]|\\.)*)`\s*\)/g)) {
        // 插值表达式可能是任意代码，统一折成 {0} 与词条表对齐
        const msgid = m[1].replace(/\$\{[^}]*\}/g, "{0}").replace(/\\(["'`\\])/g, "$1");
        // 整个模板都是插值（如 `${a}${b}`）时没有可翻译的字面量，跳过
        if (!CJK.test(msgid)) continue;
        if (!(msgid in TEXT_EN)) {
          missing.push(`${file}: ${msgid}`);
          continue;
        }
        // 有译文也可能仍是中文（漏译成原串），英文渲染必须无中日韩字符
        if (CJK.test(tr(msgid))) missing.push(`${file}: 译后仍是中文 ${msgid}`);
      }
    }
    expect(missing).toEqual([]);
  });

  // 回归：JSX 注释里的 tr() 不是代码而是字面量，会把「tr("…")」原样渲染到页面上。
  it("JSX 注释里不残留 tr() 调用", () => {
    const sources = import.meta.glob("../../**/*.tsx", {
      query: "?raw",
      import: "default",
      eager: true,
    }) as Record<string, string>;
    const offenders: string[] = [];
    for (const [file, src] of Object.entries(sources)) {
      if (file.includes("__tests__") || file.includes(".test.")) continue;
      for (const m of src.matchAll(/\{\/\*[\s\S]*?\*\/\}/g)) {
        if (/\btr(Text)?\(/.test(m[0])) offenders.push(`${file}: ${m[0].slice(0, 60)}`);
      }
    }
    expect(offenders).toEqual([]);
  });

  it("Pagination 在英文下渲染英文分页控件", () => {
    render(
      <I18nProvider initial="en">
        <Pagination page={0} pageSize={10} total={25} onPageChange={() => {}} onPageSizeChange={() => {}} />
      </I18nProvider>,
    );
    expect(screen.getByTestId("pagination-page-info")).toHaveTextContent("Page 1 of 3");
    expect(screen.getByTestId("pagination-prev")).toHaveTextContent("Previous");
    expect(screen.getByTestId("pagination-next")).toHaveTextContent("Next");
    expect(screen.getByTestId("pagination")).toHaveTextContent("Per page");
    expect(screen.getByTestId("pagination")).toHaveTextContent("10 items");
  });
});
