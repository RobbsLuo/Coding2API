import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchCredentialTimeline } from "../credentialTimeline";
import { setUnauthorizedHandler } from "../unauthorized";

const page = { events: [], limit: 20, has_more: false };

function stubResponse(status: number, body: string, contentType = "application/json") {
  const spy = vi.fn(async () =>
    new Response(body, { status, headers: { "Content-Type": contentType } }));
  vi.stubGlobal("fetch", spy);
  return spy;
}

afterEach(() => {
  vi.unstubAllGlobals();
  setUnauthorizedHandler(null);
});

describe("fetchCredentialTimeline", () => {
  it("请求带 Accept-Language：英文界面下发 en-US（COD-43）", async () => {
    const spy = stubResponse(200, JSON.stringify(page));
    localStorage.setItem("coding2api.lang", "en");
    await fetchCredentialTimeline("cred_1");
    const init = spy.mock.calls[0] as unknown as [string, RequestInit];
    expect((init[1].headers as Record<string, string>)["Accept-Language"]).toBe("en-US");
    localStorage.removeItem("coding2api.lang");
  });

  it("正常响应解析为时间线分页", async () => {
    stubResponse(200, JSON.stringify(page));
    await expect(fetchCredentialTimeline("cred_1")).resolves.toEqual(page);
  });

  it("401 走统一会话过期出口，同时仍抛出 ApiError", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    stubResponse(401, JSON.stringify({ error: { code: "unauthorized", message: "登录已过期" } }));

    await expect(fetchCredentialTimeline("cred_1")).rejects.toMatchObject({
      name: "ApiError",
      status: 401,
      code: "unauthorized",
    });
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it("非 JSON 错误页给出 HTTP 状态文案，不抛 SyntaxError", async () => {
    stubResponse(502, "<html>Bad Gateway</html>", "text/html");

    const error = await fetchCredentialTimeline("cred_1").catch((caught: unknown) => caught);
    expect(error).not.toBeInstanceOf(SyntaxError);
    expect(error).toMatchObject({ name: "ApiError", status: 502, message: "HTTP 502" });
  });

  it("2xx 但不是 JSON 时抛 invalid_response，不把故障当空时间线", async () => {
    stubResponse(200, "<html>index</html>", "text/html");

    await expect(fetchCredentialTimeline("cred_1")).rejects.toMatchObject({
      name: "ApiError",
      status: 200,
      code: "invalid_response",
    });
  });
});