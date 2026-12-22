import { RotateCcw, Save } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { api } from "../api/client";
import { useSettingsProviders } from "../api/hooks";
import { useQueryClient } from "../api/hooks";
import { adminKey } from "../api/hooks";
import { providerLabel } from "../api/providers";
import type { ProviderPage, ProviderSetting, ProviderStartupItem, SanitizeRuleRow } from "../api/types";
import { errorText } from "../lib/errors";
import { Badge, Button, EmptyState, Field, Input, Notice, QueryErrorState, Select, Tabs, Textarea } from "../ui";
import { PageSkeleton } from "./PageSkeleton";
import { tr } from "../i18n";

/*
 * 渠道作用域配置页（issue #301）。
 *
 * 从 SettingsPage 拆出，避免把「任务 / 网关」两块的既有逻辑搅进渠道语义：
 * - 每个 provider 一个子 tab，渲染该渠道的 settings 列表 + startup 只读列表。
 * - 设置行的交互沿用 SettingRow（输入 / 下拉 + 恢复默认），但来源标记改成
 *   「渠道覆盖 vs 跟随全局」，并额外展示「全局生效值」与「.env 默认」。
 * - 保存：每个 provider 一个「保存」按钮，只提交该页 dirty 的 key。
 * - 恢复默认：对单个 key 提交 null，清除该渠道覆盖、回落全局/.env。
 *
 * 所有可见文案走 tr()，新英文译文补在 i18n/text.ts。
 */

/** 草稿键：跨 provider 共用一份 map，用 `provider::key` 区分。 */
function draftKey(provider: string, key: string): string {
  return `${provider}::${key}`;
}

/** 只做「标量 → 输入框文本」的粗转；范围/组合校验以后端为准。 */
function toInputValue(setting: Pick<ProviderSetting, "value">): string {
  return String(setting.value);
}

function toSubmitValue(setting: Pick<ProviderSetting, "kind">, raw: string): unknown {
  if (setting.kind === "bool") return raw === "true";
  if (setting.kind === "int") return Number.parseInt(raw, 10);
  if (setting.kind === "float") return Number.parseFloat(raw);
  return raw;
}

function isSubmittable(setting: Pick<ProviderSetting, "kind">, raw: string): boolean {
  if (setting.kind === "str") return raw.trim() !== "";
  if (setting.kind === "bool") return raw === "true" || raw === "false";
  const parsed = Number(raw);
  return raw.trim() !== "" && Number.isFinite(parsed);
}

