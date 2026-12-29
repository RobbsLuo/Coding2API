/**
 * 后端 API 契约（并行开发的唯一事实来源）。
 *
 * 后端已完成并测试通过（484 测试 / 100% 覆盖），本文件与 src/main.py 的路由一一对应。
 * 各页面只依赖本文件，不要各自猜测字段名。
 */

/**
 * 内置渠道的穷举联合类型。
 *
 * 注意：这不是「所有可能出现的渠道」。部署可以在 `GENERIC_CHANNELS` 里配
 * 任意多条标准 OpenAI 端点，每条都是独立渠道 id（`groq` / `nvidia` …），
 * 数量与名字随部署变化，前端**不可能**在类型里穷举。故 `Provider` 是
 * `BuiltinProvider | (string & {})`：内置渠道仍有字面量补全与穷举检查，
 * 动态渠道也不会被类型系统挡下。
 */
export type BuiltinProvider =
  | "codebuddy"
  | "codebuddy_intl"
  | "trae"
  | "zen"
  | "kilo"
  | "qoder"
  | "codearts"
  | "officeace"
  | "raccoon"
  | "lingxi"
  | "copilot"
  | "qwen_code"
  | "opencode_go"
  | "minimax_code"
  | "kiro";
import { tr } from "../i18n";

export type Provider = BuiltinProvider | (string & {});

/** 健康度三态：null = 未探测；-1 = 已耗尽；0-100 = 已知剩余百分比。
 * 展示层把 null 再分成「未探测」（付费渠道探测失败）与「无探测」（zen/kilo
 * 免费层上游没有额度接口）——调度口径不变，仍按 null 排在 known 之后。 */
export type Health = number | null;

/** 额度包明细（管理台悬浮展示）：各渠道的积分/权益包。 */
export interface QuotaPackage {
  /** 包名：CodeBuddy 为 PackageName；TRAE 为福利积分/每月登录赠送/签到奖励等，可能为空 */
  name: string;
  total: number;
  used: number;
  /** 到期 epoch；无到期信息为 null。CodeArts 为整份套餐到期日，非每笔积分到期日 */
  end: number | null;
  /** 7 天内即将到期的积分（CodeArts 分项包才给）；上游未提供为 null */
  expiring?: number | null;
  /** 该池是否真的可用（缺省视为可用）。小浣熊的充值池被冻结时为 false ——
   * 「看得见用不了」，与「已用完」不是一回事。 */
  usable?: boolean;
}

/** 一条 (凭证, 模型) 级冷却：模型级限流或「该渠道无此模型」负缓存。 */
export interface ModelCooldown {
  model: string;
  /** 冷却截止 epoch */
  cooling_until: number;
  /** 连续命中次数（退避升级用） */
  hits: number;
  /** "model" = 模型级限流；"blocked" = 该账号无此模型的负缓存 */
  reason: string;
}

export interface Credential {
  id: string;
  provider: Provider;
  nickname: string;
  /** 软开关：1=参与对话选号；0=暂停（只摘对话流量，后台任务照常） */
  enabled: 0 | 1;
  /** session 死亡硬禁用 */
  disabled: 0 | 1;
  disabled_reason: string | null;
  /** 手动指定（全局唯一一条为 1） */
  pinned: 0 | 1;
  health: Health;
  cooling_until: number | null;
  /** 冷却来源（ErrKind 值，如 soft/credit/plan/restricted）；null=无冷却或来源未知 */
  cooling_kind: string | null;
  err_count: number;
  quota_remaining: number | null;
  quota_total: number | null;
  /** 仅 CodeBuddy 有周期；TRAE 为 null */
  quota_cycle_end: number | null;
  /** 调度主窗口（36h）内即将到期的积分（与选号排序第一级同源）；无到期信息的渠道为 null */
  quota_expiring_credits: number | null;
  /** 调度次窗口（7 天）内即将到期的积分（主窗口打平时才参与排序的第二级）；同上 */
  quota_expiring_credits_secondary: number | null;
  /** 套餐到期阶梯 [[到期 epoch, 该套餐剩余积分]]，仅 CodeBuddy；TRAE 为 null */
  quota_expiry_ladder: [number, number][] | null;
  /** 额度包明细（含包名，仅供展示）；未探测或上游未提供时为 null */
  quota_packages: QuotaPackage[] | null;
  /** 网页明细源状态：null=未配置/未知，ok=正常，expired=网页会话失效（仅提示） */
  web_cookie_state: "ok" | "expired" | null;
  /**
   * 账号密码状态（仅小浣熊）：null/undefined=未配置，1=已保存。
   * 只表示「有没有」，密码本身不回显也不下发。
   */
  login_secret?: 1 | null;
  /** 生效中的模型级冷却（模型级限流/负缓存）；无则为空数组 */
  model_cooldowns: ModelCooldown[];
  quota_probed_at: number | null;
  /** access token 到期 epoch（秒）；0 = 未知（渠道没给到期信息，也可能是 JWT 不可解析） */
  token_expires_at: number;
  /** access token 签发 epoch（秒，JWT iat）；0 = 未知。进度条满量程 = 它到到期时间的间隔 */
  token_issued_at: number;
  /** 成长中心最近一轮执行时间（仅 CodeBuddy；老库升级前为 null） */
  growth_last_run_at: number | null;
  /** 该轮一行中文汇报 */
  growth_last_result: string | null;
  /**
   * 今日签到（北京时间自然日）本地审计日志里的最近一条结果；今日无记录为
   * null（任务未轮到 / 已暂停 / 渠道不支持都算「没有结论」，不是失败）。
   * 组头据此汇总「已签 / 失败 / 未签」，行内「签到记录」抽屉是同一份数据。
   */
  checkin_today?: CheckinEvent | null;
  /** 编辑版本号（乐观并发）：PUT limits 时回传；旧后端缺失时按 0 处理 */
  updated_at?: number;
  /** 账号级模型白名单（fnmatch glob，逗号分隔；'' = 不限制） */
  allowed_models?: string;
  /** 账号级模型黑名单（同语法；命中即不参与该模型选号） */
  blocked_models?: string;
  /**
   * 结构性不可续期：1 = 该凭证没有刷新凭据（手工 bearer token / Cookie 会话），
   * 到期只能重新粘贴；null = 未判定（老库）或可续期。
   */
  refreshable?: number | null;
  created_at: number;
  added_by: string | null;
  /** 凭证级限额护栏；null = 未配置（不受限） */
  limits: CredentialLimits | null;
  /** 运维标签（仅列表展示与筛选，不参与调度）；无标签为空数组 */
  tags: string[];
  /** 调度权重：null = 默认；正数越优先、负数当备用（同健康档内生效） */
  routing_weight: number | null;
  /**
   * 凭证级出站指纹清洗开关（仅 CodeBuddy / 国际站，三态）：
   * null/undefined = 跟随渠道策略 `enabled`（再回落全局
   * `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`）；true = 显式开；false = 显式关。
   */
  sanitize_markers?: boolean | null;
}

