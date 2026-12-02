import { afterEach, describe, expect, it, vi } from "vitest";
import { listApiKeys } from "../apiKeys";
import { setUnauthorizedHandler } from "../unauthorized";

function stubResponse(status: number, body: unknown) {
  const spy = vi.fn(async () =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    }));
  vi.stubGlobal("fetch", spy);
  return spy;
}

/** 读一次 fetch 调用带的请求头（COD-43：提示文案随界面语言）。 */
function seenHeaders(spy: ReturnType<typeof stubResponse>): Record<string, string> {
  return (spy.mock.calls[0] as unknown as [string, RequestInit])[1]
    .headers as Record<string, string>;
}

afterEach(() => {
  vi.unstubAllGlobals();
  setUnauthorizedHandler(null);
});

describe("API Key 请求（requestApiKeyJson）", () => {
  it("401 走统一会话过期出口，同时仍抛出 ApiError", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    stubResponse(401, { error: { code: "unauthorized", message: "登录已过期" } });

    await expect(listApiKeys()).rejects.toMatchObject({
      name: "ApiError",
      status: 401,
      code: "unauthorized",
      message: "登录已过期",
    });
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it("请求带 Accept-Language：英文界面下发 en-US（COD-43）", async () => {
    const spy = stubResponse(200, { api_keys: [] });
    localStorage.setItem("coding2api.lang", "en");
    await listApiKeys();
    expect(seenHeaders(spy)["Accept-Language"]).toBe("en-US");
    localStorage.removeItem("coding2api.lang");
  });

  it("非 401 错误不触发会话过期", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    stubResponse(403, { error: { code: "forbidden", message: "无权访问" } });

    await expect(listApiKeys()).rejects.toMatchObject({ status: 403, code: "forbidden" });
    expect(handler).not.toHaveBeenCalled();
  });
});