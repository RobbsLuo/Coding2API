import { useEffect, useState } from "react";
import { tr } from "../i18n";
import { Ban, Boxes, RefreshCw, Search } from "lucide-react";
import { useSessionContext } from "../Layout";
import {
  useBlockModel,
  useModelCatalogPage,
  useModelProbes,
  useProbeAccountModel,
  useProbeModel,
  useSetProbeManual,
} from "../api/modelExtrasHooks";
import { useCredentials } from "../api/hooks";
import { ApiError } from "../api/client";
import {
  probeStateLabel,
  type AccountProbeResult,
  type ModelCatalogRow,
  type ModelListDegraded,
  type ModelProbeRow,
} from "../api/modelExtras";
import {
  formatAgo,
  formatCompact,
  formatNumber,
  formatTime,
} from "../api/display";
import { PageHeader } from "../components/PageHeader";
import { PageSkeleton } from "../components/PageSkeleton";
import { Pagination } from "../components/Pagination";
import { SortableHead } from "../components/SortableHead";
import { ColumnHint, LongTextTip } from "../components/Tip";
import { ToastViewport, useToasts } from "../components/Toast";
import { useSort } from "../hooks/useSort";
import { DEFAULT_PAGE_SIZE } from "../lib/constants";
import {
  Badge,
  Button,
  Checkbox,
  Empty,
  Input,
  Label,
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
import type { Credential, ModelCatalogEntry } from "../api/types";

/** 币种切换：价格原始单位是 USD / 百万 token，成本展示以人民币为主，两者都提供。 */
type Currency = "USD" | "CNY";

const CURRENCIES = () => [
  { value: "USD", label: tr("美元") },
  { value: "CNY", label: tr("人民币") },
];

/** 单价格式化：刊例价量级跨度大（0.02 ~ 数十），保留最多 4 位小数。 */
function formatUnitPrice(
  value: number | null,
  currency: Currency,
  rate: number,
): string {
  if (value === null) return "—";
  const converted = currency === "CNY" ? value * rate : value;
  const symbol = currency === "CNY" ? "¥" : "$";
  return `${symbol}${converted.toLocaleString("zh-CN", { maximumFractionDigits: 4 })}`;
}

/** 上游模态取值 → 界面文案（未知取值原样回显，上游加值前端不炸）。 */
function modalityLabel(item: string): string {
  switch (item) {
    case "text": return tr("文本");
    case "image": return tr("图片");
    case "audio": return tr("音频");
    case "video": return tr("视频");
    case "file": return tr("文件");
    // PDF 两种语言同形，但仍走 tr：词典里就是它本身
    case "pdf": return tr("PDF");
    default: return item;
  }
}

function modalityText(items: string[]): string {
  if (items.length === 0) return "—";
  return items.map(modalityLabel).join(" · ");
}

/** 能力标签：只列具备的能力；一个都没有时返回空数组（页面显示 —）。 */
function capabilities(row: ModelCatalogEntry): string[] {
  const items: string[] = [];
  if (row.reasoning) items.push(tr("推理"));
  if (row.tool_call) items.push(tr("工具调用"));
  if (row.attachment) items.push(tr("附件"));
  if (row.structured_output) items.push(tr("结构化输出"));
  if (row.open_weights) items.push(tr("开放权重"));
  return items;
}

/** 上下文 / 输出上限：两者都缺显示 —，各占一行（表头「上下文 / 输出」对应上行 / 下行）。 */
function limitLine(value: number | null): string {
  return value === null ? "—" : formatCompact(value);
}

/**
 * 能力分一行：智 / 编 / 智体三项各占一行，缺失的那项显示 —。
 *
 * 与表头「能力分」对应（三行结构同「上下文 / 输出」）。整块没有分时只显示一个
 * 居中的 —：OpenRouter 收录数百条目，其中多数没有第三方成绩，逐个渲染
 * 三个 — 会让这一列显得很吵。
 */
function benchmarkLine(row: ModelCatalogEntry) {
  const b = row.benchmarks;
  if (!b) return <div className="text-muted-foreground">—</div>;
  const score = (value: number | undefined): string =>
    value === undefined ? "—" : value.toLocaleString("zh-CN");
  return (
    <div title={tr("Artificial Analysis 指数（智能 / 编程 / 智能体），非本服务实测")}>
      <div>{tr("智")} {score(b.intelligence_index)}</div>
      <div className="text-muted-foreground">{tr("编")} {score(b.coding_index)}</div>
      <div className="text-muted-foreground">{tr("体")} {score(b.agentic_index)}</div>
    </div>
  );
}

/**
 * 可用性单元格：窗口内失败次数 + 最后失败时刻 + 「加入黑名单」按钮。
 *
 * 没有失败记录时显示 —（「没数据」不等于「确认健康」，与后端 `suspected`
 * 字段同口径）。已命中当前黑名单的行只显示「已屏蔽」，按钮置灰——重复点击
 * 不会产生新的审计记录，只会让用户误以为操作没生效。
 */
function AvailabilityCell({
  row,
  windowDays,
  busy,
  onBlock,
  credentials,
  probeCredentialId,
  onPickCredential,
  probing,
  onProbe,
  probeResult,
}: {
  row: ModelCatalogRow;
  windowDays: number;
  busy: boolean;
  onBlock: () => void;
  /** 可选账号（已按该模型「哪些渠道能提供」过滤，标签仍带渠道前缀）。 */
  credentials: Credential[];
  probeCredentialId: string;
  onPickCredential: (credentialId: string) => void;
  probing: boolean;
  onProbe: (model: string, credentialId: string) => void;
  probeResult?: AccountProbeResult;
}) {
  const suspected = row.suspected;
  // 探测目标名：疑似下线行用网关侧名（聚合里的名），否则用目录 id。
  const probeModel = suspected?.model ?? row.id;
  // 账号下拉只列「当前渠道真能提供这个模型」的凭证（后端 `providers`）：
  // 选别的渠道的号必然 404（该渠道目录里没有这个模型），不如直接不列。
  // 字段缺失（老后端 / 尚未装配目录）时退回全量，保持可用。
  const credentialsHere = row.providers === undefined
    ? credentials
    : credentials.filter((item) => row.providers!.includes(item.provider));
  // 选中值必须落在候选列表里：换了行 / 换了筛选后不能留住一个不存在的选项。
  const picked = credentialsHere.some((item) => item.id === probeCredentialId)
    ? probeCredentialId
    : credentialsHere[0]?.id ?? "";
  return (
    <div className="space-y-1">
      {suspected ? (
        <div data-testid={`model-availability-${row.id}`}>
          <div className="flex flex-wrap items-center gap-1">
            <Badge tone="warn" dot>
              {tr("近 {0} 天失败 {1} 次", [windowDays, suspected.failures])}
            </Badge>
            {suspected.blocked && <Badge tone="muted">{tr("已屏蔽")}</Badge>}
          </div>
          <div className="text-muted-foreground" title={tr("最后一次失败的请求时刻")}>
            {suspected.provider} · {formatTime(suspected.last_failed_at)}
          </div>
          <Button
            variant="default"
            size="sm"
            data-testid={`model-block-${row.id}`}
            disabled={busy || suspected.blocked}
            title={suspected.blocked
              ? tr("该模型已命中当前黑名单")
              : tr("把 {0} 追加进 MODEL_BLOCKLIST（走设置写接口，记审计）", [suspected.model])}
            onClick={onBlock}
          >
            <Ban className="size-3" />
            {tr("加入黑名单")}
          </Button>
        </div>
      ) : (
        <span className="text-muted-foreground">—</span>
      )}
      {/* 单测：逐行选号 + 真出网一次，就地显示 error_type 与延迟。 */}
      <div className="space-y-1 border-t pt-1">
        <select
          className="w-full rounded border bg-transparent px-1 py-0.5 text-xs"
          data-testid={`model-probe-credential-${row.id}`}
          value={picked}
          disabled={credentialsHere.length === 0}
          title={tr("选择要单测的账号")}
          onChange={(event) => onPickCredential(event.target.value)}
        >
          {credentialsHere.length === 0 ? (
            <option value="">{tr("该模型暂无可单测渠道")}</option>
          ) : (
            credentialsHere.map((item) => (
              <option key={item.id} value={item.id}>
                {`${item.provider} · ${item.nickname || item.id.slice(0, 8)}`}
              </option>
            ))
          )}
        </select>
        <Button
          variant="default"
          size="sm"
          data-testid={`model-probe-account-${row.id}`}
          disabled={probing || picked === ""}
          title={tr("用该账号发一次单轮非流式请求（超时 20s、不重试），结果写失败聚合")}
          onClick={() => onProbe(probeModel, picked)}
        >
          <RefreshCw className={`size-3 ${probing ? "animate-spin" : ""}`} />
          {probing ? tr("单测中…") : tr("单测")}
        </Button>
        {probeResult && (
          <div
            className="text-xs break-all"
            data-testid={`model-probe-result-${row.id}`}
            title={probeResult.message}
          >
            <Badge tone={probeResult.ok ? "ok" : "danger"} dot>
              {probeResult.ok
                ? tr("通 · {0}ms", [probeResult.latency_ms])
                : tr("{0} · {1}ms", [probeResult.error_type || tr("失败"),
                                      probeResult.latency_ms])}
            </Badge>
            {probeResult.upstream_status !== null && (
              <span className="ml-1 text-muted-foreground">
                HTTP {probeResult.upstream_status}
              </span>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * 探活面板：只有「仍被 blocked 负缓存锁住」或「探过」的 (渠道, 模型) 才出现。
 *
 * 独立成块而不并进目录行：目录是 OpenRouter 的模型 id（`z-ai/glm-5.3`），
 * 负缓存与探活是网关侧名（`glm-5.3`），两边要靠后端的 `model_match` 才能对上。
 * 前端自己复刻那套规则（同义词、尾缀、版本号点/连字符互换）必然会漂移，
 * 与其显示错行，不如各列各的——探活表的行本来就是可直接操作的对象。
 *
 * 三态措辞刻意区分「确认不可用」与「无法判定」：后者（额度 / 限流 / 超时）
 * 不构成下线证据，页面不能让用户误读成「这个模型坏了」。
 */
function ProbePanel({
  rows,
  degraded,
  loading,
  error,
  busy,
  onProbe,
  onManual,
}: {
  rows: ModelProbeRow[];
  degraded: ModelListDegraded[];
  loading: boolean;
  error: boolean;
  busy: boolean;
  onProbe: (row: ModelProbeRow) => void;
  onManual: (row: ModelProbeRow) => void;
}) {
  const locked = rows.filter((row) => row.credentials > 0).length;
  return (
    <Panel title={tr("主动探活")}>
      <p className="text-xs text-muted-foreground">
        {tr("探两类 (渠道, 模型)：仍被「该后端无此模型」负缓存锁住的，以及已判死的。成功即清负缓存、模型立刻回到池子；上游明确说没这个模型才算失败；额度 / 限流 / 网络一律「无法判定」，不禁用。判死即从模型列表摘掉且没有到期时间，复探成功是唯一恢复入口。")}
      </p>
      {degraded.length > 0 && (
        <div className="mt-2 space-y-1" data-testid="model-list-degraded">
          <Notice tone="warn">
            {/* 整段包一层 span：ShadAlert 是 grid 容器，多个子元素会被拆成多行 */}
            <span>
              {tr("以下渠道的动态模型拉取一直失败，当前列表用的是")}
              <strong className="font-semibold">{tr("内置静态表")}</strong>
              {tr("（可能缺少上游新模型）：")}
            </span>
          </Notice>
          <ul className="text-xs text-muted-foreground">
            {degraded.map((item) => (
              <li key={item.provider} className="break-all">
                <span className="font-mono">{item.provider}</span>
                {item.failures > 0 && tr(" · 连续 {0} 次", [item.failures])}
                {item.reason && ` · ${item.reason}`}
              </li>
            ))}
          </ul>
        </div>
      )}
      {error ? (
        <div data-testid="model-probe-error">
          <Notice tone="danger">{tr("探活记录加载失败，请刷新重试。")}</Notice>
        </div>
      ) : loading ? (
        <Empty data-testid="model-probe-loading">{tr("正在读取探活记录…")}</Empty>
      ) : rows.length === 0 ? (
        <Empty data-testid="model-probe-empty">
          {tr("当前没有被负缓存锁住的模型，也没有判死 / 探活记录")}
        </Empty>
      ) : (
        <div className="space-y-2">
          <div className="text-xs text-muted-foreground" data-testid="model-probe-summary">
            {tr("共 {0} 个 · 仍被负缓存 {1} 个", [rows.length, locked])}
          </div>
          <Table cards>
            <TableHeader>
              <TableRow>
                <TableHead>{tr("渠道 / 模型")}</TableHead>
                <TableHead>{tr("探活结论")}</TableHead>
                <TableHead>{tr("负缓存")}</TableHead>
                <TableHead>{tr("最近探活")}</TableHead>
                <TableHead>{tr("操作")}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => {
                const key = `${row.provider}-${row.model}`;
                const manual = row.manual !== "";
                return (
                  <TableRow key={key} data-testid={`probe-row-${key}`}>
                    <TableCell label={tr("渠道 / 模型")} className="text-xs">
                      <div className="font-mono break-all">{row.model}</div>
                      <div className="text-muted-foreground">{row.provider}</div>
                    </TableCell>
                    <TableCell label={tr("探活结论")} className="text-xs">
                      <div className="flex flex-wrap items-center gap-1">
                        <Badge tone={row.state === "ok" ? "ok"
                          : row.state === "failed" ? "danger" : "muted"}
                          dot>
                          {tr("探活 · {0}", [probeStateLabel(row.state)])}
                        </Badge>
                        {manual && <Badge tone="muted">{tr("人工接管")}</Badge>}
                      </div>
                      {row.state === "failed" && row.failures > 0 && (
                        <div className="text-muted-foreground">
                          {tr("连续失败 {0} 次", [row.failures])}
                        </div>
                      )}
                    </TableCell>
                    <TableCell label={tr("负缓存")} className="text-xs">
                      {row.credentials > 0 ? (
                        <span title={tr("仍被 blocked 负缓存避让的号数 · 最晚到期时刻")}>
                          {tr("{0} 号 · 至 {1}", [row.credentials, formatTime(row.until)])}
                        </span>
                      ) : (
                        <span className="text-muted-foreground">{tr("无")}</span>
                      )}
                    </TableCell>
                    <TableCell label={tr("最近探活")} className="text-xs">
                      {/* 整格包一层：卡片模式下 td 是 flex 横排，时间 / 错误各自成
                          子项会被压成逐字折行（日期列只剩 10px 宽） */}
                      <div className="min-w-0 space-y-1">
                        {row.last_probe_at ? (
                          <>
                            <div title={formatTime(row.last_probe_at)}>
                              {formatAgo(row.last_probe_at)}
                            </div>
                            {row.last_ok_at > 0 && (
                              <div className="text-muted-foreground">
                                {tr("上次成功 {0}", [formatAgo(row.last_ok_at)])}
                              </div>
                            )}
                          </>
                        ) : (
                          <span className="text-muted-foreground">{tr("未探过")}</span>
                        )}
                        {row.last_error && (
                          // 错误摘要可能很长（上游原文，常是带转义引号的 JSON）：
                          // 限宽两行折行 + break-words（单词优先断行，超长 token 也
                          // 会断），完整原文走 title 与悬浮层。不折行会把整列撑宽、
                          // 挤掉右侧操作列，故保留 truncate 兜底（单行），窄屏卡片
                          // 模式也不会横向溢出。
                          <LongTextTip content={row.last_error}>
                            <div
                              className="max-w-[16rem] truncate whitespace-normal break-words text-muted-foreground line-clamp-2"
                              title={row.last_error}
                              data-testid={`probe-error-${key}`}
                            >
                              {row.last_error}
                            </div>
                          </LongTextTip>
                        )}
                      </div>
                    </TableCell>
                    <TableCell label={tr("操作")} className="text-xs">
                      <div className="flex flex-wrap gap-1">
                        <Button
                          variant="default"
                          size="sm"
                          data-testid={`probe-now-${key}`}
                          disabled={busy}
                          title={tr("立即探活 {0}/{1}：成功即清该渠道的 blocked 负缓存（记审计）",
                            [row.provider, row.model])}
                          onClick={() => onProbe(row)}
                        >
                          <RefreshCw className="size-3" />
                          {tr("立即探活")}
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          data-testid={`probe-manual-${key}`}
                          disabled={busy}
                          title={manual
                            ? tr("交还自动探活：后台将重新按周期探这个模型")
                            : tr("人工接管：后台不再自动探这个模型（不改变当前负缓存）")}
                          onClick={() => onManual(row)}
                        >
                          {manual ? tr("交还自动探活") : tr("人工接管")}
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}
    </Panel>
  );
}

/**
 * 模型列表页（管理）：只读展示 OpenRouter 的模型目录。
 *
 * 这份目录既是统计页「成本（估算）」的价格来源（输入 / 输出 / 缓存读，USD /
 * 百万 token），也带出上游更详细的元数据（上下文、模态、能力、知识截止等）。
 * 目录缺失（首次部署尚未拉取）时显示空态而非报错。
 *
 * 门槛与「上游状态」一致：operator（admin / operator）可见，与路由守卫同口径。
 */
export function ModelCatalogPage() {
  const session = useSessionContext();
  const { sort, order, toggle } = useSort("id", "asc",
    { context: "desc", max_output: "desc", input: "desc", output: "desc",
      cache_read: "desc", cache_write: "desc", intelligence: "desc" });
  const [query, setQuery] = useState("");
  // 搜索词去抖：服务端分页后每次击键都会打接口，逐字符发请求既费流量又让结果闪烁。
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [currency, setCurrency] = useState<Currency>("USD");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  // 只看「当前渠道获取到的模型」：默认关闭（OpenRouter 收录全量，用户按需收窄）。
  const [onlyAvailable, setOnlyAvailable] = useState(false);
  // 只看「疑似下线」：最近 N 天有模型级失败（口径见后端 /api/models/availability）。
  const [onlySuspected, setOnlySuspected] = useState(false);
  const { toasts, push, dismiss } = useToasts();
  const block = useBlockModel(session.username);
  const probes = useModelProbes(session.username);
  // 按账号单测一个模型：账号候选 + 逐行选择 + 逐行结果（就地展示，不弹窗）。
  const credentialsQuery = useCredentials(session.username);
  const accountProbe = useProbeAccountModel(session.username);
  const [probeCredential, setProbeCredential] = useState<Record<string, string>>({});
  const [probeResults, setProbeResults] = useState<Record<string, AccountProbeResult>>({});
  const [probingRow, setProbingRow] = useState("");
  const probeNow = useProbeModel(session.username);
  const probeManual = useSetProbeManual(session.username);

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedQuery(query), 250);
    return () => clearTimeout(timer);
  }, [query]);

  const { data, isLoading, isError, isFetching } = useModelCatalogPage(
    session.username,
    {
      sort, order,
      q: debouncedQuery || undefined,
      onlyAvailable,
      onlySuspected,
      limit: pageSize,
      offset: page * pageSize,
    });

  const rate = data?.usd_cny_rate ?? 1;
  const models = data?.models ?? [];
  const catalogCount = data?.count ?? 0;
  const total = data?.total ?? 0;
  const windowDays = data?.availability_days ?? 7;

  // 搜索 / 改每页条数 / 换排序 / 切过滤后回到第一页：否则会停在一个已不存在的页码上（空白）
  useEffect(() => {
    setPage(0);
  }, [debouncedQuery, pageSize, sort, order, onlyAvailable, onlySuspected]);

  if (isLoading) {
    return (
      <div data-testid="model-catalog-page">
        <PageSkeleton variant="table" rows={8} />
      </div>
    );
  }

  /** 单测一个模型：用该行选中的账号真出网一次，结果就地展示（不弹窗）。 */
  const runAccountProbe = async (rowId: string, model: string,
                                 credentialId: string) => {
    if (credentialId === "") return;
    setProbingRow(rowId);
    try {
      const result = await accountProbe.mutateAsync({ credentialId, model });
      setProbeResults((prev) => ({ ...prev, [rowId]: result }));
      push({
        tone: result.ok ? "ok" : "warn",
        testId: "model-account-probe-toast",
        content: result.ok
          ? tr("{0} 单测通过（{1}ms）", [model, result.latency_ms])
          : tr("{0} 单测失败：{1}（{2}ms）", [model, result.error_type || tr("失败"),
                                             result.latency_ms]),
      });
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : String(caught);
      push({
        tone: "danger",
        testId: "model-account-probe-toast",
        content: caught instanceof ApiError && caught.code === "rate_limited"
          ? tr("刚测过这个账号 + 模型，请 30 秒后再试")
          : tr("单测失败：{0}", [message]),
      });
    } finally {
      setProbingRow("");
    }
  };

  const addToBlocklist = async (row: ModelCatalogRow) => {
    const pattern = row.id;
    try {
      await block.mutateAsync(pattern);
      push({
        tone: "ok",
        testId: "model-blocklist-toast",
        content: tr("已把 {0} 加入黑名单，下一次 /v1/models 起不再下发。", [pattern]),
      });
    } catch (caught) {
      push({
        tone: "danger",
        testId: "model-blocklist-toast",
        content: tr("加入黑名单失败：{0}", [caught instanceof Error ? caught.message : String(caught)]),
      });
    }
  };

  const runProbe = async (row: ModelProbeRow) => {
    try {
      const result = await probeNow.mutateAsync({
        provider: row.provider, model: row.model,
      });
      // 三态文案不合并：inconclusive 若被写成「探活失败」，用户会以为模型坏了。
      push({
        tone: result.state === "ok" ? "ok"
          : result.state === "failed" ? "danger" : "warn",
        testId: "model-probe-toast",
        content: result.state === "ok"
          ? tr("{0} 探活成功，已清除该渠道的负缓存，模型立即回到池子。", [row.model])
          : result.state === "failed"
            ? tr("{0} 确认不可用：{1}", [row.model, result.error || tr("上游无此模型")])
            : tr("{0} 无法判定（不构成下线证据，未做任何禁用）：{1}",
                [row.model, result.error || tr("上游无内容")]),
      });
    } catch (caught) {
      push({
        tone: "danger",
        testId: "model-probe-toast",
        content: tr("探活失败：{0}", [caught instanceof Error ? caught.message : String(caught)]),
      });
    }
  };

  const toggleManual = async (row: ModelProbeRow) => {
    const manual = row.manual === "";
    try {
      await probeManual.mutateAsync({
        provider: row.provider, model: row.model, on: manual,
      });
      push({
        tone: "ok",
        testId: "model-probe-toast",
        content: manual
          ? tr("{0} 已人工接管：自动探活跳过它，直到你交还。", [row.model])
          : tr("{0} 已交还自动探活：后台将按周期重新探它。", [row.model]),
      });
    } catch (caught) {
      push({
        tone: "danger",
        testId: "model-probe-toast",
        content: tr("切换接管失败：{0}", [caught instanceof Error ? caught.message : String(caught)]),
      });
    }
  };

  const priceUnit = tr("{0} / 百万 token", [currency === "CNY" ? "¥" : "$"]);

  const toolbar = (
    <div className="flex flex-wrap items-center gap-2">
      <div className="relative">
        <Search className="pointer-events-none absolute top-1/2 left-2 size-3.5 -translate-y-1/2 text-muted-foreground" />
        <Input
          value={query}
          data-testid="model-search"
          placeholder={tr("搜索 id / 名称")}
          className="h-8 w-full pl-7 text-xs sm:w-56"
          onChange={(event) => setQuery(event.target.value)}
        />
      </div>
      <Tabs
        value={currency}
        options={CURRENCIES()}
        onChange={(value) => setCurrency(value as Currency)}
        testId="model-currency-tabs"
      />
      <Label className="w-fit cursor-pointer gap-1.5 text-xs font-normal text-muted-foreground">
        <Checkbox
          checked={onlyAvailable}
          data-testid="model-available-toggle"
          onCheckedChange={(value) => setOnlyAvailable(value === true)}
        />
        {tr("只看当前渠道")}
      </Label>
      <Label className="w-fit cursor-pointer gap-1.5 text-xs font-normal text-muted-foreground">
        <Checkbox
          checked={onlySuspected}
          data-testid="model-suspected-toggle"
          onCheckedChange={(value) => setOnlySuspected(value === true)}
        />
        {tr("只看疑似下线")}
      </Label>
    </div>
  );

  return (
    <div className="space-y-6" data-testid="model-catalog-page">
      <ToastViewport toasts={toasts} onDismiss={dismiss} />
      <PageHeader
        eyebrow={tr("管理")}
        title={tr("模型列表")}
        description={tr("OpenRouter 模型目录：统计页「成本（估算）」的刊例价来源（输入 / 输出 / 缓存读，USD / 百万 token）与上下文、模态、知识截止等元数据；「能力分」来自 Artificial Analysis。")}
        icon={<Boxes className="size-5" />}
      />

      <section className="grid grid-cols-2 gap-3 md:grid-cols-3">
        <Metric
          label={tr("目录更新")}
          value={data?.saved_at ? formatAgo(data.saved_at) : "—"}
          hint={data?.saved_at
            ? tr("{0} · 价格 / 明细 / 能力分同一次抓取", [formatTime(data.saved_at)])
            : tr("尚无目录快照，成本与能力分将显示 —")}
        />
        <Metric
          label={tr("能力分来源")}
          value="Artificial Analysis"
          hint={tr("经 OpenRouter 公开接口分发，非本服务实测")}
        />
        <Metric
          label={tr("汇率")}
          value={`1 USD = ${formatNumber(rate)} CNY`}
          hint={tr("可在「任务与配置」热更，仅影响之后写入的请求")}
        />
      </section>

      <ProbePanel
        rows={probes.data?.rows ?? []}
        degraded={probes.data?.degraded ?? []}
        loading={probes.isLoading}
        error={probes.isError}
        busy={probeNow.isPending || probeManual.isPending}
        onProbe={(row) => void runProbe(row)}
        onManual={(row) => void toggleManual(row)}
      />

      {isError ? (
        <div data-testid="model-catalog-error">
          <Notice tone="danger">
            {tr("模型列表加载失败，请刷新重试；若刚升级服务，请确认后端已重启。")}
          </Notice>
        </div>
      ) : catalogCount === 0 ? (
        <Panel title={tr("模型列表")}>
          <Empty data-testid="no-model-catalog">
            {tr("尚无模型目录快照（后台拉取 OpenRouter 后自动出现），统计里的成本与能力分会显示 —")}
          </Empty>
        </Panel>
      ) : (
        <Panel title={tr("模型列表（{0} / {1}）", [total, catalogCount])}>
          {/* 搜索与币种切换独立成行：放进 Panel 标题行会在窄视口挤压标题成竖排 */}
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            {toolbar}
          </div>

          {total === 0 ? (
            <Empty data-testid="no-model-match">
              {query.trim()
                ? tr("没有匹配「{0}」的模型", [query])
                : onlySuspected
                  ? tr("最近 {0} 天没有模型级失败（疑似下线为空）", [windowDays])
                  : tr("当前渠道没有可用模型（未接入或全部暂停）")}
            </Empty>
          ) : (
            <div className="mt-3">
              <Table
                data-testid="model-catalog-table"
                cards
                containerClassName="max-h-[70vh] overflow-auto"
              >
                {/* [&_th]:bg-muted：吸顶表头必须不透明，否则滚动时行内容会从
                    半透明的表头底色（基类 tr 的 bg-muted/40）里透出来。 */}
                <TableHeader className="sticky top-0 z-10 [&_th]:bg-muted">
                  <TableRow>
                    <SortableHead label={tr("模型")} columnKey="id" active={sort === "id"}
                                  direction={order} onToggle={toggle} testId="sort-id" />
                    {/* 表头允许折行：英文长表头（Benchmark score / Knowledge cutoff）在
                      1440 下会把知识截止与可用性两列顶出卡片；折行后整表正好落在
                      卡片宽度内，内容行不必横向滚动。 */}
                    <SortableHead label={tr("价格（{0}）", [priceUnit])} columnKey="input"
                                  active={sort === "input"} direction={order}
                                  onToggle={toggle} align="right" className="whitespace-normal"
                                  testId="sort-input" />
                    <SortableHead label={tr("能力分")} columnKey="intelligence"
                                  active={sort === "intelligence"} direction={order}
                                  onToggle={toggle} className="whitespace-normal"
                                  testId="sort-intelligence"
                                  hint={<ColumnHint text={tr("Artificial Analysis 三项指数（智 / 编 / 体），非本服务实测。点列头按「智」排序；无分数行排末尾。")} />} />
                    <SortableHead label={tr("上下文 / 输出")} columnKey="context"
                                  active={sort === "context"} direction={order}
                                  onToggle={toggle} className="whitespace-normal"
                                  testId="sort-context" />
                    <TableHead className="whitespace-normal">{tr("输入 → 输出模态")}</TableHead>
                    <TableHead className="whitespace-normal">{tr("能力")}</TableHead>
                    <SortableHead label={tr("知识截止")} columnKey="knowledge"
                                  active={sort === "knowledge"} direction={order}
                                  onToggle={toggle} className="whitespace-normal"
                                  testId="sort-knowledge" />
                    <TableHead className="whitespace-normal">{tr("可用性")}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {models.map((row) => {
                    const caps = capabilities(row);
                    return (
                      <TableRow key={row.id} data-testid={`model-row-${row.id}`}>
                        <TableCell label={tr("模型")} className="max-w-[17rem]">
                          <div className="font-medium break-words">{row.name ?? row.id}</div>
                          <div className="font-mono text-xs break-all text-muted-foreground">
                            {row.id}
                          </div>
                        </TableCell>
                        <TableCell label={tr("价格")} className="text-right tabular-nums">
                          <div title={tr("输入 单价 · 输出 单价")}>
                            <span className="text-muted-foreground">{tr("输入 ")}</span>
                            {formatUnitPrice(row.input, currency, rate)}
                            <span className="text-muted-foreground"> · {tr("输出 ")}</span>
                            {formatUnitPrice(row.output, currency, rate)}
                          </div>
                          <div className="text-xs text-muted-foreground"
                               title={tr("缓存读 单价 · 缓存写 单价")}>
                            <span>{tr("缓存读 ")}</span>
                            {formatUnitPrice(row.cache_read, currency, rate)}
                            <span> · {tr("缓存写 ")}</span>
                            {formatUnitPrice(row.cache_write, currency, rate)}
                          </div>
                        </TableCell>
                        <TableCell label={tr("能力分")} className="text-xs tabular-nums">
                          {benchmarkLine(row)}
                        </TableCell>
                        <TableCell label={tr("上下文 / 输出")} className="text-xs tabular-nums">
                          <div title={tr("上下文窗口上限")}>{limitLine(row.context)}</div>
                          <div className="text-muted-foreground" title={tr("单次输出上限")}>
                            {limitLine(row.max_output)}
                          </div>
                        </TableCell>
                        <TableCell label={tr("模态")}
                                   className="max-w-[9rem] text-xs whitespace-normal break-keep">
                          {modalityText(row.input_modalities)} →{" "}
                          {modalityText(row.output_modalities)}
                        </TableCell>
                        <TableCell label={tr("能力")}
                                   className="max-w-[12rem] text-xs whitespace-normal break-keep">
                          {caps.length === 0 ? "—" : caps.join(" · ")}
                        </TableCell>
                        <TableCell label={tr("知识截止")} className="text-xs">
                          {row.knowledge ?? "—"}
                        </TableCell>
                        <TableCell label={tr("可用性")} className="text-xs">
                          <AvailabilityCell
                            row={row}
                            windowDays={windowDays}
                            busy={block.isPending}
                            onBlock={() => void addToBlocklist(row)}
                            credentials={credentialsQuery.data?.credentials ?? []}
                            probeCredentialId={probeCredential[row.id] ?? ""}
                            onPickCredential={(credentialId) => setProbeCredential(
                              (prev) => ({ ...prev, [row.id]: credentialId }))}
                            probing={probingRow === row.id}
                            onProbe={(model, credentialId) =>
                              void runAccountProbe(row.id, model, credentialId)}
                            probeResult={probeResults[row.id]}
                          />
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
              <Pagination
                testId="model"
                page={page}
                pageSize={pageSize}
                total={total}
                busy={isFetching}
                onPageChange={setPage}
                onPageSizeChange={setPageSize}
              />
            </div>
          )}
        </Panel>
      )}

      <Notice tone="muted" className="items-start gap-1 px-3 py-2.5 text-xs">
        <p>
          {tr("模型 id 为 OpenRouter 的 id（含厂商前缀，如 z-ai/glm-5.3），与本服务对外模型名（归一键）不总是逐个相同；未匹配到定价的模型成本显示 —。价格为「按 token × 公开刊例价」的估算，不是上游真实扣费；匹配口径见「用量统计」页。")}
        </p>
        <p>
          {tr("本表是 OpenRouter 公开收录的范围（数百个模型）。价格列上行是「输入 / 输出」单价、下行是「缓存读 / 缓存写」单价（未声明缓存价时显示 —）。原始单位为 USD / 百万 token；切到人民币按当前汇率（1 USD = {0} CNY）折算，历史成本按写入时汇率定值、不重算。OpenRouter 的 `created` 是收录时间、不是发布日，故本表只列知识截止。",
            [formatNumber(rate)])}
        </p>
      </Notice>
    </div>
  );
}
