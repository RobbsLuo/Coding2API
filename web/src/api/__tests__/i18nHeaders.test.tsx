import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchLogs } from "../logs";
import { useStatsErrors } from "../statsErrors";
import { useCompressionFeed } from "../../pages/stats/compression";

/**
 * 直连 `fetch` 的请求（不走 `client.ts` 的 `request`）也必须带
 * `Accept-Language`：后端按它选提示文案，漏一处英文界面就会弹中文（COD-43）。
 */
function headerOf(spy: ReturnType<typeof vi.fn>, index = 0): Record<string, string> {
  const init = spy.mock.calls[index][1] as RequestInit | undefined;
  return (init?.headers ?? {}) as Record<string, string>;
}

function stubJson(body: unknown) {
  const spy = vi.fn(async () =>
    new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }));
  vi.stubGlobal("fetch", spy);
  return spy;
}

function renderHookWithClient<T>(hook: () => T) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(hook, { wrapper });
}

afterEach(() => {
  localStorage.removeItem("coding2api.lang");
  vi.unstubAllGlobals();
});

describe("直连 fetch 的请求同样带 Accept-Language（COD-43）", () => {
  it("日志兜底请求：英文界面下发 en-US", async () => {
    const spy = stubJson({ lines: [], capacity: 500, limit: 100 });
    localStorage.setItem("coding2api.lang", "en");
    await fetchLogs(100);
    expect(headerOf(spy)["Accept-Language"]).toBe("en-US");
  });

  it("失败归因请求：中文界面（缺省）下发 zh-CN", async () => {
    const spy = stubJson({ rows: [] });
    localStorage.setItem("coding2api.lang", "zh");
    const { result } = renderHookWithClient(() => useStatsErrors(undefined, 1, 2, 10));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(headerOf(spy)["Accept-Language"]).toBe("zh-CN");
  });

  it("压缩收益请求：英文界面下发 en-US", async () => {
    const spy = stubJson({ stats: { triggers: 0, unchanged: 0 } });
    localStorage.setItem("coding2api.lang", "en");
    const { result } = renderHookWithClient(() =>
      useCompressionFeed({ stats: undefined, isOperator: true, since: 1, until: 2 }));
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(headerOf(spy)["Accept-Language"]).toBe("en-US");
  });
});
