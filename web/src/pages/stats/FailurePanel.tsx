/**
 * 失败归因卡片（operator+）：自 `pages/StatsPage.tsx` 原样搬出。
 *
 * 计数条按本批最大值归一（相对长度才有意义）；全 0 时给 1 避免除零。
 */
import { Footnote, Notice, Panel, Table, TableBody, TableCell, TableHead,
  TableHeader, TableRow } from "../../ui";
import { tr } from "../../i18n";
import { ProviderIcon } from "../../components/ProviderIcon";
import { formatNumber, formatTime, usageErrorLabel } from "../../api/display";
import { providerLabel } from "../../api/providers";
import type { StatsDrill } from "../../api/types";
import type { StatsErrorRow } from "../../api/statsErrors";
import { retentionTr, useRetentionDays } from "./retention";

interface FailurePanelProps {
  isOperator: boolean;
  isError: boolean;
  errorRows: StatsErrorRow[];
  /** 窗口内 `client_disconnect` 计数：非上游故障，单列展示、不进排行。
   *
   * 可选只为表达「响应还没到」（加载中 / 无权限）——`StatsErrorsResponse`
   * 里该字段必填，所以这里**不得**用它兜「后端漏发」。
   */
  clientDisconnect?: number;
  onDrill: (next: StatsDrill & { ok?: number }) => void;
}

