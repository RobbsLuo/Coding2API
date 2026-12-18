import {
  ArrowDownIcon,
  CalendarCheck,
  Cookie,
  Download,
  Gauge,
  HeartPulse,
  History,
  KeyRound,
  MoreHorizontal,
  Pencil,
  Pin,
  Power,
  Radio,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Tag,
  Trash2,
} from "lucide-react";
import {
  cooldownRemaining,
  credentialState,
  expiringQuotaLabel,
  formatDuration,
  formatNumber,
  formatTime,
  hasQuotaProbe,
  healthView,
  QUOTA_UNIT,
  quotaSemantics,
  credentialStateLabel,
  STATE_TONE,
  tokenExpiryView,
} from "../../api/display";
import type { Credential } from "../../api/types";
import { editMeta } from "../../api/credentials";
import type { Ledger } from "../../lib/credentialList";
import { tr, useI18n } from "../../i18n";
import { ColumnHint, LongTextTip } from "../../components/Tip";
import { SortableHead } from "../../components/SortableHead";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "../../components/ui/dropdown-menu";
import { Badge, Button, Checkbox, TableCell, TableHead, TableRow } from "../../ui";
import type { Actions } from "./actions";
import { ModelCooldownList, PackageLadder, TokenExpiry } from "./cells";
import { supportsActivity, supportsCheckin, supportsGrowth } from "./helpers";

/**
 * 列头行：**迁移到每个展开的渠道组内部**，不再是全局表头。
 *
 * 折叠态下组头本身就是一张渠道仪表盘，列名没有对应内容；只有展开某组时才需要
 * 「这一列是什么」的锚点。所以列头跟着展开区走，并在滚动容器里吸顶（`[&>th]:sticky`）。
 *
 * `[&>th]:bg-muted` 必须不透明：基类给 tr 设的是 `bg-muted/40`，滚动时行内容
 * 会从半透明的表头底色里透出来。`testId` 带渠道前缀——多个组同时展开时，
 * 同一列会渲染多份，不带前缀会撞 id。
 */
export function ColumnHeaderRow({
  groupKey,
  canWrite,
  showGrowth,
  sort,
  order,
  toggle,
}: {
  groupKey: string;
  canWrite: boolean;
  showGrowth: boolean;
  sort: string;
  order: "asc" | "desc";
  toggle: (columnKey: string) => void;
}) {
  const { t } = useI18n();
  return (
    <TableRow
      data-testid={`column-header-${groupKey}`}
      className="hover:bg-transparent [&>th]:sticky [&>th]:top-0 [&>th]:z-10 [&>th]:h-9 [&>th]:bg-muted"
    >
      {/* 选择列：列头留空（每行的 checkbox 由 Row 渲染，组头的全选在组标题行）。
          必须与 Row 的 checkbox 格一一对应，否则表格 auto 布局会整列错位。 */}
      {canWrite && <TableHead className="w-8" aria-hidden />}
      <SortableHead label={t("col.nickname")} columnKey="nickname" active={sort === "nickname"}
                    direction={order} onToggle={toggle} testId={`sort-${groupKey}-nickname`}
                    hint={<ColumnHint text={t("row.nicknameHint")} />} />
      <SortableHead label={t("col.health")} columnKey="health" active={sort === "health"}
                    direction={order} onToggle={toggle} testId={`sort-${groupKey}-health`}
                    hint={<ColumnHint text={t("row.healthHint")} />} />
      <SortableHead label={t("col.quota")} columnKey="quota_remaining"
                    active={sort === "quota_remaining"} direction={order}
                    onToggle={toggle} testId={`sort-${groupKey}-quota_remaining`}
                    hint={<ColumnHint text={t("row.quotaHint")} />} />
      <SortableHead label={t("col.token")} columnKey="token_expires_at"
                    active={sort === "token_expires_at"} direction={order}
                    onToggle={toggle} testId={`sort-${groupKey}-token_expires_at`}
                    hint={<ColumnHint text={t("row.tokenHint")} />} />
      {/* 成长中心列只在支持的渠道出现：其余渠道后端没有 growth 能力，常驻一列只会整列「—」。
          **但列数必须恒定**：表格是 auto 布局，少一格会重算整张表的列宽，下面展开的组
          就会整列错位（操作列从 1207 跳到 926）。故不支持的渠道用一个空占位格顶住，
          而不是让操作列 colSpan 吃掉——占位格不参与内容定宽，列宽口径才不变。 */}
      {showGrowth ? (
        <SortableHead label={t("col.growth")} columnKey="growth_last_run_at"
                      active={sort === "growth_last_run_at"} direction={order}
                      onToggle={toggle} testId={`sort-${groupKey}-growth_last_run_at`}
                      hint={<ColumnHint text={t("col.growthHint")} />} />
      ) : (
        <TableHead aria-hidden />
      )}
      {canWrite && (
        <TableHead className="text-right"><span className="inline-flex items-center gap-1">{t("col.actions")}<ColumnHint text={t("col.actionsHint")} /></span></TableHead>
      )}
    </TableRow>
  );
}

