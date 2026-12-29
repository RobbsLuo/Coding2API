/**
 * 健康度四态与配额周期语义的展示规则（全站共用）。
 *
 * 后端把「未探测 / 已耗尽 / 已知剩余百分比」编码为 null / -1 / 0-100，
 * 展示层必须区分它们，否则探测失败会被误读成「没额度」。null 还要再分两种：
 * 免费层（zen / kilo）上游根本没有额度接口，「探也没用」，与「该探但没探到」
 * 是两回事——前者不该提示用户去点「探测」。
 */

import type { AlertEvent, Credential, Health, ModelCooldown, ProbeFailureReason, UpstreamLevel } from "../api/types";
import { auditActionMsgid, getTrLang, tr } from "../i18n";
import { providerLabel } from "./providers";

export type HealthKind = "known" | "unknown" | "noprobe" | "exhausted";

export interface HealthView {
  kind: HealthKind;
  /** 0-100，仅 known 时有值 */
  percent: number | null;
  label: string;
  tone: "ok" | "warn" | "danger" | "muted";
}

/** 该渠道是否有额度探测：免费层（zen / kilo）上游没有额度接口，探也没用。 */
export function hasQuotaProbe(provider: string): boolean {
  return provider !== "zen" && provider !== "kilo";
}

/**
 * 健康度视图。`provider` 决定 null 落到「未探测」还是「无探测」：
 * 省略时按「未探测」处理（仅用于不关心渠道的旧调用点）。
 */
export function healthView(health: Health, provider?: string): HealthView {
  if (health === null || health === undefined) {
    if (provider !== undefined && !hasQuotaProbe(provider)) {
      return { kind: "noprobe", percent: null, label: tr(tr("无探测")), tone: "muted" };
    }
    return { kind: "unknown", percent: null, label: tr(tr("未探测")), tone: "muted" };
  }
  if (health < 0) {
    return { kind: "exhausted", percent: 0, label: tr(tr("已耗尽")), tone: "danger" };
  }
  const tone = health >= 50 ? "ok" : health > 0 ? "warn" : "danger";
  return { kind: "known", percent: health, label: `${health}%`, tone };
}

/**
 * 周期语义：CodeBuddy 的额度随周期重置，TRAE 是单调递减的账户余额，
 * Zen / Kilo 走免费层、上游没有额度接口（探测恒为「未知」），
 * CodeArts 是**积分余额**（内置模型按积分计费，按积分包到期日作废）。
 *
 * 判定依据是**渠道类型**，不是 quota_cycle_end 是否存在：
 * CodeBuddy 未探测时 cycle_end 同样是 null，而按 cycle_end 推断会把它
 * 错标成 TRAE 的「账户剩余（单调递减）」。
 */
export function quotaSemantics(credential: Credential): string {
  if (credential.provider === "zen" || credential.provider === "kilo") {
    return tr(tr("免费层（无额度接口）"));
  }
  // TRAE 是单调递减的账户余额（上游无周期重置）
  if (credential.provider === "trae") {
    return tr(tr("账户剩余（单调递减）"));
  }
  // CodeArts 的额度就是积分（内置模型计费，上游数值本身即积分，不经折算）；
  // 积分包各自有到期日，用完不掉，到期即作废，故不说「本周期」。
  if (credential.provider === "codearts") {
    if (!credential.quota_cycle_end) {
      return tr(tr("积分余额（内置模型计费，按积分包到期日作废）"));
    }
    const date = quotaDate(credential.quota_cycle_end);
    return tr(tr("积分余额（内置模型计费），最早 {0} 到期"), [date]);
  }
  // officeAce 的积分就是主账（新用户一次性 + 每日签到各发一笔），每笔有
  // 独立到期时间、不一并重置，故按「余额 + 逐笔到期」描述，不能说成本周期。
  if (credential.provider === "officeace") {
    return tr(tr("积分余额（逐笔到期，新用户与每日签到各自计时）"));
  }
  // Qoder：套餐内额度按周期重置，但签到/活动赠送的积分逐笔到期；网页 Cookie
  // 探测时 `quota_cycle_end` 是**最早一个包的到期日**，不是重置日，所以文案
  // 必须说「到期」而不是「重置」。
  if (credential.provider === "qoder") {
    if (!credential.quota_cycle_end) {
      return tr(tr("积分余额（签到/赠送逐笔到期）"));
    }
    const date = quotaDate(credential.quota_cycle_end);
    return tr(tr("积分余额（签到/赠送逐笔到期），最早 {0} 到期"), [date]);
  }
  // CodeBuddy 随周期重置；未探测到重置时间时退化为本周期口径。
  if (!credential.quota_cycle_end) {
    return tr(tr("本周期剩余（未探测到重置时间）"));
  }
  const date = quotaDate(credential.quota_cycle_end);
  return tr(tr("本周期剩余，{0} 重置"), [date]);
}

/** 额度语义里嵌的日期：随界面语言换地区格式（英文界面不出现中文月份）。 */
function quotaDate(epoch: number): string {
  return new Date(epoch * 1000).toLocaleDateString(numberLocale());
}

