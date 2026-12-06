import { Search } from "lucide-react";
import { DEFAULT_FILTERS, ANY } from "../../lib/credentialList";
import type { CountedOption, CredentialFilters, GroupSort } from "../../lib/credentialList";
import { Button, Input, Select } from "../../ui";
import { useI18n } from "../../i18n";
import { BATCH_BUTTONS, type BatchButton } from "./helpers";

/** 空数组常量：避免每次渲染新建 [] 让 Button 的 props 恒变。 */
const EMPTY_BLOCKED: readonly string[] = [];

/** 筛选工具条：纯展示层收敛，不改后端排序（后端仍按 sort/order 给全量）。 */
export function CredentialFilterBar({
  filters,
  total,
  providerCounts,
  stateCounts,
  tagCounts,
  groupSort,
  filteredCount,
  filtering,
  onFiltersChange,
  onGroupSortChange,
}: {
  filters: CredentialFilters;
  total: number;
  providerCounts: CountedOption[];
  stateCounts: CountedOption[];
  tagCounts: CountedOption[];
  groupSort: GroupSort;
  filteredCount: number;
  filtering: boolean;
  onFiltersChange: (next: CredentialFilters) => void;
  onGroupSortChange: (next: GroupSort) => void;
}) {
  const { t, lang } = useI18n();
  /** 计数括号按语言走：中文全角，英文半角。 */
  const paren = (value: number) => (lang === "zh" ? `（${value}）` : ` (${value})`);
  return (
            <div className="flex flex-wrap items-center gap-2 pb-3" data-testid="credentials-toolbar">
              {/* 窄屏：搜索独占一行，三个下拉两列排满；宽屏三者回到同一行顺排
                  （`sm:contents` 让这个栅格在宽屏消失、子项直接参与外层 flex）。
                  原先每个控件都 flex-1，390 下只剩 ~100px，「额度从高到低」被截成
                  「额度从高…」。 */}
              <div className="relative w-full sm:w-auto">
                <Search className="pointer-events-none absolute top-1/2 left-2 size-3.5 -translate-y-1/2 text-muted-foreground" />
                <Input
                  value={filters.query}
                  data-testid="credential-search"
                  aria-label={t("filters.searchAria")}
                  placeholder={t("filters.searchPlaceholder")}
                  className="h-8 w-full pl-7 text-xs sm:w-52"
                  onChange={(event) => onFiltersChange({ ...filters, query: event.target.value })}
                />
              </div>
              <div className="grid w-full grid-cols-2 gap-2 sm:contents">
              <Select
                value={filters.provider}
                data-testid="credential-provider-filter"
                aria-label={t("filters.providerAria")}
                className="h-8 min-w-0 text-xs sm:w-40"
                onChange={(event) => onFiltersChange({ ...filters, provider: event.target.value })}
              >
                <option value={ANY}>{t("filters.allProviders")}{paren(total)}</option>
                {providerCounts.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}{paren(option.count)}
                  </option>
                ))}
              </Select>
              <Select
                value={filters.state}
                data-testid="credential-state-filter"
                aria-label={t("filters.statusAria")}
                className="h-8 min-w-0 text-xs sm:w-40"
                onChange={(event) => onFiltersChange({ ...filters, state: event.target.value })}
              >
                <option value={ANY}>{t("filters.allStatus")}{paren(total)}</option>
                {stateCounts.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}{paren(option.count)}
                  </option>
                ))}
              </Select>
              {/* 标签筛选：只在池里真的出现过标签时才渲染——没有任何标签时
                  多一个恒为「全部标签」的下拉只是噪声。 */}
              {tagCounts.length > 0 && (
                <Select
                  value={filters.tag}
                  data-testid="credential-tag-filter"
                  aria-label={t("filters.tagAria")}
                  className="h-8 min-w-0 text-xs sm:w-40"
                  onChange={(event) => onFiltersChange({ ...filters, tag: event.target.value })}
                >
                  <option value={ANY}>{t("filters.allTags")}{paren(total)}</option>
                  {tagCounts.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}{paren(option.count)}
                    </option>
                  ))}
                </Select>
              )}
              {/* 组排序：只重排「渠道组」，不动组内行序（行序仍由列头 / 后端 sort 决定）。
                  默认「额度从高到低」——先看还能打最多的渠道；额度排序时无额度接口的
                  免费层垫底（它们没有「剩余额度」可比）。 */}
              <Select
                value={groupSort}
                data-testid="credential-group-sort"
                aria-label={t("filters.groupSortAria")}
                className="h-8 min-w-0 text-xs sm:w-40"
                onChange={(event) => onGroupSortChange(event.target.value as GroupSort)}
              >
                <option value="quota">{t("filters.sortQuota")}</option>
                <option value="provider">{t("filters.sortProvider")}</option>
              </Select>
              </div>
              {filtering && (
                <>
                  <span
                    className="text-xs text-muted-foreground"
                    data-testid="credential-filter-count"
                  >
                    {t("filters.filterCount")} <strong className="tabular-nums text-foreground">{filteredCount}</strong>
                    {" / "}
                    {total}
                  </span>
                  <Button
                    size="sm"
                    variant="ghost"
                    data-testid="credential-clear-filters"
                    onClick={() => onFiltersChange(DEFAULT_FILTERS)}
                  >
                    {t("filters.clear")}
                  </Button>
                </>
              )}
            </div>
  );
}

/** 批量操作条：只在有选中项时出现，不占常驻高度。 */
export function BatchActionBar({
  selectedCount,
  busy,
  onRun,
  onClear,
  blockedKeys = EMPTY_BLOCKED,
}: {
  selectedCount: number;
  busy: boolean;
  onRun: (button: BatchButton) => void;
  onClear: () => void;
  /** 选中项里渠道不支持的动作 key：按钮常驻但禁用 + tooltip（如 growth 仅 CodeBuddy）。 */
  blockedKeys?: readonly string[];
}) {
  const { t } = useI18n();
  return (
              <div
                data-testid="credentials-batch-bar"
                className="mb-3 flex flex-wrap items-center gap-2 rounded-md bg-muted/50 px-3 py-2"
              >
                <span className="text-xs text-muted-foreground" data-testid="batch-selected-count">
                  {t("filters.selected")} <strong className="tabular-nums text-foreground">{selectedCount}</strong>{t("filters.selectedUnit")}
                </span>
                {BATCH_BUTTONS.map((button) => {
                  const blocked = blockedKeys.includes(button.key);
                  return (
                    <Button
                      key={button.key}
                      size="sm"
                      variant="default"
                      disabled={busy || blocked}
                      title={blocked ? t("batch.unsupportedProvider") : undefined}
                      data-testid={`batch-${button.key}`}
                      onClick={() => onRun(button)}
                    >
                      {t(button.verb)}
                    </Button>
                  );
                })}
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  data-testid="batch-clear"
                  onClick={onClear}
                >
                  {t("filters.batchClear")}
                </Button>
              </div>
  );
}
