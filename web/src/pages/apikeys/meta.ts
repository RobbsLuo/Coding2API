import { PROVIDER_LABEL, PROVIDER_ORDER, providerLabel } from "../../api/providers";

/**
 * 渠道绑定的下拉选项：值与后端 `provider_catalog()` 对齐，空串 = 自动。
 *
 * `providers` 来自 `GET /api/api-keys` 的响应（内置渠道 + 本部署的通用上游
 * 实例）。传空 = 只用内置渠道（老后端 / 首次渲染前的兜底），行为与放开
 * 动态渠道之前一致。顺序：内置渠道按 `PROVIDER_ORDER` 的展示顺序在前，
 * 动态渠道按后端下发顺序追加在后。
 */
export function providerBindingOptions(
  providers: readonly string[] = [],
): { value: string; label: string }[] {
  const builtin = new Set<string>(PROVIDER_ORDER);
  const extra = providers.filter((provider) => !builtin.has(provider));
  return [
    { value: "", label: "自动（不限定渠道）" },
    ...PROVIDER_ORDER.map((provider) => ({ value: provider, label: PROVIDER_LABEL[provider] })),
    ...extra.map((provider) => ({ value: provider, label: providerLabel(provider) })),
  ];
}

/** 内置渠道的绑定选项（不需要后端数据时的兜底）。 */
export const PROVIDER_BINDING_OPTIONS = providerBindingOptions();

/** 列表里展示绑定渠道：空串 → 「自动」。 */
export function providerBindingLabel(
  binding: string | null | undefined,
  providers: readonly string[] = [],
): string {
  if (!binding) return "自动";
  return (
    providerBindingOptions(providers).find((o) => o.value === binding)?.label ?? binding
  );
}

/** `datetime-local` 值（本地时区的 `YYYY-MM-DDTHH:mm`）→ epoch 秒；空串 = 永不过期。 */
export function parseExpiresAt(value: string): number | null {
  const raw = value.trim();
  if (!raw) return null;
  const ms = new Date(raw).getTime();
  if (!Number.isFinite(ms)) throw new Error("invalid expires_at");
  return Math.floor(ms / 1000);
}

/**
 * epoch 秒 → `datetime-local` 输入框的本地时间文本（`parseExpiresAt` 的逆）。
 *
 * 必须用**本地时间**：`datetime-local` 不含时区，直接 `toISOString()` 会按
 * UTC 显示，编辑框回显的时间比实际早/晚一个时区，用户一保存就把到期时间改错。
 */
export function expiresAtInput(expiresAt: number | null | undefined): string {
  if (!expiresAt) return "";
  const date = new Date(expiresAt * 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + `T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