/**
 * 额度单位统一为「积分」：CodeArts 上游直接以积分计费，CodeBuddy / TRAE /
 * Qoder / officeAce 的额度也按积分口径展示，展示层不再需要按渠道换单位。
 *
 * 渲染点必须再过一遍 `tr(QUOTA_UNIT)`：常量本身是中文源串（词典的 msgid）。
 */
export const QUOTA_UNIT = tr("积分");

/**
 * 到期指标：调度窗口内即将到期的额度（后端与选号排序同源计算）。
 *
 * 返回 null 表示「不值得展示」：渠道没有到期信息（TRAE → 后端回 null），
 * 或窗口关闭 / 确实没有额度临近过期（后端回 0）。只有关键的 0 需要藏起来。
 *
 * 主/次两个窗口共用一个函数：措辞区分开，否则两行同样的句式看不出
 * 谁是第一优先级（主窗口 36h 打平时才轮到次窗口 7 天）。
 *
 * **措辞必须带「窗口」二字**：这里的时长是调度窗口（主 36h / 次 7 天），不是
 * 某笔额度的剩余到期时间。早先写成「将在 1.5 天内过期」会被读成倒计时——
 * 实测用户反馈「积分今天到期，显示到期 1.5 天」。窗口是「在此时间段内会到期」，
 * 其中可能今天到期、也可能第 7 天才到期。
 *
 * `unit` 默认「积分」，全渠道同口径。
 */
export function expiringQuotaLabel(
  credits: number | null | undefined,
  windowSeconds: number | undefined,
  wording: "primary" | "secondary" = "primary",
  unit = tr("积分"),
): string | null {
  if (credits === null || credits === undefined) return null;
  if (credits <= 0 || !windowSeconds || windowSeconds <= 0) return null;
  const amount = formatNumber(credits);
  const window = formatDuration(windowSeconds);
  return wording === "secondary"
    ? tr("{0}窗口内共 {1} {2}将到期", [window, amount, unit])
    : tr("{0} {1}将在 {2}窗口内到期", [amount, unit, window]);
}

export function cooldownRemaining(coolingUntil: number | null, now = Date.now() / 1000): number {
  if (!coolingUntil) return 0;
  return Math.max(0, Math.ceil(coolingUntil - now));
}

export interface TokenExpiryView {
  /** 剩余秒数；到期时间未知（0）时为 null */
  remaining: number | null;
  /** 是否处于预警窗口（剩余 < 阈值；已过期为 0） */
  expiring: boolean;
  label: string;
  /**
   * 结构性不可续期：到期后无法自动刷新，只能重新粘贴凭证。
   * 与 `expiring` 是两件事——前者是「还剩多久」，这个是「到点之后有没有救」。
   */
  unrenewable: boolean;
}

/**
 * token 到期展示：剩余时间与预警都在前端按同一个时钟现算。
 *
 * 后端只给绝对 `token_expires_at`——服务端算好的「剩余秒数」不会随页面
 * tick 更新，而且阈值判定会与冷却时长各用一套口径。
 *
 * `token_expires_at` 为 0 表示**未知**（渠道没给到期信息）：此时 `remaining`
 * 为 null，展示层显示 `—` 而非「已过期」，否则拿不到到期时间会误报成预警。
 *
 * **短寿命凭证不标红**：给出 `issuedAt`（签发时间）时，若整段寿命 ≤ 预警
 * 窗口的 2 倍，说明该 token 天生就在窗口附近（CodeArts 的 STS 凭证寿命仅
 * 2h、预警窗口 1h），「即将到期」是它的常态而非异常，恒标红只会淹掉真告警
 * ——与后端 `expiring_tokens` 对短寿命凭证静音同口径。**真过期（剩余 ≤0）
 * 仍标红**：那是刷新失败、需要人工介入的信号。`issuedAt` 缺省（0 / 未传）
 * 时保持原语义（只看剩余时间），避免未知签发时间时误静音。
 */
export function tokenExpiryView(
  expiresAt: number | null | undefined,
  warningSeconds: number,
  now = Date.now() / 1000,
  issuedAt?: number | null,
  refreshable?: number | null,
): TokenExpiryView {
  if (!expiresAt || expiresAt <= 0) {
    return { remaining: null, expiring: false, label: "—", unrenewable: false };
  }
  const remaining = Math.max(0, Math.floor(expiresAt - now));
  const lifetime = issuedAt && issuedAt > 0 ? expiresAt - issuedAt : 0;
  // 预警窗口覆盖了整段寿命一半以上 → 命中窗口是常态，不标「即将到期」
  const structurallyShortLived =
    warningSeconds > 0 && lifetime > 0 && lifetime <= warningSeconds * 2;
  const expiring =
    warningSeconds > 0 &&
    remaining <= warningSeconds &&
    (!structurallyShortLived || remaining <= 0);
  return {
    remaining,
    expiring,
    label: formatDuration(remaining),
    // 只在「有到期时间」时才谈得上不可续期：没有到期时间的行无从判断，
    // 后端也给 null（见 `_refreshable_flag`）。
    unrenewable: refreshable === 1,
  };
}

