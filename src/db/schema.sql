-- coding2api schema（PROPOSAL §4 定稿 + pin 列）
--
-- 变更纪律：只加不改。
--   新增列 → 这里加定义 + src/db/migrate.py 的 _MIGRATION_COLUMNS 补一条
--   删除表 → 这里删定义 + _MIGRATION_DROPS 补一条（老库不会被 CREATE IF NOT EXISTS 清掉）
--   列注释可以改（不影响存量库结构）
--

-- 注：不建 checkins / model_cache 表——签到去重由 CheckinTask 的当日作用域
-- 集合实现（上游 status 为准）；模型列表是「进程内 TTL 缓存 + DATA_DIR 落盘
-- 快照（model_catalog.json）」，不占表（见 src/api/model_catalog.py）。
-- 签到**审计日志**是另一回事，见 `checkin_events`（只增不改、不参与去重）。

-- 用户建表：users.txt（PBKDF2）降级为「引导输入」，启动时一次性导入，
-- 之后 DB 是唯一权威源。ADMIN_USERNAMES env 降级为「引导期角色来源 + 防锁死
-- 兑回」，不再参与每请求鉴权。
-- api_keys.username 由应用层校验存在性，不加外键。

CREATE TABLE IF NOT EXISTS api_keys (
    id            TEXT PRIMARY KEY,
    username      TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    key_digest    TEXT NOT NULL UNIQUE,
    preview       TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    last_used_at  INTEGER,
    -- 多 Key 出口：绑定渠道（见 KNOWN_PROVIDERS | ''=自动）与来源 IP
    -- 白名单（逗号分隔 IP/CIDR，''=不限制）。空值即老库/未设置时的原行为。
    provider_binding TEXT NOT NULL DEFAULT '',
    allowed_ips   TEXT NOT NULL DEFAULT '',
    -- Key 细粒度策略：模型白名单（fnmatch glob，逗号分隔，''=不限制）
    -- 与到期时间（epoch 秒，NULL=永不过期）。
    allowed_models TEXT NOT NULL DEFAULT '',
    expires_at    INTEGER,
    -- Key 级模型别名（与全局 `MODEL_ALIASES` **同一语法**：`对外名=模型@渠道;…`，
    -- '' = 未配置）。解析时 Key 级优先、未命中回落全局别名，两者都没有则按原名
    -- 透传；`模型@渠道` 强制写法不参与别名改写。存文本而非拆表：别名的条目数
    -- 由用户自己定，读路径宽容解析（坏段忽略），坏行退化为「无 Key 别名」。
    model_aliases TEXT NOT NULL DEFAULT '',
    -- Key 级配额（JSON 文本，''=不限制）。结构见 src/auth/access.py
    -- 的 parse_key_quota：daily_requests / daily_tokens / daily_cost_usd /
    -- rpm / tpm / max_concurrency，0 或缺失的键 = 该项关闭。
    -- 存文本而不是拆列：配额项是「可增可减的策略集合」，拆列会让每次加一项
    -- 都要走迁移；读路径宽容解析，坏行退化为「不限制」而不是崩掉出口。
    quota         TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS credentials (
    id               TEXT PRIMARY KEY,
    provider         TEXT NOT NULL,          -- 见 KNOWN_PROVIDERS（src/engine/model_resolver.py）
    nickname         TEXT NOT NULL DEFAULT '',
    data_enc         BLOB NOT NULL,          -- Fernet 加密的凭证 JSON
    enabled          INTEGER NOT NULL DEFAULT 1,   -- 用户软开关
    disabled         INTEGER NOT NULL DEFAULT 0,   -- session 死亡硬禁用
    disabled_reason  TEXT,
    pinned           INTEGER NOT NULL DEFAULT 0,   -- 手动指定当前凭证
    health           INTEGER,                      -- NULL=unknown；0-100=known；-1=exhausted
    cooling_until    INTEGER,
    -- 冷却来源（ErrKind 值：soft / credit / plan / restricted / other / ...）：
    -- 上游点名的恢复时刻属于「等一会就好」，人工 revive 不该顺手解掉。
    -- NULL = 无冷却或老库未回填（按「本地冷却」处理，revive 照旧清除）。
    cooling_kind     TEXT,
    err_count        INTEGER NOT NULL DEFAULT 0,
    quota_remaining  REAL,
    quota_total      REAL,
    quota_cycle_end  INTEGER,                      -- 最早到期 epoch；渠道无此信息为 NULL
    quota_expiry_ladder TEXT,                      -- 到期阶梯 JSON [[epoch, 剩余积分]]；无到期信息为 NULL
    quota_packages   TEXT,                      -- 额度包明细 JSON [{"name","total","used","end","expiring"}]，仅展示
    web_cookie_state TEXT,                      -- 网页明细源状态：NULL=未配置/未知，ok=正常，expired=会话失效（仅提示）
    -- 账号密码状态（仅小浣熊按需登录用）：NULL=未配置，1=已保存。
    -- 只存「有没有」，账号密码本身在 data_enc 里（导出时被剔除），
    -- 故列表页能显示「已保存」而不必解密任何凭据。
    login_secret INTEGER,
    -- 出站指纹清洗开关（仅 CodeBuddy / 国际站，三态）：NULL=跟随全局 env，1=显式开，0=显式关。
    -- 只存派生标记，列表页不必为一行状态逐条解密 data_enc（同 login_secret）。
    sanitize_markers INTEGER,
    routing_weight   INTEGER,                   -- 调度权重：NULL/0=默认；正数越大越先被选中（仅管理员显式偏好）
    quota_probed_at  INTEGER,
    token_expires_at INTEGER,                   -- access token 到期 epoch；NULL=老库未回填，0=未知
    token_issued_at  INTEGER,                   -- access token 签发 epoch（JWT iat）：进度条满量程与「最后续期」
    -- 不可续期标记（第 42 版补列）：NULL=未知/可续期，1=该渠道这类凭证**天生
    -- 没有 refresh 能力**（手工导入的 bearer-only token / Cookie 会话），到期只能
    -- 重新粘贴。与「刷新令牌已失效」（`disabled_reason` 那类，需重新登录）分开：
    -- 前者是结构性的、重试无意义，后者是票据被消费。
    -- 只由写入口按渠道能力派生，读路径不猜（NULL 不展示，避免老库全标成不可续期）。
    refreshable      INTEGER,
    growth_last_run_at INTEGER,                    -- 成长中心最近一轮执行时间（仅 CodeBuddy）
    growth_last_result TEXT,                       -- 该轮一行中文汇报
    tags             TEXT NOT NULL DEFAULT '',     -- 逗号分隔的运维标签（纯展示筛选，不参与调度）
    created_at       INTEGER NOT NULL,
    -- 编辑版本号（乐观并发，第 39 版补列）：管理面每次**人工编辑**该行都推进
    -- （`MAX(now, 旧值+1)`——同一秒里的两次编辑也不会撞成同版本），编辑端点
    -- 用请求里的 `expected_updated_at` 比对；不一致 = 别人先保存了，回 409 +
    -- 当前快照。老库补 0 =「从未编辑」，读路径不必判空即可比较。
    -- 后台自动写（冷却/额度/健康度/刷新续期）**不推进**：否则打开中的编辑页会被
    -- 30s 一次的轮询写成「过期」，冲突检测退化成永远 409。
    updated_at       INTEGER NOT NULL DEFAULT 0,
    -- 账号级模型白名单（fnmatch glob，逗号分隔，''=不限制，与 api_keys 同语法）：
    -- 请求模型不在列表里时该凭证**不参与本次选号**（不硬禁用、不写冷却）；只影响
    -- 对话/推理流量的候选集，签到/刷新/探活等后台任务照常看到全部凭证。
    allowed_models   TEXT NOT NULL DEFAULT '',
    -- 账号级模型黑名单（同语法）：命中即不参与该模型的选号。与白名单是
    -- **交集**（先过白名单再排黑名单），黑名单优先——一个号被某模型封了
    -- （11102 负缓存 / 6004 模型限流）时不必整号停用，只摘掉那一个模型。
    blocked_models   TEXT NOT NULL DEFAULT '',
    added_by         TEXT                          -- 应用层校验存在于 users 表
);

CREATE INDEX IF NOT EXISTS idx_credentials_provider ON credentials(provider);

-- 凭证级限额护栏（每凭证可选，缺行 = 不受限）。
--
-- 四个护栏与 src/engine/limits.py 的 evaluate 一一对应，全部以「当日」
-- （北京时间自然日）为口径，0 / NULL 表示该护栏关闭：
--   keep_credits      账户剩余积分 ≤ 该值时停用（给号留底，不跑空）
--   daily_tokens      当日 token（输入+输出）达到上限时停用
--   daily_credits     当日 credit 达到上限时停用
--   per_model_tokens  JSON {模型: 当日 token 上限}，某模型达到上限时只停该模型
--
-- 为什么单独建表：限额是「凭证的可选附加策略」，大多数凭证没有；塞进
-- credentials 会加一批恒 NULL 的列，且限额变更频率与凭证主体不同。
CREATE TABLE IF NOT EXISTS credential_limits (
    credential_id    TEXT PRIMARY KEY,
    keep_credits     REAL,
    daily_tokens     INTEGER,
    daily_credits    REAL,
    per_model_tokens TEXT NOT NULL DEFAULT '{}',   -- JSON：{模型名: token 上限}
    updated_at       INTEGER NOT NULL,
    updated_by       TEXT
);

CREATE TABLE IF NOT EXISTS usage_events (
    id               TEXT PRIMARY KEY,
    ts               INTEGER NOT NULL,
    username         TEXT NOT NULL,
    provider         TEXT NOT NULL,
    credential_id    TEXT,
    model            TEXT NOT NULL,
    ok               INTEGER NOT NULL,
    error_type       TEXT,
    input_tokens     INTEGER,
    output_tokens    INTEGER,
    reasoning_tokens INTEGER,
    cached_tokens    INTEGER,                  -- 输入中命中缓存的 token（上游可选，NULL=未上报）
    cache_creation_tokens INTEGER,             -- 输入中写入缓存的 token（Anthropic 口径，NULL=未上报）
    credit           REAL,                     -- 上游可选字段，两边都经常为 NULL
    credit_estimated INTEGER NOT NULL DEFAULT 0,  -- credit 是否本服务推算（1=推算，展示标 ≈）
    -- 成本估算（OpenRouter 刊例价 × 当时汇率，写入时定值）：NULL=未匹配到定价或未上报 token。
    -- 两列同生同灭；历史行不随汇率/价表变化而重算。
    cost_usd         REAL,
    cost_cny         REAL,
    latency_ms       INTEGER,             -- 端到端耗时（排队+首字+生成），非网络延迟
    ttfb_ms          INTEGER,             -- 首字延迟（请求开始到首个内容帧）
    -- 请求 ID（响应头 X-Request-ID 同值）：把「用户报的一个请求」与这行明细、
    -- 以及与上游日志对齐。NULL=老库历史行（未回填）；入站未带头时自生成。
    request_id       TEXT,
    -- 发起请求的 API Key id（api_keys.id）。NULL = 老库历史行、Cookie 会话调用
    -- 或未带 Key 的调用。只由鉴权层写入（请求头不可信），供按 Key 计量与自助
    -- 用量查询；`usage_hourly` 刻意不加该维度（会炸维度，聚合走明细表）。
    api_key_id       TEXT,
    -- 精确响应缓存命中（1=命中，0/NULL=未命中）。命中行没有真实上游调用：
    -- token / credit / 成本四列为 NULL，`error_type` 记 'cache_hit'。单列存是
    -- 为了能在小时汇总里数命中率（明细按保留期（默认 45 天，配置项
    -- `RETENTION_DAYS`）裁剪后仍要能算）。
    cache_hit        INTEGER NOT NULL DEFAULT 0,
    -- 发出该请求时的输入 token 估算（`engine/compress.estimate_messages` 口径）：
    -- 与 `input_tokens`（上游真实值）的比值中位数用于按 (渠道, 模型) 校准压缩
    -- 预算（issue #331）。NULL = 老库历史行 / 无 messages（不回填）。
    input_tokens_estimate REAL,
    -- 工具计量（COD-335）：普通推理请求为 NULL/0；网关代执行的托管工具
    -- （目前只有 web_search）每次实际调用记一行，tool_calls=调用次数（当前恒 1），
    -- tool_results=返回结果条数（不落查询与结果正文）。
    tool_type         TEXT,
    tool_calls        INTEGER NOT NULL DEFAULT 0,
    tool_results      INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_events(ts);
CREATE INDEX IF NOT EXISTS idx_usage_user ON usage_events(username, ts);
-- 失败归因的救援索引 `idx_usage_request_rescue (request_id, username, ok)`
-- 不在这里建：request_id 是老库后补的列，`executescript` 先于补列执行会报
-- "no such column"，只能走 `migrate.py` 的 `_MIGRATION_INDEXES`。
-- 旧版单独的 `idx_usage_request (request_id)` 已被它完全覆盖（前缀相同），
-- 第 44 版删除：老库由 `_MIGRATION_INDEX_DROPS` 清掉，新库本就不建。

CREATE TABLE IF NOT EXISTS usage_hourly (
    hour_utc      INTEGER NOT NULL,
    username      TEXT NOT NULL,
    provider      TEXT NOT NULL,
    model         TEXT NOT NULL,
    requests      INTEGER NOT NULL DEFAULT 0,
    ok_count      INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,      -- 命中缓存的输入 token 之和
    cached_known  INTEGER NOT NULL DEFAULT 0,      -- 上报过 cached_tokens 的条数（=0 时该值不可信）
    -- 缓存命中率的分母：只累加**上报过** cached_tokens 的明细的 input_tokens。
    -- 上游未上报（NULL，如 TRAE 2026-10-24 起）的输入量不进分母，否则该渠道
    -- 巨大的输入量会把全站命中率稀释成接近 0。老库补列后历史行为 0，查询侧
    -- 对「cached_input_tokens=0 且 cached_known>0」回退用 input_tokens 兜底。
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,  -- 写入缓存的输入 token 之和（Anthropic 口径）
    -- 工具调用次数与其中成功次数（COD-335：托管工具/检索计量，独立于请求数）
    tool_calls    INTEGER NOT NULL DEFAULT 0,
    tool_ok_count INTEGER NOT NULL DEFAULT 0,
    credit_sum    REAL,
    credit_known  INTEGER NOT NULL DEFAULT 0,
    credit_estimated_known INTEGER NOT NULL DEFAULT 0,  -- 其中推算值条数（>0 时该值标 ≈）
    -- 成本估算聚合：USD/CNY 两列由同一条明细同时写入，故共用一个 cost_known 计数；
    -- cost_known=0 时两列不可信（该小时没有任何可定价明细），查询回 None。
    cost_usd_sum  REAL,
    cost_cny_sum  REAL,
    cost_known    INTEGER NOT NULL DEFAULT 0,
    latency_sum   INTEGER NOT NULL DEFAULT 0,
    ttfb_sum      INTEGER NOT NULL DEFAULT 0,
    -- 响应缓存命中数（含在 requests 里）：命中率 = cache_hits / requests。
    -- 命中行不贡献 token / 成本（口径见 PROPOSAL「响应缓存」）。
    cache_hits    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour_utc, username, provider, model)
);

-- 全维度小时汇总（凭证 / Key / 错误类型维度）。与 `usage_hourly` 并存：
-- 那张表服务总览/图表/账单按人（主键小、扫得快），这张表服务「明细被清理后
-- 仍要能按凭证/按 Key 统计」的路径。
--
-- **为什么单独一张表而不是给 usage_hourly 加列**：多三个维度后主键变成 7 列，
-- 总览的 `GROUP BY provider` 要扫的行数从「每小时几十行」涨到「每小时几百行」，
-- 而总览是最高频的查询。分表让两边各自按自己的粒度走索引。
--
-- **三个新维度列是 `NOT NULL DEFAULT ''` 而非可空**：SQLite 的 `ON CONFLICT`
-- 对主键里的 NULL 不生效（NULL ≠ NULL），增量累加会退化成无限 INSERT。哨兵值
-- `''` 表示「无此维度」（未归属 Key / 无凭证的预热失败 / 成功行的无错误类型）。
--
-- 体积：按保留期（默认 45 天，配置项 `RETENTION_DAYS`）估算约 2300 行 / 0.5MB
-- （旧 90 天口径实测约 4600 行 / 1MB，是现行口径的两倍）。比它替代的那部分明细
-- 扫描便宜两个数量级。
CREATE TABLE IF NOT EXISTS usage_hourly_dim (
    hour_utc      INTEGER NOT NULL,
    username      TEXT NOT NULL,
    provider      TEXT NOT NULL,
    model         TEXT NOT NULL,
    -- 哨兵 ''：无凭证 / 未归属 Key / 成功行（error_type 为 NULL）
    credential_id TEXT NOT NULL DEFAULT '',
    api_key_id    TEXT NOT NULL DEFAULT '',
    error_type    TEXT NOT NULL DEFAULT '',
    requests      INTEGER NOT NULL DEFAULT 0,
    ok_count      INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    cached_known  INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    -- 工具调用次数与其中成功次数（COD-335：托管工具/检索计量，独立于请求数）
    tool_calls    INTEGER NOT NULL DEFAULT 0,
    tool_ok_count INTEGER NOT NULL DEFAULT 0,
    credit_sum    REAL,
    credit_known  INTEGER NOT NULL DEFAULT 0,
    credit_estimated_known INTEGER NOT NULL DEFAULT 0,
    cost_usd_sum  REAL,
    cost_cny_sum  REAL,
    cost_known    INTEGER NOT NULL DEFAULT 0,
    -- 拿到 token 却定不了价的请求数（`cost_usd IS NULL AND (input_tokens IS NOT
    -- NULL OR output_tokens IS NOT NULL)`）。Key 级成本配额要据此 fail closed：
    -- 只比较已知成本会把无价请求当 0 元，配额永远不触发。
    cost_unknown  INTEGER NOT NULL DEFAULT 0,
    latency_sum   INTEGER NOT NULL DEFAULT 0,
    ttfb_sum      INTEGER NOT NULL DEFAULT 0,
    cache_hits    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour_utc, username, provider, model,
                 credential_id, api_key_id, error_type)
);