/** 凭证级限额护栏（全部按北京自然日；0/null = 该护栏关闭）。 */
export interface CredentialLimits {
  /** 账户剩余积分 ≤ 该值时停用（给号留底） */
  keep_credits: number | null;
  /** 当日 token（输入+输出）上限 */
  daily_tokens: number | null;
  /** 当日 credit 上限 */
  daily_credits: number | null;
  /** 按模型当日 token 上限：{模型名: 上限} */
  per_model_tokens: Record<string, number>;
  updated_at: number;
  updated_by: string | null;
}

/** 写入用的限额形态（updated_at / updated_by 由后端填）。 */
export type CredentialLimitsInput = Omit<CredentialLimits, "updated_at" | "updated_by">;

export interface ApiKey {
  id: string;
  username: string;
  name: string;
  /** 脱敏预览，形如 sk-…Ab3d */
  preview: string;
  created_at: number;
  last_used_at: number | null;
  /** 绑定的渠道（见 KNOWN_PROVIDERS 七渠道）；空串 = 自动 */
  provider_binding: string;
  /** 来源 IP 白名单（规范化后的 IP/CIDR 逗号分隔）；空串 = 不限制 */
  allowed_ips: string;
  /** 模型白名单（fnmatch glob，逗号分隔）；空串 = 不限制 */
  allowed_models: string;
  /** Key 级模型别名（`对外名=模型@渠道;…`，与全局别名同语法）；空串 = 未配置 */
  model_aliases: string;
  /** 到期时间（epoch 秒）；null = 永不过期 */
  expires_at: number | null;
}

/** 创建成功时才有明文（只返回一次） */
export interface ApiKeyCreated extends ApiKey {
  api_key: string;
}

export interface StatsOverview {
  requests: number;
  ok_count: number;
  success_rate: number | null;
  input_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  /** 输入中命中缓存的 token；null = 上游未上报（**不是** 0 命中，展示必须给 —） */
  cached_tokens: number | null;
  /** 输入中**写入**缓存的 token（Anthropic 口径）；未上报的明细按 0 累加 */
  cache_creation_tokens?: number;
  /** 命中率分母：**上报过缓存字段**的请求的输入 token 之和；null = 无上报。
   *  与 input_tokens 不同——部分渠道不上报缓存时它更小，命中率只能按它算。 */
  cached_input_tokens: number | null;
  /** 缓存命中率（0..1，后端按 cached_tokens ÷ cached_input_tokens 算好）；null = 不可用 */
  cache_rate: number | null;
  /** 上游不上报缓存时的假定命中率（TRAE 校准值，展示加 ≈）；已上报或无关渠道为 null */
  cache_rate_assumed?: number | null;
  /** 渠道可选字段，两边都经常为 null */
  credit: number | null;
  /** credit 是否为推算值（TRAE 按官方单价折算），展示加 ≈ */
  credit_estimated: boolean;
  /** 成本估算（USD，OpenRouter 刊例价 × token）；无可定价明细时为 null（显示 —） */
  cost_usd: number | null;
  /** 成本估算（CNY，按当时汇率折算）；与 cost_usd 同生同灭 */
  cost_cny: number | null;
  /** 拿到 token 却定不了价的请求数（成本只是下限）：>0 时成本为 0 不代表真免费 */
  unpriced_requests: number;
  /** 平均端到端耗时（排队 + 首字 + 生成），非网络延迟 */
  avg_latency_ms: number | null;
  /** 平均首字延迟（TTFB）：请求开始到首个内容帧，接近真实体感延迟 */
  avg_ttfb_ms: number | null;
  /**
   * 输出速度（tok/s，总产出）：总输出 token ÷ 生成时间总和（不是逐条平均），
   * 只用经路由的成功请求里**有输出 token** 的样本（不设输出量下限）；无样本为 null（显示 —）。
   * 分母已剔除物理上不可测的样本（生成窗口 < 200ms 或单条 > 1000 tok/s。
   * 无首字数据时回落估算口径并置 tps_estimated（展示加 ≈）。
   */
  tps: number | null;
  /** 输出速度（tok/s，正文）：`output_tokens - reasoning_tokens` ÷ 同一生成时间总和 */
  tps_visible: number | null;
  /** tps 是否为估算值（估算分母含首字等待，样本门槛与主口径一致） */
  tps_estimated: boolean;
}

/**
 * 分组统计的公共指标：渠道 / 模型 / 用户 / 凭证四个维度行结构一致，
 * 只多一个分组键列（见下面四个接口）。
 */
export interface GroupStats {
  requests: number;
  ok_count: number;
  input_tokens: number;
  output_tokens: number;
  /** 输入中命中缓存的 token；null = 上游未上报（**不是** 0 命中，展示给 —） */
  cached_tokens: number | null;
  /** 输入中**写入**缓存的 token（Anthropic 口径）；未上报的明细按 0 累加 */
  cache_creation_tokens?: number;
  /** 命中率分母：该维度内**上报过缓存字段**的请求的输入 token 之和；null = 无上报 */
  cached_input_tokens: number | null;
  /**
   * 上游不上报缓存时的假定命中率（0..1，后端按渠道校准值给，展示加 ≈）。
   * 只有渠道 / 凭证维度有；模型 / 用户维度可能跨渠道，恒为 null。
   */
  cache_rate_assumed?: number | null;
  credit: number | null;
  /** credit 是否为推算值（含推算即为 true），展示加 ≈ */
  credit_estimated: boolean;
  /** 成本估算（USD）；该维度无可定价明细时为 null */
  cost_usd: number | null;
  /** 成本估算（CNY） */
  cost_cny: number | null;
  /** 平均耗时（ms）：latency_sum ÷ 成功数，读小时汇总；无成功请求为 null */
  avg_latency_ms: number | null;
  /** 平均首字延迟（ms）：ttfb_sum ÷ 成功数，读小时汇总；无成功请求为 null */
  avg_ttfb_ms: number | null;
  /**
   * 输出速度（tok/s，总产出）：总输出 token ÷ 生成时间总和，读明细表（仅 45 天）；
   * 该维度无路由样本时回落估算口径（分母改用端到端耗时，含首字等待）。
   * 分母已剔除物理上不可测的样本（生成窗口 < 200ms 或单条 > 1000 tok/s）。
   */
  tps: number | null;
  /** 输出速度（tok/s，正文）：`output_tokens - reasoning_tokens` ÷ 同一生成时间总和 */
  tps_visible: number | null;
  /** tps 是否为估算值（展示加 ≈）；两个口径都无样本时为 false 且 tps 为 null */
  tps_estimated: boolean;
  /** P95 耗时（ms）：按成功请求 nearest-rank 取第 ⌈0.95n⌉ 小，读明细表（仅 45 天） */
  p95_latency_ms: number | null;
  /** P95 首字延迟（ms）：同 p95_latency_ms，只数上报过 ttfb 的样本 */
  p95_ttfb_ms: number | null;
}

