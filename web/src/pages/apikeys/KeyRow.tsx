import { Gauge, Pencil, Share2, Trash2 } from "lucide-react";
import { tr } from "../../i18n";
import { type ApiKeyWindow, USAGE_WINDOW_LABELS } from "../../api/apiKeys";
import { formatTime } from "../../api/display";
import {
  quotaOf,
  quotaSummary,
  usageLabel,
  usageOf,
} from "../../api/keyQuota";
import type { ApiKey } from "../../api/types";
import { Button, TableCell, TableRow } from "../../ui";
import { providerBindingLabel } from "./meta";

/**
 * 列表行：纯展示 + 行内动作回调。
 *
 * 行内状态（删除二次确认、正在编辑的配额/策略、导入对话框）仍由页面壳持有——
 * 这里只把「点了哪一行」传回去，不复制一份状态。
 */
export function KeyRow({
  item,
  window,
  providers,
  confirming,
  onRemove,
  onCancelDelete,
  onEdit,
  onEditQuota,
  onImport,
  onConfirmDelete,
}: {
  item: ApiKey;
  /** 用量窗口（today / 7d / 30d）：仅影响「用量」列文案。 */
  window: ApiKeyWindow;
  /** 可绑定渠道（后端下发）：动态通用渠道的展示名要从这里查。 */
  providers: string[];
  confirming: boolean;
  onRemove: (id: string) => void;
  onCancelDelete: () => void;
  onEdit: (key: ApiKey) => void;
  onEditQuota: (key: ApiKey) => void;
  onImport: (key: ApiKey) => void;
  onConfirmDelete: (id: string) => void;
}) {
  return (
    <TableRow key={item.id}>
      <TableCell label={tr("名称")}>{item.name || "—"}</TableCell>
      <TableCell label="Key" className="font-mono text-xs">{item.preview}</TableCell>
      <TableCell label={tr("渠道")} className="text-xs" data-testid={`key-binding-${item.id}`}>
        {providerBindingLabel(item.provider_binding, providers)}
      </TableCell>
      <TableCell label={tr("到期")} className="text-xs tabular-nums" data-testid={`key-expires-${item.id}`}>
        {item.expires_at ? formatTime(item.expires_at) : tr("永不过期")}
      </TableCell>
      <TableCell label={tr("最后使用")} className="text-xs tabular-nums">
        {item.last_used_at ? formatTime(item.last_used_at) : tr("从未使用")}
      </TableCell>
      <TableCell label={tr("来源 IP")} className="font-mono text-xs" data-testid={`key-ips-${item.id}`}>
        {item.allowed_ips || tr("不限制")}
      </TableCell>
      <TableCell label={tr("模型白名单")} className="font-mono text-xs" data-testid={`key-models-${item.id}`}>
        {item.allowed_models || tr("不限制")}
      </TableCell>
      <TableCell label={tr("配额")} className="text-xs" data-testid={`key-quota-${item.id}`}>
        {quotaSummary(quotaOf(item))}
      </TableCell>
      {/* 用量三段（次数 / token / 成本）在 1440 下会顶宽：允许换行并锁 10rem，
          否则动作列被挤出卡片、出现横向滚动。 */}
      <TableCell
        label={tr("用量 · {0}", [USAGE_WINDOW_LABELS[window]()])}
        className="max-w-40 whitespace-normal text-xs"
        data-testid={`key-usage-${item.id}`}
      >
        {usageLabel(usageOf(item), window)}
      </TableCell>
      <TableCell label={tr("创建时间")} className="text-xs tabular-nums">
        {formatTime(item.created_at)}
      </TableCell>
      <TableCell label={tr("操作")} className="text-right">
        {confirming ? (
          <span className="inline-flex gap-2">
            <Button size="sm" variant="danger" onClick={() => onRemove(item.id)}>
              {tr("确认删除")}
            </Button>
            <Button size="sm" variant="ghost" onClick={onCancelDelete}>
              {tr("取消")}
            </Button>
          </span>
        ) : (
          /* 图标按钮 + aria-label：四个文字按钮在 1440 下会换行成竖排，
             把整行撑到 150px 高。图标保留完整的无障碍名与 title。 */
          <span className="inline-flex flex-nowrap justify-end gap-1">
            <Button
              size="icon"
              variant="ghost"
              aria-label={tr("编辑")}
              title={tr("编辑")}
              data-testid={`edit-key-${item.id}`}
              onClick={() => onEdit(item)}
            >
              <Pencil className="size-3.5" />
            </Button>
            <Button
              size="icon"
              variant="ghost"
              aria-label={tr("配额")}
              title={tr("配额")}
              data-testid={`edit-quota-${item.id}`}
              onClick={() => onEditQuota(item)}
            >
              <Gauge className="size-3.5" />
            </Button>
            <Button
              size="icon"
              variant="ghost"
              aria-label={tr("导入 CC Switch")}
              title={tr("导入 CC Switch")}
              data-testid={`import-ccswitch-${item.id}`}
              onClick={() => onImport(item)}
            >
              <Share2 className="size-3.5" />
            </Button>
            <Button
              size="icon"
              variant="ghost"
              aria-label={tr("删除")}
              title={tr("删除")}
              data-testid={`delete-key-${item.id}`}
              onClick={() => onConfirmDelete(item.id)}
            >
              <Trash2 className="size-3.5" />
            </Button>
          </span>
        )}
      </TableCell>
    </TableRow>
  );
}
