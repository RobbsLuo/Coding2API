import { afterEach, describe, expect, it, vi } from "vitest";
import { saveCredentialLimits } from "../credentials";
import { setUnauthorizedHandler } from "../unauthorized";

const input = {
  keep_credits: null,
  daily_tokens: null,
  daily_credits: null,
  per_model_tokens: {},
  allowed_models: "",
  blocked_models: "",
  expected_updated_at: 0,
};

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

describe("saveCredentialLimits", () => {
  it("请求带 Accept-Language：英文界面下发 en-US（COD-43）", async () => {
    const spy = stubResponse(200, { limits: null, allowed_models: "", blocked_models: "", updated_at: 1 });
    localStorage.setItem("coding2api.lang", "en");
    await saveCredentialLimits("cred_1", input);
    expect(seenHeaders(spy)["Accept-Language"]).toBe("en-US");
    localStorage.removeItem("coding2api.lang");
  });

  it("200 按后端真实响应建模，kind 由前端显式补上", async () => {
    stubResponse(200, {
      limits: { keep_credits: 10, daily_tokens: 1000, daily_credits: null,
                per_model_tokens: {}, updated_at: 3, updated_by: "root" },
      allowed_models: "glm-*",
      blocked_models: "glm-5.3",
      updated_at: 7,
    });

    const result = await saveCredentialLimits("cred_1", input);
    expect(result).toEqual({
      kind: "ok",
      limits: { keep_credits: 10, daily_tokens: 1000, daily_credits: null,
                per_model_tokens: {}, updated_at: 3, updated_by: "root" },
      allowed_models: "glm-*",
      blocked_models: "glm-5.3",
      updated_at: 7,
    });
  });

  it("老后端 / 测试替身缺字段时按默认值补齐", async () => {
    stubResponse(200, {});

    await expect(saveCredentialLimits("cred_1", input)).resolves.toEqual({
      kind: "ok",
      limits: null,
      allowed_models: "",
      blocked_models: "",
      updated_at: 0,
    });
  });

  it("401 走统一会话过期出口，同时仍抛出 ApiError", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    stubResponse(401, { error: { code: "unauthorized", message: "登录已过期" } });

    await expect(saveCredentialLimits("cred_1", input)).rejects.toMatchObject({
      name: "ApiError",
      status: 401,
      code: "unauthorized",
    });
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it("409 冲突不走会话过期出口，返回当前快照", async () => {
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    const current = { id: "cred_1", updated_at: 9, allowed_models: "",
                      blocked_models: "", limits: null };
    stubResponse(409, { error: { code: "credential_conflict" }, current });

    await expect(saveCredentialLimits("cred_1", input)).resolves.toEqual({
      kind: "conflict",
      current,
    });
    expect(handler).not.toHaveBeenCalled();
  });
});