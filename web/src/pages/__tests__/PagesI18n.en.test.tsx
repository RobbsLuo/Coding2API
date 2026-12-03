import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { I18nProvider } from "@/i18n";
import { AuditPage } from "../AuditPage";
import { BillingPage } from "../BillingPage";
import { ModelCatalogPage } from "../ModelCatalogPage";
import { jsonResponse, renderPage } from "@/test-utils";
import type { ReactNode } from "react";

const CJK = /[\u4e00-\u9fff]/;

/** 英文态渲染页面（Layout 提供会话与导航，Provider 决定语言）。 */
function renderEn(ui: ReactNode) {
  return renderPage(
    <I18nProvider initial="en">{ui}</I18nProvider>,
    { username: "root", is_admin: true },
  );
}

function stubFetch(routes: Record<string, unknown>) {
  const spy = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    for (const [pattern, value] of Object.entries(routes)) {
      if (url.includes(pattern)) return jsonResponse(value);
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", spy);
  return spy;
}

/** 页头 / 表头 / 筛选 / 空态 / 导出提示里的中文必须清零。 */
function expectNoCJK(root: HTMLElement) {
  const text = root.textContent ?? "";
  expect(text.match(CJK)?.[0]).toBeUndefined();
  for (const element of root.querySelectorAll("[placeholder],[title],[aria-label]")) {
    for (const attr of ["placeholder", "title", "aria-label"]) {
      const value = element.getAttribute(attr);
      if (value) expect(`${attr}=${value}`).not.toMatch(CJK);
    }
  }
}

describe("统计 / 审计 / 账单 / 模型列表：英文态无中文残留", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("审计页：标题、筛选、表头、动作名、保留期提示均为英文", async () => {
    stubFetch({
      "/api/audit": {
        events: [
          { id: "a1", ts: 1_700_000_000, actor: "root", action: "login.success",
            target: null, detail: "", ip: "10.0.0.1", ok: 0 },
        ],
        total: 1,
        actions: ["login.success"],
        // 后端标签是中文：英文界面必须按动作码自己译
        labels: { "login.success": "登录成功" },
      },
    });
    renderEn(<AuditPage />);
    // settle 依赖中文「载入中…」，英文态等不到：直接等表格出现
    expect(await screen.findByTestId("audit-table")).toHaveTextContent("Signed in");
    expect(screen.getByTestId("audit-table")).toHaveTextContent("(failed)");
    expect(screen.getByRole("heading", { name: "Audit log" })).toBeInTheDocument();
    expectNoCJK(screen.getByTestId("audit-page"));
  });

  it("账单页：标题、表头、空态与导出提示均为英文", async () => {
    stubFetch({
      "/api/billing": {
        month: "2026-10", start: 1, end: 2, users: [], keys: [],
        totals: { requests: 0, input_tokens: 0, output_tokens: 0,
          cost_cny: 0, cost_usd: 0, success_rate: null },
      },
    });
    renderEn(<BillingPage />);
    await waitFor(() =>
      expect(screen.getByTestId("billing-page")).toHaveTextContent("Monthly bill"));
    expectNoCJK(screen.getByTestId("billing-page"));
  });

  it("模型列表页：页头、筛选、表头、探活面板均为英文", async () => {
    stubFetch({
      "/api/models/probes": { rows: [], degraded: [] },
      "/api/model-catalog": {
        models: [
          { id: "a-model", name: "A Model", provider: "alpha", family: null,
            knowledge: "2024-01-01", release_date: null, context: 128000,
            max_output: 16000, input_modalities: ["text"], output_modalities: ["text"],
            attachment: false, reasoning: true, tool_call: false,
            structured_output: false, open_weights: false,
            input: 0.5, output: 1.5, cache_read: 0.05, cache_write: null,
            available: true },
        ],
        count: 1, total: 1, currency: "USD", usd_cny_rate: 7,
        saved_at: 1_700_000_000, availability_days: 7,
      },
    });
    renderEn(<ModelCatalogPage />);
    expect(await screen.findByTestId("model-catalog-table")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Model list" })).toBeInTheDocument();
    expectNoCJK(screen.getByTestId("model-catalog-page"));
  });
});