export function Row({
  credential,
  ledger,
  now,
  expiryWindow,
  expirySecondaryWindow,
  tokenWarning,
  canWrite,
  showGrowth,
  busy,
  selected,
  onSelect,
  confirming,
  creditsOpen,
  onConfirmDelete,
  actions,
}: {
  credential: Credential;
  /** 本行讲哪一本账：credits＝CodeArts 积分，pool＝其余渠道的套餐/每日池余额 */
  ledger: Ledger;
  now: number;
  expiryWindow: number;
  expirySecondaryWindow: number;
  tokenWarning: number;
  canWrite: boolean;
  showGrowth: boolean;
  busy: boolean;
  selected: boolean;
  onSelect: (credentialId: string, checked: boolean) => void;
  confirming: boolean;
  creditsOpen: boolean;
  onConfirmDelete: (id: string | null) => void;
  actions: Actions;
}) {
  const { t } = useI18n();
  // 本行讲哪本账由渠道决定（`providerLedger`）：数值、口径说明、流水入口都按
  // 它取——两本账在上游是两套接口、量级差一个数量级，混在一行里会被读成
  // 同一本账的两次读数。CodeArts 的额度来自积分接口，其余渠道是套餐口径。
  const creditsLedger = ledger === "credits";
  const remaining = credential.quota_remaining;
  const total = credential.quota_total;
  // 到期积分：与额度同源（后端按凭证自己的阶梯算好）。
  const expiring = expiringQuotaLabel(
    credential.quota_expiring_credits, expiryWindow, "primary", tr(QUOTA_UNIT));
  // 次窗口只在**比主窗口多**时才渲染：7 天窗口是 36h 的超集，两块数字相同
  // 说明没有「超出主窗口的部分」，再列一行只是把同一个数字说两遍。它的作用是
  // 解释「36h 内没有到期积分、但一周内会过期」的账号为何仍被优先选中。
  const expiringSecondary = !expiring
    ? expiringQuotaLabel(
        credential.quota_expiring_credits_secondary,
        expirySecondaryWindow,
        "secondary",
        tr(QUOTA_UNIT),
      )
    : null;
  const health = healthView(credential.health, credential.provider);
  const state = credentialState(credential, now);
  const cooldown = cooldownRemaining(credential.cooling_until, now);
  const tokenExpiry = tokenExpiryView(
    credential.token_expires_at, tokenWarning, now, credential.token_issued_at,
    credential.refreshable);

  // 抽屉由调用方渲染成**独立的下一行**（见 TableBody）：塞进本行的最后一个单元格
  // 只会挤在「操作」列里——同行内的 colSpan 不生效，整行高度会被拉坏。
  return (
    <TableRow data-testid={`row-${credential.id}`}>
      {/* 选择格：与 ColumnHeaderRow 的空表头一一对应（列数恒定）。
          checkbox 只负责勾选，不触发任何行级动作——误点空白处不应产生副作用。 */}
      {canWrite && (
        <TableCell label={t("col.select")} data-label-key="select" className="w-8">
          <Checkbox
            checked={selected}
            disabled={busy}
            aria-label={`${t("row.selectAria")}${credential.nickname || credential.id.slice(0, 12)}`}
            data-testid={`select-${credential.id}`}
            onCheckedChange={(checked) => onSelect(credential.id, checked === true)}
          />
        </TableCell>
      )}
      <TableCell label={t("col.nickname")}>
        {/* 渠道名不在这里重复：它已在组头（按渠道分组后，同一组内所有行的渠道名
            完全相同）。昵称单独占一行，「已指定」紧贴昵称。 */}
        <div className="flex min-w-0 items-center gap-2">
          <span
            className="truncate font-medium"
            title={credential.nickname || credential.id.slice(0, 12)}
          >
            {credential.nickname || credential.id.slice(0, 12)}
          </span>
          {credential.pinned === 1 && <Badge tone="accent">{t("row.pinned")}</Badge>}
          {credential.limits && (
            <span data-testid={`limits-badge-${credential.id}`}>
              <Badge tone="muted">{t("row.limitsBadge")}</Badge>
            </span>
          )}
          {/* 账号级模型白名单（v39）：有值时给个徽章，否则「这个号为什么没被
              选中」在列表上完全看不出来。加载态由 editMeta 兜默认值（无则空串）。 */}
          {editMeta(credential).allowed_models !== "" && (
            <span
              data-testid={`models-badge-${credential.id}`}
              title={`${t("row.modelsBadgeTitle")}${editMeta(credential).allowed_models}`}
            >
              <Badge tone="muted">{t("row.modelsBadge")}</Badge>
            </span>
          )}
          {/* 标签紧贴昵称（它是这一行的记号）：最多显示两个，多余的收成 +N 并
              在 title 里给全量，避免长标签把昵称挤到省略号。 */}
          {credential.tags.length > 0 && (
            <span
              className="flex shrink-0 items-center gap-1"
              data-testid={`tags-${credential.id}`}
              title={credential.tags.join(" / ")}
            >
              {credential.tags.slice(0, 2).map((tag) => (
                <Badge key={tag} tone="muted">{tag}</Badge>
              ))}
              {credential.tags.length > 2 && (
                <span className="text-xs text-muted-foreground">
                  +{credential.tags.length - 2}
                </span>
              )}
            </span>
          )}
        </div>
      </TableCell>
      <TableCell label={t("col.health")}>
        {/* 状态 + 健康度合并成一列：两个 Badge 同行，附加说明换行小字 */}
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge tone={STATE_TONE[state]}>{credentialStateLabel(state)}</Badge>
            <Badge tone={health.tone}>{health.label}</Badge>
          </div>
          {state === "cooling" && (
            <div className="text-xs text-muted-foreground">
              {formatDuration(cooldown)}
              {credential.cooling_kind === "restricted" && (
                // 账号被上游收回对话权限：cookie 和额度都还在，重贴/换号都无效。
                // 必须与普通「冷却中」分开说，否则运维会去重贴 Cookie。
                <span className="ml-1 text-amber-600 dark:text-amber-500">
                  {t("row.restricted")}
                </span>
              )}
            </div>
          )}
          {credential.disabled_reason && state === "disabled" && (
            <div className="text-xs text-muted-foreground">
              {credential.disabled_reason}
            </div>
          )}
        </div>
      </TableCell>
      <TableCell label={t("col.quota")} className="text-xs">
        <div className="flex flex-wrap items-baseline gap-x-2">
          {/* 数字与流水入口同处一个 inline-flex：按钮跟数字做行内居中对齐，
              而不是与整行 baseline 对齐（图标按钮没有文字基线，会明显偏低）。 */}
          <span className="inline-flex items-center gap-1">
            <span
              // 周期语义（本周期剩余 / 账户剩余 / 积分余额 / 重置日期）
              // 从独立的第三行收进数字的悬浮说明：同一渠道所有行的这句话几乎
              // 完全一样，逐行复读只是把行高撑高一倍。虚线下划线提示可悬浮。
              className="cursor-help underline decoration-dotted underline-offset-2"
              title={quotaSemantics(credential)}
            >
              {formatNumber(remaining)} / {formatNumber(total)}
            </span>
            {/* 流水入口紧贴它要解释的数字：曾经在「更多操作」菜单里，打开前看不到
                任何余额上下文。下箭头是行内展开语义（非弹层），展开后箭头翻转。
                仅 admin/operator 可用——接口本身就是该门槛。zen / kilo 免费层没有
                额度接口、也没有额度探测，流水恒为空，入口只会给出空抽屉，不渲染。
                `ledger` 按本行讲的那本账传（CodeArts＝积分账），否则会读到另一本账。 */}
            {canWrite && hasQuotaProbe(credential.provider) && (
              <Button
                // 项目封装的 Button：variant="default" 即 shadcn 的 outline
                variant="default"
                size="icon"
                aria-label={t("row.creditsAria")}
                aria-expanded={creditsOpen}
                title={t(creditsLedger ? "row.creditsTitleCredits" : "row.creditsTitlePool")}
                data-testid={`credits-${credential.id}`}
                onClick={() => actions.credits(credential, ledger)}
                // 与数字同处一个 inline-flex items-center：图标按钮没有文字基线，
                // 靠 baseline 对齐会明显偏低。不要再加 translate 微调——按钮
                // 中心与数字墨迹中心实测只差 0.26px（12px 字号），属亚像素。
                className={`size-4 shrink-0 ${
                  creditsOpen ? "text-foreground" : "text-muted-foreground"
                }`}
              >
                <ArrowDownIcon
                  className={`size-2 transition-transform ${creditsOpen ? "rotate-180" : ""}`}
                />
              </Button>
            )}
            <ModelCooldownList credential={credential} now={now} />
          </span>
          {/* 套餐明细：CodeBuddy / TRAE 的权益包与 CodeArts 的积分包都走这里。 */}
          {<PackageLadder credential={credential} />}
        </div>
        {/* 到期积分：直接来自后端按凭证自己的阶梯算好的窗口内到期额。 */}
        {expiring && (
          <div className="text-warn" data-testid="quota-expiring">
            {expiring}
          </div>
        )}
        {expiringSecondary && (
          <div className="text-warn-ink" data-testid="quota-expiring-secondary">
            {expiringSecondary}
          </div>
        )}
      </TableCell>
      <TableCell label={t("col.token")} className="text-xs">
        <TokenExpiry credential={credential} view={tokenExpiry} />
      </TableCell>
      {showGrowth && (
        <TableCell label={t("col.growth")} className="text-xs text-muted-foreground">
          {credential.growth_last_result ? (
            // 汇报可能很长（多步领取串成一行）：限宽单行截断，hover 看全文
            <LongTextTip content={credential.growth_last_result}>
              <div data-testid={`growth-${credential.id}`} className="max-w-[22rem]">
                <div className="truncate">{credential.growth_last_result}</div>
                <div className="text-muted-foreground">
                  {formatTime(credential.growth_last_run_at)}
                </div>
              </div>
            </LongTextTip>
          ) : (
            <span>—</span>
          )}
        </TableCell>
      )}
      {/* 同 ColumnHeaderRow：不支持的渠道用一个空占位格顶住成长中心那一列，
          列数恒定，操作列才落在同一列上（表格是 auto 布局）。 */}
      {!showGrowth && <TableCell aria-hidden />}
      {canWrite && (
        <TableCell label={t("col.actions")}>
          <div className="flex items-center justify-end gap-1">
            {confirming ? (
              <>
                <Button
                  size="sm"
                  variant="danger"
                  disabled={busy}
                  onClick={() => actions.remove(credential)}
                >
                  {t("row.confirmDelete")}
                </Button>
                <Button size="sm" variant="ghost" onClick={() => onConfirmDelete(null)}>
                  {t("common.cancel")}
                </Button>
              </>
            ) : (
              <>
                {/* 探测 / 签到是高频日常动作，从「更多」菜单提出来常驻，
                    少一次点击；其余低频动作仍收在菜单里。
                    zen / kilo 免费层探测无意义（上游无额度接口，探测恒失败）；
                    签到现全渠道支持（CodeArts 已接入）。 */}
                {hasQuotaProbe(credential.provider) && (
                  <>
                    <Button
                      size="sm"
                      variant="default"
                      disabled={busy}
                      data-testid={`probe-${credential.id}`}
                      onClick={() => actions.probe(credential)}
                    >
                      <RefreshCw className="size-3.5" /> {t("row.probe")}
                    </Button>
                    {supportsCheckin(credential.provider) && (
                      <Button
                        size="sm"
                        variant="default"
                        disabled={busy}
                        data-testid={`checkin-${credential.id}`}
                        onClick={() => actions.checkin(credential)}
                      >
                        <CalendarCheck className="size-3.5" /> {t("row.checkin")}
                      </Button>
                    )}
                  </>
                )}
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      size="icon"
                      variant="ghost"
                      aria-label={t("row.actionsAria")}
                      disabled={busy}
                      data-testid={`actions-${credential.id}`}
                    >
                      <MoreHorizontal />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end" className="w-44">
                    {supportsGrowth(credential.provider) && (
                      <DropdownMenuItem
                        onSelect={() => actions.growth(credential)}
                        title={t("menu.growthTitle")}
                      >
                        <Sparkles className="size-4" /> {t("menu.growth")}
                      </DropdownMenuItem>
                    )}
                    {supportsActivity(credential.provider) && (
                      <DropdownMenuItem onSelect={() => actions.activity(credential)}>
                        <Radio className="size-4" /> {t("menu.activity")}
                      </DropdownMenuItem>
                    )}
                    {supportsCheckin(credential.provider) && (
                      <DropdownMenuItem
                        onSelect={() => actions.checkinLog(credential)}
                        title={t("menu.checkinLogTitle")}
                      >
                        <History className="size-4" /> {t("menu.checkinLog")}
                      </DropdownMenuItem>
                    )}
                    <DropdownMenuSeparator />
                    {credential.disabled === 1 && (
                      <DropdownMenuItem onSelect={() => actions.revive(credential)}>
                        <HeartPulse className="size-4" /> {t("menu.revive")}
                      </DropdownMenuItem>
                    )}
                    {credential.disabled === 1 && (
                      <DropdownMenuItem
                        onSelect={() => actions.forceRevive(credential)}
                        title={t("menu.forceReviveTitle")}
                      >
                        <HeartPulse className="size-4" /> {t("menu.forceRevive")}
                      </DropdownMenuItem>
                    )}
                    <DropdownMenuItem onSelect={() => actions.toggle(credential)}>
                      {/* 「取消暂停」而非「恢复」：菜单里 disabled=1 那条已叫「恢复」
                          （revive，解除 session 死亡硬禁用），两者撞名会误操作 */}
                      <Power className="size-4" /> {t(credential.enabled === 1 ? "menu.pause" : "menu.resume")}
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => actions.pin(credential)}>
                      <Pin className="size-4" /> {t(credential.pinned === 1 ? "menu.unpin" : "menu.pin")}
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => actions.limits(credential)}>
                      <Gauge className="size-4" />
                      {t(
                        credential.limits || editMeta(credential).allowed_models
                          ? "menu.editLimits"
                          : "menu.setLimits",
                      )}
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => actions.tags(credential)}>
                      <Tag className="size-4" />
                      {t(credential.tags.length ? "menu.editTags" : "menu.setTags")}
                    </DropdownMenuItem>
                    <DropdownMenuItem onSelect={() => actions.nickname(credential)}>
                      <Pencil className="size-4" />
                      {t("menu.editNickname")}
                    </DropdownMenuItem>
                    <DropdownMenuItem
                      onSelect={() => actions.weight(credential)}
                      title={t("menu.weightTitle")}
                    >
                      <Gauge className="size-4" />
                      {credential.routing_weight
                        ? `${t("menu.weight")}${credential.routing_weight}`
                        : t("menu.setWeight")}
                    </DropdownMenuItem>
                    {credential.provider === "raccoon" && (
                      <DropdownMenuItem
                        onSelect={() => actions.loginSecret(credential)}
                        title={t("menu.loginSecretTitle")}
                      >
                        <KeyRound className="size-4" /> {t("menu.loginSecret")}
                        {credential.login_secret === 1 && (
                          <span className="text-muted-foreground">{t("menu.saved")}</span>
                        )}
                      </DropdownMenuItem>
                    )}
                    {["qoder", "codearts"].includes(credential.provider) && (
                      <DropdownMenuItem
                        onSelect={() => actions.webCookie(credential)}
                        title={t("menu.webCookieTitle")}
                      >
                        <Cookie className="size-4" /> {t("menu.webCookie")}
                        {credential.web_cookie_state === "expired" && (
                          <span className="text-destructive">{t("menu.cookieExpired")}</span>
                        )}
                      </DropdownMenuItem>
                    )}
                    {["codebuddy", "codebuddy_intl"].includes(credential.provider) && (
                      <DropdownMenuItem
                        onSelect={() => actions.sanitize(credential)}
                        title={t("menu.sanitizeTitle")}
                      >
                        <ShieldCheck className="size-4" /> {t("menu.sanitize")}
                        {credential.sanitize_markers === true && (
                          <span className="text-muted-foreground">{t("menu.sanitizeOn")}</span>
                        )}
                        {credential.sanitize_markers === false && (
                          <span className="text-muted-foreground">{t("menu.sanitizeOff")}</span>
                        )}
                      </DropdownMenuItem>
                    )}
                    <DropdownMenuItem
                      onSelect={() => actions.export(credential)}
                      title={t("menu.exportTitle")}
                    >
                      <Download className="size-4" /> {t("menu.export")}
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem
                      onSelect={() => onConfirmDelete(credential.id)}
                      className="text-destructive focus:text-destructive focus:bg-destructive/10"
                    >
                      <Trash2 className="size-4" /> {t("menu.delete")}
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              </>
            )}
          </div>
        </TableCell>
      )}
    </TableRow>
  );
}
