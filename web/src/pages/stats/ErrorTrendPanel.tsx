/**
 * 失败趋势卡片（viewer+）：读小时汇总（永久保留），因此能回看远超明细保留期
 * （保留期读 `/api/stats/meta` 的实时值）的失败走向。
 *
 * 与「失败归因」卡片的区别必须显式写在界面上：归因读逐请求明细，能判换号救回
 * （`rescued`），但只覆盖保留期；趋势读小时桶，窗口长，**不含逐行救援判定**
 * （小时桶没有 request_id），故只有失败数、没有「未救回」。
 */
import { useRef, useState } from "react";
import { Footnote, Notice, Panel } from "../../ui";
import { tr } from "../../i18n";
import { formatNumber, formatTime, usageErrorLabel } from "../../api/display";
import { useStatsErrorTrend } from "../../api/statsErrors";
import { retentionTr, useRetentionDays } from "./retention";

/** 时间窗预设（天）；`null` = 全部（后端按小时汇总上限截断并回传实际区间）。 */
const WINDOWS: ReadonlyArray<{ days: number | null; label: string }> = [
  { days: 7, label: "近 7 天" },
  { days: 30, label: "近 30 天" },
  { days: 90, label: "近 90 天" },
  { days: null, label: "全部" },
];

const DAY_SECONDS = 86400;

interface ErrorTrendPanelProps {
  username?: string;
}

