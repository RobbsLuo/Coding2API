# Coding2API 设计文档

> 结论：全部内置渠道（见 `KNOWN_PROVIDERS`，generic 不计入；CodeBuddy / WorkBuddy Code 国内 / 国际、TRAE SOLO、OpenCode Zen、OpenCode Go、Kilo、Qoder、CodeArts、OfficeAce、小浣熊、灵犀、GitHub Copilot、Qwen Code、MiniMax Code）与可选通用上游（`generic`，含 `GENERIC_CHANNELS` 多实例）统一为一条 OpenAI 兼容出口，公共凭证池 + 统一模型名 + 自动调度 + 按人用量统计；实现见 [TECHNICAL.md](TECHNICAL.md)，使用与部署见 [README.md](README.md)。
>
> 渠道更名：CodeBuddy 于 2026-12-14 官方改名 **WorkBuddy Code**（5.0 于 12-15 发布）；**provider id 不变**，仍为 `codebuddy` / `codebuddy_intl`（DB / 配置向后兼容），下文的 `codebuddy` 即指该渠道。

本文只记仍成立的目标、上游事实、架构与约束。

## 1. 目标与非目标

**目标**：单一 OpenAI 兼容出口挂全部内置渠道与可选通用上游；`模型@渠道` 精确指定；凭证 admin 集中维护、全员共享；调度器自动挑健康号，上游死亡自动冷却；按人统计用量与估算成本。

**非目标（硬边界）**：

- 不做按 token 的计量计费——上游订阅制，成本不随 token 线性增长；Key / 用户级配额只是可选旁路治理，默认全关、判定异常放行，**不是安全边界**。
- 不做通用 provider 网关——硬编码内置渠道 + 一个可选的通用标准端点渠道 `generic`（部署者填 base_url）；窄的海外 / IDE 系渠道按 §8 的优先级**逐条显式接入**，不做「任意 provider」抽象，也不引入 gRPC / protobuf / 客户端侧车。
- 不做**上游积分 → 货币**换算——各渠道积分互不通用，分开记流水；成本只按刊例价估算，USD 落库并按可配汇率另记 CNY 展示值。
- 不做数据迁移、自更新、mTLS；不做管理台与端口的 IP 限制（交给反向代理）；不做全量请求审计。
- 不做**「多 IP 同 Key」告警**——本仓请求面不落库客户端 IP（隐私取向，越权定位与跨会话关联都从「不采集」处断掉），因此该告警规则缺少数据源，不补采集、不实现。将来若要做，须另开 issue 单独立项评估 IP 采集的合规成本。
- 不做 **images / audio / rerank / video / realtime** 出口——本轮只补 `/v1/embeddings`（RAG / 知识库客户端的第一个必需端点），其余模态的模型即使在上游清单里也不注册、不展示，留给后续 issue。**（2026-12-10 已定论：images / video 不做。免费档实测 `POST /zen/v1/images/generations` 与 `/zen/v1/videos/generations` 均 HTTP 404（无该路由、回包无 `data[]`），证据见 `scripts/probe_image_video_export.py --real-upstream` 与扫描文档 P2-12 / P2-13。）**

## 2. 上游事实与协议要点

| 渠道 | 协议 / 鉴权 | 关键约束 |
|---|---|---|
| `codebuddy` | `POST /v2/chat/completions`，**仅流式**；设备码认证 | `11140` 账号级风控（换号/重登无效）；`6004` / `14003` 模型级；`11102` / `11158` / `14401` 负缓存；`11129` schema 拒收；`11115` 上下文超限；`11134` 供应商过载 → QUEUE；`14018` / `1005` 额度耗尽；`11101` + `unsupported content type` 首遇即 INVALID（跳过该上游、不冷却、不换号）；出站 CLI 版本 `CODEBUDDY_CLI_VERSION`（默认 2.190.0，可回退 2.107.0） |
| `codebuddy_intl` | 同协议、独立账号体系 | 首条必须 system（否则 `400/11128`）；出站指纹对齐官方 CLI（`CODEBUDDY_INTL_CLI_VERSION`，默认 2.190.0）；签到已启用（上游 5.12.5 实测 `active=true` / `credit=25`，2026-12-17 复核），成长中心仍关闭 |
| `trae` | `POST /api/agent/v3/create_agent_task`（默认，官方客户端加密通道；旧 `llm_utils_chat` 已全量 403 仅作回退），仅流式 | 签到须回查积分到账；`1005` / `4008` → CREDIT；`4001` 参数 / 模型不可用；`4011` 端点级限流（整条通路对调用方限流，零账号惩罚、跳过该渠道）；`create_agent_task` 缺 `X-Helios`/`X-Medusa` 或 `available_tool_list` < 10 条 → 403 `access_rejected [U002]`；两键 `max_tokens` 都不生效 |
| `qoder` | 私有 COSY 签名 + 信封 SSE | 保活帧 `body:"null"` 必须跳过；节点故障包成 400 → MODEL；401 一律 DEAD、403 多数 SOFT；排队信号写凭证短冷却（`cooling_kind=queue`） |
| `codearts` | `SDK-HMAC-SHA256` + DPoP | refresh_token 一次性且与 `client_id` + 私钥绑定；并发 3 会话（`TM.00001041`）；`001001020` 非多模态 → CAPABILITY；`TM.000010051` 无模型权限 → (账号,模型) 负缓存；`81011` 内容安全拒答 → `content_rejected`（不冷却、不重试）；图片 base64 累计 >9.5 MiB 本地 400；额度＝积分 |
| `officeace` | 聊天 Basic 不过期 / 控制面 V11+SDK 双签名约 2h | 限流走伪 200；`81004` / `81009` 模型级；`max_tokens` 需改写 |
| `raccoon` | 标准 OpenAI + 网页会话 JWT | 未知模型静默回落默认 → 双层校验；`429 user_model_rate_limited` → CONCURRENCY；`200108` / `200109` 账号级风控 → RESTRICTED（换号换模型无效）；缺 `x-client-device-id` 回 `100002 params_invalid_error`、会话不可信回 `400 200811 device_bind_required`；聊天不带设备头会被判「非官方客户端」风控；Kimi-K3（规范化分段匹配，子串不误伤）采样约束：`top_p`→0.95、`presence_penalty` / `frequency_penalty`→0，仅显式提供时改写 |
| `lingxi` | WPS `wps_sid` cookie，一次对话三条请求 | 按 run 计费 → 缓存 1h；`usage.total_tokens` 是上下文大小需自算 |
| `zen` / `kilo` | 标准 OpenAI，虚拟凭证 | zen 需门禁伪装（UA / session / tools），充值后可落 Console API Key 切付费档（单槽覆盖）；清单只取 `type=chat`，免费判定 = `-free` 后缀或零价；kilo 有 `isFree` 无需探活 |
| `generic` | 标准 OpenAI，部署者自己的 key | 401/403 → `DEAD`（与 zen / kilo 相反） |

