"""启动时执行 schema.sql（幂等）+ 已有库的增量列/表迁移。

schema.sql 只含 CREATE TABLE IF NOT EXISTS，已存在的表不会被改动：
- 新增列 → `_MIGRATION_COLUMNS`（ALTER TABLE ADD COLUMN，列已存在时忽略）
- 删除表 → `_MIGRATION_DROPS`（DROP TABLE IF EXISTS；schema.sql 里删定义
  不会作用于老库，遗留表必须在这里显式删，否则 schema.sql 与实际库不一致）
- 删除列 → `_MIGRATION_COLUMN_DROPS`（ALTER TABLE DROP COLUMN，列不存在时忽略）
- 删除索引 → `_MIGRATION_INDEX_DROPS`（DROP INDEX IF EXISTS，索引不存在时忽略；
  `CREATE INDEX IF NOT EXISTS` 只建不删，冗余索引必须在这里显式清）

schema 版本记在 SQLite 的 `PRAGMA user_version` 里，便于运维判断
"这个库是哪一代"；旧库（user_version=0）在升级时只补列/删表不丢数据。
"""

from __future__ import annotations

from importlib import resources

SCHEMA_NAME = "schema.sql"

# 当前 schema 版本。新增列/表、删表时 +1，并在下方对应元组里补增量。
# 10：新增 runtime_settings 表（运行时配置热更新）。新增表只需进
# schema.sql（CREATE TABLE IF NOT EXISTS 对老库同样生效），无需迁移动作。
# 11：credentials 新增 token_expires_at / token_issued_at（token 到期展示与预警）。
# 12：新增 credit_events 表（积分变动流水）。新增表只需进
# schema.sql（CREATE TABLE IF NOT EXISTS 对老库同样生效），无需迁移动作。
# 13：api_keys 新增 provider_binding / allowed_ips（多 Key 出口：渠道绑定与
# 来源 IP 白名单）；两者默认 ''，老库补列后行为不变。
# 14：新增 users / audit_events 表（账号管理体系）。新增表只需进
# schema.sql（CREATE TABLE IF NOT EXISTS 对老库同样生效），无需迁移动作。
# 15：usage_events 新增 credit_estimated（credit 是否本服务推算）；usage_hourly
# 新增 credit_estimated_known（其中推算值条数），老库补 0=全部非推算。
# 16：api_keys 新增 allowed_models / expires_at（Key 细粒度策略：模型白名单与
# 到期时间）；默认 '' / NULL，老库补列后行为不变（不限制、不过期）。
# 17：新增 alert_events 表（运维告警：四类规则命中即落一行，供管理台「站内告警
# 记录」回看）。新增表只需进 schema.sql（CREATE TABLE IF NOT EXISTS
# 对老库同样生效），无需迁移动作。
# 18：usage_events 新增 cost_usd / cost_cny，usage_hourly 新增 cost_usd_sum /
# cost_cny_sum / cost_known（成本估算：OpenRouter 刊例价 × 当时汇率，写入时定值）。
# 老库补列后历史行成本为 NULL（显示 —），不随汇率/价表变化重算。
# 19：usage_events 新增 request_id（请求 ID：响应头 X-Request-ID 同值，用于把
# 用户报的请求与明细/上游日志对齐）。老库补列后历史行为 NULL。
# 20：新增 credential_limits 表（凭证级限额护栏：保留积分 / 每日 token /
# 每日 credit / 按模型 token）。新增表只需进 schema.sql（CREATE TABLE IF NOT
# EXISTS 对老库同样生效），无需迁移动作；缺行 = 不受限，老库行为不变。
# 21：alert_events 新增 resolved_at（告警迟滞状态机确认恢复后写入；老库补列
# 后历史行为 NULL，不影响既有记录展示与静默去重）。
# 22：credentials 新增 tags（逗号分隔的运维标签，仅用于列表展示与筛选，
# 不参与调度/鉴权）。默认 ''，老库补列后全部凭证「无标签」，行为不变。
# 23：credentials 新增 quota_credits_remaining / quota_credits_total（CodeArts
# 第二本账：积分＝内置模型计费单位，与每日 token 池并行）。老库补列后为 NULL
# ＝「无积分账」，展示层隐藏该行，health / 选号行为不变。第 29 版已删除
# （福利链路下线，积分账成为唯一额度来源）。
# 24：credit_events 新增 ledger（区分两本账：pool＝每日 token 池 / credits＝
# 积分账）。老库补列后默认 'pool'——历史流水全部由主账（每日池）的 diff 产生，
# 归入 pool 即为事实，不需要回填；积分账流水从补列后的下一轮探测开始记。
# 25：credentials 新增 quota_credits_expiry_ladder（积分账到期阶梯，仅 CodeArts，
# 供管理台按账本展示到期积分：福利组＝每日池 / 内置组＝积分账）。老库补列后为
# NULL ＝「无积分到期信息」，展示层按「无到期积分」处理，health / 选号不受影响
# （选号读的是两本账合并的 quota_expiry_ladder，不读这一列）。第 29 版已删除。
# 26：usage_events 新增 api_key_id（发起请求的 API Key id，供按 Key 计量与
# 自助用量）。老库补列后历史行为 NULL ＝「未归属到具体 Key」，读路径按未归属
# 处理，与补列前行为一致；索引 idx_usage_key 在补列之后建（见 _MIGRATION_INDEXES）。
# 27：api_keys 新增 quota（Key 级配额 JSON 文本：当日请求/当日 token/当日成本/
# RPM/TPM/并发，''=不限制）。老库补列后为 '' ＝「所有 Key 不受配额约束」，
# 出口行为与补列前完全一致。
# 28：新增 model_probes 表（主动探活结论 + 人工接管标记）。新增表只需进
# schema.sql（CREATE TABLE IF NOT EXISTS 对老库同样生效），无需迁移动作；
# 老库升级后表为空 ＝「从未探活」，管理台显示「—」，行为与补表前一致。
# 29：移除福利链路（每日千万 token 免费池已下线）：credentials 删三列积分账
# （`quota_credits_remaining` / `quota_credits_total` / `quota_credits_expiry_ladder`）。
# 积分账成为 CodeArts 唯一的额度来源，直接落在通用列（`quota_remaining` 等）上，
# 故这三列不再有读者；见 `_MIGRATION_COLUMN_DROPS`。
# 30：users 新增 allowed_models / quota（用户级策略：约束管理台 Playground 的
# 会话直连，补上「viewer 用 Cookie 直调任意模型」绕过 Key 白名单与配额的口子）。
# 两列默认 '' = 不限制，老库补列后 Playground 行为与补列前完全一致。
# 31：新增 checkin_events 表（每日签到的逐次审计日志：时间/结果/领取积分/上游
# 业务码/文案/触发方式）。新增表只需进 schema.sql（CREATE TABLE IF NOT EXISTS
# 对老库同样生效），无需迁移动作；老库升级后表为空 =「升级前无签到日志」，
# 不影响签到本身（去重仍是 CheckinTask 当日作用域集合）。与已删除的 `checkins`
# 去重表无关（`_MIGRATION_DROPS` 里的那张）。
# 32：credentials 新增 cooling_kind（冷却来源 ErrKind）。老库补 NULL = 来源未知，
# `revive` 按补列前行为清除冷却；新写入的冷却带上来源，`revive` 保留
# 「上游点名恢复时刻」的那些（soft/credit/plan/restricted），避免人工恢复后
# 立刻再撞一次上游 429（实测 2026-11-03 12:22–12:23 三次 revive + 三次 429）。
# 33：credentials 新增 web_cookie_state（网页 Cookie 状态：NULL/ok/expired）。
# 只在管理台提示「网页会话已失效，重贴 Cookie」，不参与调度；老库补 NULL =
# 未知（下次探测写入）。额度本身仍以 statistics 汇总口径为准。
# 34：credentials 新增 routing_weight（调度权重）。NULL/0 = 默认，正数越大越先
# 被选中，用于管理员的显式偏好（灰度、保留备用号）。老库补 NULL 后选号顺序与
# 补列前完全一致（所有比较键相等时仍按原链 cid 排序）。
# 35：credentials 新增 login_secret（账号密码是否已保存：NULL=未配置，1=已保存）。
# 只记「有没有」——账号密码本体在 data_enc 里（导出剔除），列表页据此显示
# 「已保存」而不必为每一行解密。老库补 NULL =「未配置」，与补列前一致
# （补列前按需登录只能靠导入时带 phone/password，无 UI 入口可显示）。
# 36：新增 log_events（日志环形表，持久化最近 N 行）。老库由 schema.sql 的
# CREATE TABLE IF NOT EXISTS 建表，无补列需求；`seq` 用 AUTOINCREMENT 保证
# 跨重启单调，前端仍按它排序/去重。
# 37：新增 credential_events 表（凭证可用性时间线：冷却开始/结束、硬禁用、
# 人工恢复、启停的逐次审计）。新增表只需进 schema.sql（CREATE TABLE IF NOT
# EXISTS 对老库同样生效），无需迁移动作；老库升级后表为空 =「升级前没有
# 时间线」，管理台按「还没有记录」展示，调度/选号行为完全不变。
# 38：新增 access_freezes 表（内容拒绝的发起者归因与冻结）。新增表只需进
# schema.sql（CREATE TABLE IF NOT EXISTS 对老库同样生效），无需迁移动作；
# 老库升级后表为空 =「升级前没有拒绝记录」，调度/选号行为完全不变。
# 39：credentials 新增 updated_at / allowed_models（编辑并发 + 模型白名单）。
# - `updated_at`：管理面编辑版本号（补 0 =「从未编辑」）。编辑端点用
#   `expected_updated_at` 做乐观并发，不一致回 409 + 当前快照；老库补 0 后
#   首次编辑照常成功（不传版本 = 兼容口子）。
# - `allowed_models`：账号级模型白名单（fnmatch glob，''=不限制，与 api_keys
#   同语法）。请求模型不匹配时该凭证不参与**选号**（不硬禁用、不写冷却），
#   后台任务（签到/刷新/探活）看不到这层过滤，故老库补 '' 后行为完全不变。
# 40：usage_hourly 新增 cached_input_tokens（缓存命中率分母：只累加上报过
# cached_tokens 的明细的 input_tokens）。NULL 语义：`usage_events.cached_tokens`
# 为 NULL = 上游未上报（TRAE 2026-10-24 起），0 = 真实未命中；未上报的输入量
# 不进分母，避免把全站命中率稀释。**迁移不做回填**：老库补 0，查询侧对
# 「cached_input_tokens=0 且 cached_known>0」的历史小时回退用 input_tokens 兜底
# （旧口径就是 input_tokens 作分母）；下次 rollup 会按明细精确重算。
# 41：credentials 新增 blocked_models（账号级模型黑名单，fnmatch glob，''=不
# 限制）。与 allowed_models 取交集、黑名单优先：某号被某模型封了（11102 负缓存 /
# 6004 模型限流）时只摘掉那一个模型，不必整号停用。老库补 '' 后行为完全不变。
# 42：credentials 新增 refreshable（不可续期标记）。NULL = 未知/可续期，1 =
# 该渠道这类凭证天生没有 refresh 能力（手工 bearer token / Cookie 会话），
# 到期只能重新粘贴。**老库补 NULL 而非 0**：0 会被读成「确认可续期」，而
# 升级前的行并没有这个判定，NULL 才等于「未判定、不展示」。
# 43：usage_events 新增 cache_hit，usage_hourly 新增 cache_hits（精确响应缓存）。
# 老库补 0 = 「升级前无命中」，命中率读路径按 0 处理，出口行为与补列前一致
# （缓存默认关闭，见 runtime_settings 的 response_cache_enabled）。
# 44：删除冗余索引 `idx_usage_request (request_id)`。它已被
# `idx_usage_request_rescue (request_id, username, ok)` 完全覆盖（前缀相同，
# 点查 request_id 时 SQLite 直接用后者），保留只是白占约 12MB/30 万行——
# `usage_events` 是明细表里最大的一张，索引字节比表本身还多。老库在
# `_MIGRATION_INDEX_DROPS` 里 DROP，新库本就不建。
# 45：新增 `usage_hourly_dim`（全维度小时汇总：多带 credential_id / api_key_id /
# error_type）。新增表只需进 schema.sql（CREATE TABLE IF NOT EXISTS 对老库
# 同样生效），无需迁移动作（迁移里不做大事务，避免长事务锁库）。老库升级后表
# 为空的历史回填**不在这里**：启动时由 `stats.rollup.HourlyDimBackfill` 判定
# 「表空 + 明细有行」后自动跑一次全量 rollup（后台、幂等，见 `main.lifespan`），
# 管理台「用量统计」页另有显式「历史重算」入口；只回填仍在保留期内的明细。
# 这张表让「按凭证统计 /
# 按 Key 账单与配额 / 失败归因」不再依赖明细保留期，是后续缩短明细保留期的
# 前置条件。
# 46：log_events 新增 provider / credential_id（日志归因：多账号池下「这条错误
# 是哪个渠道 / 哪个凭证」是最高频的排障问题）。两列由日志写入封装处从请求上下文
# 自动带出，老库补列后历史行为 NULL ＝「未标注」，NULL 不匹配任何筛选条件；
# 索引在补列之后建（见 `_MIGRATION_INDEXES`）。
# 47：新增 response_sessions 表（Responses `previous_response_id` 会话前缀
# 缓存）。新增表只需进 schema.sql（CREATE TABLE IF NOT EXISTS 对老库同样
# 生效），无需迁移动作；老库升级后该特性从空缓存开始，未命中仍是 400。
# 48：access_freezes 补 (provider, frozen_at) 索引，供清理脚本的白打兜底按
# 「渠道 + 时间窗」点查（旧索引最左列是 subject，吃不到）。只加索引，不改语义。
# 49：usage_events / usage_hourly / usage_hourly_dim 新增 cache_creation_tokens
# （Anthropic 口径的缓存写入 token，成本按 cache_write 单价单独估算）。老库补
# 列后历史行为 NULL / 0 =「未采集」，不回溯重算（历史成本数值保持不变）。
# 50：api_keys 新增 model_aliases（Key 级模型别名，与全局 `MODEL_ALIASES` 同语法）。
# 老库补 '' = 「未配置」：解析只剩全局别名一层，请求行为与补列前逐字节一致。
# 51：credentials 新增 sanitize_markers（凭证级出站指纹清洗开关，三态：
# NULL=跟随全局 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`，1=显式开，0=显式关）。
# 派生列由写入口按凭证 JSON 同步，列表页免解密；老库补 NULL = 存量凭证全部
# 跟随全局，出站行为与补列前一致。
# 52：checkin_events 新增 manual_required（1=按设计需网页端手动领取，非失败）。
# 老库补 0 = 历史行仍按原口径参与连续失败统计（只有升级后的新记录才标）。
# 53：新增 provider_settings 表（渠道作用域配置覆盖：provider 覆盖 > 全局
# runtime_settings 覆盖 > env）。新增表只需进 schema.sql（CREATE TABLE IF NOT
# EXISTS 对老库同样生效），无需迁移动作；老库升级后表为空 = 无渠道覆盖，全部
# 回落全局/env，行为与补表前一致。当前仅小浣熊 3 项（聊天节流 / 并发上限 /
# 按需登录），其余 key 仍为全局项。
# 54：usage_events 新增 input_tokens_estimate（发出请求时的输入 token 估算，与
# 上游真实 input_tokens 的比值用于按 (渠道, 模型) 校准上下文压缩预算，见
# db/token_calibration.py）。老库补 NULL = 历史行未采集，校准只用升级后的样本，
# 样本不足回退系数 1.0，不改变既有压缩行为。
# 55（COD-335）：usage_events 新增 tool_type / tool_calls / tool_results；
# usage_hourly 与 usage_hourly_dim 新增 tool_calls / tool_ok_count（老库补 0）。
SCHEMA_VERSION = 55