export interface ProviderStats extends GroupStats {
  provider: Provider;
}

export interface ModelStats extends GroupStats {
  model: string;
}

export interface UserStats extends GroupStats {
  username: string;
}

export interface CredentialStats extends GroupStats {
  credential_id: string;
  /** 凭证所属渠道（凭证已删除时后端回退为明细里的渠道），用于凭证名前的渠道 icon */
  provider: Provider;
  /** 凭证昵称：与请求明细同口径；仅 admin/operator 下发，空昵称/已删除为 null */
  credential_name: string | null;
}

/** 图表指标：请求次数 / token 消耗 / 成本 / 平均耗时 / 平均首字延迟 / 成功率 / 缓存命中率 / 单请求成本。 */
export type StatsMetric =
  | "requests"
  | "tokens"
  | "cost"
  | "latency"
  | "ttfb"
  | "success_rate"
  | "cache_rate"
  | "cost_per_request";

/** 小时粒度时间序列点（usage_hourly 聚合，跨 model 汇合）。值语义随 metric 变化。
 *
 *  时间轴是**稠密**的：后端按小时补齐缺失桶（见 `StatsQuery.timeline`），
 *  因此相邻点的 `hour` 差值恒为 3600。缺失桶的取值按指标语义区分——可加量
 *  （请求数 / token）补 0，均值与比率补 `null`（前端据此断线，不画成 0）。 */
export interface TimelinePoint {
  /** UTC 秒，对齐到小时起点 */
  hour: number;
  /** 各渠道指标值（渠道名为动态键：codebuddy / trae / zen…）；无样本为 null */
  [provider: string]: number | null;
}

/** 按模型趋势：每小时各 Top N 模型的指标值（模型名为动态键）。 */
export interface ModelTimelinePoint {
  hour: number;
  [model: string]: number | null;
}

export interface ModelTimelineResponse {
  models: string[];
  points: ModelTimelinePoint[];
}

/** 分位时序点：某小时的 P50（中位数）与 P95（上界）延迟，读明细表（仅 45 天）。 */
export interface PercentilePoint {
  hour: number;
  /** 该小时 P50；无成功样本为 null（断线） */
  p50: number | null;
  /** 该小时 P95；无成功样本为 null（断线） */
  p95: number | null;
  /** 该小时的样本条数（0 = 空档），用于标注「样本很少」 */
  samples: number;
}

/** `/api/stats/meta`：统计口径元数据（每次现读运行时配置，热更后立即生效）。 */
export interface StatsMeta {
  /** 当前生效的明细保留期（天），界面文案必须用它而不是写死天数 */
  retention_days: number;
}

export interface PercentileTimelineResponse {
  points: PercentilePoint[];
  metric: "latency" | "ttfb";
  /** 明细保留期（天）：分位只能覆盖这段窗口 */
  window_days: number;
}

/** 逐请求明细（usage_events，仅保留运行时配置的保留期）。 */
export interface UsageEventRow {
  rowid: number;
  ts: number;
  username: string;
  provider: string;
  model: string;
  /** 本次请求命中的凭证 ID（预热失败等无凭证场景为 null） */
  credential_id: string | null;
  /** 凭证昵称（凭证已删除时为 null，回退展示 credential_id 前缀） */
  credential_name: string | null;
  ok: number;
  error_type: string | null;
  /** 精确响应缓存命中（1=命中，上游未被调用；token/成本列为空是该口径的结果） */
  cache_hit: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_tokens: number | null;
  /** 输入中写入缓存的 token（Anthropic 口径）；null = 上游未上报 */
  cache_creation_tokens?: number | null;
  /**
   * 上游不上报缓存时的假定命中率（TRAE 校准值，展示加 ≈）。
   * 已上报或没有校准值的渠道为 null。
   */
  cache_rate_assumed?: number | null;
  credit: number | null;
  /** credit 是否为推算值（TRAE 按官方单价折算），展示加 ≈ */
  credit_estimated: number;
  /** 成本估算（USD，OpenRouter 刊例价）；未匹配到定价或未上报 token 时为 null */
  cost_usd: number | null;
  /** 成本估算（CNY，按写入时汇率折算）；与 cost_usd 同生同灭 */
  cost_cny: number | null;
  /** 端到端耗时（排队 + 首字 + 生成），非网络延迟 */
  latency_ms: number | null;
  /** 首字延迟（TTFB）：请求开始到首个内容帧；无帧（如预热失败）时为 null */
  ttfb_ms: number | null;
  /**
   * 本条请求的输出速度（tok/s，总产出）：输出 token ÷ 生成时间（耗时 − 首字）。
   * 与分组表同规则（有输出 token、生成窗口 ≥ 200ms、单条 ≤ 1000 tok/s），但
   * **不回落估算口径**——逐行没有相邻样本摊平首字等待；不合格时为 null（显示 —）。
   */
  tps: number | null;
  /** 本条请求的正文速度（tok/s）：`输出 − 思考` ÷ 同一生成时间；正文为 0 时 null */
  tps_visible: number | null;
  /** 请求 ID（与响应头 X-Request-ID 同值）；老库历史行为 null */
  request_id: string | null;
}

export interface StatsEventsResponse {
  events: UsageEventRow[];
  /** 下一页游标：本页最小 rowid；null 表示到底（或走了 offset 分页模式） */
  next_before: number | null;
  /** offset 分页模式下的总条数；游标模式（默认时间降序）为 null */
  total: number | null;
}

/** 明细钻取过滤：分组表点行时带上，三者独立可叠加（AND）。 */
export interface StatsEventFilters {
  provider?: string;
  model?: string;
  credential_id?: string;
}

/**
 * 钻取状态 = 三个明细过滤 + 可选的用户收窄。
 *
 * `username` 单独拿出来是因为它在后端对应**作用域**参数（`_scope`）而非明细
 * 过滤列：operator 传它可看指定用户，viewer 传了也会被强制改回自己。
 */
export interface StatsDrill extends StatsEventFilters {
  username?: string;
}

