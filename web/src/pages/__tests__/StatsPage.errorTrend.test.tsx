import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { StatsPage } from "../StatsPage";
import { mockFetch, renderPage, settle, userEvent } from "@/test-utils";
import {
  ADMIN,
  BASE_TS,
  CREDENTIALS,
  ERRORS,
  EVENTS_EMPTY,
  MODEL_TIMELINE,
  MODELS,
  OVERVIEW,
  PROVIDERS,
  READER,
  USERS,
} from "@/test-utils/stats";

const HOUR = 3600;

const TREND = {
  points: [
    { hour: BASE_TS, failures: 9, error_types: [
      { error_type: "rate_limit", failures: 6, non_upstream: false },
      { error_type: "upstream_error", failures: 3, non_upstream: false }] },
    { hour: BASE_TS + HOUR, failures: 3, error_types: [
      { error_type: "rate_limit", failures: 3, non_upstream: false }] },
  ],
  error_types: [
    { error_type: "rate_limit", failures: 9, non_upstream: false },
    { error_type: "upstream_error", failures: 3, non_upstream: false },
  ],
  failures: 12,
  client_disconnect: 2,
  content_rejected: 4,
  since: BASE_TS,
  until: BASE_TS + 2 * HOUR,
  truncated: false,
};

function statsRoutes(trend: unknown = TREND) {
  return {
    "/api/stats/overview": OVERVIEW,
    "/api/stats/by-provider": PROVIDERS,
    "/api/stats/by-model": MODELS,
    "/api/stats/by-user": USERS,
    "/api/stats/by-credential": CREDENTIALS,
    "/api/stats/model-timeline": MODEL_TIMELINE,
    "/api/stats/events": EVENTS_EMPTY,
    "/api/stats/errors": ERRORS,
    "/api/stats/error-trend": trend,
  };
}

/** `settle()` 只等页面骨架；趋势卡片另有一次请求，等到加载态消失再断言。 */
async function trendReady() {
  await waitFor(() => expect(screen.queryByTestId("error-trend-loading")).toBeNull());
}

function lastCall(spy: ReturnType<typeof mockFetch>, path: string) {
  return spy.mock.calls
    .map(([url]) => String(url))
    .filter((url) => url.includes(path))
    .at(-1)!;
}

describe("StatsPage 失败趋势", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("按小时桶画失败趋势 + error_type 图例，并显著标注不含逐行救援判定", async () => {
    mockFetch(statsRoutes());
    renderPage(<StatsPage />, ADMIN);
    await settle();
    await trendReady();

    const panel = screen.getByTestId("error-trend-panel");
    expect(within(panel).getByTestId("error-trend-notice"))
      .toHaveTextContent("聚合口径，不含逐行救援判定");
    // COD-186：趋势不过滤探测行，界面须常显「含账号单测失败行」的来源标注
    expect(within(panel).getByTestId("error-trend-probe-source"))
      .toHaveTextContent("含账号单测失败行（来源标记 system:account_probe）");
    // 两个小时桶各一根柱，高度按最大值归一（9 → 100%，3 → 33%）
    const bars = within(panel).getAllByTestId(/^error-trend-bar-/);
    expect(bars).toHaveLength(2);
    expect(bars[0].style.height).toBe("100%");
    expect(bars[1].style.height).toBe("33%");
    // 图例：按错误类型聚合，失败数降序，未上报显示「失败」
    expect(within(panel).getByTestId("error-trend-legend-rate_limit"))
      .toHaveTextContent("额度耗尽");
    expect(within(panel).getByTestId("error-trend-legend-rate_limit"))
      .toHaveTextContent("9");
    // 与失败归因排行对账：趋势只算上游失败，断连 / 内容拒绝各自单列
    expect(within(panel).getByTestId("error-trend-disconnect"))
      .toHaveTextContent("其中客户端断连 2（非上游，排行已剔除）");
    expect(within(panel).getByTestId("error-trend-content-rejected"))
      .toHaveTextContent("内容拒绝 4（不计入趋势失败数，排行仍单列");
    expect(within(panel).getByTestId("error-trend-legend-upstream_error"))
      .toHaveTextContent("3");
    expect(within(panel).getByTestId("error-trend-legend"))
      .toHaveTextContent("失败合计 12");
    // 趋势卡片没有「未救回」数据（小时汇总判不出救援），只有提示语里提到
    expect(panel.querySelector("[data-testid^='error-unrescued-']")).toBeNull();
    expect(within(panel).queryByRole("table")).toBeNull();
  });

  it("默认近 7 天；切换时间窗重取，选「全部」传 since=0", async () => {
    const spy = mockFetch(statsRoutes());
    renderPage(<StatsPage />, ADMIN);
    await settle();
    await trendReady();

    const first = new URLSearchParams(lastCall(spy, "/api/stats/error-trend").split("?")[1]);
    expect(Number(first.get("since"))).toBeGreaterThan(
      Math.floor(Date.now() / 1000) - 8 * 86400);
    expect(first.get("until")).toBeNull();

    await userEvent.selectOptions(screen.getByTestId("error-trend-window"), "all");
    await waitFor(() => {
      const url = lastCall(spy, "/api/stats/error-trend");
      expect(new URLSearchParams(url.split("?")[1]).get("since")).toBe("0");
    });
  });

  it("since 锚定：重渲染 / 切窗口只发一次请求（queryKey 不抽风）", async () => {
    const spy = mockFetch(statsRoutes());
    renderPage(<StatsPage />, ADMIN);
    await settle();
    await trendReady();

    const trendCalls = () => spy.mock.calls
      .map(([url]) => String(url))
      .filter((url) => url.includes("/api/stats/error-trend"));
    expect(trendCalls()).toHaveLength(1);

    // 切到 30 天再切回 7 天：同一个 days 必须复用同一个 queryKey（同 URL）
    await userEvent.selectOptions(screen.getByTestId("error-trend-window"), "30");
    await waitFor(() => expect(trendCalls()).toHaveLength(2));
    await userEvent.selectOptions(screen.getByTestId("error-trend-window"), "7");
    await waitFor(() => expect(trendCalls()).toHaveLength(3));
    expect(trendCalls()[0]).toBe(trendCalls()[2]);
  });

  it("viewer 也能看（沿用统计只读权限），空窗口显示空态", async () => {
    mockFetch(statsRoutes({ points: [], error_types: [], failures: 0,
                            since: 0, until: 0, truncated: true }));
    renderPage(<StatsPage />, READER);
    await settle();
    await trendReady();

    const panel = screen.getByTestId("error-trend-panel");
    expect(within(panel).getByTestId("error-trend-empty"))
      .toHaveTextContent("该时间窗内没有失败请求");
    // 截断时在口径说明（默认收起）里给出实际覆盖区间
    expect(within(panel).getByTestId("error-trend-footnote"))
      .toHaveTextContent("口径说明（失败趋势）");
    // viewer 看不到 operator+ 的失败归因卡片，但趋势卡片在
    expect(screen.queryByTestId("error-panel")).toBeNull();
  });

  it("加载失败给出错误态而不是空态", async () => {
    mockFetch({
      ...statsRoutes(),
      "/api/stats/error-trend": () => new Response("boom", { status: 500 }),
    });
    renderPage(<StatsPage />, ADMIN);
    await settle();
    await trendReady();

    expect(screen.getByTestId("error-trend-error"))
      .toHaveTextContent("失败趋势加载失败");
    expect(screen.queryByTestId("error-trend-empty")).toBeNull();
  });
});
