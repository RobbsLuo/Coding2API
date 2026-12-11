import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { BillingPage } from "../BillingPage";
import { jsonResponse, renderPage } from "@/test-utils";

const REPORT = {
  month: "2026-10",
  start: 1,
  end: 2,
  users: [
    { username: "alice", requests: 12, ok_count: 11, input_tokens: 12000,
      output_tokens: 3000, cached_tokens: null, credit: null, cost_usd: 0.5,
      cost_cny: 3.6 },
  ],
  keys: [
    { api_key_id: "key_123456789", key_name: "ci", username: "alice",
      requests: 12, ok_count: 11, input_tokens: 12000, output_tokens: 3000,
      cached_tokens: null, credit: null, cost_usd: 0.5, cost_cny: 3.6 },
  ],
  models: [
    { model: "gpt-4o-mini", requests: 12, ok_count: 11, input_tokens: 12000,
      output_tokens: 3000, cached_tokens: null, credit: null, cost_usd: 0.5,
      cost_cny: 3.6 },
    { model: "unknown", requests: 1, ok_count: 0, input_tokens: 10,
      output_tokens: 0, cached_tokens: null, credit: null, cost_usd: 0,
      cost_cny: 0 },
  ],
  totals: {
    requests: 12, input_tokens: 12000, output_tokens: 3000,
    cost_cny: 3.6, cost_usd: 0.5, success_rate: 11 / 12,
  },
};

function mockFetch(payload: unknown = REPORT) {
  // 收下 URL：断言「切月份后重新拉取」要读 calls 里的请求地址
  const fetchMock = vi.fn(async (_url: string) => jsonResponse(payload));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("BillingPage", () => {
  it("渲染汇总与三张表", async () => {
    mockFetch();
    renderPage(<BillingPage />);
    expect(await screen.findByTestId("billing-users")).toHaveTextContent("alice");
    expect(screen.getByTestId("billing-keys")).toHaveTextContent("ci");
    expect(screen.getByTestId("billing-models")).toHaveTextContent("gpt-4o-mini");
    expect(screen.getByTestId("billing-models")).toHaveTextContent("unknown");
    expect(screen.getByTestId("billing-totals")).toHaveTextContent("¥3.6");
    // 汇总里的成功率按百分比展示
    expect(screen.getByTestId("billing-totals")).toHaveTextContent("91.7%");
  });

  it("切到「按模型」维度只看模型表", async () => {
    mockFetch();
    renderPage(<BillingPage />);
    await screen.findByTestId("billing-users");
    await userEvent.click(screen.getByTestId("billing-dimension-model"));
    expect(screen.getByTestId("billing-models")).toHaveTextContent("gpt-4o-mini");
    // 切换是互斥视图：另外两张表不渲染，避免同一屏两套口径并列
    expect(screen.queryByTestId("billing-users")).not.toBeInTheDocument();
    expect(screen.queryByTestId("billing-keys")).not.toBeInTheDocument();
    await userEvent.click(screen.getByTestId("billing-dimension-all"));
    expect(screen.getByTestId("billing-users")).toBeInTheDocument();
  });

  it("旧后端不返回 models 时模型面板走空态", async () => {
    const { models: _dropped, ...legacy } = REPORT;
    mockFetch(legacy);
    renderPage(<BillingPage />);
    expect(await screen.findByTestId("billing-models"))
      .toHaveTextContent("该月没有按模型的请求");
  });

  it("空数据时说明按 Key 聚合来自永久小时汇总", async () => {
    mockFetch({ ...REPORT, users: [], keys: [] });
    renderPage(<BillingPage />);
    expect(await screen.findByText("该月没有请求记录")).toBeInTheDocument();
    expect(screen.getByText(/按 Key 聚合来自全维度小时汇总（永久保留）/))
      .toBeInTheDocument();
    // 旧口径（明细 45 天导致更早月份按 Key 为空）已不成立，不得回潮
    expect(screen.queryByText(/明细只保留 45 天/)).not.toBeInTheDocument();
  });

  it("历史月份存在 Key 行时正常渲染，不显示空态文案", async () => {
    mockFetch({
      ...REPORT,
      month: "2025-01",
      keys: [
        { ...REPORT.keys[0], api_key_id: "key_history0001", key_name: "legacy" },
      ],
    });
    renderPage(<BillingPage />);
    const keysPanel = await screen.findByTestId("billing-keys");
    expect(keysPanel).toHaveTextContent("legacy");
    expect(keysPanel).toHaveTextContent("alice");
    expect(screen.queryByText("该月没有带 Key 的请求")).not.toBeInTheDocument();
    expect(screen.queryByText(/仅老库未回填的月份为空/)).not.toBeInTheDocument();
  });

  it("接口失败展示错误提示", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse(
      { error: { code: "forbidden", message: "需要操作员权限" } }, 403)));
    renderPage(<BillingPage />);
    expect(await screen.findByText("需要操作员权限")).toBeInTheDocument();
  });

  it("切换月份重新拉取账单", async () => {
    const fetchMock = mockFetch();
    renderPage(<BillingPage />);
    await screen.findByTestId("billing-users");
    fireEvent.change(screen.getByTestId("billing-month"),
                     { target: { value: "2026-08" } });
    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([url]) =>
        String(url).includes("month=2026-08"))).toBe(true);
    });
  });

  it("导出 CSV 走 blob 下载并提示", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).includes("format=csv")) {
        return new Response("username,requests\n", { status: 200 });
      }
      return jsonResponse(REPORT);
    });
    vi.stubGlobal("fetch", fetchMock);
    const blobs: string[] = [];
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: () => { blobs.push("blob"); return "blob:x"; },
      revokeObjectURL: () => undefined,
    });
    renderPage(<BillingPage />);
    await screen.findByTestId("billing-users");
    await userEvent.click(screen.getByTestId("billing-export-csv"));
    await waitFor(() => {
      expect(blobs).toHaveLength(1);
    });
    expect(await screen.findByText(/已导出 .* CSV 账单/)).toBeInTheDocument();
  });
});
