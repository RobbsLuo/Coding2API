import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { api } from "../../api/client";
import { makeCredential } from "../../test-utils";
import {
  CredentialSanitizeDialog,
  parseSanitizeSelect,
  sanitizeSelectValue,
} from "../CredentialSanitizeDialog";

const credential = makeCredential({ id: "cred_cb", provider: "codebuddy", nickname: "CB" });

function setup(overrides: Partial<Parameters<typeof CredentialSanitizeDialog>[0]> = {}) {
  const onSaved = vi.fn();
  const onError = vi.fn();
  render(
    <CredentialSanitizeDialog
      credential={credential as never}
      onClose={vi.fn()}
      onSaved={onSaved}
      onError={onError}
      {...overrides}
    />,
  );
  return { onSaved, onError };
}

describe("sanitize 三态值转换", () => {
  it("select 字符串 ↔ 三态值", () => {
    expect(parseSanitizeSelect("on")).toBe(true);
    expect(parseSanitizeSelect("off")).toBe(false);
    expect(parseSanitizeSelect("follow")).toBeNull();
    expect(parseSanitizeSelect("junk")).toBeNull();
    expect(sanitizeSelectValue(true)).toBe("on");
    expect(sanitizeSelectValue(false)).toBe("off");
    expect(sanitizeSelectValue(null)).toBe("follow");
    expect(sanitizeSelectValue(undefined)).toBe("follow");
  });
});

describe("CredentialSanitizeDialog", () => {
  it("回填当前覆盖值；缺省 / null 视为跟随全局", () => {
    setup({ credential: makeCredential({ sanitize_markers: false }) as never });
    expect(screen.getByTestId("credential-sanitize-input")).toHaveValue("off");
  });

  it("缺省回填跟随全局", () => {
    setup();
    expect(screen.getByTestId("credential-sanitize-input")).toHaveValue("follow");
  });

  it("提交「开」并回调成功文案", async () => {
    const saved = vi.spyOn(api, "setCredentialSanitize").mockResolvedValue({
      ok: true, sanitize_markers: true,
    });
    const { onSaved } = setup();

    await userEvent.selectOptions(screen.getByTestId("credential-sanitize-input"), "on");
    await userEvent.click(screen.getByTestId("credential-sanitize-save"));

    await waitFor(() => expect(saved).toHaveBeenCalledWith("cred_cb", true));
    expect(onSaved).toHaveBeenCalledWith(expect.stringContaining("开"));
  });

  it("提交「关」传 false（显式关闭，区别于未设置）", async () => {
    const saved = vi.spyOn(api, "setCredentialSanitize").mockResolvedValue({
      ok: true, sanitize_markers: false,
    });
    const { onSaved } = setup();

    await userEvent.selectOptions(screen.getByTestId("credential-sanitize-input"), "off");
    await userEvent.click(screen.getByTestId("credential-sanitize-save"));

    await waitFor(() => expect(saved).toHaveBeenCalledWith("cred_cb", false));
    expect(onSaved).toHaveBeenCalledWith(expect.stringContaining("关"));
  });

  it("提交「跟随全局」传 null（清除覆盖）", async () => {
    const saved = vi.spyOn(api, "setCredentialSanitize").mockResolvedValue({
      ok: true, sanitize_markers: null,
    });
    const { onSaved } = setup({
      credential: makeCredential({ id: "cred_cb", sanitize_markers: true }) as never,
    });

    await userEvent.selectOptions(screen.getByTestId("credential-sanitize-input"), "follow");
    await userEvent.click(screen.getByTestId("credential-sanitize-save"));

    await waitFor(() => expect(saved).toHaveBeenCalledWith("cred_cb", null));
    expect(onSaved).toHaveBeenCalledWith(expect.stringContaining("跟随全局"));
  });

  it("后端报错走 onError，不误报成功", async () => {
    vi.spyOn(api, "setCredentialSanitize").mockRejectedValue(new Error("boom"));
    const { onSaved, onError } = setup();

    await userEvent.click(screen.getByTestId("credential-sanitize-save"));

    await waitFor(() => expect(onError).toHaveBeenCalledWith("boom"));
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("非 Error 异常走兜底文案", async () => {
    vi.spyOn(api, "setCredentialSanitize").mockRejectedValue("boom");
    const { onError } = setup();

    await userEvent.click(screen.getByTestId("credential-sanitize-save"));

    await waitFor(() => expect(onError).toHaveBeenCalledWith(
      expect.stringContaining("保存失败"),
    ));
  });
});
