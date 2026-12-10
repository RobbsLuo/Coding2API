import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ReactNode } from "react";
import { vi } from "vitest";
import { Layout } from "@/Layout";
import type { SessionInfo } from "@/api/types";

export function makeClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
}

/**
 * 测试会话：只需给 username（+ 可选的升级字段）。
 *
 * 给 SessionInfo 加了 role / must_change_password，历史上几十处调用点
 * 只传 `{ username, is_admin }`。这里按 is_admin 推导 role 并补默认值，
 * 避免为了两个新字段去改所有测试（也顺带让老测试继续验证向后兼容）。
 */
export type TestSession = Pick<SessionInfo, "username"> &
  Partial<Omit<SessionInfo, "username">>;

export function fullSession(session: TestSession): SessionInfo {
  const { role, is_operator, ...rest } = session;
  const resolvedRole = role ?? (session.is_admin ? "admin" : "viewer");
  return {
    must_change_password: false,
    is_admin: rest.is_admin ?? false,
    ...rest,
    role: resolvedRole,
    // 未显式给 is_operator 时按角色推导（admin/operator 可写），
    // 让老测试继续只传 { username, is_admin } 即可。
    is_operator: is_operator ?? (Boolean(rest.is_admin) || resolvedRole === "operator"),
  } as SessionInfo;
}

/** 在 Layout 下渲染页面，让 useSessionContext 拿到会话。 */
export function renderPage(ui: ReactNode, session: TestSession = { username: "root", is_admin: true },
                           path = "/page") {
  return render(
    <QueryClientProvider client={makeClient()}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route element={<Layout session={fullSession(session)} />}>
            <Route path="/page" element={ui} />
            {/* 兜住其它入口（含「/?new=1」这类带查询串的深链），且必须在
                Layout 里，页面才能通过 useOutletContext 拿到会话 */}
            <Route path="*" element={ui} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** 独立渲染（登录页/激活页不需要 Layout）。 */
export function renderStandalone(ui: ReactNode, path = "/") {
  return render(
    <QueryClientProvider client={makeClient()}>
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

export function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/**
 * 未显式 mock 时也要能过的请求（Layout 每个页面都在发）。
 *
 * 侧栏角标：默认回「无待办」，调用方可用自己的同名路由覆盖。不兜底的话，
 * 所有 `renderPage` 用例都会在未 mock 的 URL 上直接抛错。
 */
const DEFAULT_ROUTES: Record<string, unknown> = {
  "/api/nav-badges": {},
  // 失败归因（StatsPage 对 operator+ 恒发）：默认「没有失败」，避免每个用例
  // 都要 mock 一条；需要真实数据的用例覆盖同名路由即可。
  "/api/stats/errors": { errors: [], client_disconnect: 0 },
  // 失败趋势（StatsPage 对所有角色恒发）：默认「没有失败」
  "/api/stats/error-trend": {
    points: [], error_types: [], failures: 0, client_disconnect: 0,
    since: 0, until: 0, truncated: false,
  },
  // 历史小时汇总回填状态（StatsPage 对 operator+ 恒发）：默认「已就绪」，
  // 未回填提示不出现。需要提示态的用例覆盖同名路由即可。
  "/api/stats/hourly-backfill": {
    pending: false, running: false, last_result: "idle", dismissed: false,
    retention_days: 45, dim_orphans: 0, hourly_orphans: 0,
  },
};

/**
 * 凭证页专用：组头会读 `/api/playground/models`（与 Playground 同源）。
 *
 * 单独一个入口，而不是塞进 `DEFAULT_ROUTES` —— 全局兜底会让**别的页面**漏 mock
 * 时也静默拿到空列表，掩盖真实回归。用例覆盖同名路由即可断言模型数量。
 */
export function mockCredentialsFetch(
  routes: Record<string, unknown | ((url: string) => Response)>,
) {
  return mockFetch({ "/api/playground/models": { object: "list", data: [] }, ...routes });
}

/** 按 URL 分派的 fetch mock；函数路由会收到完整 URL 字符串。 */
export function mockFetch(routes: Record<string, unknown | ((url: string) => Response)>) {
  const all = { ...DEFAULT_ROUTES, ...routes };
  const spy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    for (const [pattern, value] of Object.entries(all)) {
      if (url.includes(pattern)) {
        if (typeof value === "function") return (value as (url: string) => Response)(url);
        return jsonResponse(value);
      }
    }
    throw new Error(`未 mock 的请求: ${init?.method ?? "GET"} ${url}`);
  });
  vi.stubGlobal("fetch", spy);
  return spy;
}

export function makeCredential(overrides: Record<string, unknown> = {}) {
  return {
    id: "cred_1",
    provider: "trae",
    nickname: "主账号",
    enabled: 1,
    disabled: 0,
    disabled_reason: null,
    pinned: 0,
    health: 62,
    cooling_until: null,
    cooling_kind: null,
    err_count: 0,
    quota_remaining: 62,
    quota_total: 100,
    quota_cycle_end: null,
    quota_expiring_credits: null,
    quota_expiring_credits_secondary: null,
    quota_expiry_ladder: null,
    quota_packages: null,
    web_cookie_state: null,
    login_secret: null,
    model_cooldowns: [],
    quota_probed_at: 1_700_000_000,
    token_expires_at: 0,
    token_issued_at: 0,
    growth_last_run_at: null,
    growth_last_result: null,
    created_at: 1_700_000_000,
    added_by: "root",
    limits: null,
    tags: [],
    routing_weight: null,
    ...overrides,
  };
}

export async function settle() {
  await waitFor(() => {
    expect(screen.queryByText("载入中…")).not.toBeInTheDocument();
  });
}

/**
 * 展开凭证页所有渠道分组。
 *
 * 分组默认折叠（见 CredentialsPage），而绝大多数用例关心的是行内内容。
 * 先 settle 再调用本函数（此时列表已渲染，分组按钮同步存在）；空池没有分组，
 * 返回 0 个不报错。
 */
export async function expandCredentialGroups() {
  const toggles = screen.queryAllByTestId(/^group-toggle-/);
  for (const toggle of toggles) {
    if (toggle.getAttribute("aria-expanded") === "false") {
      await userEvent.click(toggle);
    }
  }
}

export { userEvent };

/** `EventSource` 替身：测试里手动触发 `message` / `error`，并记录 close 调用。
 *
 * jsdom 没有 EventSource，SSE 相关用例需要它。`instances` 让用例断言「打开
 * 开关才建连、关闭即 close、换过滤重建」。
 */
export class MockEventSource {
  static CLOSED = 2;
  static instances: MockEventSource[] = [];

  readonly url: string;
  readyState = 0;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closed = false;

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }

  /** 推一条事件（等价于服务端发一帧 `data: {...}`）。 */
  emit(row: unknown) {
    this.onmessage?.({ data: JSON.stringify(row) } as MessageEvent<string>);
  }

  /** 推一帧坏数据（半截 JSON），验证页面丢弃而不崩。 */
  emitRaw(data: string) {
    this.onmessage?.({ data } as MessageEvent<string>);
  }

  fail(readyState = 1) {
    this.readyState = readyState;
    this.onerror?.(new Event("error"));
  }

  close() {
    this.closed = true;
    this.readyState = MockEventSource.CLOSED;
  }

  static reset() {
    MockEventSource.instances = [];
    vi.unstubAllGlobals();
    vi.stubGlobal("EventSource", MockEventSource);
  }

  static last() {
    return MockEventSource.instances[MockEventSource.instances.length - 1];
  }
}
