/**
 * 列表 / 统计页等「就地文案」的中英对照（gettext 风格：中文源串即 msgid）。
 *
 * 说明：
 * - 这些页面里大量短文案（表头、筛选、分页、导出、图表标签）直接写在 JSX 里，
 *   逐条抽成语义 key 收益不大且易漏。这里用「源串 → 英文」映射统一收口，
 *   组件里用 `tr("中文源串")` 渲染；英文缺项回落中文，绝不显示 key 名。
 * - 中文即真理源；英文按仓库既有风格（按钮/表头句首大写，图表标签用名词短语）。
 * - 需要插值的文案用 `{0}` / `{1}` 占位，调用 `tr(fmt, [a, b])`。
 * - 语言切换由 I18nProvider 触发整树重挂（见 index.tsx），故这里是普通函数即可。
 */
let currentLang: "zh" | "en" = "zh";

export function setTrLang(lang: "zh" | "en"): void {
  currentLang = lang;
}

export function getTrLang(): "zh" | "en" {
  return currentLang;
}

export function tr(zh: string, vars?: ReadonlyArray<string | number>): string {
  const en = currentLang === "en" ? TEXT_EN[zh] : undefined;
  const template = en ?? zh;
  if (!vars || vars.length === 0) return template;
  return template.replace(/\{(\d+)\}/g, (match, i) => {
    const v = vars[Number(i)];
    return v === undefined ? match : String(v);
  });
}

