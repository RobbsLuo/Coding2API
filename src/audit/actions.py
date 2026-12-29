"""审计动作枚举。

用常量而不是裸字符串：这些值会进 DB 并作为前端筛选条件，写错一个字母
就会出现「查不到刚才那条记录」的静默故障。
"""

from __future__ import annotations

ACTION_LOGIN_SUCCESS = "login.success"
ACTION_LOGIN_FAILURE = "login.failure"
ACTION_USER_CREATE = "user.create"
ACTION_USER_ACTIVATE = "user.activate"
ACTION_USER_ROLE_CHANGE = "user.role_change"
ACTION_USER_DISABLE = "user.disable"
ACTION_USER_ENABLE = "user.enable"
ACTION_USER_PASSWORD_CHANGE = "user.password_change"
ACTION_USER_PASSWORD_RESET = "user.password_reset"
ACTION_USER_DELETE = "user.delete"
ACTION_USER_POLICY = "user.policy"
ACTION_CREDENTIAL_IMPORT = "credential.import"
ACTION_CREDENTIAL_DELETE = "credential.delete"
ACTION_CREDENTIAL_TOGGLE = "credential.toggle"
ACTION_CREDENTIAL_PIN = "credential.pin"
ACTION_CREDENTIAL_REVIVE = "credential.revive"
ACTION_CREDENTIAL_SWITCH_ACCOUNT = "credential.switch_account"
ACTION_CREDENTIAL_LIMITS = "credential.limits"
ACTION_CREDENTIAL_TAGS = "credential.tags"
ACTION_CREDENTIAL_NICKNAME = "credential.nickname"
ACTION_CREDENTIAL_EXPORT = "credential.export"
ACTION_CREDENTIAL_WEB_COOKIE = "credential.web_cookie"
ACTION_CREDENTIAL_LOGIN_SECRET = "credential.login_secret"
# 凭证级出站指纹清洗开关（三态，仅 CodeBuddy / 国际站）：改的是出站正文
# 是否被改写，排查 11128 内容风控时是逐号灰度的关键动作，必须留痕。
ACTION_CREDENTIAL_SANITIZE = "credential.sanitize"
ACTION_CREDENTIAL_WEIGHT = "credential.weight"
# 单凭证自动处置（REQ-67）：连续 48h 只有受限且 ≥10 次时自动冷却 12h + 降权。
# 动作单列便于审计页按「自动暂停」筛出全部处置记录（执行人 system:task:alerting）。
ACTION_CREDENTIAL_AUTO_SUSPEND = "credential.auto_suspend"
# 人工签到前重置当日自动尝试计数（COD-190）：只对当前进程生效，落审计才能
# 事后分清「是不是另一个 worker 的计数没被清到」。
ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS = "credential.reset_checkin_attempts"
# 批量签到的汇总流水（COD-228）：以前复用上面那条 action 落 target=None 的
# 汇总，审计页把「批量签到了 50 个号」显示成「重置签到尝试计数」，还会给
# codebuddy / TRAE 这类没有重置钩子的渠道凭空造出重置语义（违背 COD-205
# 「没重置就不该说重置」）。汇总与逐条重置因此拆成两个动作。
ACTION_CREDENTIAL_BATCH_CHECKIN = "credential.batch_checkin"
# 启动后的一次性 token 列回填：以前发生在读路径上（无审计），移到后台任务后
# 必须留痕，否则「派生列谁改的」无从追溯。每次执行最多一条汇总记录。
ACTION_CREDENTIAL_TOKEN_BACKFILL = "credential.token_backfill"
ACTION_API_KEY_QUOTA = "api_key.quota"
ACTION_API_KEY_CREATE = "api_key.create"
# 编辑策略（名称 / 渠道绑定 / 两个白名单 / 到期时间）：改白名单不再「删键重建」，
# 因此必须单独留痕——重建会换明文并让旧 Key 立即失效，两者的追责语义不同。
ACTION_API_KEY_UPDATE = "api_key.update"
ACTION_API_KEY_DELETE = "api_key.delete"
ACTION_DATA_EXPORT = "data.export"
# 服务端日志导出：日志已脱敏，但仍是运维视角的全量视图（路由、上游错误、
# 请求 ID），整份拉走比翻页浏览的暴露面大，单独留痕（含筛选参数与行数）。
ACTION_LOGS_EXPORT = "logs.export"
# v45 老库升级后 usage_hourly_dim 的一次性回填（启动自动一次 / 管理台显式重算）：
# 它决定「按凭证统计 / 按 Key 账单」的历史可见性，属于数据修复，必须留痕。
ACTION_STATS_HOURLY_BACKFILL = "stats.hourly_backfill"
ACTION_ALERT_RESOLVE = "alert.resolve"
ACTION_MODEL_PROBE = "model.probe"
ACTION_MODEL_PROBE_MANUAL = "model.probe_manual"
# 按账号单测一个模型（`POST /api/models/availability/probe`）：真出网、消耗该号额度，
# 与模型级探活（`model.probe`）分开留痕——后者不动凭证，前者专门回答「这个号在这个
# 模型上到底通不通」。
ACTION_MODEL_PROBE_ACCOUNT = "model.probe_account"
ACTION_SETTINGS_UPDATE = "settings.update"
ACTION_BACKUP_CREATE = "backup.create"
ACTION_BACKUP_DOWNLOAD = "backup.download"
ACTION_BACKUP_DELETE = "backup.delete"
ACTION_BACKUP_RESTORE = "backup.restore"
ACTION_ACCESS_FREEZE_UNFREEZE = "access_freeze.unfreeze"
# 三个一次性运维脚本的 `--apply`：它们真删失败明细 / 孤儿汇总，删除后「失败面板
# 为什么变好、成功率为什么变过」只能翻 shell 历史——所以与解冻 / 复活凭证同口径
# 落一条审计（脚本无登录用户，actor 记 `system:script:<脚本名>`）。
ACTION_STATS_PURGE_FAILURE = "stats.purge_failure"
ACTION_STATS_CLEANUP_INVALID = "stats.cleanup_invalid"
ACTION_STATS_CLEANUP_ORPHAN_DIM = "stats.cleanup_orphan_dim"
# 第四个清理脚本：它删的是 `credential_model_cooldowns` 的 blocked 行（不是明细），
# 动作单列才能按「负缓存被清过」精确过滤，不必和删明细的那三个混在一起。
ACTION_STATS_CLEANUP_STALE_BLOCKED = "stats.cleanup_stale_blocked"

