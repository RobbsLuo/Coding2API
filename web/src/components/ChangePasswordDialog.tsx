import { useState } from "react";
import { KeyRound, TriangleAlert } from "lucide-react";
import { api, ApiError } from "../api/client";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { Button, Field, Input, Notice } from "../ui";
import { MIN_PASSWORD_LENGTH } from "../lib/constants";
import { tr } from "../i18n";

/**
 * 修改密码对话框。
 *
 * `required` 为 true 时用于「首登/被重置后强制改密」：不能取消、不能关遮罩，
 * 因为此时除改密外的端点全被后端 403 挡住，关掉也没有可用界面。
 *
 * 成功后后端会 bump session_epoch 并换发 Cookie，本组件直接刷新页面
 * 让 App 重新取会话，避免手上还攥着旧 epoch 的查询缓存。
 */
export function ChangePasswordDialog({
  required = false,
  onDone,
  onCancel,
}: {
  required?: boolean;
  onDone?: () => void;
  onCancel?: () => void;
}) {
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  // 强制改密时不可取消：不传 onDismiss，Esc 也不关闭。
  const dialogRef = useDialogFocus<HTMLFormElement>(required ? undefined : onCancel);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    if (newPassword.length < MIN_PASSWORD_LENGTH) {
      setError(tr("新密码至少 {0} 位", [MIN_PASSWORD_LENGTH]));
      return;
    }
    if (newPassword !== confirmPassword) {
      setError(tr("两次输入的新密码不一致"));
      return;
    }
    setPending(true);
    try {
      await api.changePassword(currentPassword, newPassword);
      if (onDone) {
        onDone();
      } else {
        window.location.href = "/";
      }
    } catch (caught) {
      const message = caught instanceof ApiError ? caught.message : "";
      setError(message === "current password is incorrect" ? tr("当前密码不正确") : tr("修改失败，请稍后重试"));
      setPending(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm">
      <form
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={tr("修改密码")}
        data-testid="change-password-dialog"
        onSubmit={submit}
        className="w-full max-w-sm animate-in rounded-xl border border-border bg-card p-5 shadow-xl fade-in-0 zoom-in-95"
      >
        <div className="mb-4 flex items-center gap-2">
          <KeyRound className="size-4 text-muted-foreground" />
          <h2 className="text-sm font-semibold">{required ? tr("请先修改密码") : tr("修改密码")}</h2>
        </div>
        {required && (
          <div className="mb-4">
            <Notice tone="warn">{tr("账号使用的是初始/重置密码，必须先设置新密码才能继续使用管理台。")}</Notice>
          </div>
        )}
        <div className="space-y-3">
          <Field label={tr("当前密码")} htmlFor="password-current-input">
            <Input
              id="password-current-input"
              type="password"
              value={currentPassword}
              autoComplete="current-password"
              data-testid="password-current"
              onChange={(event) => setCurrentPassword(event.target.value)}
            />
          </Field>
          <Field label={tr("新密码（至少 {0} 位）", [MIN_PASSWORD_LENGTH])} htmlFor="password-new-input">
            <Input
              id="password-new-input"
              type="password"
              value={newPassword}
              autoComplete="new-password"
              data-testid="password-new"
              onChange={(event) => setNewPassword(event.target.value)}
            />
          </Field>
          <Field label={tr("确认新密码")} htmlFor="password-confirm-input">
            <Input
              id="password-confirm-input"
              type="password"
              value={confirmPassword}
              autoComplete="new-password"
              data-testid="password-confirm"
              onChange={(event) => setConfirmPassword(event.target.value)}
            />
          </Field>
          {error && (
            <div data-testid="password-error">
              <Notice tone="danger">
                <span className="inline-flex items-center gap-1.5">
                  <TriangleAlert className="size-3.5" />
                  {error}
                </span>
              </Notice>
            </div>
          )}
        </div>
        <div className="mt-5 flex justify-end gap-2">
          {!required && (
            <Button type="button" variant="ghost" onClick={onCancel} disabled={pending}>{tr("取消")}</Button>
          )}
          <Button type="submit" variant="primary" disabled={pending}>
            {pending ? tr("提交中…") : tr("确认修改")}
          </Button>
        </div>
      </form>
    </div>
  );
}