/** CSV 导出结果：文件内容 + 行数/截断（取自响应头）。 */
export interface CsvExport {
  blob: Blob;
  rowCount: number;
  /** 命中导出上限被截断：页面需提示用户收窄条件 */
  truncated: boolean;
}

/** 三角色：与后端 src/auth/rbac.py 的 ROLE_* 字面量一致。 */
export type Role = "admin" | "operator" | "viewer";

/**
 * 角色展示名。**值必须惰性求值**：模块级 `tr()` 会把加载瞬间的语言冻住，
 * 切到英文后仍渲染中文（COD-66）。故这里是 getter，渲染点照旧 `ROLE_LABELS.admin`。
 */
export const ROLE_LABELS: Record<Role, string> = {
  get admin() { return tr("管理员"); },
  get operator() { return tr("操作员"); },
  get viewer() { return tr("只读"); },
};

/** 角色下拉选项；`label` 同样是 getter，理由同 `ROLE_LABELS`。 */
export const ROLE_OPTIONS: { value: Role; label: string }[] = [
  { value: "admin", get label() { return tr("管理员"); } },
  { value: "operator", get label() { return tr("操作员"); } },
  { value: "viewer", get label() { return tr("只读"); } },
];

export interface SessionInfo {
  username: string;
  is_admin: boolean;
  /** 凭证写门槛（admin 或 operator）：决定凭证页写操作与全量统计是否可见 */
  is_operator: boolean;
  role: Role;
  /** 首登/被重置后必须改密：为 true 时前端弹不可关闭的改密对话框 */
  must_change_password: boolean;
}

/** 管理台用户（GET /api/users 的一行）。**绝不包含密码哈希**。 */
export interface UserRow {
  username: string;
  role: Role;
  enabled: boolean;
  must_change_password: boolean;
  created_at: number;
  updated_at: number;
  created_by: string | null;
  /** 是否有待使用的一次性激活令牌（摘要本身不会下发） */
  pending_activation: boolean;
  /** 用户级模型白名单（Playground 直连用；fnmatch glob，逗号分隔，'' = 不限制） */
  allowed_models: string;
  /** 用户级配额（JSON 文本，'' = 不限制）；用量按用户名聚合 */
  quota: string;
}

/** 创建/重置用户时返回：明文令牌只出现这一次。 */
export interface ActivationIssued {
  username: string;
  activate_token: string;
  expires_at: number;
  role?: Role;
}

/** 审计流水一行（audit_events 表）。 */
export interface AuditEvent {
  id: string;
  ts: number;
  actor: string;
  action: string;
  target: string | null;
  detail: string;
  ip: string | null;
  ok: 0 | 1;
}

export interface AuditResponse {
  events: AuditEvent[];
  /** 与 events 同一套过滤条件下的总条数（分页算页数用） */
  total: number;
  /** 可选的 action 枚举（与后端 src/audit/actions.py 同源） */
  actions: string[];
  /** action → 中文标签 */
  labels: Record<string, string>;
}

export interface ActivationDescribe {
  username: string;
  valid: boolean;
}

/** 渠道 ToS 风险登记（运营判断）：导入对话框展示，不参与调度。 */
export interface BackupEntry {
  name: string;
  size: number;
  created_at: number;
}

export interface PendingRestore {
  filename: string;
  size: number;
  uploaded_at: number;
}

export interface BackupListResponse {
  backups: BackupEntry[];
  /** 已上传、等重启生效的恢复文件；没有则为 null */
  pending: PendingRestore | null;
}

export interface BatchImportEntry {
  provider: string;
  credential: unknown;
  nickname?: string;
  tags?: string[];
}

/** 批量导入结果：下标对应提交数组，前端按行保留失败/跳过项供重试。 */
export interface BatchImportResult {
  created: { index: number; id: string; tos: TosRisk }[];
  skipped: { index: number; reason: string }[];
  failed: { index: number; reason: string }[];
}

export interface TosRisk {
  level: "green" | "gray" | "red";
  reason: string;
  basis: string;
}

/** 账单里的一行（按人 / 按 Key 共用形状；Key 行多 `key_name`）。 */
export interface BillingRow {
  username?: string | null;
  api_key_id?: string;
  key_name?: string | null;
  /** 模型维度的模型名（空 / 缺模型由后端归一成 `unknown`） */
  model?: string | null;
  requests: number;
  ok_count: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number | null;
  cache_creation_tokens?: number;
  credit: number | null;
  cost_usd: number | null;
  cost_cny: number | null;
  success_rate?: number | null;
  [key: string]: unknown;
}

export interface BillingReport {
  month: string;
  start: number;
  end: number;
  users: BillingRow[];
  keys: BillingRow[];
  /** 按模型聚合（与 users / keys 同一账单周期与口径） */
  models: BillingRow[];
  totals: {
    requests: number;
    input_tokens: number;
    output_tokens: number;
    cost_cny: number;
    cost_usd: number;
    success_rate: number | null;
  };
}

export interface CredentialsResponse {
  credentials: Credential[];
  /** 调度主到期排序窗口（秒）；与列表中各凭证的到期积分同一口径 */
  expiry_window_seconds: number;
  /** 调度次到期排序窗口（秒）；主窗口打平时才参与排序 */
  expiry_secondary_window_seconds: number;
  /** token 到期预警阈值（秒）：剩余低于它时前端标红 */
  token_expiry_warning_seconds: number;
  viewer: string;
  is_admin: boolean;
  /** 凭证写门槛（admin 或 operator）：与后端 require_operator 同口径 */
  is_operator: boolean;
  /** 渠道 → ToS 风险（green/gray/red + 理由），导入前提示 */
  tos_risks: Record<string, TosRisk>;
  /**
   * 可手工粘贴 Bearer key 的渠道：内置 `generic` + `GENERIC_CHANNELS` 配的
   * 额外实例。名字随部署变化，前端不可能穷举，故由后端下发；未配通用上游
   * 时为空数组。
   */
  generic_providers: string[];
}

export interface UpstreamAuthStart {
  flow: "poll" | "callback" | "paste";
  state: string;
  auth_url: string | null;
  interval: number | null;
  /** 回调轨道的落点（后端 PUBLIC_BASE_URL + /authorize）；poll 轨道为 null。
   * 透出到界面是为了让「回调地址指错主机」这类静默失败可见。 */
  callback_url?: string | null;
  /** 设备码轨道（GitHub Copilot / Qwen Code）的用户码：上游授权页不一定
   * 预填，界面必须显式展示。 */
  user_code?: string | null;
}

export interface UpstreamAuthPoll {
  status: "pending" | "success";
  credential_id?: string;
  /** true = 同一上游账号重新登录，已更新既有凭证而非新建。 */
  merged?: boolean;
  /** 非空 = 登录凭据被上游网关拒绝（如 officeAce APIG.1009）：登录本身成功，
   * 但这把凭据用不了，重新登录也拿不回新的。前端要显式提示，别让用户以为
   * 「登录成功」就等于能用。 */
  warning?: string;
}

