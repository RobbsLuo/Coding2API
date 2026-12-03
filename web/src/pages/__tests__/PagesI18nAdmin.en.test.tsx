import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import { I18nProvider, setTrLang } from "@/i18n";
import { ApiKeysPage } from "../ApiKeysPage";
import { BackupsPage } from "../BackupsPage";
import { LogsPage } from "../LogsPage";
import { SettingsPage } from "../SettingsPage";
import { StatsPage } from "../StatsPage";
import { UsersPage } from "../UsersPage";
import { UpstreamStatusPage } from "../UpstreamStatusPage";
import { MockEventSource, mockFetch, renderPage } from "@/test-utils";
import { mockAll } from "@/test-utils/settings";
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

const CJK = /[\u4e00-\u9fff]/;

/** 英文态渲染（Layout 提供会话与导航，Provider 决定语言）。 */
function renderEn(ui: ReactNode) {
  return renderPage(<I18nProvider initial="en">{ui}</I18nProvider>, ADMIN);
}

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

beforeEach(() => {
  vi.unstubAllGlobals();
  MockEventSource.reset();
});

describe("设置 / 日志 / 备份 / 上游状态 / 统计：英文态可读", () => {
  it("API Key 列表：用量窗口的表头与切换按钮为英文", async () => {
    // USAGE_WINDOW_LABELS 曾被 api/hooks.ts 在 I18nProvider 设语言前静态求值，
    // 切到英文后表头仍是「今日」。这里锁住渲染点再过 tr 的契约。
    mockFetch({
      "/api/api-keys": {
        api_keys: [{
          id: "key_1", username: "root", name: "laptop", preview: "sk-…Ab3d",
          created_at: 1_700_000_000, last_used_at: null, provider_binding: "",
          allowed_ips: "", allowed_models: "", usage: { requests: 0, tokens: 0, cost_usd: 0 },
        }],
        total: 1,
        window: "today",
        providers: [],
      },
    });
    renderEn(<ApiKeysPage />);
    const table = await screen.findByTestId("keys-table");
    expect(table).toHaveTextContent("Usage · Today");
    expect(screen.getByTestId("usage-window-today")).toHaveTextContent("Today");
    expect(screen.getByTestId("usage-window-7d")).toHaveTextContent("Last 7 days");
    expect(screen.getByTestId("key-usage-key_1")).toHaveTextContent("Today unused");
    expect(table.textContent ?? "").not.toMatch(CJK);
  });

  it("设置页：页头、一级与二级 tab 为英文，后端下发的中文项名原样透传", async () => {
    // 后端 SETTINGS / GROUPS / TASK_GROUPS 的 label 都是中文：英文界面按源串查表，
    // 命中的（任务名、组名）译成英文，未命中的（配置项名称 / 说明）原样透传。
    mockAll();
    renderEn(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByTestId("settings-task-groups-account")).toBeInTheDocument());

    const page = screen.getByTestId("settings-page");
    // 命中：任务名「额度探测」→ Quota probe；分组「账号维护」→ Accounts
    expect(screen.getByTestId("settings-task-groups-account")).toHaveTextContent("Accounts");
    expect(page).toHaveTextContent("Quota probe");
    // 未命中：后端下发的配置项名称按原值展示，不抛错、不显示 key
    expect(page).toHaveTextContent("额度探测周期（分钟）");
    // 一级 tab 与页头按钮为英文
    expect(screen.getByTestId("settings-sections-tasks")).toHaveTextContent("Background tasks");
    // 不出现 i18n key 原文
    expect(page.textContent ?? "").not.toMatch(/settings\.[a-z]+\./);
  });

  it("设置页网关分组：后端中文组名按源串译成英文", async () => {
    mockAll();
    renderEn(<SettingsPage />);
    await waitFor(() =>
      expect(screen.getByTestId("settings-sections-gateway")).toBeInTheDocument());
    const { userEvent } = await import("@/test-utils");
    await userEvent.click(screen.getByTestId("settings-sections-gateway"));
    // 命中：「后台任务节流」→ Task pacing（样例配置里 pacer 组是唯一有配置项的组）
    expect(screen.getByTestId("settings-gateway-groups")).toHaveTextContent("Task pacing");
  });

  it("日志页：筛选、表头、计数与空态均为英文（日志正文是上游原样透传）", async () => {
    mockFetch({
      "/api/logs": {
        capacity: 500,
        limit: 500,
        lines: [
          { seq: 1, ts: 1_700_000_000.5, level: "INFO", logger: "src.api.chat",
            message: "request completed" },
          { seq: 2, ts: 1_700_000_001.5, level: "WARNING", logger: "src.provider.trae",
            message: "upstream 500" },
        ],
      },
    });
    renderEn(<LogsPage />);
    await waitFor(() => expect(screen.getByTestId("logs-page")).toHaveTextContent("upstream 500"));
    expectNoCJK(screen.getByTestId("logs-page"));
  });

  it("备份页：页头、表头、动作按钮与空态均为英文", async () => {
    mockFetch({ "/api/backups": { backups: [], pending: null } });
    renderEn(<BackupsPage />);
    await waitFor(() => expect(screen.getByTestId("backups-page")).toBeInTheDocument());
    await waitFor(() => expectNoCJK(screen.getByTestId("backups-page")));
  });

  it("上游状态页：概览、档位徽标与来源卡片均为英文", async () => {
    mockFetch({
      "/api/upstream-status": {
        summary: { level: "operational", operational: 1, abnormal: 0, unknown: 0, total: 1 },
        fetched_at: 1_700_000_000,
        sources: [
          { key: "kilo", label: "Kilo", scope: "channel",
            page_url: "https://status.kilo.ai", related_providers: ["kilo"],
            level: "operational", fetched_at: 1_700_000_000, error: null,
            source_stale: false, components: [], incidents: [] },
        ],
        enabled: true,
        interval_seconds: 300,
        server_time: 1_700_000_030,
      },
    });
    renderEn(<UpstreamStatusPage />);
    await waitFor(() =>
      expect(screen.getByTestId("upstream-status-page")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId("upstream-overview")).toBeInTheDocument());
    expectNoCJK(screen.getByTestId("upstream-status-page"));
  });

  it("统计页：总览、分组表头、筛选与图例均为英文", async () => {
    mockFetch({
      "/api/stats/overview": OVERVIEW,
      "/api/stats/by-provider": PROVIDERS,
      "/api/stats/by-model": MODELS,
      "/api/stats/by-user": USERS,
      "/api/stats/by-credential": CREDENTIALS,
      "/api/stats/model-timeline": MODEL_TIMELINE,
      "/api/stats/timeline": TIMELINE,
      "/api/stats/percentile-timeline": PERCENTILE_TIMELINE,
      "/api/stats/events": EVENTS_EMPTY,
    });
    renderEn(<StatsPage />);
    await waitFor(() => expect(screen.getByTestId("stats-page")).toBeInTheDocument());
    await waitFor(() => expectNoCJK(screen.getByTestId("stats-page")));
  });
});
/**
 * COD-66 回归：模块级 `tr()` 会把加载瞬间的语言冻住，切英文后这些「表值」仍是中文。
 * 这里直接读表（不走渲染），确保取值是惰性的。
 */
