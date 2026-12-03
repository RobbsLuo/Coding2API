/**
 * 分组统计：四维度表格 + 分位档切换 + 口径说明（自 `pages/StatsPage.tsx` 原样搬出）。
 *
 * 分组键列名、行数据、排序状态都由页面传入：维度切换会换一个查询，
 * 取数仍在页面（各维度 hook 的 enabled 依赖同一份判断）。
 */
import { Empty, Footnote, Panel, Table, TableBody, TableCell, TableHeader,
  TableRow, Tabs } from "../../ui";
import { tr } from "../../i18n";
import { Tip } from "../../components/Tip";
import { ProviderIcon } from "../../components/ProviderIcon";
import { SortableHead } from "../../components/SortableHead";
import { SortMenuHead } from "../../components/SortMenuHead";
import {
  formatAssumedCacheRate,
  formatCacheRate,
  formatCompact,
  formatCredit,
  formatLatency,
  formatMoney,
  formatNumber,
  formatSpeed,
  formatSpeedPair,
} from "../../api/display";
import { providerLabel } from "../../api/providers";
import type { StatsDrill } from "../../api/types";
import {
  GROUP_AVG_LATENCY_COLUMNS,
  GROUP_REQUEST_COLUMNS,
  GROUP_TOKEN_COLUMNS,
  PERCENTILE_TABS,
  SPEED_COLUMNS,
  type GroupDimension,
  type GroupRow,
  type Percentile,
  type StatsSortState,
} from "./constants";
import { credentialCellLabel } from "./cells";
import { retentionText, useRetentionDays } from "./retention";

interface GroupStatsPanelProps {
  groupDimension: string;
  groupDimensions: readonly GroupDimension[];
  onGroupDimensionChange: (value: string) => void;
  percentile: Percentile;
  onPercentileChange: (value: string) => void;
  groupSort: StatsSortState;
  group: GroupDimension;
  groupRows: GroupRow[];
  onDrill: (next: StatsDrill) => void;
}