export const TEXT_EN: Record<string, string> = {
  // ===== 通用词 =====
  "取消": "Cancel",
  "保存": "Save",
  "创建": "Create",
  "关闭": "Close",
  "删除": "Delete",
  "编辑": "Edit",
  "配额": "Quota",
  "策略": "Policy",
  "重置密码": "Reset password",
  "已复制": "Copied",
  "复制": "Copy",
  "保存中…": "Saving…",
  "创建中…": "Creating…",
  "导出中…": "Exporting…",
  "启用": "Enabled",
  "禁用": "Disable",
  "已禁用": "Disabled",
  "待激活": "Pending",
  "需改密": "Password reset required",
  "（我）": "(me)",
  "引导导入": "Bootstrap import",
  "例如 alice": "e.g. alice",
  "例如 laptop": "e.g. laptop",
  "例如 glm-*,kimi-k3": "e.g. glm-*,kimi-k3",
  "例如 203.0.113.9,10.0.0.0/8": "e.g. 203.0.113.9,10.0.0.0/8",
  "例如 glm-5.3*,deepseek-v4.1-flash": "e.g. glm-5.3*,deepseek-v4.1-flash",
  "永不过期": "Never expires",
  "从未使用": "Never used",
  "不限制": "Unrestricted",
  "自动": "Auto",
  "—": "—",

  // ===== 列 / 表头 / 单元格标签 =====
  "时间": "Time",
  "用户": "User",
  "用户名": "Username",
  "渠道": "Channel",
  "渠道 / 凭证": "Channel / Credential",
  "凭证": "Credential",
  "模型": "Model",
  "状态": "Status",
  "成本": "Cost",
  "延迟": "Latency",
  "速度": "Speed",
  "结果": "Result",
  "领取": "Claimed",
  "触发": "Trigger",
  "说明": "Note",
  "操作": "Actions",
  "角色": "Role",
  "创建者": "Created by",
  "创建时间": "Created",
  "最后使用": "Last used",
  "到期": "Expires",
  "名称": "Name",
  "来源 IP": "Source IP",
  "模型白名单": "Model allowlist",
  "请求数": "Requests",
  "请求": "Requests",
  "归属用户": "Owner",
  "输入 / 输出 token": "Input / output tokens",
  "错误类型": "Error type",
  "失败数": "Failures",
  "最近失败": "Last failure",
  "平均耗时": "Avg latency",
  "平均延迟": "Avg latency",
  "平均首字": "Avg TTFB",

  // ===== 分页 =====
  "每页": "Rows",
  "上一页": "Previous",
  "下一页": "Next",

  // ===== 用户页 =====
  "管理": "Admin",
  "用户管理": "Users",
  "创建账号、分配角色、停用或重置密码。新建账号得到一次性激活链接、由本人自设密码——没有管理员已知的共享密码。":
    "Create accounts, assign roles, disable or reset passwords. A new account gets a one-time activation link and sets its own password — there is no shared password known to admins.",
  "全部用户": "All users",
  "新建用户": "New user",
  "用户列表加载失败": "Failed to load users",
  "拿不到用户列表，请稍后重试。": "Unable to fetch the user list. Please try again later.",
  "还没有用户": "No users yet",
  "点右上角「新建用户」创建账号，系统生成一次性激活链接由本人自设密码。":
    "Click “New user” at the top right to create an account; the system generates a one-time activation link for the user to set their own password.",
  "此链接只显示这一次，请立即复制并通过可信渠道转交本人；有效期至": "This link is shown only once. Copy it now and pass it to the user through a trusted channel; valid until",
  "我已转交": "I've passed it on",
  "浏览器不允许自动复制，请手动选中上方链接复制。": "The browser blocked auto-copy. Select the link above and copy it manually.",
  "不能移除最后一个活跃管理员，否则无人能管理系统。": "Cannot remove the last active admin, or no one could manage the system.",
  "不能对自己执行此操作，请让另一位管理员处理": "You cannot perform this action on yourself. Ask another admin.",
  "创建失败：用户名可能已存在，或角色非法。": "Create failed: the username may already exist, or the role is invalid.",
  "变更角色失败。": "Failed to change role.",
  "变更启用状态失败。": "Failed to change enabled state.",
  "重置密码失败。": "Failed to reset password.",
  "保存用户策略失败：配额需为 JSON 对象（如 {\"daily_requests\": 200}）。":
    "Failed to save user policy: quota must be a JSON object (e.g. {\"daily_requests\": 200}).",
  "只约束该用户在 Playground 的会话直连（不约束其 API Key）：没设过策略时":
    "Only constrains this user's direct Playground sessions (not their API Keys). Without a policy,",
  "任何登录用户都能直调任意模型，绕过 Key 的模型白名单与配额。":
    "any logged-in user can call any model directly, bypassing Key model allowlists and quotas.",
  "模型白名单（逗号分隔，留空不限制）": "Model allowlist (comma-separated; empty = unrestricted)",
  "配额（JSON 对象，留空不限制）": "Quota (JSON object; empty = unrestricted)",
  "配额项与 Key 一致：daily_requests / daily_tokens / daily_cost_usd /":
    "Quota fields match API Keys: daily_requests / daily_tokens / daily_cost_usd /",
  "rpm / tpm / max_concurrency。用量按用户名聚合——该用户经由任何入口的":
    "rpm / tpm / max_concurrency. Usage is aggregated by username — all traffic from this user via any entry point",
  "流量都计入。": "is counted.",
  "角色：{0} 可管理用户与配置；{1}": "Roles: {0} can manage users and settings; {1}",
  "可增删凭证；{2} 只读。禁用、改角色与重置密码会立即令其所有会话失效。":
    "can add/remove credentials; {2} is read-only. Disabling, changing roles or resetting the password invalidates all their sessions immediately.",
  "新建用户_aria": "New user",

  // ===== API Key 页 =====
  "API Key 管理": "API Keys",
  "创建外部客户端（ChatGPT Next Web、LobeChat、Cursor 等）接入用的 Key，协议与 OpenAI 兼容。Key 仅在创建时完整显示一次，请立即保存；用量按 Key 归属用户统计。":
    "Create Keys for external clients (ChatGPT Next Web, LobeChat, Cursor, etc.) to connect via an OpenAI-compatible protocol. A Key's full value is shown only once on creation — save it immediately. Usage is aggregated by the Key's owner.",
  "我的 API Key": "My API Keys",
  "用量窗口": "Usage window",
  "创建 API Key": "Create API Key",
  "API Key 列表加载失败": "Failed to load API Keys",
  "拿不到 API Key 列表，请稍后重试。": "Unable to fetch the API Key list. Please try again later.",
  "还没有 API Key": "No API Keys yet",
  "点右上角「创建 API Key」生成一个，复制到外部客户端即可接入。":
    "Click “Create API Key” at the top right to generate one, then paste it into your external client to connect.",
  "来源 IP 白名单（逗号分隔 IP/CIDR，留空不限制）": "Source IP allowlist (comma-separated IP/CIDR; empty = unrestricted)",
  "模型白名单（逗号分隔模型名或 glob，留空不限制）": "Model allowlist (comma-separated names or globs; empty = unrestricted)",
  "到期时间（留空永不过期）": "Expiry (empty = never expires)",
  "名称（可选）": "Name (optional)",
  "渠道绑定": "Channel binding",
  "配额（可选）": "Quota (optional)",
  "全部填 0 = 清除配额（恢复不限制）。保存后下一个请求立即生效。":
    "All zeros = clear quota (back to unrestricted). Takes effect on the next request after saving.",
  "此 Key 只会显示这一次，请立即复制保存；关闭后无法再次查看。":
    "This Key is shown only once. Copy and save it now; it cannot be viewed again after closing.",
  "我已保存": "I've saved it",
  "浏览器不允许自动复制，请手动选中上方 Key 复制后再关闭。":
    "The browser blocked auto-copy. Select the Key above, copy it, then close.",
  "深链含 API Key 明文，勿分享、勿在不可信环境使用；关闭对话框后不再保留。":
    "The deep link contains the plaintext API Key. Don't share it or use it in untrusted environments; it is not kept after closing.",
  "明文 Key 与 id 不可修改；改完下一个请求立即按新策略鉴权。配额请用「配额」按钮。":
    "The plaintext Key and id cannot be changed; the next request is authorized under the new policy. Use the “Quota” button for quota.",
  "设置配额 · {0}": "Set quota · {0}",
  "编辑 · {0}": "Edit · {0}",
  "创建失败：请检查渠道绑定、模型白名单、IP 白名单与到期时间格式（配额须为非负数字）":
    "Create failed: check the channel binding, model allowlist, IP allowlist and expiry format (quota must be a non-negative number).",
  "保存配额失败": "Failed to save quota",
  "保存失败：请检查渠道绑定、模型白名单与 IP 白名单格式": "Save failed: check the channel binding, model allowlist and IP allowlist formats.",
  "删除失败": "Delete failed",
  "导入到 CC Switch": "Import to CC Switch",
  "本列表只保留脱敏预览（{0}），服务端不再存明文，故需": "This list only keeps a masked preview ({0}); the server no longer stores the plaintext, so you must",
  "粘贴创建时保存的完整 Key 才能生成导入深链（CC Switch v4.0.10+）。":
    "paste the full Key saved at creation to generate the import deep link (CC Switch v4.0.10+).",
  "API Key": "API Key",
  "仅本次导入的内存中使用，关闭即清除，不落库、不上传。": "Used only in memory for this import; cleared on close, never stored or uploaded.",
  "设置 Key 配额": "Set Key quota",
  "创建 API Key_aria": "Create API Key",

  // ===== 日志页 =====
  "运维": "Ops",
  "服务端日志": "Server logs",
  "本进程最近产生的日志（进程内环形缓冲，重启清空）。只读视图，不读文件、不 tail；每行发出前经脱敏白名单，含凭证形态的行整行丢弃。":
    "Recent logs from this process (in-process ring buffer, cleared on restart). Read-only view; no file reads, no tail. Each line passes a redaction allowlist first, and lines resembling credentials are dropped entirely.",
  "日志页已关闭：热更项": "Log page is off: hot setting",
  "为 0。调到 1 以上即可开启": "is 0. Set it above 1 to enable",
  "（「任务与配置」→ 可观测性），无需重启。": "(“Tasks & Config” → Observability); no restart needed.",
  "关键字": "Keyword",
  "按消息 / logger / request_id 过滤": "Filter by message / logger / request_id",
  "级别": "Level",
  "跟随最新": "Follow latest",
  "还没有日志": "No logs yet",
  "没有符合筛选条件的行": "No rows match the filters",
  "服务产生新日志时会自动出现在这里（打开「跟随最新」保持滚动）。":
    "New logs appear here automatically (turn on “Follow latest” to keep scrolling).",
  "调整级别勾选或清空关键字查看全部。": "Adjust the level checkboxes or clear the keyword to see everything.",
  "继续": "Resume",
  "暂停": "Pause",
  "清空": "Clear",
  "已暂停": "Paused",
  "实时连接已断开": "Live connection lost",
  "实时": "Live",
  "只看失败": "Failures only",
  "只看成功": "Successes only",
  "读取日志失败，请稍后重试。": "Failed to read logs. Please try again later.",
  "日志行": "Log line",

  // ===== 统计页 - 通用 =====
  "时间范围": "Time range",
  "图表指标": "Chart metric",
  "开始时间": "Start time",
  "结束时间": "End time",
  "开始时间须早于结束时间，且格式有效；已暂停取数。":
    "Start must be earlier than end and both must be valid; fetching is paused.",
  "最近 24 小时": "Last 24 hours",
  "最近 7 天": "Last 7 days",
  "最近 30 天": "Last 30 days",
  "全部": "All",
  "自定义": "Custom",
  "请求次数": "Requests",
  "单请求成本": "Cost per request",
  "耗时": "Latency",
  "首字延迟": "TTFB",
  "成功率": "Success rate",
  "缓存命中率": "Cache hit rate",
  "输入": "Input",
  "输出": "Output",
  "命中": "Hit",
  "命中率": "Hit rate",
  "首字": "TTFB",
  "成功数": "Successes",
  "按渠道": "By channel",
  "按模型": "By model",
  "按用户": "By user",
  "按凭证": "By credential",
  "正文速度": "Body speed",
  "总产出速度": "Total output speed",

  // ===== 统计页 - 主页面 =====
  "指标趋势": "Metric trend",
  "全部渠道": "All channels",
  "该范围内没有小时汇总数据": "No hourly aggregate data in this range",
  "渠道构成": "Channel breakdown",
  "按请求数占比": "Share by requests",
  "总览数据加载失败：服务可能暂时不可用或会话已过期。":
    "Failed to load the overview: the service may be temporarily unavailable or the session expired.",
  "下方指标显示为「—」是取不到数，不是真的没有用量。":
    "Metrics below show “—” because data is unavailable, not because there is no usage.",
  "用量概览统计": "Usage overview",
  "Token 消耗": "Token usage",
  "成本（估算）": "Cost (estimated)",
  "该范围内没有可用的生成时间样本": "No usable generation-time samples in this range",
  "Credit 消耗": "Credit usage",
  "渠道可选字段；≈ 为推算值": "Optional channel field; ≈ marks an estimate",
  "压缩触发次数": "Compression triggers",
  "省下 token（估算）": "Tokens saved (estimated)",
  "同期缓存命中率": "Cache hit rate (same period)",
  "原地不变": "Unchanged",
  "开关开着但载荷没变 = 白开证据": "Switch on but payload unchanged = evidence of no effect",
  "正在读取压缩计数…": "Reading compression counters…",
  "压缩读数不可用（端点无响应或会话已过期）；这不影响压缩本身，按开关继续生效。":
    "Compression stats unavailable (endpoint unresponsive or session expired); this doesn't affect compression itself, which still follows the switches.",
  "所选时间窗内压缩未触发，也没有可压的 tool 输出或裁掉的历史；上方「缓存命中率」即为当前代价。":
    "Compression didn't trigger in the selected window and there's no compressible tool output or trimmed history; the “Cache hit rate” above is the current cost.",
  "判断口径：省下的 token 要大于命中率下降造成的未命中 token 才值得开；":
    "Rule of thumb: only worth enabling if saved tokens exceed the extra misses from a lower hit rate;",
  "命中率异常时先看「上下文裁剪」次数。计数按小时分桶、保留 45 天，「全部」为终身累计。":
    "when the hit rate looks off, check the “Context trims” count first. Counters are hourly, kept 45 days; “All” is lifetime.",

  // ===== 统计页 - 明细 / 归因 =====
  "请求明细": "Request details",
  "共 {0} 条 · 保留 45 天": "{0} total · kept 45 days",
  "导出 CSV": "Export CSV",
  "钻取过滤": "Drill-down filter",
  "清除": "Clear",
  "实时明细": "Live details",
  "实时连接已断开（可能订阅数已满或会话过期），请刷新重试。":
    "Live connection lost (subscriptions may be full or the session expired). Refresh to retry.",
  "已连接，等待新的请求…": "Connected, waiting for new requests…",
  "已收到 {0} 条（最多保留 {1} 条）": "Received {0} rows (keeping up to {1})",
  "仅推送本页当前筛选范围内的新请求": "Only pushes new requests within this page's current filters",
  "请求明细加载失败，请刷新重试；若刚升级服务，请确认后端已重启加载新端点。":
    "Failed to load request details. Refresh to retry; if you just upgraded, make sure the backend restarted to load the new endpoint.",
  "该范围内没有请求明细": "No request details in this range",
  "失败归因": "Failure attribution",
  "按渠道 / 模型 / 错误类型分组 · 取自逐请求明细（仅 45 天）":
    "Grouped by channel / model / error type · from per-request details (45 days only)",
  "失败归因加载失败，请刷新重试；若刚升级服务，请确认后端已重启加载新端点。":
    "Failed to load failure attribution. Refresh to retry; if you just upgraded, make sure the backend restarted to load the new endpoint.",
  "查看 {0} / {1} 的失败明细": "View failure details for {0} / {1}",
  "口径说明（失败数按尝试计）": "Definitions (failures counted by attempts)",
  "未上报错误类型的历史行显示为「失败」。失败数是": "Historical rows without an error type show as “failed”. Failures are counted by",
  "尝试": "attempts",
  "口径：": ":",
  "换号重试每次上游拒绝都记一行，「未救回」是未被救回的失败尝试数":
    "each upstream rejection on an account switch is one row; “unrecovered” is the count of failed attempts not rescued",
  "（同一请求多次失败会算多次；同请求另有成功行即算救回）。点任意一行可钻取到下方「请求明细」（只看失败）。":
    "(a request failing multiple times counts multiple times; a separate successful row for the same request counts as rescued). Click any row to drill into the “Request details” below (failures only).",
  "口径说明（数据源 · 延迟 · 速度）": "Definitions (data source · latency · speed)",
  "口径说明（速度的分子与分母）": "Definitions (speed numerator and denominator)",
  "凭证分组取自逐请求明细（仅保留 45 天），无凭证的预热失败等请求不计入。":
    "Credential grouping comes from per-request details (45 days only); requests without a credential, such as warm-up failures, are excluded.",
  "各维度数据源为小时汇总（永久保留），最近 5 分钟内的请求可能尚未计入。":
    "Each dimension uses hourly aggregates (kept forever); requests from the last 5 minutes may not be counted yet.",
  "点任意一行可钻取到下方「请求明细」。": "Click any row to drill into the “Request details” below.",
  "速度 = 输出 token ÷ 生成时间（耗时 − 首字）：左侧正文（不含思考）、右侧总产出":
    "Speed = output tokens ÷ generation time (latency − TTFB): left is body text (excluding reasoning), right is total output",
  "延迟列只统计成功请求。平均耗时 / 平均首字取自小时汇总（与总览卡片同口径）；":
    "The latency column counts successful requests only. Avg latency / avg TTFB come from hourly aggregates (same basis as the overview cards);",
  "分位为第 P50/P90/P95/P99 百分位（向上取整名次，默认 P95），取自逐请求明细，":
    "percentiles are P50/P90/P95/P99 (rank rounded up, default P95), from per-request details,",
  "请求的生成窗口不可测（无首字数据 / 没有输出 token / 生成窗口短于 200ms 或快得不合物理），不计算速度":
    "this request's generation window is unmeasurable (no TTFB data / no output tokens / window shorter than 200ms or implausibly fast); speed is not computed",
  "该组没有产出了 token 的成功请求，或生成窗口不可测，不计算速度":
    "This group has no successful requests that produced tokens, or generation windows are unmeasurable; speed is not computed.",

  // ===== 账单页 =====
  "月度账单": "Monthly bill",
  "按用户与 API Key 汇总指定月份的请求、token 与成本；可导出 CSV（按人）或 JSONL（逐条明细）。":
    "Aggregates requests, tokens and cost for the selected month by user and API Key; export CSV (by user) or JSONL (per-record details).",
  "账单月份": "Billing month",
  "导出 JSONL": "Export JSONL",
  "成本（人民币）": "Cost (CNY)",
  "该月没有请求记录": "No request records this month",
  "换一个月，或确认明细是否已过保留期。": "Try another month, or check whether details have passed the retention period.",
  "按 API Key": "By API Key",
  "该月没有带 Key 的请求": "No requests with a Key this month",
  "明细只保留 45 天；更早的月份按 Key 聚合为空，按人汇总仍来自小时表。":
    "Details are kept 45 days only; older months aggregate to empty by Key, while the per-user summary still comes from the hourly table.",
  "账单加载失败": "Failed to load the bill",
  "已导出 {0} 的 {1} 账单。": "Exported the {1} bill for {0}.",
  "导出失败：{0}": "Export failed: {0}",
  "导出失败。": "Export failed.",
  "调用示例": "Examples",
  "模型列表": "Model list",
  "输入 token 估算": "Input token estimation",
  "只实现 Codex CLI 用到的子集，与": "implements only the subset used by Codex CLI, and",
  "共用同一套选号、冷却、轮换与会话粘性。": "shares the same account selection, cooldown, rotation and session stickiness.",
  "与": "and",
  "等服务端私有工具会被显式拒绝（400），不静默降级。": " and other server-private tools are explicitly rejected (400), never silently downgraded.",
  "鉴权同时接受": "Auth also accepts",
  "（": "(",
  "等）一律显式 400，不静默降级。": " etc.) are always explicitly 400, never silently downgraded.",
  "日志（缓冲上限 {0} 行）": "Logs (buffer cap {0} rows)",
  "日志": "Logs",
  "只收本进程日志；缓冲随": "Only this process's logs; the buffer hot-reloads with",
  "热更（调小立即裁掉最旧的行）。": " (lowering it immediately trims the oldest rows).",
  "形态的行整行丢弃——宁可漏一条，也不把凭证送进浏览器。": " patterns are dropped entirely — better to miss a line than send credentials to the browser.",
  "0 = 不限制。每日类按北京时间自然日统计（与凭证限额同一口径）；": "0 = unrestricted. Daily quotas count by Beijing-time calendar day (same basis as credential limits);",
  "例如 {\"daily_requests\": 200, \"rpm\": 5}": "e.g. {\"daily_requests\": 200, \"rpm\": 5}",
  "自动（不限定渠道）": "Auto (no channel restriction)",
};