/** 一行渠道设置：来源标记（渠道覆盖 / 跟随全局）+ 编辑控件 + 全局生效值 / .env 默认。 */
function ProviderSettingRow({
  setting,
  draft,
  onChange,
  onReset,
  disabled,
}: {
  setting: ProviderSetting;
  draft: string;
  onChange: (value: string) => void;
  onReset: () => void;
  disabled: boolean;
}) {
  const dirty = draft !== toInputValue(setting);
  return (
    <div className="border-b border-border py-4 last:border-b-0" data-testid={`provider-setting-${setting.key}`}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium">{setting.label}</span>
            <span data-testid={`provider-source-${setting.key}`}>
              <Badge tone={setting.scoped_overridden ? "accent" : "muted"}>
                {setting.scoped_overridden ? tr("渠道覆盖") : tr("跟随全局")}
              </Badge>
            </span>
            <code className="text-xs text-muted-foreground">{setting.env_name}</code>
          </div>
          <p className="mt-1 text-xs text-muted-foreground">{setting.description}</p>
        </div>
        <div className="flex items-end gap-2 max-sm:w-full">
          <div className={setting.kind === "str" ? "w-full" : "w-44 max-sm:min-w-0 max-sm:flex-1"}>
            <Field label={tr("{0} 生效值", [setting.label])} htmlFor={`provider-input-${setting.key}`}>
              {setting.kind === "bool" ? (
                <Select
                  id={`provider-input-${setting.key}`}
                  value={draft}
                  disabled={disabled}
                  data-testid={`provider-input-${setting.key}`}
                  onChange={(event) => onChange(event.target.value)}
                >
                  <option value="true">{tr("开启")}</option>
                  <option value="false">{tr("关闭")}</option>
                </Select>
              ) : setting.kind === "str" ? (
                <Textarea
                  id={`provider-input-${setting.key}`}
                  value={draft}
                  disabled={disabled}
                  rows={6}
                  className="font-mono text-xs"
                  data-testid={`provider-input-${setting.key}`}
                  onChange={(event) => onChange(event.target.value)}
                />
              ) : (
                <Input
                  id={`provider-input-${setting.key}`}
                  value={draft}
                  disabled={disabled}
                  data-testid={`provider-input-${setting.key}`}
                  onChange={(event) => onChange(event.target.value)}
                />
              )}
            </Field>
          </div>
          <Button
            size="sm"
            variant="ghost"
            disabled={disabled || !setting.scoped_overridden}
            data-testid={`provider-reset-${setting.key}`}
            onClick={onReset}
          >
            <RotateCcw className="mr-1 size-3.5" />{tr("恢复默认")}
          </Button>
        </div>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
        <span data-testid={`provider-global-${setting.key}`}>{tr("全局生效值：")}{String(setting.global_value)}</span>
        <span data-testid={`provider-default-${setting.key}`}>{tr(".env 默认：")}{String(setting.default)}</span>
        {dirty && <span className="text-warn">{tr("未保存的修改")}</span>}
      </div>
    </div>
  );
}

/** 启动期只读行：{label}（{env_name}）+ 已配置 / 未配置。 */
function ProviderStartupRow({ item }: { item: ProviderStartupItem }) {
  return (
    <li
      className="flex flex-wrap items-center justify-between gap-2 border-b border-border py-2 last:border-b-0"
      data-testid={`provider-startup-${item.env_name}`}
    >
      <span className="min-w-0 flex-1 text-sm">
        {tr("{0}（{1}）", [item.label, item.env_name])}
      </span>
      <Badge tone={item.configured ? "ok" : "muted"}>
        {item.configured ? tr("已配置") : tr("未配置")}
      </Badge>
    </li>
  );
}

/** 一条生效规则的「改写为」列：剥离 / 停用 / 整段摘除 / 占位符 / 具体改写值。 */
export function ruleTargetText(row: SanitizeRuleRow): string {
  if (row.origin === "disabled") return tr("（已停用，原句透传）");
  if (row.action === "strip_paragraph") {
    return row.match
      ? tr("（整段摘除：需同现「{0}」）", [row.match])
      : tr("（整段摘除）");
  }
  if (row.to === "") return tr("（剥离为空串）");
  if (row.to === null || row.to === undefined) return tr("（占位符）");
  return row.to;
}

/** 来源徽标：内置 / 自定义 / 已停用 / 覆盖内置。 */
function RuleOriginBadge({ origin }: { origin: SanitizeRuleRow["origin"] }) {
  if (origin === "custom") return <Badge tone="accent">{tr("自定义")}</Badge>;
  if (origin === "disabled") return <Badge tone="muted">{tr("已停用")}</Badge>;
  if (origin === "overridden") return <Badge tone="warn">{tr("覆盖内置")}</Badge>;
  return <Badge tone="muted">{tr("内置")}</Badge>;
}

/**
 * 「指纹清洗」区块（issue #327 第二档）：逐条展示生效规则 + 来源标注。
 *
 * 规则本身的编辑仍在下面那个 JSON textarea 里（一次保存整份策略，避免
 * 逐条 PUT 的并发覆盖）。这里只做**可读的现状视图**：让运维一眼看到
 * 「内置了什么、我改了什么、哪些被我停了」，不必读 JSON。
 */