ACTIONS: tuple[str, ...] = (
    ACTION_LOGIN_SUCCESS, ACTION_LOGIN_FAILURE,
    ACTION_USER_CREATE, ACTION_USER_ACTIVATE, ACTION_USER_ROLE_CHANGE,
    ACTION_USER_DISABLE, ACTION_USER_ENABLE,
    ACTION_USER_PASSWORD_CHANGE, ACTION_USER_PASSWORD_RESET, ACTION_USER_DELETE,
    ACTION_CREDENTIAL_IMPORT, ACTION_CREDENTIAL_DELETE, ACTION_CREDENTIAL_TOGGLE,
    ACTION_CREDENTIAL_PIN, ACTION_CREDENTIAL_REVIVE, ACTION_CREDENTIAL_SWITCH_ACCOUNT,
    ACTION_CREDENTIAL_LIMITS, ACTION_CREDENTIAL_TAGS, ACTION_CREDENTIAL_NICKNAME,
    ACTION_CREDENTIAL_EXPORT,
    ACTION_CREDENTIAL_WEB_COOKIE,
    ACTION_CREDENTIAL_LOGIN_SECRET,
    ACTION_CREDENTIAL_SANITIZE,
    ACTION_CREDENTIAL_WEIGHT,
    ACTION_CREDENTIAL_AUTO_SUSPEND,
    ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS,
    ACTION_CREDENTIAL_BATCH_CHECKIN,
    ACTION_CREDENTIAL_TOKEN_BACKFILL,
    ACTION_USER_POLICY,
    ACTION_API_KEY_QUOTA,
    ACTION_API_KEY_CREATE, ACTION_API_KEY_UPDATE, ACTION_API_KEY_DELETE,
    ACTION_DATA_EXPORT,
    ACTION_LOGS_EXPORT,
    ACTION_STATS_HOURLY_BACKFILL,
    ACTION_ALERT_RESOLVE,
    ACTION_MODEL_PROBE, ACTION_MODEL_PROBE_MANUAL, ACTION_MODEL_PROBE_ACCOUNT,
    ACTION_SETTINGS_UPDATE,
    ACTION_BACKUP_CREATE, ACTION_BACKUP_DOWNLOAD,
    ACTION_BACKUP_DELETE, ACTION_BACKUP_RESTORE,
    ACTION_ACCESS_FREEZE_UNFREEZE,
    ACTION_STATS_PURGE_FAILURE,
    ACTION_STATS_CLEANUP_INVALID,
    ACTION_STATS_CLEANUP_ORPHAN_DIM,
    ACTION_STATS_CLEANUP_STALE_BLOCKED,
)

