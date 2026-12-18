import { tr } from "../../i18n";
import { Button, Checkbox } from "../../ui";
import { bindingSelection, providerBindingChoices } from "./meta";

/**
 * API Key 渠道绑定多选控件。
 *
 * 语义与表单里其它「空白名单 = 不限制」一致：**一个都不勾 = 自动（全部渠道）**，
 * 勾选后仅这些渠道生效。纯白名单：显式放行列出的渠道，不限定请留空；不支持
 * 「排除某家」的语法——想避开个别渠道就先「全选」再取消那几个，等于把剩余
 * 渠道显式写进配置，而非排除语义。
 *
 * 受控组件：`value` 是逗号分隔的渠道 id 串（与后端 `provider_binding` 同格式），
 * `onChange` 回传规范化后的文本；取消到零个即回传空串（自动）。
 */
export function ProviderBindingPicker({
  value,
  onChange,
  providers,
  idPrefix,
}: {
  value: string;
  onChange: (value: string) => void;
  /** 后端下发的可绑定渠道（内置 + 本部署通用实例）。 */
  providers: readonly string[];
  /** 测试 / 无障碍用：每个勾选框的 testid 为 `${idPrefix}-${provider}`。 */
  idPrefix: string;
}) {
  const choices = providerBindingChoices(providers);
  const allValues = choices.map((choice) => choice.value);
  const selected = new Set(bindingSelection(value));

  const emit = (next: Set<string>) => {
    // 保留已选顺序：已选项按原序在前，新勾选项按展示顺序追加末尾；
    // 去重且稳定，零个 = 自动（空串）。
    const ordered: string[] = [];
    for (const provider of [...bindingSelection(value), ...allValues]) {
      if (next.has(provider) && !ordered.includes(provider)) ordered.push(provider);
    }
    onChange(ordered.join(","));
  };

  const toggle = (provider: string, checked: boolean) => {
    const next = new Set(selected);
    if (checked) next.add(provider);
    else next.delete(provider);
    emit(next);
  };

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border border-input p-3">
        {choices.map((choice) => (
          <label
            key={choice.value}
            className="flex items-center gap-2 text-xs text-foreground"
          >
            <Checkbox
              checked={selected.has(choice.value)}
              data-testid={`${idPrefix}-${choice.value}`}
              onCheckedChange={(checked) => toggle(choice.value, checked === true)}
            />
            {choice.label}
          </label>
        ))}
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          {tr("不勾选 = 自动（全部渠道）；勾选后仅这些渠道生效。")}
        </p>
        <div className="flex gap-2">
          <Button
            type="button"
            size="sm"
            variant="ghost"
            data-testid={`${idPrefix}-select-all`}
            onClick={() => emit(new Set(allValues))}
          >
            {tr("全选")}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            data-testid={`${idPrefix}-clear`}
            onClick={() => onChange("")}
          >
            {tr("清空")}
          </Button>
        </div>
      </div>
    </div>
  );
}