# (表, 列定义)：历史库升级时逐条补列
_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("usage_events",
     "cached_tokens INTEGER"),  # 输入中命中缓存的 token（上游可选，NULL=未上报）
    ("usage_hourly",
     "ttfb_sum INTEGER NOT NULL DEFAULT 0"),  # 首字延迟聚合（图表维度，老库补 0）
    ("credentials",
     "quota_expiry_ladder TEXT"),  # 到期阶梯 JSON：选号按窗口内到期积分排序
    # 总览改为读小时汇总后，这两项也必须能在小时表里聚合（老库历史行补 0，
    # 历史小时的数值无法回填：明细已不在，只能接受旧时段显示 0）
    ("usage_hourly", "reasoning_tokens INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly", "cached_tokens INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly", "cached_known INTEGER NOT NULL DEFAULT 0"),
    # 缓存命中率分母（只含上报过 cached_tokens 的明细输入量）。老库补 0 =
    # 「未采集」，查询侧对 cached_known>0 的行回退用 input_tokens（见 query.py）；
    # 不回填历史数据，下次 rollup 自然按明细重算。
    ("usage_hourly", "cached_input_tokens INTEGER NOT NULL DEFAULT 0"),
    # 缓存写入 token（Anthropic 口径）：明细可空（NULL=上游未上报），小时汇总
    # 补 0 参与累加。不回填历史，下次 rollup 按明细自然重算。
    ("usage_events", "cache_creation_tokens INTEGER"),
    ("usage_hourly", "cache_creation_tokens INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly_dim", "cache_creation_tokens INTEGER NOT NULL DEFAULT 0"),
    # 成长中心最近一次运行结果（列表页直接显示，不必再查 events 表）
    ("credentials", "growth_last_run_at INTEGER"),
    ("credentials", "growth_last_result TEXT"),
    # 额度包明细（展示用，含包名）：与选号指标 quota_expiry_ladder 分开，
    # 避免为管理台展示改动调度排序行为
    ("credentials", "quota_packages TEXT"),
    ("credentials", "web_cookie_state TEXT"),  # 网页明细源状态：NULL/ok/expired
    # 调度权重：NULL/0 = 默认；正数越大越优先（管理员显式偏好，见 Scheduler.select）
    ("credentials", "routing_weight INTEGER"),
    # 账号密码状态：NULL=未配置，1=已保存（仅小浣熊按需登录用，见 tasks/checkin）
    ("credentials", "login_secret INTEGER"),
    # 指纹清洗开关（三态）：NULL=跟随全局，1=显式开，0=显式关；老库补 NULL
    ("credentials", "sanitize_markers INTEGER"),
    # access token 签发/到期时间：上游显式 expires_at 缺失时回落
    # JWT 的 iat/exp；NULL=老库未回填（列表读到按需派生），0=确实未知
    ("credentials", "token_expires_at INTEGER"),
    ("credentials", "token_issued_at INTEGER"),
    # 多 Key 出口：空串 = 不限制，老库补列后与补列前行为一致
    ("api_keys", "provider_binding TEXT NOT NULL DEFAULT ''"),
    ("api_keys", "allowed_ips TEXT NOT NULL DEFAULT ''"),
    # 积分推算（TRAE 上游不给单请求积分）：老库补 0=历史行全按非推算处理
    ("usage_events", "credit_estimated INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly", "credit_estimated_known INTEGER NOT NULL DEFAULT 0"),
    # Key 细粒度策略：模型白名单（''=不限制）/ 到期时间（NULL=不过期），
    # 老库补列后与补列前行为一致
    ("api_keys", "allowed_models TEXT NOT NULL DEFAULT ''"),
    ("api_keys", "expires_at INTEGER"),
    # Key 级模型别名（''=未配置）：老库补 '' 后只剩全局别名一层，行为不变。
    ("api_keys", "model_aliases TEXT NOT NULL DEFAULT ''"),
    # 成本估算（OpenRouter 刊例价 × 当时汇率）：老库补列后历史成本为 NULL。
    # usage_hourly 的 cost_known=0 表示该小时没有可定价明细，聚合值不可信。
    ("usage_events", "cost_usd REAL"),
    ("usage_events", "cost_cny REAL"),
    ("usage_hourly", "cost_usd_sum REAL"),
    ("usage_hourly", "cost_cny_sum REAL"),
    ("usage_hourly", "cost_known INTEGER NOT NULL DEFAULT 0"),
    # 请求 ID（响应头 X-Request-ID 同值）：老库补列后历史行为 NULL。
    ("usage_events", "request_id TEXT"),
    # 告警恢复时刻（迟滞状态机确认恢复后写入）：老库补列后历史行为 NULL
    # （全部视为「仍在告警中」/未恢复，不影响既有记录展示）。
    ("alert_events", "resolved_at INTEGER"),
    # 运维标签（仅列表展示与筛选，不参与调度）：老库补 '' 后全部凭证无标签，
    # 筛选界面默认「全部标签」下行为与补列前一致。
    ("credentials", "tags TEXT NOT NULL DEFAULT ''"),
    # 变动流水按账本分流：老库补 'pool'——历史行全部由主账（每日池）diff 产生，
    # 归入 pool 即为事实；CodeArts 今后写 'credits'（见 repo.quota_ledger）。
    ("credit_events", "ledger TEXT NOT NULL DEFAULT 'pool'"),
    # 发起请求的 API Key（按 Key 计量 / 自助用量）：老库补列后历史行为 NULL
    # ＝「未归属到具体 Key」，读路径按未归属处理，与补列前一致。
    ("usage_events", "api_key_id TEXT"),
    # Key 级配额（JSON 文本）：老库补 '' ＝「不限制」，出口行为不变。
    ("api_keys", "quota TEXT NOT NULL DEFAULT ''"),
    # 用户级策略（仅约束 Playground 会话直连）：老库补 '' ＝「不限制」，
    # Playground 行为与补列前一致（原先不校验任何按人策略）。
    ("users", "allowed_models TEXT NOT NULL DEFAULT ''"),
    ("users", "quota TEXT NOT NULL DEFAULT ''"),
    # 冷却来源（ErrKind 值）：老库补列后为 NULL = 未知来源，人工 revive 照旧
    # 清除冷却（与补列前行为一致），不把历史冷却误判成上游点名的那种。
    ("credentials", "cooling_kind TEXT"),
    # 编辑版本号（乐观并发）：老库补 0 =「从未编辑」，首次编辑不传版本照常成功。
    ("credentials", "updated_at INTEGER NOT NULL DEFAULT 0"),
    # 账号级模型白名单（''=不限制）：老库补 '' 后所有凭证参与全部模型的选号，
    # 与补列前完全一致。
    ("credentials", "allowed_models TEXT NOT NULL DEFAULT ''"),
    # 账号级模型黑名单（''=不限制）：老库补 '' 后与补列前完全一致（没有号被摘掉）。
    ("credentials", "blocked_models TEXT NOT NULL DEFAULT ''"),
    # 不可续期标记（NULL=未知/可续期，1=结构性不可续期）：老库补 NULL 而不是 0，
    # 因为升级前的行没有这个判定，NULL 才是「未判定、不展示」。
    ("credentials", "refreshable INTEGER"),
    # 响应缓存命中标记（1=命中，默认 0=未命中/老库）：老库补 0 即「历史上
    # 没有命中」，命中率与统计读路径与补列前一致（缓存默认关闭）。
    ("usage_events", "cache_hit INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly", "cache_hits INTEGER NOT NULL DEFAULT 0"),
    # 日志归因（渠道 / 凭证）：写入时从请求上下文带出，老库补 NULL ＝「未标注」，
    # 历史行不回溯；NULL 不匹配任何筛选条件，与补列前「只能按 request_id 查」
    # 的可用性一致。credential_id 与 credentials.id 同为 TEXT（`cred_<hex>`），
    # 不建外键：凭证删除后日志保留原值。
    ("log_events", "provider TEXT"),
    ("log_events", "credential_id TEXT"),
    # 签到结果「需网页端手动领取」标记：老库补 0 = 历史行仍按普通失败/成功统计，
    # 不回填（升级前无法区分「未配侧车」与真失败）；升级后的新记录才带标记。
    ("checkin_events", "manual_required INTEGER NOT NULL DEFAULT 0"),
    # 输入 token 估算（压缩预算 usage 校准的数据源）：老库补 NULL = 历史行未
    # 采集，不回溯；校准只用升级后的成功明细，样本不足回退 1.0。
    ("usage_events", "input_tokens_estimate REAL"),
    # 托管工具计量（COD-335）：老库补 NULL/0 = 历史行无工具调用，统计口径不变。
    ("usage_events", "tool_type TEXT"),
    ("usage_events", "tool_calls INTEGER NOT NULL DEFAULT 0"),
    ("usage_events", "tool_results INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly", "tool_calls INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly", "tool_ok_count INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly_dim", "tool_calls INTEGER NOT NULL DEFAULT 0"),
    ("usage_hourly_dim", "tool_ok_count INTEGER NOT NULL DEFAULT 0"),
)