-- 成长中心运行记录（仅 CodeBuddy 有该活动）。
-- 不建明细子表：一轮的 7 类领取合并成一行 report 文本（人话），
-- 界面直接展示，也便于「今天这个号到底领到了什么」一句话回答。
CREATE TABLE IF NOT EXISTS growth_events (
    id             TEXT PRIMARY KEY,
    credential_id  TEXT NOT NULL,
    ts             INTEGER NOT NULL,
    ok             INTEGER NOT NULL,
    session_dead   INTEGER NOT NULL DEFAULT 0,   -- 登录态失效：需要重新登录（硬禁用）
    report         TEXT NOT NULL DEFAULT '',     -- 一行中文汇报
    credit         REAL,                         -- 本轮累计获得积分（可缺）
    energy         INTEGER,
    streak_days    INTEGER,
    trigger        TEXT NOT NULL DEFAULT 'auto'  -- auto=定时 | manual=管理台手动
);

CREATE INDEX IF NOT EXISTS idx_growth_cred_ts ON growth_events(credential_id, ts);

-- 每日签到运行记录（checkin_events）：每次对一条凭证执行签到就落一行。
--
-- 为什么落库：签到「界面显示成功却加不到积分」是实测过的用户反馈，而任务报告
-- 只有聚合计数（attempted/succeeded/failed/skipped），事后无法回答「这个号昨天
-- 几点签的、领了多少、上游回了什么码」。故按凭证逐次记一行，保留期与请求明细
-- 一致（RetentionTask 清理）。
-- 只存汇总：不落上游原始响应体（可能回显凭证片段）。
-- 与已删除的 `checkins` 表无关：那张表是**去重**用（现由 CheckinTask 当日作用域
-- 集合承担），本表是**审计日志**，只增不改、不参与去重。
CREATE TABLE IF NOT EXISTS checkin_events (
    id             TEXT PRIMARY KEY,
    credential_id  TEXT NOT NULL,
    ts             INTEGER NOT NULL,
    ok             INTEGER NOT NULL,
    already        INTEGER NOT NULL DEFAULT 0,   -- 上游判「今日已签」（已签不算错误）
    manual_required INTEGER NOT NULL DEFAULT 0,  -- 按设计需网页端手动领取（非失败，不计告警）
    credit         REAL,                         -- 本次领取积分（可缺）
    code           INTEGER,                      -- 上游业务码（可缺）
    message        TEXT NOT NULL DEFAULT '',     -- 一行中文/上游文案
    trigger        TEXT NOT NULL DEFAULT 'auto'  -- auto=定时 | manual=管理台手动
);