/** 后端保证是稳定的机器可读枚举，不是 Python 异常类名。 */
export type ProbeFailureReason =
  | "credential_rejected"
  | "rate_limited"
  | "upstream_unavailable"
  | "upstream_rejected"
  | "upstream_response_invalid"
  | "upstream_timeout"
  | "network_unreachable"
  | "unknown_error";

export interface ProbeResult {
  probed: boolean;
  remaining?: number;
  total?: number;
  reason?: ProbeFailureReason;
}
export interface CheckinStatus {
  active: boolean;
  today_checked_in: boolean;
  /** 连续签到天数；渠道不给时为 null */
  streak_days: number | null;
  /** 今日/累计积分；渠道不给时为 null */
  today_credit: number | null;
  total_credits: number | null;
  activity_name: string;
  is_streak_day: boolean;
}

/** 成长中心单步结果：done=有收获；idle=无事可做（不是错误）；skipped=开关关闭；failed 才是问题 */
export type GrowthStepStatus = "done" | "idle" | "skipped" | "failed";

export interface GrowthStepResult {
  name: string;
  status: GrowthStepStatus;
  detail: string;
  credit: number | null;
}

export interface GrowthRunResult {
  ok: boolean;
  /** 一行中文汇报 */
  report: string;
  credit: number | null;
  energy: number | null;
  streak_days: number | null;
  /** 登录态失效：需要重新登录桌面端 */
  session_dead: boolean;
  steps: GrowthStepResult[];
}

/** 活跃上报单次结果 */
export interface ActivityReportResult {
  ok: boolean;
  message: string;
}

/** 成长中心运行记录（growth_events 表一行） */
export interface GrowthEvent {
  id: string;
  credential_id: string;
  ts: number;
  ok: 0 | 1;
  session_dead: 0 | 1;
  report: string;
  credit: number | null;
  energy: number | null;
  streak_days: number | null;
  /** auto=定时任务；manual=管理台手动执行 */
  trigger: string;
}

/** 签到审计日志（checkin_events 表一行） */
export interface CheckinEvent {
  id: string;
  credential_id: string;
  /** 执行时刻（epoch 秒） */
  ts: number;
  ok: 0 | 1;
  /** 1=上游判「今日已签」（已签不算错误） */
  already: 0 | 1;
  /** 1=按设计需网页端手动领取（非失败，不计失败告警/失败数） */
  manual_required: 0 | 1;
  /** 本次领取积分；上游未给数量时为 null */
  credit: number | null;
  /** 上游业务码；无此信息时为 null */
  code: number | null;
  message: string;
  /** auto=定时任务；manual=管理台手动执行 */
  trigger: string;
}

/** 变动流水：两次额度探测之间的**净变化**，不是动作归因。 */
export interface CreditEvent {
  id: string;
  credential_id: string;
  /** 观测时刻（本次探测写回时间） */
  ts: number;
  /** 变化覆盖起点（上次成功探测时刻）；首次建立基线时为 null */
  window_start: number | null;
  before: number | null;
  after: number | null;
  /** after - before；两端任一未知时为 null（不猜成 0） */
  delta: number | null;
  /** observed=两次探测间净变化；sync=首次建立基线（无对照） */
  source: string;
  /** 账本：pool=套餐/每日池余额（CodeArts 之外的渠道）；credits=积分（CodeArts） */
  ledger: string;
}

export interface CheckinResult {
  ok: boolean;
  credit: number | null;
  code: number | null;
  message: string;
  /** 渠道把「已签到」返回成 400 + code=10001，这不是错误 */
  already_checked_in: boolean;
  /** 按设计无法自动签到、需网页端手动领取（如小浣熊未配侧车）：非失败 */
  manual_required?: boolean;
  /** 重置签到计数的作用域枚举（COD-190/205）：**只有** `process_local` =
   *  本次真调了重置钩子且仅清本进程；未调钩子 / 持久化语义一律为 null。
   *  中文提示文案只存在于 i18n，前端必须按枚举精确判断。 */
  scope?: "process_local" | null;
  /** 渠道可选回填的活动状态（CodeBuddy 有；TRAE 为 null） */
  status: CheckinStatus | null;
}

/** 批量动作：与后端 `BATCH_ACTIONS` 同口径（只收已有单条端点的动作）。 */
export type BatchAction = "probe" | "toggle" | "checkin" | "revive" | "growth";

/**
 * 批量执行结果的一行。
 *
 * `detail` 的形状随动作变化（probe → ProbeResult，checkin → CheckinResult，
 * growth → GrowthRunResult，toggle/revive → 无）。逐条成功与否看 `ok`，失败原因看
 * `error`——两者分开是因为「探测完成但上游拒绝」是 ok=false 的**正常结果**
 * （detail 里有 reason），而 error 表示这条根本没执行到上游（凭证不存在 /
 * 渠道不支持 / 意外异常）。
 */
export interface BatchResultRow {
  id: string;
  ok: boolean;
  error?: string;
  detail?: ProbeResult | CheckinResult | GrowthRunResult;
  /** 仅 growth：整轮只剩 skipped/idle（不可逆闸门挡住），没真执行。 */
  skipped?: boolean;
}

export interface BatchResult {
  action: BatchAction;
  total: number;
  succeeded: number;
  failed: number;
  results: BatchResultRow[];
}

/**
 * 模型能力分：Artificial Analysis 的三项指数，经 OpenRouter 公开接口分发。
 *
 * 后端按候选键等值匹配（唯一命中才带），匹配不到时整个字段缺失（不是 null）。
 * 三项都可能没有（上游只给了其中几项），故逐个判存在性。
 */
export interface ModelBenchmarks {
  /** 综合智能指数（0–100 量级的排名分） */
  intelligence_index?: number;
  /** 编程指数 */
  coding_index?: number;
  /** 智能体（agentic）指数 */
  agentic_index?: number;
  /** 数据来源标识（当前恒为 "openrouter"） */
  source?: string;
  /** 上游原始模型 id（如 `z-ai/glm-5.3`），供溯源 */
  source_model?: string;
}