# 已废弃的表：schema.sql 里已删定义，但老库里可能还留着，必须显式清理。
# 签到去重改为当日内存态、模型列表改为进程内 TTL 缓存后这两张表零引用。
_MIGRATION_DROPS: tuple[str, ...] = ("checkins", "model_cache")

# (表, 列)：已废弃的列，schema.sql 里已删定义，但老库里可能还留着。
# `ALTER TABLE ADD COLUMN` 只加不删，故必须显式 DROP；列不存在时忽略
# （新库本就没有这些列）。删列要求 SQLite ≥ 3.35（2021，本机 3.54）。
_MIGRATION_COLUMN_DROPS: tuple[tuple[str, str], ...] = (
    # 福利链路下线：积分账成为 CodeArts 唯一的额度来源，直接落在通用列上。
    ("credentials", "quota_credits_remaining"),
    ("credentials", "quota_credits_total"),
    ("credentials", "quota_credits_expiry_ladder"),
)

# (索引名, 表, 列)：**建在补列之后**的索引。
# 为什么不能只放 schema.sql：`CREATE INDEX` 在 `executescript` 阶段执行，而老库
# 此时还没补上新列，会直接 `no such column` 报错（见 idx_alert_unresolved 的
# resolved_at——它本身是第 21 版迁移补的列）。放这里 = 先补列再建索引。
_MIGRATION_INDEXES: tuple[tuple[str, str, str], ...] = (
    # 侧栏角标只数「仍在告警中」（resolved_at IS NULL）：避免每次轮询全表扫。
    ("idx_alert_unresolved", "alert_events", "resolved_at"),
    # 按 Key 计量 / 自助用量只查「某把 Key + 时间窗」，必须走索引不能全表扫；
    # api_key_id 是第 26 版才补的列，索引只能在这里建。
    ("idx_usage_key", "usage_events", "api_key_id, ts"),
    # 失败归因的「换号救回」按 request_id 关联同一请求的成功行（见
    # stats.query.errors）：request_id 是第 19 版补的列，索引只能在这里建。
    # 只建这一个覆盖索引：旧版单独的 (request_id) 索引是它的最左前缀，已被
    # 完全覆盖（第 44 版删除，见 `_MIGRATION_INDEX_DROPS`）。
    # 覆盖「救援判定」的完整关联条件（request_id + username + ok）：只带
    # request_id 时 SQLite 取到候选行后还要回表比对 username 与 ok，热数据下
    # 是 46k 次回表（实测 117ms → 79ms，约 1.5x）。这是**而不是**改写
    # `errors()` 的 SQL：改成先聚合成功集全表物化反而更慢（见该函数 docstring）。
    ("idx_usage_request_rescue", "usage_events", "request_id, username, ok"),
    # 日志按渠道 / 凭证筛选：明细保留 45 天，筛「某渠道最近的报错」不能全表扫。
    ("idx_log_events_provider", "log_events", "provider"),
    ("idx_log_events_credential", "log_events", "credential_id"),
    # 清理脚本的内容拒绝兜底（scripts/cleanup_invalid_stats.py）按
    # 「provider + frozen_at 时间窗」判每组的冻结命中，旧索引最左列是 subject
    # 用不上；冻结行只增不删，无索引会退化成每判一组就全表扫。
    ("idx_access_freezes_provider_frozen_at", "access_freezes", "provider, frozen_at"),
)

