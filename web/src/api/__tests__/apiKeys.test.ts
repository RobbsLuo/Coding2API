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

  it("非 401 错误不触发会话过期", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    stubResponse(403, { error: { code: "forbidden", message: "无权访问" } });

    await expect(listApiKeys()).rejects.toMatchObject({ status: 403, code: "forbidden" });
    expect(handler).not.toHaveBeenCalled();
  });
});