import { render, screen, waitFor } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ColumnHeaderRow, Row } from "../row";
import type { Actions } from "../actions";
import { I18nProvider } from "@/i18n";
import type { Lang } from "@/i18n";
import { makeCredential } from "@/test-utils";
import type { Credential } from "@/api/types";

const noop = vi.fn();

function makeActions(): Actions {
  // 只提供本用例会点到的菜单项；其余动作不会被触发。
  return {
    revive: noop, forceRevive: noop, toggle: noop, pin: noop, remove: noop,
    probe: noop, checkin: noop, growth: noop, activity: noop, credits: noop,
    checkinLog: noop, limits: noop, tags: noop, nickname: noop, weight: noop,
    webCookie: noop, loginSecret: noop, sanitize: noop, export: noop,
  };
}

function renderRow(lang: Lang, credential: Record<string, unknown>) {
  render(
    <I18nProvider initial={lang}>
      <table>
        <tbody>
          <Row
            credential={makeCredential(credential) as unknown as Credential}
            ledger="pool"
            now={1_700_000_000}
            expiryWindow={129600}
            expirySecondaryWindow={604800}
            tokenWarning={3600}
            canWrite
            showGrowth
            busy={false}
            selected={false}
            onSelect={noop}
            confirming={false}
            creditsOpen={false}
            onConfirmDelete={noop}
            actions={makeActions()}
          />
        </tbody>
      </table>
    </I18nProvider>,
  );
}

/** 菜单项是 Radix 的 menuitem：渲染在 portal 里，按 role 查而不是按 DOM 层级。 */
/** ⋯ 菜单要真点开：Radix 只在打开时把 menuitem 挂到 portal。 */
async function openMenu() {
  await userEvent.click(screen.getByTestId("actions-cred_1"));
  return screen.getAllByRole("menuitem").map((item) => item.textContent ?? "");
}

describe("凭证行与 ⋯ 操作菜单文案", () => {
  const full: Record<string, unknown> = {
    provider: "codebuddy",
    pinned: 1,
    limits: '{"daily":1}',
    allowed_models: "gpt-4",
    tags: ["prod"],
    routing_weight: 3,
    login_secret: 1,
    sanitize_markers: false,
    disabled: 1,
  };

  it("英文下菜单项、行内徽章与 aria 标签全部走字符串表", async () => {
    renderRow("en", full);
    const labels = (await openMenu()).join("|");
    expect(labels).toContain("Growth center");
    expect(labels).toContain("Activity report");
    expect(labels).toContain("Check-in log");
    expect(labels).toContain("Restore");
    expect(labels).toContain("Force restore");
    expect(labels).toContain("Pause");
    expect(labels).toContain("Unpin");
    expect(labels).toContain("Edit limits/models");
    expect(labels).toContain("Edit tags");
    expect(labels).toContain("Weight 3");
    expect(labels).toContain("Fingerprint sanitize");
    expect(labels).toContain("(off)");
    expect(labels).toContain("Export credential");
    expect(labels).toContain("Delete");
    // 行内徽章 / aria 标签
    expect(screen.getByText("Pinned")).toBeInTheDocument();
    expect(screen.getByText("Limits")).toBeInTheDocument();
    expect(screen.getByText("Models")).toBeInTheDocument();
    expect(screen.getByTestId("actions-cred_1")).toHaveAttribute("aria-label", "More actions");
    expect(screen.getByTestId("select-cred_1")).toHaveAttribute("aria-label", "Select 主账号");
    expect(screen.getByTestId("credits-cred_1")).toHaveAttribute("aria-label", "Usage history");
    // 昵称与后端数据不翻译
    expect(screen.getByText("主账号")).toBeInTheDocument();
  });

  it("英文下列头提示（ColumnHint）走字符串表", async () => {
    const { container } = render(
      <I18nProvider initial="en">
        <table>
          <thead>
            <ColumnHeaderRow
              groupKey="codebuddy"
              canWrite
              showGrowth
              sort="nickname"
              order="asc"
              toggle={noop}
            />
          </thead>
        </table>
      </I18nProvider>,
    );
    // 每个列头右侧一个问号（ColumnHint），第一个属于「凭证」列
    const hints = container.querySelectorAll(".cursor-help");
    expect(hints.length).toBeGreaterThan(0);
    await userEvent.hover(hints[0] as Element);
    await waitFor(() =>
      expect(screen.getByText(/scheduler prefers this credential/i)).toBeInTheDocument(),
    );
  });

  it("中文下保持改动前的原有文案", async () => {
    renderRow("zh", { ...full, provider: "codebuddy", disabled: 0, login_secret: 0 });
    const labels = (await openMenu()).join("|");
    expect(labels).toContain("活跃上报");
    expect(labels).toContain("暂停");
    expect(labels).toContain("取消指定");
    expect(labels).toContain("编辑限额/模型");
    expect(labels).toContain("编辑标签");
    expect(labels).toContain("权重 3");
    expect(labels).toContain("导出凭证");
    expect(labels).toContain("删除");
    expect(screen.getByText("已指定")).toBeInTheDocument();
    expect(screen.getByTestId("actions-cred_1")).toHaveAttribute("aria-label", "更多操作");
  });

  it("小浣熊的账号密码项与其状态也走字符串表", async () => {
    renderRow("en", { provider: "raccoon", login_secret: 1, web_cookie_state: "expired" });
    const labels = (await openMenu()).join("|");
    expect(labels).toContain("Account password");
    expect(labels).toContain("(saved)");
  });

  it("未设置权重与标签时菜单显示「设置」类文案", async () => {
    renderRow("en", { provider: "qoder", tags: [], enabled: 0, web_cookie_state: "expired" });
    const labels = (await openMenu()).join("|");
    expect(labels).toContain("Set limits/models");
    expect(labels).toContain("Set tags");
    expect(labels).toContain("Set weight");
    expect(labels).toContain("Resume");
    expect(labels).toContain("Web cookie");
    expect(labels).toContain("(expired)");
  });
});
