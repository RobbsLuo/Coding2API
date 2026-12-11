import { useEffect, useState } from "react";
import { tr } from "../i18n";
import { Download, Receipt } from "lucide-react";
import { api } from "../api/client";
import { formatCompact, formatMoney, formatNumber } from "../api/display";
import type { BillingReport, BillingRow } from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { PageSkeleton } from "../components/PageSkeleton";
import {
  Button,
  EmptyState,
  Metric,
  Notice,
  Panel,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
  Tabs,
} from "../ui";

/** 汇总维度切换：`all` 同时看三张表，其余只看一张（模型维度是后加的）。 */
type BillingDimension = "all" | "user" | "key" | "model";

/** 当前本地月份（`YYYY-MM`）：与服务端默认口径一致（本地时区整月）。 */
function currentMonth(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
}

function percent(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${(value * 100).toFixed(1)}%`;
}

function tokenCell(row: BillingRow): string {
  return `${formatCompact(row.input_tokens)} / ${formatCompact(row.output_tokens)}`;
}

/**
 * 月度账单：按人 / 按 Key / 按模型三套汇总 + CSV / JSONL 导出。
 *
 * 页面只读一次（切月份才重新拉）：账单是结账视图，不是实时看板，加轮询只会
 * 让数字在眼前跳动。原始明细在「用量统计」页，这里不重复做下钻。导出走后端
 * 同一份聚合结果，三个维度共用一批行（`dimension` 列区分），所以导出等于页面。
 */
export function BillingPage() {
  const [month, setMonth] = useState(currentMonth);
  const [dimension, setDimension] = useState<BillingDimension>("all");
  const [report, setReport] = useState<BillingReport | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [exporting, setExporting] = useState<"csv" | "jsonl" | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    api.billing(month)
      .then((data) => {
        if (!cancelled) setReport(data);
      })
      .catch((caught) => {
        if (!cancelled) setError(
          caught instanceof Error ? caught.message : tr("账单加载失败"));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [month]);

  const exportFile = async (format: "csv" | "jsonl") => {
    setExporting(format);
    setNotice(null);
    try {
      const { blob } = await api.billingExport(month, format);
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = `billing-${month}.${format}`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      setNotice(tr("已导出 {0} 的 {1} 账单。", [month, format.toUpperCase()]));
    } catch (caught) {
      setNotice(caught instanceof Error ? tr("导出失败：{0}", [caught.message]) : tr("导出失败。"));
    } finally {
      setExporting(null);
    }
  };

  const totals = report?.totals;
  // 旧后端（未含模型维度）不返回 models：按空数组处理，页面不白屏
  const models = report?.models ?? [];
  const showUsers = dimension === "all" || dimension === "user";
  const showKeys = dimension === "all" || dimension === "key";
  const showModels = dimension === "all" || dimension === "model";
  const dimensionTabs = [
    { value: "all", label: tr("全部") },
    { value: "user", label: tr("按用户") },
    { value: "key", label: tr("按 API Key") },
    { value: "model", label: tr("按模型") },
  ];
  return (
    <div className="space-y-6" data-testid="billing-page">
      <PageHeader
        eyebrow={tr("运维")}
        title={tr("月度账单")}
        icon={<Receipt className="size-4" />}
        description={tr("按用户、API Key 与模型汇总指定月份的请求、token 与成本；可导出 CSV 或 JSONL（三个维度同批行）。")}
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <input
              type="month"
              aria-label={tr("账单月份")}
              data-testid="billing-month"
              value={month}
              onChange={(event) => setMonth(event.target.value || currentMonth())}
              className="h-8 rounded-lg border border-input bg-background px-2.5 text-sm"
            />
            <Button
              size="sm"
              variant="default"
              data-testid="billing-export-csv"
              disabled={exporting !== null}
              onClick={() => void exportFile("csv")}
            >
              <Download className="size-3.5" />{tr("导出 CSV")}
            </Button>
            <Button
              size="sm"
              variant="default"
              data-testid="billing-export-jsonl"
              disabled={exporting !== null}
              onClick={() => void exportFile("jsonl")}
            >
              <Download className="size-3.5" />{tr("导出 JSONL")}
            </Button>
          </div>
        }
      />

      {notice && <Notice tone="muted">{notice}</Notice>}
      {error && <Notice tone="danger">{error}</Notice>}
      {/* 维度切换：默认「全部」= 三张表同时看（与加模型维度前一致） */}
      <Tabs
        value={dimension}
        options={dimensionTabs}
        onChange={(value) => setDimension(value as BillingDimension)}
        testId="billing-dimension"
        compact
      />
      {loading && <PageSkeleton rows={3} />}

      {!loading && report && (
        <>
          {/* 汇总 KPI 复用 ui 的 Metric，与「用量统计」页同一套字号/内边距，
              不再手拼 Panel，否则两页的 KPI 卡高矮与字号对不上。
              hint 只写数据能支撑的事实（totals 没有 ok_count，不编造「成功 N」）。 */}
          <div
            className="grid grid-cols-2 gap-3 lg:grid-cols-4"
            data-testid="billing-totals"
          >
            <Metric label={tr("请求数")} value={formatNumber(totals?.requests)} />
            <Metric
              label={tr("输入 / 输出 token")}
              value={`${formatCompact(totals?.input_tokens)} / ${formatCompact(totals?.output_tokens)}`}
            />
            <Metric
              label={tr("成本（人民币）")}
              value={formatMoney(totals?.cost_cny)}
              hint={tr("美元 {0}", [formatMoney(totals?.cost_usd, "USD")])}
            />
            <Metric label={tr("成功率")} value={percent(totals?.success_rate)} />
          </div>

          {showUsers && (
          <Panel title={tr("按用户")} data-testid="billing-users">
            {report.users.length === 0 ? (
              <EmptyState title={tr("该月没有请求记录")} description={tr("换一个月，或确认明细是否已过保留期。")} />
            ) : (
              <Table cards>
                <TableHeader>
                  <TableRow>
                    <TableHead>{tr("用户")}</TableHead>
                    <TableHead className="text-right">{tr("请求")}</TableHead>
                    <TableHead className="text-right">{tr("成功")}</TableHead>
                    <TableHead className="text-right">{tr("输入 / 输出 token")}</TableHead>
                    <TableHead className="text-right">{tr("成本")}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {report.users.map((row) => (
                    <TableRow key={row.username ?? "-"}>
                      <TableCell label={tr("用户")}>{row.username ?? "—"}</TableCell>
                      <TableCell label={tr("请求")} className="text-right">{formatNumber(row.requests)}</TableCell>
                      <TableCell label={tr("成功")} className="text-right">{formatNumber(row.ok_count)}</TableCell>
                      <TableCell label={tr("输入 / 输出 token")} className="text-right">{tokenCell(row)}</TableCell>
                      <TableCell label={tr("成本")} className="text-right">{formatMoney(row.cost_cny)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </Panel>
          )}

          {showKeys && (
          <Panel title={tr("按 API Key")} data-testid="billing-keys">
            {report.keys.length === 0 ? (
              <EmptyState title={tr("该月没有带 Key 的请求")}
                description={tr("按 Key 聚合来自全维度小时汇总（永久保留），仅老库未回填的月份为空。")} />
            ) : (
              <Table cards>
                <TableHeader>
                  <TableRow>
                    <TableHead>Key</TableHead>
                    <TableHead>{tr("归属用户")}</TableHead>
                    <TableHead className="text-right">{tr("请求")}</TableHead>
                    <TableHead className="text-right">{tr("输入 / 输出 token")}</TableHead>
                    <TableHead className="text-right">{tr("成本")}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {report.keys.map((row) => (
                    <TableRow key={row.api_key_id ?? "-"}>
                      <TableCell label="Key">
                        {row.key_name || (row.api_key_id ?? "").slice(0, 12) || "—"}
                      </TableCell>
                      <TableCell label={tr("归属用户")}>{row.username ?? "—"}</TableCell>
                      <TableCell label={tr("请求")} className="text-right">{formatNumber(row.requests)}</TableCell>
                      <TableCell label={tr("输入 / 输出 token")} className="text-right">{tokenCell(row)}</TableCell>
                      <TableCell label={tr("成本")} className="text-right">{formatMoney(row.cost_cny)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </Panel>
          )}

          {/* 模型维度：按请求实际使用的模型分组，未知 / 缺失归入 unknown 单行 */}
          {showModels && (
          <Panel title={tr("按模型")} data-testid="billing-models">
            {models.length === 0 ? (
              <EmptyState title={tr("该月没有按模型的请求")}
                description={tr("模型维度与按人同口径（同一账期、同一探测排除），未识别模型归入 unknown。")} />
            ) : (
              <Table cards>
                <TableHeader>
                  <TableRow>
                    <TableHead>{tr("模型")}</TableHead>
                    <TableHead className="text-right">{tr("请求")}</TableHead>
                    <TableHead className="text-right">{tr("成功")}</TableHead>
                    <TableHead className="text-right">{tr("输入 / 输出 token")}</TableHead>
                    <TableHead className="text-right">{tr("成本")}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {models.map((row) => (
                    <TableRow key={row.model ?? "unknown"}>
                      <TableCell label={tr("模型")}>{row.model || "unknown"}</TableCell>
                      <TableCell label={tr("请求")} className="text-right">{formatNumber(row.requests)}</TableCell>
                      <TableCell label={tr("成功")} className="text-right">{formatNumber(row.ok_count)}</TableCell>
                      <TableCell label={tr("输入 / 输出 token")} className="text-right">{tokenCell(row)}</TableCell>
                      <TableCell label={tr("成本")} className="text-right">{formatMoney(row.cost_cny)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </Panel>
          )}
        </>
      )}
    </div>
  );
}