export interface ModelInfo {
  id: string;
  object: string;
  owned_by: string;
  providers: Provider[];
  /**
   * 展示名（后端已统一清洗：`Kimi K3` / `LongCat 2.5 Preview`）。
   * 上游没给可读名时由 id 派生；连派生都不出（id 本身是 `free` 之类噪声）
   * 才缺失，此时前端回退显示 id。
   */
  name?: string;
  /** 以下为可选元数据：上游提供才透传（见 src/api/models.py 的 _META_FIELDS） */
  credit_rate?: number;
  max_input_tokens?: number;
  max_output_tokens?: number;
  supports_images?: boolean;
  supports_tool_call?: boolean;
  supports_reasoning?: boolean;
  /** 上游为该模型配置的默认推理档位（字符串，如 `high` / `medium`；无则为空串/缺失） */
  default_effort?: string;
  /** 多渠道模型才有：按渠道给出倍率与**该渠道实际请求的 key**（raw key 永不改动） */
  by_provider?: Record<string, { credit_rate?: number; raw_id?: string }>;
  /** 能力分（Artificial Analysis 指数）：匹配不到该模型的第三方成绩时整个字段缺失 */
  benchmarks?: ModelBenchmarks;
}

/**
 * 模型列表页（GET /api/model-catalog）一行：OpenRouter 的模型明细。
 *
 * 价格单位 USD / 百万 token；其余为上游提供的元数据。缺失字段为
 * null / 空数组 / false（页面显示 — 或空）。
 *
 * OpenRouter 不提供 `family` / 开放权重 / **原厂发布时间**三列，后端固定给
 * null / false / null。前端只展示 `knowledge`；`release_date` 字段保留在契约里
 * 但恒为 null（上游有 `created`，那是「收录进 OpenRouter 的时间」，不是原厂
 * 发布日，标成发布日期是错的，故不给）。
 */
export interface ModelCatalogEntry {
  /** OpenRouter 的模型 id（含厂商前缀，如 `z-ai/glm-5.3`），也是匹配键 */
  id: string;
  /** 展示名（上游清洗过）；上游未给时为 null */
  name: string | null;
  /** id 的厂商前缀（如 `z-ai`）；id 无前缀时为空串 */
  provider: string;
  family: string | null;
  /** 知识截止日期（YYYY-MM-DD）；上游约 1/3 条目未给，为 null */
  knowledge: string | null;
  /** 恒为 null：OpenRouter 不提供原厂发布时间，页面不展示（见上方说明） */
  release_date: string | null;
  /** 上下文窗口 token 上限；未知为 null */
  context: number | null;
  /** 单次输出 token 上限；未知为 null */
  max_output: number | null;
  input_modalities: string[];
  output_modalities: string[];
  attachment: boolean;
  reasoning: boolean;
  tool_call: boolean;
  structured_output: boolean;
  open_weights: boolean;
  /** 输入价（USD / 百万 token） */
  input: number;
  output: number;
  /** 缓存命中读价；上游未声明时与 input 同价（成本就是这么算的） */
  cache_read: number;
  /** 缓存写入价；上游未声明时为 null */
  cache_write: number | null;
  /**
   * 能力分（Artificial Analysis 指数，经 OpenRouter 公开接口）。
   * 后端按同一套匹配口径补分，匹配不到时字段缺失（页面显示 —）。
   */
  benchmarks?: ModelBenchmarks;
  /**
   * 该模型是否**当前渠道真能提供**（与 `/v1/models` 同口径：只算有可用凭证、
   * 且过当前黑名单的渠道）。OpenRouter 收录数百条，多数本服务没接；页面据此
   * 提供「只看当前渠道获取到的模型」过滤。无可用渠道时全为 false。
   */
  available: boolean;
}

/**
 * 当前生效的模型目录快照（GET /api/model-catalog）。
 *
 * 由后台 `openrouter_catalog` 任务从 OpenRouter 一次抓取（刊例价 + 明细元数据 +
 * 能力分）并落盘；既是统计页成本估算的价格来源，也是「模型列表」页的数据源。
 * 本结构只读展示（成本计算在后端）。
 */
export interface ModelCatalogResponse {
  models: ModelCatalogEntry[];
  /** 目录全量条数（不受筛选影响，页头展示「N / 总数」用） */
  count: number;
  /** 当前筛选（q / only_available）命中的总条数（分页算页数用） */
  total: number;
  /** 刊例价币种，当前恒为 "USD" */
  currency: string;
  /** 成本估算当前生效的 USD→CNY 汇率（热更项 USD_CNY_RATE） */
  usd_cny_rate: number;
  /**
   * 目录（价表 + 明细 + 能力分）快照保存时刻（epoch 秒）；无快照时为 null。
   * 三者同一次抓取，故只有一个时刻。
   */
  saved_at: number | null;
}

/**
 * 一条可热更运行时配置（GET/PUT /api/settings）。
 *
 * 关键语义：`value` 是**当前生效值**（DB 覆盖 > .env），`default` 是 .env
 * 默认值，`overridden` 表示该项正被 DB 覆盖。界面必须同时展示这三个，
 * 否则用户改了 .env 却发现不生效，会以为是 bug——实际是 DB 覆盖在起作用。
 */
export interface RuntimeSetting {
  key: string;
  /** 对应的环境变量名（大写），供用户对照 .env */
  env_name: string;
  label: string;
  description: string;
  /** "int" | "float" | "bool" | "str"（后端类型名） */
  kind: string;
  value: string | number | boolean;
  default: string | number | boolean;
  overridden: boolean;
  /** 所属后台任务 key（见 TaskStatus.key）；null = 网关/调度等非任务配置 */
  task: string | null;
  /** task 为 null 时的网关卡组 key（见 SettingsResponse.groups）；task 非空时为 null */
  group: string | null;
  /** 任务卡片内的分节标题（同一任务内聚合）；null = 不分组 */
  section: string | null;
}

/** 网关卡组（后端下发顺序与文案），用于把无任务归属的项拆成一级 tab。 */
export interface SettingsGroup {
  value: string;
  label: string;
}

export interface SettingsResponse {
  settings: RuntimeSetting[];
  /** 被 DB 覆盖的项数（0 表示全部来自 .env） */
  overridden: number;
  /** 无任务归属配置项的分组表（顺序即展示顺序） */
  groups: SettingsGroup[];
  /**
   * 有独立「渠道配置」页的 provider id 列表（小浣熊 + 两个 CodeBuddy 站）。
   * 非空时管理台「任务与配置」页才出现第三块一级 tab。旧后端可能不下发该
   * 字段，消费方按空数组处理（整块隐藏）。
   */
  provider_pages: string[];
}

/**
 * 一条「渠道作用域」设置项（GET /api/settings/providers 的 settings[]）。
 *
 * 与 `RuntimeSetting` 语义相同（当前生效值 > .env 默认），但多两层信息：
 * `global_value` 是全局生效值（渠道覆盖回落到的值），`global_overridden` 表示
 * 全局层是否被 DB 覆盖，`scoped_overridden` 表示本渠道是否单独覆盖了该项。
 * 界面据此区分「渠道覆盖」与「跟随全局」。
 */