export type CredentialState =
  | "ready"
  | "cooling"
  | "disabled"
  | "off"
  | "exhausted";

export function credentialState(
  credential: Credential,
  now = Date.now() / 1000,
): CredentialState {
  if (credential.disabled) return "disabled";
  if (!credential.enabled) return "off";
  if (cooldownRemaining(credential.cooling_until, now) > 0) return "cooling";
  if (credential.health !== null && credential.health < 0) return "exhausted";
  return "ready";
}

/**
 * 凭证状态的中文源串（gettext 口径的 msgid）。
 *
 * 表值**只放中文源串**，翻译交给 `credentialStateLabel` 在渲染时过 `tr`：
 * 模块级 `tr(...)` 会在加载瞬间把当时的语言冻进常量，切英文后仍渲染中文。
 */
export const STATE_LABEL: Record<CredentialState, string> = {
  ready: "可用",
  cooling: "冷却中",
  disabled: "已禁用",
  // 「已暂停」= enabled=0（管理员软开关）：只摘出对话流量，签到 / token
  // 刷新 / 成长中心 / 额度探测照常跑（实测：tasks 只检查 disabled，不检查
  // enabled）。用「暂停」而非「停用/关闭」，避免被读成整条凭证停摆。
  off: "已暂停",
  exhausted: "额度耗尽",
};

/** 凭证状态展示名：渲染时按当前语言翻译，切语言即时生效。 */
export function credentialStateLabel(state: CredentialState): string {
  return tr(STATE_LABEL[state]);
}

export const STATE_TONE: Record<CredentialState, HealthView["tone"]> = {
  ready: "ok",
  cooling: "warn",
  disabled: "danger",
  off: "muted",
  exhausted: "danger",
};

/** 生效中的模型级冷却（过期条目不上屏）。按剩余时长升序，最紧要的排最前。 */
export function activeModelCooldowns(
  credential: Credential,
  now = Date.now() / 1000,
): ModelCooldown[] {
  return [...(credential.model_cooldowns ?? [])]
    .filter((item) => item.cooling_until > now)
    .sort((left, right) => left.cooling_until - right.cooling_until);
}

/** 模型级冷却的说明：显式写出「其它模型不受影响」，否则用户会以为账号被限。 */
export function modelCooldownLabel(item: ModelCooldown): string {
  return item.reason === "blocked"
    ? tr("该账号无此模型，已避让")
    : tr("该模型限流（其它模型不受影响）");
}

export function formatDuration(seconds: number): string {
  if (seconds <= 0) return "—";
  if (seconds < 60) return tr("{0} 秒", [seconds]);
  if (seconds < 3600) return tr("{0} 分钟", [Math.ceil(seconds / 60)]);
  if (seconds < 86400) return tr("{0} 小时", [(seconds / 3600).toFixed(1)]);
  return tr("{0} 天", [(seconds / 86400).toFixed(1)]);
}

export function formatTime(epoch: number | null | undefined): string {
  if (!epoch) return "—";
  return new Date(epoch * 1000).toLocaleString(numberLocale(), { hour12: false });
}

/**
 * 时间拆成「日期 / 时刻」两段：明细表把两行摞起来显示，窄屏也不折行。
 *
 * 与 `formatTime` 同一时区口径（浏览器本地时间），只是不带上 `toLocaleString`
 * 的逗号与斜杠，方便对齐等宽字体。
 */
