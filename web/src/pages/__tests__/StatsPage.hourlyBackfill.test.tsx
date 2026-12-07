import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { StatsPage } from "../StatsPage";
import { jsonResponse, mockFetch, renderPage } from "@/test-utils";
import {
  ADMIN,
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

/**
 * 「历史小时汇总未回填」提示 + 手动重算入口（COD-55）。
 *
 * 后端在启动时就自动回填一次；这层 UI 只需要如实反映状态并给显式出口：
 * 未回填时出现提示与按钮、点了触发 POST、已就绪 / 已关提示时不显示。
 */
const PENDING = {
  pending: true,
  running: false,
  last_result: "idle",
  dismissed: false,
  retention_days: 45,
  // 孤儿（汇总有、明细已无）：与缺口同屏并列，零值也如实显示 0
  dim_orphans: 0,
  hourly_orphans: 0,
};

const READY = { ...PENDING, pending: false };

/** 统计页其余卡片的数据（只关心回填面板，其余给最小可用样例）。 */
const PAGE_ROUTES = {
  "/api/stats/overview": OVERVIEW,
  "/api/stats/by-provider": PROVIDERS,
  "/api/stats/by-model": MODELS,
  "/api/stats/by-user": USERS,
  "/api/stats/by-credential": CREDENTIALS,
  "/api/stats/model-timeline": MODEL_TIMELINE,
  "/api/stats/events": EVENTS_EMPTY,
  "/api/stats/errors": ERRORS,
};

function routes(status: unknown, extra: Record<string, unknown> = {}) {
  return { ...PAGE_ROUTES, "/api/stats/hourly-backfill": status, ...extra };
}

function renderStats(isAdmin = true) {
  return renderPage(<StatsPage />, isAdmin ? ADMIN : READER);
}

/** 面板只在状态接口回来后才出现（此前是 null）。 */
async function panel() {
  return screen.findByTestId("stats-hourly-backfill");
}

describe("统计页：历史小时汇总回填提示", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it("检测到未回填时展示提示与「历史重算」入口，并在点击后提示结果", async () => {
    const spy = mockFetch(routes(PENDING));
    // 单独覆盖 POST 的返回：跑完 → 行数通知
    spy.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const post = (init?.method ?? "GET").toUpperCase() === "POST";
      if (url.includes("/api/stats/hourly-backfill")) {
        return jsonResponse(post ? { ...READY, skipped: null, rows: 12 } : PENDING);
      }
      for (const [pattern, value] of Object.entries(PAGE_ROUTES)) {
        if (url.includes(pattern)) return jsonResponse(value);
      }
      return jsonResponse({});
    });

    renderStats();
    const notice = await panel();
    expect(notice.textContent).toContain("历史小时汇总尚未回填");
    expect(notice.textContent).toContain("45");
    // 无孤儿时显示 0，而不是缺字段
    expect(notice.textContent).toContain("小时侧 0 行 / 全维度侧 0 行");

    await userEvent.click(screen.getByRole("button", { name: "历史重算" }));
    await waitFor(() =>
      expect(screen.getByTestId("stats-hourly-backfill").textContent).toContain(
        "已重算 12 行小时汇总",
      ));
  });

  it("有孤儿时同屏报出两侧行数，供运维判断脏汇总规模", async () => {
    mockFetch(routes({ ...PENDING, dim_orphans: 38, hourly_orphans: 12 }));
    renderStats();
    const notice = await panel();
    expect(notice.textContent).toContain("小时侧 12 行 / 全维度侧 38 行");
    expect(notice.textContent).toContain("重算不会清理");
  });

  it("已回填且不在跑时不渲染任何提示", async () => {
    mockFetch(routes(READY));
    renderStats();
    await waitFor(() => expect(screen.getByTestId("stats-page")).toBeTruthy());
    expect(screen.queryByTestId("stats-hourly-backfill")).toBeNull();
  });

  it("提示已关闭（且不在跑）时不再显示", async () => {
    mockFetch(routes({ ...PENDING, dismissed: true }));
    renderStats();
    await waitFor(() => expect(screen.getByTestId("stats-page")).toBeTruthy());
    expect(screen.queryByTestId("stats-hourly-backfill")).toBeNull();
  });

  it("回填中展示「回填中」状态且按钮禁用", async () => {
    mockFetch(routes({ ...PENDING, running: true }));
    renderStats();
    const notice = await panel();
    expect(notice.textContent).toContain("正在回填历史小时汇总");
    const button = screen.getByRole("button", { name: "历史重算" });
    expect((button as HTMLButtonElement).disabled).toBe(true);
  });

  it("viewer 不渲染，也不请求状态端点（后端同样 403）", async () => {
    const spy = mockFetch(routes(PENDING));
    renderStats(false);
    await waitFor(() => expect(screen.getByTestId("stats-page")).toBeTruthy());
    expect(screen.queryByTestId("stats-hourly-backfill")).toBeNull();
    expect(spy.mock.calls.some(([url]) =>
      String(url).includes("/api/stats/hourly-backfill"))).toBe(false);
  });

  it("关闭提示的按钮调用 dismiss 端点", async () => {
    const spy = mockFetch(routes(PENDING, {
      "/api/stats/hourly-backfill/dismiss": { ...PENDING, dismissed: true },
    }));
    renderStats();
    await panel();
    await userEvent.click(screen.getByRole("button", { name: "关闭提示" }));
    await waitFor(() =>
      expect(spy.mock.calls.some(([url, init]) =>
        String(url).includes("/dismiss")
        && (init?.method ?? "GET").toUpperCase() === "POST")).toBe(true));
  });

  it("重算失败时给出可读提示，且面板仍在（历史仍缺）", async () => {
    const spy = mockFetch(routes(PENDING));
    spy.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const post = (init?.method ?? "GET").toUpperCase() === "POST";
      if (url.includes("/api/stats/hourly-backfill") && post) {
        return jsonResponse({ error: { code: "boom", message: "boom" } }, 500);
      }
      if (url.includes("/api/stats/hourly-backfill")) return jsonResponse(PENDING);
      for (const [pattern, value] of Object.entries(PAGE_ROUTES)) {
        if (url.includes(pattern)) return jsonResponse(value);
      }
      return jsonResponse({});
    });
    renderStats();
    await panel();
    await userEvent.click(screen.getByRole("button", { name: "历史重算" }));
    await waitFor(() =>
      expect(screen.getByTestId("stats-hourly-backfill").textContent).toContain(
        "重算失败，请稍后重试",
      ));
  });
});
