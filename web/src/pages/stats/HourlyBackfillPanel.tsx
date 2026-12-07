/**
 * 「历史汇总未回填」提示 + 手动重算入口（统计页工具区，operator+）。
 *
 * 为什么需要：v45 只靠 `CREATE TABLE IF NOT EXISTS` 建 `usage_hourly_dim`，而周期
 * rollup 只重算最近 2 小时——升级前的历史小时不会自己进新表，「按凭证统计 /
 * 按 Key 账单」的历史会整段为空。后端启动时会自动跑一次全量回填，这里做两件事：
 *
 * 1. 如实告知状态（回填中 / 仍缺 / 已就绪），避免运维对着一张空表猜；
 * 2. 给显式「历史重算」出口（幂等，可重复点），提示可关。
 *
 * 不伪造数据：早于明细保留期的历史既无明细也无汇总，无法还原——文案直接说明。
 */
import { useState } from "react";
import { DatabaseZap, X } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { tr } from "../../i18n";
import { api } from "../../api/client";
import { adminKey } from "../../api/hooks";
import { Button, Notice } from "../../ui";

interface HourlyBackfillPanelProps {
  username: string | undefined;
  /** 只有 operator+ 能读状态与触发重算（后端同样拦截） */
  isOperator: boolean;
}

export function HourlyBackfillPanel({ username, isOperator }: HourlyBackfillPanelProps) {
  const client = useQueryClient();
  // 手动重算的即时反馈：后端同步返回「这次重算了多少行 / 是否跳过」。
  const [notice, setNotice] = useState<string | null>(null);

  const status = useQuery({
    queryKey: adminKey(username, "stats-hourly-backfill"),
    queryFn: api.statsHourlyBackfillStatus,
    // 回填是后台任务，跑着的时候要自己变绿：轮询只在「在跑 / 仍缺」时开
    refetchInterval: (query) => {
      const data = query.state.data;
      return data && (data.running || data.pending) ? 5_000 : false;
    },
    enabled: isOperator,
  });

  const run = useMutation({
    mutationFn: api.statsHourlyBackfillRun,
    onSuccess: (result) => {
      setNotice(
        result.skipped === "running"
          ? tr("回填已在运行，稍后刷新查看结果")
          : result.skipped === "not_needed"
            ? tr("小时汇总已经是最新，无需重算")
            : tr("已重算 {0} 行小时汇总", [result.rows]),
      );
      void client.invalidateQueries({
        queryKey: adminKey(username, "stats-hourly-backfill"),
      });
    },
    onError: () => setNotice(tr("重算失败，请稍后重试")),
  });

  const dismiss = useMutation({
    mutationFn: api.statsHourlyBackfillDismiss,
    onSuccess: () => {
      void client.invalidateQueries({
        queryKey: adminKey(username, "stats-hourly-backfill"),
      });
    },
  });

  const data = status.data;
  // viewer / 未加载 / 已关提示 / 已就绪且没在跑 → 什么都不显示（工具区不该常驻噪音）
  if (!isOperator || !data) return null;
  if (!data.pending && !data.running) return null;
  if (data.dismissed && !data.running) return null;

  return (
    <div data-testid="stats-hourly-backfill">
      <Notice tone={data.running ? "accent" : "warn"}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <DatabaseZap className="size-4 shrink-0" />
        <span className="font-medium">
          {data.running
            ? tr("正在回填历史小时汇总（后台执行，期间统计照常展示现有数据）")
            : tr("历史小时汇总尚未回填：按凭证统计与按 Key 账单缺少升级前的数据")}
        </span>
        <span className="text-xs">
          {tr("只回填仍在 {0} 天明细保留期内的部分；更早的历史无法恢复。", [
            data.retention_days,
          ])}
        </span>
        {/* 孤儿行与缺口分开说：重算（REPLACE、不删行）消不掉它们，零值也如实显示 0。 */}
        <span className="text-xs">
          {tr("汇总有、明细已无：小时侧 {0} 行 / 全维度侧 {1} 行（重算不会清理）", [
            data.hourly_orphans,
            data.dim_orphans,
          ])}
        </span>
        <div className="ml-auto flex items-center gap-2">
          {notice ? <span className="text-xs">{notice}</span> : null}
          <Button
            variant="default"
            size="sm"
            disabled={run.isPending || data.running}
            onClick={() => run.mutate()}
          >
            {run.isPending ? tr("重算中…") : tr("历史重算")}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            aria-label={tr("关闭提示")}
            title={tr("关闭提示")}
            onClick={() => dismiss.mutate()}
          >
            <X className="size-4" />
          </Button>
        </div>
        </div>
      </Notice>
    </div>
  );
}