export function formatTimeParts(epoch: number | null | undefined): [string, string] {
  if (!epoch) return ["—", ""];
  const at = new Date(epoch * 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  return [
    `${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())}`,
    `${pad(at.getHours())}:${pad(at.getMinutes())}:${pad(at.getSeconds())}`,
  ];
}

/**
 * 相对时间（「刚刚 / 12 分钟前 / 3 小时后」），后台任务运行态用。
 *
 * `now` 默认取浏览器时钟；调用方传服务端时钟可避免浏览器偏移把刚跑完的
 * 任务显示成几小时前。未来时间给「后」，未知给破折号。
 */
export function formatAgo(epoch: number | null | undefined, now = Date.now() / 1000): string {
  if (!epoch) return "—";
  const seconds = Math.floor(epoch - now);
  if (Math.abs(seconds) < 10) return tr("刚刚");
  const label = formatDuration(Math.abs(seconds));
  return seconds > 0 ? tr("{0}后", [label]) : tr("{0}前", [label]);
}

export function auditActionLabel(code: string, fallback?: string): string {
  const msgid = auditActionMsgid(code);
  return msgid ? tr(msgid) : (fallback ?? code);
}

/** 任务报告字段的展示名；未知字段回落到原始 key（后端加字段前端不炸）。 */
// 表值只放中文源串（msgid），渲染时由 `taskReportLabel` 过 `tr`：模块级
// `tr(...)` 会把加载瞬间的语言冻进常量，切英文后仍渲染中文。
export const TASK_REPORT_LABEL: Record<string, string> = {
  attempted: "尝试",
  succeeded: "成功",
  failed: "失败",
  skipped: "跳过",
  // manual_required 分支也计入 skipped；单独一行才看得出「要去网页端手动领」
  // 而不是「刚好在退避」。缺这条时中文界面会裸出英文 `manual 0`。
  manual: "需手动领取",
  rolled_up: "汇总小时",
  purged: "清理明细",
  expired_coolings: "回收冷却",
  expired_account_coolings: "回收账号冷却",
  purged_credit_events: "回收流水",
  purged_alerts: "回收告警",
  evaluated: "评估",
  fired: "命中",
  suppressed: "静默",
  delivered: "已推送",
  result: "返回",
};

/** 把 report 字典渲染成一行「成功 3 · 失败 1」；空/未知都不隐藏。 */
export function taskReportLabel(report: Record<string, unknown> | null): string {
  if (!report) return "—";
  const parts = Object.entries(report).map(([key, value]) => {
    const zh = TASK_REPORT_LABEL[key];
    return `${zh === undefined ? key : tr(zh)} ${String(value)}`;
  });
  return parts.length ? parts.join(" · ") : tr(tr("无明细"));
}

/** 运维告警规则的展示名；未知规则回落到原始 key（后端加规则前端不炸）。
 *  取值是中文源串，渲染点用 `alertRuleLabel` 过一遍 `tr`。 */
export const ALERT_RULE_LABEL: Record<string, string> = {
  pool_empty: tr("凭证池耗尽"),
  task_failed: tr("后台任务连续失败"),
  token_expiring: tr("token 临近到期"),
  error_rate: tr("上游错误率骤升"),
  // 后三类此前没进表：告警页「规则」列直接显示 channel_dead / checkin_failing
  // 这种内部 kebab key，与同列的「token 临近到期」混排，读起来像两套系统。
  channel_dead: tr("渠道零成功"),
  checkin_failing: tr("连续签到失败"),
  key_burst: tr("单 Key 用量暴涨"),
  off_hours: tr("非工作时段请求"),
  budget: tr("当月成本预算"),
  credit_expiring: tr("积分/额度包到期"),
  // REQ-67 新增：受限凭证告警与整渠道受限升级（scope 为 provider:error_type）
  credential_restricted: tr("凭证风控限制"),
  provider_restricted: tr("整渠道风控限制"),
};

/** 告警规则展示名（英文界面下取词典；未知规则保留原始 key，便于对照后端）。 */
export function alertRuleLabel(rule: string): string {
  const zh = ALERT_RULE_LABEL[rule];
  return zh === undefined ? rule : tr(zh);
}

/** detail 是后端原样存储的 JSON 字符串；坏数据按空对象处理，别让一条脏记录崩整页。 */
function alertDetail(detail: string): Record<string, unknown> {
  try {
    const parsed: unknown = JSON.parse(detail);
    return parsed !== null && typeof parsed === "object"
      ? (parsed as Record<string, unknown>)
      : {};
  } catch {
    return {};
  }
}

function detailText(detail: Record<string, unknown>, key: string): string {
  const value = detail[key];
  return typeof value === "string" ? value.trim() : "";
}

/** 凭证 id 的形态（`cred_` + 十六进制），用来识别「这行对象是条凭证」。 */
const CREDENTIAL_ID = /^cred_[0-9a-f]{6,}$/i;

/** 凭证已删除的标注后缀：对象列需要它，文案里不留（句中插括号会读断）。 */
// 中文源串（msgid），渲染时过 `tr`：模块级 `tr(...)` 会冻住加载瞬间的语言。
const DELETED_CREDENTIAL_SUFFIX = "（凭证已删除）";

/**
 * 凭证已删除时的对象名：保留前 10 位 id 供对照日志与审计，并明确标注已删除。
 *
 * 不能直接显示完整 id——管理台的凭证列表里已经找不到它，运维对不上号；
 * 也不能空着，否则历史告警彻底失去定位线索。
 */
function credentialFallbackLabel(scope: string): string {
  return CREDENTIAL_ID.test(scope)
    ? `${scope.slice(0, 10)}${tr(DELETED_CREDENTIAL_SUFFIX)}`
    : scope;
}

/**
 * 告警「对象」列的展示名。
 *
 * `scope` 是去重与定位用的内部标识（pool / 任务 key / 凭证 id / 渠道 key /
 * budget_80），直接铺在表里与「说明」里的人类可读名称对不上号。取值优先级：
 *
 * 1. 后端联查到的凭证昵称（`scope_nickname`，带渠道区分同名账号）；
 * 2. 规则从 detail 里落库时携带的名称（任务名 / 昵称 / 用户名 / 渠道）；
 * 3. scope 原文；若它是凭证 id 且已查不到昵称，说明凭证已删除，显示短 id
 *    并标注——直接铺完整 id 会让人在凭证列表里找不到任何对应项。
 */
export function alertScopeLabel(
  alert: Pick<AlertEvent, "rule" | "scope" | "detail" | "scope_nickname" | "scope_provider">,
): string {
  const detail = alertDetail(alert.detail);
  // scope 是凭证 id 时后端已联查当前昵称：优先用它，历史行也能认出来。
  // 昵称常只是几位数字，带上渠道才能与另一渠道的同名凭证区分。
  const scopeNickname = (alert.scope_nickname ?? "").trim();
  if (scopeNickname) {
    const provider = (alert.scope_provider ?? "").trim();
    return provider ? `${scopeNickname}（${providerLabel(provider)}）` : scopeNickname;
  }
  switch (alert.rule) {
    case "pool_empty":
      return tr("凭证池");
    case "error_rate":
    case "off_hours":
      return tr("全站请求");
    case "task_failed":
      return detailText(detail, "name") || alert.scope;
    case "token_expiring":
    case "checkin_failing":
    // 到期额度独立 case（scope 是 `<凭证 id>:<到期 epoch>`，不能拿来当凭证 id
    // 联查）：优先 detail 昵称 + 渠道；没昵称时用 detail.credential_id 回落
    // 短 id（scope 整串带 epoch，直接铺出去认不出是哪个号）。
    case "credit_expiring": {
      const nickname = detailText(detail, "nickname");
      if (!nickname) {
        return credentialFallbackLabel(
          detailText(detail, "credential_id") || alert.scope.split(":")[0]);
      }
      // 昵称常只是几位数字（如 045920），带上渠道才能区分同名凭证。
      const provider = detailText(detail, "provider");
      return provider ? `${nickname}（${providerLabel(provider)}）` : nickname;
    }
    case "key_burst": {
      const username = detailText(detail, "username");
      return username ? tr("{0} 的 Key", [username]) : alert.scope;
    }
    case "channel_dead":
      return providerLabel(detailText(detail, "provider") || alert.scope);
    case "credential_restricted":
    case "provider_restricted": {
      // scope 为 `provider:error_type`：拆开分别取渠道展示名与错误码说明，
      // detail 缺席（历史行）时同样能还原，不把内部 key 直接铺在对象列。
      const [scopeProvider = "", scopeError = ""] = alert.scope.split(":");
      const provider = detailText(detail, "provider") || scopeProvider;
      const errorType = detailText(detail, "error_type") || scopeError;
      const providerText = provider ? providerLabel(provider) : "";
      const errorText = errorType ? usageErrorLabel(errorType) : "";
      return [providerText, errorText].filter(Boolean).join(" · ") || alert.scope || "—";
    }
    case "budget": {
      const level = detail.level;
      return typeof level === "number" ? tr("当月预算 {0}% 档", [level]) : alert.scope;
    }
    default:
      return alert.scope ? credentialFallbackLabel(alert.scope) : "—";
  }
}

/**
 * 告警「说明」列的展示文案。
 *
 * 历史行的 message 是落库时拼好的字符串，里面嵌的是内部标识（签到失败的
 * `cred_...`、渠道死亡的 `codebuddy_intl`），与「对象」列的可读名称对不上。
 * 能解析出可读名称时把说明里的原始 scope 一并替换掉；新写入的行本来就用
 * 昵称/展示名拼文案，替换自然不命中。
 */
export function alertMessage(
  alert: Pick<AlertEvent, "rule" | "scope" | "detail" | "scope_nickname"
    | "scope_provider" | "message">,
): string {
  const label = alertScopeLabel(alert);
  if (!alert.scope || label === alert.scope) return alert.message;
  // 「（凭证已删除）」是对象列的标注，插进句子会读断；文案里只留短 id。
  const inSentence = label.split(DELETED_CREDENTIAL_SUFFIX).join("");
  return alert.message.split(alert.scope).join(inSentence);
}

/** 数字 / 日期格式的地区：英文界面用 en-US，否则紧凑数会露出「万 / 亿」。 */
export function numberLocale(): string {
  return getTrLang() === "en" ? "en-US" : "zh-CN";
}

export function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return value.toLocaleString(numberLocale());
}