export function ErrorTrendPanel({ username }: ErrorTrendPanelProps) {
  const [days, setDays] = useState<number | null>(7);
  // `since=0` 才是真正的「全部」：缺省会被后端当成「最近 7 天」。
  // 每个时间窗的 since 只在**首次选中**时算一次并记住：切 7 → 30 → 7 时若
  // 重新 `Date.now()`，第三次的 since 会比第一次晚几秒，queryKey 变了就多打
  // 一次请求（也让「同一窗口 = 同一 URL」的断言失败）。用 ref 缓存按窗口锚定。
  const anchorsRef = useRef<Map<number | null, number> | null>(null);
  anchorsRef.current ??= new Map();
  if (!anchorsRef.current.has(days)) {
    anchorsRef.current.set(
      days, days === null ? 0 : Math.floor(Date.now() / 1000) - days * DAY_SECONDS);
  }
  const since = anchorsRef.current.get(days) ?? 0;
  const trend = useStatsErrorTrend(username, since);
  const retentionDays = useRetentionDays();
  const data = trend.data;
  const points = data?.points ?? [];
  const legend = data?.error_types ?? [];
  const maxFailures = Math.max(1, ...points.map((point) => point.failures));
  // 渲染决策抽成变量而不是三元链：JSX 里的 `points.length === 0` 在未取到数时
  // 也是真，直接写成三元会把「加载中」和「真的没有失败」混成一屏空态。
  const status = trend.isPending ? "loading" : trend.isError ? "error"
    : points.length === 0 ? "empty" : "chart";

  return (
    <Panel data-testid="error-trend-panel" title={tr("失败趋势（小时汇总）")} action={
      <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
        {tr("时间窗")}
        <select
          data-testid="error-trend-window"
          aria-label={tr("失败趋势时间窗")}
          className="rounded border border-border bg-background px-1.5 py-0.5 text-xs"
          value={days === null ? "all" : String(days)}
          onChange={(event) => setDays(event.target.value === "all"
            ? null : Number(event.target.value))}>
          {WINDOWS.map((option) => (
            <option key={option.label} value={option.days === null ? "all" : String(option.days)}>
              {tr(option.label)}
            </option>
          ))}
        </select>
      </label>
    }>
      {/* 口径警示放正文首行，不折进 Footnote：读错这一条会把「失败尝试数」
          当成「受损请求数」（趋势没有逐行救援判定，减不出未救回）。 */}
      <div data-testid="error-trend-notice">
        <Notice tone="muted">
        {tr("聚合口径，不含逐行救援判定：来自小时汇总（永久保留），只有失败行数，没有「未救回」；逐行救援判定与钻取见下方「失败归因」（仅明细保留期内）。")}
        </Notice>
      </div>
      {/* 来源标注（COD-186）：趋势不过滤探测行，一次管理台「单测」失败会按真实
          小时桶进主序列。不给探针维度拆分，只能靠文案让排障者别误判成渠道故障。 */}
      <div data-testid="error-trend-probe-source" className="mt-2">
        <Notice tone="muted">
        {tr("含账号单测失败行（来源标记 system:account_probe）：管理台「单测」按钮的结果也计入本趋势，且没有探针维度可拆，排障时不要把一次单测失败当成渠道故障。")}
        </Notice>
      </div>

      {status === "loading" ? (
        <div data-testid="error-trend-loading" className="mt-2 text-sm text-muted-foreground">
          {tr("正在载入失败趋势…")}
        </div>
      ) : status === "error" ? (
        <div data-testid="error-trend-error" className="mt-2">
          <Notice tone="danger">
            {tr("失败趋势加载失败，请刷新重试；若刚升级服务，请确认后端已重启加载新端点。")}
          </Notice>
        </div>
      ) : status === "empty" || data === undefined ? (
        <div data-testid="error-trend-empty" className="mt-2 text-sm text-muted-foreground">
          {tr("该时间窗内没有失败请求")}
        </div>
      ) : (
        <>
          <div data-testid="error-trend-chart" className="mt-3 flex h-24 items-end gap-1">
            {points.map((point) => (
              <span key={point.hour}
                    data-testid={`error-trend-bar-${point.hour}`}
                    title={`${formatTime(point.hour)} · ${formatNumber(point.failures)}`}
                    className="flex-1 rounded-t bg-destructive/70"
                    style={{ height: `${Math.max(2, Math.round((point.failures / maxFailures) * 100))}%` }} />
            ))}
          </div>
          {/* error_type 图例：全窗口按错误类型汇总，失败数降序 */}
          <div data-testid="error-trend-legend"
               className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
            {legend.map((item) => (
              <span key={item.error_type ?? "unknown"}
                    data-testid={`error-trend-legend-${item.error_type ?? "unknown"}`}
                    className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-destructive/70" />
                <span className="text-destructive">{usageErrorLabel(item.error_type)}</span>
                <span className="tabular-nums text-muted-foreground">
                  {formatNumber(item.failures)}
                </span>
              </span>
            ))}
            <span className="tabular-nums text-muted-foreground">
              {tr("失败合计 {0}", [formatNumber(data.failures)])}
            </span>
            {/* 与失败归因排行对账：趋势只算上游失败，两类非上游失败各自单列。
                同时提醒默认窗口不同（这里 7 天、排行 24 小时），差值多来自窗口。 */}
            <span data-testid="error-trend-disconnect"
                  className="tabular-nums text-muted-foreground">
              {tr("其中客户端断连 {0}（非上游，排行已剔除）",
                   [formatNumber(data.client_disconnect)])}
            </span>
            <span data-testid="error-trend-content-rejected"
                  className="tabular-nums text-muted-foreground">
              {tr("内容拒绝 {0}（不计入趋势失败数，排行仍单列，仅明细保留期内可数）",
                   [formatNumber(data?.content_rejected ?? 0)])}
            </span>
          </div>
        </>
      )}

      {status === "loading" ? null : (
      <Footnote summary={tr("口径说明（失败趋势）")} testId="error-trend-footnote">
        {retentionTr(
          "数据源是小时汇总，永久保留，故可回看超过明细保留期（{0} 天）的失败趋势；",
          retentionDays,
          "数据源是小时汇总，永久保留，故可回看超过明细保留期的失败趋势；")}
        {tr("小时桶没有 request_id，无法判定换号是否救回，因此这里只有失败行数。")}
        {tr("趋势失败数是上游失败合计：客户端断连在小时汇总里仍有行、故已计入其中并单列；内容拒绝在汇总里 requests 记 0、数不回来，故不计入趋势失败数，其单列值改从明细取（仅保留期内可数）。失败归因排行会剔除断连、保留内容拒绝作为独立类型，且默认窗口是最近 24 小时（这里是 7 天）——两块数字不等是可解释的，先对齐时间窗再比对。")}
        {data?.truncated
          ? tr("时间窗超出汇总上限，已截断到 {0} 至 {1}。",
               [formatTime(data.since), formatTime(data.until)])
          : ""}
      </Footnote>
      )}
    </Panel>
  );
}