export interface ProviderSetting {
  key: string;
  /** 对应的环境变量名（大写），供用户对照 .env */
  env_name: string;
  label: string;
  description: string;
  /** "int" | "float" | "bool" | "str"（后端类型名） */
  kind: string;
  /** 当前生效值（渠道覆盖 > 全局 > .env） */
  value: string | number | boolean;
  /** .env 默认值 */
  default: string | number | boolean;
  /** 全局生效值（忽略渠道覆盖后的值） */
  global_value: string | number | boolean;
  /** 全局层是否被 DB 覆盖 */
  global_overridden: boolean;
  /** 本渠道是否单独覆盖了该项 */
  scoped_overridden: boolean;
  /** 数值下限 / 上限（非数值项为 null） */
  minimum: number | null;
  maximum: number | null;
}

/**
 * 启动期项（provider 页的 startup[]）：改 .env 后必须重启才生效，只读展示。
 */
export interface ProviderStartupItem {
  env_name: string;
  label: string;
  /** 当前进程是否已配置（后端读 .env 判定） */
  configured: boolean;
}

/** 单个渠道的配置页（GET /api/settings/providers 的 providers[]）。 */
export interface ProviderPage {
  provider: string;
  settings: ProviderSetting[];
  /** 「指纹清洗」区块的逐行数据；不支持清洗策略的渠道为空数组。 */
  sanitize_rules: SanitizeRuleRow[];
  startup: ProviderStartupItem[];
}

/**
 * 一条生效的指纹清洗规则（`sanitize_rules[]`，issue #327 第二档）。
 *
 * `origin` 决定徽标：
 * - `builtin`：内置规则原样生效
 * - `overridden`：内置规则被自定义条目覆盖
 * - `custom`：自定义追加
 * - `disabled`：内置规则被停用（不在生效表里，仍列出来让人看见）
 */
export interface SanitizeRuleRow {
  /** 指纹原文（内置或自定义的 `from`） */
  from: string;
  /** 改写值；`""` = 剥离，`null` = 停用内置，缺省 = 占位符 */
  to?: string | null;
  /** `strip_paragraph` = 整段摘除；缺省 = 字面替换 */
  action?: "replace" | "strip_paragraph";
  /** 摘段规则的同现短语 */
  match?: string;
  /** 摘段规则是否作为闸门（至少命中一条强特征才动手） */
  strong?: boolean;
  origin: "builtin" | "overridden" | "custom" | "disabled";
}

export interface ProvidersResponse {
  providers: ProviderPage[];
}

/**
 * 一个后台任务的运行态（GET /api/tasks，进程内、重启归零）。
 *
 * `last_*` 只描述**真实执行**：签到未到点这类 no-op 轮次不覆盖它们，否则
 * 「上次执行」会谎报成刚刚跑过，而当天其实一次都没签。`interval_seconds`
 * 是当前生效值（热更后立刻反映）。
 */
export interface TaskStatus {
  key: string;
  name: string;
  description: string;
  /** 业务分组 key（见 TasksResponse.groups），页面二级 tab 用 */
  group: string;
  interval_seconds: number;
  /** 开关类任务（目前只有活跃上报）的当前状态；其余恒为 true */
  enabled: boolean;
  /** 此刻是否有一轮在跑（周期循环或另一次手动触发）；界面据此禁用按钮 */
  running: boolean;
  /** 本进程内真实执行过的轮数（no-op 不计） */
  runs: number;
  last_started_at: number | null;
  last_finished_at: number | null;
  last_ok: boolean | null;
  last_report: Record<string, unknown> | null;
  last_error: string | null;
}

/**
 * 一条后台失败聚合（COD-145）：窗口内按「任务 / 凭证前缀 / 错误类别」计数。
 *
 * 运行态（`TaskStatus`）只说「哪一轮挂了」，这条说「坏在哪个凭证的哪一类
 * 错误上」；阈值以下（count 1~2、还没升级成告警）只有这里看得见。
 * 凭证是脱敏前缀，不含明文异常。
 */
export interface TaskBackgroundFailure {
  /** 任务 key（与 `TaskStatus.key` 同一套） */
  task: string;
  /** 脱敏凭证前缀；空串 = 凭证池级失败（没有具体凭证） */
  credential: string;
  /** 错误类别（如 credential_decrypt / quota_probe） */
  kind: string;
  /** 窗口内该三元组的失败次数 */
  count: number;
  /** 首次 / 最近一次失败时间（epoch 秒） */
  first_ts: number;
  last_ts: number;
  /** 后端给的诊断提示（可能为空串） */
  hint: string;
  /** 是否已升级成告警（达阈值） */
  alerting: boolean;
}

export interface TasksResponse {
  tasks: TaskStatus[];
  /**
   * 后台失败聚合（按任务/凭证/类别计数，窗口内）。旧后端可能不下发该字段，
   * 因此可选；缺失或空数组时页面整块隐藏。
   */
  background_failures?: TaskBackgroundFailure[];
  /** 任务业务分组（顺序即展示顺序）；空列表 = 无已装配任务 */
  groups: SettingsGroup[];
  /** 服务端当前时间（epoch 秒）：算「距今多久」用服务端时钟，避免浏览器偏移 */
  server_time: number;
}

/**
 * 手动触发一轮（POST /api/tasks/{key}/run）的返回：任务最新运行态 + 本轮结果。
 *
 * `ran=false` 有两种成因，界面文案必须区分：`busy=true` 是「已在跑、本次没
 * 排上」，`busy=false` 是「跑了但是 no-op」（任务被关掉，`run_once` 返回
 * None）。把后者说成「已运行」就是在谎报。
 */
export interface TaskRunResult extends TaskStatus {
  ran: boolean;
  busy: boolean;
}

/** 一条运维告警记录（GET /api/alerts，落库、重启不丢）。 */
export interface AlertEvent {
  id: string;
  ts: number;
  /** pool_empty | task_failed | token_expiring | error_rate */
  rule: string;
  /** critical | warning */
  severity: string;
  /** 具体对象：pool / 任务 key / 凭证 id / 渠道 */
  scope: string;
  /**
   * scope 命中凭证 id 时的当前昵称 / 渠道（后端回看时联查 credentials）。
   * 历史告警的 detail 未必带昵称，靠它把「对象」列显示成账号名；否则 null。
   */
  scope_nickname?: string | null;
  scope_provider?: string | null;
  message: string;
  /** JSON 字符串（后端原样存储），「对象」列按规则从中取可读名称 */
  detail: string;
  /** webhook 是否投递成功（0=未配置或失败） */
  delivered: 0 | 1;
  delivery_error: string | null;
  /** 恢复时刻（epoch 秒）；null = 仍在告警中。迟滞确认恢复后由后台写入 */
  resolved_at: number | null;
}