**跨渠道事实**：

- **reasoning 客户端给什么透传什么**；`reasoning_effort` 缺失补 `medium`（不发则 CB 把思考写进 `delta.content`）。三项可选机制（`REASONING_EFFORT_MAP` / `ANTHROPIC_THINKING_EFFORTS` / `FORCE_DISABLE_THINKING`）默认全关，全关行为逐字节不变。
- **输出上限键名不对称**：CB 只认 `max_tokens`、TRAE 两键都不生效——不做键映射。
- **图片能力标志不可信**：入站统一归一 `image_url`，**不做模型能力门禁**，能否识图交上游裁决。
- **登录三轨**：`poll`（CB / Qoder / OfficeAce）、`callback`（TRAE 302 回 `/authorize`）、`paste`（CodeArts 本机回环监听不到）。同一账号重登按稳定身份**就地合并**，不新增重复行（重复行会绕过节流与统计口径）。
- **积分语义不同**：CB 有周期重置，TRAE / CodeArts / 灵犀各自权益包独立到期 → 健康分统一百分比，到期阶梯按渠道落库。

## 3. 架构决策

### 3.1 三平面单进程

一个 FastAPI 进程内三平面，共享同一份 SQLite（WAL + `busy_timeout=30000`）与 Provider 客户端：

- **请求面**（API Key 鉴权）：`/v1/chat/completions` · `/v1/completions` · `/v1/responses` · `/v1/messages` · `/v1/embeddings` · `/v1/models` · `/v1/user/balance` → 协议层 → 执行引擎 → 中立事件流 → 内置渠道 Provider（向量只走实现了 `create_embeddings` 的渠道）。
- **管理面**（会话 Cookie + RBAC）：React 管理台 → `/api/*`。
- **后台面**（无 HTTP 入口，`TaskRunner` 起 14 类循环）：额度探测、token 预刷新、签到、成长、活跃上报、明细清理、备份、模型列表兜底刷新、OpenRouter 目录刷新、模型探活、运维告警、上游状态聚合、OTLP 导出、缓存命中率校准。

**为什么这样切**：请求面无状态、可并发，不知「人」是谁（只认 Key 归属用户）；两鉴权面互不替代（Key 进不了管理台，Cookie 进不了 `/v1`）；后台面与请求面共用 Provider 与节流器——风控按最小间隔生效，不能各发各的；三面共享一份 SQLite，升级只重启一个进程。

### 3.2 Provider 边界与会话粘性

Provider 只管上游私有部分（发请求、解析事件、分类错误、凭证生命周期、额度探测）；调度、冷却、重试、统计全在共享引擎。接口三类：凭证生命周期、`probe_quota`、执行与分类。

**chat 出站剥离客户端侧提示键**：`store` / `prompt_cache_retention` 仅剥顶层（`provider.base.strip_client_hint_fields`），嵌套对象不动，不加开关。**会话粘性三级**：body 显式键（`conversation_id` / `prompt_cache_key`）> 请求头（`x-session-id` 族，须匹配 `[A-Za-z0-9._:-]{1,128}`）> 消息增量前缀指纹。头夹中间：body 最精确，头比指纹可靠；头值掺 `username` 再哈希，否则可猜头值占用别人账号；带 `user_id` 时不派生前缀兜底键（同用户并行对话前缀可能相同）。**请求级错误（`REQUEST` / `CONTEXT` / `NETWORK`）换号后不重绑**——上游前缀缓存按账号隔离，误重绑会让命中率从 97–99% 掉到 0–12%。

### 3.3 调度与冷却

选号顺序：**手动 pin**（绝对过滤，不是同档提权）→ **免费优先**（`credit_rate == 0`，`None` 不算免费；x0 会被实测扣费校准）→ **在途最少**（并发拆分，静态指标会全压同一个号）→ **到期额度两级**（36h 主窗口，7 天次窗口）→ **健康度三态**（`known > unknown > exhausted`，探测失败算 0 分会让其永远轮不到）→ **延迟档（可选，默认关）** → 剩余积分 → `credential_id` 稳定。

**延迟档**（`LATENCY_ROUTING_ENABLED`，默认 false）：同健康档同分内按最近窗口内 **p50 延迟升序**，只读 `usage_events` 已有的 `latency_ms`（仅 `ok=1` 成功行），按模型 + 凭证聚合（`src/engine/latency.py`），窗口 `LATENCY_WINDOW_SECONDS`（默认 1800）与样本阈值 `LATENCY_MIN_SAMPLES`（默认 5）可热更；样本不足视为无数据、排在有样本之后，`credential_id` 仍为最终兜底；聚合结果 30s 进程内缓存。关闭时排序键逐字节不变。

**成本档**（`COST_ROUTING_ENABLED`，默认 false）：同健康档同分内、在延迟档之前按**最近窗口内实测单位价升序**（便宜者优先），只读 `usage_events` 已有的 `cost_usd` 与 token 列（仅 `ok=1` 成功行），按模型 + 凭证聚合（`src/engine/cost.py`），单位价 = Σ`cost_usd` / Σ(`input_tokens` + `output_tokens`)；窗口、样本阈值、30s 缓存与延迟档常量对齐，样本不足视为无数据、排在有数据之后，`credential_id` 仍为最终兜底。不改 `estimate_cost_usd` 计价口径、不做积分换算；关闭时排序键逐字节不变。

