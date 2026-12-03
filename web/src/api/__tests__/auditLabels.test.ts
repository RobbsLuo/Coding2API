import { afterEach, describe, expect, it } from "vitest";
import { setTrLang } from "@/i18n";
import { auditActionLabel } from "@/api/display";

/** 审计动作名：后端 `labels` 是中文，英文界面必须按动作码在前端译。 */
describe("auditActionLabel", () => {
  afterEach(() => setTrLang("zh"));

  it("中文态与后端标签同措辞", () => {
    setTrLang("zh");
    expect(auditActionLabel("login.success", "登录成功")).toBe("登录成功");
    expect(auditActionLabel("credential.limits", "设置限额")).toBe("设置限额");
  });

  it("英文态按动作码出英文，不吃后端中文标签", () => {
    setTrLang("en");
    expect(auditActionLabel("login.success", "登录成功")).toBe("Signed in");
    expect(auditActionLabel("credential.limits", "设置限额")).toBe("Limits set");
  });

  it("码表里没有的新动作回落到后端标签，再回落到动作码", () => {
    setTrLang("en");
    expect(auditActionLabel("future.action", "未来动作")).toBe("未来动作");
    expect(auditActionLabel("future.action")).toBe("future.action");
  });
});
