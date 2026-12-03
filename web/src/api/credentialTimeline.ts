import { ApiError } from "./client";
import { isSessionExpiry, notifyUnauthorized } from "./unauthorized";
import { acceptLanguageHeader, tr } from "../i18n";

/**
 * 凭证可用性时间线的一行（`GET /api/credentials/{id}/timeline`）。
 *
 * 后端只放**脱敏枚举**：`reason` 是上游错误类型（soft / credit / plan /
 * restricted / model / blocked / expired / forced / relogin_required），
 * `detail` 是一行可读短句，**不含凭证明文**。前端不要再拼上游响应正文。
 */
export interface CredentialTimelineEvent {
  id: string;
  credential_id: string;
  /** 迁移发生时刻（epoch 秒） */
  ts: number;
  /** cooldown_start | cooldown_end | hard_failure | revived | enabled | disabled */
  event: string;
  /** 脱敏枚举（不是上游正文） */
  reason: string;
  /** 模型级冷却/负缓存时非空；账号级为 null */
  model: string | null;
  /** 一行可读短句（无凭证明文） */
  detail: string;
  /** 触发这次迁移的请求 ID（后台任务为 null） */
  request_id: string | null;
}

export interface CredentialTimelinePage {
  events: CredentialTimelineEvent[];
  /** 本次实际生效的 limit（已夹到 1..200） */
  limit: number;
  /** 还有更早的行（下一屏用 offset + limit 取） */
  has_more: boolean;
}

/**
 * 事件枚举 → 中文源串（msgid）。表值只放中文，渲染时由 `timelineEventLabel`
 * 过 `tr`：模块级 `tr(...)` 会冻住加载瞬间的语言，切英文后仍渲染中文。
 * 未知取值原样显示（后端加新事件时不至于空白）。
 */
export const TIMELINE_EVENT_LABEL: Record<string, string> = {
  cooldown_start: "进入冷却",
  cooldown_end: "冷却结束",
  hard_failure: "硬禁用",
  revived: "人工恢复",
  enabled: "启用",
  disabled: "停用",
};

/** 事件展示名：未知取值原样显示（后端加新事件时不至于空白），已知的过词典。 */
export function timelineEventLabel(event: string): string {
  const zh = TIMELINE_EVENT_LABEL[event];
  return zh === undefined ? event : tr(zh);
}

/** 事件 → 徽标色调：进入冷却=warn、恢复=ok、硬禁用=danger。 */
export const TIMELINE_EVENT_TONE: Record<string, "ok" | "warn" | "danger" | "muted" | "accent"> = {
  cooldown_start: "warn",
  cooldown_end: "ok",
  hard_failure: "danger",
  revived: "accent",
  enabled: "ok",
  disabled: "muted",
};

/**
 * 拉一页时间线（只读，不触发任何上游请求）。
 *
 * `since` / `until` 是 epoch 秒**闭区间**（不传 = 不限）；`limit` 由后端收敛到
 * [1, 200]，`offset` 供翻页。
 */
export async function fetchCredentialTimeline(
  credentialId: string,
  options: { since?: number; until?: number; limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<CredentialTimelinePage> {
  const search = new URLSearchParams();
  if (options.since !== undefined) search.set("since", String(options.since));
  if (options.until !== undefined) search.set("until", String(options.until));
  if (options.limit !== undefined) search.set("limit", String(options.limit));
  if (options.offset !== undefined) search.set("offset", String(options.offset));
  const text = search.toString();
  const path = `/api/credentials/${encodeURIComponent(credentialId)}/timeline${text ? `?${text}` : ""}`;
  const response = await fetch(path, {
    credentials: "same-origin",
    signal,
    // 提示文案随界面语言（COD-43）
    headers: { "Accept-Language": acceptLanguageHeader() },
  });
  if (!response.ok && isSessionExpiry(path, response.status)) notifyUnauthorized();
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // 非 JSON 错误页（反代 HTML / 网关截断）：不能把 SyntaxError 抛给页面
    if (!response.ok) {
      throw new ApiError(response.status, "unknown", `HTTP ${response.status}`);
    }
    throw new ApiError(
      response.status,
      "invalid_response",
      tr(tr("服务端返回了非 JSON 响应（可能是反向代理错误页），请检查服务是否正常。")),
    );
  }
  if (!response.ok) {
    const error = (body as { error?: { code?: string; message?: string } } | null)?.error;
    throw new ApiError(response.status, error?.code ?? "unknown",
                       error?.message ?? response.statusText);
  }
  return body as CredentialTimelinePage;
}