**冷却必须分两层**：`429 + 6004` 是「此模型在当前账号用超」，`400/404 + 11102` 是「当前账号没此模型」；一律记账号级 → 一次模型级限流踢掉整号。故账号级写 `cooling_until`（带来源 `cooling_kind`，`revive` 默认保留上游点名的限流 / 额度类），模型级另建 `credential_model_cooldowns`；账号级冷却出现时清该凭证模型级条目，防「切模型」绕过。

时长：`PLAN` 12h、`SOFT` 60s、`OTHER` 连续 3 次→10m、`MODEL` 10m 起翻倍封顶 2h、`BLOCKED` 6h 起封顶 24h、`CONCURRENCY` 首枪 60s 且同一命中链才翻倍（封顶默认 5min / raccoon 30min）、`CREDIT` 到次日 04:00、`RESTRICTED` 2h 起按命中次数翻倍（封顶 7 天；同渠道窗口内第二个不同凭证再中招 → 该渠道整体 24h；raccoon 单独一档 3h 起、24h 封顶；只有冷却到期后的再次命中才升级，冷却期内的重复命中不升级、不重置）、`ENDPOINT` 零凭证动作（TRAE `llm_utils_chat` 的 `4011` 是整条通路对调用方限流，不是账号问题：不冷却、不累计，命中即跳过该渠道——见 issue #205），另按端点进程内背压 60s 起翻倍、封顶 5min，窗口内调度直接跳过该渠道、`UPSTREAM_SERVER` 零动作（CodeBuddy 裸 500/502/503 无业务码：只换号、不调 `note_error`、不冷却不累计）。**上游点名的恢复时刻优先于常量**：`Retry-After` 或正文 `reset at … UTC+8` 解析后钳在 `[now + 常量, now + 24h]`；CB `429+6004` 头缺失时只能读正文。

**传输层失败归 SOFT**：`httpx.TransportError`、`ssl.SSLError`、`UpstreamTransportError` 统一在 `executor._classify` 兜住；不泛化到 `OSError`，`ssl.SSLError` 必须单列（否则逃成 `internal_error`：不换号、不冷却、统计零痕迹）。

**「窗口内积分总量」而非单一到期日**：CB 额度是几十个各自到期的小包，只存一个日期没有区分度；落库到期阶梯 `[(到期 epoch, 包剩余积分)]`，过滤 `end > now` 且排除已用完，两级窗口才够区分。展示用 `quota_packages` 与调度用 `quota_expiry_ladder` 分开存。

### 3.4 模型名与出口

三字段派生：**原代号**（`raw_id`，转发时经别名表换回，永不改动）、**归一键**（合并键 / 对外 id）、**展示名**。`/v1/models` 的 `id` 一律归一键，原代号进 `by_provider.{渠道}.raw_id`；同模型异名由 `MODEL_SYNONYMS` 收敛，只登记人工核实；渠道层另有「只改展示名、不改 raw id」的收敛（CodeArts 只挂 `deepseek-v4.1-flash-1017` → 展示名收敛成 `deepseek-v4.1-flash`，转发仍发 `-1017`）；聚合身份键删掉多余分隔符（`-` / `_` / `.` / 空白）后比较（`hy4flash` = `hy4-flash`、`kimi-k3-1-pro` = `kimi-k3.1-pro`），等价写法都登记进别名表，对外 id 保留原写法；哨兵名（`auto` / `default`）不跨渠道合并。

中性事件层（`EventKind`：`content` / `reasoning` / `tool_calls` / `usage` / `finish` / `error`）之上挂三个出口适配器：OpenAI chat、Responses（Codex CLI）、Anthropic Messages（Claude Code）。**入口语义收口**：`response_format` 只放行 `text` / `json_object` / `json_schema`；Anthropic `cache_control` 默认原样透传，只校验结构，无标记时映射逐字节不变。

三个出口的共性口径：① 错误信封按路径选——`/v1/messages`（含 `/anthropic` 别名）非流式 HTTP 错误回 Anthropic 形状 `{"type":"error","error":{…}}`，其余出口与管理端点保持 OpenAI 信封；② 终止帧在收到 FINISH 后挂起，等上游 EOF / `finish()` 用最新 usage 收尾，`finish` 后才到的仅含 usage 尾块不丢；③ thinking token 由 `output_tokens_details.thinking_tokens` 计入 `Usage.reasoning_tokens`，Anthropic 出口回写 `thinking_tokens`、OpenAI 出口仍输出 `reasoning_tokens`。Responses 侧另有 `custom` 工具（Codex `apply_patch` 等 freeform）桥接为单参数 `{input: string}` 的 function，历史 `custom_tool_call` / `custom_tool_call_output` 可回放、出口按本请求名单还原，连续 `reasoning` / assistant 消息 / 工具调用合并成同一条 assistant 回合。

### 3.5 数据落库边界

- **落库**：调度状态、到期阶梯、签到审计（`checkin_events`）、竞态敏感的凭证状态。重启不丢。
- **进程内**：签到去重、模型列表缓存、任务运行态、迟滞计数——重启归零，**不编造记录**。去重是运行态，与审计日志是两回事。
- **文件**：模型目录 `DATA_DIR/model_catalog.json` 与 `openrouter_catalog.json`（默认 `DATA_DIR=./data`）。
- **脱敏纪律**：不存提示词、回答、请求头、Token、工具参数、原始错误体、会话 ID。唯一例外 `DUMP_REQUEST_BODIES=true`（默认关，有界保留 200 份，不得长期开启）。出站占位符往返（`PRIVACY_PLACEHOLDER_ROUNDTRIP`，默认关）的映射表仅存活于单个请求内存，不落盘、不进日志/统计/审计。
- **schema 变更纪律**：`schema.sql` 只加不改；新增列走幂等补列，删表须同时补删表迁移并升版本（`CREATE TABLE IF NOT EXISTS` 对老库无效，不补删则遗留死表）。

### 3.6 观测与告警口径

