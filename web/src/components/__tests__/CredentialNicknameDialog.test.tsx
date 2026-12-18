import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { api } from "../../api/client";
import { makeCredential } from "../../test-utils";
import {
  CredentialNicknameDialog,
  MAX_NICKNAME_LENGTH,
  validateNickname,
} from "../CredentialNicknameDialog";

const credential = makeCredential({ id: "cred_n", nickname: "旧名字" });

function setup(overrides: Partial<Parameters<typeof CredentialNicknameDialog>[0]> = {}) {
  const onSaved = vi.fn();
  const onError = vi.fn();
  render(
    <CredentialNicknameDialog
      credential={credential as never}
      onClose={vi.fn()}
      onSaved={onSaved}
      onError={onError}
      {...overrides}
    />,
  );
  return { onSaved, onError };
}

describe("validateNickname", () => {
  it("合法输入通过（含空串与上限长度）", () => {
    expect(validateNickname("")).toBeNull();
    expect(validateNickname("  主账号  ")).toBeNull();
    expect(validateNickname("x".repeat(MAX_NICKNAME_LENGTH))).toBeNull();
  });

  it("超长与控制字符被拦下", () => {
    expect(validateNickname("x".repeat(MAX_NICKNAME_LENGTH + 1))).toContain(
      `最长 ${MAX_NICKNAME_LENGTH} 个字符`,
    );
    expect(validateNickname("a\nb")).toContain("控制字符");
    expect(validateNickname("a\tb")).toContain("控制字符");
  });
});

describe("CredentialNicknameDialog", () => {
  it("预填当前备注名称，保存时调 API 并回调成功文案", async () => {
    const saved = vi.spyOn(api, "setCredentialNickname").mockResolvedValue({ nickname: "新名字" });
    const { onSaved } = setup();

    expect(screen.getByTestId("credential-nickname-input")).toHaveValue("旧名字");
    await userEvent.clear(screen.getByTestId("credential-nickname-input"));
    await userEvent.type(screen.getByTestId("credential-nickname-input"), "  新名字  ");
    await userEvent.click(screen.getByTestId("credential-nickname-save"));

    await waitFor(() => expect(saved).toHaveBeenCalledWith("cred_n", "新名字"));
    expect(onSaved).toHaveBeenCalledWith(expect.stringContaining("新名字"));
  });

  it("留空提交 = 清空备注名称", async () => {
    const saved = vi.spyOn(api, "setCredentialNickname").mockResolvedValue({ nickname: "" });
    const { onSaved } = setup();

    await userEvent.clear(screen.getByTestId("credential-nickname-input"));
    await userEvent.click(screen.getByTestId("credential-nickname-save"));

    await waitFor(() => expect(saved).toHaveBeenCalledWith("cred_n", ""));
    expect(onSaved).toHaveBeenCalledWith(expect.stringContaining("清空"));
  });

  it("非法输入本地拦截，不打后端", async () => {
    const saved = vi.spyOn(api, "setCredentialNickname");
    setup();

    await userEvent.clear(screen.getByTestId("credential-nickname-input"));
    await userEvent.type(screen.getByTestId("credential-nickname-input"), "x".repeat(MAX_NICKNAME_LENGTH + 1));
    await userEvent.click(screen.getByTestId("credential-nickname-save"));

    expect(screen.getByTestId("credential-nickname-error")).toHaveTextContent(
      `最长 ${MAX_NICKNAME_LENGTH} 个字符`,
    );
    expect(saved).not.toHaveBeenCalled();
  });

  it("后端报错走 onError，不误报成功", async () => {
    vi.spyOn(api, "setCredentialNickname").mockRejectedValue(new Error("boom"));
    const { onSaved, onError } = setup();

    await userEvent.clear(screen.getByTestId("credential-nickname-input"));
    await userEvent.type(screen.getByTestId("credential-nickname-input"), "新名字");
    await userEvent.click(screen.getByTestId("credential-nickname-save"));

    await waitFor(() => expect(onError).toHaveBeenCalledWith("boom"));
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("保存中禁用按钮与关闭入口", async () => {
    let resolve!: (value: { nickname: string }) => void;
    vi.spyOn(api, "setCredentialNickname").mockReturnValue(
      new Promise<{ nickname: string }>((done) => { resolve = done; }),
    );
    const onClose = vi.fn();
    setup({ onClose });

    await userEvent.click(screen.getByTestId("credential-nickname-save"));

    expect(screen.getByTestId("credential-nickname-save")).toBeDisabled();
    expect(screen.getByTestId("credential-nickname-close")).toBeDisabled();
    expect(screen.getByText("保存中…")).toBeInTheDocument();

    resolve({ nickname: "旧名字" });
    await waitFor(() =>
      expect(screen.getByTestId("credential-nickname-save")).not.toBeDisabled(),
    );
  });

  it("备注名称为空时标题下回落到 ID 前缀", () => {
    setup({ credential: makeCredential({ id: "cred_abcdefghijk", nickname: "" }) as never });
    expect(screen.getByText("cred_abcdefg")).toBeInTheDocument();
  });
});