function SanitizeRulesPanel({ rows }: { rows: SanitizeRuleRow[] }) {
  if (rows.length === 0) return null;
  return (
    <div className="mt-5" data-testid="provider-sanitize-rules">
      <h4 className="border-b border-border/70 pb-1 text-xs font-semibold tracking-wide text-muted-foreground">
        {tr("指纹清洗规则（生效中）")}
      </h4>
      <p className="mt-1 text-xs text-muted-foreground">
        {tr("内置规则始终生效；在下方「指纹清洗规则」里追加/覆盖/停用，保存后下一请求即生效。")}
      </p>
      <ul className="mt-1">
        {rows.map((row) => (
          <li
            key={row.from}
            className="flex flex-wrap items-start justify-between gap-2 border-b border-border py-2 last:border-b-0"
            data-testid={`sanitize-rule-${row.from}`}
          >
            <code className="min-w-0 flex-1 break-all text-xs">{row.from}</code>
            <span className="text-xs text-muted-foreground" data-testid="sanitize-rule-target">
              {ruleTargetText(row)}
            </span>
            <RuleOriginBadge origin={row.origin} />
          </li>
        ))}
      </ul>
    </div>
  );
}

export function ProviderSettingsPanel({
  username,
  providerIds,
}: {
  username?: string;
  /** 来自 GET /api/settings 的 provider_pages；面板只展示这些 provider。 */
  providerIds: string[];
}) {
  const query = useSettingsProviders(username);
  const client = useQueryClient();
  const [activeProvider, setActiveProvider] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // 只保留后端声明的渠道页，顺序以后端返回为准。
  const pages = useMemo(() => {
    const ids = new Set(providerIds);
    return (query.data?.providers ?? []).filter((page) => ids.has(page.provider));
  }, [query.data, providerIds]);

  const currentProvider =
    activeProvider && pages.some((page) => page.provider === activeProvider)
      ? activeProvider
      : pages[0]?.provider;
  const page: ProviderPage | undefined = pages.find((p) => p.provider === currentProvider);

  // 服务端刷新后，未保存的草稿保留；新出现的项回落到服务端值。
  useEffect(() => {
    setDrafts((previous) => {
      let changed = false;
      const next = { ...previous };
      for (const item of pages) {
        for (const setting of item.settings) {
          const key = draftKey(item.provider, setting.key);
          if (next[key] === undefined) {
            next[key] = toInputValue(setting);
            changed = true;
          }
        }
      }
      return changed ? next : previous;
    });
  }, [pages]);

  const currentSettings = page?.settings ?? [];
  const dirty = page
    ? currentSettings.filter((setting) => {
        const draft = drafts[draftKey(page.provider, setting.key)];
        return draft !== undefined && draft !== toInputValue(setting);
      })
    : [];
  const invalid = page
    ? dirty.filter((setting) => !isSubmittable(setting, drafts[draftKey(page.provider, setting.key)]))
    : [];

  const invalidate = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: adminKey(username, "settings") }),
      client.invalidateQueries({ queryKey: adminKey(username, "settings", "providers") }),
    ]);
  };

  const save = async () => {
    if (!page || dirty.length === 0) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const values: Record<string, unknown> = {};
      for (const setting of dirty) {
        values[setting.key] = toSubmitValue(
          setting,
          drafts[draftKey(page.provider, setting.key)],
        );
      }
      await api.updateSettingsProvider(page.provider, values);
      setNotice(tr("已保存 {0} 项渠道覆盖，立即生效。", [dirty.length]));
      setDrafts((previous) => {
        const next = { ...previous };
        for (const setting of dirty) delete next[draftKey(page.provider, setting.key)];
        return next;
      });
      await invalidate();
    } catch (caught) {
      setError(errorText(caught, tr("保存失败，请稍后重试。")));
    } finally {
      setBusy(false);
    }
  };

  const reset = async (setting: ProviderSetting) => {
    if (!page) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await api.updateSettingsProvider(page.provider, { [setting.key]: null });
      setNotice(tr("「{0}」已恢复全局默认值。", [setting.label]));
      setDrafts((previous) => {
        const next = { ...previous };
        delete next[draftKey(page.provider, setting.key)];
        return next;
      });
      await invalidate();
    } catch (caught) {
      setError(errorText(caught, tr("恢复失败，请稍后重试。")));
    } finally {
      setBusy(false);
    }
  };

  if (query.isLoading) {
    return <PageSkeleton variant="table" rows={4} />;
  }
  if (query.isError) {
    return (
      <QueryErrorState
        title={tr("渠道配置加载失败")}
        description={errorText(query.error, tr("拿不到渠道配置，请稍后重试。"))}
        onRetry={() => void query.refetch()}
        data-testid="provider-settings-error-state"
      />
    );
  }
  if (!page) {
    return (
      <EmptyState
        title={tr("没有可配置的渠道")}
        description={tr("当前没有可在线调整的渠道配置。")}
        data-testid="no-provider-settings"
      />
    );
  }

  return (
    <div data-testid="provider-settings-panel">
      {pages.length > 1 && (
        <div className="mb-3">
          <Tabs
            value={page.provider}
            options={pages.map((item) => ({
              value: item.provider,
              label: providerLabel(item.provider),
            }))}
            onChange={setActiveProvider}
            testId="provider-tabs"
            compact
          />
        </div>
      )}

      <div data-testid={`provider-page-${page.provider}`}>
        {error && (
          <div className="mb-3" data-testid="provider-settings-error" role="alert">
            <Notice tone="danger">{error}</Notice>
          </div>
        )}
        {notice && (
          <div className="mb-3" data-testid="provider-settings-notice" role="status">
            <Notice tone="ok">{notice}</Notice>
          </div>
        )}
        {invalid.length > 0 && (
          <div className="mb-3" data-testid="provider-settings-invalid" role="alert">
            <Notice tone="danger">
              {tr("有")}{" "}{invalid.length}{" "}{tr("项填写不合法（不能为空或非数字），请先修正。")}
            </Notice>
          </div>
        )}

        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs text-muted-foreground" data-testid="provider-dirty-count">
            {dirty.length ? tr("{0} 项待保存", [dirty.length]) : tr("无改动")}
          </span>
          <Button
            size="sm"
            variant="primary"
            disabled={busy || dirty.length === 0 || invalid.length > 0}
            data-testid="provider-save"
            onClick={() => void save()}
          >
            <Save className="mr-1 size-3.5" />{tr("保存")}
          </Button>
        </div>

        {currentSettings.length > 0 ? (
          currentSettings.map((setting) => (
            <ProviderSettingRow
              key={setting.key}
              setting={setting}
              draft={drafts[draftKey(page.provider, setting.key)] ?? toInputValue(setting)}
              disabled={busy}
              onChange={(value) =>
                setDrafts((previous) => ({
                  ...previous,
                  [draftKey(page.provider, setting.key)]: value,
                }))
              }
              onReset={() => void reset(setting)}
            />
          ))
        ) : (
          <p className="text-xs text-muted-foreground" data-testid="no-provider-settings-rows">
            {tr("这里没有配置项。")}
          </p>
        )}

        {page.sanitize_rules?.length > 0 && (
          <SanitizeRulesPanel rows={page.sanitize_rules} />
        )}

        {page.startup.length > 0 && (
          <div className="mt-5" data-testid="provider-startup">
            <h4 className="border-b border-border/70 pb-1 text-xs font-semibold tracking-wide text-muted-foreground">
              {tr("启动期项")}
            </h4>
            <p className="mt-1 text-xs text-muted-foreground">
              {tr("启动期项：改 .env 后需重启，本页只读。")}
            </p>
            <ul className="mt-1">
              {page.startup.map((item) => (
                <ProviderStartupRow key={item.env_name} item={item} />
              ))}
            </ul>
          </div>
        )}
      </div>
    </div>
  );
}