- **失败归因按尝试计**：硬失败每次尝试一行，限流 / 额度 / 超时 / 上下文等每次请求一行且类型取最后一次错误的真实归因；`failures − rescued` 是未被救回的失败尝试数。
- **十类告警**：池耗尽、任务连续失败、token 到期、上游错误率、单 Key 用量暴涨、非工作时段请求、预算分层、渠道零成功、签到连续失败、积分/额度包到期。同一 `(规则, 对象)` 一整个告警周期只落一行 / 推一次，确认恢复前不再按静默窗补提醒行（`ALERT_SILENCE_MINUTES` 仅作额外下限，0 关闭抑制）；侧栏告警角标按 `(规则, 对象)` 去重计数。`channel_dead` 绕开错误率被 fallback 稀释，`checkin_failing` 绕开「任务跑成功但上游回失败」不计任务失败（按设计需网页端手动领取的 `manual_required` 行也不算失败）；`credit_expiring` 读 `quota_expiry_ladder` + `quota_expiry_window_seconds`，按「凭证 + 到期档位」聚合去重（已过期 / 剩余 0 跳过）。
- **上游状态聚合只做解释不做决策**，不进选号与熔断；只存内存不落盘（重启后拿几小时前的「一切正常」比「尚未抓取」更危险）。


## 4. 关键取舍与否决理由

| 决策 | 否决的替代 | 理由 |
|---|---|---|
| 同步 sqlite3 + 手写 SQL | aiosqlite / ORM | 本地微秒级操作，asyncio 封装与 ORM 开销大于收益（十几张表规模） |
| 单进程三平面共享一份 SQLite | 管理面独立服务 | 两面共用执行引擎与仓储；升级只重启一个进程 |
| 双 httpx 客户端 | 单客户端通吃 | 聊天流需 `read=None` 防长流截断，短请求需总超时防悬挂 |
| 账号级 + 模型级两层冷却 | 只记账号级 | 一次模型级限流会踢掉整号 |
| `codebuddy_intl` 独立渠道 | 切 `CODEBUDDY_API_ENDPOINT` | endpoint 是进程级单值，切过去会让存量国内凭证打到国际站（两站账号与额度不通用） |
| Zen / Kilo 用虚拟凭证行 | 每环节加「无凭证 provider」分支 | 调度 / 冷却 / 统计 / 粘性全按 `credentials` 行工作，种一条空凭证代价更小 |
| Zen 注入 `bash` / `read` | 直接报错要求客户端带工具 | 「对上游撒谎、对客户端诚实」：只补缺，有同义工具就改写透传，没有才过滤并收敛 `finish_reason` |
| 三轨 OAuth，`/authorize` 靠会话 + `loginTraceID` 双绑定 | 只靠 Origin / Referer 判同源 | 回调本就跨源 302，`no-referrer` 可绕过 |
| effort 映射默认不做，只 `setdefault` 补 `medium` | 内置渠道默认矩阵 | 未实测即编造；改为默认关闭的三项机制 |
| 批量运维只收已存在的单条动作 | 批量 `refresh` / `delete` | `refresh` 强刷白耗一次性票据；`delete` 需二次确认。批量 `toggle` 传显式 `enabled` 而非取反（混选会让一半号反向） |
| 统计以 `usage_hourly` 为准 | 全部读明细 | 小时汇总永久、明细 45 天（`RETENTION_DAYS`）；代价是最近 ≤5 分钟未汇总不计入 |
| 模型可用性视图读明细、口径单一真源 | 每处各写一份 `error_type` 列表 | 视图要 `error_type`（小时汇总没有），口诀径只存在 `stats.query.FAILURE_ERROR_TYPES`，SQL 按它拼 `IN (?,…)`、接口从同一常量下发，改一处两处同步；`invalid_request` 单出算「请求被拒」（客户端参数错也能刷出来），不算疑似下线 |
| 成本估算为下限 | 拿 0 冒充免费 / 猜价 | 匹配不到价表或未上报输入 token 就不计，`null` 显示 `—` |
| 缓存写入（Anthropic `cache_creation_input_tokens`）单列并单独计价 | 并入全价 input / 用 1.25 倍系数硬编码 | 内部 `Usage.cache_creation_tokens` 与落库列同名，成本按价表 `cache_write` 单价算；价表缺该项时回落该模型 `input` 单价（不编系数）。上游不报就记 NULL / 0，不按 cached 比例推算；历史明细不回溯重算 |
| TRAE 不报缓存时用可校准假定命中率（默认 0.95）估算积分，报表仍记 NULL | 把未上报当 0 / 直接标 0 命中 | 上游 2026-10 起 `cache_read_input_tokens` 恒 0 但缓存折扣仍生效；当 0 会把成本高估约一倍。比例由后台任务用 `credit_events` 余额差对 token 反解回写，既有实测依据又能随上游调价自愈 |
| 批量审计只记一条汇总 | 逐条审计 | 50 个号是一次操作、一个意图；例外是批量签到——汇总单列 `credential.batch_checkin`（仅本批至少一个成功时写，COD-228），真正执行重置的渠道另逐条落 `credential.reset_checkin_attempts`（含 actor 与凭证 id，COD-190/COD-204），计数没清到只能逐个观测；没重置钩子的渠道只留汇总，不伪造重置语义（COD-205） |
| 窄屏表格卡片化改样式不改 DOM | 按视口渲染两套 JSX | 页面测试按 testid 断言，DOM 一变换语义就没了 |
| 凭证页一个渠道一个组，后端不拆行 | 每条 token 一行 | `refresh_token` 一次性且绑定 `client_id` + DPoP 私钥，拆行会二次刷新并烧票 |
| 登录后只对 officeAce 额外校验聊天凭据；`toggle enabled=true` 一并清硬禁用 | 所有渠道都在登录后探聊天 / 让启用与恢复严格分离 | officeAce 的额度/签到走控制面（临时 AK/SK）、聊天走不可续期的网关 Basic key，额度探测通过会掩盖网关 401；其他渠道登录下发的就是聊天凭据。硬禁用与软开关分两列易留 `enabled=1` 且 `disabled=1` 僵尸态，启用需让两列自洽（冷却仍归「恢复」） |
| 流式空闲超时按模型覆盖（`MODEL_IDLE_TIMEOUT_SECONDS`，JSON 映射 `model`/`model|effort` → 秒，≤3600） | 仅全局单值 | 慢模型与快模型共用阈值，调大全局拖慢故障发现；覆盖表热更、`model|effort` 优先、脏项忽略告警 | 新增热更项与 `engine/idle_timeout.py`；默认空表行为不变，不允许客户端按请求指定 |
| 响应缓存只做精确匹配、默认关闭、命中即免单 | LiteLLM 式 exact + semantic cache 全开 | 免费额度池里重复 prompt 确实白烧配额，但语义缓存判错就是把 A 的回答给 B（含 system prompt 里的私有上下文，且 B 的统计记成命中而没真实调用）；故只做同 Key + 同模型 + 同请求体的精确缓存，键含 API Key id，不跨凭证/跨用户共享，带工具调用与已出首帧的流式响应不缓存。命中行记 `error_type=cache_hit`、token/credit/成本留 NULL——上游没被调用就不该进账单与 Key 配额（`usage_events.cache_hit` / `usage_hourly.cache_hits` 只用于数命中率）。默认关，由管理台开关 + TTL + 容量控制 |
| 内置检索工具独立出口 | 只在 Responses 里映射 `web_search` | 先有可直连的出口（`/v1/tools/search` + `/v1/fetch`），再把 Responses 的 `web_search` 托管工具接到同一条能力上（已完成：网关代执行 + `web_search_call` 回填 + COD-335 工具计量：每次实际检索写一条 `usage_events` 工具行，`usage_hourly`/`usage_hourly_dim` 汇总 `tool_calls`/`tool_ok_count`，响应 `usage.tool_usage.web_search.num_requests` 对齐 OpenAI 口径）；`/v1/alpha/search` 提供 new-api `RelayFormatOpenAIAlphaSearch` 形状的薄适配（复用同一条实现，补 `text` / `output` 字段别名） |

