import { afterEach, describe, expect, it, vi } from "vitest";
import { inviteUrlFor, openInviteLink } from "../inviteLinks";

/**
 * 渠道邀请链接映射。
 *
 * 两条分支都必须可判：有链接 → 打开对应 URL；无链接 → 返回 null 且**不**调
 * `window.open`（否则会留下一个空白标签页）。非法值同理按「无链接」处理。
 */
describe("inviteUrlFor", () => {
  it("有链接：按渠道取值", () => {
    expect(inviteUrlFor("codebuddy", { VITE_INVITE_CODEBUDDY: "https://cb.example/i/1" }))
      .toBe("https://cb.example/i/1");
    expect(inviteUrlFor("trae", { VITE_INVITE_TRAE: "https://trae.example/i/2" }))
      .toBe("https://trae.example/i/2");
  });

  it("无链接：未注入 / 未登记渠道一律 null", () => {
    expect(inviteUrlFor("codebuddy", {})).toBeNull();
    expect(inviteUrlFor("codebuddy", { VITE_INVITE_CODEBUDDY: "" })).toBeNull();
    // 通用上游实例不在清单里：即使环境变量同名也不跳
    expect(inviteUrlFor("custom_upstream", { VITE_INVITE_CUSTOM_UPSTREAM: "https://x" }))
      .toBeNull();
  });

  it("非 http(s) 的值当没有（不把脚本协议交给 window.open）", () => {
    expect(inviteUrlFor("qoder", { VITE_INVITE_QODER: "javascript:alert(1)" })).toBeNull();
  });
});

describe("openInviteLink", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("有链接：新标签页打开并返回该 URL", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    expect(openInviteLink("codearts", { VITE_INVITE_CODEARTS: "https://ca.example/i/3" }))
      .toBe("https://ca.example/i/3");
    expect(open).toHaveBeenCalledWith("https://ca.example/i/3", "_blank", "noopener,noreferrer");
  });

  it("无链接：不调用 window.open（不留空白页、不报错）", () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    expect(openInviteLink("codearts", {})).toBeNull();
    expect(open).not.toHaveBeenCalled();
  });
});
