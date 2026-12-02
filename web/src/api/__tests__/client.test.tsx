import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setTrLang } from "@/i18n";
import { api, ApiError, BATCH_TIMEOUT_MS, REQUEST_TIMEOUT_MS } from "../client";
import { setUnauthorizedHandler } from "../unauthorized";

const CJK = /[\u4e00-\u9fff]/;

describe("api client", () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  afterEach(() => {
    setTrLang("zh");
  });

  it("解析错误响应为 ApiError 并保留 code", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ error: { code: "no_healthy_credential", message: "全挂了" } }), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );
    await expect(api.credentials()).rejects.toMatchObject({
      name: "ApiError",
      status: 503,
      code: "no_healthy_credential",
      message: "全挂了",
    });
  });

  it("错误响应缺少 error 字段时回退到 statusText", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("", { status: 502 })));
    const error = await api.credentials().catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).code).toBe("unknown");
  });

  it("英文模式下客户端兜底文案不含中文（COD-43）", async () => {
    setTrLang("en");
    // 2xx 非 JSON（反代 HTML 错误页）
    vi.stubGlobal("fetch", vi.fn(async () => new Response("<html>502</html>", { status: 200 })));
    const invalid = await api.credentials().catch((caught: unknown) => caught);
    expect((invalid as ApiError).code).toBe("invalid_response");
    expect(CJK.test((invalid as ApiError).message)).toBe(false);

    // 下载备份失败
    vi.stubGlobal("fetch", vi.fn(async () => new Response("", { status: 500 })));
    const download = await api.downloadBackup("x.bak").catch((caught: unknown) => caught);
    expect((download as ApiError).code).toBe("download_failed");
    expect(CJK.test((download as ApiError).message)).toBe(false);

    // 导出失败（账单 / 凭证 / 明细三处同一兜底）
    const exported = await api.billingExport("2026-01", "csv").catch((caught: unknown) => caught);
    expect(CJK.test((exported as ApiError).message)).toBe(false);

    // 单条凭证导出、备份恢复：同样的非 JSON 兜底（此前漏测）
    const credentialExport = await api.exportCredential("c1").catch((caught: unknown) => caught);
    expect(CJK.test((credentialExport as ApiError).message)).toBe(false);
    const restored = await api.restoreBackup(new Blob(["x"]), "b.bak")
      .catch((caught: unknown) => caught);
    expect(CJK.test((restored as ApiError).message)).toBe(false);

    // 时间线（独立 request 实现）2xx 非 JSON
    vi.stubGlobal("fetch", vi.fn(async () => new Response("<html>x</html>", { status: 200 })));
    const { fetchCredentialTimeline } = await import("../credentialTimeline");
    const timeline = await fetchCredentialTimeline("c1").catch((caught: unknown) => caught);
    expect((timeline as ApiError).code).toBe("invalid_response");
    expect(CJK.test((timeline as ApiError).message)).toBe(false);
  });

  it("空响应体返回 null 而不抛解析错误", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 200 })));
    await expect(api.session()).resolves.toBeNull();
  });

  it("query 构造：跳过空值，保留数字", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
    await api.statsOverview("alice", 123);
    expect(calls[0]).toBe("/api/stats/overview?username=alice&since=123");
  });

  it("query 构造：无参数时不留问号", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        calls.push(String(input));
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
    await api.statsOverview();
    expect(calls[0]).toBe("/api/stats/overview");
  });

  it("写操作使用正确的 HTTP 方法与 JSON 头", async () => {
    const spy = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal("fetch", spy);

    await api.toggleCredential("c1", false);
    expect(spy).toHaveBeenCalledWith(
      "/api/credentials/c1/toggle",
      expect.objectContaining({ method: "POST" }),
    );

    await api.deleteCredential("c1");
    expect(spy).toHaveBeenCalledWith("/api/credentials/c1", expect.objectContaining({ method: "DELETE" }));

    await api.pinCredential(null);
    expect(spy).toHaveBeenCalledWith(
      "/api/credentials/pin",
      expect.objectContaining({ method: "POST", body: JSON.stringify({ credential_id: null }) }),
    );

    await api.importCredential("codebuddy", { token: "t" }, "昵称");
    expect(spy).toHaveBeenCalledWith(
      "/api/credentials",
      expect.objectContaining({ method: "POST" }),
    );

    await api.upstreamStart("codebuddy");
    await api.upstreamPoll("codebuddy", "s");
    await api.upstreamCancel("codebuddy", "s");
    await api.probeCredential("c1");
    await api.checkinCredential("c1");
    await api.createApiKey({ name: "n", provider_binding: "trae", allowed_ips: "10.0.0.0/8" });
    await api.deleteApiKey("k1");
    await api.statsByProvider("alice", 5);
    await api.logout();
  });

  it("上游状态快照：GET /api/upstream-status，无查询参数", async () => {
    const spy = vi.fn(async () => new Response(JSON.stringify({ sources: [] }), { status: 200 }));
    vi.stubGlobal("fetch", spy);

    await api.upstreamStatus();

    expect(spy).toHaveBeenCalledWith(
      "/api/upstream-status",
      expect.objectContaining({ credentials: "same-origin" }),
    );
  });

  it("错误体不是 JSON（反代 HTML 页）时仍保留真实 HTTP 状态", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("<html>502 Bad Gateway</html>", {
        status: 502,
        statusText: "Bad Gateway",
      })),
    );
    const error = await api.credentials().catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(502);
    expect((error as ApiError).code).toBe("unknown");
    // 兜底文案不能是空串：至少给 statusText，页面才不会弹一个空白提示
    expect((error as ApiError).message).toBe("Bad Gateway");
  });

  it("2xx 但不是 JSON 时抛错，不能把故障伪装成空数据", async () => {
    // 反代 try_files 回落 SPA、网关截断都会返回 200 + HTML。若当成 `null`
    // 成功返回，凭证页会显示「还没有凭证」、session 会判未登录——「请求挂了」
    // 重新变成「没有数据」，正是本次要消灭的故障形态。
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("<html>index</html>", { status: 200 })),
    );
    const error = await api.credentials().catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).code).toBe("invalid_response");
    expect((error as ApiError).status).toBe(200);
  });

  it("合法的 null 响应体照常返回，不被误判成非 JSON", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("null", { status: 200 })),
    );
    await expect(api.credentials()).resolves.toBeNull();
  });

  it("请求超时归一为 ApiError(timeout)，不把页面挂在 loading", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        })),
    );
    // 先挂上断言再推进定时器：否则 rejection 先发生、处理器后挂上，
    // vitest 会把这次「超时」记成未处理拒绝（假报错）。
    const assertion = expect(api.credentials()).rejects.toMatchObject({
      name: "ApiError",
      status: 0,
      code: "timeout",
    });
    await vi.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS);
    await assertion;
    vi.useRealTimers();
  });

  it("批量端点放宽超时：30s 不砍断，10 分钟才报超时", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        })),
    );
    let settled = false;
    const pending = api.batchCredentials("probe", ["a", "b"]).catch((error: unknown) => {
      settled = true;
      throw error;
    });
    const assertion = expect(pending).rejects.toMatchObject({
      name: "ApiError",
      status: 0,
      code: "timeout",
      message: `请求超时（${BATCH_TIMEOUT_MS / 1000} 秒）`,
    });

    // 普通端点的 30s 到点后批量仍在等后端逐条出网
    await vi.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS + 1000);
    expect(settled).toBe(false);

    await vi.advanceTimersByTimeAsync(BATCH_TIMEOUT_MS);
    await assertion;
    vi.useRealTimers();
  });

  it("英文模式下超时提示同样不含中文（COD-43）", async () => {
    setTrLang("en");
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        })),
    );
    const settled = api.credentials().then(
      () => null,
      (caught: unknown) => caught as ApiError,
    );
    await vi.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS);
    const error = await settled as ApiError;
    expect(error.code).toBe("timeout");
    expect(error.message).toBe(`Request timed out (${REQUEST_TIMEOUT_MS / 1000}s)`);
    vi.useRealTimers();
  });

  it("调用方主动取消时原样上抛 AbortError（不被误判为超时）", async () => {    const controller = new AbortController();
    vi.stubGlobal(
      "fetch",
      vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        })),
    );
    const pending = api.playgroundModels(controller.signal);
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });

  it("受保护端点 401 触发会话过期处理器", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ error: { code: "unauthorized" } }), { status: 401 }),
      ),
    );

    await expect(api.users()).rejects.toMatchObject({ status: 401 });
    expect(handler).toHaveBeenCalledTimes(1);
    setUnauthorizedHandler(null);
  });

  it("登录/会话端点的 401 不触发会话过期（密码错不该踢人）", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ error: { code: "unauthorized" } }), { status: 401 }),
      ),
    );

    await expect(api.login("root", "wrong")).rejects.toMatchObject({ status: 401 });
    await expect(api.session()).rejects.toMatchObject({ status: 401 });
    expect(handler).not.toHaveBeenCalled();
    setUnauthorizedHandler(null);
  });
  it("请求统一带 Accept-Language：随界面语言切换（COD-43）", async () => {
    const seen: Array<Record<string, string>> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        seen.push((init?.headers ?? {}) as Record<string, string>);
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
    localStorage.setItem("coding2api.lang", "en");
    await api.session();
    expect(seen[0]["Accept-Language"]).toBe("en-US");
    localStorage.setItem("coding2api.lang", "zh");
    await api.session();
    expect(seen[1]["Accept-Language"]).toBe("zh-CN");
    localStorage.removeItem("coding2api.lang");
  });

});
