# Changelog

本项目的所有重要变更都记录在此文件。

格式遵循 [Keep a Changelog 1.1](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。
版本号以 `pyproject.toml` 的 `project.version` 为唯一真源；打 tag 前在同一个 PR 内更新本文件。
每个 GitHub Release 的正文由发布流水线（`.github/workflows/publish.yml`）依据 `.github/release.yml` 的标签分类自动生成，并附当次镜像 tag 与 digest。

## [Unreleased]

## [0.18.3] - 2026-12-31

### Fixed

- TRAE 聊天默认通道切到 `create_agent_task` 并补齐网关准入项：原实现缺 `X-Helios` / `X-Medusa` 请求头且 `available_tool_list` 为空，网关恒回 `403 access_rejected [U002]`，被归类成 `RESTRICTED` 而显示「账号被上游限制」（同批账号在网页端实际正常）。请求头补 `X-Helios` / `X-Medusa`，`available_tool_list` 列全已声明工具并补占位至 16 条；旧 `llm_utils_chat` 自 2026-12-26 起全量 403，`TRAE_CHAT_TRANSPORT` 默认值由 `llm_utils_chat` 改为 `create_agent_task`（`config.py` / `docker-compose.yml` / `.env.example` / README / TECHNICAL / PROPOSAL 同步）。

## [0.18.2] - 2026-12-31

### Fixed

- CodeBuddy / WorkBuddy Code 国内站出站、登录与刷新对齐官方 `@tencent-ai/codebuddy-code@2.191.3` **Linux CLI** 形态（2026-12-25 起上游按客户端头集合与设备校验，旧形态首条 chat 后即被 `401 Session has been revoked` / 刷新 `12153 invalid_grant: refresh token revoked` 整族吊销）：`CLI_VERSION` 默认 `2.190.0 → 2.191.3`，`x-stainless` 7.39.0 / Node v24.21.0 且国内站固定 `x64/Linux`；补 `X-Client-Version/Platform/Product`、`X-Agent-Runtime/Type/Core`、`X-Feature-Module`、`X-Root-Request-ID`、`traceparent` / `b3` / `X-B3-*`；`X-Request-ID == X-Conversation-Message-ID`、`X-Root-Request-ID == X-Conversation-Request-ID`；`X-User-Id` 两站都回退 JWT `sub`。**登录** `auth/state` 生成并随凭据持久化账号级 `device_id`（UUID v4，多账号各自独立），带 `X-Device-Id` / `X-Channel-Device-Id` / `X-Device-Name`，授权链接补 `version=2.191.3`；`auth/token` / `login/account` 用同套 `X-Client-*` 头；**刷新**带 `X-Client-*` + `X-Request-ID` 并原样继承 `device_id`；凭证带 `device_id` 时请求声明 `X-Device-Id` / `X-Channel-Device-Id`；不发送 `X-Device-Token`（官方 Linux CLI 明确豁免）。国际站登录 / 刷新保持历史头集合。`CODEBUDDY_CLI_VERSION` 默认值同步 `2.191.3`（`config.py` / `docker-compose.yml`）。
- CodeBuddy 网关 401 的真实原因（`WWW-Authenticate: error_description="Session has been revoked, please login again"`，响应体是 openresty/APISIX 的 HTML）不再丢失：`UpstreamHTTPError` 新增 `www_authenticate` 字段，新增 `base.www_authenticate_param()` / `base.session_revoked()`；`disabled_reason` 写「会话已被上游撤销（Session has been revoked）…反复重登无效」，管理台不再只显示笼统的 `session dead`；这类 DEAD 跳过额度现场复探（会话族已死，复探只会再撞一次 401）。
- CodeArts 签到测试的活动截止时间改为远期（原 `2026-12-30T16:00:00Z` 跨零点后过期导致 5 条基线用例失败）。

## [0.18.1] - 2026-12-30

### Added

- 新增内置渠道 `kiro`（Kiro，AWS CodeWhisperer 血统，PROPOSAL §8.2 P1 → 已接）：设备码 + PKCE 登录（`poll` 轨，AWS SSO OIDC 注册客户端 → `device_authorization` → `token`）、AWS EventStream 二进制事件流解析（含异常帧）、统一错误分类与冷却、静态模型表；仅接入部署方自有账号，不对外共享 / 转售。凭证登录 / 刷新 / 事件解析 / 错误分类均有测试与脱敏 fixture（`tests/provider/kiro/`）。

### Fixed

- `minimax_code` 签到从 2026-12-30 起全部失败（三个账号每轮都报「签到回执成功但积分未入账」）：上游网关新增 `client` query 门禁，桌面窗口端发 `client=desktop` 才真实入账，TUI / 脚本的 `client=mcode` 只回合成成功回执（`claim_result=1`、积分不进 `credit/details`）。gateway 族（签到 / 积分）改为 `client=desktop`，matrix 族仍保持 `mcode`；与 UA 门禁、账本复核叠加后不再出现「回执成功但积分未到账」。
- 失败明细清理入口 `scripts/purge_failure_stats.py` 新增 `--before T`（本地时间 `YYYY-MM-DD HH:MM:SS`，按 `ts < T` 秒级上界筛选），用于把「某次修复上线前」的历史误分类明细与修复后的正确归因按时间点隔离；`--all` 不接受叠加该条件。配合现有 `--provider` / `--error-type` 可一次性清理 COD-341 上线（2026-12-25 12:57）前的 zen `invalid_request` 历史 344 条，清理后按剩余明细重算小时汇总与失败基线；默认仍只预览，`--apply` 前自动备份并写 `stats.purge_failure` 审计。
- `content_rejected` 明细默认永久保留不随保留期回收。
- `cleanup_orphan_dim` 保留真实模型 `glm-latest` 并补清理测试。
- 小浣熊 `account_restricted` 受限诊断、自动暂停降权并留审计、告警去重；`failure_baseline.py` 补 `network_error` 归因。

### Changed

- 依赖升级：`fastapi` 0.168.3 → 0.168.5；web 组 6 项（`@fontsource-variable/geist` 6.0.0、`@tanstack/react-query` 5.108.10、`lucide-react` 1.96.0、`radix-ui` 1.10.0、`@vitejs/plugin-react` 6.4.0、`vite` 8.4.6）。

## [0.18.0] - 2026-12-25

### Added

- 新增 `GET /codex/models`：Codex 原生模型目录（`{"models":[ModelInfo...]}`，issue #406）。鉴权与 `/v1/models` 同口径（`Authorization: Bearer` 或 `x-api-key`），数据复用 `serve_models`（SWR 刷新 / 缓存合并 / 别名发布 / Key 与用户白名单 / 无凭证渠道不出现），只投影对话条目（跳过 `type=embedding`）。字段按 codex-rs `openai_models.rs` 口径：必填项齐全（含旧版必填的 `base_instructions` / `supports_reasoning_summaries` / `supports_parallel_tool_calls`），`input_modalities` 由 `supports_images` 决定，`context_window` 只在条目有 `context_length` 时写，`supported_reasoning_levels` 取 `reasoning_efforts`（为空时以 `default_effort` 为唯一候选），`off`/`disabled` 归一为 `none`；`?client_version=` 低于 0.138.0 或缺省/脏值时只保留通用档位 `{none,minimal,low,medium,high,xhigh}`。不声明服务端工具。
- `scripts/cleanup_stale_blocked.py` 预览/执行时额外列出「仍在生效、非 `blocked` 的模型冷却」（额度探测 / 限流类，按设计不清理，删除会让调度器重撞同一批失败），方便运维判断 cooldown 是否反复触发、人工确认对应凭证的额度探测失败原因（COD-343）；删除范围、四态结论与退出码不变。

### Changed

- Anthropic 出口语义补齐（COD 口径见 `docs/oss-feature-migration-scan-2026-12-06.md` 机会 3）：`tool_result.is_error=true` 在回灌文本前加 `[tool error] ` 标记（空结果写 `[tool error] (empty)`；数组形态落在首个 text 块前，首块非 text 时在最前插入独立 text 块），非错误结果不变；`finish_reason=content_filter` 的 `stop_reason` 由 `end_turn` 改为 `refusal`（上游直接给 `refusal` 也映射为 `refusal`）；`/v1/messages` 支持请求体顶层 `effort`（归一化去空白+小写；空串忽略、非字符串 400），优先级 `output_config.effort` > 顶层 `effort` > `thinking` 映射。`top_k` 仍丢弃。
- Responses 出口兼容补齐（同上机会 3）：`message` 输出项带 `phase`（本轮有工具调用为 `commentary`，否则 `final_answer`；流式 `output_item.added` 保持旧形状，`output_item.done` 与最终快照定稿）；同响应内输出项 ID 追加 `_<output_index>` 保唯一；流式/非流式 `call_id` 为空串或 null 时回落唯一 `call_<...>_<index>`；流式在 `response.created` 后补发一次 `response.in_progress`；usage 明细不再把未观测伪装成 0——`cached_tokens` / `reasoning_tokens` 缺失或 null 时省略对应 key，`cache_creation_tokens` 非 0 时写入 `input_tokens_details.cache_creation_tokens`，`completion_to_response` 同步支持顶层别名 `cached_tokens` / `cache_read_input_tokens` / `prompt_cache_hit_tokens` 与 `cache_creation_input_tokens` / `cache_creation_tokens`（details 优先）。
- CodeBuddy `11153 must end with a user message` 同号抢救（参考 `misakano7545/workbuddy2api-panel` 12-19）：HTTP 400 或流内错误信封命中业务码 11153（`business_codes` 精确匹配）或文案时，若历史以「tool 结果后直接跟 user」结尾，在二者之间插入空 assistant 后**同号重试一次**（不冷却、不换号、不占轮转预算）并记住该模型（进程级，后续同模型出站前直修）；形态不符或修过仍拒则按 `INVALID`（HTTP 400、跳过该上游）收尾，不再轮完整池后 503。`_usage` 补缓存命中别名 `prompt_cache_hit_tokens` / `cache_read_input_tokens` / `cached_tokens`。CodeBuddy 动态模型拉取失败时沿用上次成功快照（有快照就不覆盖服务层缓存为静态表），仍申报降级原因。
- CodeArts 12 月上游对齐（参考 `niyouqianma/workbuddy2api-hub` 6244944b）：CloudWAF 拦截（同时含 `InferHub.MaaS.003002002.502` 与 `cloudwaf` / `访问被拦截`，HTTP 403/502 或流内）判 `UPSTREAM_SERVER`（零冷却、仅换号），不再被 403 判 `DEAD` 或落 `OTHER` 累计；参数错误 `001001005` / `request param is invalid`、`001001014` / `tool type is invalid`、`001001017` / `length over limit`、`001001028` / `top_p cannot be zero` 归 `INVALID`（HTTP 与流内同口径）；`prepare_body` 本地校验 `top_p` 必须为 (0, 1] 数值（排除 bool），否则本地 400（行为变化：此前 `top_p=20` 会原样透传，现拒绝）。
- 小浣熊 12 月上游对齐（同上 6244944b）：业务码 `200009` 与「登录态已失效 / 凭证已失效 / 请重新登录」文案归 `DEAD`（只认 `"code": N` 键值与明确文案，HTTP 与流内同源）；业务码 `1000007` 归 `CREDIT`（等次日积分恢复，不硬禁用）；Kimi-K3（模型名含 `kimi-k3` / `kimi_k3`）仅当请求体显式包含时把 `top_p` 改写为 0.95、`presence_penalty` / `frequency_penalty` 改写为 0（未提供不新增、非数值不处理、其他模型不动）。
- Qoder `insufficient_quota` 禁用模型冷却：429 且响应体 `error.code` / `error.type` 为 `insufficient_quota` 或同时含 `credits are used up` + `disabled` 时，仍归模型级 `MODEL`（只冷却该账号实际请求的模型），无有效 `Retry-After` 时补 30 分钟冷却提示（HTTP 路径经 `UpstreamHTTPError.retry_at` 交给调度器；流内信封经 `Event.retry_after_seconds` → `UpstreamStreamError.retry_at` 同一口径），带 `Retry-After` 沿用上游提示；普通 429 行为不变。
- Qoder 排队（`10605` + `isQueued` + `retryAfterSeconds`）现在会把上游点名的等待时长写成凭证短冷却（`cooling_until ≈ now + retryAfterSeconds`，单轮封顶 `QUEUE_MAX_WAIT_SECONDS`，`cooling_kind=queue`）：等待期内同渠道其它请求不再反复选中它撞上游；当前请求仍 pin 原号等待后重开。排队轮次耗尽降级 SOFT 时保留上游点名时长为下界；HTTP 403 排队 body 也会补齐 `retry_after_seconds` / `retry_at`（issue #359）。
- MiniMax Code 签到对齐 2026-12-17 起的网关 UA 门禁：签到 / 积分接口改用桌面端浏览器 UA（`MiniMaxAgent Mozilla/5.0 … MiniMax/3.1.27 …`）与 `x-mavis-desktop-channel: desktop`，`desktop_version` 更新到 `3.1.27`；`credit/details` 同时兼容平铺与 `data` 包裹两种响应形状。签到后复核服务端账本：`claim_result=1/2` 但账本没有北京时间今天的签到入账时不再按成功封账（正是网关「合成成功、不入账」的症状）；账本暂时读不到时保留成功但不伪报积分数（issue #364）。

### Docs

- 失败明细清理的只读复核结论入库（COD-292）：本机 `data/coding2api.sqlite3` 与三份 `data/backups/*.sqlite3` 的 `usage_events` / `usage_hourly` / `usage_hourly_dim` 全空、仅 `log_events`（125 / 400 / 500 递增），`purge_failure_stats.py` 与 `cleanup_invalid_stats.py` 以 `--db <快照>` 只读预览均 `empty_dataset`（exit 3）。复核记录 `docs/COD-292-snapshot-review-2026-12-18.md` 写明绝对快照路径与命令，并定性「无数据 ≠ 已清理」「是否清理无法判定」，待部署方在生产一致性快照上按同一路径复跑补记；未改脚本代码与统计口径，无 `src/` 变更。

### Performance

- 流式响应不再逐帧解析按模型空闲超时覆盖表（COD-286）：`MODEL_IDLE_TIMEOUT_SECONDS` 的 `json.loads` + 归一化 + 校验从 `executor._next_event`（每个上游事件都调一次）移到进入流式循环之前，同一请求内只算一次首事件 / 空闲两态窗口；`RuntimeSettings.model_idle_timeout_overrides` 按原始 JSON 文本缓存解析结果，文本变了（热更）立即重解析。命中优先级（`model|effort` → `model` → 全局）、默认值与上限不变，热更只对后续请求生效。

### Fixed

- CodeArts 额度耗尽后反复 400（issue #352）：该渠道聊天流**不带余额字段**，余额只能靠周期探额（默认 60 分钟）刷新，积分被几分钟烧光后本地 `quota_remaining` 仍为正、`health` 仍 known，调度器持续选中并反复撞上游 400。修复三层：① `executor._credit_if_exhausted` 对「无余额字段」渠道（`_LIVE_QUOTA_PROBE_PROVIDERS = {codearts}`）的 `INVALID` / `PLAN` / `CREDIT` 也**现场复探一次额度**（复用 `_probe_quota_now` 的同号 60s 去重），探明 0 即写回 `quota_remaining = 0` 并升级 `CREDIT`（冷却到次日 04:00，而非 `INVALID` 零动作 / `PLAN` 12h）；② 本地已探明耗尽的号在池里还有健康候选时不再被选中（`Candidate.exhausted` → `Scheduler.select` / `Executor._selectable`），全池耗尽时仍保留一次尝试机会让请求以额度错误收口；③ `_no_pick_breakdown` 把耗尽号归入 `cooling`，503 成因不再自相矛盾。上游真实错误码仍无一手证据，`classify_error_code` 的 `1005` 子串判据未动（待探针取证后替换）。
- 出站指纹中和日志降级为 INFO（issue #351）：`codebuddy` / `codebuddy_intl` 每次成功中和伪装客户端指纹都打 `WARNING`「出站消息命中伪装客户端指纹，已中和 N 处」，多轮对话每轮重发历史会持续刷屏，淹没真正的告警。改为 `INFO` 并把文案改为「已中和 N 处并继续出站」，澄清这是正常自愈而非上游 11128 拒绝；真正被 11128 拒绝仍由错误分类 / 内容拒绝冻结链路处理，日志级别与清洗行为、规则表无关。
- 非流式聚合补齐工具名（COD-317）：部分上游（如 WorkBuddy / CodeBuddy 一类）分片 `tool_call` 首块不含 `name` 却已带实际 `arguments`，此前非流式聚合只按序拼接 `arguments`，最终 `tool_calls` 条目缺 `name` 导致客户端无法执行；现在合并分片时若已累积的 `function.name` 为空则用后到分片的非空 `name` 补齐（一旦非空不再被覆盖，按分片自身 `index` 归并避免串号），`arguments` 拼接规则不变，流式增量下发与分片解析层不动。
- 运维告警刷屏（大量未恢复警告）：同一 `(规则, 对象)` 改为**一整个告警周期只落库 / 推送一次**——确认恢复（写 `resolved_at`）前，静默窗过了也不再补「提醒行」，`ALERT_SILENCE_MINUTES` 仅作额外下限（`0` = 关闭抑制，调试用），恢复后再次命中才重新落一行。此前按默认 30 分钟静默窗每隔一轮就补一行：`credit_expiring` 每个到期档位每 30 分钟一条、后台失败账本 `task_failed` 每个坏凭证每小时一条，实测两天积出 600+ 行、181 条未恢复，侧栏角标直接显示三位数。同批修正：侧栏告警角标改为按 `(规则, 对象)` 去重计「几件事还没好」而非行数；后台失败账本同一三元组在对应任务成功一轮（`clear`）前只落一行；`quota_probe` / `refresh` / `activity` 对出口代理不可用（`EgressUnavailable` / `ConnectError` / `ConnectTimeout`）放 DEBUG 且不记凭证失败账本（本机链路问题不是凭证故障，代理抖动不再每小时把整池凭证记成失败）。管理台告警页补齐 `credit_expiring` 规则名与对象展示（昵称 + 渠道，缺昵称回落短 id）。
- 服务端日志页改为最新在上并修复「跟随最新」（#313）：渲染顺序由 seq 升序改为降序（最新一行在顶部，越往下越旧），首屏快照与 SSE 实时新增行一致；「跟随最新」原先把滚动锚点放在日志 `<ol>` 滚动容器之外、`scrollIntoView` 实际是空操作，现改为直接控制 `<ol>` 的 `scrollTop`：在顶部附近时新行到达吸附顶部，用户向下翻看旧日志时保留滚动位置并显示「有新日志，回到顶部」按钮（点击回顶并恢复吸附）；关闭「跟随最新」不吸顶，重新勾选即回到顶部。后端 API 与行数截断逻辑不变。
- 远程 / NAS 部署 TRAE 登录回调被改写成 LAN IP（#300）：新增可选配置 `OAUTH_CALLBACK_BASE`，设置后 `resolve_public_callback_url()` 无条件用它作回调基址并**无视请求 Host**，解决 TRAE 授权页硬性要求回调 host 为字面量 `127.0.0.1`、LAN IP 一律「网络错误」的问题；留空完全兼容旧行为（基址为回环而请求来自 LAN host 时仍改写为请求 origin）。配合内置粘贴回调，远程部署无需端口转发。
- 签到失败分支同样提示「计数重置仅本进程生效」（#299）：多 worker / 独立签到进程部署下，管理台「立即签到」只清得掉本进程的计数；此前只有成功/已签分支带这条说明，失败（如「今日自动领取尝试次数已用完」）时操作者只看到「点了没用」而无线索。现在单条与批量签到的失败提示都按后端下发的 `scope: process_local` 追加「本次仅重置了当前进程的计数；如签到运行在独立 worker，需重启该 worker 才生效」，未调重置钩子（`scope` 为 null）的渠道不弹此提示。跨进程计数共享仍为后续议题，不在本次范围。
- 高并发收尾写锁竞争缓解（#305）：主连接与只读连接的 `PRAGMA busy_timeout` 从 5s 放宽到 30s（`src/db/conn.py` 的 `BUSY_TIMEOUT_MS`，与 `db/backup.py` 的 `VACUUM INTO` 对齐），降低 `save_success` / 统计写入 / 后台任务同时抢 SQLite 写锁时撞 `database is locked` 的概率；`usage stats write failed` 告警补上 `credential_id` 与异常类型。本期只做快速缓解，不改写入并发模型，全进程单写者队列作为后续方案。
- 未配侧车的小浣熊签到被永久记成失败（issue #298）：未设 `RACCOON_CAPTCHA_URL` 或凭证没存手机号/密码时，每轮签到都返回 `ok=false`，`checkin_failing` 告警对每个小浣熊账号连续 3 轮后永久命中且无法恢复，`checkin_today` 也一直显示红色失败。现在这类「按设计无法自动签到」的结果标记为 `manual_required`（`ok` 仍为 false，不伪造成功，`retry_at` 仍推到次日窗口）：审计日志 `checkin_events` 新增 `manual_required` 列（老库幂等补列，默认 0），`CheckinTask` 将其计入 `skipped` 而非 `failed`、不进退避；`consecutive_failures` 不计入失败 streak 也不打断已有 streak；管理台「今日签到」与签到记录抽屉显示「需手动领取」而非红色失败。侧车真失败 / 登录被拒仍按失败记。
- 流式异常 `finish_reason` 不再记成功（COD-272）：上游以 `finish_reason=error` / `network_error`（大小写与空白归一化）结束时，此前只要见过 FINISH 就落 `ok=True`，污染成功率与可用性统计；现在按失败记账（`ok=False` + 受控枚举 `upstream_error`），冷却成本取最小值 S（不冷却凭证、不延长冷却到期时间、不降健康度档位），不新增重试/换号逻辑，`truncated` 与未知 `finish_reason` 口径不变，非流式路径不动。
- CodeBuddy 裸 5xx 归 `UPSTREAM_SERVER`（COD-271）：CodeBuddy 返回裸 HTTP 500/502/503（响应无业务码）时，此前按 `OTHER` 累计冷却并记账号健康，无谓地把整个账号踢下线；现在判为 `UPSTREAM_SERVER`，零冷却、零累计、不调 `note_error`、仅在池内换号。带业务码的 5xx 与流内 ErrServer 保持原分类不变。

### Added

- 出站指纹清洗规则表改为**渠道级可热更**（issue #327）：新增 `provider/codebuddy/sanitize.py`，把原先硬编码在 `client.py` 的 5 条厂商指纹与 8 条 DSH 短语对整理成结构化 `BUILTIN_RULES`（`action=replace` / `strip_paragraph`，`strong` 显式标闸门），`sanitize_channel_markers(body, rules)` 改为接收规则表，`CodeBuddyClient` 按渠道解析后传入；新增渠道作用域热更项 `CODEBUDDY_SANITIZE_POLICY` / `CODEBUDDY_INTL_SANITIZE_POLICY`（JSON `{enabled, rules}`，存 `provider_settings`，两站各一份），`to` 三态：字符串 = 覆盖/追加、`""` = 剥离、`null` = 停用同名内置规则；`enabled` 缺省/null 跟随 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`，开关优先级 **凭证级三态 > 渠道策略 > 全局 env**（凭证级实现保留，`null` 语义由「跟随全局」细化为「跟随渠道策略」）。写入期逐条校验（`from` 唯一非空、`to != from`、`to: null` 仅限内置、条数与单条长度上限），坏规则 400 且不落库；管理台「渠道配置」页以 textarea 编辑。新增指纹不再需要发版。
- 指纹清洗规则可视化（#327 第二档）：`GET /api/settings/providers` 的渠道页新增 `sanitize_rules`（生效规则逐条 + 来源标注 `builtin` / `overridden` / `custom` / `disabled`，被停用的内置规则仍列出而非消失），管理台渠道页新增「指纹清洗规则（生效中）」只读区块：逐行展示 `原文 → 改写为`（剥离 / 占位符 / 整段摘除 / 停用原句透传）与来源徽标。规则编辑仍在 JSON textarea（一次保存整份策略，避免逐条 PUT 的并发覆盖）。
- 凭证备注名称支持添加后修改（#312）：新增 `PUT /api/credentials/{id}/nickname`（operator + CSRF，body `{"nickname": "..."}`，空串 = 清空，审计 `credential.nickname`），管理台凭证行「更多操作 → 修改备注名称」打开 `CredentialNicknameDialog`。校验口径抽到 `src/nickname.py` 的 `normalize_nickname`，单条导入、批量导入与修改端点共用：必须为字符串、去首尾空白、≤64 字符、拒绝控制字符。备注名称只用于列表展示与搜索，不参与调度 / 鉴权、不触发缓存失效，**不推进 `updated_at` 编辑版本号**（避免打断正在打开的编辑页）。
- 渠道作用域运行时配置最小切片（#301）：`HotSetting` 新增 `provider` 归属字段，`PROVIDER_SCOPED_KEYS` 由 `HOT_SETTINGS` 派生；当前仅小浣熊 3 项（`RACCOON_CHAT_MIN_INTERVAL` / `RACCOON_MAX_CONCURRENCY` / `RACCOON_AUTO_LOGIN`）可被渠道作用域覆盖，`checkin_times` / `checkin_skip_providers` 仍为全局。新增 `provider_settings(provider, key, value, updated_at)` 表（schema v53，老库自动建表、空表零行为变化），读取优先级 **provider 覆盖 > 全局 `runtime_settings` 覆盖 > env**；`RuntimeSettings` 新增 `get_scoped` / `set_scoped` / `snapshot_provider`，三个属性改走渠道作用域，`main.py` 装配 `ProviderSettingsRepository`（`load_runtime_settings` 第三参数默认 `None`，兼容旧调用）。新端点 `GET /api/settings/providers`（scoped 项 + 启动期项「配没配」，不回显启动期值）与 `PUT /api/settings/providers/{provider}`（admin + CSRF、逐项校验、审计 detail `provider:<id>:<key>`）；`GET /api/settings` 增 `provider_pages: ["raccoon"]`，响应按 `Accept-Language` 本地化（英文模式无中文）。
- 指纹清洗开关下沉到凭证级（三态，issue #304）：CodeBuddy / 国际站凭证新增 `sanitize_markers`（缺失/`null`=跟随全局 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`，`true`/`false`=凭证级显式覆盖，优先级 **凭证级 > 全局**）；`CodeBuddyClient.stream_chat` 加 keyword-only 参数 `sanitize_markers`（None 回落实例级全局默认），`CodeBuddyProvider.stream_chat` 从凭证解析透传，刷新/账号切换原样继承；新增 `PUT /api/credentials/{id}/sanitize`（operator、`edit_lock` 锁内重读、`value: true|false|null`、非法 400、审计 `credential.sanitize`）与 `credentials.sanitize_markers` 派生列（三态：NULL/1/0，列表页免解密回显，schema v51 老库补 NULL）；管理台凭证行 ⋯ 菜单新增「指纹清洗」三态对话框；存量凭证零迁移（缺省跟随全局）。
- 流式空闲超时可按 `model` / `model|effort` 覆盖：新增热更项 `MODEL_IDLE_TIMEOUT_SECONDS`（JSON 对象，值正数秒 ≤3600，`model|effort` 优先于 `model`，未命中回落全局 `STREAM_IDLE_TIMEOUT_SECONDS`），配置解析见 `src/engine/idle_timeout.py`，管理端设置页以 JSON 文本编辑并校验回显；写入非法值整体拒绝并返回可读错误，存量脏数据加载时忽略并告警；默认空表行为与改动前一致（COD-276）。
- Responses `custom` 工具桥接：`type:"custom"`（Codex `apply_patch` 等 freeform 工具）展开为单参数 `{input: string}` 的 function，`custom_tool_call` / `custom_tool_call_output` 可入站回放，出口按本请求的 custom 工具名单还原 `custom_tool_call` + `input`（流式补 `response.custom_tool_call_input.delta/.done`，参数畸形时保留原始数据回落 `function_call`）；同时把连续 `reasoning` / assistant 消息 / 工具调用合并成同一条 assistant 回合。此前 custom 工具被跳过、历史 `custom_tool_call` 直接 400，Codex 文件编辑主链路无法多轮。
- `/v1/messages`（含 `/anthropic/v1/messages`、`count_tokens`）非流式 HTTP 错误改用 Anthropic 信封 `{"type":"error","error":{"type":...,"message":...}}`：鉴权 401、模型/参数 400/404、Key 配额 429（`rate_limit_error` + `Retry-After`）、请求过大 413、暂停/池耗尽 503、未处理 500 统一按路径选择；`/v1/chat/completions`、`/v1/responses` 与管理端点保持 OpenAI 信封。
- OpenCode Go 额度探测接入 `GET /inference/go/v1/usage`：解析 `rolling` / `weekly` / `monthly` 三窗口，取最紧窗口剩余额度与最早重置时刻；非 2xx、形状不符或异常回落 `probe_failed`，不误判耗尽（端点形状来自官方文档，尚未真号验证）。
- Anthropic thinking token 统计补齐：入站 Anthropic 上游读取 `output_tokens_details.thinking_tokens` → `Usage.reasoning_tokens`（generic / opencode_go），Anthropic 出口在已知时输出 `output_tokens_details.thinking_tokens`（流式与非流式），OpenAI 出口照旧输出 `reasoning_tokens`。
- 流式收尾不再丢失仅带 usage 的尾块：三个翻译器（chat / Anthropic / Responses）在收到 FINISH 后先挂起终止帧，等上游 EOF / `finish()` 时再用最新 usage 收尾；修复 `... → finish → usage-only chunk` 序列下 Anthropic/Responses 回 0 usage、OpenAI 缺 usage 帧，以及 opencode_go Anthropic 解析 `message_delta` 时 FINISH 先于 USAGE 导致丢输出 token。
- Anthropic 原生出站（generic `#anthropic` / opencode_go Anthropic 族）保留 `cache_control`（含 `ttl`）marker、`tool_result` 图片与 marker、assistant `reasoning_content` → thinking 块，仅开头连续 system 提到顶层、mid-session system 保持原位（不再破坏 prompt cache 前缀）；入口 `cache_control` 到 `#anthropic` 出站不再归零。

### Changed

- API Key 渠道绑定由单选改为**多选**：`provider_binding` 现在存逗号分隔的渠道白名单（如 `trae,codebuddy`），管理台创建/编辑对话框改为勾选框列表（可「全选」后取消个别渠道来实现排除）。选区内有多家渠道时，若模型目录能证明该模型只挂在其中部分，候选再收窄到「选区 ∩ 实际提供」的那几家；一个都不提供才 400。空值语义不变（= 跨渠道自动/全部渠道），单值绑定是它的退化情形，老库/老请求体完全兼容。

- `RateLimitWindow.unit` 由裸 `str` 收窄为 `RateLimitUnit = Literal["requests", "tokens"]`（取值表 `RATE_LIMIT_UNITS`，拼头侧的`_HEADER_SETS` 复用同一组字面量，漂移即导入期断言失败）。拼头改走 `_HEADER_SETS.get(unit)`，未登记的 unit（拼成 `token` / `Tokens` 等）只丢该组头并记一条带原始 unit 值与窗口配额的 warning，状态码与 body 照常返回——此前直接索引字典，KeyError 落在 `http.response.start` 阶段，客户端拿到的是断连/500 而不是「少发一组头」。合法取值的头输出与 `Retry-After`、请求数三件套语义逐字节不变（COD-229）。

- 出口补 `x-ratelimit-limit-tokens` / `x-ratelimit-remaining-tokens` / `x-ratelimit-reset-tokens`：此前只有请求数三件套，Key 配额里配了 `tpm` / `daily_tokens` 时剩余量算不出来、代码直接不发头，按 token 头展示与退避的 OpenAI 生态客户端与 IDE 插件只能盲撞 429。现在配额窗口快照扩成 `(limit, remaining, reset, unit)`，`tpm` 走分钟窗（与准入同一份事件，含在途 token 估算）、`daily_tokens` 走当日聚合（与 `_check_daily` 同源，同一次快照只查一次库）；两者同配时只发 `tpm` 那组。未配置 token 型配额或聚合失败时仍不发这组头，`Retry-After` 与请求数三件套行为不变，配额判定与 429 语义不动，不改数据库 schema（COD-210）。
- 出口补 `x-ratelimit-limit-requests` / `x-ratelimit-remaining-requests` / `x-ratelimit-reset-requests`：带 API Key 且该 Key 配额里配了请求数上限时，成功响应（含流式）按 `key_quota` 现读口径给出本窗口上限、剩余与距重置时长（`45s` / `1m30s`，OpenAI 口径）。此前只有 `Retry-After`，OpenAI 生态客户端（`max_retries` 退避、IDE 插件剩余额度展示）只能盲退避。无 Key 的 Playground、配额全关或只配 token/成本/并发的 Key 不发；失败响应不发（`Retry-After` 语义不变）；上游回传的同名头一律剥离（COD-195）。
- 缓存写入（cache_creation_tokens）不再只落在库里：统计明细的 Token 合并列新增「写入」子列（悬停明细与列头排序都能看到，未上报显示 `—`），总览 Token 卡的提示行在命中之后追加「写入 N」，明细导出 `GET /api/stats/export` 与账单 CSV/JSONL 均在「命中缓存」紧后追加「写入缓存」列（既有列位置不动）。此前该 token 已按 cache_write 单价计入成本，面板与导出却看不到来源，缓存写入抬高账单时无从解释（COD-193）。

- 两个高危清理脚本 `cleanup_orphan_dim.py` / `cleanup_stale_blocked.py` 的 `--help` 补齐「先取生产一致性快照 → 只用快照只读预览 → 人工确认后加 `--apply`」的执行顺序，与 `purge_failure_stats.py` / `cleanup_invalid_stats.py` 口径一致，避免直接对着生产库预览或删除（COD-240）。

### Changed

- 内部重构（无行为变化）：`engine/cost.py` 与 `engine/latency.py` 的「按模型 TTL 有界缓存 + `live(window)` / `live(min_samples)` 取参」抽到 `engine/window_ranks.WindowRanking`，两档只实现 `aggregate(rows, min_samples)`；`COST_WINDOW_SECONDS` / `COST_MIN_SAMPLES` / `COST_SNAPSHOT_TTL_SECONDS` 改为独立字面量（数值不变）。此前 `COST_*` 直接别名 `LATENCY_*` 且缓存逐段复制，调延迟档口径会静默改成本档选号行为（COD-206）。
- 内部重构（无行为变化）：`RESTRICTED` / `ENDPOINT` 的「跳过整个渠道」处置收敛到 `engine/executor.py` 模块级 `_route_kind`，流式/非流式 × 流内事件/HTTP 异常四个调用点不再各抄一份；新增参数化用例钉死四处一致，改处置口径只改一处、漏改即红灯（COD-191）。
- 内部一致性（无行为变化）：`_KindRouting.last_error` 改由 `_route_kind` 统一产出，流式信封路径不再就地重建 `UpstreamStreamError(event)`，四处调用点一律读 `routing.last_error`（包装对象同时用于处置，构造方式与消息文案不变）；`_route_kind` 的 `error` 形参注解按实际实参放宽为 `Exception | Event`（流式事件不是 `Exception`），并在 docstring 写明鸭子类型契约。新增用例断言「带异常 / 带流式事件」两条实参路径的包装结果，并钉死四处读到的 `last_error` 与包装产物同源（COD-208）。
- 内部重构（无行为变化）：出口 `x-ratelimit-*` 快照的写入收敛到 `key_quota.attach_rate_limit_snapshot`，聊天骨架（`api/endpoints`）与检索/抓取出口（`api/tools`）不再各抄一份「取窗口 → 非 None 才写 `request.scope`」；响应头集合、取值、失败响应不发头、无 Key 不发头、上游同名头剥离等语义全部不变，补分支单测钉死（COD-207）。
- `scripts/purge_failure_stats.py` 的 `content_rejected` 保护改按预览分组判定，不再只看命令行参数：`--provider` / `--days` 的条件同样覆盖这批内容拒绝的申诉凭证，实际命中时现在也会在 stderr 打警示，`--apply` 未给 `--yes` 则退出码 2、0 删除（此前只有显式 `--error-type content_rejected` 或 `--all` 才拦，ops 用 `--provider` 收窄范围就会静默删掉取证依据）；显式指定该类型缺 `--yes` 仍在开库前拒绝，删除/备份/审计实现与三态结论的 `0/1` 退出码不变（COD-199）。

### Fixed

- TRAE 凭证被误标「不可续期」（issue #291）：`_refreshable_flag` 只认 snake_case `refresh_token`，而 TRAE 落库用驼峰 `refreshToken`，带刷新凭据的号被写成 `refreshable=1`，管理台误显示「不可续期」（只影响显示，实际刷新链路读的也是驼峰，续期不受影响）。现在判定并集补 `refreshToken` 与 Copilot 的长期宿主凭据 `github_token`（仍**不认**驼峰 `accessToken`：bearer-only 手工 token 也有它，加了会把真·不可续期误判成可续期）；启动时的 `backfill_refreshable` 会把历史误标成 1、但明文其实带刷新凭据的行清回 NULL。

- CodeBuddy 模型不存在业务码 `14401`（出图/视频场景实测 `ErrModelMissing`）并入 `MODEL_BLOCKED_CODES`：与 `11102` / `11158` 共用 `BLOCKED` → `model_not_found` 负缓存（6h 起翻倍封顶 24h）与列表探活剔除（按账号 + realm 隔离、缓存 6h 过期重探恢复）；HTTP 400/404 与流内错误信封同口径，403/429 与相邻码 `144010` 不受影响（COD-274）。
- 快照日 `-1214` 与 `-1017` 同口径：`deepseek-v4.1-flash-1214` / `-v4-1-flash-1214` / 小浣熊 `sn-deepseek-v4-1-flash-1214` / Zen 展示名 `DeepSeek V4.1 Flash 1214 Free` 都归一到 `deepseek-v4.1-flash`（`MODEL_SYNONYMS` 补两条点号/连字符写法），跨渠道合并成一条对外条目，raw id 不变、旧 id 仍可路由。
- TRAE 凭证设备号判定收紧为「必须 ASCII 且全为十进制数字」，并给 `int()` 解析套 `try/except ValueError` 兜底：`isdigit()` 对全角 `１２３`、阿拉伯 `٣`、上标 `²`、圈号 `①` 同为 True，此前原样透传进 `X-Device-Id`，httpx 构造请求头即抛 `UnicodeEncodeError`（`²`/`①` 更会在 `int()` 抛未捕获 `ValueError`），聊天请求在发头阶段就崩；现在这些输入与空值、超长数字串走同一分支，按凭证种子 sha256 派生纯 ASCII 十进制设备号，请求不再因设备号构造失败。行为变化：本次同时把登录 `device_id` 改为十进制，旧 hex32 落盘凭证会走 sha256 派生分支，同一账号的设备号在上游眼里会变化（不迁移、不清洗、不强制重登）。
- 国内站出站 CLI 版本随 WorkBuddy Code 5.0（2026-12-15）升级：`CLI_VERSION` `2.107.0 → 2.190.0`，与官方 npm `@tencent-ai/codebuddy-code` 2.19x 对齐；新增 `CODEBUDDY_CLI_VERSION` / `CODEBUDDY_INTL_CLI_VERSION` 覆盖，灰度或回退旧值无需改代码（已用真实国内站账号单号 canary 200，`reasoning/content/usage/finish` 正常）。仅改身份头 `X-IDE-Version` / `User-Agent`，端点、鉴权、请求体不变。
- CodeBuddy `11101 unsupported content type` 首遇 fail-fast：HTTP 400/流内带该文案时归 `INVALID`（跳过整个渠道、不冷却、不累计，最终 400），不再轮完整池后回 503；普通 `11101 Unmarshal chat params failed` 仍按 `REQUEST` 轮转。
- CodeArts `InferHub.ModelArts.81011.403` 内容拒答：归为内容拒绝（HTTP 403/流内均回到既有 `content_rejected` 路径：不换号、不冷却、不写账号健康、归因发起者并计入冻结），不再落到 `OTHER` 累计冷却或被 403 判 `DEAD`。
- CodeArts 图片 base64 字节护栏：单请求 `image_url` / `input_image` 的 base64 总量超过 9.5 MiB 在 `prepare_body` 本地抛 400（提示压缩或减少图片），不发上游、不冷却；流式/非流式路径的 provider `InvalidRequest` 直接透传 400。
- 首字前同号重开一次（保前缀缓存）：尚未向客户端写出任何帧时，首事件超时或流内可重试 SOFT/NETWORK 错误先固定原凭证重开一次（每链项一次、模型不变），仍失败才冷却换号；已出帧的 idle 超时与 DEAD/内容拒绝/排队等分支不变。
- CodeBuddy 国际站 CLI 版本 `2.185.0 → 2.190.0`；CN 存在会话 seed 时按（凭证身份, 会话 seed）稳定生成 `X-Conversation-ID`（UUID v1），无 seed 仍随机。
- `scripts/purge_failure_stats.py` 的参数取值无效不再落进 `no_matches`：`--provider` 不在库内 `DISTINCT provider` 里，或 `--error-type` 不在 `CONTROLLED_ERROR_TYPES` 白名单里（拼错），开库后校验并独立落 `invalid_arg`（exit 2，与 argparse 用法错误同码），不再读成「有数据·无需清理」；空库时同样如此（COD-238）。
- 非空库的 `no_matches`（exit 0）不再打印「空数据集」说明：此前 `scripts/_common.py` 只要表空就附空库提示，有数据且无匹配时也会带出误导性文案；现在仅在 `empty_dataset` 时打印（COD-239）。
- TRAE 的 `X-Device-Id` 归一为合法十进制：此前登录回调 / 聊天设备指纹链路可能写入非十进制设备号，上游回 `4011 llm_utils_chat` 限流并连带封号；`client.py` / `callback.py` / `credential.py` 统一走同一归一逻辑（#257）。
- 线程退出后其 SQLite 连接不再泄漏：`Database` 的线程本地连接登记表改为线程弱引用，并在建新连接时回收已退出线程的连接。`log-persist` 消费者空闲 30s 自行退出、下次写日志再拉起，此前每轮都在新线程里留下一个连接（主库 + WAL 两个 fd）且无人关闭；实测 33h 累积 500 个连接 = 1000 个 fd，打满容器 1024 上限后 `accept()` 报 `EMFILE`、整个服务拒绝新连接，只能重启恢复。修复后稳态最多残留上一轮退出线程的 1 个连接，不随运行时长增长。
- 明细「写入」（`cache_creation_tokens`）列头排序真正生效：`EVENT_SORT_COLUMNS` 此前没有该键，前端点列头发出的 `sort=cache_creation_tokens` 被静默回落成 `time` 降序，表现为「点了没反应」（与 0.17.0 宣称的「列头排序都能看到」不符）。现按写入 token 真实升/降序排序，非法排序键仍回落 `time` 降序，分页与聚合口径不变（COD-227）。
- `scripts/purge_failure_stats.py --apply` 把「明细不完整、跳过 REPLACE」的小时写进审计 `detail.skipped_hours`（ISO8601 UTC 升序，无跳过为 `[]`），与 `deleted` / `groups` 同源同事务。提交顺序调整为「删明细 → 算出跳过清单 → 写审计并立即 commit → 重算复用同一份清单」：此前这批小时只留在 stdout，事后核对「汇总为什么没跟着明细变」无据，且 rollup 失败会把仍挂在那条事务里的审计一起回滚（实测 `audit_events` 0 行、`recompute_error` 无处可落）；重算失败仍补 `detail.recompute_error`，已删明细无法还原、既有偏差不回填（COD-200）。

## [0.17.0] - 2026-12-11

### Added

- 三个清理脚本 `--apply` 补审计：`scripts/purge_failure_stats.py` / `cleanup_invalid_stats.py` / `cleanup_orphan_dim.py` 删除失败明细或孤儿汇总后，与删除同事务写一条 `audit_events`（动作 `stats.purge_failure` / `stats.cleanup_invalid` / `stats.cleanup_orphan_dim`，`actor` 记 `system:script:<脚本名>`，`detail` 统一为 `{filter, deleted, now, backup}` 四键，COD-184 又补了 `db` / `groups` / `range` / `script`），与解冻 `access_freeze` / 复活凭证同口径。此前库里不留任何痕迹，「失败面板为什么变好、成功率为什么变过」只能翻 shell 历史；预览与 dry-run 路径不写。README / TECHNICAL「回滚只能靠备份、无告知」的口径同步改为「`--apply` 会写审计」（COD-170）。
- 清理脚本审计补可核对证据：三条 `stats.*` 审计的 `detail` 在 `{filter, deleted, now, backup}` 之外新增 `db`（解析后的库绝对路径）/ `groups`（`[{key, deleted}]` 命中分组与各分组删除数）/ `range`（`{days, since, first_ts, last_ts}`，筛选下界与命中行覆盖的时间范围）/ `script`（执行脚本名），由 `scripts/_common.audit_detail` 统一构造。`--db` 传相对路径或走默认路径时也落绝对路径，与 `detail.backup` 同目录互证——单条 `audit_events` 即可复原一次删除，「删的是哪个库」不再只能靠 shell 历史猜。不新增表、不改 schema；删除/备份实现与事务顺序不变，预览与 dry-run 仍不写（COD-184）。
- 统计面板暴露「未定价请求」：`/api/stats/overview` 在成本口径旁新增 `unpriced_requests`（同时间窗、同作用域复用 `usage_hourly_dim.cost_unknown`，即拿到 token 但刊例价表无该模型的行；零 token 的失败行不算），前端成本卡按 `cache_hit` 同范式在提示行展示计数与「成本为 0 可能是没定价而非免费」说明，中英文案齐备。此前该计数只被 `key_quota` 用来让成本配额 fail closed，面板看不到，运营无法区分「真免费」与「没定价」；配额判定与预算告警逻辑不变（COD-176）。

- 新增第 14 个内置渠道 `minimax_code`（MiniMax Code 桌面端 OAuth 档）：设备码 + PKCE 登录轨，聊天走 `{region}/mavis/api/v1/llm/v1/messages`（标准 Anthropic Messages，载荷翻译与 SSE 解析复用 `provider/generic/protocol.py`），额度四级兜底（`token_plan/remains` → 旧 `coding_plan/remains` → 积分账本 `credit/details` → 会员汇总，见下方 Fixed），模型优先读上游公开目录，另有每日签到（`signin/status|claim`）。**与「M Plan 订阅 Key」是两条通道**：付费订阅 Key 走官方公开端点，配 `GENERIC_CHANNELS=名字=https://api.minimax.cn/anthropic#anthropic` 即可；本渠道花的是官方限「仅 MiniMax Code 使用」的签到积分。拿不到 `account_id` / `groupId` 时额度判「未知」而非「耗尽」；签到响应缺 `data` 判协议违规而非「已签到」（否则任务按成功封账到当天）。新增 `MINIMAX_CODE_*` 六个配置项，`MINIMAX_CODE_REGION` 写错装配期即报错。ToS 记 `gray`。

### Changed

- 三个清理脚本先只读取证再给结论，空库不再冒充「已清理」：`scripts/purge_failure_stats.py` / `cleanup_invalid_stats.py` / `cleanup_orphan_dim.py` 在清理判断前统一打印所连库绝对路径、文件大小、mtime 与 `usage_events` / `usage_hourly` / `usage_hourly_dim` 三表行数，结论收敛成三态——`empty_dataset`「无数据·无法判定」（exit 3）、`no_matches`「有数据·无需清理」（exit 0）、`matches`「有待清理行」（exit 4）。此前三者对空库分别输出「各分组 0 行 + 本机空库不能作为依据」「没有需要清理的记录」「明细为空（可能已全部过期），无法判定孤儿」，巡检无法区分「没取到数据」与「确实无需清理」，会把空库误读成失败归因已清理干净。共用辅助在 `scripts/_common.py`（`evidence` / `conclusion_state` / `print_conclusion`）；delete 语句、审计写入条件与 schema 均不变，空库与无匹配路径一律不写 `audit_events`（COD-185）。
- 口径变化：内容拒绝独立成 `content_rejected` 一类（受控白名单），不再记成 `invalid_request`；此类失败只留明细、不计入成功率分母，失败归因排行里可与真正的参数错误分开看。清理脚本 `scripts/cleanup_invalid_stats.py` 同步只清理 `invalid_request`，不再连带删掉内容拒绝明细（COD-144）。
- 口径变化：失败趋势与失败归因排行的默认窗口收敛——趋势图默认 24h、排行默认 7d 的差异写进面板说明，趋势响应附窗口内 `client_disconnect` 合计与 `error_types[].non_upstream` 标记（见上方 Fixed 同名条目）（COD-146）。
- 预览只读：`scripts/cleanup_invalid_stats.py` 不带 `--apply` 时以 SQLite `mode=ro` 打开，不再改库文件权限 / mtime、不建 WAL、不落备份；清理失败明细改两段式「取快照 → 只读预览（分组 / 行数 / 最早最晚时间）→ 人工确认 → 在快照副本上 `--apply`」，禁止直连生产库预览或删除（COD-148、COD-151）。
- 后台失败可见：额度探测 / token 预刷新 / 模型探活 / 凭证解密这类后台任务失败，按 `(task, 脱敏凭证标识, 错误类别)` 三元组聚合落 `task_failed` 告警记录（凭证只留 id 前 12 位，不落明文异常），`/api/tasks` 健康摘要与告警面板可见；同一三元组累计 2 次以上、或同类波及多个凭证才升级成告警。此前这些失败只落一条 `logger.error`，面板里一条都没有。**不写 `usage_events`、不进 `window_error_rate`**，请求侧失败率口径不变（COD-145）。
- 小浣熊签到改为上游现行的「网页端领取每日积分」：状态源 `setting_info.daily_point_claim`；**主服务不再裸领**（`captcha_param` 带占位值也必回 `1000201`），`claimable` 时只交给可选侧车 `bridge/raccoon_captcha`（Playwright，宿主机原生运行）——配 `RACCOON_CAPTCHA_URL` 且凭证存了手机号/密码时，由侧车登录官方网页点真实「领取积分」按钮完成。未配侧车/缺登录凭据直接提示「需在网页端手动领取」并推次日；侧车登录被拒当天停手提示重登，`alreadyClaimed` 按已签收、`503 claim_busy` 半小时后重试，其它瞬时失败走本地指数退避（同一天最多 3 次侧车尝试）。未灰度账号回落 `daily_grant` 流水。
- 运维脚本不再依赖 collector 的私有常量：`src/stats/collector.py` 新增公开的 `hourly_rollup_spec(table)`（返回不可变 `HourlyRollupSpec`，字段 `table` / `columns` / `conflict_key` / `expressions`；未知表名抛 `ValueError` 并列出支持的表名），`scripts/purge_failure_stats.py` 与 `scripts/_common.py` 改为按字段名取值，不再 import `_HOURLY_TABLES` / `_HOURLY_ROLLUP_EXPRESSIONS`、也不按位置解包；SQL 文本与统计口径逐字节不变（COD-164）。

- `scripts/cleanup_invalid_stats.py` 的内容拒绝兜底改下推查询：冻结判定从「整张 `access_freezes` 读进内存 + 逐组线性扫描」改为随组执行的 `EXISTS (provider, frozen_at BETWEEN ? AND ?)` 点查，并补 `idx_access_freezes_provider_frozen_at`（`SCHEMA_VERSION` 48，经 `migrate.py` 幂等补建）；冻结行只增不删，旧实现会随表增长越来越慢。判定口径、时间窗与删除结果不变（COD-162）。
### Fixed

- 新增 `ErrKind.ENDPOINT` 与受控失败类型 `endpoint_rate_limited`：TRAE `llm_utils_chat` 的流内 `4011`（`We're sorry, your requests have exceeded the rate limit.`，HTTP 200 + error 帧、无 `Retry-After`）此前落到 `OTHER`，按「累计 3 次 → 账号级冷却 10min」处置，一条请求轮换 3 个号、约 3 轮就把整池锁死并报 `no_healthy_credential`，把运维引向重登 / 换号 / 加号这些对通路级拒绝完全无效的动作（issue #205）。现判为端点级限流：零账号惩罚（不冷却、不累计），命中即 `_skip_provider` 跳过该渠道其余号，503 文案单列「upstream endpoint is rate limiting this deployment（换号无效）」，统计归因单列 `endpoint_rate_limited`（web 枚举与中文文案同步）。HTTP 形态的信封里带 `4011` 同样按此判。
- `scripts/cleanup_orphan_dim.py` 与 `scripts/cleanup_stale_blocked.py` 的预览仍以可写模式开库（`Database(db_path)`）：按 `src/db/conn.py` 的契约，构造期会 `secure_dir`/`_secure_files` 把库与边车 chmod 成 0600 并 `PRAGMA journal_mode=WAL` 持久改写库头，对着生产快照预览就会改掉快照权限与校验和——README 的「三个脚本默认只预览、不写库」对这两个脚本不成立。现与 COD-151 已落地的 `cleanup_invalid_stats` / `purge_failure_stats` 统一为 `Database(db_path, read_only=not args.apply)`：预览对目标库及边车零写入，`--apply` 仍走可写连接（0600 + WAL）（COD-169）。
- 后台任务失败账本的 `entries()` 不再返回窗口外（`now - last_ts > window`，与累加/spread 同一条件）的过期条目：此前只有同 key 再次失败或任务跑成功才移除，一次失败后再没跑过的任务会永久留在 `/api/tasks` 的 `background_failures` 与健康摘要里，看起来像仍在失败。仅过滤读取结果，`record` / `clear` 与内部存储语义不变（COD-165）。
- 整点对齐：`scripts/purge_failure_stats.py --days N` 的切点由秒级改为按整点向上对齐（与 `StatsCollector.purge_expired` 同口径，代价是最多多留 1 小时明细）；重算前对「仍有明细但条数少于现有汇总 `requests`」的残缺小时跳过 REPLACE 并打 warning，保留原汇总而不是写入被截断的值（COD-153）。
- `minimax_code` 的「token 即将到期」告警每轮必报且永不恢复：该渠道 access token 寿命约 12h，而到期预警窗口默认 24h，凭证一签发就落在窗口内；上游 token 响应只给相对 `expires_in`、token 非 JWT，`token_issued_at` 恒为 0，`expiring_tokens` 的「寿命 ≤ 窗口则静音」（CodeArts 2h 凭证已用同一机制）因算不出寿命而失效，于是三份凭证每 30 分钟刷一条 warning。现在 `credential_from_token` 用 `expires_at - expires_in` 反推并落库 `issued_at`，`token_expiry.credential_token_times` 在该渠道没有 JWT `iat` 时回落读取显式 `issued_at`——寿命 12h ≤ 24h 窗口即静音；上游真正续期失败时仍走「需重新登录」→ 停用/池空告警，不会漏报。
- `minimax_code` 的模型对外 id 与其余渠道收敛：桌面端目录只给短名（`M3.1-Flash` / `M3` / `M4`），此前会多出一条 `m3.1-flash`，与 trae / qoder / codebuddy / raccoon 的 `minimax-m3.1-flash` 是同一模型却分成两条条目；现在 `MODEL_SYNONYMS` 把它们并成 `minimax-m3.1-flash`（`m3` / `m4` 同理），旧 id 仍登记为别名可直连。
- `minimax_code` 的 402 不再无条件锁整个账号：账号仍有积分（`quota_remaining > 0`）时只对触发模型做负缓存（`BLOCKED`）——免费号请求 M4 会回 402 `insufficient_balance_error`，而同一时刻 M3.1-Flash 正常，此前按 `CREDIT` 把整条凭证锁到次日 04:00（实测 12:17 一次 M4 请求让 799 积分的号全天不可用）。账号确实为 0 积分时仍按原口径冷却到次日。
- `minimax_code` 按上游 2026-12 的协议修正四处：① 聊天对 `M3.1-Flash` / `M4` 这类 `forced_on` 模型自动补 `thinking={"type":"adaptive"}`——不带该字段会被上游当成「关闭思考」回 400，表现为整条渠道不可用；② 模型表改为先读公开目录 `/mavis/api/v1/models`（`model_order` / `whitelist` / `enabled`，上下文取 1M 硬上限），失败才回落静态表，并按 `get_membership_info.model_display.access_state` 只保留当前账号可用的模型（免费档的 `M4` 标 `upgrade`，不再展示后 402），静态表同步为现行的 `M4` / `M3.1-Flash` / `M3`；③ 额度改为 `token_plan_credit` 取 `sk-cp-` 计划 key → `/v1/token_plan/remains`，旧 `coding_plan/remains` 兜底，免费账号回落 `get_membership_info.op_credit_summary.total_remaining_amount`（`token_plan_credit` 的 `total_credits` 对免费号恒为 0），不再一律判「无法获取」；④ 账号身份改读 `data.userInfo.{userID,name,realUserID}`，`account_id` 不再恒为空，登录昵称用上游 `name`（缺失用打码手机号/账号 id），凭证列表不再清一色「MiniMax Code」；⑤ **签到必须带数字 `realUserID`**：此前 query 传短 `userID`（登录早期甚至传空串），上游照回 200 但发放落到别处，症状是「签到成功、积分账本里没有这笔」，`claim_result` 缺失时也不再当成功；⑥ 额度新增积分账本 `credit/details`（逐笔剩余 + 到期，生成到期阶梯）作为免费账号的首选来源，会员汇总降为兜底。
- Gemini 原生出口 `/v1beta/*` 与 `GET /v1beta/openai/models` 别名此前不产生请求访问日志行（前缀表漏了 `v1beta/`），现与 `/api`、`/v1`、`/anthropic` 一致记录（COD-140）。
- 账号级风控（`restricted`）在**冷却期内**的重复命中不再升级退避：同一批在途请求的迟到响应（实测 2026-12-08 21:08:52 小浣熊 055920 首撞 200109 写入 3h，一个 61s 后才回来的并发请求把 `err_count` 从 1 抬到 2 → 6h）和人工强制恢复后的重放会把一次命中链越拖越长；现在只保留原冷却（上游点名更晚的恢复时刻仍可延长），冷却到期后的再次命中才按次数翻倍。
- 统计页两块失败数据不可对账：失败趋势（`/api/stats/error-trend`）读永久小时汇总、含 `client_disconnect`（客户端断连），失败归因排行剔除并单列，趋势图上的失败数减排行必然出现无法解释的差值。趋势响应现附加窗口内 `client_disconnect` 合计与 `error_types[].non_upstream` 标记（既有字段不变），历史小时行不过滤不删除，`failures − client_disconnect` 即排行口径；README / TECHNICAL 补口径差异与 24h vs 7d 默认窗口说明（COD-146）。
- SPA 兜底路由的写方法前缀补齐 `v1beta`：`POST/PUT/PATCH/DELETE /v1beta`（无尾斜杠）不再落回 SPA 返回 200 + HTML，与 GET `/v1beta`、任意方法 `/v1beta/` 统一回 JSON 404。
- `scripts/purge_failure_stats.py --days` 的预览与 `--apply` 存在秒级漂移：预览、`hour_range`、`delete_groups` 各自采一次 `time.time()`，挂在秒边界上的失败明细会「预览命中却没删」或「没预览到却删了」。现在 `main()` 入口只取一次 `now = int(time.time())` 并显式传给 `failure_groups` / `hour_range` / `delete_groups`（三者不再有 `now=None` 隐式采样），两条路径都打印该 `now` 与命中条数（`--apply` 额外打印「预览命中 N 条」）供人工核对；窗口取整口径、CLI 参数与 SQL 不变（COD-152）。

## [0.16.0] - 2026-12-08

### Added

- Anthropic 兼容链路的 `/anthropic` 前缀别名：`/anthropic/v1/messages`、`/anthropic/v1/messages/count_tokens` 复用同一 handler，与既有 `/anthropic/v1/models` 同前缀；`ANTHROPIC_BASE_URL` 指 `.../anthropic` 时列模型、发消息、计 token 全通，根路径 `/v1/*` 行为不变。`/anthropic/*` 同时纳入 SPA 的 JSON 404 前缀与请求访问日志（拼错端点不再回 200 HTML）。
- 新增 `POST /v1/responses/compact` 路由（鉴权同 `/v1/responses`）：本服务不做服务端压缩，命中后返回可读 400 `invalid_request`（提示客户端侧压缩或改用 `/v1/responses`），不再裸 404；该路径早退，不选号、不占凭证、不写统计、不参与冷却。
- 新增 `GET /v1beta/openai/models`（Gemini 的 OpenAI 兼容别名，与 new-api 同款）：`base_url` 指向 `/v1beta/openai` 时 SDK 列模型不再 404，返回体与 `/v1/models` 一字不差（复用 `serve_models`），鉴权额外收 `x-api-key`。
- 新增第 13 个内置渠道 `opencode_go`（OpenCode Go 订阅档）：与 `zen` 同厂不同套餐，自带客户端与模型目录（`/inference/go`），三协议（OpenAI / Anthropic / Gemini）可选出站，必带 `x-opencode-session`，`401` 按真实 key 口径判 `DEAD`。
- 新增 `POST /v1/alpha/search`（OpenAI Alpha Search / new-api `RelayFormatOpenAIAlphaSearch` 形状）：复用 `/v1/tools/search` 同一条检索实现与配额口径，入参同时接受 Codex CLI 真实请求体 `{"commands":{"search_query":[{"q":"…"}]}}`（对象非数组，`settings.filters` 的 allowed/blocked domains 也透传） 与本仓原生 `{query}`；响应补 `results[].text`，`output` 为拼好的字符串（Codex 要求字符串而非数组），Codex CLI 的独立检索端点不再 404 / 400；一次性 JSON，不流式。
- 日志页支持按渠道 / 账号筛选，排障不再只能全表 grep。
- Anthropic 出口提供 `anthropic/<channel>/<model>` 合成模型列表，客户端可直接点名渠道模型。
- `generic` 渠道的 `GENERIC_CHANNELS` 条目支持可选协议后缀 `名字=端点#anthropic`：出站改打 Anthropic 原生 `/v1/messages`（`x-api-key` + `anthropic-version`），接 MiniMax M Plan、Command Code 这类只给 Anthropic 出口的官方套餐；无后缀行为不变，未知后缀启动即报错。
- 登录限流新增跨 IP 的用户名维度窗口，换 IP 撞库同样受控。
- 发布镜像改为 `amd64` + `arm64` 多架构构建。
- 新增本变更日志与 Release 正文生成，发布时附带可读的变更摘要。
- 凭证批量运维新增 `growth`（成长中心）动作：多号一键领取，出网调用受 `BATCH_CONCURRENCY` 约束；不可逆子动作（盲盒 / 兑换 / 补登）默认跳过，需显式 `allow_irreversible=true`。
- 统计护栏（COD-106）：`error_type` 落到白名单 `CONTROLLED_ERROR_TYPES` 之外时记一条 `warning`（按 `(provider, value)` 每进程去重，带上原值），并新增 pytest 静态扫描断言 `src/` 下 `error_type=` 字面量 ⊆ 白名单——拼错枚举词不再静默降级成「失败（无类型）」。

### Changed

- 小浣熊 `200109` 账号级风控的冷却下界由 4h 改为 3h（`200108` 仍由 provider 附带的 12h 恢复时刻抬高，封顶 24h 不变）：2026-12-07 实测同一出口下 2h33m 仍回 `200109`、3h21m 已恢复，4h 偏保守而 2.5h 不够。
- Copilot 额度缺失改判「未知」，不再用 completions 兜底估算。
- `cache_control` 透传覆盖口径修正：`PROPOSAL.md` §7.1 改成「渠道 / 样本模型 / 结论 / 依据命令 / 日期」四列一表，三态（已验 / 无法验证 / 不验）措辞统一；zen 的 `403 FreeTierError` 与 officeace / raccoon / lingxi 的「探针环境无凭证」都写明为**无法验证**而非未验证。探针 `scripts/probe_cache_control.py` 补 officeace / raccoon / lingxi 三条路径（与 `main.py` 同源走子模块导入）、输出结构化结论字段（`channel` / `model` / `passthrough` / `failure` / `exit_code`），`false` 仅在 `--plain` 对照成功时成立（plain 也失败归 `unknown`，不把上游门禁记成透传失败）；改为默认干跑（真实出站需显式 `--real-upstream`，干跑不读配置也不看凭证），缺凭证 / 缺 `APP_SECRET` / 库未建表都只打一行可读原因不打堆栈，退出码与三态同构（0 / 1 / 2）。「多 IP 同 Key」告警因不采集客户端 IP 写入非目标。
- 运维：新增 `scripts/watchdog.sh` 可用性看门狗（容器缺失超 90s 自动 `up -d`），日志写 `<repo>/logs/watchdog.log`；脚本每次写日志前超过 5 MiB 就原子自截断（保留末 2000 行做上下文，仍超阈值则按字节封顶到 5 MiB 并对齐整行），`deploy/logrotate/coding2api` 同时新增 `logs/watchdog.log` 的 `copytruncate` 段（`size 5M`、`rotate 3`），宿主没装 logrotate 时也不会有无限增长的日志。

### Fixed

- 统一 `APP_BIND_ADDR` 口径：`docker-compose.public.yml` 注释、`.env.example`、README / README.en 都写明「容器内监听固定 `HOST=0.0.0.0`，宿主侧暴露面只由 `ports` 映射的 `APP_BIND_ADDR` 决定（默认 `127.0.0.1`）」，替换掉原先「必须填 LAN IP，不要写 0.0.0.0」与「容器内必须 0.0.0.0」两套互斥说法（COD-130）。
- 出站前清洗 tools 里含 NUL 码位或编不过的 `pattern`：只丢该字段（工具保留），不再让整个 tools 数组被上游 11133/11129 否掉（COD-110）。
- Qoder 业务端点按凭证区域（realm）选 openapi 主机，国际版每日 100 Credits 签到与国内走同一套流程。
- 懒加载 chunk 失效后自动整页刷新一次（同会话限流），发版后不再白屏。
- 删除 GitHub 图标失效的尺寸属性，图标恢复正常渲染。
- `/anthropic/v1/models` 被 `limit` 截断时 `has_more` 不再恒为 `false`，改为按截断前总数判定（仍不做游标分页，`after_id` / `before_id` 继续忽略）。

## [0.15.1] - 2026-11-27

### Added

- 多协议出口：`/v1/chat/completions`、`/v1/completions`、`/v1/responses`、`/v1/messages`、`/v1beta/models/*`、`/v1/embeddings`、`/v1/tools/search`、`/v1/fetch`。
- 公共凭证池：`admin` 维护、全员共享、`APP_SECRET` 加密入库，支持设备码 / OAuth 登录、额度探测、token 预刷新。
- 三角色权限（`admin` / `operator` / `viewer`）与一次性激活、首登改密、改角色 / 停用即时吊销会话。
- 脱敏用量统计：明细 45 天、小时汇总永久，按人 / 渠道 / 模型 / 凭证可视化，月度账单 CSV / JSONL 导出。
- 成长中心（仅 CodeBuddy）：领礼、派 Buddy、任务奖、断登补登、连登兑换、开盲盒。

### Changed

- 模型列表按可用凭证动态加载，无凭证渠道不再出现幽灵模型。
- 扁平模型名调度顺序：免费渠道 → 在途最少 → 到期额度 → 健康度 / 分级冷却 → 同 id 稳定排序。

### Fixed

- 坏 `arguments` 一律 fail-closed，不再透传非法工具调用。
- `11134` 过载按排队语义处理，不惩罚账号。
- 全池耗尽返回 503 并带 `Retry-After` 与池子成因拆解。

### Security

- 登录限流、CSRF、请求体上限、Host 白名单；可选出站脱敏（`PRIVACY_RULES`）。
- 登录与写操作留审计，凭证加密存储。

[Unreleased]: https://github.com/RobbsLuo/Coding2API/compare/v0.18.2...HEAD
[0.18.2]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.18.2
[0.18.1]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.18.1
[0.18.0]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.18.0
[0.17.0]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.17.0
[0.16.0]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.16.0
[0.15.1]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.15.1