export function GroupStatsPanel(props: GroupStatsPanelProps) {
  const {
    groupDimension, groupDimensions, onGroupDimensionChange,
    percentile, onPercentileChange, groupSort, group, groupRows, onDrill,
  } = props;
  const groupKey = group.groupKey;
  const groupLabel = group.label2;
  // 保留期由后端下发（管理台可热更）：写死天数会让界面承诺与实际裁剪分叉
  const retentionDays = useRetentionDays();
  return (
    <Panel title={tr("分组统计")} action={
      <Tabs
        value={groupDimension}
        options={groupDimensions.map(({ value, label }) => ({ value, label }))}
        onChange={onGroupDimensionChange}
        testId="group-tabs"
      />
    }>
      {/* 分位档切换：四档后端一次算好，这里只决定展示哪一档（避免四列撑爆表头） */}
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <span className="text-xs text-muted-foreground">{tr("延迟分位")}</span>
        <Tabs value={percentile} options={PERCENTILE_TABS}
              onChange={(value) => onPercentileChange(value as Percentile)}
              testId="percentile-tabs" compact />
        <span className="text-xs text-muted-foreground">
          {tr(retentionText("取自逐请求明细（仅 {0} 天），只统计成功请求", retentionDays,
                            "取自逐请求明细（保留期见管理台配置），只统计成功请求"))}
        </span>
      </div>
      {groupRows.length === 0 ? (
        <Empty data-testid="no-group-stats">{tr("该范围内没有请求")}</Empty>
      ) : (
        <Table data-testid="group-table" cards>
          <TableHeader>
            <TableRow>
              <SortableHead label={group.value === "provider" ? tr("渠道") : groupLabel}
                            columnKey="group" active={groupSort.sort === "group"}
                            direction={groupSort.order} onToggle={groupSort.toggle}
                            testId="sort-group" />
              <SortMenuHead label={tr("请求")} options={[...GROUP_REQUEST_COLUMNS]}
                            activeKey={groupSort.sort} direction={groupSort.order}
                            onToggle={groupSort.toggle} testId="group-sort-requests" />
              <SortableHead label="Credit" columnKey="credit"
                            active={groupSort.sort === "credit"} direction={groupSort.order}
                            onToggle={groupSort.toggle} align="right" testId="sort-credit" />
              <SortableHead label={tr("成本")} columnKey="cost_cny"
                            active={groupSort.sort === "cost_cny"} direction={groupSort.order}
                            onToggle={groupSort.toggle} align="right" testId="sort-cost_cny" />
              {/* Token 合并列：输入 / 输出 · 命中率，悬停展开命中 token。
                  列头下拉仍可分别按输入 / 输出 / 命中排序。 */}
              <SortMenuHead label="Token" options={[...GROUP_TOKEN_COLUMNS]}
                            activeKey={groupSort.sort} direction={groupSort.order}
                            onToggle={groupSort.toggle} testId="group-sort-token" />
              {/* 速度合并列：正文 / 总产出（含思考）——同分母（生成时间总和，
                  读明细、仅保留期内的明细），分子不同：正文贴近屏幕上看到的刷新速度，
                  总产出含思考 token（思考成批快速吐出，数字会明显更高）。无首字
                  数据时回落估算并标 ≈。列头下拉可分别按两个分子排序。 */}
              <SortMenuHead label={tr("速度")} options={[...SPEED_COLUMNS]}
                            activeKey={groupSort.sort} direction={groupSort.order}
                            onToggle={groupSort.toggle} testId="group-sort-speed" />
              {/* 延迟两列：均值读小时汇总（与总览同口径），分位读明细表（仅保留期）。
                  两套口径各自合并成一列，靠表尾说明与悬停文案区分。 */}
              <SortMenuHead label={tr("平均延迟")} options={[...GROUP_AVG_LATENCY_COLUMNS]}
                            activeKey={groupSort.sort} direction={groupSort.order}
                            onToggle={groupSort.toggle} testId="group-sort-avg-latency" />
              <SortMenuHead label={tr("{0} 延迟", [percentile.toUpperCase()])}
                            options={[
                              { key: `${percentile}_latency_ms`,
                                label: tr("{0} 耗时", [percentile.toUpperCase()]) },
                              { key: `${percentile}_ttfb_ms`,
                                label: tr("{0} 首字", [percentile.toUpperCase()]) },
                            ]}
                            activeKey={groupSort.sort} direction={groupSort.order}
                            onToggle={groupSort.toggle}
                            testId={`group-sort-${percentile}-latency`} />
            </TableRow>
          </TableHeader>
          <TableBody>
            {groupRows.map((row) => {
              // 点行 = 钻取到该维度的明细；分组键 → 明细过滤字段的映射：
              // provider/model/credential_id 直接同名，用户维度走作用域 username
              const keyValue = String(row[groupKey]);
              // 命中率分母只含「上报过缓存」的请求（cached_input_tokens）；
              // 老接口没有该字段时才回落到总输入。null 命中 = 未上报 → 显示 —，
              // 但后端给了该渠道的校准命中率（cache_rate_assumed）时显示 ≈ 值。
              const cacheRate = row.cached_tokens === null
                && row.cache_rate_assumed !== null
                && row.cache_rate_assumed !== undefined
                ? formatAssumedCacheRate(row.cache_rate_assumed)
                : formatCacheRate(
                  row.cached_tokens,
                  row.cached_input_tokens ?? row.input_tokens,
                );
              const cacheHitText = row.cached_tokens === null
                && row.cache_rate_assumed !== null
                && row.cache_rate_assumed !== undefined
                ? `≈${formatCompact(Math.round(row.input_tokens * row.cache_rate_assumed))}`
                : formatCompact(row.cached_tokens);
              const cachePartial =
                row.cached_tokens !== null
                && row.cached_input_tokens !== null
                && row.cached_input_tokens !== undefined
                && row.cached_input_tokens < row.input_tokens;
              const next: StatsDrill = group.value === "user"
                ? { username: keyValue }
                : group.value === "provider" ? { provider: keyValue }
                  : group.value === "model" ? { model: keyValue }
                    : { credential_id: keyValue };
              return (
              <TableRow key={keyValue}
                        data-testid={`group-row-${keyValue}`}
                        className="cursor-pointer"
                        tabIndex={0}
                        role="button"
                        aria-label={tr("查看 {0} 的请求明细", [keyValue])}
                        onClick={() => onDrill(next)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" || event.key === " ") {
                            event.preventDefault();
                            onDrill(next);
                          }
                        }}>
                <TableCell label={group.value === "provider" ? tr("渠道") : groupLabel}
                           className="max-w-48 truncate"
                           title={groupKey === "credential_id"
                             ? (row.credential_id ?? undefined)
                             : keyValue}>
                  {groupKey === "provider" ? (
                    <span className="inline-flex items-center gap-1.5">
                      <ProviderIcon provider={String(row.provider)} size={13} />
                      {providerLabel(String(row.provider))}
                    </span>
                  ) : groupKey === "credential_id" ? (
                    // 渠道 icon + 凭证名：与请求明细的凭证列同口径
                    <span className="inline-flex items-center gap-1.5">
                      <ProviderIcon provider={String(row.provider)} size={13} />
                      {credentialCellLabel(row.credential_name, row.credential_id)}
                    </span>
                  ) : (
                    keyValue
                  )}
                </TableCell>
                {/* 请求合并列：默认「请求数 · 成功率」，悬停补成功数。
                    成功率 = 成功 ÷ 请求，请求数为 0 时给 —（不渲染 0% 冒充数据）。 */}
                <TableCell label={tr("请求")} className="text-right">
                  <Tip content={tr("请求 {0}", [formatNumber(row.requests)])
                    + tr(" · 成功 {0}", [formatNumber(row.ok_count)])
                    + ` · ${tr("成功率")} ${row.requests > 0
                      ? `${((row.ok_count / row.requests) * 100).toFixed(1)}%`
                      : "—"}`}>
                    <span className="tabular-nums">
                      {formatNumber(row.requests)}
                      <span className="text-muted-foreground" data-testid="group-success-rate">
                        {" · "}{row.requests > 0
                          ? `${((row.ok_count / row.requests) * 100).toFixed(1)}%`
                          : "—"}
                      </span>
                    </span>
                  </Tip>
                </TableCell>
                <TableCell label="Credit" className="text-right tabular-nums">
                  {formatCredit(row.credit, row.credit_estimated)}
                </TableCell>
                <TableCell label={tr("成本")} className="text-right tabular-nums"
                           title={tr("美元 {0}", [formatMoney(row.cost_usd, "USD")])}>
                  {formatMoney(row.cost_cny, "CNY")}
                </TableCell>
                <TableCell label="Token" className="text-right"
                           data-testid="group-token">
                  <Tip content={
                    tr("输入 {0}", [formatCompact(row.input_tokens)])
                    + tr(" · 输出 {0}", [formatCompact(row.output_tokens)])
                    + tr(" · 命中 {0}", [cacheHitText])
                    + (row.cached_tokens === null
                      ? (row.cache_rate_assumed !== null
                        && row.cache_rate_assumed !== undefined
                        ? tr("（上游未上报，按校准命中率推算 ≈）")
                        : tr("（上游未上报缓存字段）"))
                      : "")
                    + (cachePartial ? tr(" · 命中率按已上报请求计算") : "")
                  }>
                    <span className="tabular-nums">
                      {formatCompact(row.input_tokens)} / {formatCompact(row.output_tokens)}
                      <span className="text-muted-foreground" data-testid="group-cache-rate">
                        {" · "}{cacheRate}
                      </span>
                    </span>
                  </Tip>
                </TableCell>
                {/* 速度合并列：正文 / 总产出；无合格样本整格 —（估算口径前置 ≈）。
                    正文为 0（整段输出都是思考）时正文侧显示 —，不拿 0 冒充速度。 */}
                <TableCell label={tr("速度")} className="text-right tabular-nums"
                           data-testid="group-tps">
                  <Tip content={row.tps === null && row.tps_visible === null
                    ? tr("该组没有产出了 token 的成功请求，或生成窗口不可测，不计算速度")
                    : tr("正文 {0}", [formatSpeed(row.tps_visible, row.tps_estimated)])
                      + tr(" · 总产出（含思考）{0}", [formatSpeed(row.tps, row.tps_estimated)])}>
                    <span>{formatSpeedPair(row.tps_visible, row.tps, row.tps_estimated)}</span>
                  </Tip>
                </TableCell>
                {/* 延迟两列：均值与分位都只算成功请求；无成功请求显示 — */}
                <TableCell label={tr("平均延迟")} className="text-right"
                           data-testid="group-avg-latency">
                  <Tip content={tr("平均耗时 {0}", [formatLatency(row.avg_latency_ms)])
                    + tr(" · 平均首字 {0}", [formatLatency(row.avg_ttfb_ms)])}>
                    <span className="tabular-nums">
                      {formatLatency(row.avg_latency_ms)}
                      <span className="text-muted-foreground" data-testid="group-avg-ttfb">
                        {" / "}{formatLatency(row.avg_ttfb_ms)}
                      </span>
                    </span>
                  </Tip>
                </TableCell>
                <TableCell label={tr("{0} 延迟", [percentile.toUpperCase()])} className="text-right"
                           data-testid={`group-${percentile}-latency`}>
                  <Tip content={tr("{0} 耗时 ", [percentile.toUpperCase()])
                    + `${formatLatency(row[`${percentile}_latency_ms`])}`
                    + tr(" · {0} 首字 ", [percentile.toUpperCase()])
                    + `${formatLatency(row[`${percentile}_ttfb_ms`])}`}>
                    <span className="tabular-nums">
                      {formatLatency(row[`${percentile}_latency_ms`])}
                      <span className="text-muted-foreground"
                            data-testid={`group-${percentile}-ttfb`}>
                        {" / "}{formatLatency(row[`${percentile}_ttfb_ms`])}
                      </span>
                    </span>
                  </Tip>
                </TableCell>
              </TableRow>
              );
            })}
          </TableBody>
        </Table>
      )}
      <Footnote summary={tr("口径说明（数据源 · 延迟 · 速度）")} testId="group-footnote">
        <p>
          {groupKey === "credential_id"
            ? tr(retentionText(
              "凭证分组取自逐请求明细（仅保留 {0} 天），无凭证的预热失败等请求不计入。",
              retentionDays,
              "凭证分组取自逐请求明细（保留期见管理台配置），无凭证的预热失败等请求不计入。"))
            : tr("各维度数据源为小时汇总（永久保留），最近 5 分钟内的请求可能尚未计入。")}
{" "}{tr("点任意一行可钻取到下方「请求明细」。")}
        </p>
        {/* 延迟列的两套口径必须写明：均值永久、分位只覆盖保留期，
            混在同一行里不说明会被读成「同一个范围」。 */}
        <p>
          {tr("延迟列只统计成功请求。平均耗时 / 平均首字取自小时汇总（与总览卡片同口径）；")}
          {tr("分位为第 P50/P90/P95/P99 百分位（向上取整名次，默认 P95），取自逐请求明细，")}
          {tr(retentionText(
            "只覆盖最近 {0} 天。速度列两个分子分母相同（生成时间总和，不是逐条平均），正文",
            retentionDays,
            "只覆盖管理台配置的保留期。速度列两个分子分母相同（生成时间总和，不是逐条平均），正文"))}
          {tr("token（output − reasoning）贴近屏幕上看到的刷新速度，总产出 token（含思考）")}
          {tr("含思考成批吐出的部分；成功请求只要有产出就计入（不设输出量下限），并剔除生成")}
          {tr("窗口 &lt;200ms 或单条 &gt;1000 tok/s 的样本——那是上游把内容攒成一批吐出、生成")}
          {tr("时长根本不可测，不是「很快」。无首字数据时按端到端耗时估算（同样不设输出门槛，")}
          {tr(retentionText("分母含首字等待，前置 ≈），同样取自逐请求明细（仅 {0} 天）。",
                            retentionDays,
                            "分母含首字等待，前置 ≈），同样取自逐请求明细（保留期见管理台配置）。"))}
        </p>
      </Footnote>
    </Panel>
  );
}
