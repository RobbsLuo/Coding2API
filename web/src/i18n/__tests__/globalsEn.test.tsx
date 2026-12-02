import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { SidebarNav } from "@/components/Sidebar";
import { LanguageToggle } from "@/components/LanguageToggle";
import { Pagination } from "@/components/Pagination";
import { ChangePasswordDialog } from "@/components/ChangePasswordDialog";
import { navBadgeView } from "@/lib/navBadges";
import { errorText } from "@/lib/errors";
import { I18nProvider, tr } from "@/i18n";
import { ApiError } from "@/api/client";
import { fullSession } from "@/test-utils";

/**
 * COD-44 守门用例：侧栏 / 顶栏 / 按钮 / 表单校验 / 弹窗 / 错误提示切英文后
 * 一律不出现中日韩字符。
 *
 * 与 `noHardcodedZh.test.ts`（扫源码字面量）互补：这里真渲染组件、真切到 en，
 * 断言**渲染结果**里没有中文——覆盖「msgid 有译文但译文仍是中文」「组件绕开
 * tr 直接拼串」这类源码扫描看不出来的漏法。
 */
const CJK = /[\u4e00-\u9fff]/;

function renderEn(node: React.ReactNode) {
  return render(
    <I18nProvider initial="en">
      <MemoryRouter>{node}</MemoryRouter>
    </I18nProvider>,
  );
}

/** 收集容器里所有可见文案（含 aria-label / title），逐条断言无中文。 */
function visibleText(container: HTMLElement): string[] {
  const out: string[] = [];
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const text = (node.textContent ?? "").trim();
    if (text) out.push(text);
  }
  container.querySelectorAll("[aria-label],[title],[placeholder]").forEach((el) => {
    for (const attr of ["aria-label", "title", "placeholder"]) {
      const value = el.getAttribute(attr);
      if (value) out.push(value);
    }
  });
  return out;
}

function expectNoChinese(container: HTMLElement) {
  expect(visibleText(container).filter((text) => CJK.test(text))).toEqual([]);
}

afterEach(() => {
  localStorage.clear();
});

describe("英文界面全局组件无中文残留", () => {
  it("侧栏：导航项、分组标题、无障碍标签全英文", () => {
    const { container } = renderEn(
      <SidebarNav session={fullSession({ username: "root", is_admin: true })} />,
    );
    expect(screen.getByText("Credentials")).toBeInTheDocument();
    expect(screen.getByText("Users")).toBeInTheDocument();
    expectNoChinese(container);
  });

  it("侧栏角标：计数文案全英文", () => {
    const badge = navBadgeView("credentials", { credentials: 3 });
    expect(badge?.label).toBe("3 credentials need a new sign-in or are out of quota");
    for (const key of ["credentials", "alerts", "tasks", "upstream", "users", "api_keys"] as const) {
      const view = navBadgeView(key, { credentials: 1, alerts: 1, tasks: 1, upstream: 1, users: 1, api_keys: 1 });
      expect(view).not.toBeNull();
      expect(CJK.test(view!.label)).toBe(false);
    }
  });

  it("顶栏语言按钮：英文界面不显示汉字", () => {
    const { container } = renderEn(<LanguageToggle />);
    expectNoChinese(container);
    expect(screen.getByRole("button")).toHaveAccessibleName();
  });

  it("分页控件：页码与每页条数文案全英文", () => {
    const { container } = renderEn(
      <Pagination page={0} pageSize={20} pageCount={3} total={45} onPageChange={() => {}} />,
    );
    expectNoChinese(container);
  });

  it("弹窗与表单校验：改密对话框全英文（含校验提示）", () => {
    const { container } = renderEn(<ChangePasswordDialog required />);
    expect(screen.getByRole("heading")).toHaveTextContent("Change your password first");
    expectNoChinese(container);
  });

  it("错误提示：受控文案经 tr，非受控异常走英文兜底", () => {
    expect(tr("保存失败，请稍后重试。")).toBe("Save failed; please try again later.");
    expect(CJK.test(errorText(new Error("boom"), tr("操作失败，请稍后重试")))).toBe(false);
    // 后端受控文案原样透出（不翻译上游 / 后端原文，见 REQ-12 边界）
    expect(errorText(new ApiError(400, "bad_request", "backend message"), "fallback"))
      .toBe("backend message");
  });
});