/** 大数紧凑格式（万/亿），用于 token 量级；万以下保持原样。 */
export function formatCompact(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return value.toLocaleString(numberLocale(), { notation: "compact", maximumFractionDigits: 1 });
}

/**
 * 缓存命中率：命中 token ÷ **已上报缓存的请求**的输入 token。
 *
 * 第二个参数必须传 `cached_input_tokens`（只统计上报过缓存字段的请求），
 * 不能传总 `input_tokens`：部分渠道（如 TRAE）不上报缓存，用总输入当分母会把
 * 命中率稀释成假低值。老接口没有该字段时才回落到总输入。
 *
 * 输入为 0 或缓存未上报（null）时返回 `—`——不能算比率，也不该拿 0 冒充「0%」。
 * 命中理论上不会超过输入，超出时按 100% 截断，避免出现 >100% 的怪值。
 */
export function formatCacheRate(
  cached: number | null | undefined,
  input: number | null | undefined,
): string {
  if (cached === null || cached === undefined) return "—";
  if (input === null || input === undefined || input <= 0) return "—";
  const percent = Math.min(100, Math.max(0, (cached / input) * 100));
  return `${percent.toFixed(1)}%`;
}

/**
 * 未上报缓存时的假定命中率（≈）：上游不报（如 TRAE），后端按校准比例给值。
 * 与 `formatCacheRate` 区分，前缀 ≈ 明确是推算而非上游回传。
 */
