import { useQuery } from "@tanstack/react-query";
import { adminKey } from "./hooks";
import { acceptLanguageHeader, tr } from "../i18n";

/**
 * 失败归因（`GET /api/stats/errors`，operator+）。
 *
 * 数据源是逐请求明细：全维度汇总 `usage_hourly_dim` 虽带 `error_type`，但小时桶
 * 撑不起本端点秒级窗口的契约（理由见 `src/stats/query.py` 中 `errors()` 的
 * docstring），故只覆盖明细保留期（默认 45 天，可热更）；后端默认窗口 24 小时。
 * 这里单独成文件而不是塞进 `client.ts`：
 * 统计页的这批新接口与既有请求函数没有共用逻辑，独立文件让改动面最小。
 */
export interface StatsErrorRow {
  provider: string;
  model: string;
  /** 受控错误类型；NULL = 老库历史行 / 未上报（前端显示「失败」） */
  error_type: string | null;
  /** 该 (渠道, 模型, 错误类型) 组合的失败次数 */
  failures: number;
  /**
   * 其中「换号已救回」的次数：同一用户同一 request_id 另有成功行。
   *
   * 换号重试是常态——`invalid_request` 每次上游拒绝都落一行，随后换渠道成功
   * 也留着这条失败。`failures` 是**尝试**口径，`failures - rescued` 是
   * **未被救回的失败尝试数**（同一请求多次失败会算多次，不等于受损请求数）。
   * 老库历史行 request_id 为 NULL，恒算未救回。
   */
  rescued: number;
  /** 最近一次失败的时刻（UTC 秒） */
  last_ts: number;
}

export interface StatsErrorsResponse {
  errors: StatsErrorRow[];
  /**
   * 窗口内的 `client_disconnect` 失败数（**非上游故障**：客户端自己关页面/断连）。
   *
   * 与 `window_error_rate` 告警同口径，不计入上面的失败归因排行——「用户随手关
   * 页面」不是「谁最该修」。前端单独成一条展示，不参与排序。
   *
   * **必填**：后端 `errors()` 恒返回该字段（`client_disconnect_count()` 聚合，
   * 无失败时为 0）。写成可选会让「后端漏发」在页面上静默显示 0，契约破坏被
   * 藏起来；现在漏发即 `tsc` 报错。
   */
  client_disconnect: number;
}

function queryString(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

async function fetchStatsErrors(
  username?: string,
  since?: number,
  until?: number,
  limit?: number,
): Promise<StatsErrorsResponse> {
  const response = await fetch(
    `/api/stats/errors${queryString({ username, since, until, limit })}`,
    {
      credentials: "same-origin",
      // 提示文案随界面语言（COD-43）
      headers: { "Accept-Language": acceptLanguageHeader() },
    },
  );
  if (!response.ok) {
    throw new Error(tr("失败归因加载失败（HTTP {0}）", [response.status]));
  }
  return (await response.json()) as StatsErrorsResponse;
}

/** 失败归因排行（失败数降序）。窗口/limit 进 query key：换范围即重新取数。
 *
 * `enabled=false` 时不发请求：端点仅 operator+，viewer 打开会拿到 403，
 * 前端干脆不渲染该区块（页面按角色隐藏）。 */
export function useStatsErrors(
  username?: string,
  since?: number,
  until?: number,
  limit?: number,
  enabled = true,
) {
  return useQuery({
    queryKey: adminKey(username, "stats-errors", since, until, limit),
    queryFn: () => fetchStatsErrors(username, since, until, limit),
    enabled,
  });
}

/**
 * 失败趋势（`GET /api/stats/error-trend`，viewer+）。
 *
 * 数据源是小时汇总（`usage_hourly_dim`，**永久保留**），因此能回看远超明细
 * 保留期（默认 45 天，可热更）的失败趋势；代价是**不含逐行救援判定**（小时桶没有
 * request_id，无法关联成功行），故响应里没有 `rescued`。
 *
 * 口径差（COD-146 / COD-158）：趋势的 `failures` 只算**上游失败**，两类非上游
 * 失败各以独立字段单列供对账：`client_disconnect` 在汇总里仍计入失败（历史行不
 * 删），`content_rejected` 在汇总里 `requests` 记 0、主序列数不回来（改从明细
 * 取，受明细保留期限制）。行数汇总无法也不应剔除历史行；失败归因排行则剔除
 * `client_disconnect`、保留 `content_rejected` 作为独立类型。
 */
export interface StatsErrorTrendBucket {
  /** 错误类型；null = 未上报（前端显示「失败」） */
  error_type: string | null;
  /** 该小时桶内此错误类型的失败行数 */
  failures: number;
  /** 是否「与上游健康无关」的类型（当前仅 `client_disconnect`）：
   *  排行里被剔除并单列，趋势里仍计入失败数 */
  non_upstream: boolean;
}

export interface StatsErrorTrendPoint {
  /** 小时桶起点（UTC 秒，整点） */
  hour: number;
  /** 该小时桶内失败总数 */
  failures: number;
  error_types: StatsErrorTrendBucket[];
}

export interface StatsErrorTrendResponse {
  /** 只含有失败的小时桶（稀疏：空档不插点） */
  points: StatsErrorTrendPoint[];
  /** 图例：全窗口按错误类型汇总，失败数降序 */
  error_types: StatsErrorTrendBucket[];
  /** 窗口内全量失败数（**含**非上游的 `client_disconnect`） */
  failures: number;
  /** 窗口中 `client_disconnect` 合计（排行已剔除并单列的那部分） */
  client_disconnect?: number;
  /** 窗口中内容拒绝合计（COD-158）：趋势主序列不含它（汇总里 `requests` 记 0），
   *  这里改从明细取，故只覆盖明细保留期；同窗口下等于排行的 `content_rejected` 计数 */
  content_rejected?: number;
  /** 实际覆盖区间（已对齐到整点；超上限时从下界截断） */
  since: number;
  until: number;
  truncated: boolean;
}

async function fetchStatsErrorTrend(
  username?: string,
  since?: number,
  until?: number,
): Promise<StatsErrorTrendResponse> {
  const response = await fetch(
    `/api/stats/error-trend${queryString({ username, since, until })}`,
    {
      credentials: "same-origin",
      headers: { "Accept-Language": acceptLanguageHeader() },
    },
  );
  if (!response.ok) {
    throw new Error(tr("失败趋势加载失败（HTTP {0}）", [response.status]));
  }
  return (await response.json()) as StatsErrorTrendResponse;
}

/** 失败趋势（小时汇总聚合）。窗口进 query key：换范围即重新取数。 */
export function useStatsErrorTrend(
  username?: string,
  since?: number,
  until?: number,
  enabled = true,
) {
  return useQuery({
    queryKey: adminKey(username, "stats-error-trend", since, until),
    queryFn: () => fetchStatsErrorTrend(username, since, until),
    enabled,
  });
}