## 5. 安全边界（审查结论）

| 面 | 结论 |
|---|---|
| 上游端点 | 各渠道独立 `*_ALLOWED_ENDPOINTS`；CB 国际白名单**刻意不含国内站**（只校验「在名单里」不够，Token 会照样跨站发）；TRAE `apiHost` 用户可控 → 导入按白名单拒；`generic` 非回环强制 https（明文 http 只允许回环，防 API key 在链路上裸奔）；officeAce `model_base_url` **出口按 DNS 复核**（每个解析结果过 SSRF 黑名单，解析失败按阻断）——它带的是不过期的 Basic 凭证 |
| 凭证加密 | Fernet + `APP_SECRET`（**建议 ≥32 字符随机串**，低于 16 或低熵/已知占位值拒启动）；**丢失 = 凭证全部不可解**；确需换钥用 `scripts/rotate_app_secret.py` 全解后单事务重加密（停机 + 备份，运行中持锁拒绝）；解密失败给可行动错误码，批处理路径跳过该凭证 |
| API Key | 仅存摘要，明文只回显一次；渠道绑定保持勾选顺序且上限 128 条 / 单条 128 字符（与模型白名单同一常量）；可限渠道 / IP（默认不信 `X-Forwarded-For`，仅 `TRUST_PROXY=true` 取最后一个，且 `TRUSTED_PROXIES` 非空时只对名单内对端解析）/ 模型（无法判定时 fail closed；白名单按条目任一别名判定，列表与调用同口径）/ 到期；发删与导出都进审计；`daily_cost_usd` 在存在无价请求时 fail closed（量不出成本就不声称有配额） |
| 用户级策略 | 会话 Cookie 只回答「你是谁」，Playground 是免 Key 直连 → 模型白名单与配额必须落在人身上，否则 viewer 用 Cookie 就能绕过 Key 的限制；Playground 的模型列表也按用户白名单裁剪（列表侧不能比调用侧更宽） |
| kill switch | 拦在鉴权依赖而非各端点（新端点不会漏拦）；管理台与登录保持可用（否则开了就关不上） |
| 会话 | `SameSite=Lax` + 写操作 CSRF；`Secure` 按实际协议（登出删除 Cookie 同属性）；无 Cookie 的写端点也做跨站防护；吊销用 `session_epoch` 自增而非会话表，**登出也 bump**（被窃 Cookie 立即失效，不必等 12h 过期） |
| 登录限流 | IP / 单 IP 用户名 / **跨 IP 用户名**三级固定窗口 + PBKDF2 并发上限；跨 IP 用户名窗口（同一用户名 10 分钟内失败 20 次即锁该用户名，不锁全局，防换 IP 低速爆破）与 `max_per_user=5/60s` 并存，用户名键统一 `strip+lower`；全局窗口仅观测不拒绝；**回环只在没有 `X-Forwarded-For` 时豁免**（反代回源的对端恒为 127.0.0.1，无条件豁免会让 IP 维度全废） |
| 错误与日志 | 错误响应不回流上游正文；未匹配 `/api`、`/v1` 返回 JSON 404（任何方法）；`ClientDisconnect` → 499；日志页 `redact_or_drop` 整行过滤，宁可漏一条也不把凭证推进浏览器；日志落库走**有界队列 + 后台线程**（队列满即丢，绝不在事件循环上抢写锁）；`log_events` 带 `provider` / `credential_id` 两列归因（写入时从请求上下文带出，`/api/logs` 可按其精确筛选，与其余条件 AND；历史行与无上下文日志为 NULL ＝ 未标注，不回溯、不建外键——凭证删除后保留原 id 供追责） |
| 输入 | 请求体上限（登录 8KB / 备份恢复 512MB / 其余 16MB）；备份上传**流式落盘**（不把 512MB 读进内存）；拒绝越界数值与 `NaN` / `Infinity`（含 `1e999`）；SSE 单行 / 单帧缓冲有界；非 2xx 错误体与短接口成功体都有界读取 |
| 观测出口 | `/metrics` 在 `METRICS_TOKEN` 留空时**只放行回环对端**；公网入口模板（Caddy / nginx）另已摘除该路径 |
| 热更 | 写入即校验（float 拒 NaN/±inf、长度上限）；webhook 只接受 `http(s)` 且做 SSRF 校验（写入期 + 投递前按 DNS 复核） |

