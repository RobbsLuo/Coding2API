import type { BuiltinProvider } from "./types";
import { tr } from "../i18n";

/**
 * 渠道展示元数据的唯一来源。
 *
 * 新增渠道时只改这里：各页面曾经各存一份 `PROVIDER_LABEL`，加第三个渠道
 * 时要改五六处、漏一处就是「某个页面显示原始 id」。缩写用于模型列表的
 * 倍率标记（`通道缩写 x倍率`），必须短到不挤爆下拉宽度。
 *
 * 表里只有**内置**渠道：通用上游的额外实例（`GENERIC_CHANNELS`）名字随部署
 * 变化，靠下面的 `providerLabel` / `providerAbbr` 等取值函数回落成原始 id，
 * 而不是在这里穷举。故类型是 `Record<BuiltinProvider, string>`，读的时候
 * 一律走取值函数。
 *
 * 表里的中文值**必须是 getter**：模块级 `tr()` 会把加载瞬间的语言冻住，
 * 切英文后渠道名仍显示中文（COD-66）。
 */
export const PROVIDER_LABEL: Record<BuiltinProvider, string> = {
  codebuddy: "CodeBuddy",
  get codebuddy_intl() { return tr("CodeBuddy 国际"); },
  trae: "TRAE",
  zen: "OpenCode Zen",
  opencode_go: "OpenCode Go",
  kilo: "Kilo",
  qoder: "Qoder",
  codearts: "CodeArts",
  officeace: "OfficeAce",
  get raccoon() { return tr("小浣熊"); },
  get lingxi() { return tr("灵犀"); },
  copilot: "GitHub Copilot",
  qwen_code: "Qwen Code",
  minimax_code: "MiniMax Code",
  kiro: "Kiro",
};

/** 模型下拉里的渠道缩写（如 `CB x0.29`）。 */
export const PROVIDER_ABBR: Record<BuiltinProvider, string> = {
  codebuddy: "CB",
  codebuddy_intl: "CBi",
  trae: "TR",
  zen: "OC",
  opencode_go: "OG",
  kilo: "KL",
  qoder: "QD",
  codearts: "CA",
  officeace: "OA",
  raccoon: "RC",
  lingxi: "LX",
  copilot: "GH",
  qwen_code: "QW",
  minimax_code: "MM",
  kiro: "KR",
};

/**
 * 趋势图曲线配色（CSS 变量名）。
 *
 * 顺序固定、每个渠道一个颜色：颜色随渠道稳定，用户不会因为某个渠道当天
 * 没有数据就把两种颜色读串。渠道数超过配色数时回落到 --chart-5 之前的循环。
 */
export const PROVIDER_CHART_COLOR: Record<BuiltinProvider, string> = {
  codebuddy: "var(--chart-1)",
  codebuddy_intl: "var(--chart-7)",
  trae: "var(--chart-3)",
  zen: "var(--chart-4)",
  opencode_go: "var(--chart-13)",
  kilo: "var(--chart-2)",
  qoder: "var(--chart-5)",
  codearts: "var(--chart-6)",
  officeace: "var(--chart-8)",
  raccoon: "var(--chart-9)",
  lingxi: "var(--chart-10)",
  copilot: "var(--chart-11)",
  qwen_code: "var(--chart-12)",
  minimax_code: "var(--chart-14)",
  kiro: "var(--chart-15)",
};

/** 未知渠道（老数据/未来渠道）的兜底色。 */
export const FALLBACK_CHART_COLOR = "var(--chart-5)";

/**
 * 模型列表 / 下拉的渠道展示顺序：CodeBuddy、TRAE 优先，其余渠道在后。
 *
 * 注意：这**不是**后端 `/v1/models` 的排序权重（`src/api/models.py` 的
 * `_PROVIDER_RANK` 把 zen/kilo 与 qoder/codearts 同归「其他」）。前端把
 * zen/kilo 提到 qoder/codearts 之前是有意的 UI 取舍（免费渠道更常被翻），
 * 因此 Playground 的分组顺序与接口返回的 data 顺序并不保证一致。
 */
export const PROVIDER_ORDER: BuiltinProvider[] = [
  "codebuddy",
  "codebuddy_intl",
  "trae",
  "zen",
  "opencode_go",
  "kilo",
  "qoder",
  "codearts",
  "officeace",
  "raccoon",
  "lingxi",
  "copilot",
  "qwen_code",
  "minimax_code",
  "kiro",
];

/**
 * 支持每日签到的渠道（与后端能力探测同口径：provider 上有 `checkin` /
 * `checkin_scope` 才会被签到任务跑到）。
 *
 * Zen / Kilo 最薄，没有签到接口；CodeBuddy 国际站自 COD-269 起恢复
 * （上游 5.12.5 实测 `checkin-activity-status` 回 `active: true`、
 * `daily-checkin` 回 `credit: 25`，2026-12-17 复核，后端继承国内站签到实现）。
 * 其余渠道都接了签到。
 * 集中在这里而不是在页面里写死：组头汇总、行内按钮、批量操作都按同一份
 * 判定，否则会出现「组头算它是未签、行内却没有签到按钮」的错配。
 */
export const CHECKIN_PROVIDERS: ReadonlySet<string> = new Set([
  "codebuddy",
  "codebuddy_intl",
  "trae",
  "qoder",
  "codearts",
  "officeace",
  "raccoon",
  "lingxi",
  "minimax_code",
]);

/** 渠道排序权重；未知渠道（含动态通用实例）排在已知渠道之后。 */
export function providerRank(provider: string): number {
  const index = PROVIDER_ORDER.indexOf(provider as BuiltinProvider);
  return index === -1 ? PROVIDER_ORDER.length : index;
}

export function providerLabel(provider: string): string {
  return PROVIDER_LABEL[provider as BuiltinProvider] ?? provider;
}

/**
 * 渠道缩写：内置渠道查表，动态渠道（名字长度不受控）取前两个字符大写。
 *
 * 不回落成完整 id 是因为它要挤在「缩写 x倍率」里：一个 20 字符的渠道名会把
 * 模型下拉整行撑开。取前两字符至少稳定、可读，且不会与内置缩写撞（内置都是
 * 两个大写字母，动态渠道几乎不会是）。
 */
export function providerAbbr(provider: string): string {
  return PROVIDER_ABBR[provider as BuiltinProvider] ?? provider.slice(0, 2).toUpperCase();
}

export function providerChartColor(provider: string): string {
  return PROVIDER_CHART_COLOR[provider as BuiltinProvider] ?? FALLBACK_CHART_COLOR;
}
