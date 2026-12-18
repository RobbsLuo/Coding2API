import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { tr } from "../i18n";
import { Download, FileTerminal, Pause, Play, Trash2 } from "lucide-react";
import { ApiError } from "../api/client";
import {
  LOG_LEVELS,
  fetchLogs,
  fetchLogsExport,
  subscribeLogs,
  type LogLevel,
  type LogLine,
  type LogsExportFormat,
} from "../api/logs";
import { errorText } from "../lib/errors";
import { providerLabel } from "../api/providers";
import { PageHeader } from "../components/PageHeader";
import { PageSkeleton } from "../components/PageSkeleton";
import { Badge, Button, Checkbox, EmptyState, Field, Input, Notice, Panel, Select } from "../ui";
import type { Tone } from "../ui";

/** 首次加载 / 订阅回放的保留行数：与缓冲上限无关，页面只看最近这些。 */
const INITIAL_LINES = 500;

/**
 * 还拿不到后端 capacity 时的本地行数兜底（快照请求失败、老后端不返回该字段）。
 * 与 `INITIAL_LINES` 同量级：页面只看最近这些行，长连 SSE 也不能无限增长。
 */
const FALLBACK_MAX_LINES = 500;

/** 行里只显示时分秒（毫秒保留三位）：跨天也够定位，又不会被日期挤掉正文。 */
export function formatLogTime(ts: number): string {
  if (!Number.isFinite(ts)) return "—";
  const date = new Date(ts * 1000);
  const pad = (value: number, width = 2) => String(value).padStart(width, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
    + `.${pad(date.getMilliseconds(), 3)}`;
}

const LEVEL_TONE: Record<string, Tone> = {
  DEBUG: "muted",
  INFO: "muted",
  WARNING: "warn",
  ERROR: "danger",
  CRITICAL: "danger",
};

/** 渠道 / 凭证筛选（v46）：选中即按精确值收窄，空串 = 全部。 */
export interface LogAttributionFilter {
  provider: string;
  credentialId: string;
}

export const ALL_ATTRIBUTION: LogAttributionFilter = { provider: "", credentialId: "" };

/** 渠道 / 凭证下拉选项（与列表分离：列表随筛选收缩，选项不收缩）。 */
export interface AttributionOptions {
  providers: string[];
  /** `id` 作为 form value，`label` 是给人看的口径（渠道可读名 + 凭证 id）。 */
  credentials: { id: string; label: string }[];
}

export const EMPTY_ATTRIBUTION_OPTIONS: AttributionOptions = { providers: [], credentials: [] };

/** 从**不带筛选**的取样行里收集选项（纯函数，页面与测试共用）。
 *
 * 凭证只拿到 id，用同行的 provider 补一个可读前缀；同一凭证出现多次取首行。
 */
export function attributionOptionsFrom(lines: LogLine[]): AttributionOptions {
  const providers = new Set<string>();
  const credentials = new Map<string, string>();
  for (const line of lines) {
    if (line.provider) providers.add(line.provider);
    const id = line.credential_id;
    if (id && !credentials.has(id)) {
      credentials.set(id, line.provider ? `${providerLabel(line.provider)} · #${id}` : `#${id}`);
    }
  }
  return {
    providers: [...providers].sort(),
    credentials: [...credentials.entries()]
      .map(([id, label]) => ({ id, label }))
      .sort((a, b) => a.id.localeCompare(b.id)),
  };
}

/** 按级别集合与关键字过滤（纯函数，页面与测试共用）。
 *
 * 关键字同时匹配 message / logger / request_id：排查一条请求跨渠道重试时，
 * 直接把响应头的 `X-Request-ID`（或页面上显示的 8 位前缀）贴进来，就能收起
 * 该请求的全部服务端日志——executor 每次换号、冷却、降级都带同一个上下文。
 *
 * 渠道 / 凭证是**精确匹配**（与后端 `GET /api/logs` 同语义）：未标注的行
 * （无请求上下文）没有这两个字段，任何归因条件都不命中它们。
 */
export function filterLines(lines: LogLine[], levels: ReadonlySet<string>,
                             keyword: string,
                             attribution: LogAttributionFilter = ALL_ATTRIBUTION): LogLine[] {
  const needle = keyword.trim().toLowerCase();
  const bare = needle.replace(/^#/, "");
  return lines.filter((line) => {
    if (!levels.has(line.level)) return false;
    if (attribution.provider && (line.provider ?? "") !== attribution.provider) return false;
    if (attribution.credentialId && (line.credential_id ?? "") !== attribution.credentialId) {
      return false;
    }
    if (!needle) return true;
    return line.message.toLowerCase().includes(needle)
      || line.logger.toLowerCase().includes(needle)
      || (line.request_id ?? "").toLowerCase().includes(bare);
  });
}

/**
 * 关键字高亮：按大小写不敏感切分消息文本，命中片段包 `<mark>`。
 *
 * 用 React 节点切分而不是 `dangerouslySetInnerHTML`——日志消息来自运行时，
 * 拼 HTML 就等于把上游响应体当脚本执行。关键字为空 / 未命中时原样返回字符串，
 * 调用方不必分支。
 */
function highlightText(text: string, keyword: string): ReactNode {
  // 页面上按 request_id 过滤时输入的是 `#ab12cd34`，`#` 不属于文本本身
  const needle = keyword.trim().replace(/^#/, "").toLowerCase();
  if (!needle) return text;
  const lower = text.toLowerCase();
  if (!lower.includes(needle)) return text;

  const parts: ReactNode[] = [];
  let cursor = 0;
  while (cursor < text.length) {
    const hit = lower.indexOf(needle, cursor);
    if (hit === -1) {
      parts.push(text.slice(cursor));
      break;
    }
    if (hit > cursor) parts.push(text.slice(cursor, hit));
    parts.push(
      <mark
        key={`${hit}-${parts.length}`}
        className="rounded-[2px] bg-warn/30 px-0.5 text-inherit"
      >
        {text.slice(hit, hit + needle.length)}
      </mark>,
    );
    cursor = hit + needle.length;
  }
  return parts;
}

/**
 * 服务端日志页（admin only，只读）。
 *
 * 数据源是后端进程内环形缓冲（`log_buffer_lines`），先 `GET /api/logs` 拉
 * 最近若干行，再用 SSE 订阅增量。**只读**：本页没有任何写入 / 执行入口，
 * 筛选全部在客户端完成（不再打接口，也不改变后端缓冲）。
 *
 * 暂停 = 断开 SSE（不占后端订阅槽位、页面也不再增长）；恢复 = 重连并重新
 * 拉一次快照（暂停期间的行不会凭空出现，但环形缓冲里还在）。
 */
export function LogsPage() {
  const [lines, setLines] = useState<LogLine[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // 后端是否开着日志页（null = 还没问过）。关闭时不建 SSE：否则浏览器会对着
  // 404 无限重连，页面还一直显示「实时」。
  const [available, setAvailable] = useState<boolean | null>(null);
  const [paused, setPaused] = useState(false);
  const [follow, setFollow] = useState(true);
  const [levels, setLevels] = useState<Set<LogLevel>>(new Set(LOG_LEVELS));
  const [keyword, setKeyword] = useState("");
  // 渠道 / 凭证筛选（v46）：选中后重新请求快照（带 query 参数），实时行在客户端
  // 按同一语义过滤——SSE 流不带筛选参数，否则「切换筛选」得重连。
  const [provider, setProvider] = useState("");
  const [credentialId, setCredentialId] = useState("");
  const [status, setStatus] = useState<"live" | "error" | "paused">("live");
  const [capacity, setCapacity] = useState<number | null>(null);
  const [attributionOptions, setAttributionOptions] = useState<AttributionOptions>(
    EMPTY_ATTRIBUTION_OPTIONS,
  );
  // 导出（CSV / JSONL）：一次拉走命中筛选的全部行，服务端上限 5000 行。
  const [exporting, setExporting] = useState<LogsExportFormat | null>(null);
  const [exportNotice, setExportNotice] = useState<string | null>(null);
  // 合并函数在 SSE 回调的闭包里执行：capacity 到得比订阅晚时读 state 会拿到旧值，
  // 故另存一份 ref，截断始终按最新容量。
  const capacityRef = useRef<number | null>(null);
  const listRef = useRef<HTMLOListElement | null>(null);
  // 用户是否已向下滚动离开顶部（回看旧日志）：用 ref 给 effect / 事件同步读，
  // 避免滚动事件与渲染竞态。
  const awayRef = useRef(false);
  const [hasNew, setHasNew] = useState(false);

  // 合并新行：按 seq 去重（快照与实时推送会交叠），并保持 seq 升序；
  // 行数按当前缓冲容量截断，只保留最近的若干行（长连 SSE 不能无限增长）。
  const merge = (incoming: LogLine[]) => {
    setLines((previous) => {
      const seen = new Set(previous.map((line) => line.seq));
      const fresh = incoming.filter((line) => !seen.has(line.seq));
      if (fresh.length === 0) return previous;
      // 快路径：新行整体严格递增且都大于末行（实时推送的正常形态）→ 直接追加，
      // 省掉每次全量排序；只有补拉快照 / 乱序到达才走排序。
      let ascending = true;
      for (let index = 0; index < fresh.length; index += 1) {
        const floor = index === 0
          ? (previous.length > 0 ? previous[previous.length - 1].seq : -Infinity)
          : fresh[index - 1].seq;
        if (fresh[index].seq <= floor) {
          ascending = false;
          break;
        }
      }
      const merged = ascending
        ? [...previous, ...fresh]
        : [...previous, ...fresh].sort((a, b) => a.seq - b.seq);
      const limit = capacityRef.current ?? FALLBACK_MAX_LINES;
      return merged.length > limit ? merged.slice(merged.length - limit) : merged;
    });
  };

  useEffect(() => {
    if (paused) return;
    let cancelled = false;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    fetchLogs(INITIAL_LINES, controller.signal, { provider, credentialId })
      .then((response) => {
        if (cancelled) return;
        setAvailable(true);
        setCapacity(response.capacity);
        capacityRef.current = response.capacity;
        merge(response.lines);
        // 只有「无筛选」的那次快照可以刷新选项集合；取样失败时保留上次成功的
        // 选项（catch 分支不动 state），不会因一次失败把下拉清空。
        if (!provider && !credentialId) {
          setAttributionOptions(attributionOptionsFrom(response.lines));
        }
      })
      .catch((caught: unknown) => {
        if (cancelled) return;
        // 404 = 后端 `log_buffer_lines=0`：这是「页面关了」，不是故障
        if (caught instanceof ApiError && caught.status === 404) {
          setAvailable(false);
        } else {
          setError(errorText(caught, tr("读取日志失败，请稍后重试。")));
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [paused, provider, credentialId]);

  useEffect(() => {
    if (paused || available !== true) {
      if (paused) setStatus("paused");
      return;
    }
    return subscribeLogs({
      limit: INITIAL_LINES,
      onLine: (line) => merge([line]),
      onStatus: setStatus,
    });
  }, [paused, available]);

  // 跟随最新（最新行在顶部）：新行到达时，若用户没有向下翻看历史，吸附到顶部；
  // 用户已在查看旧日志时尊重其滚动位置，仅提示「有新日志」。
  const jumpToLatest = () => {
    const list = listRef.current;
    if (list) list.scrollTop = 0;
    awayRef.current = false;
    setHasNew(false);
  };

  useEffect(() => {
    if (!follow || paused) return;
    if (awayRef.current) {
      setHasNew(true);
      return;
    }
    const list = listRef.current;
    if (list) list.scrollTop = 0;
    setHasNew(false);
  }, [lines, follow, paused]);

  // 顶部吸附判定：离顶部超过阈值即视为用户在回看历史。
  const SCROLL_TOP_THRESHOLD = 8;
  const handleListScroll = () => {
    const list = listRef.current;
    if (!list) return;
    const atTop = list.scrollTop <= SCROLL_TOP_THRESHOLD;
    awayRef.current = !atTop;
    if (atTop) setHasNew(false);
  };

  // 渲染顺序：最新（seq 最大）在上，越往下越旧；后端仍返回旧→新。
  const visible = useMemo(
    () => filterLines(lines, levels, keyword, { provider, credentialId })
      .sort((a, b) => b.seq - a.seq),
    [lines, levels, keyword, provider, credentialId],
  );

  // 下拉选项**不**从 lines 派生：lines 已被服务端按 provider / credential_id 过滤，
  // 再派生就会「选中 trae 后下拉只剩 trae」，换渠道得先回「全部」两次操作。
  // 选项只由不带筛选的取样（首次加载，或清空筛选后的那次快照）填充。
  const providerOptions = attributionOptions.providers;
  const credentialOptions = attributionOptions.credentials;

  const toggleLevel = (level: LogLevel) => {
    setLevels((previous) => {
      const next = new Set(previous);
      if (next.has(level)) next.delete(level);
      else next.add(level);
      return next;
    });
  };

  const pausedLabel = paused ? tr("已暂停") : status === "error" ? tr("实时连接已断开") : tr("实时");

  /**
   * 导出：带上当前渠道 / 凭证筛选（服务端精确匹配），浏览器直接落盘。
   *
   * 级别勾选与关键字是**客户端**过滤，服务端不知道，所以导出的是「该筛选条件下
   * 服务端命中的全部行」——提示文案里说清楚，免得以为导出的就是屏幕上这些。
   */
  const exportFile = async (format: LogsExportFormat) => {
    setExporting(format);
    setExportNotice(null);
    try {
      const result = await fetchLogsExport(format, { provider, credentialId });
      const url = URL.createObjectURL(result.blob);
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = result.filename;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      setExportNotice(
        result.truncated
          ? tr("已导出 {0} 行，达到上限被截断；请加筛选后重试。", [result.rowCount])
          : tr("已导出 {0} 行日志。", [result.rowCount]),
      );
    } catch (caught) {
      setExportNotice(caught instanceof Error ? tr("导出失败：{0}", [caught.message]) : tr("导出失败。"));
    } finally {
      setExporting(null);
    }
  };

  return (
    <div className="space-y-6" data-testid="logs-page">
      <PageHeader
        eyebrow={tr("运维")}
        title={tr("服务端日志")}
        description={tr("本进程最近产生的日志（进程内环形缓冲，重启清空）。只读视图，不读文件、不 tail；每行发出前经脱敏白名单，含凭证形态的行整行丢弃。")}
        icon={<FileTerminal className="size-5" />}
      />

      {available === false ? (
        <div data-testid="logs-disabled">
          <Notice tone="warn">
            {tr("日志页已关闭：热更项")} <code>log_buffer_lines</code> {tr("为 0。调到 1 以上即可开启")}
            {tr("（「任务与配置」→ 可观测性），无需重启。")}
          </Notice>
        </div>
      ) : (
        <Panel
          title={capacity !== null ? tr("日志（缓冲上限 {0} 行）", [capacity]) : tr("日志")}
          action={
            <div className="flex flex-wrap items-center gap-2">
              <span data-testid="logs-status">
                <Badge tone={paused ? "muted" : status === "error" ? "danger" : "ok"}>
                  {pausedLabel}
                </Badge>
              </span>
              <Button
                size="sm"
                variant="default"
                data-testid="logs-pause"
                onClick={() => setPaused((value) => !value)}
              >
                {paused ? <Play className="mr-1 size-3.5" /> : <Pause className="mr-1 size-3.5" />}
                {paused ? tr("继续") : tr("暂停")}
              </Button>
              <Button
                size="sm"
                variant="default"
                data-testid="logs-export-csv"
                disabled={exporting !== null}
                onClick={() => void exportFile("csv")}
              >
                <Download className="mr-1 size-3.5" />
                {tr("导出 CSV")}
              </Button>
              <Button
                size="sm"
                variant="default"
                data-testid="logs-export-jsonl"
                disabled={exporting !== null}
                onClick={() => void exportFile("jsonl")}
              >
                <Download className="mr-1 size-3.5" />
                {tr("导出 JSONL")}
              </Button>
              <Button
                size="sm"
                variant="ghost"
                data-testid="logs-clear"
                onClick={() => setLines([])}
              >
                <Trash2 className="mr-1 size-3.5" />
                {tr("清空")}
              </Button>
            </div>
          }
        >
          <div className="mb-3 flex flex-wrap items-end gap-3">
            <div className="w-44">
              <Field label={tr("渠道")} htmlFor="logs-provider">
                <Select
                  id="logs-provider"
                  data-testid="logs-provider"
                  value={provider}
                  onChange={(event) => setProvider(event.target.value)}
                >
                  <option value="">{tr("全部渠道")}</option>
                  {providerOptions.map((value) => (
                    <option key={value} value={value}>{providerLabel(value)}</option>
                  ))}
                </Select>
              </Field>
            </div>
            <div className="w-48">
              <Field label={tr("凭证")} htmlFor="logs-credential">
                <Select
                  id="logs-credential"
                  data-testid="logs-credential"
                  value={credentialId}
                  onChange={(event) => setCredentialId(event.target.value)}
                >
                  <option value="">{tr("全部凭证")}</option>
                  {credentialOptions.map((item) => (
                    <option key={item.id} value={item.id}>{item.label}</option>
                  ))}
                </Select>
              </Field>
            </div>
            {/* 320px：完整显示「Filter by message / logger / request_id」占位符，
                256px 时被截断。 */}
            <div className="w-80">
              <Field label={tr("关键字")} htmlFor="logs-keyword">
                <Input
                  id="logs-keyword"
                  data-testid="logs-keyword"
                  value={keyword}
                  placeholder={tr("按消息 / logger / request_id 过滤")}
                  onChange={(event) => setKeyword(event.target.value)}
                />
              </Field>
            </div>
            <fieldset className="flex flex-wrap items-center gap-3">
              <legend className="sr-only">{tr("级别")}</legend>
              {LOG_LEVELS.map((level) => (
                <label
                  key={level}
                  className="flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground"
                >
                  <Checkbox
                    data-testid={`logs-level-${level}`}
                    checked={levels.has(level)}
                    onCheckedChange={() => toggleLevel(level)}
                  />
                  {level}
                </label>
              ))}
            </fieldset>
            <label className="ml-auto flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground">
              <Checkbox
                data-testid="logs-follow"
                checked={follow}
                onCheckedChange={() => {
                  if (!follow) jumpToLatest();
                  setFollow((value) => !value);
                }}
              />
              {tr("跟随最新")}
            </label>
          </div>

          {error && (
            <div className="mb-3" data-testid="logs-error" role="alert">
              <Notice tone="danger">{error}</Notice>
            </div>
          )}

          {exportNotice && (
            <div className="mb-3" data-testid="logs-export-notice">
              <Notice tone="muted">{exportNotice}</Notice>
            </div>
          )}

          {loading && lines.length === 0 ? (
            <PageSkeleton variant="table" rows={6} />
          ) : visible.length === 0 ? (
            <EmptyState
              icon={<FileTerminal className="size-5" />}
              data-testid="logs-empty"
              title={lines.length === 0 ? tr("还没有日志") : tr("没有符合筛选条件的行")}
              description={
                lines.length === 0
                  ? tr("服务产生新日志时会自动出现在顶部（打开「跟随最新」保持吸顶）。")
                  : tr("调整级别勾选或清空关键字查看全部。")
              }
            />
          ) : (
            <>
              {follow && !paused && hasNew && (
                <div className="mb-2">
                  <Button
                    size="sm"
                    variant="default"
                    data-testid="logs-new-lines"
                    onClick={jumpToLatest}
                  >
                    {tr("有新日志，回到顶部")}
                  </Button>
                </div>
              )}
              <ol
              ref={listRef}
              className="max-h-[60vh] overflow-y-auto rounded-lg border border-border bg-muted/30 p-2 font-mono text-xs"
              data-testid="logs-list"
              aria-label={tr("日志行")}
              onScroll={handleListScroll}
            >
              {visible.map((line) => (
                <li
                  key={line.seq}
                  data-testid="log-row"
                  className="flex items-start gap-2 rounded px-1.5 py-0.5 hover:bg-muted"
                >
                  {/* 时间固定宽 + 等宽数字：纵向扫读时列不错位 */}
                  <span className="w-[5.5rem] shrink-0 text-muted-foreground tabular-nums">
                    {formatLogTime(line.ts)}
                  </span>
                  {/* 级别固定宽：DEBUG/CRITICAL 长度不同，宽度不锁会让消息起点抖动 */}
                  <span className="w-[4.5rem] shrink-0">
                    <Badge tone={LEVEL_TONE[line.level] ?? "muted"}>{line.level}</Badge>
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="whitespace-pre-wrap break-all">
                      {highlightText(line.message, keyword)}
                    </span>
                    {line.request_id && (
                      <button
                        type="button"
                        className="ml-2 shrink-0 rounded px-1 text-muted-foreground/80 underline-offset-2 hover:text-foreground hover:underline"
                        title={tr("只看这条请求的全部日志（request_id={0}）", [line.request_id])}
                        data-testid="log-request-id"
                        onClick={() => setKeyword(line.request_id ?? "")}
                      >
                        #{line.request_id.slice(0, 8)}
                      </button>
                    )}
                    <span className="ml-2 text-muted-foreground/70 break-all">{line.logger}</span>
                    {/* 归因（v46）：哪条渠道 / 哪个凭证产生的这一行，直接可读，
                        不必再点进统计或按 request_id 反查（未标注的行不显示）。 */}
                    {line.provider && (
                      <span className="ml-2 text-muted-foreground/70" data-testid="log-provider">
                        {providerLabel(line.provider)}
                      </span>
                    )}
                    {line.credential_id && (
                      <span className="ml-2 text-muted-foreground/50" data-testid="log-credential">
                        #{line.credential_id}
                      </span>
                    )}
                  </span>
                </li>
              ))}
              </ol>
            </>
          )}
        </Panel>
      )}

      <Notice tone="muted">
        {tr("只收本进程日志；缓冲随")} <code>log_buffer_lines</code> {tr("热更（调小立即裁掉最旧的行）。")}
        {tr("脱敏规则：含 token / secret / authorization / cookie / password / api_key /")}
        <code>sk-</code> {tr("形态的行整行丢弃——宁可漏一条，也不把凭证送进浏览器。")}
      </Notice>
    </div>
  );
}