**明确不做**：mTLS；管理台与端口的 IP 限制（交给反向代理）；全量请求审计。

## 6. 风险清单

| 风险 | 等级 | 对策 |
|---|---|---|
| CB 协议复杂度高 | 高 | 先 bearer-only 跑通再补 OAuth；不可逆动作用配置开关总控 |
| 上游 SSE / 私有协议变更 | 中 | 样本存 fixture 做契约测试；解析失败不静默（`UpstreamProtocolViolation`） |
| 模型 ID 撞车导致路由错误 | 中 | 扁平名 + 归一键合并 + 健康度路由 + `@渠道`；统计行强制带 provider |
| 未知模型静默回落 | 中 | 发请求前按目录校验 + 流首帧比对回显 `model`（raccoon 实测会回 200 + 默认模型） |
| 上游 credit 不保证可得 | 低 | credit 仅辅助展示；健康度只依赖额度探测接口 |

## 7. 路线图未完成项

- **`generic` 多渠道** ✅：`GENERIC_CHANNELS=名字=端点;…` 每个实例一条独立渠道（独立统计/节流/`@名字`/凭证池），渠道目录由 `engine/model_resolver.ProviderCatalog` 在 `build_app` 装配期构造一次（不可变值，注入各消费点）。
- **Zen 客户端档位**：`ZEN_CLIENT_PROFILE=v2`（复刻官方 2.x 指纹）已实现但默认不切——2026-11-19 上游免费额度耗尽，两档均无法端到端复验，待额度恢复后 A/B。
- **Responses / Anthropic 出口验证**：契约测试已覆盖 `custom` 工具桥接与 Anthropic 错误信封（见 §3.4），**仍未做真实 Codex CLI / Claude Code 端到端**。
- **内置检索工具**：CodeBuddy 的 `/agenttool/*` 只在国内站确证挂载（`src/provider/codebuddy/tools.py`，解包官方 CLI 2.185.0 得到）；**是否消耗积分：无法核实**——该端点响应不带 `code`/`usage` 字段、账号积分余额只有每日快照粒度，缺少「单次调用 → 余额变化」的可见性，无法把差额归因到检索。国际站是否同样挂载 `/agenttool/*` 同样无法核实（无国际站可用凭证做 200/404 判别）。Responses 的 `web_search` 已接到本仓内置检索（网关代执行，结果以 `web_search_call` 回填），但**未经真实 Codex CLI 端到端**。
- **OpenCode Go 额度探测**：已接入 `GET /inference/go/v1/usage`（`rolling` / `weekly` / `monthly` 三窗口取最紧、非 2xx / 形状不符回落 `probe_failed`），**端点形状来自官方文档，尚未真号验证**。
- **CodeArts 签到之外的活动操作**：未接入。
- **上游状态聚合**：只做解释不做决策，不进选号 / 熔断（不是缺陷，是边界）。

### 7.1 `cache_control` 透传实测覆盖（2026-12-07 口径）

出口映射默认原样透传 `cache_control`（见 §3.4 / TECHNICAL.md §3.8）。上游对未知字段要么忽略、要么严格校验后 4xx，因此按渠道逐条实测，结果只有三态：**已验**（标记被接受）/ **无法验证**（受自身或上游条件限制，不是透传能力问题）/ **不验**（本仓不投）。全节统一用这三个词，不写「未验证」。

探针 `scripts/probe_cache_control.py` 一次跑一家，输出结构化结论字段（`channel` / `model` / `passthrough` / `failure` / `exit_code`），三态直接落在 `passthrough` 上：

| `passthrough` | 含义 | 进程退出码 |
|---|---|---|
| `true` | 上游 200 且有正文，标记被接受 | 0 |
| `false` | 带标记失败而 `--plain` 对照成功 → 失败由标记引起 | 2 |
| `unknown` | 无凭证 / 上游门禁 / 免费层限制 / 探针环境不可用，**无法判定**透传能力 | 1 |

`false` 只有在拿到 `--plain` 对照时才判：plain 也失败说明是渠道本身不可用，归 `unknown`，避免把门禁记成「透传失败」。

| 渠道 | 样本模型 | 结论 | 依据命令 | 日期（UTC） |
|---|---|---|---|---|
| `codebuddy` | `deepseek-v4.1-flash` | 已验：`passthrough=true`，200 有正文 | `uv run python scripts/probe_cache_control.py --provider codebuddy --real-upstream` | 2026-10-17 |
| `codebuddy_intl` | `deepseek-v4.1-flash` | 已验 | 同上，`--provider codebuddy_intl` | 2026-10-17 |
| `trae` | `glm-5.2` | 已验 | 同上，`--provider trae` | 2026-10-17 |
| `qoder` | `qmodel` | 已验 | 同上，`--provider qoder` | 2026-10-17 |
| `codearts` | `Qwen3-VL-235B` | 已验 | 同上，`--provider codearts` | 2026-10-17 |
| `kilo` | `dots-studio/dots-3-note-preview:free` | 已验 | 同上，`--provider kilo` | 2026-10-17 |
| `officeace` | `glm-5` | 无法验证：`passthrough=unknown` + `failure=no_credential:…`（凭证池里没有 officeace 凭证，未发起出站；不是 4xx，不判透传失败） | `uv run python scripts/probe_cache_control.py --provider officeace --real-upstream` | 2026-12-07 |
| `raccoon` | `sn-glm-5-3` | 无法验证：同上 `no_credential`（探针环境不带小浣熊会话 JWT） | 同上，`--provider raccoon` | 2026-12-07 |
| `lingxi` | `kimi-k3` | 无法验证：同上 `no_credential`（灵犀按 run 计费，探针环境不投额度） | 同上，`--provider lingxi` | 2026-12-07 |
| `zen` | `space-bunny-free` | 无法验证：上游免费层出站指纹限制回 `403 FreeTierError`（**非透传能力问题**），不再重跑 | 同上，`--provider zen` | 2026-10-17 |

