import { PROVIDER_LABEL, PROVIDER_ORDER, providerLabel } from "../../api/providers";
import { tr } from "../../i18n";

/**
 * 渠道绑定的多选项：值与后端 `provider_catalog()` 对齐，空串 = 自动。
 *
 * `providers` 来自 `GET /api/api-keys` 的响应（内置渠道 + 本部署的通用上游
 * 实例）。传空 = 只用内置渠道（老后端 / 首次渲染前的兜底），行为与放开
 * 动态渠道之前一致。顺序：内置渠道按 `PROVIDER_ORDER` 的展示顺序在前，
 * 动态渠道按后端下发顺序追加在后。
 *
 * 返回**含** `{ value: "" }` 的「自动」占位项（老单选下拉/展示复用）；多选
 * 控件应 `filter((o) => o.value !== "")` 后再渲染各渠道勾选框。
 */
export function providerBindingOptions(
  providers: readonly string[] = [],
): { value: string; label: string }[] {
  const builtin = new Set<string>(PROVIDER_ORDER);
  const extra = providers.filter((provider) => !builtin.has(provider));
  return [
    { value: "", get label() { return tr("自动（不限定渠道）"); } },
    ...PROVIDER_ORDER.map((provider) => ({ value: provider, label: PROVIDER_LABEL[provider] })),
    ...extra.map((provider) => ({ value: provider, label: providerLabel(provider) })),
  ];
}

/** 仅「真实渠道」的选项（去掉 "" 自动项），供多选控件渲染勾选框。 */
export function providerBindingChoices(
  providers: readonly string[] = [],
): { value: string; label: string }[] {
  return providerBindingOptions(providers).filter((option) => option.value !== "");
}

/**
 * 绑定文本（逗号分隔渠道）→ 已选渠道数组；空串 = 未限定（自动）。
 *
 * 每项 trim + 小写化：与后端 `_parse_binding` 的归一化口径一致，遗留的大写
 * 文本（如 `" GROQ "`）也能回显为已勾选。
 */
export function bindingSelection(binding: string | null | undefined): string[] {
  if (!binding) return [];
  return binding
    .split(",")
    .map((part) => part.trim().toLowerCase())
    .filter(Boolean);
}

/** 列表里展示绑定渠道：空串 → 「自动」，多渠道用 `, ` 连接各自的展示名。 */
export function providerBindingLabel(
  binding: string | null | undefined,
  providers: readonly string[] = [],
): string {
  const selected = bindingSelection(binding);
  if (selected.length === 0) return tr("自动");
  const options = providerBindingOptions(providers);
  return selected
    .map((value) => options.find((option) => option.value === value)?.label ?? value)
    .join(", ");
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
