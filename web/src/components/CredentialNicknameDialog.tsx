import { useState } from "react";
import { Pencil, X } from "lucide-react";
import { api } from "../api/client";
import type { Credential } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { Button, Field, Input, Notice } from "../ui";
import { tr } from "../i18n";

/** 与后端 `src/nickname.py` 的 MAX_NICKNAME_LENGTH 对齐（前端先拦一次，减少往返 400）。 */
export const MAX_NICKNAME_LENGTH = 64;

/** 控制字符（换行 / NUL / TAB / DEL 等）后端拒绝，前端同口径先拦。 */
const CONTROL_CHARS = /[\x00-\x1f\x7f]/;

/**
 * 校验备注名称；返回中文提示，null = 通过。
 *
 * 与后端同口径：去首尾空白后允许空串（= 清空），拒绝控制字符与超长输入。
 * 前端先做一遍是为了即时反馈——但**不**以它为准，后端仍会再校验一次。
 */
export function validateNickname(raw: string): string | null {
  const nickname = raw.trim();
  if (CONTROL_CHARS.test(nickname)) return tr("备注名称不能包含换行或控制字符");
  if (nickname.length > MAX_NICKNAME_LENGTH) {
    return tr("备注名称最长 {0} 个字符", [MAX_NICKNAME_LENGTH]);
  }
  return null;
}

/**
 * 凭证备注名称编辑对话框。
 *
 * 备注名称是列表展示名与搜索字段，不参与调度 / 鉴权；后端不推进编辑版本号，
 * 所以保存后刷新列表即可，不需要重新选号或刷新编辑页。
 */
export function CredentialNicknameDialog({
  credential,
  onClose,
  onSaved,
  onError,
}: {
  credential: Credential;
  onClose: () => void;
  onSaved: (message: string) => void;
  onError: (message: string) => void;
}) {
  const [raw, setRaw] = useState(credential.nickname ?? "");
  const [busy, setBusy] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const dialogRef = useDialogFocus<HTMLDivElement>(busy ? undefined : onClose);

  const submit = async () => {
    const message = validateNickname(raw);
    if (message) {
      setLocalError(message);
      return;
    }
    const nickname = raw.trim();
    setLocalError(null);
    setBusy(true);
    try {
      await api.setCredentialNickname(credential.id, nickname);
      onSaved(nickname ? tr("备注名称已保存（{0}）。", [nickname]) : tr("备注名称已清空。"));
    } catch (caught) {
      onError(caught instanceof Error ? caught.message : tr("备注名称保存失败"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm"
      onClick={() => !busy && onClose()}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={tr("修改备注名称")}
        data-testid="credential-nickname-dialog"
        onClick={(event) => event.stopPropagation()}
        className="max-h-[90vh] w-full max-w-md animate-in overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl fade-in-0 zoom-in-95"
      >
        <div className="mb-3 flex items-start justify-between gap-3">
          <div>
            <h2 className="flex items-center gap-1.5 text-sm font-semibold">
              <Pencil className="size-4" />{" "}{tr("修改备注名称")}</h2>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {credential.nickname || credential.id.slice(0, 12)}
            </p>
          </div>
          <Button
            size="icon"
            variant="ghost"
            aria-label={tr("关闭")}
            data-testid="credential-nickname-close"
            disabled={busy}
            onClick={onClose}
          >
            <X className="size-4" />
          </Button>
        </div>

        <Field
          label={tr("备注名称")}
          htmlFor="credential-nickname-input"
          hint={tr("列表显示名与搜索字段，最长 {0} 个字符；留空即清空。不影响调度。", [MAX_NICKNAME_LENGTH])}
        >
          <Input
            id="credential-nickname-input"
            value={raw}
            data-testid="credential-nickname-input"
            placeholder={tr("留空以清空备注名称")}
            onChange={(event) => {
              setRaw(event.target.value);
              setLocalError(null);
            }}
          />
        </Field>

        {localError && (
          <p className="mt-2 text-xs text-destructive" data-testid="credential-nickname-error">
            {localError}
          </p>
        )}

        <Notice tone="muted">{tr("备注名称只用于展示与搜索，不参与选号、不改变请求行为。")}</Notice>

        <div className="mt-4 flex justify-end gap-2">
          <Button variant="ghost" disabled={busy} onClick={onClose}>{tr("取消")}</Button>
          <Button
            variant="primary"
            disabled={busy}
            data-testid="credential-nickname-save"
            onClick={() => void submit()}
          >
            {busy ? tr("保存中…") : tr("保存")}
          </Button>
        </div>
      </div>
    </div>
  );
}