CREATE INDEX IF NOT EXISTS idx_checkin_cred_ts ON checkin_events(credential_id, ts);

-- 变动流水：额度探测写回时比对余额，每本账各增记一条。
--
-- 为什么靠 diff：签到 / 成长中心的上游接口普遍不打日志，拿不到「这次动作
-- 加了多少分」。所以本表记的是**两次探测之间的净变化**，不是动作归因——
-- source 只表达归因已知度（observed=常规探测区间 / sync=首次建立基线），
-- 绝不写「签到 +5」这种上游并未告知的结论。
--
-- `ledger` 区分两本账：`pool`＝每日 token 池（福利模型用，CodeArts 之外
-- 各渠道的主账）、`credits`＝积分账（CodeArts 内置模型用）。两本账数值
-- 量级与语义都不同（每日池约 1000、积分账约 14000），混在一个列表里会被
-- 读成同一本账的连续读数，故查询侧按它分开读。
--
-- before/after 可空：只在两端都拿得到数值时才记 delta；任一为 NULL 时
-- 本行说明「变化无法量化」（如探测失败后恢复），不猜 0。
CREATE TABLE IF NOT EXISTS credit_events (
    id             TEXT PRIMARY KEY,
    credential_id  TEXT NOT NULL,
    ts             INTEGER NOT NULL,             -- 观测时刻（本次探测写回时间）
    window_start   INTEGER,                      -- 变化覆盖起点（上次成功探测时刻）
    before         REAL,                         -- 上次观测余额（可空）
    after          REAL,                         -- 本次观测余额（可空）
    delta          REAL,                         -- after - before，仅两端可算时非空
    source         TEXT NOT NULL DEFAULT 'observed',
                   -- observed=两次探测间净变化 | sync=首次建立基线（无对照）
    ledger         TEXT NOT NULL DEFAULT 'pool'
                   -- pool=每日 token 池（福利模型）| credits=积分账（内置模型）
);