补验方式（有凭证时）：在部署环境跑上表「依据命令」，把每行 `passthrough` / `failure` / `exit_code` 回填本表即可——三家 Provider 与 `main.py` 走同一子模块导入（`src/provider/raccoon/client.py` 等），无需改代码。探针默认**干跑不发请求**（缺 `APP_SECRET` 也能干跑，只打印载荷摘要），真实出站必须显式 `--real-upstream`；缺凭证 / 缺配置 / 库未建表都只输出一行可读原因，不打堆栈。不进 CI（真实出站，手动触发）。

## 8. 渠道面对比与候选接入（COD-31）

> 结论：内置渠道全是国产 CLI 订阅，同类的 one-api / new-api / claude-code-router 覆盖的是 **API-key 厂商**，LiteLLM 只有 `github_copilot` 一家订阅档。本仓在「国产 CLI 订阅」面领先，缺口集中在**海外 / IDE 系订阅**。首批已接两条——`qwen_code`（Qwen Code 订阅 OAuth）与 `copilot`（GitHub Copilot）——**Cursor / Windsurf 明确不接**。

### 8.1 覆盖对照

`✅` 已支持、`—` 无此渠道、`❓` 未取到对端目录（按 README 口径「未见」，待复核）。

| 渠道 | 本仓 | one-api | new-api | LiteLLM | claude-code-router | 形态 |
|---|---|---|---|---|---|---|
| CodeBuddy / WorkBuddy Code 国内 / 国际 | ✅ | — | — | — | — | 私有信封 + 设备码 |
| TRAE SOLO | ✅ | — | — | — | — | 私有 + 签到 |
| OpenCode Zen | ✅ | — | — | — | — | OpenAI 兼容 + 门禁伪装 |
| OpenCode Go | ✅ | — | — | — | — | 三协议（OpenAI / Anthropic / Gemini）+ 会话头 |
| Kilo | ✅ | — | — | — | — | OpenAI 兼容 |
| Qoder | ✅ | — | — | — | — | 私有 COSY 签名 |
| CodeArts | ✅ | — | — | — | — | HMAC + DPoP |
| OfficeAce | ✅ | — | — | — | — | OpenAI 兼容 + 双签名 |
| 小浣熊 | ✅ | — | — | — | — | OpenAI 兼容 + 网页 JWT |
| 灵犀 | ✅ | — | — | — | — | wps_sid cookie |
| MiniMax Code | ✅ | — | — | — | — | Anthropic Messages + 桌面端 OAuth |
| `generic`（标准 OpenAI 端点） | ✅ | ✅ `Custom` | ✅ `Custom` | ✅ `openai` / `custom` | ✅ `openai` / `custom` | OpenAI 兼容 |
| **GitHub Copilot** | ✅ | ❓ | — | ✅ `github_copilot` | ❓ | OpenAI 兼容 + 短期 Copilot token |
| **Cursor** | — | ❓ | — | — | ❓ | 私有 Connect/gRPC + protobuf |
| **Windsurf** | — | ❓ | — | — | ❓ | 私有 Connect + protobuf |
| **Gemini CLI**（免费 OAuth 档） | — | — | — | — | ❓ | 私有 `cloudcode-pa` + 仅流式 |
| **Kiro** | — | ❓ | — | — | ❓ | 私有 JSON 事件流 + 设备码 |
| **Qwen Code**（订阅 OAuth 档） | ✅ | — | — | — | — | OpenAI 兼容 + 设备码 |
| （锚点）Gemini / 通义 API key | ✅ 经 `generic` | ✅ | ✅ `Gemini` / `Ali` | ✅ `gemini` / `dashscope` | ✅ `gemini` / `dashscope` | OpenAI 或原生 REST |

核对口径（2026-12-02）：LiteLLM 取 `model_prices_and_context_window.json` 里 `litellm_provider` 的全部取值（`github_copilot` 在列，无 cursor / windsurf / kiro，`gemini` / `vertex_ai` / `dashscope` 都是 API-key 计费口径，不是 CLI 免费档）；new-api 取 `constant/channel.go` 的 `ChannelType*` 常量（有 `Gemini` / `VertexAi` / `Ali` / `Codex`，无 Copilot / Cursor / Windsurf / Kiro）；one-api 与 claude-code-router 本轮未取到目录文件，记 `❓`。**六条候选里对端已支持的只有 `github_copilot`**——缺口不是本仓独有，而是「订阅制 CLI 渠道」整体没人接。

### 8.2 候选渠道逐条

| 渠道 | 协议形态 | 鉴权 | 浏览器 / 侧车 | 条款风险 | 实测 | 优先级 |
|---|---|---|---|---|---|---|
| GitHub Copilot | `api.githubcopilot.com` OpenAI 兼容（含 `/responses`），需 `Copilot-Integration-Id` + `Editor-Version` 伪装 | GitHub OAuth 设备码 → 短期 Copilot token（约 30min）需预刷新 | 均不需要 | 高：个人订阅不得转售 / 共享 | 已实现（README「GitHub Copilot」） | **已接** |
| Qwen Code | `api.qwen.ai/compatible-mode/v1/chat/completions`（OpenAI 兼容），仅流式 | 设备码 → access / refresh token | 均不需要 | 中：条款禁止自动化 / 共享，但生态成熟 | 已实现（README「Qwen Code」） | **已接** |
| MiniMax Code | `{region}/mavis/api/v1/llm/v1/messages`（标准 Anthropic Messages），非流式 / 流式均可 | 设备码 + PKCE → access / refresh token（一次性轮转） | 均不需要 | 中高：复用桌面端 OAuth 并伪装 `X-Mavis-*` 头族；官方 FAQ 只说「可多工具同时使用、额度共享」，未明确允许第三方中转 | 已实现（README「MiniMax Code」）；真实 token 出字与额度接口口径待真号复核 | **已接** |
| Gemini CLI | 免费档走 `cloudcode-pa.googleapis.com/v1internal:streamGenerateContent` 私有信封、仅流式；API key 档走 `generativelanguage` OpenAI 兼容 | Google OAuth（回环 callback）/ API key | 免费档需浏览器授权（本仓已有 `callback` 轨） | 高：免费额度仅限个人 CLI，多账号同 IP 易风控 | 未实测 | **P1** |
| Kiro | `runtime.*.kiro.dev/generateAssistantResponse`，私有 JSON 事件流（CodeWhisperer 血统） | AWS Builder ID / GitHub / Google OAuth 设备码 + PKCE | 均不需要 | 高：AWS 条款禁止共享 / 转售 | 已实现（COD-359） | **已接** |
| Cursor | `api2.cursor.sh` Connect/gRPC + protobuf，请求带 `x-cursor-checksum` 类签名（随客户端版本变） | 网页会话 cookie（WorkosCursorSessionToken） | 必须浏览器 + 建议侧车 | 极高：明确禁止第三方客户端 | 未实测 · 无稳定协议 | **P2（不接）** |
| Windsurf | `server.codeium.com` Connect + protobuf + 私有 checksum | 私有登录 RPC / Google OAuth 换短期 key | 需浏览器或私有 RPC + 侧车 | 极高：明确禁止第三方客户端 | 未实测 · 无稳定协议 | **P2（不接）** |

