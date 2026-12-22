import { useState } from "react";
import { ShieldCheck, X } from "lucide-react";
import { api } from "../api/client";
import type { Credential } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { Button, Field, Notice, Select } from "../ui";
import { tr } from "../i18n";

/** 三态值：null=跟随渠道策略（再回落全局），true=显式开，false=显式关。 */
export type SanitizeValue = boolean | null;

/** 下拉框字符串 ↔ 三态值（原生 select 的 value 只能是字符串）。 */
export function parseSanitizeSelect(raw: string): SanitizeValue {
  if (raw === "on") return true;
  if (raw === "off") return false;
  return null;
}

export function sanitizeSelectValue(value: SanitizeValue | undefined): string {
  if (value === true) return "on";
  if (value === false) return "off";
  return "follow";
}

/**
 * 凭证级出站指纹清洗开关对话框（三态）。
 *
 * 为什么需要它：伪装客户端指纹触发上游 11128 内容风控，但同一池里不同号的
 * 客户端不同——有的需要清洗，有的官方对齐客户端不需要。全局开关只能整池
 * 切换，排障灰度缺一个「只关这个号」的手段。凭证级覆盖优先于渠道策略
 * （`codebuddy_sanitize_policy`）与全局 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`；
 * 选「跟随全局」= 清除覆盖。
 */
export function CredentialSanitizeDialog({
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
  const [raw, setRaw] = useState(sanitizeSelectValue(credential.sanitize_markers));
  const [busy, setBusy] = useState(false);
  const dialogRef = useDialogFocus<HTMLDivElement>(busy ? undefined : onClose);

  const submit = async () => {
    const value = parseSanitizeSelect(raw);
    setBusy(true);
    try {
      await api.setCredentialSanitize(credential.id, value);
      onSaved(
        value === null
          ? tr("指纹清洗已设为：跟随全局。")
          : value
            ? tr("指纹清洗已设为：开。")
            : tr("指纹清洗已设为：关。"),
      );
    } catch (caught) {
      onError(caught instanceof Error ? caught.message : tr("指纹清洗保存失败"));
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
        aria-label={tr("设置指纹清洗")}
        data-testid="credential-sanitize-dialog"
        onClick={(event) => event.stopPropagation()}
        className="max-h-[90vh] w-full max-w-md animate-in overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl fade-in-0 zoom-in-95"
      >
        <div className="mb-3 flex items-start justify-between gap-3">
          <div>
            <h2 className="flex items-center gap-1.5 text-sm font-semibold">
              <ShieldCheck className="size-4" />{" "}{tr("设置指纹清洗")}</h2>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {credential.nickname || credential.id.slice(0, 12)}
            </p>
          </div>
          <Button
            size="icon"
            variant="ghost"
            aria-label={tr("关闭")}
            data-testid="credential-sanitize-close"
            disabled={busy}
            onClick={onClose}
          >
            <X className="size-4" />
          </Button>
        </div>

        <Field
          label={tr("清洗策略")}
          htmlFor="credential-sanitize-input"
          hint={tr("凭证级设置优先于渠道配置的指纹清洗策略与全局 CODEBUDDY_SANITIZE_CHANNEL_MARKERS；选「跟随全局」即清除覆盖。")}
        >
          <Select
            id="credential-sanitize-input"
            value={raw}
            data-testid="credential-sanitize-input"
            onChange={(event) => setRaw(event.target.value)}
          >
            <option value="follow">{tr("跟随全局（默认）")}</option>
            <option value="on">{tr("开：强制清洗")}</option>
            <option value="off">{tr("关：跳过清洗")}</option>
          </Select>
        </Field>

        <Notice tone="muted">{tr("出站前中和 system/assistant 正文与工具说明里的伪装客户端指纹（上游 11128 内容风控）。只改写出站副本，客户端会话历史保持原样。")}</Notice>

        <div className="mt-4 flex justify-end gap-2">
          <Button variant="ghost" disabled={busy} onClick={onClose}>{tr("取消")}</Button>
          <Button
            variant="primary"
            disabled={busy}
            data-testid="credential-sanitize-save"
            onClick={() => void submit()}
          >
            {busy ? tr("保存中…") : tr("保存")}
          </Button>
        </div>
      </div>
    </div>
  );
}
