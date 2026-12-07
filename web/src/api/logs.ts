import { ApiError } from "./client";
import { acceptLanguageHeader } from "../i18n";

/** 一行服务端日志（已脱敏；`request_id` / 归因两列仅在上下文存在时下发）。 */
export interface LogLine {
  seq: number;
  ts: number;
  level: string;
  logger: string;
  message: string;
  request_id?: string;
  /** 渠道内部标识（v46）：无请求上下文（启动期/后台任务）时不下发。 */
  provider?: string;
  /** 凭证 id（v46）：无请求上下文时不下发；凭证已删仍保留原值，供事后追责。 */
  credential_id?: string;
}

export interface LogsResponse {
  /** 旧 → 新。 */
  lines: LogLine[];
  /** 端点当前生效的缓冲容量（热更后变化）。 */
  capacity: number;
  /** 本次实际生效的 limit（已夹到 1..capacity）。 */
  limit: number;
}

/** 日志级别筛选：只影响客户端展示，过滤不重新请求。 */
export type LogLevel = "DEBUG" | "INFO" | "WARNING" | "ERROR" | "CRITICAL";

export const LOG_LEVELS: LogLevel[] = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];

/** `GET /api/logs?limit=&provider=&credential_id=`：页面首次加载 / 不支持 SSE 时的兜底。 */
export async function fetchLogs(
  limit?: number,
  signal?: AbortSignal,
  filters: { provider?: string; credentialId?: string } = {},
): Promise<LogsResponse> {
  const search = new URLSearchParams();
  if (limit !== undefined) search.set("limit", String(limit));
  // 渠道 / 凭证筛选走服务端（精确匹配；历史行量大，前端只筛已拉到的这些）
  if (filters.provider) search.set("provider", filters.provider);
  if (filters.credentialId) search.set("credential_id", filters.credentialId);
  const text = search.toString();
  const response = await fetch(`/api/logs${text ? `?${text}` : ""}`, {
    credentials: "same-origin",
    signal,
    // 提示文案随界面语言（COD-43）
    headers: { "Accept-Language": acceptLanguageHeader() },
  });
  const body = (await response.json()) as unknown;
  if (!response.ok) {
    const error = (body as { error?: { code?: string; message?: string } } | null)?.error;
    throw new ApiError(response.status, error?.code ?? "unknown",
                       error?.message ?? response.statusText);
  }
  return body as LogsResponse;
}

/** SSE 地址：交给 `EventSource` 订阅（自动带同源 Cookie、断线重连）。 */
export function logsStreamUrl(limit?: number): string {
  return limit === undefined ? "/api/logs/stream" : `/api/logs/stream?limit=${limit}`;
}

/**
 * 订阅日志实时流。
 *
 * `EventSource` 打开即由后端回放缓冲里的最近 N 行，随后实时推送；本函数只做
 * 「解析 + 回调 + 生命周期」，去重与排序由调用方按 `seq` 处理。返回 `close`
 * 供页面暂停/卸载时断开（暂停 = 断开连接，不占后端订阅槽位）。
 */
export function subscribeLogs(options: {
  limit?: number;
  onLine: (line: LogLine) => void;
  onStatus?: (status: "live" | "error") => void;
}): () => void {
  const { limit, onLine, onStatus } = options;
  if (typeof EventSource === "undefined") {
    // 老浏览器 / 测试环境未提供：不假装已连上，页面按「不支持」提示
    onStatus?.("error");
    return () => undefined;
  }
  const source = new EventSource(logsStreamUrl(limit));
  onStatus?.("live");
  source.onmessage = (event: MessageEvent<string>) => {
    let parsed: LogLine;
    try {
      parsed = JSON.parse(event.data) as LogLine;
    } catch {
      return; // 半截帧 / 非 JSON：丢弃这一条，连接继续
    }
    if (typeof parsed?.seq !== "number" || typeof parsed?.message !== "string") return;
    onLine(parsed);
  };
  source.onerror = () => {
    // readyState=CLOSED：浏览器放弃重连（401/403/404/429），页面显示断开
    onStatus?.(source.readyState === EventSource.CLOSED ? "error" : "live");
  };
  return () => {
    source.close();
  };
}

/** 导出筛选（与列表同语义：空串 / undefined 一律按「不过滤」）。 */
export interface LogsExportFilters {
  provider?: string;
  credentialId?: string;
  level?: string;
  requestId?: string;
  since?: number;
}

export type LogsExportFormat = "csv" | "jsonl";

export interface LogsExport {
  blob: Blob;
  rowCount: number;
  /** 命中 5000 行上限被截断：页面需提示收窄筛选。 */
  truncated: boolean;
  filename: string;
}

/**
 * `GET /api/logs/export?format=csv|jsonl`：把命中筛选的日志整份拉下来。
 *
 * 服务端是 operator 起（viewer 403），文件名由后端给（带时间戳），这里只负责
 * 把 `Content-Disposition` 里的名字取出来，取不到就按格式兜一个。
 */
export async function fetchLogsExport(
  format: LogsExportFormat,
  filters: LogsExportFilters = {},
): Promise<LogsExport> {
  const search = new URLSearchParams({ format });
  if (filters.provider) search.set("provider", filters.provider);
  if (filters.credentialId) search.set("credential_id", filters.credentialId);
  if (filters.level) search.set("level", filters.level);
  if (filters.requestId) search.set("request_id", filters.requestId);
  if (filters.since !== undefined) search.set("since", String(filters.since));
  const response = await fetch(`/api/logs/export?${search.toString()}`, {
    credentials: "same-origin",
    headers: { "Accept-Language": acceptLanguageHeader() },
  });
  if (!response.ok) {
    let code = "export_failed";
    let message = `导出失败（HTTP ${response.status}）`;
    try {
      const body = (await response.json()) as { error?: { code?: string; message?: string } };
      if (body?.error) {
        code = body.error.code ?? code;
        message = body.error.message ?? message;
      }
    } catch {
      // 非 JSON 错误体（反向代理的 HTML）：保留兜底文案
    }
    throw new ApiError(response.status, code, message);
  }
  const disposition = response.headers.get("Content-Disposition") ?? "";
  const matched = /filename="?([^";]+)"?/.exec(disposition);
  return {
    blob: await response.blob(),
    rowCount: Number(response.headers.get("X-Export-Row-Count") ?? 0),
    truncated: response.headers.get("X-Export-Truncated") === "1",
    filename: matched?.[1] ?? `logs.${format}`,
  };
}