判据：本仓解析边界是「HTTP + 文本信封（JSON / SSE）」，fixture 契约测试也只覆盖这一层。传输换 gRPC / protobuf、或签名算法随客户端版本漂移的渠道，接入成本不在协议适配而在**持续逆向**，故一律不进首批。

### 8.3 首批接入范围（`qwen_code` + `copilot`，两条，已实现）

- **协议**：两家都是 OpenAI 兼容 HTTP + 设备码登录，吞掉现有 `provider/base.py` 的凭证生命周期 / `probe_quota` / 错误分类三类接口即可；**不需要侧车**，不新增二进制协议。
- **登录轨**：设备码走现有 `poll` 轨；`copilot` 多一层「GitHub token → 短期 Copilot token」的定时预刷新，复用 `token_expiry.py` 的预刷新框架；同一 GitHub 账号重登按稳定身份就地合并。
- **凭证面**：仍是 `APP_SECRET` 加密池。**账号由部署者自带登录**（免费档或自有订阅），不采购、不代持、不转售席位；凭证页标 ToS 灰区，与 `lingxi` / `tos.py` 同一套提示。
- **不改**：调度、冷却、计费、凭证池语义、模型目录口径（渠道 id 与 `@渠道` 后缀按 `naming.py` 规则登记）。

### 8.4 MiniMax Code（`minimax_code`，已实现）

**与「M Plan 订阅 Key」是两条通道**，这点决定了为什么值得新开一个内置渠道而不是配 `GENERIC_CHANNELS`：

| | 本渠道（`minimax_code`） | M Plan 订阅 Key |
|---|---|---|
| 凭证 | 桌面端 OAuth `access_token` + 一次性轮转的 `refresh_token` | 官方公开的 API Key |
| 端点 | `{region}/mavis/api/v1/llm/v1/messages`（私有通路，Anthropic Messages） | `api.minimax.cn/v1` 或 `api.minimax.cn/anthropic` |
| 额度 | **每日签到积分**（400/日，第 4/7 天 1000，周 4000，30 天有效），官方明写「仅限 MiniMax Code 使用」 | 付费订阅额度 |
| 接法 | 内置渠道（本模块） | `GENERIC_CHANNELS=名字=https://api.minimax.cn/anthropic#anthropic`，零代码 |

- **协议**：标准 Anthropic Messages，载荷翻译与 SSE 解析直接复用 `provider/generic/protocol.py`，不另写状态机；私有部分只有五族主机（聊天 / OAuth / matrix / open-platform / 签到）与 `X-Mavis-*` 头族。
- **登录轨**：设备码 + PKCE 走现有 `poll` 轨；两个上游怪癖已处理——无 `device_code` 时轮询参数换 `user_code`、`interval` 是毫秒。
- **额度**：三级兜底——`token_plan_credit` 取计划 key → `/v1/token_plan/remains`；旧 `coding_plan/remains`（个人 workspace → `op_group_id`）；免费账号用积分余额。响应是 `model_remains[]` 的百分比口径；全部失败才返回**未知**而非「已耗尽」。
- **签到**：`signin/status|claim`；必须使用桌面端浏览器 UA + `X-Mavis-Desktop-Channel`、gateway query `client=desktop`（2026-12-17 起按 UA、2026-12-30 起按 `client=mcode` 给脚本回合成成功、积分不入账）；响应缺 `data` 判协议违规而非「已签到」，`claim_result=1/2` 后还要用 `credit/details` 复核北京时间今天的签到入账，没有则按失败处理，避免任务按成功封账到当天。
- **风险**：ToS 记 `gray`（`provider/tos.py`）。模型表优先读上游公开 `/mavis/api/v1/models`，失败回落静态内置 + `MINIMAX_CODE_MODELS` 覆盖；免费积分实际只能打 `M3.1-Flash`。

### 8.5 本轮明确不接

| 渠道 / 档位 | 理由 |
|---|---|
| Cursor、Windsurf | 私有 protobuf + 版本相关请求签名，只有浏览器会话 cookie；接入等于长期跟版本逆向，且条款明文禁止第三方客户端 |
| Gemini CLI 免费 OAuth | 协议本身可做（设备码 / callback），但风控按账号 + IP，共享池等于批量封号；先等 P0 两条跑稳再评估。cloudcode-pa 的报文形状与错误分类已先钉成 fixture 契约（`src/provider/fixtures/gemini_cli/` + `src/provider/gemini_cli/events.py`，只有解析层、无 client / 登录轨），接渠道时只补 OAuth + project 发现 |
| Copilot 企业版 / 微软 365 Copilot / 各 IDE 插件档 | 无个人 OAuth，需租户管理员同意 |
| Gemini / 通义 / Kimi 等 **API-key** 档 | 不属于缺口：`generic`（含 `GENERIC_CHANNELS` 多实例）已覆盖 |
