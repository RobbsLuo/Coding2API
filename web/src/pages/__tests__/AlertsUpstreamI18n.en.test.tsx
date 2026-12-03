import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nProvider } from "@/i18n";
import { PoolOverview } from "@/components/PoolOverview";
import type { Credential } from "@/api/types";
import { makeCredential, renderPage } from "@/test-utils";
import { AlertsPage } from "../AlertsPage";

const CJK = /[\u4e00-\u9fff]/;

/** 英文态渲染页面（Layout 提供会话与导航，Provider 决定语言）。 */
function renderEn(ui: React.ReactNode) {
  return renderPage(<I18nProvider initial="en">{ui}</I18nProvider>, {
    username: "root",
    is_admin: true,
  });
}

function stubFetch(body: unknown) {
  const spy = vi.fn(
    async () =>
      new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
  );
  vi.stubGlobal("fetch", spy);
  return spy;
}

describe("告警页 / 上游概况：英文态插值文案不再漏中文", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("告警页标题与记录 aria-label 均为英文（含条数插值）", async () => {
    stubFetch({
      total: 1,
      alerts: [
        {
          id: "alert_1",
          ts: 1_700_000_000,
          rule: "pool_empty",
          severity: "critical",
          scope: "pool",
          message: "No credentials available",
          detail: "{}",
          delivered: 1,
          delivery_error: null,
          resolved_at: null,
        },
      ],
    });
    renderEn(<AlertsPage />);
    const main = await screen.findByRole("main");
    await waitFor(
      () => expect(within(main).getByTestId("alerts-table")).toBeInTheDocument(),
      { timeout: 3000 },
    );

    const text = main.textContent ?? "";
    expect(text).toContain("Recent alerts");
    expect(text).toContain("(1)");
    expect(text).not.toContain("最近告警");

    const labels = [...main.querySelectorAll("[aria-label]")].map(
      (el) => el.getAttribute("aria-label") ?? "",
    );
    expect(labels.length).toBeGreaterThan(0);
    for (const label of labels) expect(label).not.toMatch(CJK);
    expect(labels.join(" | ")).toContain("Alerts");
  });

  it("上游概况健康度分布的 aria-label 为英文（含四态插值）", () => {
    const credentials = [makeCredential({}) as Credential];
    renderEn(<PoolOverview credentials={credentials} now={Date.now() / 1000} />);

    const label = screen.getByTestId("pool-overview").querySelector("[aria-label]");
    const text = label?.getAttribute("aria-label") ?? "";
    expect(text).toMatch(/Health distribution/);
    expect(text).not.toMatch(CJK);
  });
});