export function formatAssumedCacheRate(
  value: number | null | undefined,
): string {
  if (value === null || value === undefined) return "—";
  const percent = Math.min(100, Math.max(0, value * 100));
  return `≈${percent.toFixed(1)}%`;
}

/**
 * Credit 展示：null 显示 —；推算值（TRAE 按官方单价折算）前置
 * ≈ 表示约等于，提醒是估算而非上游回传的真实扣费。
 */
export function formatCredit(
  value: number | null | undefined,
  estimated?: boolean | number | null,
): string {
  if (value === null || value === undefined) return "—";
  const text = formatNumber(Number(value.toFixed(2)));
  return estimated ? `≈${text}` : text;
}

/**
 * 成本金额格式化：null/undefined 显示 —，否则加币种符号（¥ / $）。
 *
 * 成本是估算值且量级很小（单请求常是几厘钱），按绝对值自适应小数位：
 * ≥1 元两位、≥0.01 元四位、更小六位——否则 `toFixed(2)` 会把所有小额抹成 0。
 * `estimated` 为真时前置 ≈，提醒这是刊例价折算而非上游真实扣费。
 */
export function formatMoney(
  value: number | null | undefined,
  currency: "CNY" | "USD" = "CNY",
  estimated = true,
): string {
  if (value === null || value === undefined) return "—";
  const symbol = currency === "CNY" ? "¥" : "$";
  const magnitude = Math.abs(value);
  const digits = magnitude >= 1 ? 2 : magnitude >= 0.01 ? 4 : 6;
  const text = `${symbol}${Number(value.toFixed(digits))}`;
  return estimated ? `≈${text}` : text;
}

/** 积分变动流水的说明列：只表达归因已知度，不谎称来源。 */
/** 积分流水归因的中文源串（msgid）；渲染点过 `creditSourceLabel`，勿直接上屏。 */
export const CREDIT_SOURCE_LABEL: Record<string, string> = {
  observed: "两次探测间净变化",
  sync: "首次建立基线",
};

/** 积分流水归因展示名：未知取值原样显示（后端加来源前端不炸）。 */
export function creditSourceLabel(source: string): string {
  const zh = CREDIT_SOURCE_LABEL[source];
  return zh === undefined ? source : tr(zh);
}

/**
 * 一条积分流水的摘要文案。
 *
 * 为什么不说「签到 +5」：上游签到/成长接口不打日志，探测 diff 只能看到区间
 * 净变化，这段区间里可能同时发生签到、成长领取与对话消耗。把净变化写成
 * 某个动作的成果就是拿猜测当事实，所以这里只说「净变化」多少。
 */
export function creditEventLabel(event: {
  delta: number | null;
  before: number | null;
  after: number | null;
  source: string;
}): string {
  if (event.source === "sync") return tr("基线 {0}", [formatNumber(event.after)]);
  if (event.delta === null) {
    // 任一端未知：变化无法量化。绝不当成 0，否则「余额变未知」会被读成「没变」
    return tr("由 {0} 变为未知", [formatNumber(event.before)]);
  }
  const sign = event.delta > 0 ? "+" : "";
  return `${sign}${formatNumber(event.delta)}（${formatNumber(event.before)} → ${formatNumber(event.after)}）`;
}

/** 时长展示（耗时 / 首字延迟共用）：≥1s 以 s 计（保留 1 位小数、去尾零），否则 ms。 */
export function formatLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms >= 1000) return `${Number((ms / 1000).toFixed(1))} s`;
  return `${formatNumber(ms)} ms`;
}

/**
 * 输出速度：`94.1 tok/s`；无样本（null）显示 —。
 *
 * `estimated` 为真时前置 ≈：该值不是按生成时间（扣掉首字等待）算的，而是
 * 在没有首字数据时拿端到端耗时估算的，提醒读者别把它当同一口径比较。
 */
export function formatSpeed(tps: number | null | undefined, estimated = false): string {
  if (tps === null || tps === undefined) return "—";
  const text = `${tps.toFixed(1)} tok/s`;
  return estimated ? `≈${text}` : text;
}

/**
 * 速度合并列（分组表与请求明细表共用）：`正文 / 总产出`，单位只在末尾出现一次。
 *
 * 两个分子同分母（生成时间），正文贴合屏幕刷新速度、总产出含思考 token，故
 * 并成一列展示（列头下拉仍可分别排序）；悬停详情里写全各自的口径。任一侧
 * 无样本时该侧显示 —（正文侧还可能是「整段输出都是思考」），两侧都没有时整格
 * 就是一个 —，不渲染 `— / —`。
 */
export function formatSpeedPair(
  visible: number | null | undefined,
  total: number | null | undefined,
  estimated = false,
  withUnit = true,
): string {
  if (visible == null && total == null) return "—";
  const one = (value: number | null | undefined) =>
    value == null ? "—" : value.toFixed(1);
  const body = `${estimated ? "≈" : ""}${one(visible)} / ${one(total)}`;
  // withUnit=false：列头已经写了 tok/s，每行重复一遍要多占约 45px
  return withUnit ? `${body} tok/s` : body;
}