# 已废弃的索引：schema.sql / _MIGRATION_INDEXES 里已删定义，但老库里可能还留着。
# `CREATE INDEX IF NOT EXISTS` 只建不删，故必须显式 DROP；索引不存在时忽略
# （新库本就没有）。只放**确定冗余**的索引：每删一个都要能说清「谁替它干活」。
_MIGRATION_INDEX_DROPS: tuple[str, ...] = (
    # (request_id) 是 idx_usage_request_rescue (request_id, username, ok) 的
    # 最左前缀，点查 request_id 时优化器直接用后者（实测删除前后同一查询计划
    # 都走 rescue 覆盖索引，耗时不变）。usage_events 索引占用比表本身还大，
    # 这张 12MB 的索引纯属重复存储。
    "idx_usage_request",
)


def _read_schema() -> str:
    ref = resources.files(__package__).joinpath(SCHEMA_NAME)
    return ref.read_text(encoding="utf-8")


def schema_version(conn) -> int:
    """读取当前库的 schema 版本（新库为 0）。"""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def apply_schema(conn) -> None:
    # 版本回退护栏：本程序只认「本代或更老」的库。老二进制打开新库时若照常执行，
    # 末尾的 `PRAGMA user_version = SCHEMA_VERSION` 会把版本号**写回**旧值——运维
    # 据此判断「库是哪一代」即被误导，且老代码可能不认识新列而写坏数据。宁可启动
    # 失败并让人显式处理（升级程序或换回对应版本的库）。
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema 版本 {current} 高于本程序支持的 {SCHEMA_VERSION}；"
            "请升级程序，或使用与该版本匹配的数据库备份")
    conn.executescript(_read_schema())
    for table, column in _MIGRATION_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
        except conn.OperationalError as error:  # 列已存在
            if "duplicate column name" not in str(error).lower():
                raise
    for table in _MIGRATION_DROPS:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for index in _MIGRATION_INDEX_DROPS:
        conn.execute(f"DROP INDEX IF EXISTS {index}")
    for table, column in _MIGRATION_COLUMN_DROPS:
        try:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        except conn.OperationalError as error:  # 列不存在（新库 / 已删过）
            if "no such column" not in str(error).lower():
                raise
    for name, table, column in _MIGRATION_INDEXES:
        conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table}({column})")
    # PRAGMA 不支持参数绑定，版本号来自本模块常量（非外部输入）
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def backfill_refreshable(conn, cipher) -> None:
    """`refreshable` 维护（幂等，随启动执行）：补漏判 + 纠正历史误标。

    两件事：

    1. **v42 老库回填**：v42 只补列不判定，而派生触发器（`repo._token_facts`）
       只认 `token_expires_at IS NULL`：升级前就已写回 token 两列的行永远不会再
       被派生，「不可续期」标记就此永久丢失。**必须解密才能判定**：有刷新凭据
       （可续期）与结构性不可续期在列上都表现为 NULL，纯 SQL 条件会把可续期的
       OAuth 行全部误标。所以只补派生结果为 1 的行，可续期行保持 NULL。
    2. **纠正历史误标**：`_refreshable_flag` 早期只认 snake_case
       `refresh_token`，TRAE 落库用驼峰 `refreshToken`，导入时被误写成 1
       （issue #291，纯显示问题）。已写成 1 的行不会再被上面的 NULL 分支覆盖，
       这里按当前明文重算：证明可续期（派生 None）才清回 NULL；派生仍是 1 的
       （bearer-only 等真·不可续期）保持不动。只降不升，不会制造假「可续期」。

    两种情况都只写派生列：解不开的密文不写、留待下次启动重试；UPDATE 带
    `data_enc` / `refreshable` 条件，避免覆盖并发刷新刚写回的新值。
    """
    # 延迟导入：repo 依赖较重（调度 / 上游），而本模块被建用户脚本直接引用。
    from .repo import _legacy_token_facts

    rows = conn.execute(
        "SELECT id, data_enc FROM credentials"
        " WHERE token_expires_at > 0 AND refreshable IS NULL").fetchall()
    for credential_id, data_enc in rows:
        facts = _legacy_token_facts(data_enc, cipher)
        if facts is None or facts[2] is None:
            continue
        conn.execute(
            "UPDATE credentials SET refreshable = ?"
            " WHERE id = ? AND refreshable IS NULL", (facts[2], credential_id))
    # 历史误标：已写成 1 但明文其实带刷新凭据 → 清回 NULL（Unknown）。
    mislabeled = conn.execute(
        "SELECT id, data_enc FROM credentials "
        "WHERE refreshable = 1").fetchall()
    for credential_id, data_enc in mislabeled:
        facts = _legacy_token_facts(data_enc, cipher)
        if facts is None or facts[2] is not None:
            continue
        conn.execute(
            "UPDATE credentials SET refreshable = NULL"
            " WHERE id = ? AND refreshable = 1 AND data_enc = ?",
            (credential_id, data_enc))
    conn.commit()