export function FailurePanel(props: FailurePanelProps) {
  const { isOperator, isError, errorRows, clientDisconnect = 0, onDrill } = props;
  // 明细保留期读后端实时值（管理台可热更），不在文案里写死天数
  const retentionDays = useRetentionDays();
  // 计数条按本批最大值归一（相对长度才有意义）；全 0 时给 1 避免除零
  const maxFailures = Math.max(1, ...errorRows.map((row) => row.failures));
  const barWidth = (failures: number) => Math.round((failures / maxFailures) * 100);
  /** 失败数减去换号救回数 = 未被救回的失败尝试数（rescued 恒 ≤ failures）。 */
  const unrescued = (row: StatsErrorRow) => row.failures - row.rescued;

  return (
    <>
      {/* 失败归因（operator+）：跨用户看「哪里在坏」。点行 → 钻取到该渠道+模型
          的失败明细（ok=0），与下方「请求明细」联动。
          无失败时整张卡不渲染：一张只有「该范围内没有失败请求」的空卡仍占 239px
          （标题栏 + 空态 + 口径说明），而「没有失败」本身就是好消息，不必占版面。
          错误态仍要显示，否则加载失败会被误读成「零失败」。 */}
      {isOperator && (isError || errorRows.length > 0 || clientDisconnect > 0) && (
        <Panel data-testid="error-panel" title={tr("失败归因")} action={
          <span className="text-xs text-muted-foreground">
            {retentionTr("按渠道 / 模型 / 错误类型分组 · 取自逐请求明细（仅 {0} 天）",
                              retentionDays,
                              "按渠道 / 模型 / 错误类型分组 · 取自逐请求明细（保留期见管理台配置）")}
          </span>
        }>
          {isError ? (
            <div data-testid="errors-error">
              <Notice tone="danger">
                {tr("失败归因加载失败，请刷新重试；若刚升级服务，请确认后端已重启加载新端点。")}
              </Notice>
            </div>
          ) : (
            <Table data-testid="error-table" cards>
              <TableHeader>
                <TableRow>
                  <TableHead>{tr("渠道")}</TableHead>
                  <TableHead>{tr("模型")}</TableHead>
                  <TableHead>{tr("错误类型")}</TableHead>
                  <TableHead className="text-right">{tr("失败数")}</TableHead>
                  <TableHead className="text-right">{tr("未救回")}</TableHead>
                  <TableHead className="text-right">{tr("最近失败")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {errorRows.map((row) => (
                  <TableRow
                    key={`${row.provider}/${row.model}/${row.error_type ?? "null"}`}
                    data-testid={`error-row-${row.provider}-${row.model}-${row.error_type ?? "unknown"}`}
                    className="cursor-pointer"
                    tabIndex={0}
                    role="button"
                    aria-label={tr("查看 {0} / {1} 的失败明细", [row.provider, row.model])}
                    onClick={() => onDrill({ provider: row.provider, model: row.model,
                                                ok: 0 })}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        onDrill({ provider: row.provider, model: row.model, ok: 0 });
                      }
                    }}>
                    <TableCell label={tr("渠道")}>
                      <span className="inline-flex items-center gap-1.5">
                        <ProviderIcon provider={row.provider} size={13} />
                        {providerLabel(row.provider)}
                      </span>
                    </TableCell>
                    <TableCell label={tr("模型")} className="max-w-48 truncate" title={row.model}>
                      {row.model}
                    </TableCell>
                    <TableCell label={tr("错误类型")} className="text-destructive">
                      {usageErrorLabel(row.error_type)}
                    </TableCell>
                    <TableCell label={tr("失败数")} className="text-right">
                      <span className="inline-flex items-center gap-2 tabular-nums">
                        <span className="hidden h-1.5 w-16 overflow-hidden rounded-full bg-muted sm:block">
                          <span className="block h-full rounded-full bg-destructive"
                                style={{ width: `${barWidth(row.failures)}%` }} />
                        </span>
                        {formatNumber(row.failures)}
                      </span>
                    </TableCell>
                    {/* 失败数是「尝试」口径：换号成功后失败行照样留着。
                        未救回 = failures − rescued，是未被救回的失败尝试数。 */}
                    <TableCell label={tr("未救回")} className="text-right tabular-nums">
                      <span data-testid={`error-unrescued-${row.provider}-${row.model}-${row.error_type ?? "unknown"}`}
                            className={unrescued(row) > 0 ? "text-destructive" : "text-muted-foreground"}>
                        {formatNumber(unrescued(row))}
                      </span>
                    </TableCell>
                    <TableCell label={tr("最近失败")}
                               className="whitespace-nowrap text-right tabular-nums">
                      {formatTime(row.last_ts)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
          {/* 非上游故障：客户端自己关页面/断连不是「谁最该修」，与错误率告警同口径
              已排除在归因排行之外，这里单列计数（不参与排序、不可钻取）。 */}
          {!isError && clientDisconnect > 0 && (
            <div data-testid="client-disconnect-row"
                 className="mt-2 flex flex-wrap items-baseline justify-between gap-2 rounded-md border border-dashed border-border px-3 py-2 text-xs">
              <span className="font-medium">
                {tr("非上游故障（客户端断连）")}
              </span>
              <span className="tabular-nums text-muted-foreground">
                {tr("失败数 {0}", [formatNumber(clientDisconnect)])}
              </span>
            </div>
          )}
          {/* 来源标注（COD-186）：探测行不被过滤，一次管理台「单测」失败会进本排行。
              常显而非折进 Footnote：口径误读直接导致排障时把单测失败当渠道故障。 */}
          {!isError && (
            <div data-testid="error-probe-source"
                 className="mt-2 text-xs text-muted-foreground">
              {tr("含账号单测失败行（来源标记 system:account_probe）：管理台「单测」按钮的结果也计入本排行，且没有探针维度可拆，排障时不要把一次单测失败当成渠道故障。")}
            </div>
          )}
          <Footnote summary={tr("口径说明（失败数按尝试计）")} testId="error-footnote">
            {tr("窗口缺省为最近 24 小时（与上方时间范围一致时按所选范围统计）；")}
            {tr("未上报错误类型的历史行显示为「失败」。失败数是")}<strong>{tr("尝试")}</strong>{tr("口径：")}
            {tr("换号重试每次上游拒绝都记一行，「未救回」是未被救回的失败尝试数")}
            {tr("（同一请求多次失败会算多次；同请求另有成功行即算救回）。点任意一行可钻取到下方「请求明细」（只看失败）。")}
            {tr("客户端断连已从失败归因中排除：它与上游健康无关，不影响「谁最该修」排行与上游错误率告警。")}
          </Footnote>
        </Panel>
      )}
    </>
  );
}