/** 图表 hover 数值：按指标格式化，单位用 () 包裹（耗时/首字数已含 ms/s）。 */
export function formatChartValue(value: number, metric: string): string {
  switch (metric) {
    case "tokens":
      return `${formatCompact(value)} (tokens)`;
    case "cost":
      return tr("{0} (元)", [formatMoney(value, "CNY", false)]);
    case "ttfb":
    case "latency":
      return formatLatency(value);
    case "success_rate":
    case "cache_rate":
      return formatRate(value);
    case "cost_per_request":
      return tr("{0} / 次", [formatMoney(value, "CNY", false)]);
    default:
      return tr("{0} (次)", [formatCompact(value)]);
  }
}

/**
 * 比率指标的展示：入参是 0..1 的小数，输出百分比。
 *
 * 与 `formatCacheRate` 的区别：那个收「命中 / 输入」两个原始计数并自己相除，
 * 用于表格；这里收**后端已算好的比率**（图表值），两者不能混用——把 0.4 再
 * 除一次输入会得到 0.4%。空值（无样本）给 —，不渲染 0%。
 */
export function formatRate(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${(value * 100).toFixed(1)}%`;
}

/**
 * Y 轴刻度文案。
 *
 * 为什么不复用 `formatChartValue`：轴宽有限，hover 才需要带单位
 * （`1500万 (tokens)`）。轴刻度直接渲染原始数字时会渲染 `15000000`
 * （8 个字符 ≈ 55px），超出轴宽后被裁掉左侧，看起来像缺了一位。
 *
 * - 计数 / token：紧凑格式（`1500万`），单位交给轴顶的 `METRIC_AXIS_UNIT` 写一次
 * - 成本：保留两位小数（单请求常是零点几元，`formatCompact` 的「万/亿」不适用）
 * - 耗时 / 首字：复用 `formatLatency`，与 hover 完全同口径（`850 ms` / `8.2 s`），
 *   刻度自带单位所以不再另标
 * - 比率：整百分比（轴刻度不需要小数，`40%` 比 `40.0%` 更省宽度）
 * - 单请求成本：四位有效小数的金额（量级常在 0.01–0.3 元，两位会全变成 0.00）
 */
export function formatAxisValue(value: number, metric: string): string {
  if (metric === "ttfb" || metric === "latency") {
    return formatLatency(value);
  }
  if (metric === "cost_per_request") {
    // 单请求成本量级常在 0.01–0.3 元：两位小数会让 0.028 与 0.031 都显示
    // 「0.03」，刻度看起来重复且无法分辨。按量级给 3–4 位小数。
    const digits = Math.abs(value) >= 0.1 ? 3 : 4;
    return value.toLocaleString(numberLocale(), {
      minimumFractionDigits: 0,
      maximumFractionDigits: digits,
    });
  }
  if (metric === "cost") {
    return value.toLocaleString(numberLocale(), { maximumFractionDigits: 2 });
  }
  if (metric === "success_rate" || metric === "cache_rate") {
    return `${Math.round(value * 100)}%`;
  }
  return formatCompact(value);
}

/**
 * 图表 Y 轴单位文案，写在轴顶（刻度本身不带单位，避免每格重复）。
 *
 * 耗时 / 首字不出现在这里：它们的刻度自带 `ms` / `s`，再标一次是啰嗦。
 * 比率同理（刻度自带 `%`）。
 */
// 表值只放中文源串（msgid），渲染时由 `metricAxisUnit` 过 `tr`。
export const METRIC_AXIS_UNIT: Record<string, string> = {
  requests: "次",
  tokens: "tokens",
  cost: "元",
  cost_per_request: "元/次",
};

/** 轴单位展示名：无单位（耗时 / 比率）返回 undefined，与表同口径。 */
export function metricAxisUnit(metric: string): string | undefined {
  const zh = METRIC_AXIS_UNIT[metric];
  return zh === undefined ? undefined : tr(zh);
}

/** 比率类指标（0..1）：Y 轴与 hover 都要乘 100，且空值要断线而非归零。 */
export const RATE_METRICS = new Set(["success_rate", "cache_rate"]);

/** 均值 / 比率类指标：空档（null）代表「无样本」，不是 0，图线必须断开。 */
export const SPARSE_METRICS = new Set([
  "latency",
  "ttfb",
  "success_rate",
  "cache_rate",
  "cost_per_request",
  "cost",
]);

/** 统计明细的失败类型（线值，来自后端 CONTROLLED_ERROR_TYPES）。
 *  注意与 ProbeFailureReason 不是同一套：那是探测失败，这是请求失败。 */
export type UsageErrorType =
  | "account_restricted"
  | "client_disconnect"
  | "content_rejected"
  | "context_overflow"
  | "credential_unavailable"
  | "empty_output"
  | "endpoint_rate_limited"
  | "image_format"
  | "invalid_request"
  | "model_capability"
  | "model_not_found"
  | "model_unavailable"
  | "network_error"
  | "no_healthy_credential"
  | "rate_limit"
  | "truncated_stream"
  | "unclassified_error"
  | "upstream_error"
  | "upstream_blocked"
  | "upstream_protocol"
  | "upstream_timeout"
  | "upstream_first_event_timeout"
  | "upstream_idle_timeout"
  | "cache_hit";

/** 明细失败类型的中文说明（TECHNICAL §11.2：界面只展示稳定枚举的翻译）。 */
// 表值只放中文源串（msgid），渲染时由 `usageErrorLabel` 过 `tr`。
export const USAGE_ERROR_LABEL: Record<UsageErrorType, string> = {
  account_restricted: "账号被上游限制",
  client_disconnect: "客户端中断",
  // 内容安全拒绝（COD-144）：真实归因在 access_freezes，明细单列一类便于申诉对账
  content_rejected: "内容拒绝",
  context_overflow: "上下文超限",
  credential_unavailable: "凭证失效",
  empty_output: "上游零输出",
  // 端点级限流（TRAE 4011）：整条通路被上游限流，换号/重登都无效
  endpoint_rate_limited: "渠道端点限流",
  image_format: "图片格式不支持",
  invalid_request: "请求无效",
  model_capability: "模型不支持该形态",
  model_not_found: "上游无此模型",
  model_unavailable: "该模型暂时不可用",
  network_error: "本机网络故障",
  no_healthy_credential: "无可用凭证",
  rate_limit: "额度耗尽",
  truncated_stream: "上游截断",
  unclassified_error: "未归类异常",
  upstream_error: "渠道错误",
  upstream_blocked: "上游封禁该模型",
  upstream_protocol: "渠道响应异常",
  upstream_timeout: "上游超时",
  upstream_first_event_timeout: "上游首字超时",
  upstream_idle_timeout: "上游流中断",
  // 命中行是成功行（ok=1），这里的文案只在按 error_type 裸读的地方兜底用
  cache_hit: "响应缓存命中",
};

/** 未知取值不得原样透传（TECHNICAL §11.2），兜底为「失败」。 */
export function usageErrorLabel(errorType: string | null | undefined): string {
  if (!errorType) return tr("失败");
  const zh = USAGE_ERROR_LABEL[errorType as UsageErrorType];
  return zh === undefined ? tr("失败（{0}）", [errorType]) : tr(zh);
}


export const PROBE_FAILURE_LABEL: Record<ProbeFailureReason, string> = {
  credential_rejected: tr("凭证被渠道拒绝，需重新登录"),
  rate_limited: tr("渠道限流，稍后重试"),
  upstream_unavailable: tr("渠道服务异常，与凭证无关"),
  upstream_rejected: tr("渠道拒绝了这次请求"),
  upstream_response_invalid: tr("渠道响应格式与预期不符（疑似接口变更）"),
  upstream_timeout: tr("渠道响应超时"),
  network_unreachable: tr("连不上渠道服务器，检查网络或代理"),
  unknown_error: tr("未知错误"),
};

export function probeFailureLabel(reason: ProbeFailureReason | undefined): string {
  const zh = reason ? (PROBE_FAILURE_LABEL[reason] ?? tr("未知错误")) : tr("未知错误");
  // 探测失败原因会拼进提示（「探测失败：{0}」），英文界面下必须一并翻译（COD-43）
  return tr(zh);
}

// ---------------------------------------------------------- 上游状态页

/**
 * 上游档位的中文名（与后端六档一一对应）。
 *
 * 措辞区分「故障」与「维护」：维护是计划内、不一定是问题，但也不能显示成
 * 一切正常——用户看到 429 时最需要知道的是「现在到底是不是上游在动」。
 */
// 表值只放中文源串（msgid），渲染时由 `upstreamLevelLabel` 过 `tr`。
export const UPSTREAM_LEVEL_LABEL: Record<UpstreamLevel, string> = {
  operational: "正常",
  degraded: "性能下降",
  partial: "部分中断",
  major: "重大故障",
  maintenance: "维护中",
  unknown: "未知",
};

/**
 * 上游档位 → 徽标色调。
 *
 * `partial` 与 `major` 都归 danger：两者都意味着「有模型用不了」，只是范围不同，
 * 分两种红只会让配色更碎；范围差异由文字承担。`unknown` 用 muted——抓取失败
 * 不是「上游挂了」，不该和真实故障抢同一个红色。
 */
export function upstreamLevelTone(level: UpstreamLevel): "ok" | "warn" | "danger" | "muted" {
  switch (level) {
    case "operational":
      return "ok";
    case "degraded":
      return "warn";
    case "partial":
    case "major":
      return "danger";
    case "maintenance":
      return "warn";
    default:
      return "muted";
  }
}

/** 上游档位展示名；未知取值不原样透传（与 usageErrorLabel 同一口径）。 */
export function upstreamLevelLabel(level: string): string {
  const zh = UPSTREAM_LEVEL_LABEL[level as UpstreamLevel];
  return zh === undefined ? tr("未知") : tr(zh);
}