describe("标签表随语言切换（不被模块级 tr 冻住）", () => {
  it("角色 / 渠道 / 配额字段 / 向导文案在英文下无中文", async () => {
    const { ROLE_LABELS, ROLE_OPTIONS } = await import("@/api/types");
    const { PROVIDER_LABEL } = await import("@/api/providers");
    const { QUOTA_FIELDS } = await import("@/api/keyQuota");
    setTrLang("en");
    const values = [
      ...Object.values(ROLE_LABELS),
      ...ROLE_OPTIONS.map((option) => option.label),
      ...Object.values(PROVIDER_LABEL),
      ...QUOTA_FIELDS.flatMap((field) => [field.label, field.hint]),
    ];
    expect(values.filter((value) => CJK.test(value))).toEqual([]);
    setTrLang("zh");
    expect(ROLE_LABELS.admin).toBe("管理员");
    expect(PROVIDER_LABEL.raccoon).toBe("小浣熊");
    expect(QUOTA_FIELDS[0].label).toBe("每日请求数");
  });

  it("用户页：角色下拉与角色说明在英文下无中文", async () => {
    mockFetch({
      "/api/users": { users: [
        { username: "root", role: "admin", is_active: 1, created_at: 1_700_000_000,
          last_login_at: null, must_change_password: 0 },
      ], total: 1 },
    });
    renderEn(<UsersPage />);
    await waitFor(() => expect(screen.getByTestId("users-page")).toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId("users-table")).toBeInTheDocument());
    expectNoCJK(screen.getByTestId("users-page"));
  });
});