CREATE INDEX IF NOT EXISTS idx_credit_events_cred_ts
    ON credit_events(credential_id, ts);

-- (凭证, 模型) 级冷却：模型级限流（6004）与「该后端无此模型」（11102）负缓存。
--
-- 必须与 credentials.cooling_until 分开：6004 只影响触发的那个模型，
-- 写进账号级冷却会让同账号的其他模型一起不可用（实测语义）。
-- hits 供指数退避（模型冷却翻倍封顶 2h；负缓存 6h→24h）。
CREATE TABLE IF NOT EXISTS credential_model_cooldowns (
    credential_id  TEXT NOT NULL,
    model          TEXT NOT NULL,
    cooling_until  INTEGER NOT NULL,
    hits           INTEGER NOT NULL DEFAULT 0,
    reason         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (credential_id, model)
);

CREATE INDEX IF NOT EXISTS idx_model_cooling_until
    ON credential_model_cooldowns(cooling_until);

-- 主动探活结论：(渠道, 模型) 级，与生产冷却/统计**完全隔离**。
--
-- 为什么单独建表：`credential_model_cooldowns` 是「调度要不要避开」的权威
-- 状态，由真实请求的失败驱动；探活只是「再试一次看恢复没有」的观测。把
-- 探活结论写进冷却表会让一次探测直接改变选号结果（探测失败 ≠ 上游拒绝），
-- 而写进 usage_events 会污染用量与成本统计。故独立成表，只供管理台展示 +
-- 「探活成功就清负缓存」这一个动作。
--
-- `state`：ok（探活成功）/ failed（上游明确不认这个模型）/ inconclusive
-- （额度、限流、网络等与模型无关的失败——**绝不能**据此禁用）。
-- `manual`：人工接管标记（非空 = 跳过自动探活），见 src/api/admin_model_availability.py。
-- `failed` 时该 (渠道, 模型) 会被模型列表摘掉（**不看**同渠道的
-- `credential_model_cooldowns` 是否仍生效）；恢复靠复探成功（`ModelProbeTask`
-- 每轮探 failed 行），隐藏没有到期时间，见 src/api/models.py::merged_entries。
CREATE TABLE IF NOT EXISTS model_probes (
    provider      TEXT NOT NULL,
    model         TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT '',
    failures      INTEGER NOT NULL DEFAULT 0,
    last_probe_at INTEGER NOT NULL DEFAULT 0,
    last_ok_at    INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT NOT NULL DEFAULT '',
    manual        TEXT NOT NULL DEFAULT '',
    updated_at    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, model)
);