/** 动态串（含插值）的短语级翻译：对最终渲染出的中文字符串做最长匹配替换。
 *  用于模板字面量里混排数字/表达的提示语（分页、导出、图表 tooltip 等）。*/
const PHRASES: Array<[string, string]> = [
  [" 条 · 保留 45 天", " rows · kept 45 days"],
  [" 条，达到上限被截断；请缩小时间范围或加筛选后重试。", " rows, truncated at the limit; narrow the time range or add filters and retry."],
  ["（任务未轮到也算未签）", " (not yet run counts as unchecked)"],
  ["。失败原因见行内「签到记录」。", ". See “Check-in records” in the row for failure reasons."],
  ["等上游私有工具会被显式拒绝（400），不静默降级。", " and other server-private tools are explicitly rejected (400), never silently downgraded."],
  [" 等服务端私有工具会被显式拒绝（400），不静默降级。", " and other server-private tools are explicitly rejected (400), never silently downgraded."],
  [" 只实现 Codex CLI 用到的子集，与", " implements only the subset used by Codex CLI and shares the same account selection, cooldown, rotation and session stickiness with"],
  [" 共用同一套选号、冷却、轮换与会话粘性。", " ."],
  [" 只实现 Anthropic Messages 子集：图片 / 文档块与 Anthropic 服务端工具", " implements only an Anthropic Messages subset: image / document blocks and Anthropic server-side tools"],
  [" 一律显式 400，不静默降级。", " are always explicitly 400, never silently downgraded."],
  [" 鉴权同时接受 ", " Auth accepts both "],
  [" 与", " and "],
  [" 输入 token 估算", " input token estimation"],
  [" 模型列表", " model list"],
  [" 只收本进程日志；缓冲随 ", " Only this process's logs; the buffer hot-reloads with "],
  [" 热更（调小立即裁掉最旧的行）。", " (lowering it immediately trims the oldest rows)."],
  [" 脱敏规则：含 token / secret / authorization / cookie / password / api_key /", " Redaction: lines containing token / secret / authorization / cookie / password / api_key /"],
  [" 形态的行整行丢弃——宁可漏一条，也不把凭证送进浏览器。", " patterns are dropped entirely — better to miss a line than send credentials to the browser."],
  [" 形态的行整行丢弃", " patterns are dropped entirely"],
  [" 为 0。调到 1 以上即可开启", " is 0. Set it above 1 to enable"],
  ["日志页已关闭：热更项 ", "Log page is off: hot setting "],
  ["（缓冲上限 ", " (buffer cap "],
  [" 行）", " rows)"],
  ["只看这条请求的全部日志（request_id=", "Show all logs for this request (request_id="],
  [" 的激活链接", "'s activation link"],
  [" 的角色", "'s role"],
  [" 的策略", "'s policy"],
  ["已导出 ", "Exported "],
  [" 条明细。", " detail rows."],
  [" 账单。", " bill."],
  ["导出失败：", "Export failed: "],
  [" 的 ", " "],
  ["用户：", "User: "],
  ["渠道：", "Channel: "],
  ["模型：", "Model: "],
  ["凭证：", "Credential: "],
  ["请求 ID：", "Request ID: "],
  ["查看 ", "View "],
  [" 的失败明细", " failure details"],
  [" 的请求明细", " request details"],
  ["全选 ", "Select all "],
  [" 的账号", " accounts"],
  ["导入到 ", "Import to "],
  ["组内各号主窗口（", "Sum of credits expiring within each account's primary window ("],
  ["组内各号次窗口（", "Sum of credits expiring within each account's secondary window ("],
  ["）内将到期的积分合计（调度窗口，非单笔到期时刻）", ") (scheduling window, not a single expiry moment)"],
  ["）内将到期的积分合计，含主窗口的部分（调度窗口，非单笔到期时刻）", ") including the primary-window portion (scheduling window, not a single expiry moment)"],
  ["今日签到（北京时间）：已签 ", "Today's check-in (Beijing time): checked "],
  ["，失败 ", ", failed "],
  ["，未签 ", ", unchecked "],
  ["未上报错误类型的历史行显示为「失败」。失败数是", "Historical rows without an error type show as “failed”. Failures are counted by "],
  [" 口径：", " attempts: "],
  ["credit 为渠道可选字段，经常不返回；TRAE 上游不给单请求积分，带 ≈ 的数值是按官方单价折算（CodeBuddy 为上游返回的真值）。健康度只依赖额度探测接口，主指标是 token 数。缓存命中率 = 命中 token ÷ 输入 token，仅在上报过缓存时展示。",
   "credit is an optional channel field and is often absent; the TRAE upstream gives no per-request credits, so values marked ≈ are converted at official unit prices (CodeBuddy's are upstream-returned true values). Health depends only on the quota probe endpoint; the main metric is token count. Cache hit rate = hit tokens ÷ input tokens, shown only when caching was reported."],
  ["倍率＝该渠道的消耗倍率；", "Rate = this channel's consumption multiplier; "],
  ["＝免费额度，", " = free quota, "],
  ["— ＝上游未给倍率", "— = upstream gave no multiplier"],
  [" 个账号", " accounts"],
  [" 个模型", " models"],
  [" 个", " rows"],
  [" 失败", " failed"],
  ["第 ", "Page "],
  [" 页", ""],
  ["共 ", ""],
  [" 条", ""],
  ["请求量 Top ", "Top "],
  [" 模型", " models by requests"],
  ["输入 ", "Input "],
  ["输出 ", "Output "],
  ["命中率 ", "Hit rate "],
  ["命中 ", "Hit "],
  ["未命中 ", "Miss "],
  ["推理 ", "Reasoning "],
  ["平均耗时 ", "Avg latency "],
  ["平均首字 ", "Avg TTFB "],
  ["首字延迟 ", "TTFB "],
  ["首字 ", "TTFB "],
  ["耗时 ", "Latency "],
  ["正文 ", "Body "],
  ["总产出（含思考）", "Total output (incl. reasoning)"],
  ["成功率 ", "Success rate "],
  ["成功 ", "Success "],
  ["缓存命中率 ", "Cache hit rate "],
  ["请求数 ", "Requests "],
  ["请求 ", "Requests "],
  ["美元 ", "USD "],
  ["按 OpenRouter 刊例价折算", "at OpenRouter list price"],
  ["字符 ", "chars "],
  [" · 按 0.25 token/字符下界估算", " · estimated at ≥0.25 token/char"],
  ["tool 输出 ", "Tool output "],
  [" · 上下文裁剪 ", " · Context trims "],
  ["（命中 ", " (hit "],
  [" · 未命中 ", " · miss "],
  ["签到未成功", "Check-in failed"],
  ["签到成功，获得 ", "Checked in, earned "],
  [" 积分", " credits"],
  ["（", " ("],
  ["）", ")"],
  ["，", ", "],
  ["。", ". "],
  ["；", "; "],
  ["：", ": "],
];

export function trText(s: string): string {
  if (currentLang !== "en") return s;
  let out = s;
  for (const [zh, en] of [...PHRASES].sort((a, b) => b[0].length - a[0].length)) {
    if (out.includes(zh)) out = out.split(zh).join(en);
  }
  return out;
}