# 界面上的中文标签（审计页筛选下拉用）
ACTION_LABELS: dict[str, str] = {
    ACTION_LOGIN_SUCCESS: "登录成功",
    ACTION_LOGIN_FAILURE: "登录失败",
    ACTION_USER_CREATE: "新建用户",
    ACTION_USER_ACTIVATE: "激活账号",
    ACTION_USER_ROLE_CHANGE: "变更角色",
    ACTION_USER_DISABLE: "禁用用户",
    ACTION_USER_ENABLE: "启用用户",
    ACTION_USER_POLICY: "设置用户策略",
    ACTION_USER_PASSWORD_CHANGE: "修改密码",
    ACTION_USER_PASSWORD_RESET: "重置密码",
    ACTION_USER_DELETE: "硬删用户",
    ACTION_CREDENTIAL_IMPORT: "导入凭证",
    ACTION_CREDENTIAL_DELETE: "删除凭证",
    ACTION_CREDENTIAL_TOGGLE: "启停凭证",
    ACTION_CREDENTIAL_PIN: "指定凭证",
    ACTION_CREDENTIAL_REVIVE: "复活凭证",
    ACTION_CREDENTIAL_SWITCH_ACCOUNT: "切换账号",
    ACTION_CREDENTIAL_LIMITS: "设置限额",
    ACTION_CREDENTIAL_TAGS: "设置标签",
    ACTION_CREDENTIAL_NICKNAME: "设置备注名称",
    ACTION_CREDENTIAL_EXPORT: "导出凭证",
    ACTION_CREDENTIAL_WEB_COOKIE: "设置网页 Cookie",
    ACTION_CREDENTIAL_LOGIN_SECRET: "设置账号密码",
    ACTION_CREDENTIAL_SANITIZE: "设置指纹清洗",
    ACTION_CREDENTIAL_WEIGHT: "设置调度权重",
    ACTION_CREDENTIAL_AUTO_SUSPEND: "自动暂停受限凭证",
    ACTION_CREDENTIAL_RESET_CHECKIN_ATTEMPTS: "重置签到尝试计数",
    ACTION_CREDENTIAL_BATCH_CHECKIN: "批量签到",
    ACTION_CREDENTIAL_TOKEN_BACKFILL: "回填 token 时间",
    ACTION_API_KEY_QUOTA: "设置 Key 配额",
    ACTION_API_KEY_CREATE: "创建 API Key",
    ACTION_API_KEY_UPDATE: "编辑 API Key",
    ACTION_API_KEY_DELETE: "删除 API Key",
    ACTION_DATA_EXPORT: "导出数据",
    ACTION_LOGS_EXPORT: "导出日志",
    ACTION_STATS_HOURLY_BACKFILL: "重算小时汇总",
    ACTION_ALERT_RESOLVE: "标记告警恢复",
    ACTION_MODEL_PROBE: "探活模型",
    ACTION_MODEL_PROBE_MANUAL: "接管模型探活",
    ACTION_MODEL_PROBE_ACCOUNT: "单测账号模型",
    ACTION_SETTINGS_UPDATE: "修改运行时配置",
    ACTION_ACCESS_FREEZE_UNFREEZE: "解冻访问",
    ACTION_STATS_PURGE_FAILURE: "删除失败明细",
    ACTION_STATS_CLEANUP_INVALID: "清理白打明细",
    ACTION_STATS_CLEANUP_ORPHAN_DIM: "清理孤儿失败汇总",
    ACTION_STATS_CLEANUP_STALE_BLOCKED: "清理噪声负缓存",
}
