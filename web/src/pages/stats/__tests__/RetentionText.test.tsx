import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BillingPage } from "../../BillingPage";
import { StatsPage } from "../../StatsPage";
import { jsonResponse, mockFetch, renderPage, settle, userEvent } from "@/test-utils";
import {
  ADMIN,
  CREDENTIALS,
  EVENTS_EMPTY,
  MODEL_TIMELINE,
  MODELS,
  OVERVIEW,
  PERCENTILE_TIMELINE,
  PROVIDERS,
  TIMELINE,
  USERS,
} from "@/test-utils/stats";
import { I18nProvider, setTrLang } from "@/i18n";
import { retentionTr } from "../retention";

/**
 * 保留期文案必须与后端热更值同源（COD-59）。
 *
 * 管理台把 `retention_days` 改成 30 后，后端按 30 天裁剪；界面若仍写死 45 天
 * 就是对用户的错误承诺。这里断言三处页面在 `/api/stats/meta` 返回 30 时渲染
 * 「30 天」，接口不可用时退化为**不含天数**的中性文案，且绝不出现 45。
 */
/** 英文态渲染（Provider 决定语言，页面文案走 `tr` / `retentionTr`）。 */
function renderEn(ui: React.ReactNode) {
  return renderPage(<I18nProvider initial="en">{ui}</I18nProvider>, ADMIN);
}

const CJK = /[\u4e00-\u9fff]/;

/** 隐私说明卡的标题行：`Notice` 只透传 className，`data-testid` 拿不到，按文案定位。 */
function privacySummary() {
  return screen.getByText("隐私与统计口径").parentElement!;
}

const STATS_ROUTES = {
  "/api/stats/overview": OVERVIEW,
  "/api/stats/by-provider": PROVIDERS,
  "/api/stats/by-model": MODELS,
  "/api/stats/by-user": USERS,
  "/api/stats/by-credential": CREDENTIALS,
  "/api/stats/model-timeline": MODEL_TIMELINE,
  "/api/stats/timeline": TIMELINE,
  "/api/stats/percentile-timeline": PERCENTILE_TIMELINE,
  "/api/stats/events": EVENTS_EMPTY,
};

