/**
 * 明细保留期（天）：界面文案的唯一来源。
 *
 * 后端 `retention_days` 是可热更配置（管理台改完不重启即生效，与清理任务共用
 * 同一个配置项），所以界面上的「明细保留 N 天」必须读 `/api/stats/meta`，
 * 绝不能在组件里写死天数——否则管理台改成 30 天后，界面仍在承诺 45 天。
 *
 * 接口不可用（5xx / 超时 / 字段缺失）时 `days` 为 null，文案退化为**不含天数**
 * 的中性表述（每个调用点自带一句完整的中性句子，保证语法通顺），永不回退到
 * 任何常量天数。
 */
import { useQuery } from "@tanstack/react-query";
import { api } from "../../api/client";
import { tr } from "../../i18n";

/** 合法保留期：正整数才展示，其余（0 / 负数 / 小数 / 缺字段）一律当未知。 */
function validDays(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value > 0 ? value : null;
}

/**
 * 保留期文案：`days` 已知时渲染 `known`（`{0}` 换成天数），未知时整句换成
 * `unknown`（两句都必须自成完整的句子，不能只是「按管理台配置的保留期」这种
 * 半截短语，否则会和模板里的前后文拼出病句）。
 *
 * **必须先按 msgid 查表、后插值**（顺序不能反）：`TEXT_EN` 的键是带 `{0}` 的
 * msgid，若先插值成「…仅 30 天」，英文表就查不到这个键，`tr()` 会回落中文
 * msgid，英文界面露出中文。所以这里自己调 `tr`，调用点不要再套一层 `tr()`。
 */
export function retentionTr(known: string, days: number | null,
                            unknown: string): string {
  return days === null ? tr(unknown) : tr(known, [days]);
}

/**
 * 当前生效的明细保留期。`retry: 1` 只是扛一次抖动；失败即认「未知」，
 * 页面不因为一个口径数字而整块报错。
 */
export function useRetentionDays(enabled = true): number | null {
  const query = useQuery({
    queryKey: ["stats-meta"],
    queryFn: api.statsMeta,
    enabled,
    retry: 1,
  });
  return validDays(query.data?.retention_days);
}
