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
    expect(tr("共 {0} 条 · 保留 45 天", [123])).toBe("123 total · kept 45 days");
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

  it("Pagination 在英文下渲染英文分页控件", () => {
    render(
      <I18nProvider initial="en">
        <Pagination page={0} pageSize={10} total={25} onPageChange={() => {}} onPageSizeChange={() => {}} />
      </I18nProvider>,
    );
    expect(screen.getByTestId("pagination-page-info")).toHaveTextContent("Page 1 / 3");
    expect(screen.getByTestId("pagination-prev")).toHaveTextContent("Previous");
    expect(screen.getByTestId("pagination-next")).toHaveTextContent("Next");
    expect(screen.getByTestId("pagination")).toHaveTextContent("Rows");
  });
});