-- 运行时配置覆盖：只存「管理台改过」的 key，未出现的 key 回落 env。
--
-- 为什么单独建表而不是加列到别的表：键集合随版本演进（新增可热更项不
-- 需要迁移），且 key/value 都是文本，值的类型与取值范围由
-- src/runtime_settings.py 的 HOT_SETTINGS 白名单校验——表本身不做约束，
-- 白名单外/类型非法的行在读取时被忽略并记日志，不让一行坏数据把服务拖崩。
-- 注意：这里存的是**覆盖意图**，不是权威值；env 仍是默认值来源。
CREATE TABLE IF NOT EXISTS runtime_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,        -- 统一以文本存储，读时按白名单类型解析
    updated_at  INTEGER NOT NULL
);

-- 渠道作用域配置覆盖：只存「管理台渠道页改过」的 (provider, key)，未出现的
-- 回落全局 runtime_settings / env。
--
-- 优先级：provider 覆盖 > 全局 runtime_settings 覆盖 > env。key 仍由
-- src/runtime_settings.py 的 HOT_SETTINGS 白名单校验（且必须属于该 provider
-- 的 scoped 清单），表本身不做约束；白名单外/类型非法的行读取时忽略并记日志。
CREATE TABLE IF NOT EXISTS provider_settings (
    provider    TEXT NOT NULL,        -- 渠道 id（内置渠道清单见 model_resolver）
    key         TEXT NOT NULL,        -- HOT_SETTINGS 中 provider 命中本渠道的 key
    value       TEXT NOT NULL,        -- 统一文本存储，读时按白名单类型解析
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (provider, key)
);