const BILLING_REPORT = {
  month: "2026-10", start: 1, end: 2, users: [],
  keys: [],
  totals: { requests: 0, input_tokens: 0, output_tokens: 0, cost_cny: 0, cost_usd: 0,
    success_rate: null },
};

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("保留期文案读后端实时值", () => {
  it("retentionTr：已知渲染天数，未知渲染中性文案（不含数字）", () => {
    expect(retentionTr("明细保留 {0} 天", 30, "明细按保留期保留")).toBe("明细保留 30 天");
    expect(retentionTr("明细保留 {0} 天", null, "明细按保留期保留")).toBe("明细按保留期保留");
    expect(retentionTr("明细保留 {0} 天", null, "明细按保留期保留")).not.toMatch(/\d/);
  });

  // 回归：`tr(retentionText(...))` 会把天数先插值成「…仅 30 天」，英文表里没有
  // 这个键，`tr()` 只能回落中文 msgid → 英文界面露出中文。顺序必须是先查表后插值。
  it("retentionTr：英文界面先按 msgid 查表再插值，不回落中文", () => {
    setTrLang("en");
    try {
      const known = retentionTr(
        "不保存提示词与回答 · 明细保留 {0} 天 · 成本为刊例价估算", 30,
        "不保存提示词与回答 · 明细按管理台配置的保留期保留 · 成本为刊例价估算");
      expect(known).toBe(
        "Prompts and answers are not stored · details kept 30 days · cost is estimated from list prices");
      expect(known).not.toMatch(CJK);
      const unknown = retentionTr(
        "不保存提示词与回答 · 明细保留 {0} 天 · 成本为刊例价估算", null,
        "不保存提示词与回答 · 明细按管理台配置的保留期保留 · 成本为刊例价估算");
      expect(unknown).toBe(
        "Prompts and answers are not stored · details are kept for the retention period configured in the admin console · cost is estimated from list prices");
      expect(unknown).not.toMatch(CJK);
    } finally {
      setTrLang("zh");
    }
  });

  it("统计页：meta 返回 30 时三处文案同步说 30 天，不再出现 45 天", async () => {
    mockFetch({ ...STATS_ROUTES, "/api/stats/meta": { retention_days: 30 } });
    renderPage(<StatsPage />, ADMIN);
    await settle();
    await waitFor(() => expect(privacySummary()).toHaveTextContent("明细保留 30 天"));
    // 折叠区里的长文案同样读该值（展开后才进 DOM）
    await userEvent.click(screen.getByText("隐私与统计口径"));
    expect(await screen.findByText(/逐请求明细保留 30 天/)).toBeInTheDocument();
    // 分组表的口径说明（折叠区）同样读该值
    await userEvent.click(screen.getByText("口径说明（数据源 · 延迟 · 速度）"));
    expect(await screen.findByText(/只覆盖最近 30 天/)).toBeInTheDocument();
    expect(screen.getByText(/同样取自逐请求明细（仅 30 天）/)).toBeInTheDocument();
    expect(screen.getByTestId("events-panel")).toHaveTextContent("保留 30 天");
    // 压缩读数口径（同一页面另一处保留期文案）也同步
    expect(screen.getByTestId("stats-page")).toHaveTextContent("计数按小时分桶、保留 30 天");
    // 统计页不再出现写死的 45 天
    expect(screen.getByTestId("stats-page")).not.toHaveTextContent("45 天");
  });

  it("统计页：meta 不可用时退化为中性文案，不回退到 45 天", async () => {
    mockFetch({
      ...STATS_ROUTES,
      "/api/stats/meta": () => jsonResponse({ error: { code: "boom", message: "坏了" } }, 500),
    });
    renderPage(<StatsPage />, ADMIN);
    await settle();
    await waitFor(() => expect(privacySummary()).toHaveTextContent("按管理台配置的保留期保留"));
    expect(privacySummary()).not.toHaveTextContent("45 天");
    await userEvent.click(screen.getByText("口径说明（数据源 · 延迟 · 速度）"));
    expect(screen.getByTestId("group-footnote"))
      .toHaveTextContent("同样取自逐请求明细（保留期见管理台配置）。");
    expect(screen.getByTestId("stats-page")).not.toHaveTextContent("45 天");
    // 明细卡头部的「共 N 条 · 保留 N 天」也不回退到 45
    expect(screen.getByTestId("events-panel")).toHaveTextContent("按管理台配置的保留期");
  });

  it("统计页：meta 缺字段时同样退化为中性文案", async () => {
    mockFetch({ ...STATS_ROUTES, "/api/stats/meta": {} });
    renderPage(<StatsPage />, ADMIN);
    await settle();
    await waitFor(() => expect(privacySummary()).toHaveTextContent("按管理台配置的保留期保留"));
  });

  it("账单页：meta 返回 30 时说明写 30 天", async () => {
    mockFetch({
      "/api/billing": BILLING_REPORT,
      "/api/stats/meta": { retention_days: 30 },
    });
    renderPage(<BillingPage />, ADMIN);
    expect(await screen.findByTestId("billing-keys")).toHaveTextContent("明细只保留 30 天");
  });

  it("账单页：meta 5xx 时退化为中性文案", async () => {
    mockFetch({
      "/api/billing": BILLING_REPORT,
      "/api/stats/meta": () => jsonResponse({ error: { code: "boom", message: "坏了" } }, 500),
    });
    renderPage(<BillingPage />, ADMIN);
    const keys = await screen.findByTestId("billing-keys");
    await waitFor(() => expect(keys).toHaveTextContent("按管理台配置的保留期保留"));
    expect(keys).not.toHaveTextContent("45 天");
  });
  it("统计页（英文）：meta 返回 30 时保留期文案说 30 days，不出中文", async () => {
    mockFetch({ ...STATS_ROUTES, "/api/stats/meta": { retention_days: 30 } });
    renderEn(<StatsPage />);
    await settle();
    const summary = await screen.findByText(/details kept 30 days/);
    expect(summary.textContent).not.toMatch(CJK);
    await userEvent.click(screen.getByText("Privacy & measurement"));
    expect((await screen.findByText(/per-request details are kept 30 days/)).textContent)
      .not.toMatch(CJK);
  });

  it("统计页（英文）：meta 不可用时中性文案同样是英文", async () => {
    mockFetch({
      ...STATS_ROUTES,
      "/api/stats/meta": () => jsonResponse({ error: { code: "boom", message: "坏了" } }, 500),
    });
    renderEn(<StatsPage />);
    await settle();
    const summary = (await screen.findAllByText(/configured in the admin console/))[0];
    expect(summary.textContent).not.toMatch(CJK);
  });

  it("账单页（英文）：meta 返回 30 时说 30 days", async () => {
    mockFetch({
      "/api/billing": BILLING_REPORT,
      "/api/stats/meta": { retention_days: 30 },
    });
    renderEn(<BillingPage />);
    const keys = await screen.findByTestId("billing-keys");
    await waitFor(() => expect(keys).toHaveTextContent("Details are kept 30 days only"));
    expect(keys.textContent).not.toMatch(CJK);
  });
});