export interface AlertsResponse {
  alerts: AlertEvent[];
  /** 告警总数（分页算页数用） */
  total: number;
}

/**
 * 上游状态档位（GET /api/upstream-status，与后端 `src/upstream_status.py` 的
 * `LEVEL_*` 一一对应）。
 *
 * 六档而非三档：`maintenance` 是「计划内维护」——不是故障，但也不该显示成
 * 一切正常；`partial` 与 `major` 分开才能表达「部分模型受影响」与「整体挂了」。
 */
export type UpstreamLevel =
  | "operational"
  | "degraded"
  | "partial"
  | "major"
  | "maintenance"
  | "unknown";

/** 一个组件 / 模型的当前状态（详情文本由后端解析器拼好，前端不再二次加工）。 */
export interface UpstreamComponent {
  name: string;
  level: UpstreamLevel;
  detail: string | null;
}

/**
 * 一条事故。`ongoing` 是**归一化后**的生命周期：各源侧写法不同（Statuspage 的
 * investigating/identified/monitoring、OpenCode 的 resolvedAt、DeepSeek 正文里的
 * `Status: resolved`），后端统一成这一个布尔，前端只认它。
 */
export interface UpstreamIncident {
  title: string;
  level: UpstreamLevel;
  ongoing: boolean;
  updated_at: number | null;
  url: string | null;
  detail: string | null;
}

/** 一个状态源的一次抓取结果（抓取失败也在内，带 `error`）。 */
export interface UpstreamSource {
  /** 源 key（与后端 `SOURCE_SPECS` 一致），仅用于 React key 与测试定位 */
  key: string;
  label: string;
  /** `channel` = 与本站某个渠道一一对应；`model` = 模型 / 上游方，经渠道间接使用 */
  scope: "channel" | "model";
  /** 给人看的官方状态页地址（卡片外链） */
  page_url: string;
  /** 本站关联渠道 key（仅 channel 级非空） */
  related_providers: string[];
  level: UpstreamLevel;
  /** 该源本次抓取时刻（epoch 秒） */
  fetched_at: number;
  /** 抓取 / 解析失败原因；成功为 null */
  error: string | null;
  /** 源侧自己声明「数据已过期」（目前只有 OpenCode Zen 提供） */
  source_stale: boolean;
  components: UpstreamComponent[];
  incidents: UpstreamIncident[];
}

/**
 * 上游状态聚合快照（GET /api/upstream-status，进程内、重启归零）。
 *
 * `summary.abnormal` 是「除 operational / unknown 之外的一切」——抓取失败
 * 只计入 `unknown`，不该冒充上游故障（一个源连不上，不代表它挂了）。
 */
export interface UpstreamStatusResponse {
  summary: {
    level: UpstreamLevel;
    operational: number;
    abnormal: number;
    unknown: number;
    total: number;
  };
  /** 快照抓取时刻（epoch 秒）；从未抓取为 null */
  fetched_at: number | null;
  sources: UpstreamSource[];
  /** 后台抓取任务的当前开关（热更项） */
  enabled: boolean;
  /** 后台抓取任务的当前周期（秒，热更项） */
  interval_seconds: number;
  /** 服务端当前时间（epoch 秒）：算「距今多久」用服务端时钟，避免浏览器偏移 */
  server_time: number;
}

/**
 * 侧栏角标可挂载的键：每一项对应侧栏一个导航项，值即「待办计数」。
 *
 * 与 `NavBadges` 的字段一一对应，但**不含** `upstream_level`——那是给
 * `upstream` 定色调的辅助字段，本身不是一个角标。
 */
export type NavBadgeKey =
  | "credentials"
  | "alerts"
  | "tasks"
  | "upstream"
  | "users"
  | "api_keys"
  | "model_catalog_stale";

/**
 * 侧栏「数据提醒」角标（GET /api/nav-badges）。
 *
 * **按角色裁剪**：后端只下发当前角色有权看的键，**缺失 = 无权看**（不是 0）。
 * 所以前端判定必须先判 `undefined`（无权限 / 未加载）再判值，两者都不渲染。
 *
 * 与各页面数据**不是同一份口径**：这里只数「待办」，例如告警只数未恢复的
 * （页面 `total` 含已恢复历史）、任务用「上次失败」而非「连续失败达阈值」。
 */
export interface NavBadges {
  /** 需重新登录 / 额度耗尽的凭证数（operator+） */
  credentials?: number;
  /** 未恢复的告警数（admin） */
  alerts?: number;
  /** 上次执行失败且已启用的后台任务数（admin） */
  tasks?: number;
  /** 异常的上游状态源数（operator+） */
  upstream?: number;
  /** 上游整体档位（最差档）：仅用于给 `upstream` 角标定色调 */
  upstream_level?: UpstreamLevel;
  /** 待激活账号数（admin） */
  users?: number;
  /** 本人已过期或 7 天内到期的 API Key 数（全员，仅本人） */
  api_keys?: number;
  /** 模型目录快照是否陈旧（布尔，operator+）；渲染成文字标记而非计数 */
  model_catalog_stale?: boolean;
}

/**
 * 老库小时汇总（`usage_hourly_dim`）的回填状态（GET /api/stats/hourly-backfill）。
 *
 * 存在的理由：v45 只建表不迁移历史，而周期 rollup 只重算最近 2 小时，升级前的
 * 历史小时不会自己进新表——「按凭证统计 / 按 Key 账单」的历史会整段为空。启动时
 * 已自动回填一次，`pending` 只表示「仍缺」（例如明细被过保留期清理前没跑成）。
 */
export interface StatsHourlyBackfillStatus {
  /** 仍缺历史（`usage_hourly_dim` 空 / 有缺口，且明细里还有数据） */
  pending: boolean;
  /** 本轮进程里是否正在跑（启动自动回填或手动触发） */
  running: boolean;
  /** 上次结果摘要：`idle` = 本进程还没跑过 */
  last_result: string;
  /** 运维已关掉提示（只影响提示，不影响判定与手动重算） */
  dismissed: boolean;
  /** 明细保留期（天）：更早的历史不可恢复，文案要如实说明 */
  retention_days: number;
  /**
   * 孤儿行：汇总里有、明细已无的全维度汇总行数。只统计明细仍在保留期内的小时。
   * 重算（整行 REPLACE、不删行）消不掉它们，故与 `pending` 判定无关，只供诊断。
   */
  dim_orphans: number;
  /** 孤儿行：小时汇总侧同上口径的行数。 */
  hourly_orphans: number;
}