-- 管理台用户账号。启动时由 users.txt 导入一次，之后本表是唯一权威源。
--
-- 为什么建表：users.txt 只能手工编辑 + 重启才生效，做不到「禁用立即踢会话」
-- 「改角色即时生效」「登录与操作留痕」。本表把身份变成可运维的数据。
--
-- 两个安全相关的列需要解释：
--   session_epoch  会话吊销。签名 Cookie 不落库，无法逐条作废，于是改密/禁用/
--                  改角色时 +1；Cookie 里带上签发时的 epoch，每请求比对，
--                  不等即 401。代价是这几个动作会让该用户所有会话重新登录
--                  ——这是有意的：降级必须立刻可信。
--   must_change_password  首登强制改密。为 1 时除放行清单外的端点全部 403。
CREATE TABLE IF NOT EXISTS users (
    username             TEXT PRIMARY KEY,
    password_hash        TEXT NOT NULL,           -- 复用 users.txt 的 PBKDF2 格式
    role                 TEXT NOT NULL DEFAULT 'viewer',  -- admin | operator | viewer
    enabled              INTEGER NOT NULL DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    session_epoch        INTEGER NOT NULL DEFAULT 0,
    -- 一次性激活令牌：只存摘要，明文仅在创建响应里回显一次，与 API Key 同一心智模型。
    -- 用户带 token 访问 /activate 自设密码；成功即清空。NULL = 无待激活令牌。
    activation_digest    TEXT,
    activation_expires_at INTEGER,
    created_at           INTEGER NOT NULL,
    updated_at           INTEGER NOT NULL,
    created_by           TEXT,                    -- 建号者用户名；引导导入为 NULL
    -- 用户级策略（仅约束**管理台 Playground** 的会话直连，不影响该用户的 API Key）：
    -- 没有这两列时，viewer 用会话 Cookie 直调任意模型就绕过了 Key 的模型白名单与
    -- 配额——管理台是「人能进门」的地方，出站策略必须按人再判一次。
    -- allowed_models：fnmatch glob，逗号分隔，'' = 不限制（与 api_keys 同语法）。
    allowed_models       TEXT NOT NULL DEFAULT '',
    -- quota：JSON 文本，'' = 不限制；结构见 src/key_quota.py（当日请求/token/成本、
    -- rpm/tpm/并发）。用量按**用户名**聚合：该用户经由任何入口（含自己的 Key）
    -- 产生的用量都计入，配额语义是「这个人一天能用多少」，不是「这把 Key」。
    quota                TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_users_role_enabled ON users(role, enabled);
CREATE INDEX IF NOT EXISTS idx_users_activation ON users(activation_digest);

-- 审计流水：登录、账号变动、凭证写操作。
--
-- 为什么单独建表而不是只打日志：日志会滚动丢失、无法按 actor 过滤、也不能在
-- 管理台展示。detail 只放可读短句，绝不写密码 / 令牌 / 凭证明文。
-- 失败登录同样入库（ok=0）——「谁在什么时候试了谁的账号」正是审计的价值。
CREATE TABLE IF NOT EXISTS audit_events (
    id      TEXT PRIMARY KEY,
    ts      INTEGER NOT NULL,
    actor   TEXT NOT NULL,                        -- 操作者；失败登录为被尝试的用户名
    action  TEXT NOT NULL,                        -- 见 src/audit/actions.py 枚举
    target  TEXT,                                 -- 被动方（用户名 / 凭证 id）
    detail  TEXT NOT NULL DEFAULT '',
    ip      TEXT,
    ok      INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_events(actor, ts);

-- 运维告警事件：后台周期评估十类规则（池耗尽 / 任务连续失败 / token
-- 临近到期 / 上游错误率骤升 / 单 Key 用量暴涨 / 非工作时段 / 预算分层 /
-- 渠道零成功 / 签到连续失败），
-- 命中即落一行，供管理台「站内告警记录」回看。
--
-- 为什么落库而不是像 TaskStatusStore 只留内存：告警的价值恰在「错过的那段
-- 时间发生了什么」——夜里池子耗尽、某任务连挂几轮，运维醒来要能看见，而
-- 任务 last-run 是进程内、重启就丢。保留期由 retention 任务按明细同一策略清理。
-- (rule, scope) 是静默去重键：同一条告警在静默窗内不重复落库，避免每轮刷屏。
CREATE TABLE IF NOT EXISTS alert_events (
    id             TEXT PRIMARY KEY,
    ts             INTEGER NOT NULL,
    rule           TEXT NOT NULL,          -- pool_empty | task_failed | token_expiring | error_rate
    severity       TEXT NOT NULL,          -- critical | warning
    scope          TEXT NOT NULL DEFAULT '', -- 具体对象：pool / 任务 key / 凭证 id / 渠道
    message        TEXT NOT NULL,
    detail         TEXT NOT NULL DEFAULT '', -- JSON 补充数据（计数 / 到期时间等）
    delivered      INTEGER NOT NULL DEFAULT 0, -- webhook 是否投递成功（0=未配置或失败）
    delivery_error TEXT,
    -- 恢复通知：该 (规则, 对象) 的告警在此时刻被观测到恢复（NULL=仍在告警中）。
    -- 迟滞状态机在内存里维护「连续命中/连续恢复」计数，只有确认恢复才写这里，
    -- 并外推一条 resolved 通知（见 src/tasks/alerting.py）。
    resolved_at    INTEGER
);

CREATE INDEX IF NOT EXISTS idx_alert_ts ON alert_events(ts);
CREATE INDEX IF NOT EXISTS idx_alert_rule_scope ON alert_events(rule, scope);
-- 注：resolved_at 上的索引不在这里，因为它引用的列本身是迁移补的
-- （见 src/db/migrate.py 的 _MIGRATION_INDEXES）——老库执行到本脚本时该列
-- 尚未补上，CREATE INDEX 会 no such column。新库由迁移循环统一建。

-- 日志环形表（E3 持久化）：进程重启后仍能回看「刚刚发生了什么」。
-- 与 audit_events 的区别：这里是**运维视图**（路由 / 上游错误文案 / 请求 ID），
-- 不是合规流水；每行写入前已过 `redact_or_drop` 脱敏，命中敏感形态整行丢弃。
-- 容量由 `LOG_PERSIST_LINES` 控制（0 = 不落库，只保留内存环），超出时按
-- `seq` 从旧到新删除——保留最近 N 行而不是按时间，重启前后口径一致。
CREATE TABLE IF NOT EXISTS log_events (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,           -- epoch 秒（整数：够排障，省空间）
    level      TEXT NOT NULL,              -- DEBUG / INFO / WARNING / ERROR
    logger     TEXT NOT NULL,
    message    TEXT NOT NULL,
    request_id TEXT,                       -- 无请求上下文（后台任务）时为 NULL
    -- 归因两列（v46）：这一行来自哪个渠道、哪个凭证。由日志写入的统一封装处
    -- （`webapp/log_buffer.LogBufferHandler`）从请求上下文自动带出，不在各调用点
    -- 手工传参；无请求上下文的日志（启动期、后台任务）为 NULL。**不建外键**：
    -- 凭证删除后日志保留原始 id，供事后追责。NULL 不匹配任何筛选条件（历史行
    -- 按「未标注」处理，不回溯）。索引见 migrate.py 的 `_MIGRATION_INDEXES`
    -- （补列后才能建，写进本脚本会让老库在 executescript 阶段就撞 no such column）。
    provider      TEXT,
    credential_id TEXT
);

-- 按 request_id 回溯一次请求的全部日志（`GET /api/logs?request_id=…`）
CREATE INDEX IF NOT EXISTS idx_log_events_request_id ON log_events(request_id);

-- 凭证可用性时间线（credential_events）：每次「可用性状态迁移」落一行。
--
-- 为什么单独建表：`credential_model_cooldowns` / `credentials.cooling_until`
-- 只有**当前态**（覆盖写），回答不了「昨天 14:00 这个号为什么不可用」。
-- 把历史塞进冷却表会被下一次迁移覆盖掉；写进 `usage_events` 又会污染用量与
-- 成本统计（那是有请求才有行的口径，冷却到期是后台事件）。故独立成表，只增
-- 不改，保留期由 RetentionTask（30 天）裁剪。
--
-- `event` 取值（写入点全部在 src/db/repo.py 的状态迁移函数内，与状态
-- UPDATE 同事务；见 `CREDENTIAL_EVENT_KINDS`）：
--   cooldown_start —— 账号级或 (凭证, 模型) 级冷却开始
--   cooldown_end   —— 冷却到期回收 / 负缓存被清除
--   hard_failure   —— 硬禁用（session 死亡 / 上游风控）
--   revived        —— 人工恢复（force 与否写在 detail）
--   enabled        —— 管理台用户软开关：启用
--   disabled       —— 管理台用户软开关：停用
--
-- `reason` 只放**脱敏枚举**（ErrKind 值 / 'model' / 'blocked' / 'expired'），
-- **不得写上游响应正文**：正文可能回显凭证片段。`detail` 是可读短句，同样
-- 禁止凭证明文。`model` 仅模型级事件非空（账号级为 NULL）；`request_id`
-- 关联触发这次迁移的请求（后台任务/无请求上下文为 NULL）。
CREATE TABLE IF NOT EXISTS credential_events (
    id             TEXT PRIMARY KEY,
    credential_id  TEXT NOT NULL,
    ts             INTEGER NOT NULL,             -- 迁移发生时刻（epoch 秒）
    event          TEXT NOT NULL                -- 见上：六类状态迁移
                   CHECK (event IN ('cooldown_start', 'cooldown_end', 'hard_failure',
                                    'revived', 'enabled', 'disabled')),
    reason         TEXT NOT NULL DEFAULT '',     -- 脱敏枚举（不是上游正文）
    model          TEXT,                         -- 模型级冷却/负缓存时非空
    detail         TEXT NOT NULL DEFAULT '',     -- 一行可读短句（无凭证明文）
    request_id     TEXT                          -- 触发迁移的请求 ID（可空）
);

-- 时间线按 (凭证, 时间窗) 倒序翻页：没有它会每次全表扫。
CREATE INDEX IF NOT EXISTS idx_credential_events_cred_ts
    ON credential_events(credential_id, ts);
-- 保留期裁剪按 ts 从旧到新删：单列索引让 DELETE 只碰过期段。
CREATE INDEX IF NOT EXISTS idx_credential_events_ts ON credential_events(ts);

-- 访问冻结（access_freezes）：上游内容拒绝的**发起者**归因计数。
--
-- 为什么按发起者而不是凭证：内容安全拒绝（如 CodeBuddy 403 + 11128）是
-- 请求内容触发的，同池换号只会在更多账号上留下同样的拒绝记录。把发起者
-- （API Key 所属用户名；无用户名时用 Key id）与渠道组合成冻结键，才能
-- 「一个人违规只停他自己」，不连累其他租户。
--
-- 本表**只增不改**：每一行是一次内容拒绝的命中记录（同一 subject×provider
-- 可有多行），阈值 `ACCESS_FREEZE_THRESHOLD` 按累计行数判定是否冻结；
-- 阈值 0 = 只记录不拦截。解冻 = 删除该 (subject, provider) 的全部行并写审计。
-- `reason` 只入脱敏标识（上游业务码 / HTTP 状态），不得写上游正文。
CREATE TABLE IF NOT EXISTS access_freezes (
    subject   TEXT NOT NULL,              -- 发起者：用户名，无则 API Key id
    provider  TEXT NOT NULL,              -- 渠道 id（与 credentials.provider 同域）
    reason    TEXT NOT NULL DEFAULT '',   -- 脱敏标识（code=11128 / status=403）
    frozen_at INTEGER NOT NULL,           -- 命中时刻（epoch 秒）
    frozen_by TEXT NOT NULL DEFAULT 'auto' -- auto=自动命中；解冻不留行，审计在 audit_events
);

-- 判定是否冻结按 (subject, provider) 计数；列出/解冻也按这两个键过滤。
CREATE INDEX IF NOT EXISTS idx_access_freezes_subject_provider
    ON access_freezes(subject, provider, frozen_at);

-- 清理脚本（scripts/cleanup_invalid_stats.py）的白打兜底按「某渠道 + 时间窗」
-- 点查冻结命中，上面那张索引最左列是 subject 吃不到，故另有
-- idx_access_freezes_provider_frozen_at——建在 `_MIGRATION_INDEXES`（与其它
-- 历史索引同处，见该清单注释）。

-- Responses 多轮会话前缀缓存（`previous_response_id` 命中拼接，COD-125）。
--
-- 一行 = 一次**成功且无工具调用**的 Responses 响应的「下一轮最小前缀」：
-- 本轮 chat messages（不含每轮重发的 `instructions` system 消息）+ 本轮
-- assistant 正文。不存事件流、不存工具调用中间态、不存推理内容——工具调用
-- 轮次无法只用正文无损还原，直接不落缓存（下一轮按未命中处理）。
-- 读取要求 response_id + api_key_id + model 三者一致：跨 Key / 跨模型一律
-- 未命中，绝不复用别人的上下文。写入时就地淘汰：先按 TTL 删过期行，再按
-- created_at 从旧到新删到「每 Key 条数上限」。
CREATE TABLE IF NOT EXISTS response_sessions (
    response_id TEXT PRIMARY KEY,   -- Responses 的 `resp_xxx`（客户端回传）
    api_key_id  TEXT NOT NULL,      -- 隔离键一：api_keys.id
    model       TEXT NOT NULL,      -- 隔离键二：本轮请求里的模型名（含 @渠道）
    prefix      TEXT NOT NULL,      -- JSON：chat messages（不含开头 system）
    output      TEXT NOT NULL,      -- 本轮 assistant 正文（拼进下一轮前缀）
    created_at  INTEGER NOT NULL    -- 写入时刻（epoch 秒，TTL 与淘汰排序用）
);

-- 淘汰按 (Key, 写入时刻) 从旧到新删：没有它会每次写入全表扫。
CREATE INDEX IF NOT EXISTS idx_response_sessions_key
    ON response_sessions(api_key_id, created_at);
