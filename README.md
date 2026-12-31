# Coding2API

[![CI](https://github.com/RobbsLuo/Coding2API/actions/workflows/ci.yml/badge.svg)](https://github.com/RobbsLuo/Coding2API/actions/workflows/ci.yml) [![Release](https://img.shields.io/github/v/release/RobbsLuo/Coding2API)](https://github.com/RobbsLuo/Coding2API/releases) [![License: MIT](https://img.shields.io/github/license/RobbsLuo/Coding2API)](LICENSE) [![Image](https://img.shields.io/badge/image-ghcr.io%2Frobbsluo%2Fcoding2api-blue)](https://github.com/RobbsLuo/Coding2API/pkgs/container/coding2api)

把 15 个内置渠道（见 `KNOWN_PROVIDERS`，generic 不计入；CodeBuddy / WorkBuddy Code 国内 / 国际、TRAE SOLO、OpenCode Zen、OpenCode Go、Kilo、Qoder、CodeArts、OfficeAce、小浣熊、灵犀、GitHub Copilot、Qwen Code、MiniMax Code、Kiro）与可选的通用 OpenAI 兼容上游，统一封装成 OpenAI 兼容 API：公共凭证池、统一模型名、自动调度、按人用量统计。

> 渠道更名：CodeBuddy 已于 2026-12-14 官方改名为 **WorkBuddy Code**（5.0 于 12-15 发布）；本文其余处显示名统一写作「CodeBuddy / WorkBuddy Code」，**provider id 不变**，仍为 `codebuddy` / `codebuddy_intl`（DB / 配置向后兼容）。

> [!WARNING]
> 逆向接口，仅供学习研究，未做安全审计；公网部署需反向代理 + 鉴权 + IP 白名单。

## 特性

- **多协议出口**：`/v1/chat/completions`（流式 / 非流式）、`/v1/completions`、`/v1/responses`（Codex CLI）、`/v1/messages`（Claude Code）、`/v1beta/models/{m}:{generateContent,streamGenerateContent}` 与 `/v1beta/openai/models`（Gemini SDK）、`/v1/embeddings`、`/v1/models`、`/codex/models`（Codex 原生模型目录）、`/v1/user/balance`、内置检索 `/v1/tools/search` + `/v1/fetch`（另有 `/v1/alpha/search`）。
- **统一调度**：扁平名按健康度选号，`模型@渠道` 强制；免费渠道 → 在途最少 → 到期额度 → 健康度 / 冷却 → 剩余积分 → 同分按 id，多轮对话粘同一凭证；权重（`-1000..1000`）只在同一健康档内重排。
- **凭证池与角色**：admin 维护、全员共享、`APP_SECRET` 加密入库；设备码 / OAuth 登录、额度探测、签到、token 预刷新；三角色 `admin` / `operator` / `viewer`，停用即吊销会话，登录与写操作留审计。
- **脱敏统计**：不存对话；明细 45 天、小时汇总永久；按人 / 渠道 / 模型 / 凭证可视化，成本按 OpenRouter 刊例价估算；月度账单按人 / 按 Key / 按模型汇总，CSV / JSONL 导出同一批维度行（`dimension` 区分）并写审计。
- **协议兼容**：`/v1/messages` 错误按路径选 Anthropic 信封（其余保持 OpenAI 信封）；Anthropic 出站保留 `cache_control` / mid-session system / `tool_result` 图片 / thinking 回灌；thinking token 计入用量，流式仅带 usage 的尾帧不丢。
- **可靠性**：`id` 缺失按 index 补；DSML 泄漏回读成结构化调用；坏 `arguments` fail-closed；`11134` 过载按排队语义不罚号；全池耗尽 503 带 `Retry-After` 与池子成因拆解（`total=25 cooling=20 …`）；首字前同号重开一次；CodeArts 单图 9.5MiB 护栏。
- **成长中心**（仅 CodeBuddy / WorkBuddy Code）：领礼、派 Buddy、领任务奖、断登补登、连登兑换、开盲盒；`GROWTH_IRREVERSIBLE_ACTIONS=false` 关停不可逆动作，企业版自动跳过。
- **加固与运维**：登录限流 / CSRF / 请求体上限 / Host 白名单；出口 IP 粘性（`CREDENTIAL_PROXY_POOL`）；可选出站脱敏（`PRIVACY_RULES`）；上游状态聚合（只解释不调度）；Prometheus `/metrics`；<768px 表格转卡片（DOM 不变）。

协议层（私有信封、签名、门禁伪装）见 [`TECHNICAL.md`](TECHNICAL.md)。

## 界面预览

管理台（截图取自本地实例，账号 / IP 已脱敏）：

| 凭证管理：池概况与渠道分组 | 用量统计：请求 / token / 成本 |
|---|---|
| ![凭证管理](assets/screenshots/credentials.webp) | ![用量统计](assets/screenshots/stats.webp) |
| **Playground：模型 × 渠道与倍率** | **模型列表：OpenRouter 刊例价与能力分** |
| ![Playground](assets/screenshots/playground.webp) | ![模型列表](assets/screenshots/models.webp) |
| **上游状态：区分上游故障与本服务问题** | **API Key：客户端接入说明与配额** |
| ![上游状态](assets/screenshots/upstream.webp) | ![API Key](assets/screenshots/apikeys.webp) |
| **用户管理：三角色与一次性激活** | **审计日志：登录成败都留痕** |
| ![用户管理](assets/screenshots/users.webp) | ![审计日志](assets/screenshots/audit.webp) |

任务与配置（110 项可热更，DB 覆盖值优先于 `.env`）、服务端日志、运维告警见 `assets/screenshots/{settings,logs,alerts}.webp`。

## 快速开始

前置：**Linux 或 macOS**（Windows 用 WSL2 / Docker，见「部署注意」）、Python 3.12+、[uv](https://docs.astral.sh/uv/)、Node.js 24+、pnpm 10+（仅前端构建）。
```bash
uv sync
uv run python scripts/create_user.py admin --role admin --init   # 建首个管理员（--init 建库；已有库时省略）
cd web && pnpm install && pnpm build && cd ..
APP_SECRET="换成你自己的随机字符串" uv run python -m src.main
```
开 <http://127.0.0.1:8000> 登录；加人走「用户管理」页。

> 用 `python -m src.main` 而非 `uvicorn src.main:build_app`：前者读 `.env` 的 `HOST`/`PORT` 并持有单实例锁（`data/.instance.lock`）。同一 `DATA_DIR` 只能起一个进程。

`scripts/create_user.py` 直写 SQLite（`--db` 或 `DATA_DIR`，默认 `data/coding2api.sqlite3`）；老部署 `secrets/users.txt` 启动导入一次，不覆盖已存在。

Docker：
```bash
cat > .env <<'EOF'
APP_SECRET=换成你自己的随机字符串
PUBLIC_BASE_URL=http://127.0.0.1:8000
EOF
docker compose up -d --build
docker compose exec coding2api python scripts/create_user.py admin --role admin
```
> **Docker 数据必须放 named volume**：compose 默认用 `coding2api-data`（VM 本地 ext4）。**别改回 `./data:/app/data`**——macOS 的 virtiofs 上放 SQLite 会损坏库。原因与迁移见「[部署注意](#部署注意)」。

拉镜像：`docker compose pull`（或 `docker pull ghcr.io/robbsluo/coding2api:v0.18.3`）。镜像同时提供 `linux/amd64` 与 `linux/arm64` 两层，Apple Silicon 直接拉原生 arm64（不走 Rosetta）。tag `v*` 推 main → `.github/workflows/publish.yml` → 发 `<tag>` + `:latest`。有公网 IP 的 VPS 要 https → 见「[公网部署](#公网部署docker--caddy-自动-https)」。

## 用户与角色

账号存 SQLite `users` 表，「用户管理」页（仅 admin）增删改。

| 角色 | 能做什么 |
|---|---|
| `admin` | 用户管理、任务与配置、凭证读写、全部统计、审计日志、服务端日志、上游状态、模型列表 |
| `operator` | 凭证读写（导入 / 删除 / 启停 / 签到 / 成长 / 切换账号）、全部统计、上游状态、模型列表 |
| `viewer` | 只读：仪表盘、凭证列表、统计、Playground |

「月度账单」同 `operator` 门槛（账单是池级数据；`viewer` 只看到本人用量）。

- **加人**：用户名 + 角色 → 一次性激活链接（24h、只显示一次），对方开 `/activate` 自设密码。无初始密码；重置同理。
- **改角色 / 停用**：即时作废该账号全部会话 Cookie。停用 = 可逆的默认「删人」（统计仍归该用户名）；硬删只在 CLI。
- **自助改密**：右上角用户菜单 →「修改密码」。
- **防锁死**：不能停用 / 降级最后一个活跃 admin；不能对自己降级或停用。

CLI 兜底（无 Web / admin 全失联）：
```bash
uv run python scripts/create_user.py alice --role admin   # 交互输入密码
uv run python scripts/create_user.py --list
uv run python scripts/create_user.py alice --delete --force   # 硬删，不可逆
echo "$PASSWORD" | uv run python scripts/create_user.py alice --role admin --password-stdin
uv run python scripts/create_user.py alice --role admin --init   # 库还不存在时先建库（缺 --init 会拒绝，避免误建空库）
```
`ADMIN_USERNAMES` 与 `secrets/users.txt` 仅引导期生效（判据：库里还没有活跃 admin）；此后角色只来自 DB。
## 审计与服务端日志

- **审计**（`/audit`，仅 admin）：登录（成败都记）+ 写操作，按操作者 / 动作筛选、分页。每条：时间 / 操作者 / 动作 / 对象 / 说明 / 来源 IP。**不含密码 / 令牌明文**（激活令牌只存 SHA-256）。留 45 天（`RETENTION_DAYS`）。
- **服务端日志**（`/logs`，仅 admin）：进程内实时日志。`GET /api/logs` 取最近 N 行，`GET /api/logs/stream` SSE 先回放再推新行；级别筛选、渠道 / 凭证筛选（多账号池排障：这条错误来自哪个渠道、哪个凭证）、关键字过滤、最新在上（新行实时出现在顶部）、跟随最新（在顶部时自动吸顶；向下翻看旧日志时保留位置并提示「有新日志」）、暂停、清空、导出 CSV / JSONL。**无写入入口**。
  - **导出**（`GET /api/logs/export?format=csv|jsonl`，缺省 csv，operator 及以上）：与列表同一份查询与筛选参数（`request_id` / `since` / `level` / `provider` / `credential_id`），不分页；单次上限 **5000 行**，超出按最近 N 行截断（`X-Export-Truncated: 1`，`X-Export-Row-Count` 给实际行数）。CSV 带 BOM、时间列 ISO 8601（UTC）、文本列走 `format_cell` 防公式注入；JSONL 一行一个对象。导出前每行再过一次 `redact_or_drop`（落库表可能有老版本 / 手工导入的未过滤行），命中即整行丢弃。成功后写 `logs.export` 审计，非法 `format` 返回 422。
  - **脱敏是硬前提**：每行发出前过白名单；命中 `token` / `secret` / `authorization` / `cookie` / `password` / `api_key`、`sk-…` 形状或 `Bearer <值>` → 整行丢弃。
  - 内存缓冲 `LOG_BUFFER_LINES`（默认 500，可热更，`0` 关整页）；**落库** `LOG_PERSIST_LINES`（默认 2000，可热更）写 SQLite `log_events` 环形表，重启后可回看，支持 `?request_id=` / `?since=<epoch>` / `?level=ERROR` / `?provider=<渠道>` / `?credential_id=<凭证 id>`（后两者精确匹配、与其他条件 AND；两列由日志写入时从请求上下文带出，老库历史行 / 无请求上下文的日志为 NULL 且不匹配任何值）。容量按最近 N 行裁剪。写库失败只告警一次，不上抛。
  - 单行 ≤4000 字符；带 `seq` / 时间 / 级别 / logger / `request_id`。点行尾 `#前8位` 即按该 request_id 过滤（一次请求的换号 / 冷却 / 降级都同 ID）；`X-Request-ID` 可直接粘进关键字框。订阅者上限 4，超出 429。

## 使用

1. 「凭证管理」添加凭证：
   - **CodeBuddy / WorkBuddy Code**（含国际）：设备码登录，或粘 `{"token":"..."}`。
   - **TRAE**：粘凭证 JSON（`accessToken`/`uid`/`refreshToken`）或回调链接（`apiHost` 只收官方地址）。
   - **Qoder / CodeArts**：设备码 / OAuth2 授权码登录（CodeArts 授权后把打不开的本地回调链接粘回页面）。
   - **OfficeAce**：点「登录 OfficeAce」走华为云授权（回调由云端承接）。
   - **GitHub Copilot / Qwen Code**：设备码登录（点「登录」按提示在浏览器授权）；也可手工粘 `{"github_token":"gho_…"}` / `{"access_token":"…"}`。
   - **小浣熊 / 灵犀**：无登录按钮，只能粘网页会话凭据（小浣熊 `{"access_token":"<xhx_token>"}`，灵犀整段 Cookie 或裸 `wps_sid`）。
   - **通用粘法**：「JSON 导入」接受整段 Cookie，或 DevTools → Network → 右键请求 → **Copy as cURL (bash)**（HttpOnly cookie 也能拿到）；有明确特征（`wps_sid` / `xhx_token` / TRAE 字段 / AK·SK）时自动识别渠道并记住。
   - **OpenCode Zen / Kilo**：无需添加，启动自动出虚拟凭证（删了可在同面板补回）；Zen 已充值时可在同面板粘贴 Console API Key 切付费档。
2. 「API Key」建 `sk-...`（明文仅显示一次）。
3. 调用：
```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-你的key" \
  -H "Content-Type: application/json" \
  -d '{"model":"glm-5.2","messages":[{"role":"user","content":"你好"}]}'
```
`模型@渠道` 强制上游（`glm-5.2@trae`、`mimo-v2.5-free@zen`）；不写自动选。任意 OpenAI 兼容客户端直连（Base URL `http://127.0.0.1:8000/v1`）。「Playground」用登录会话测，无需 API Key。

### 向量化（`POST /v1/embeddings`）
```bash
curl http://127.0.0.1:8000/v1/embeddings \
  -H "Authorization: Bearer sk-你的key" \
  -H "Content-Type: application/json" \
  -d '{"model":"text-embedding-3-small","input":["第一段","第二段"]}'
```

- `input` 收单个字符串或字符串数组（单字符串入口归一成数组）；返回 `object=list` + `data[{index, embedding}]` + `usage.prompt_tokens`，与 OpenAI Embeddings 同形。透传 `encoding_format`（`float` | `base64`，base64 由网关侧编码：始终以 float 向上游请求，取回后按 little-endian float32 转 base64）、`dimensions`、`user`；`stream=true` → 400 `invalid_request`，其它 `encoding_format` 值 → 400 并列出可用值。
- 未知模型 → 404 `model_not_found`，与 `GET /v1/models/{id}` 同口径；上游 429 / 5xx 与 chat 出口映射一致（429 限流、503 带 `Retry-After`），不出现裸 500 栈。鉴权、双层配额、限流、调度、`模型@渠道` 与 Key 渠道绑定完全复用 chat 出口；一次调用按人 / 渠道 / 模型各计 1 次请求并累加 token 与成本，**不落库输入文本与向量**，不参与对话粘性与响应缓存。
- 只有**声明了向量能力**的渠道参与路由——能力是 `Provider` 上的显式标记 `supports_embeddings`（默认 `False`，当前仅 Zen 与 Generic 及其多实例置 `True`），**不是**「有没有 `create_embeddings` 方法」：补个桩不会静默变成可路由。未声明的渠道（TRAE / Kilo / CodeBuddy / CodeArts / Qoder / Lingxi / OfficeAce / Raccoon / Copilot / Qwen Code / MiniMax Code）即使模型挂在它上面也一律 404（`not available for embeddings`），其 embedding 模型也不列出，避免「列表里有、调用必 404」。Zen 的**匿名免费档**也不列 embedding（上游对匿名档回 401），需填 `api_key` 走付费档；Generic 的向量模型按上游 `type` 或 id（含 `embed` / `bge` / `m3e`）推断，在 `/v1/models` 里带 `type=embedding`。
- **提示文案语言**：错误/提示按请求 `Accept-Language` 返回（`en*` 英文、缺省与 `zh*` 中文），错误码与 HTTP 状态码两种语言下一致；管理台前端自动带当前界面语言。上游原始错误体与用户自定义名称（用户名 / 凭证名 / 模型名）不翻译。**管理台界面语言**：顶栏可切中 / 英，覆盖**全部页面**，页头、按钮、tab、表头、筛选、空态、校验提示与图表图例都走 `t()` / `tr()`，`web/src/i18n` 有单测扫源码拦漏译。后端下发的有限枚举（任务名、分组名、健康度、上游档位、审计动作）由前端字典译成英文，未命中原值原样展示；配置项名称与说明（`/api/settings` 的 `label` / `description`）按协议原样透传，英文界面下仍是中文。
- **本轮明确不做** images / audio / rerank / video / realtime（见 PROPOSAL 非目标）。

### 模型名三字段

1. **原代号**（`raw_id`）：渠道真发的 key，永不改动（Qoder `kmodel_latest` = TRAE `kimi-k3-1`；Kilo 可带 `kilo-auto/free`）。
2. **归一键**：剥免费档标记（`-free` / `free` 路径段）与命名空间前缀（含小浣熊 `sn-`）→ slug 化。列表按它判同模型、合并；聚合身份键再**删掉多余的分隔符**（`-` / `_` / `.` / 空白）比较，对外 id 仍保留原写法。
3. **展示名**：可读文本（`LongCat 2.5 Preview`）；上游给就用，否则从原代号派生，品牌写法从官方。

`GET /v1/models` 的 `id` 全是归一键；转发自动换回原代号，`by_provider.{渠道}.raw_id` 可见。**三种写法都能请求**（`hy4flash` ↔ `hy4-flash`、`kimi-k3-1-pro` ↔ `kimi-k3.1-pro`）；同渠道内归一键重复 → 退回原代号。上游按快照日挂 id 的渠道（CodeArts 的 `deepseek-v4.1-flash-1017`）在发现阶段就把展示名收敛到通用名，列表里只有 `deepseek-v4.1-flash` 一条，转发仍发上游那条 id。embedding 条目额外带 `type: "embedding"`（chat 条目不发该字段，历史形状逐字节不变）；条目可选带 `cost {input, output, cache_read, cache_write}`（USD / 百万 token；缓存两项在上游未声明价时回落 `input` 单价）与 `reasoning_efforts`。上下文 / 输出上限同值双发：`max_input_tokens` / `max_output_tokens` + OpenRouter 风格别名 `context_length` / `max_completion_tokens`（源字段缺省时不发别名）。

- **自定义别名**（`MODEL_ALIASES`，可热更）：`对外名=模型@渠道;对外名2=模型`，`@渠道` 可省。列表与请求解析共用一份，条目带 `custom_alias: true`；撞名 / 目标不存在 / 渠道不持有 → 该段 ERROR 跳过。无别名链。
- **Key 级别名**（`api_keys.model_aliases`，管理台 Key 编辑页可改）：与全局别名同一语法，按当前 Key 快照解析。Key 级命中优先，未命中回落全局别名，都没有则按原名透传；`模型@渠道` 不被别名改写。保存时拦下写错的段（缺 `=` / 空目标 / 未知渠道）与指向不存在的模型（目录未拉到时只校验结构）。
- **按请求特征分档选模型**（`MODEL_TIER_RULES`，可热更）：`档位[:参数]=模型;…`，档位 `background:512`（`max_tokens` ≤ 512）、`think`（显式要求思考）、`long_context:64000`（估算 prompt 达阈值）。命中即解析到该模型（可带 `@渠道`）再照常选号。目标模型无**可选**凭证（硬禁用 / 暂停 / 白名单排除，与选号同口径）时回落原模型并记 warning；留空 = 不分档。
- **单模型查询**（`GET /v1/models/{id}`）：三种写法 + 别名都认，大小写不敏感。找不到 / 不在 Key 白名单 → 404（`model_not_found`），不泄露池内容。两个 models 路由都接受 `x-api-key` 与 `Authorization: Bearer`。
- **Codex 模型目录**（`GET /codex/models`）：Codex 桌面端 `model_catalog_url` 要的 `{"models":[ModelInfo...]}`（不是 `/v1/models` 的 `{object:list,data}`），鉴权 / 白名单 / 无凭证渠道 / 缓存刷新与 `/v1/models` 同一份数据，只列对话模型（跳过 `type=embedding`）；`?client_version=` 低于 0.138.0 或缺省时思考档位只保留通用集合 `{none,minimal,low,medium,high,xhigh}`，更高版本保留自定义档位（如 `max`）。
- **`n` 只接受 1**，否则 400。
- **`logprobs` 不透传、恒为 `null`**：每个 choice（流式与非流式）都带 `logprobs` 键、值恒 `null`，只为对齐 OpenAI schema；入站带 `logprobs` / `top_logprobs` 静默接受并忽略（不 400、不做概率计算）。

### 流式细节

- **usage 收尾帧**：finish chunk 后、`data: [DONE]` 前补一帧 `choices: []` 的 usage；上游没上报就不补，未上报字段一律 `null`。终止帧等上游 EOF / `finish()` 再用最新 usage 收尾，`finish` 之后才到的仅含 usage 尾块不会丢。
- **思考 token**：需客户端带 `reasoning_effort`；CodeBuddy / WorkBuddy Code 未给补 `medium`（否则思考进正文），显式值原样透传。上游报 `output_tokens_details.thinking_tokens` 时计入 `reasoning_tokens`，Anthropic 出口按 `thinking_tokens` 回写。
- **首帧延迟发头**：流式不立刻发 200，先等上游第一帧（宽限 5s，`api/streaming.STREAM_START_GRACE_SECONDS`）。首帧是**请求级错误**（11128 风控、11115 上下文超限、11133 带图形态被拒、11135 坏图、11129 工具 schema、4001 模型不属于该上游）→ 回 **400 JSON**（`invalid_request`）；宽限内无帧 → 照旧发 200（不取消在途取帧）；已出帧后的错误维持 `200 + 错误帧`。
- **断流收尾（COD-316）**：上游未发终态事件即 EOF（统计口径仍记 `truncated_stream`，凭证不冷却）时不再走 `translator.finish()` 补 `finish_reason=stop/length`，而是按当前出口协议补一帧 error（OpenAI chat/legacy：`error` 帧 + `[DONE]`；Anthropic：`event: error`；Gemini：Google error 信封；Responses：`response.failed`），客户端据此识别为截断。上游正常给出终态事件的路径不变。
- **流式超时（默认关）**：`STREAM_FIRST_EVENT_TIMEOUT_SECONDS`（首事件超时，出帧前可换号，记 `upstream_first_event_timeout`，心跳不重置计时）、`STREAM_IDLE_TIMEOUT_SECONDS`（已出帧只断流不换号）、`MODEL_IDLE_TIMEOUT_SECONDS`（JSON 对象，按 `model` / `model|effort` 覆盖空闲超时，`model|effort` 优先，未命中回落全局；effort 维度取**上游实际出站档位**（渠道档位映射改写后、缺省为渠道默认档），不是客户端原始值）。默认关是刻意的：实测慢上下文首字 40–71s；要用按部署开（推荐 60 / 300）。

### Playground

- 可选 `temperature` / `max_tokens` / `reasoning_effort`，**留空即不发该键**。边界同后端（`temperature` ≤ 1000、`max_tokens` ≤ 4,000,000）。
- **图片输入**：粘贴或选文件（单张 ≤4MB、最多 4 张）；有附件时 `messages[0].content` 发成 OpenAI 多模态块数组，无附件时仍是纯字符串（请求体逐字节不变）。模型不支持由上游拒绝（CodeArts 归 `model_capability`，不罚号）。

## 渠道

> 渠道面对比（one-api / new-api / LiteLLM / claude-code-router）、候选渠道优先级与「本轮不接」清单见 [PROPOSAL.md §8](PROPOSAL.md)。结论：缺口在海外 / IDE 系订阅，已接 `qwen_code`（Qwen Code 订阅 OAuth）与 `copilot`（GitHub Copilot），Cursor / Windsurf 不接。

> CodeBuddy / WorkBuddy Code（含国际）/ TRAE / Qoder / CodeArts / OfficeAce / 小浣熊 / 灵犀 / Copilot / Qwen Code / MiniMax Code 需凭证；**Zen 与 Kilo 无凭证免费层**——池里一条虚拟占位行（调度 / 冷却 / 统计照常），额度列「免费层（无额度接口）」，健康度恒「无探测」。删虚拟行重启复活；永久停用 →「暂停」。

### CodeBuddy / WorkBuddy Code 国内（`codebuddy`）

[copilot.tencent.com](https://copilot.tencent.com)（CodeBuddy 已更名 WorkBuddy Code，provider id 仍为 `codebuddy`），需真实账号，设备码登录（或粘 `{"token":"..."}`）。上游 `POST /v2/chat/completions` **仅流式**；内置检索（`/v1/tools/search` + `/v1/fetch`）只在国内 / 国际两条渠道实现；成长中心仅此渠道。签到、额度探测、活跃上报、token 预刷新齐全。出站自称 CLI 版本由 `CODEBUDDY_CLI_VERSION` 控制（默认 2.191.3，可回退 2.107.0）；国内站出站对齐官方 `@tencent-ai/codebuddy-code@2.191.3` **Linux CLI** 形态（`X-Client-Version/Platform/Product`、`X-Agent-Core/Runtime/Type`、`X-Feature-Module`、`x-stainless` 7.39.0/v24.21.0；登录 `auth/state` 生成并持久化账号级 `X-Device-Id`/`X-Channel-Device-Id`/`X-Device-Name`，授权链接补 `version`，轮询与刷新共用 `X-Client-*` 头；不发送 `X-Device-Token`，Linux CLI 明确豁免）。`11128` 正文风控、`11140` 账号风控、`6004` / `11102` / `11158` / `14401` 模型级、`11115` 上下文超限；`11101` + `unsupported content type` 首遇即判 INVALID（跳过该上游、不冷却、不换号）；裸 HTTP 500/502/503（无业务码）仅换号、不记账号健康（`UPSTREAM_SERVER`）。完整分类见 [TECHNICAL.md §5.9](TECHNICAL.md)。**会话被上游撤销**（网关 401 的 `WWW-Authenticate: error_description="Session has been revoked..."`，refresh 返回 `12153 invalid_grant: refresh token revoked`）会硬禁用凭证，`disabled_reason` 直接写「会话已被上游撤销」；这是上游风控/批量吊销，不是本地 token 过期，复探额度也救不回，需重新登录——且连续重登会提高风险分，重登后仍可能首条消息即失效。

### CodeBuddy / WorkBuddy Code 国际（`codebuddy_intl`）

[www.codebuddy.ai](https://www.codebuddy.ai)（provider id 仍为 `codebuddy_intl`），同国内站协议，但两套独立账号体系 → 独立渠道。登录链路同国内版（设备码）。不合并原因：`CODEBUDDY_API_ENDPOINT` 是进程级单值，切过去会让存量国内站凭证打到国际站。**白名单刻意互不含**（填国内站地址 → 启动报错）。能力差异：聊天、模型列表、额度探测、刷新、活跃上报、签到全启用（上游 5.12.5 实测 `checkin-activity-status` 回 `active: true`、`daily-checkin` 回 `credit: 25`，2026-12-17 复核；积分一律以上游返回的 `credit` 为准）；**成长中心未启用**。模型列表按套餐探活（`11158` / `11102` / `14401` 剔除，`429` / 5xx / 超时保留，按账号缓存 6 小时）。两站共有模型在 `/v1/models` 一条挂两渠道，`-x` / `-sg` 这类真不同的各占一条。出站 CLI 版本由 `CODEBUDDY_INTL_CLI_VERSION` 控制（默认 2.190.0）。

### OpenCode Zen（`zen`）

[opencode.ai](https://opencode.ai) 免费模型，免登录。清单是**多模态目录**（chat / decision / embedding / image / video / realtime / transcription）→ 只留 `type=chat`（`type=embedding` 供向量出口）；免费判定取「`-free` 后缀 **或** 零价」的并集（2026-12-01 实测 109 条里后缀 10 条、零价 11 条，`big-pickle` 零价无后缀必须认出来）；展示名优先用上游 `name`。**探活默认关**（`ZEN_PROBE_ENABLED=false`）：探活对每个免费模型真发推理、按请求吃免费额度，开启会把额度打光让真实对话恒 429；清单带 `type` / `cost` 时按目录判定即可。

- **稳定会话**：请求带 `x-opencode-session`，同一对话复用同一个值（`conversation_id` / `conversationId` / `prompt_cache_key` / 会话头 → 哈希成 14 位 base62，时间前缀按 5 分钟取整），上游 prompt cache 才可能命中；无线索回落每次新建。**免费层门禁**：上游要求伪装官方客户端（UA、会话头、`stream:true`、tools 含门禁工具），本服务自动满足、注入空壳工具过滤真调用。门禁是移动靶，全部可配：`ZEN_USER_AGENT` / `ZEN_API_ROOT` / `ZEN_MODELS_ROOT` / `ZEN_GATE_TOOLS` / `ZEN_CLIENT_PROFILE`（`legacy` 默认 / `v2`）。
- **免费档必须经 Bun 侧车**（`ZEN_BRIDGE_URL`，默认 `http://127.0.0.1:18799`，镜像内 `bridge/zen/bridge.ts` 随容器启动）：2026-12-01 实测上游按**出站 TLS/HTTP 栈指纹**分桶——同 body / header / IP 下 Bun fetch 200、Python(OpenSSL) 恒 `429 FreeUsageLimitError`。侧车补齐官方 harness 形态（`stream:true`、`You are an AI agent running in OpenCode` preamble、`bash/glob/grep/read` 四件套、session 头）；`v2` 复刻官方 2.x 头集合（4 个 session 副本、`x-opencode-client/project`、`b3`/`traceparent`）并注入 `<env>` 块。2.x 端点拆分时配 `ZEN_API_ROOT=/inference/openai/v1` + `ZEN_MODELS_ROOT=/inference/v1`。
- **付费档（Console 充值 + API Key）**：凭证写 `{"api_key": "oc_sk_…"}`（面板「Zen API Key」输入框或批量导入同名字段）即切付费档——对话走 `/inference/openai/v1`、`Bearer <key>`、不注入门禁工具 / `<env>`；模型清单走 `/inference/v1`，**摘掉 `-free` 与零价模型**（带 Key 仍回 429，且按账号记会把付费凭证一起冷却），不逐个探活。`401` 按正文分流：匿名档 `Missing API key` → `INVALID`（该模型要付费 key），付费档 `Invalid credential` → `DEAD`。`usage.cost` 映射成 `credit`，`opencode.estimated` 为真时标 `≈`。zen 是**单槽**渠道：带 Key 导入更新既有虚拟凭证并清旧冷却，不留匿名行抢选号；Key 留空 = 保持匿名免费层。

> 2026-12-01 实测：`/zen/v1/*` 与 `/inference/*` 是**同一个网关**（清单同 id、假 key 同 401、免费模型同 429），`/zen/v1` 只是别名根；匿名额度耗尽时 `429 FreeUsageLimitError` 在身份校验之前返回，故门禁伪装暂不是瓶颈。详见 `docs/zen-console-scan-2026-12-01.md`。

### OpenCode Go（`opencode_go`）

[opencode.ai](https://opencode.ai) 的 $10 Go 订阅档，与 `zen` **同厂不同套餐**：基址 `/inference/go`、认证是 `Bearer <Go key>` + `x-opencode-session`、模型目录是 Go 自己的一份（2026-12-01 实测 35 条，带 `go` 字段），故是独立渠道、独立凭证池、独立统计键，**不复用 zen 客户端**。凭证写 `{"api_key": "sk-…"}`。

- **三协议，出站选一族**（`OPENCODE_GO_PROTOCOL`，默认 `openai`）：`/openai/v1/chat/completions`、`/anthropic/v1/messages`、`/google/v1beta/models/<m>:streamGenerateContent`。同一把 Go key 三族都通，本服务按配置把内部 chat 载荷翻译成该族请求体（Anthropic 拆顶层 `system`、Gemini 转 `contents` + `generationConfig`），响应再统一翻回中立事件，**四个对外出口不变**。
- **`x-opencode-session` 是硬门禁**：缺失即 `400 MissingSessionID`（实测无 key 也先撞它，校验在鉴权之前）。每次请求必带；同一对话按会话线索派生稳定值（同 zen 口径），让上游 prompt cache 能命中。**分类按真实 key 口径**：`401` → `DEAD`（key 失效 / 订阅过期）、`403` → `RESTRICTED`、`400/404/422` → `INVALID`（模型不在 Go 目录）、`402` → `CREDIT`、`429` → `SOFT`（`Retry-After` 抬到上游点名时刻）。与 zen 免费层的 `401 → INVALID` 刻意相反。
- **模型目录只认 Go 端点**（`/inference/go/v1/models`），不做 Go 与按量档的静态差集；非 chat 类型条目跳过。额度探测读 `/inference/go/v1/usage` 的 `rolling` / `weekly` / `monthly` 三窗口（0-100 已用百分比，取最紧窗口为剩余、同时给最早重置时刻），非 2xx / 形状不符 / 异常回落 `probe_failed`（未知，不误判耗尽）。**端点形状来自官方文档，尚未真号验证**。

### Kilo（`kilo`）

[Kilo](https://kilo.ai)（`api.kilo.ai/api/gateway`）免费模型，免登录。标准 OpenAI 协议；上游 `/models` 每条带 `isFree` → 直接过滤，**不探活**（省配额）。网关级约 200 请求/小时/IP；上游 429 与 502/503/504 均模型级 → 只冷却被点名模型。

### Qoder（`qoder`）

[Qoder](https://qoder.com)，需真实账号：点「登录 Qoder」走设备码授权。上游私有 COSY 协议 → 本服务签名 + 解包；对外仍是标准 OpenAI。

- **额度与签到**：`/api/v2/quota/usage`；签到为活动制 `/sash/api/v1/me/campaigns`（积分累积），旧 `daily-check-in` 仅回退。**活动每日 10:00（UTC+8）刷新**，领取后 30 天有效。签到端点国内/国际同形（`/sash/api/v1/me/campaigns` 与 `.../claim`），主机按**凭证区域**（realm，缺失时按 `domain` 推断）自动选：CN 凭证打 `openapi.qoder.com.cn`、intl 凭证打 `openapi.qoder.sh`，国际版每日 100 Credits 走同一套流程。区域缺失/未知时回落国内主机。
- **逐包到期（网页 Cookie）**：`/api/v2/quota/usage` 只给两桶汇总（顶层 `expiresAt` 是周期重置哨兵 `9999-12-31`）。网页账号页 `GET {website}/api/v2/me/usages/big_model_credits` 才有逐包 `expires_at`，但只认网页登录会话（device token 401）。凭证行「更多 → 网页 Cookie」粘贴后改走网页接口：明细按包展开、到期阶梯参与「快过期先用」。Cookie 加密落库、不回显、导出不含；过期（401）时静默回退汇总口径。
- **端点**：默认国内版（`openapi.qoder.com.cn` + `gateway.qoder.com.cn`）。业务端点主机以**凭证区域**为准，`QODER_API_ENDPOINT` 只是「凭证没声明区域时」的兜底主机（老数据 / 手工配置），不能用来把国内凭证改道国际站；推理网关同理，国际站改 `QODER_GATEWAY_ENDPOINT=https://api1.qoder.sh`。`QODER_ALLOWED_ENDPOINTS` 默认已含两站主机。**错误语义**：自身节点故障包成 400（`[FAIL]node:…`）→ 只冷却该模型；流中 `body:"null"` 保活帧跳过；「排队中」包成 403 且标记藏在序列化字符串里 → 等上游点名秒数后原号重开，并把这段时间写成凭证短冷却（`cooling_kind=queue`），并发请求在等待期内不会反复选中它；「每日计费次数用尽」（403 `code 110`）→ 额度类，冷却到次日 04:00，不硬禁用。

### CodeArts（`codearts`）

[华为云 CodeArts](https://codearts.huaweicloud.com)，需真实账号：点「登录 CodeArts」→ 授权后浏览器跳到打不开的本地地址 → **整条链接**粘回页面换 STS 凭证（AK/SK + security_token + refresh_token + DPoP 私钥），加密入库。

- **令牌刷新刚性**：refresh_token 与 `client_id=codearts-agent`、DPoP 私钥三者绑定、一次性；刷新后必须回写。预刷新任务自动完成（DPoP ES256/P-256），窗口封顶 45 分钟。作废 → 标「需重新登录」+ 停重试。
- **签到**：`GET /v1/ops/delivery?channel=IDE` → `POST /v1/ops/claim` → `POST /v1/ops/confirm`。活动按 `type=USER_LOGIN` 挑（`type` 缺失读 `extra.triggerEvent` = `user.login`），**`campaignId` 取当轮响应**（上游 2026-11 把活动从 ID 1 换成 34、面额 1000 → 100；写死会「签到成功、积分不涨」）；响应没给 `campaignId` 判失败重试。`CLAIMED` =「已领未确认」→ 两步一起做；**claim 成功但 confirm 失败按失败处理**。失败按连续次数指数退避（10m → 20m → 40m → 封顶 1h）。
- **重新登录合并**：同 `uid` 再次登录就地更新既有凭证并解除硬禁用；上游点名的冷却（限流 / 余额 / 权益 / 风控）保留。`paused` / `pinned` / 标签 / 统计归属不变；不同账号仍新增。**额度＝积分余额**：`GET {snap}/snap-manager/v1/statistics/plugin`（前缀必须带 `snap-manager`，头 `Agent-Type: PromptCenter`），不折算。
- **逐笔到期（网页 Cookie）**：portal `GET /portal/promptcenter/v1/ops/credit/overview` + `.../campaign/{id}?pageNum=&pageSize=` 才有逐笔 `expireAt`；portal 只认控制台会话 Cookie（且需 `X-Requested-With: XMLHttpRequest`）。失效时静默回退 7 天窗口口径。`expiredAmount` / `status` 会滞后，判死只看 `expireAt <= now`；已过期逐笔不再展示。
- **签名 / 累计全文 SSE / 节流**：`SDK-HMAC-SHA256`（AK/SK + `X-Security-Token`）；流式 `text` 为累计全文（替换语义）→ 还原增量。上游硬限每账号并发 3 → `CODEARTS_MAX_CONCURRENCY` + `CODEARTS_REQUEST_WINDOW_SECONDS`。**内容拒答与图片护栏**：`81011`（`InferHub.ModelArts.81011`）为内容安全拒答 → 不冷却、不重试，按 `content_rejected` 记账；图片 base64 累计超 9.5 MiB → 本地 400（不发上游、不冷却账号）。

### OfficeAce（`officeace`）

[华为云 OfficeAce](https://www.huaweicloud.com/product/agentarts.html)，需真实账号：点「登录 OfficeAce」完成华为云授权（回调由云端承接），后端 2.5s 轮询 `/v1/claw/auth/code` 取授权码。

- **开通前提**：账号须先在 OfficeAce 客户端登录并兑换邀请码，否则登录「成功」但拿不到模型密钥 → 点名报「账号未开通 OfficeAce 服务」。**两套凭据**：`Basic model_app_key:model_app_secret`（不过期，聊天转发）与临时 AK/SK + `security_token` + `project_id`（约 2 小时，积分查询 / 签到）。混用得 `APIG.0303 app not found`。临时凭据由预刷新续期；`refresh_token` 一次性轮换，绑 `client_id=pdp5_for_agentarts` + DPoP 私钥（与 CodeArts 票不通用）。**重新登录合并**：同 `account_id` 就地更新并解除「需重新登录」，冷却保留，不新增重复账号。
- **`APIG.1009` 重登救不回来**：模型网关回 `401 AppKey or AppSecret is invalid` 时，OAuth 登录链路里的 `client-permission-validate` 原样下发**同一对** `model_app_key/secret`（实测 2026-12-01 连登三次拿回的都是库里那把已在网关 401 的 key）。故登录落库后额外用只读 `list_models` 校验聊天凭据：仍判 DEAD 就写回「重登无效、需到 OfficeAce 客户端『模型 → 接入模型』重新接入」（日志 `登录后校验失败` 可查）。**校验不在登录请求内等待**：`/upstream/poll`、`/upstream/complete` 先返回 `status=success` + 可选 `validation: pending`，校验走后台任务通道（`pending_probes`），上游慢/卡住不再让按钮转圈；另有 5s 硬上限（`LOGIN_VALIDATION_TIMEOUT_SECONDS`），超时按「校验未完成」降级、凭证照常可用；硬禁用原因也据此区分，不再一律 `session dead`。
- **三处协议特例**：限流走伪 200（`data:{"error":…}`，`81111/81114` 只冷却「该凭据 × 该模型」）；`81004` / `81009` 业务码先于状态码判定 → 模型级负缓存（成功即撤销）；`max_tokens` = 推理 + 正文总预算（`≥16` 自动加 1024 余量再夹到硬上限，`<16` 原样，未给不补）。**积分即主账**：单位 `officeace_points`，每笔奖励独立到期不合并 → 「逐笔到期」。**签到**：`POST /v1/subscription/bonus/claim`（写操作，body 必须 `{}` 且带 JSON `Content-Type`；上游当日幂等）。收获按剩余量增量算，封账到下个北京时间 0 点。
- **不主动探活 / 不估 credit**：探活要真烧积分，`cost_coefficient × tokens_per_point` 官方未说明；模型级拒绝由真实请求按 `BLOCKED` 负缓存处理。**签名与端点**：控制面 `/v1/claw/*` 用 `SDK-HMAC-SHA256`，模型网关只认 `V11-HMAC-SHA256`（用错 → `APIG.0624` 或 401）。白名单只需控制面主机（模型网关每账号不同，由上游签发存凭证）。**单账号单用户**（官方《套餐管理》）；换账号用登录旁「换账号」（`force_login=true`）。

### 小浣熊（`raccoon`）

[商汤小浣熊](https://xiaohuanxiong.com)，需真实账号。**没有登录按钮**：凭据是网页会话 JWT，DevTools → Application → Cookies → 复制 `xhx_token`，粘 `{"access_token":"<值>"}`（也接受裸 JWT、整段 cookie、Copy as cURL）。约 30 天到期；**重取后再导入即可**：同 `uid`（JWT `sub`）就地更新并解除硬禁用，不会多出重复行（重复行会被当成两个号并发，翻倍统计又绕过节流）。

- **协议**：标准 OpenAI 兼容（`/api/web/llm/v2/chat/completions`），无签名、无设备指纹；`tool_calls`、`role=tool` 回传、`include_usage` 实测通过（411K token 输入 14.2 秒）。**未知模型静默回落默认模型**（实测）→ 两层拦截：发请求前按目录校验，回包首帧比对 `model` 回显，不一致直接失败。**额度＝积分**：每笔请求扣 1 分（与 token 无关），每日 00:00 发 300 分（7 天有效）。`billing_effective_multiplier` 当倍率，**0 = 限免**（如 `sn-sensenova-6-8-flash`），调度优先选。
- **Kimi-K3 采样约束**：仅当模型名规范化后（小写、`_` / `.` / 空白归一为 `-`、去 `vendor/model` 与 `vendor:model` 渠道前缀、去 `sn-` 厂商前缀）等于 `kimi-k3` 或以 `kimi-k3-` 开头（版本 / 变体后缀）时，才把请求体**已显式提供**的 `top_p` 改写为 0.95、`presence_penalty` / `frequency_penalty` 改写为 0；未提供不新增。按独立分段匹配，`kimi-k30`、`not-kimi-k3`、`my-kimi-k3-old` 等仅含子串的名字不会被误判改写。
- **额度明细**：上游分四个池（每日 / 奖励 / 月度 / 充值），套餐明细按发放流水逐笔展开（`type=income` 的 `daily_grant` / `reward_grant`）。上游不给逐笔剩余 → 每日积分按「到期早的先消耗」分摊（推断）；奖励积分实测「每日额度用光后才扣」，按发放额列。流水拿不到才退回四池。到期阶梯与明细同源，参与「快过期先用」排序。
- **每日签到**：上游 2026-12 起改为网页端领每日积分。状态读 `setting_info.daily_point_claim`；`claimable` 时由可选侧车 [bridge/raccoon_captcha](bridge/raccoon_captcha/README.md) 登录官方网页点真实「领取积分」完成（滑块验证与领取写死在官方同一回调里，自己拼参数必然 `1000201`）。**主服务不再裸领**：未配侧车 / 凭证没存手机号密码 → 直接提示「需在网页端手动领取」并推到次日（结果标 `manual_required`，不计失败/告警）；侧车登录被拒 → 当天停手提示重登；验证码失败推次日，`503 claim_busy` 半小时后重试，其它临时失败走本地指数退避（同一天最多 3 次**自动**侧车尝试；管理台「立即签到」会先清零当日计数，人工不受限）。`alreadyClaimed` 按已签收口。未灰度账号回落旧流水 `daily_grant` 判定。
- **会话需重登 vs 只差绑定**（`GET /api/web/auth/v1/user_info` 的 `trusted_device`）：`device_bind_state=suspicious`（`reason=device_session_mismatch`）/ `needs_relogin=true` → 会话已绑在别的设备，心跳恒回 `400 200811 device_bind_required`、当天无 `daily_grant`，且**无自愈通道**（`devices_current_bind` 同样 400；`refresh` 只换回同一张 token），签到与活跃上报直接写「需在网页端重新登录后重新导入凭据」。而 `device_bind_state=unbound`（`session_without_bound_device`，此时 `trusted` 必为 `false`）**只差一次绑定**：签到会调 `devices_current_bind` 绑一次，绑完即 `trusted=true`、当天积分随之到账——**这两种状态不能合并判定**，否则新导入账号的 bind 入口被挡死，永远报「需重登」。**重复 bind 会永久锁死账号**：上游首次绑定自行分配 device_id，之后若再拿派生值去 bind 会被判 `device_session_mismatch`（此后 bind/心跳恒 400），故已绑会话一律沿用 `user_info` 里那台设备、不再 bind。
- **按需登录（可选，默认关）**：凭证行「更多操作 → 账号密码」填手机号与密码（也可在导入 JSON 带 `phone`/`password` / `phone_number`），打开 `RACCOON_AUTO_LOGIN` 后，签到发现「今天没发」就调 `POST /api/web/auth/v1/login_with_password` 换新会话并重核。实测口径：`phone`/`password` 走 **AES-CFB（key `senseraccoon2023`、16 字节随机 IV 前置、Base64）**，密码 ≥8 位，**不需要验证码**。限制：每天每凭证最多一次；上游拒绝（`200004 phone_or_password_verify_error`）→ 标「需重新登录」并停手；`password_status=unset` 的账号填了也登不进。接口 `PUT /api/credentials/{id}/login-secret`（都留空 = 清除），密码加密落库、**不回显**、导出不含。登录成功后调 `devices_current_bind` 绑新会话（不绑则 `trusted=false`、心跳恒 400）；绑定失败不判登录失败。`derive_device_id` ≤64 字符（上游对超长回 `500 value too long for character varying(64)`）。
- **活跃上报**：`POST /api/web/auth/v1/devices_current_heartbeat`，补 `x-client-*` 头族即 200、幂等。默认关，与 CodeBuddy / WorkBuddy Code 共用 `ACTIVITY_REPORT_ENABLED` / `ACTIVITY_REPORT_HOUR`。**并发上限约 5**（第 6 个回 `429 user_model_rate_limited`）→ `RACCOON_MAX_CONCURRENCY` 默认 2，独立节流器。该 429 实为账号×模型频率窗口（恢复中位数 25min），冷却首枪 60s、同链翻倍、封顶 30min。
- **账号级风控 `200108` / `200109`**（HTTP 429 + `"type":"rate_limit_error"`，但**不是**限流）→ `RESTRICTED`：整号长冷却、跳过整个渠道。`200108` 的封禁实测全在 24h 内（n=36，中位 388min），故 12h 起步、翻倍封顶 24h；`200109`（「非官方客户端」）取 3h 起步（实测 2h33m 仍封、3h21m 已恢复）。整渠道暂停只在 10 分钟内**全部**凭证都中招时触发，且 raccoon 只停 1h——它的风控是账号级（实测 3 个号中 2 个中招后第三个号照常 200），停 24h 只会把健康号一起闲置。冷却期内的重复命中（在途请求的迟到响应 / 强制恢复后的重放）不升级、不重置，只保留原冷却。**聊天必须带设备头**（`x-client-device-id` 等），否则上游会把「已绑定设备 + 陌生会话」判成异常调用 —— 这是这两码的主因，不是并发或频率。

### 灵犀（`lingxi`）

[WPS 灵犀](https://lingxi.wps.cn)，需真实 WPS 账号。**没有登录按钮**：凭据是 WPS 账号 cookie `wps_sid`（`lingxi.kdocs.cn` 同样可用），登录后复制整段 Cookie 或裸 sid 粘进「登录渠道」页。上游**没有 refresh 接口**，判据是上游 401，过期重贴即可。

- **同一浏览器只保留最近一次登录**：在同一浏览器配置登录另一个账号会让上一次 `wps_sid` 立刻 401（实测）。多账号需不同浏览器配置 / 无痕窗口；旧凭证会在复探中确认 401 并标「需重新登录」。**一次对话三条请求**：建 cowork 会话 → 领 credits run → `agent-runtime/chat/completions`（私有 SSE）。上游**按 run 计费** → 会话 + run 按「账号 × 模型」缓存 1 小时（不滑动续期）+ 并发单飞；`SQLNoRows` /「会话不存在」时丢弃缓存重建一次。
- **私有 SSE 与用量口径**：正文在 `choices[].text`（不是 `delta.content`），**不发 `[DONE]`**（靠 `finish_reason` 收尾）；`usage.total_tokens` 是当前上下文大小 → 自算 `prompt+completion`；`cached_tokens` / `reasoning_tokens` 是扁平字段，方向与 OpenAI 相反。**工具 schema 必须先压平**：`anyOf` / `oneOf` / `$ref` / 数组型 `type` 会让上游整轮回「AI服务异常」；`max_tokens` 要塞进 `base_llm_arguments`，`reasoning_effort` 顶层与 `llm_arguments` 各一份。
- **额度＝智点**：`total_balance` 直接进余额，赠送批次 `bonus_credits[].expire_time` 进到期阶梯（15 天窗口）；账本记「积分」；`multiplier` 直接当倍率。**签到**：任务中心 `daily_check_in`，`status=claimed` 即已签。上游对重复领取回 200 假成功（余额不动）→ 奖励按**领前 / 领后余额差**算，差为 0 时读任务状态，绝不看 HTTP 200。**错误分类**：401 → 凭证失效；402 / 额度文案 → 耗尽；403 → 瞬时；404 → 请求无效；429 → 点名模型；`AuditFailed` 换号无用；run 过期 → 重建一次。
- **`PermissionDenied`（`403` / `403000001` / 文案「无权限」）→ `RESTRICTED`，不是瞬时**：这是**账号对话通路权限被收回**，与限流/凭证失效都不同——cookie 完全有效（账号面 `profile` / `balance` / `tasks` / `plans` 全 200、额度也在），只有对话面被拒。处置是账号级长冷却（6h 起、按命中翻倍、封顶 3 天），当前请求不再换号，管理台标「上游拒绝该账号的对话通路（换号/重贴无效）」。2026-12-01 实测三个账号 × 四条通路（agent-runtime HTTP / `cowork_web` WS / `cowork_client` WS / `ai-gateway`）× 10 个 `X-Client-Type` 枚举值**全部命中**，故 `magpie-wps-lingxi` 那条「403 回落 `cowork_web`」在本渠道**不成立**。判据见 `provider/lingxi/events.py` 的 `_PERMISSION_DENIED`。
- **ToS 灰区**：复用登录态并伪装桌面客户端（`X-Client-Type: lingxi_claw` + `x-kso-app-name/app-version/device-id`），见 `provider/tos.py`。

### GitHub Copilot（`copilot`）

GitHub Copilot 个人订阅（PROPOSAL §8.3 首批）。**两层凭证**：用户持长期 GitHub token（`gho_…`），上游只认约 30 分钟的**短期 Copilot token**——后者由 `provider/copilot/client.exchange` 现换现用，聊天回 401 且尚未吐帧时强制重换一次，预刷新任务按 `expires_at - 5min` 提前换。落库只有 GitHub token，故凭证能自愈。

- **登录**：GitHub OAuth 设备码（`poll` 轨，`app.state.upstream_auth["copilot"]`）。手工导入贴 `{"github_token": "gho_…"}` 也可（没有 GitHub token 时短期票过期只能重登）。**端点**：聊天 `api.githubcopilot.com`（带 `Copilot-Integration-Id` + `Editor-Version` 伪装），换票 / 额度 `api.github.com`；两者都在 `COPILOT_ALLOWED_ENDPOINTS` 白名单里。
- **额度**：`copilot_internal/user` 的 `quota_snapshots`，按套餐取真正约束聊天的快照：付费档 `premium_interactions`，免费档（`free_limited_copilot`）该快照恒为 `0/0` 表示「无此权益」而非耗尽，落到 `chat`；两者都没有（新套餐 / 上游字段改名）判「未知」而非「耗尽」——`completions` 是补齐式自动补全额度，**不计入聊天额度**，不做兜底，免得用户按补全余量判断「还能聊多少」。换票端点 403（GitHub 防爬）时回退用 GitHub token 本身当 Bearer，有效期 30 分钟后由预刷新重试换票。
- **错误分类**：401/403 → `DEAD`（换票即恢复）；402 → `CREDIT`；400/404/422 先看响应体：点名「模型不可用」（`model_not_supported` / `unsupported_api_for_model` / `not accessible via`）→ `BLOCKED`（(账号, 模型) 负缓存，重试无意义的模型由探活判死并从列表摘除），否则 `INVALID`；429 → `SOFT`；5xx → `OTHER`。不新增冷却逻辑。
- **模型表**：上游 `/models` 是「产品线候选表」而非「本账号可用表」，故入表前按元数据剔除本渠道 chat 出口调不通的条目：非 `chat` 类型（向量 / 决策）、 `policy.state=disabled`、以及 `supported_endpoints` 不含 `/chat/completions` 的（只走 `/responses` 的新模型，客户端未实现）。免费档额度不足的模型由 `BLOCKED` 负缓存 + 探活兜底。**ToS 灰区**：个人订阅条款禁止转售 / 共享席位，见 `provider/tos.py`。

### Qwen Code（`qwen_code`）

Qwen Code 的 Qwen Subscription 档（PROPOSAL §8.3 首批）。聊天走 OpenAI 兼容端点（`api.qwen.ai/compatible-mode/v1`）+ 设备码登录，无私有签名、无设备指纹。

- **登录**：设备码 `poll` 轨（`app.state.upstream_auth["qwen_code"]`）。与官方 CLI 同口径：`auth.qwen.ai/api/oauth/device/code`、`client_id=qwen-code-cli`、 `scope=model:invoke profile:read`、form-urlencoded、UA `QwenCode/…`。阿里云 WAF 对默认 httpx/Python UA 回 200 验证页（不是 JSON），故登录与刷新必须带 CLI UA。**旧 `chat.qwen.ai/api/v2/oauth/*` 已下线**（回 WAF HTML 页，直接 `response.json()` 会 500）。手工导入贴 `{"access_token": "…"}` 也可。
- **模型**：`GET /models`（`display_name` / `context_window_tokens` / `input_modalities` 透传能力与上限）。**刷新**：`auth.qwen.ai/api/oauth/token`，标准 `grant_type=refresh_token`， **refresh_token 一次性轮转** → 整份写回；上游点名 `invalid_grant` 等废票标记时抛 `UpstreamReloginRequired`，由刷新任务标成「需重新登录」，不反复重试。
- **网关地址**：凭证里的 `resource_url` 优先，缺失回落 `api.qwen.ai/compatible-mode/v1`。**额度**：该档没有额度接口 → 一律判「未知」（照样能聊天），不判「耗尽」。**错误分类**：401/403 → `DEAD`；402 → `CREDIT`；400/404/422 → `INVALID`； 429 → `SOFT`；5xx → `OTHER`。**ToS 灰区**：条款禁止自动化与共享，风控按账号 + IP，见 `provider/tos.py`。

### MiniMax Code（`minimax_code`）

MiniMax Code 桌面端的 OAuth 档（PROPOSAL §8.4）。**与「M Plan 订阅 Key」是两条通道**，不要混：付费订阅 Key 走官方公开端点，配 `GENERIC_CHANNELS=名字=https://api.minimax.cn/anthropic#anthropic` 即可（见下节），不需要本渠道；本渠道花的是**每日签到积分**（400/日，第 4/7 天 1000，周 4000，30 天有效），官方明写「仅限 MiniMax Code 使用」，只有这条路能用掉。

- **登录**：设备码 + PKCE `poll` 轨（`app.state.upstream_auth["minimax_code"]`）。与官方客户端同口径：`client_id=mcode-public`、`scope=agent.default`、 `audience=agent-backend`，主机 `account.minimax.cn`（国际站 `account.minimax.io`，由 `MINIMAX_CODE_REGION` 决定）。两个上游怪癖已处理：无 `device_code` 时轮询参数换 `user_code`；`interval` 是毫秒（自动折算成秒）。登录后读 `data.userInfo.{userID,name}` 补账号身份，昵称优先用上游 `name`（缺失用打码手机号/账号 id），不再是清一色「MiniMax Code」。手工导入贴 `{"access_token": "…", "refresh_token": "…"}` 也可（昵称可手填）。
- **聊天**：`{region host}/mavis/api/v1/llm/v1/messages`，标准 Anthropic Messages （复用 `provider/generic/protocol.py` 的载荷翻译与 SSE 解析）。头族伪装官方桌面端（`X-Mavis-*` / `MiniMaxAgent` UA）。`M3.1-Flash` / `M4` 是 `forced_on` 模型，上游拒绝 `thinking.type=disabled`；请求没显式带 `thinking` 时自动补 `{"type": "adaptive"}`（否则会被当成关闭思考回 400）。
- **模型**：先读上游公开目录 `{region host}/mavis/api/v1/models?region=&buildEnv=prod` （桌面端同款，按 `model_order` / `whitelist` 过滤 `enabled:false`），再按当前凭证的 `get_membership_info.model_display.access_state` 只保留 `available`—— 免费档的 `M4` 标 `upgrade`，展示出来也只会 402。目录/会员接口失败才回落内置静态表；`MINIMAX_CODE_MODELS` 可整体覆盖，格式 `id:名称:上下文:输出` （名称与两个数字可省略）。免费积分实际只能打 `M3.1-Flash`，`M4` / `M3` 需要 M Plan 或购买积分。
- **额度**：四级兜底。① 现行路径 `token_plan_credit`（OAuth）取 `sk-cp-` 计划 key，再读 `{open-platform}/v1/token_plan/remains`（M Plan 的 5h/周窗口）；② 旧 `coding_plan/remains`（OAuth + `X-Group-Id`）；③ **积分账本** `{matrix}/minimax-cloud/api/v1/credit/details`——免费账号的唯一真实余额，逐笔给 `granted_amount` / `remaining_amount` / `expire_at_ms`，因此还能生成 **到期阶梯**（调度优先花快过期的积分）；④ 汇总 `get_membership_info.op_credit_summary.total_remaining_amount` 兜底（`token_plan_credit` 的 `total_credits` 对免费号恒为 0，不能拿它判余额）。 M Plan 窗口响应是 `model_remains[]` 的**百分比**口径（`current_interval_*` 5 小时窗、`current_weekly_*` 周窗；兼容老协议的 `*_used_percent` 字符串与 `usage_count` 剩余量），取最紧的窗口当整体额度；全部来源都失败才返回**未知** （`probe_failed`），绝不返回「已耗尽」。
- **签到**：`signin/status` / `signin/claim`（主机 `agent.minimaxi.com`）。query 里的 `user_id` **必须是数字 `realUserID`**（官方 `resolveAuth` 以它为签到前提）—— 传短 `userID` 或空串时上游仍回 200，但发放会落到别的口径，表现正是「签到成功、积分账本里没有这笔」。签到/积分请求必须使用**桌面端浏览器 UA**（`MiniMaxAgent Mozilla/5.0 … MiniMax/3.1.27 …` + `X-Mavis-Desktop-Channel: desktop`，`desktop_version=3.1.27`），且 gateway query 的 `client` 必须是 `desktop`：2026-12-17 起网关按 UA、2026-12-30 起再按 `client` 把脚本 / TUI 请求（`client=mcode`）降级为「合成成功」回执，积分不入账。响应缺 `data` 或缺 `claim_result` 都视为协议违规；`claim_result=1/2` 后还要复核 `credit/details` 是否有**北京时间今天**的签到发放，没有则按失败处理，不封账到当天。**刷新**：refresh_token 一次性轮转 → 整份写回。
- **错误分类**：401/403 → `DEAD`；402 → `CREDIT`，但账号**还有积分**时会降级为模型级 `BLOCKED`——免费号请求 M4 回 402 时 M3.1-Flash 同一时刻可用，按账号级冷却会把整个号锁到次日 04:00；400/404/422 → `INVALID`；429 → `SOFT`；5xx → `OTHER`；业务码 `1000048` → 需重新登录。**ToS 灰区**：复用桌面端 OAuth 并伪装官方头族，官方 FAQ 只说「可多工具同时使用、额度共享」，未明确允许第三方中转，见 `provider/tos.py`。

### 通用上游（`generic`，可选）

接**标准 OpenAI 兼容端点**（Command Code、Kimi Code、MiniMax、智谱免费档、自建 vLLM / LiteLLM 等）：无逆向、无私有协议，端点自填，凭证是本部署持有的真实 key。
```bash
# .env
GENERIC_API_ENDPOINT=https://api.example.com/v1
GENERIC_MODELS=gpt-6.2,kimi-k3.1-pro     # 可选：上游没有 /models 时的静态表
GENERIC_CHAT_MIN_INTERVAL=0               # 可选：压低 RPM
# 可选：额外实例（多渠道）——每条一个独立渠道 id，可选 `#协议` 后缀
GENERIC_CHANNELS=groq=https://api.groq.com/openai/v1;minimax=https://api.minimax.io/anthropic#anthropic
```

- **留空 = 不启用**：`GENERIC_API_ENDPOINT` 为空的部署里没有这条渠道（`/v1/models`、凭证页、ToS 提示都不出现）。**凭证**：`{"api_key": "sk-…"}`（也接受裸 key / `token` / `accessToken`），进加密池，可多把轮换。**端点校验**：`GENERIC_ALLOWED_ENDPOINTS` 非空只放行名单内；留空放行任意 **https** 端点。`http://` 仅允许回环（`localhost` / `127.0.0.1` / `::1`）——凭证是真实 API key，明文 http 打内网等于把 key 交给同网段任何人。内网自建请配 https（自签可走反代）或只监听回环 + 隧道。任何情况下都拒 `file://` 等非 HTTP scheme。
- **错误分类与 Zen / Kilo 相反**：那两家无凭证，401 只是「要付费 key」→ 跳过渠道；这里 **401/403 = key 废了 → 硬禁用**；402 → 余额不足，429 → 限流，5xx → 其它。**能力**：聊天、模型列表。无签到 / 成长 / 活跃上报 / 刷新 / 额度查询，对应任务自动跳过。
- **多渠道**（`GENERIC_CHANNELS`）：`名字=端点[#协议]` 用 `;` 分隔，每个实例是一条**独立渠道**——独立统计键、独立节流桶、独立 `@名字` 后缀、独立凭证池、独立 `PROVIDER_PROXIES` 条目。名字即渠道 id，须匹配 `[a-z][a-z0-9_-]*`、不得与内置渠道重名、不得叫 `generic`（内置那条请用 `GENERIC_API_ENDPOINT`）。端点走与内置那条**同一份**白名单校验（`GENERIC_ALLOWED_ENDPOINTS` 对全部实例生效，看到的是剥掉后缀的纯端点），`GENERIC_MODELS` 静态表也共用。ToS 评级沿用 `generic` 的 green。管理台的导入下拉会列出这些名字（后端 `GET /api/credentials` 的 `generic_providers` 下发，前端不穷举）。
- **可选协议后缀**：缺省 `#openai`（存量配置行为不变）。写 `#anthropic` 时出站改打 `{端点}/v1/messages`，鉴权换 `x-api-key` + `anthropic-version: 2023-06-01` 头、体按 Messages 形状（`system` / `max_tokens` 顶层字段），响应折回中立事件后照旧对外发 OpenAI 形状——用于只给 Anthropic 原生出口的官方套餐（MiniMax M Plan 的 `https://api.minimax.io/anthropic`、Command Code 等）。这类实例没有向量端点。非 `openai` / `anthropic` 的后缀在配置解析期就报中文错误、服务不启动。

### Kiro（`kiro`）

Kiro（AWS CodeWhisperer 血统，PROPOSAL §8.2 P1 → 已接）。AWS EventStream 事件流（`runtime.*.kiro.dev/generateAssistantResponse`）+ AWS Builder ID 设备码 + PKCE（AWS SSO OIDC：`client/register` → `device_authorization` → `token`）。登录走 `poll` 轨（`app.state.upstream_auth["kiro"]`），刷新走 `client.refresh`（带注册客户端 `clientId`/`clientSecret`）；无公开模型目录 / 额度接口，模型用内置静态表、额度判「未知」。**仅接入部署方自有账号**，AWS 条款禁止共享 / 转售。协议契约见 `src/provider/fixtures/kiro/`，回放见 `tests/provider/kiro/`。手工 `{"access_token": "…"}` 导入亦可。

### 按渠道出站代理（可选）
```
PROVIDER_PROXIES="codebuddy=http://127.0.0.1:7890;qoder=socks5://127.0.0.1:1080"
```
格式 `渠道=代理URL;渠道2=代理URL2`，协议 `http/https/socks5/socks5h`，留空 = 全直连。作用该渠道全部出站（聊天、额度、模型拉取、后台任务、OAuth）。**启动期项**，改后重启；未知渠道 / 非法协议 / 缺 `=` → 启动失败。`HTTP_PROXY` 等不采信（`trust_env=False`）。容器内 `127.0.0.1` = 容器自身，代理跑宿主写 `host.docker.internal`（compose 已声明 `extra_hosts`）；只校验格式不校验可达。

## 出口协议

### Responses API（Codex CLI）

`POST /v1/responses` 提供 Responses 子集，与 chat 共用选号 / 冷却 / 轮换 / 统计 / 粘性：
```bash
export CODING2API_KEY=sk-你的key
codex -c "model_providers.coding2api={ name='coding2api', base_url='http://127.0.0.1:8000/v1', wire_api='responses', env_key='CODING2API_KEY' }" \
      -c model_provider=coding2api -c model='glm-5.2' '你的任务'
```
支持文本、流式正文、思考摘要、函数工具、`finish_reason=length` → `response.incomplete`；`text.format` → chat `response_format`；part `input_text` / `text` / `output_text` → text，`input_image` → `image_url`。**不支持** `store=true` / `input_file` → 400；`previous_response_id` **支持**（服务端拼回历史）：按「响应 id + api key + 模型」把上一轮的最小前缀（chat messages + 正文，落 SQLite `response_sessions`）拼回 `input`，客户端每轮只发增量；未命中（不属于本 Key / 本模型、超过 `RESPONSES_SESSION_TTL_SECONDS`（默认 86400）或被 `RESPONSES_SESSION_MAX_PER_KEY`（默认 200，按最旧淘汰）挤掉、或上一轮含工具调用）→ 400 并提示全量重发。`RESPONSES_SESSION_CACHE=false` 关闭该特性（恢复一律 400、要求全量重发）；`include=["reasoning.encrypted_content"]` 收但忽略。工具表：`function` 直译；`namespace` 只展开默认 `functions` 组（其余丢弃——客户端按 `(namespace, name)` 查表，展平名会被当成不存在的工具）；`custom`（freeform `apply_patch` 等）桥接成单参数 `{input: string}` 的 function，历史里的 `custom_tool_call` / `custom_tool_call_output` 可回放，出口按名单还原为 `custom_tool_call` + `input`（流式含 `response.custom_tool_call_input.delta/.done`，参数畸形时保留原始数据回落 `function_call`）；连续的 `reasoning` / assistant 消息 / 工具调用合并为同一条 assistant 回合；`web_search` / `web_search_preview` 由**网关自己执行**（同一套 `/v1/tools/search` 能力：模型白名单与配额准入之后、调上游之前用最后一条 user 文本检索（同一 turn 内工具结果回传的续接轮——`input` 末尾为工具输出项——不重复检索），命中插到首条 `system` 消息供引用，并在 `output[0]` 回填一条带 `action.query` + `results` 的 `web_search_call`；检索失败 → 可读 400，不静默丢弃；每次实际检索落一条脱敏 `usage_events` 工具计量行（`tool_type='web_search'` / `tool_calls=1` / `tool_results`，不存查询与结果正文，不计入请求数/成功率），统计按用户/Key/模型/渠道/小时汇总 `tool_calls` 与 `tool_ok_count`；响应 `usage.tool_usage.web_search.num_requests` 对齐 OpenAI（上游已报计数与网关执行次数取较大值去重，不叠加））；`tool_search` / `image_generation` / `file_search` 等其余托管工具仍**跳过不报错**。

`POST /v1/responses/compact`（Codex 长会话的服务端压缩）**不做服务端压缩** → 鉴权同 `/v1/responses`（无 Key 401），返回 400 `invalid_request` 可读错误（提示客户端侧压缩或改用 `/v1/responses`），而不是裸 404 让客户端弹无关兜底文案；该路径早退，不选号、不占凭证、不写 usage / 成本统计、不参与冷却。

### chat 入站校验

- **`response_format`**：只放行 `{"type":"text"}`、`{"type":"json_object"}`、`{"type":"json_schema","json_schema":{name, schema, description?, strict?}}`，畸形 / 未知 → 400。Responses `text.format` 共用这段。
- **`messages[].role` 白名单**：只放行 `system` / `user` / `assistant` / `tool` / `developer`，其余入口就地 400（`messages[i].role must be one of ...`），不发上游、不冷却、不记失败。`developer` 放行后由各渠道出站归一为 `system`（`provider.base.normalize_developer_role`）。非字符串 `role` 保留 `role must be a string`。
- **出站剥离客户端侧提示键**：chat 出站体顶层固定剥离 `store` / `prompt_cache_retention`（上游不认；嵌套对象内同名字段不动），仅 debug 记被剥键名、不记值。Responses 出口的 `store` 校验不变。
- **入站压缩**：支持 `Content-Encoding: gzip`（不少客户端与反向代理默认压缩请求体），读取层就地流式解压，并按**解压后**明文量判 16MB / 8KB 上限。`br` / `zstd` 等其余编码回 `415 unsupported_content_encoding` 并说明支持范围；坏 gzip 交给 JSON 解析按 400 处理。

### Anthropic Messages API（Claude Code）
```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8000/anthropic
export ANTHROPIC_AUTH_TOKEN=sk-你的key     # 或 ANTHROPIC_API_KEY（走 x-api-key）
claude
```

- **入口**：`/anthropic` 前缀是 Anthropic 兼容链路（`/v1/models`、`/v1/messages`、`/v1/messages/count_tokens` 各一条同 handler 别名），所以 base 直接指 `.../anthropic`，Claude Code 拼出的 `{base}/v1/*` 全部命中；根的 `/v1/*` 保持原样。
- **错误信封**：`/v1/messages`（含 `/anthropic` 别名与 `count_tokens`）的非流式 HTTP 错误按 Anthropic 形状 `{"type":"error","error":{"type":…,"message":…}}` 返回——401 鉴权、400/404 模型 / 参数、429 Key 配额（`rate_limit_error` + `Retry-After`）、413 请求过大、503 暂停 / 池耗尽、500 未处理；`/v1/chat/completions`、`/v1/responses` 与管理端点仍是 OpenAI 信封。**鉴权**：`x-api-key` 与 `Authorization: Bearer` 都接受（`/v1/models` 同）。
- **模型名**：`GET /anthropic/v1/models` 返回 `anthropic/<渠道>/<模型>` 合成 id 列表（Anthropic 形状，`limit` 默认全量；被 `limit` 截断时 `has_more` 转 `true` 表示还有下一页；`after_id` / `before_id` 仍忽略，不做游标分页）——base 指 `.../anthropic` 时 Claude Code 直接列出合成 id，无需手填 `ANTHROPIC_MODEL`；要强制指定渠道再手填 `ANTHROPIC_MODEL=anthropic/<渠道>/<模型>`（base 指根路径时 `/v1/models` 仍是扁平名，也没有合成 id）；`<渠道>` 即 `模型@渠道` 里的渠道 key（`codebuddy` / `trae` / `kilo` / `generic`，或 `GENERIC_CHANNELS` 里配的实例名），id 原样提交给 `/v1/messages` 就会钉死该渠道。
- **流式**：`message_start` → `content_block_*` → `message_delta` → `message_stop`，无 `[DONE]`；thinking 块在 `content_block_stop` 前补 `signature_delta`。**缓存命中**：usage 拆两笔——`input_tokens` 只计未命中，命中另记 `cache_read_input_tokens`；上游报 `cache_creation_input_tokens` 时同样从 `input_tokens` 扣除并单列（未报则不补 0 占位）。**`count_tokens`**：本地估算，不转发。**图片**：`image` 块归一为 chat `image_url`。
- **不支持 → 400**：`document` 块、`source.type=file`、Anthropic 服务端工具。
- **`cache_control` 透传**（默认开）：落点同 Anthropic（`system`、内容块、`tool_result` / `tool_calls` 顶层、`tools` 顶层），只校验结构。实测 codebuddy / codebuddy_intl / trae / qoder / codearts / kilo 接受；zen 因上游 `403 FreeTierError`、officeace / 小浣熊 / 灵犀因探针环境无凭证，均记为**无法验证**（三态口径与逐家依据见 `PROPOSAL.md` §7.1）。脚本 `scripts/probe_cache_control.py`（默认干跑，真实出站需 `--real-upstream`）。

### Gemini（google-genai / REST）
```bash
export GEMINI_API_KEY=sk-你的key
export GOOGLE_GENAI_BASE_URL=http://127.0.0.1:8000   # SDK 自拼 /v1beta
```

- **入口**：`POST /v1beta/models/{model}:generateContent`、`:streamGenerateContent`（`?alt=sse`）、`:countTokens`；`GET /v1beta/models`。鉴权 `x-goog-api-key` → `?key=` → `Authorization: Bearer`。另有 OpenAI 兼容别名 `GET /v1beta/openai/models`（`base_url` 填 `.../v1beta/openai` 时 SDK 调它，返回体与 `/v1/models` 一致，额外收 `x-api-key`）。
- **入站映射**：`contents[].parts`（`text` / `inlineData` / `functionCall` / `functionResponse`）、`systemInstruction`、`generationConfig`、`tools[].functionDeclarations`、`toolConfig.functionCallingConfig`。**出站**：`candidates[].content.parts`（text / thought / functionCall）+ `finishReason` + `usageMetadata`；流式每帧一个完整响应，终止帧带 `finishReason`（无 `[DONE]`）。
- **不支持 → 400**：服务端工具（`googleSearch` / `codeExecution` / `retrieval`）、`candidateCount != 1`、非 `text/plain` / `application/json` 的 `responseMimeType`。`thinkingConfig` / `topK` 丢弃。

### 内置检索（`/v1/tools/search`、`/v1/alpha/search`、`/v1/fetch`）

上游 CodeBuddy / WorkBuddy Code 官方 CLI 自带 web search 与抓取，本服务开成独立出口——**不接第三方搜索 API**，零外部依赖。
```bash
curl -X POST http://127.0.0.1:8000/v1/tools/search \
  -H "Authorization: Bearer sk-你的key" -H 'Content-Type: application/json' \
  -d '{"query":"opencode zen free models","max_results":5}'

curl -X POST http://127.0.0.1:8000/v1/fetch \
  -H "Authorization: Bearer sk-你的key" -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/post","prompt":"提取要点"}'
```

- **搜索入参**：`query`（必填，≤1000 字）、`max_results`（默认 5，夹到 1–20）、`allowed_domains`、`blocked_domains`（拼成 `-site:`）、`freshness`；出参 `{provider, results:[{title,url,snippet,site?,favicon?}], total_results, response_time_ms}`。
- **Alpha 出口**（`/v1/alpha/search`）：入参同时接受 Codex CLI 的真实形状 `{"commands":{"search_query":[{"q":"…"}]}}` 与上面的 `{query}`（外层 `max_results` 等字段照旧生效）；出参在原生字段外补 `results[].text`（缺 `snippet` 时回填）与 `output`——**字符串**，每条按「标题 / URL / 正文」拼成一段，空结果为空串。
- **抓取入参**：`url`（仅 http/https）、`prompt`、`max_length`（默认 20 万字符）；出参 `{url, content, content_type}`，上游**只接受文本页**。**调度与失败**：走同一凭证池，403 自动换号；上游业务码拒绝 → 400 / 429 / 403，无可用凭证 → 503 + `Retry-After`，上游 5xx → 502。**不落用量明细**（不消耗 token，落库会污染口径）；仅 CodeBuddy / WorkBuddy Code（国内 / 国际）实现。

### CC Switch 一键导入

「API Key 管理」页生成 `ccswitch://` 深链（Claude Code / Codex CLI / OpenCode 各一按钮），入口：建 Key 成功对话框、Key 列表每行。深链含 Key 明文 → 仅主动打开时生成。需 CC Switch v4.0.10+；endpoint 随 `apiFormat`（Anthropic 到根、OpenAI 到 `/v1`），无 Gemini 出口。

### 余额查询

`GET /v1/user/balance` 兼容 DeepSeek 形状，供 Cherry Studio / cc-switch 显示余额；数据来自额度探测缓存：
```json
{
  "is_available": true,
  "balance_infos": [{"currency": "credits", "total_balance": "60.00",
                     "granted_balance": "0.00", "topped_up_balance": "0.00"}],
  "balance_known": true,
  "providers": [{"provider": "codebuddy", "remaining": 50.0, "total": 150.0, "credentials": 2}]
}
```
从未探测成功 → `balance_known` = `false`（未知，不是 0）。

### 池健康检查与指标

- `GET /health`：只回 `{"status":"ok"}`，**存活探针用这个**；`GET /healthz` 额外给凭证池计数，`ready == 0` → 503（就绪探针 / 告警）。两端点不鉴权、接受 `HEAD`；四类计数互斥（`ready` / `cooling` / `paused` / `disabled`），合计 = `total`。**升级注意**：`/healthz` 从「恒 200」改为「ready=0 时 503」。
- `GET /metrics`（Prometheus）：默认开；`METRICS_ENABLED=false`（可热更）→ 404。`METRICS_TOKEN` **留空时只放行回环对端**（本机 `127.0.0.1` / `::1`，公网与内网其它主机一律 401）；设了 token 则要求 `Authorization: Bearer <token>`。公网入口（Caddy / nginx 模板）另已摘掉该路径。
- **OTLP 导出（可选）**：`OTLP_ENDPOINT` 非空即每 `OTLP_EXPORT_SECONDS` 秒 `POST {endpoint}/v1/metrics`（OTLP/HTTP JSON，**不引入 SDK**）。只导 `gen_ai.*` 指标（供应商 / 模型 / token / 延迟 / TTFT / 错误类型），**绝不导出** `gen_ai.input.messages` / `output.messages` / `system_instructions` 或任何正文；非回环端点强制 https，失败只告警一次、不拖垮服务。

| 指标 | 类型 | 标签 | 数据源 |
|---|---|---|---|
| `coding2api_requests_total` | counter | `provider` / `model` / `status` | `usage_hourly` |
| `coding2api_tokens_total` | counter | `provider` / `type` | `usage_hourly` |
| `coding2api_credentials` | gauge | `state` | 凭证池 |
| `coding2api_upstream_errors_total` | counter | `provider` / `kind` | 进程内计数（重启归零） |
| `coding2api_task_failures_total` | counter | `task` | 进程内任务运行态（重启归零） |

不含 `credential_id` / `api_key_id` / `username`（高基数）。`requests_total` / `tokens_total` 读永久小时汇总，跨重启单调。

## 策略与护栏

### API Key

- **渠道绑定**：多选，逗号分隔渠道（`trae,codebuddy`）→ 该 Key 只在选中的渠道凭证里选号；管理台勾选保持已选顺序（新选追加末尾，不按展示序重排），后端限制最多 128 条、单条 ≤128 字符（与模型白名单同一常量），超限 400；模型只属选区外的渠道 → 400 并指出实际归属；选区内有多家但模型只挂其中部分 → 自动再收窄到真正提供该模型的那几家。留空 = 跨渠道自动（全部渠道生效）。纯白名单：不支持排除写法，想避开个别渠道就先勾选其余全部（等于把剩余渠道显式写进配置）。
- **来源 IP 白名单**：逗号分隔 IP / CIDR，写入时规范化（`10.0.0.1` → `10.0.0.1/32`），名单外 → 403。默认不采信 `X-Forwarded-For`；仅 `TRUST_PROXY=true` 按 XFF 取最后一条。
- **模型白名单**：逗号分隔模型名或 fnmatch glob（`glm-*,kimi-k3`），大小写不敏感，`模型@渠道` 后缀不参与匹配；名单外 400，`/v1/models` 也只列名单内。
- **到期**：epoch 秒，留空 = 永不过期；到期后 401（与「Key 不存在」同文案）。
- **配额**：六项独立，`0` / 留空 = 不限——`daily_requests` / `daily_tokens` / `daily_cost_usd` / `rpm` / `tpm`（按预估值）/ `max_concurrency`。当日类按北京时间自然日，速率 / 并发为进程内滑动窗口；超限 429 + `quota_exceeded`，`Retry-After` 指向可重试时刻；异常一律放行 + warning。**`daily_cost_usd` 是 fail closed 口径**：窗口内只要存在「有 token 但价表里查不到价」的请求，就按已达上限阻断（成本量不出来时不能假装有配额）——所以给这个限额前先确认价表覆盖你实际在用的模型。
- **自助查询**：`GET /v1/usage?days=1|7|30` 返回自己的用量、剩余额度、当前速率占用。
- **编辑策略**：`PUT /api/api-keys/{id}` 改名称 / 渠道绑定 / 来源 IP 白名单 / 模型白名单 / 到期时间（明文与 id 不可改，换 Key 必须重新签发）。**未提供**的字段保持原值，传空串（`expires_at` 传 `null`）= 清空该项；改的是鉴权每次现读的列，下一个请求即生效，审计 `api_key.update` 带字段 diff（不含明文）。
- **窗口用量**：列表 `?window=today|7d|30d`（默认 `today`），按含今天在内的最近 N 个自然日聚合每把 Key 的请求数 / token / 成本；无明细返回 0。

### 凭证暂停与批量运维

- **暂停** = 摘出对话 + 签到 / 预刷新跳过；其余后台任务（额度探测、成长、活跃上报）照常。适用「不接聊天、积分继续领」。≠「已禁用」（渠道判定会话失效后的系统禁用）。同一开关 `POST /api/credentials/{id}/toggle`；**`enabled=true` 会一并解除硬禁用**（否则留下 `enabled=1` 且 `disabled=1` 的僵尸态：点了「取消暂停」界面仍显示 session dead）。Zen / Kilo 是虚拟占位行，**暂停是永久停用的唯一方式**；暂停也会把该渠道从模型列表摘掉。
- **批量**：`POST /api/credentials/batch`，`{action: "probe"|"toggle"|"checkin"|"revive"|"growth", ids: [...], enabled?, force?, allow_irreversible?}`，一次 ≤200 条，重复 id 去重。`growth` 对每条选中凭证各跑一遍单条成长中心逻辑（不新增聚合语义，子动作范围与单条一致），出网调用与 `probe`/`checkin` 同受 `BATCH_CONCURRENCY`（4）约束，逐条隔离：单条失败只记该条 `ok=false` + 受控原因，整批仍 200。
- **批量 `growth` 默认跳过不可逆动作**（开盲盒 / 连登兑换 / 补登卡 / Buddy 盲盒）：请求体显式 `allow_irreversible: true` 才执行，避免一键多号误消耗。整轮只剩 `skipped`/`idle` 的行带 `skipped: true`，前端据此说明「没改动任何额度」而不是报失败。
- **批量导入**：`POST /api/credentials/batch-import`，`{items: [{provider, credential, nickname?, tags?}]}`，一次 ≤100 条；坏条目进 `failed`（带 `index` 与原因），同渠道解密后内容一致进 `skipped`。支持粘贴 JSON 数组 / JSONL 或选文件。
- **单条导出**：`GET /api/credentials/{id}/export` 返回与导入同形的 JSON（含明文凭证，仅 admin / operator，落 `credential.export` 审计）。
- **「恢复」≠「取消暂停」**：`revive` 解系统硬禁用（需先重新登录），`toggle enabled=true` 才取消暂停（顺带清硬禁用，但不动冷却）。`revive` 默认保留上游点名的冷却（限流 / 余额 / 权益 / 风控）：清掉只会立刻再撞一次。强制清除走 `force=true`（前端「强制恢复」）。签到失败回 `ok=false` + 可读 `message`，不 500。审计只记一条汇总，写失败只 warning。

### 凭证限额与在途

- **限额护栏**（行内「设置限额」，四项独立，全空 = 不受限，判定在选号前）：保留积分（剩余 ≤ 值 → 整号停用，余额未知不猜）、每日 token 上限、每日积分上限、按模型 token 上限（`{模型: 上限}`，只停该模型）。当日 = 北京时间自然日。写入 `PUT /api/credentials/{id}/limits`（整体替换，即时生效，审计 `credential.limits`）。
- **凭证级模型白名单**（同一对话框）：`allowed_models` = fnmatch glob、逗号分隔，`''` = 不限制，语法与 API Key 的模型白名单一致。**只作用于对话 / 推理选号**：不在列表里的模型不选这个号，但不硬禁用、不写冷却，换个模型立即可用；签到 / 刷新 / 探活 / 额度探测 / 模型列表等后台路径不受限。模型名无法判定（空 / `auto`）时放行，避免把池子摘空。**账号级模型黑名单**（`blocked_models`，同语法同语义，与白名单取**交集**、黑名单优先；条目额外支持 `re:` 前缀，剥前缀后按 Python 正则整串匹配、默认区分大小写，非法正则按不命中并记日志，例如 `re:^gpt-4(o|1)$`）：某号被某模型封了（`11102` 负缓存 / `6004` 模型限流）时只摘掉那一个模型，不必整号停用。同样只影响选号、不硬禁用、不写冷却；模型名无法判定时**不摘号**（黑名单 fail open —— 摘错号会直接减少可用容量）。
- **不可续期标注**：凭证行在剩余时间后追加「不可续期」——该凭证**没有刷新凭据**（手工粘贴的 bearer-only token），到期只能重新粘贴。判定在写入口按凭证结构派生（`refresh_token` / 驼峰 `refreshToken` / `github_token` / `wps_sid` / `access_token` 任一存在即算可续期，**不认**驼峰 `accessToken`），**只在有到期时间时**判定；读路径对老库行按需派生一次。与「刷新令牌已失效」（需重新登录，`disabled_reason`）是两回事：前者是结构性的、重试无意义。升级时自动回填/纠正老库 `refreshable`：未判定的行按凭证结构解密判定一次；历史误标成 1、但明文其实带刷新凭据的行清回 NULL（TRAE 驼峰 `refreshToken` 曾被误标，纯显示问题）。
- **凭证批量导出** `POST /api/credentials/export`（`{ids: [...]}`，≤200 条）：输出 `{credentials: [...], failed: [...]}`，条目与「批量导入」同形，可原样回灌；逐条隔离（解密失败 / 不存在只进 `failed`，带受控原因），与单条 `/export` 同一脱敏（去 `web_cookie` / `password`）、同一 `credential.export` 审计、`no-store`。**并发编辑冲突**：编辑端点带 `expected_updated_at`（列表每行已返回），不匹配回 `409 credential_conflict` 并附当前行快照；管理台提示「已被他人修改，请刷新」。版本号只在**人工编辑**时推进，后台轮询/冷却写入不推进，所以打开着的编辑页不会被自己刷成过期。
- **在途上限** `MAX_INFLIGHT_PER_CREDENTIAL`（默认 0 = 不限，可热更）：同一凭证并发达到该值后不再参与选号；计数进程内，租约在请求结束时释放，另有 600s TTL 兜底。**兼作负载键**：插在「免费优先」之后、到期额度之前 → 并发自动摊到空闲号。
- **延迟档** `LATENCY_ROUTING_ENABLED`（默认 **false** = 关闭，可热更）：开启后在同一健康档、同分凭证之间按**最近窗口内 p50 延迟升序**（快者优先）选号，插在剩余积分之后、`credential_id` 之前——即延迟仍压不过免费优先 / 在途 / 到期额度 / 健康度，`credential_id` 仍是最终兜底。口径：只读 `usage_events` 已有的 `latency_ms`（**只算 `ok=1` 的成功请求**，失败耗时是超时路径不代表正常速度），按**模型 + 凭证**聚合（跨模型比延迟无意义），用中位数而非均值（一两条超时不会拉偏）；窗口 `LATENCY_WINDOW_SECONDS`（默认 1800s，≤0 = 无数据）、样本阈值 `LATENCY_MIN_SAMPLES`（默认 5，不足视为无数据并排在有样本之后）。聚合结果按模型做 30s 进程内缓存，不加表、不加列、不改 schema。关闭时排序键逐字节不变。
- **成本档** `COST_ROUTING_ENABLED`（默认 **false** = 关闭，可热更）：开启后在同一健康档、同分凭证之间先按**最近窗口内实测单位价升序**（便宜者优先）选号，插在剩余积分之后、延迟档之前——即成本仍压不过免费优先 / 在途 / 到期额度 / 健康度，延迟档再决同价者，`credential_id` 仍是最终兜底。口径：只读 `usage_events` 已有的 `cost_usd` 与 token 列（**只算 `ok=1` 的成功请求**），按**模型 + 凭证**聚合，单位价 = Σ`cost_usd` / Σ(`input_tokens` + `output_tokens`)（缓存读 / 写 token 已含在 `input_tokens` 内，不重复计）；窗口、样本阈值（默认 1800s / 5）与 30s 缓存直接复用延迟档常量，样本不足视为无数据并排在有数据之后。不改 `estimate_cost_usd` 计价口径、不做上游积分→货币换算、不加表不加列。关闭时排序键逐字节不变。
- **耗尽语义**：候选全因限额 / 在途跳过 → `no_healthy_credential` 503；模型级冷却 → `model_unavailable`；上游限流 / 额度类冷却统计记 `rate_limit`（对外码仍是 `no_healthy_credential`）。

### 凭证池界面

- **筛选**：搜索（昵称 / 渠道 / id）× 渠道 × 状态 × 标签，四者 AND，纯前端；标签逗号分隔、≤16 个、单个 ≤24 字符，仅筛选 / 展示，不参与搜索词匹配与选号。
- **备注名称**：行「更多操作 → 修改备注名称」改 `credentials.nickname`（列表主显示名与搜索字段），写入 `PUT /api/credentials/{id}/nickname`（`{nickname}`，空串 = 清空，审计 `credential.nickname`）。与添加 / 批量导入共用同一份校验：≤64 字符、拒绝控制字符、非字符串 400；仅展示与搜索，不参与调度 / 鉴权，**不推进 `updated_at` 编辑版本号**，避免打断正在打开的编辑页。
- **组排序**：只重排渠道组，默认额度降序，可切回固定渠道顺序；无额度接口的免费层垫底。
- **按渠道分组**：组头 = 紧凑仪表盘（图标、渠道名、账号数、模型数与最低倍率、状态分布、额度合计、到期积分、今日签到）。默认全折叠，筛选生效展开。列头在各展开组内部渲染并吸顶，表格限高 70vh。「成长中心」列仅 CodeBuddy / WorkBuddy Code 出现。
- **邀请链接**：「添加凭证 → 登录 <渠道>」时，若该渠道配了邀请链接，先在新标签页打开邀请页，再走原登录流程（「换账号」不重复推）。链接靠构建期环境变量注入、默认全空 = 行为与未配时完全一致：`VITE_INVITE_CODEBUDDY` / `_CODEBUDDY_INTL` / `_TRAE` / `_QODER` / `_CODEARTS` / `_OFFICEACE` / `_ZEN` / `_KILO` / `_RACCOON` / `_LINGXI`（见 `web/src/lib/inviteLinks.ts`，只收 http(s)，未注入的渠道不跳）。

## 模型列表

`GET /v1/models` 与 Playground 下拉只合并**当前有可用凭证**的渠道（冷却中仍算）。顺序：CodeBuddy / WorkBuddy Code（国内 → 国际）、TRAE、Qoder、CodeArts、OfficeAce、小浣熊、灵犀，Zen / Kilo / Copilot / Qwen Code / MiniMax Code / 通用上游垫底；组内按名字典序；多渠道模型归最高优先级渠道（`src/api/model_merge.py` 的 `_PROVIDER_RANK`）。

- **请求路由只认这份缓存**：目录能证明归属 → 候选只有那些渠道，全不可用 → 503；模型完全不在目录 → 仍按全部候选路由；直连指定与 Key 渠道绑定不受影响。
- **落盘与启动即用**：进程内 TTL 缓存（只有服务层一层，TTL 见 `MODEL_LIST_TTL_SECONDS`）之外，每次拉取成功写 `DATA_DIR/model_catalog.json`，启动时同步读回；快照损坏或超 7 天只丢缓存。`MODEL_CATALOG_MINUTES` 任务兜底。
- **stale-while-revalidate**：有缓存立刻回旧列表，TTL 到期后台刷新；连续失败按 2^(n-1)×TTL 退避（封顶 2 小时），日志只在首次失败打 WARNING。
- **静态表兜底是可见的降级**：TRAE / CodeBuddy / WorkBuddy Code 在动态拉取失败时会回退内置静态表并照常返回。该渠道会被记为失败（带原因），`/metrics` 出 `coding2api_model_list_degraded{provider}`，`GET /api/models/probes` 的 `degraded` 字段列出渠道与原因——否则「这个渠道一直没拿到上游真值」只能靠翻日志发现。**管理台「模型列表」页**（`GET /api/model-catalog`）：只读展示 OpenRouter 公开目录（刊例价、上下文 / 输出上限、模态、能力、知识截止、AA 三项指数，非本服务实测），带 `available` 与「只看当前渠道」开关。浮动别名取同族最新快照的分（按 `canonical_slug` 日期）。
- **疑似下线视图**（`GET /api/models/availability`，operator）：最近 N 天（默认 7）按 `(渠道, 模型)` 聚合。失败口径只有一处真源（`stats.query.FAILURE_ERROR_TYPES`，SQL 按它拼 `IN (?,…)`，响应 `error_types` 同源下发，不会分叉），并分列两组：**上游不认模型**（`upstream_blocked` / `model_not_found` / `model_capability`，计入疑似下线）与**请求被拒**（`invalid_request`：客户端参数写错与上游 400 拒绝都落这里，单独出现只进这一列，不把健康模型标成疑似下线；与上游不认模型的类型同时出现才并入）。响应每行带 `class` / `upstream_failures` / `rejected_failures` / `type_failures`，`error_groups` 给两组的口径与计数；行内可「加入黑名单」→ `model_blocklist` + 审计。
- **按账号单测一个模型**（`POST /api/models/availability/probe`，operator + CSRF + 审计 `model.probe_account`）：入参 `credential_id` + `model`，用该凭证发一次**单轮非流式**最简请求（`max_tokens=16`、超时固定 20s、不重试），回 `{ok, error_type, latency_ms, upstream_status, message}`。`error_type` 与生产失败同口径（复用 `_error_type_for` / `_failure_type`），结果写一行 `usage_events`——`username` 固定 `system:account_probe` 作来源标记（单一真源 `PROBE_USERNAME`，见 `src/stats/query.py`，`src/tasks/account_probe.py` 直接复用），**统计与月度账单按它排除**（`stats.query._probe_excluded`），但**失败归因与失败趋势照常包含**这些行（有意保留：排障时要能看到单测失败；两个端点无探针维度可拆）。同一 (凭证, 模型) 30s 内重复请求回 429；未知凭证 / 解密失败 400、模型不在该渠道目录 404；不改健康度、冷却、权重与负缓存。前端落在模型列表页每行「单测」按钮，请求中禁用、返回后就地显示 `error_type` 与延迟。

  核对探测行（快照 / 副本上）用完整字面值，不要只查 `system`：
  ```sql
  SELECT count(*) FROM usage_events WHERE username = 'system:account_probe';
  ```
  老库里若存在 `username = 'system'` 的历史探测行（早期口径），**不要**直接 `WHERE username='system'` 当成探测行批量排除——真实用户名恰好是 `system` 的账号会一起被误伤。按渠道 / 模型与时间窗比对逐条人工核对后处理：不计入真实用户统计，也不做自动清洗。
- **主动探活**（`GET /api/models/probes`，operator）：探「仍被 `blocked` 负缓存锁住」与「已判死（`state='failed'`）」两类。**成功** → 清负缓存、回列表（唯一恢复入口）；**`failed`** → 留负缓存 + 累加；**`inconclusive`**（额度 / 限流 / 网络 / 超时 / 空流）→ 绝不禁用，连续失败归零。探活直连 `provider.stream_chat`，不写 `usage_events`、不动冷却表。判死模型只从该 (渠道, 模型) 摘掉，**隐藏没有到期时间**——恢复只靠复探成功（周期 `MODEL_PROBE_MINUTES` 默认 0 = 关）。
- **人工接管**（`POST /api/models/probes/manual`）让自动探活跳过该行但不改负缓存。
- **token 到期展示**：凭证列表「token 剩余」列，低于 `TOKEN_EXPIRY_WARNING_SECONDS`（默认 1 小时）标红。优先 `expires_at`，缺失回落 JWT `exp`，都取不到 → `—`。

### 上游状态页

`GET /api/upstream-status`（admin / operator）聚合官方状态页，回答「这报错是上游挂了，还是我这边凭证 / 额度问题」：OpenCode Zen、Kilo、Moonshot / Kimi、MiniMax、OpenAI、Anthropic、Together AI、DeepSeek。归一化六档（`operational` / `degraded` / `partial` / `major` / `maintenance` / `unknown`），整体取最差源。**只解释、不决策**，只存内存；`UPSTREAM_STATUS_MINUTES`（默认 5）抓取，单源失败只标该行。不覆盖纯 HTML 源（Groq、腾讯云、阿里云、华为云、SiliconFlow、Qoder、智谱、TRAE）。

### 侧栏数据提醒

单个聚合端点 `GET /api/nav-badges`，侧栏 60s 轮询：

| 导航项 | 门槛 | 角标口径 |
|---|---|---|
| 凭证管理 | operator+ | `disabled` 或 `health < 0` 的凭证数 |
| 运维告警 | admin | 仍在告警中的条数 |
| 任务与配置 | admin | 上次执行失败的任务数 |
| 上游状态 | operator+ | 异常源数（含维护中） |
| 用户管理 | admin | 有激活令牌的账号数 |
| API Key | 全员（仅本人） | 已过期或 7 天内到期的 Key 数 |
| 模型列表 | operator+ | 快照陈旧（布尔文字） |

- **按角色裁剪**：后端只下发有权看的键，缺失 = 无权看（不是 0）；凭证角标不下发 viewer。
- **只数待办**：告警页 `total` 含已恢复历史，角标只数未恢复且按 `(rule, scope)` 去重（同一个故障历史多行提醒只算一条）；任务用「上次失败」；凭证角标 ≠ `/healthz` 可用数（后者不看 health，额度耗尽仍算 `ready`），告警角标启动时从库里未恢复行重建；目录陈旧只算「超 2 倍 `OPENROUTER_CATALOG_MINUTES` 未刷新」，从未拉取不算。

## 统计

### 口径

默认**最近 24 小时**（另有 7 / 30 天、全部、自定义）。自定义 = 两个 `datetime-local`，可只填一边；起点不早于终点 → 整窗作废。端点全收 `until`（epoch 秒，半开 `[since, until)`）。

- **失败类型**（`CONTROLLED_ERROR_TYPES`）：收尾行取**最后一次错误的真实归因**——`model_unavailable` / `rate_limit` / `endpoint_rate_limited`（整条通路对调用方限流，如 TRAE `llm_utils_chat` 的 `4011`：换号 / 重登都无效，零账号惩罚、命中即跳过该渠道）/ `upstream_timeout` / `network_error`（本机 DNS / 连接失败，不冷却凭证）/ `context_overflow`（11115）/ `model_capability`（CodeArts 001001020）/ `model_not_found`（模型下线，与「请求无效」分开）/ `content_rejected`（内容安全拒绝，`access_freezes` 是它的真实归因；不计入成功率分母）/ `truncated_stream`（流正常关闭但没走到终态）/ `empty_output`（上游走到终态却没有任何正文 / 思考 / 工具调用 / 用量——同号重试一次仍空才记失败，零冷却）/ `unclassified_error`（`_classify` 返回 None 的逃逸异常，含磁盘满 / 句柄耗尽等本机 `OSError`——零冷却只留痕，与 `upstream_protocol`「上游响应不符合协议」分开归因，运维不必一律去查上游）/ `upstream_error`（流式异常结束：收到 FINISH 后上游 `finish_reason` 归一化为 `error` / `network_error`，此前会被当成成功行；现记 `ok=0` + 该枚举，零冷却——冷却成本取最小值 S，不冷却凭证、不延长冷却到期、不降健康度档位。`truncated` 与未知 `finish_reason` 归类不变，非流式路径不受影响）。只有**一次都没选中凭证**才回落 `no_healthy_credential`。对外码相同，仅统计口径不同。
- **请求 ID**：响应带 `X-Request-ID`，入站合法沿用否则自生成（`[A-Za-z0-9._:-]`、1–128 字符）；落 `usage_events.request_id`，**不透传上游**。
- **配额余量响应头**（COD-195 / COD-210）：成功响应（status < 400）在带 API Key 且该 Key 的 `quota` 配了请求数上限时补 `x-ratelimit-limit-requests` / `x-ratelimit-remaining-requests` / `x-ratelimit-reset-requests`，配了 token 上限时再补 `x-ratelimit-limit-tokens` / `x-ratelimit-remaining-tokens` / `x-ratelimit-reset-tokens`（`reset` 是 OpenAI 口径的时长字符串如 `45s` / `1m30s`）。口径与配额准入同源同窗口：`rpm` / `tpm` 用一分钟滑动窗口（含在途请求与在途 token 估算），`daily_requests` / `daily_tokens` 用当日窗口（北京时间自然日，与判定同一次聚合查询）；`tpm` 与 `daily_tokens` 同配时只发一组 tokens 头、取更紧的 `tpm`。无 Key 的 Playground 会话、配额全关、只配成本/并发的 Key **不发**任何 `x-ratelimit-*` 头；某组算不出来（未配置或当日聚合失败）就只缺那一组，不影响另一组；失败响应不发（仍只有 `Retry-After`），上游同名头一律剥离。
- **尝试链响应头**（`EXPOSE_UPSTREAM_HEADERS=true` 才开，默认关）：`X-Upstream-Attempts` = 本次请求实际用过的凭证数，`X-Upstream-Degraded` = 是否走了 `MODEL_FALLBACK_GROUPS` 回退。关闭时中间件主动剥离同名头（含上游或中间盒回传的伪造值）。默认关的原因：这两个头等于把账号池规模、成本与路由指纹递给调用方。流式场景只反映**发响应头之前**的尝试，首帧之后的轮换无法回改已发出的头。
- **内容拒绝冻结**：上游内容安全拒绝（当前只识别 CodeBuddy `11128`）不换号、不冷却，按发起者（用户名优先，无用户名用 API Key id）记一次。**明细单列 `content_rejected`**（受控白名单，**不进成功率分母**——这是用户内容的问题而不是上游失败，故它在 `usage_hourly` 的 `requests` 里记 0，成功率与图表口径都不含它；逐行计数仍走失败归因，便于申诉取证）。**`content_rejected` 明细默认永久保留（不随 `RETENTION_DAYS` 回收），清理脚本仅可显式 `--yes` 且先确认备份后删除**（COD-358）。`scripts/cleanup_invalid_stats.py` 只清 `invalid_request`，并额外排除 `access_freezes` 在同 provider、同窗口（`FREEZE_WINDOW_SECONDS`，默认 60 秒）有命中的组，避免历史 `invalid_request` 行被当白打清除。`ACCESS_FREEZE_THRESHOLD=N`（默认 `0` = 只记录）达到后对该「发起者 × 渠道」在发往上游前回 `403 provider_access_frozen`；`GET /api/access-freezes` 看命中与冻结状态，`POST /api/access-freezes/unfreeze` 解冻（operator+，写审计）。命中记录按明细同保留期（`RETENTION_DAYS`，默认 45 天）回收，列表在 SQL 侧过滤分页。
- **Credit**：CodeBuddy / WorkBuddy Code = 上游真值；TRAE 按官方单价推算并标 `≈`（`src/provider/trae/pricing.py`，未收录不推算）。历史用 `scripts/backfill_trae_credit.py` 补。
- **TRAE 缓存不再上报**：TRAE 自 2026-10 起 `cache_read_input_tokens` 恒 0 / `prompt_cache_pool_record` 恒 null，但**缓存折扣仍生效**。本服务把这类「未上报」记为 NULL（不撒谎），报表缓存率显示 **`≈` 推算值**（数据仍是 NULL，不算作已上报），积分 / 成本按**可校准的假定命中率**估算（`TRAE_ASSUMED_CACHE_RATIO`，默认 `0.95`，来自生产 `credit_events` 余额差实测）。后台「缓存命中率校准」任务每 `CACHE_RATIO_INTERVAL_MINUTES`（默认 6h）用近 7 天余额差对 token **整窗合并**反推实际命中率（按 UTC 天切会让余额差与 token 错位），漂移 ≥0.01 才回写配置。**历史明细**用 `scripts/normalize_trae_cache.py` 一次性把分界之后的 0 置 NULL（预览默认，`--apply` 写库），再跑 `backfill_trae_credit.py --apply` / `backfill_cost.py --provider trae --apply` 按假定比例重算过去高估的积分与成本（限定渠道，避免顺带按今天口径改写其他渠道历史成本）。
- **成本（估算 ≈）**：token × 公开刊例价，非上游真实扣费。`(输入−命中)×输入价 + 命中×缓存价 + 输出×输出价` 折 USD → 写入时按 `USD_CNY_RATE` 折 CNY，历史不重算。匹配不到就不计（成本是下限），渠道分发代号按显式等价规则归到基础模型。总览同时给出 `unpriced_requests`（拿到 token 但价表无该模型的请求数，与成本同时间窗 / 同作用域），成本卡提示行展示它：成本为 0 可能是「没定价」而非「真免费」。**缓存命中率**：命中 token ÷ **已上报缓存明细的输入 token**（1 位小数）。未上报的渠道 / 请求不进分母（否则一篇大输入就把全场命中率拉成 0），全部未上报或分母 0 → `—`。
- **输出速度** = `token 总量 ÷ 生成时间总和`（非逐条比值平均）。两口径：**正文速度** `output_tokens - reasoning_tokens`、**总产出速度**含思考。仅算经本服务路由、产出 ≥1 token 的成功请求；生成时间 = `latency_ms - ttfb_ms`，剔除窗口 <200ms 或单条 >1000 tok/s。无样本 → 估算口径（前置 `≈`），两口径皆无 → `—`。**图表**：请求次数 / Token / 成本 / 单请求成本 / 耗时 / 首字延迟 / 成功率 / 缓存命中率。派生指标按 `sum ÷ sum` 算，无样本给 `—`（断线）不画 0；耗时 / 首字另配分位图（P50 + P95，读明细，仅保留期）。时间轴按小时补齐。`metric` 取值域外显式 400；自定义范围非法时暂停取数。
- **压缩收益面板**：触发次数（tool 输出 / 上下文体裁剪）、省下的字符与 token（下界估算）、同期前缀缓存命中率、两个压缩开关状态，同屏展示。省 token 必须与缓存代价一起看，否则无法判断「该开还是该关」；`GET /api/stats/compression?since=&until=`（operator+，按小时桶汇总，与总览同时间窗；不传两端为终身累计）。小时桶与终身累计落盘到 `DATA_DIR/compress_buckets.json`（60s 节流、退出补写），重启续接、保留 45 天。
- **失败明细可被运维脚本删除（不可逆）**：失败归因直接聚合明细里 `ok=0` 的行，没有独立表可清——所以「失败面板为什么是空的」「历史成功率为什么变过」，先查是不是有人跑过删明细脚本，而不是统计口径变了。三个脚本都**真删** `usage_events` 的 `ok=0` 行（成功行不动），并在同一事务里重算 `usage_hourly` / `usage_hourly_dim`、清掉本次删除覆盖的小时里已无明细对应的孤儿行：
  - `scripts/cleanup_invalid_stats.py`：保守判定，只删「本上游对该模型从无成功、另一上游有成功」的 `invalid_request` 组；确认参数 `--apply`。
  - `scripts/purge_failure_stats.py`：按 `--provider` / `--error-type` / `--days` 显式条件删；`--all` 只允许预览，实际清理必须显式指定 `--provider` 和 `--error-type`（避免误删全部历史失败），审计与备份照旧。`--days` 切点整点向上对齐；明细已不全的小时跳过重算、汇总保持原值并打 warning 说明跳过原因。**`content_rejected` 是内容拒绝的逐行申诉凭证**（真实归因在 `access_freezes`）：**凡本次删除实际覆盖到它**（判定看预览分组里是否出现该 `error_type`，所以 `--provider` / `--days` 命中同样算）都在 stderr 打印警示行，`--apply` 还额外要求 `--yes`，未给则退出码 2、一条不删；显式 `--error-type content_rejected` 缺 `--yes` 在打开数据库前就拒绝。**`content_rejected` 明细默认永久保留**（保留期任务 `purge_expired` 也不回收，不设自动过期天数）；确需删除时警示会提示先确认数据库备份，`--yes` 才放行。删完也说明 `access_freezes` 计数仍保留（与 `cleanup_invalid_stats.py` 对该类数据的保护口径对齐）。
  - `scripts/cleanup_orphan_dim.py`：只清 `usage_hourly_dim` 里的孤儿失败分组，不动明细；**一次性历史修复工具**——`scripts/_common.sync_hourly` 已在每次删明细时清同一区间的孤儿，日常无需运行。确认参数 `--apply`。另会清理模型名**精确等于**白名单（`does-not-exist`）的历史测试/压测行（`usage_events` / `usage_hourly` / `usage_hourly_dim` 三表一并删，不做模糊匹配，不动其他模型）；默认 `--dry-run` 只列出候选与计数。`glm-latest` 是真实渠道模型（kilo 成功行），**不进白名单、保留其统计**（COD-357）；后续压测/联调请使用独立库或独立 Key，避免把测试流量写进生产库、污染失败归因面板。
  - `scripts/cleanup_stale_blocked.py`（**第四个清理脚本**）：真删的是 **`credential_model_cooldowns`** 里 `reason='blocked'` 且「该渠道的模型目录（`data/model_catalog.json`）里没有这个模型」的行（那种行是请求扇出留下的噪声：该渠道本来就没有这个模型，缓存拦不到任何东西）。它不碰 `usage_events`、不改汇总。默认只预览，确认参数 `--apply`（先备份再删除，备份失败不删且非 0 退出）；取证只看 `credential_model_cooldowns`，四态与退出码和其余三个一致，无目录快照=无判据，按「无数据·无法判定」处理。预览/执行时还会额外列出「仍在生效、非 `blocked` 的模型冷却」（额度探测 / 限流产生，本脚本按设计不清理，删除会让调度器重撞同一批失败），供运维判断 cooldown 是否反复触发——反复出现时人工确认对应凭证的额度探测失败原因（COD-343）。
  - 四个脚本默认**只预览、不写库**，确认后再加 `--apply`（写库前备份；`purge_failure_stats.py --all` 只允许只读预览、不能叠加 `--apply`，实际清理必须显式指定 `--provider` 和 `--error-type`；`cleanup_stale_blocked.py --all` 只删「目录里有」的负缓存、无 `--yes`）。删除不可逆：失败明细没了，救援数（`failures − rescued`）一并丢失，该小时的 `requests` 会下降、成功率会「变好」——这是删数据的必然结果。`--apply` 会与删除同事务写一条审计（动作 `stats.purge_failure` / `stats.cleanup_invalid` / `stats.cleanup_orphan_dim` / `stats.cleanup_stale_blocked`，`actor` 记 `system:script:<脚本名>`，`detail` 含基础八键 `filter` / `deleted` / `now` / `backup` / `db` / `groups` / `range` / `script`，`purge_failure_stats.py` 另有可选键 `skipped_hours`（ISO8601 UTC 小时串，无跳过为 `[]`；回答「哪些小时的汇总没跟着明细一起变」），其中 `db` 与 `backup` 都是绝对路径且同目录、`groups` 记命中分组与各分组删除数、`range` 记筛选下界与命中时间范围、`script` 记脚本名）——「删的是哪个库、删了什么、按什么条件、备份是哪份」直接查 `audit_events` 即可回答（`select action, detail from audit_events where action like 'stats.%'`），回滚仍靠那条备份（路径就在 `detail.backup` 里）。
### 积分与签到记录

- **变动流水**（额度数字后下箭头）= **两次额度探测之间的净变化**，非动作归因（签到、成长、对话都改余额而上游不打日志 → 界面一律写「净变化」）。首次探测只建基线，余额没变不记，变「未知」仍记但不填变化量；留 45 天。**按账本分流**：流水带 `ledger`（`pool` / `credits`）；CodeArts 与小浣熊记 `credits`，其余 `pool`。`GET /api/credentials/{id}/credit-events?ledger=`。
- **签到记录**（「更多操作 → 签到记录」）= 签到审计日志，每轮一行（时间 / 结果 / 领取积分 / 上游业务码 / 文案 / 触发方式），保留 45 天；`GET /api/credentials/{id}/checkin-events?limit=`。这是**动作的逐次结果**，不依赖余额 diff，故「显示成功却没加积分」可直接对上游答复定位。
- **可用性时间线**（凭证详情 →「查看时间线」）= 状态迁移历史（冷却开始 / 冷却结束 / 硬失败 / 恢复 / 启停），每行带模型（模型级冷却时）、脱敏原因、可读说明与触发请求 ID；`GET /api/credentials/{id}/timeline?since=&until=&limit=`（operator+），保留 30 天。与 `credential_model_cooldowns` 的**当前态**互补：回答「昨天 14:00 这个号为什么不可用」不必再翻服务端日志。**今日签到汇总**：`GET /api/credentials` 每条附 `checkin_today`（本地审计里今天最近一条，今日无记录 `null`）。`null` = 还没有结论（任务未轮到 / 暂停 / 无签到能力），不是失败；`manual_required=1` = 按设计需网页端手动领取，同样不是失败。

### 分组维度

四维 tabs（渠道 / 模型 / 用户 / 凭证）共用一表（渠道 / 请求 / Credit / 成本 / Token / 速度 / 平均延迟 / P95 延迟），端点 `GET /api/stats/by-provider|by-model|by-user|by-credential`。**延迟分位 P50 / P90 / P95 / P99**（默认 P95，nearest-rank）。用户 / 凭证维度仅 admin / operator。

- **口径差异**：渠道 / 模型 / 用户读 `usage_hourly`，凭证 / Key 读 `usage_hourly_dim`（两张汇总表均永久保留，近 5 分钟未计入）；只有逐请求明细、延迟分位、失败归因的「救回数」读明细表（保留期，默认 45 天）；失败趋势读小时汇总，故可回看超过保留期。**延迟**：只统计成功请求。平均 = `latency_sum ÷ 成功数`；分位从明细算（仅保留期）。`ttfb_ms` 为 `NULL` 的两列各自独立排名。
- **失败归因**（`GET /api/stats/errors`，operator+，明细可被运维脚本永久删除，见「口径」）：按 `(渠道, 模型, 错误类型)` 聚合 `ok=0`，返回失败次数 / **未救回数** / 最近失败时刻（`limit` ≤5000）。**落行口径**：硬失败（`credential_unavailable` / `account_restricted` / `invalid_request` / `model_capability`）每次尝试各一行；其余分类每次请求只落收尾一行。同用户同 `request_id` 另有成功行 = 已救回。特殊判据：凭证 401 落 `credential_unavailable`，**额度耗尽证据成立时**（officeace `401 APIG.1009`）改判 `CREDIT`（冷却到次日 04:00、不硬禁用）；`11140` → `account_restricted`（2h 账号级冷却；同渠道 10 分钟内**全部**凭证都中招才整渠道退避）；`11102` / `11158` / `14401` → `model_not_found`（负缓存，不冷却账号）；`11115` → `context_overflow`、`001001020` → `model_capability`（不惩罚凭证）；`001001044` → `invalid_request`。一次凭证都没选中时明细落**候选渠道**。完整分类与冷却时长见 TECHNICAL.md §3.2。 **含账号单测行**：管理台「单测」按钮产生的 `ok=0` 行（`username=system:account_probe`）照样进本排行，且这两个端点没有探针维度可拆——排障时不要把一次单测失败当成渠道故障。
- **失败趋势**（`GET /api/stats/error-trend`，viewer+，删明细会连带改写这里的失败数，见「口径」）：读 `usage_hourly_dim`（小时汇总，**永久保留**）按小时桶 × `error_type` 聚合失败行数（`requests - ok_count`），可选 `provider` / `model` 下钻。**不含逐行救援判定**（小时桶没有 `request_id`，无法关联成功行），故没有「未救回」——长窗口的失败走向看这里，救援口径看上面的失败归因。窗口缺省最近 7 天，桶数上限 5000（约 208 天），超出从下界截断并在 `truncated` + 实际 `since` / `until` 里标注。 **同样含账号单测行**（`system:account_probe` 的失败按真实小时桶进主序列，无法拆分）。
  - **与失败归因的口径差（可解释的差值）**：趋势的 `failures` 是**上游失败**。两类非上游失败各自单列，不混进主序列：`client_disconnect`（客户端断连）在小时汇总里仍有行（小时汇总是永久数据，过滤等于永久删数），故已计入 `failures`，另以 `client_disconnect` 合计与 `error_types[].non_upstream` 标记下发，排行剔除它；`content_rejected`（内容拒绝，COD-144）在汇总里 `requests` 记 0、`requests > ok_count` 直接过滤，主序列数不回来，故以 `content_rejected` 合计单列下发（从明细取，只覆盖明细保留期），排行仍把它作为独立类型展示。对账式：`排行合计 − content_rejected + client_disconnect = 趋势 failures`（窗口一致时）。注意两者**默认窗口不同**（趋势 7 天、排行 24 小时），按趋势数核排行前先把时间窗对齐，否则差值大部分来自窗口而非漏算。
- **钻取与列合并**：点分组表任一行 → 明细按该行过滤，条件可叠加（`GET /api/stats/events` 接受 `provider` / `model` / `credential_id`（AND）+ `ok=0`）；Token、延迟、速度、渠道 / 凭证各并一列，悬停展开，合并列头可下拉选子列排序（`sort=cache_rate` / `tps_visible` / `tps` / `provider` / `credential`）。
- **导出 CSV**：`GET /api/stats/events?format=csv`，UTF-8 BOM、`\r\n`、ISO 8601 UTC；`= + - @` 开头加前导单引号防公式注入。单次 ≤10000 行，超出截断 + `X-Export-Truncated: 1`。
- **实时流**：`GET /api/stats/events/stream`（SSE）推刚落库的请求，前端留最近 50 条。广播 payload 不含凭证昵称（admin / operator 由服务端补）；每订阅者有界 200 条，并发上限 8（超出 429），15s 注释帧保活。
- **历史重算**（升级到 v45 及以后**必做**，或确认自动回填已跑完）：`uv run python scripts/rollup_hourly.py --apply`（默认预览、写库前备份、幂等）。
  - **v45 起自动回填**：首次启动检测到「`usage_hourly_dim` 为空且明细有数据」就跑一次全量 rollup（后台、不阻塞启动、幂等），回填完成后条件不再成立，后续启动不重复扫描；管理台「用量统计」页工具区在未回填时给提示与「历史重算」按钮（operator+，写审计 `stats.hourly_backfill`），提示可关闭。
  - **无法恢复的部分**：早于明细保留期（`RETENTION_DAYS`，默认 45 天）的历史既无明细也无汇总，不伪造数据；回填只覆盖仍有明细的区间，这也是升级后应尽快重启一次的原因。

### 列表排序与分页

- **排序**：列头可点，首次用自然方向（数值降序、文本升序），再点翻转；后端接受 `sort`（白名单）+ `order`，非法值回落默认不报错。适用 `/api/credentials`、`/api/users`、`/api/api-keys`、`/api/audit`、`/api/alerts`、`/api/model-catalog`、`/api/credentials/{id}/credit-events`、`/api/credentials/{id}/accounts`、`/api/stats/by-*`、`/api/stats/events`。**分页**：`第 N / M 页`、每页 10 / 20 / 50 / 100（默认 50）；后端 `limit` + `offset` + 筛选后 `total`。分组类表（凭证页、统计分组表）不分页。

## 后台任务与告警

14 类任务由 `TaskRunner` 调度，失败互不影响：额度探测、token 预刷新、签到、成长中心、活跃上报、明细清理、DB 备份、渠道模型列表刷新、模型目录刷新、运维告警、上游状态聚合、模型主动探活、OTLP 指标导出、缓存命中率校准。「任务与配置」页看上次执行 / 结果 / 错误（30s 刷新，运行态只在本次进程）；每卡片「立即运行」（admin + CSRF）绕过时点窗口但绕不过开关，已在跑则 `busy=true` 不排队。

- **活跃上报**（默认关）：`ACTIVITY_REPORT_ENABLED=true` → 每天 `ACTIVITY_REPORT_HOUR`（默认 10 点）为每账号补发一条 `chat_request_send` 续连登，与积分 / 调度无关，适用 CodeBuddy / WorkBuddy Code 与国际站。**风险**：官方条款禁止脚本篡改活动数据（处罚 = 取消资格 + 追回礼品），默认关闭自行评估。
- **成长中心**仅 CodeBuddy / WorkBuddy Code，周期 `GROWTH_INTERVAL_MINUTES`（默认 60）。

### 运维告警

十一类规则 → `alert_events`（`/alerts`，admin-only）：

| 规则 | 触发条件 |
|---|---|
| `pool_empty` | 可用数少于 `ALERT_POOL_READY_MIN` |
| `task_failed` | 某任务连续失败达到 `ALERT_TASK_FAILURES` 次 |
| `token_expiring` | token 剩余寿命落在 `ALERT_TOKEN_EXPIRY_HOURS` 内（**寿命 ≤ 该窗口**的渠道自动静音，避免恒真告警；如 CodeArts 2h STS、MiniMax Code 约 12h） |
| `error_rate` | 统计窗内失败占比达到阈值且样本足够 |
| `key_burst` | 单 Key 窗口内 token 用量达到阈值（滥用 / 泄露信号） |
| `off_hours` | 工作时间之外请求数达到阈值 |
| `budget` | 当月成本达 `ALERT_BUDGET_CNY` 的某一档，只报最高档，100% 为 critical |
| `channel_dead` | 统计窗内某渠道请求数达阈值且**一次都没成功**（抓「整条渠道挂了」，不被 fallback 稀释） |
| `checkin_failing` | 同一凭证最近连续 N 轮签到都失败（补「任务跑成功、上游业务返回失败」的盲区；按设计需网页端手动领取的 `manual_required` 行不计入、也不打断 streak） |
| `credit_expiring` | `quota_expiry_ladder` 中到期时间落在 `QUOTA_EXPIRY_WINDOW_SECONDS` 内且剩余 > 0 的额度包，按「凭证 + 到期档位」聚合；已过期 / 剩余为 0 / 阶梯或窗口未配置时不报 |
| `credential_restricted` | 凭证处于上游风控限制（`RESTRICTED`）的生效冷却中：凭证级不可用、health 降到 0，按 `provider:error_type` 聚合仅一条未解决告警（凭证 id 全列 detail），恢复后自动 resolve（raccoon `200108/200109` 重登无效） |
| `provider_restricted` | 整渠道连续 72h 无成功且 `account_restricted` ≥20：critical 告警待人工确认换号/提额/临时下线，不自动下线渠道 |

- **`codebuddy_intl` `network_error` 排查手册（COD-353）**：先用只读脚本复现归因（凭证 × 5 分钟桶 × 上游目标）：`uv run python scripts/failure_baseline.py --db <快照> --last-hours 24`；再按时间窗 `--since '2026-12-28 07:12:00' --until '2026-12-28 09:47:00'` 核对。**告警阈值建议**（保留原始计数，不删明细）：以历史 1–8 条/天为基线，24h 内 `codebuddy_intl` + `network_error` 超过 10 条，或连续 3 个 5 分钟窗口均出现即告警。**人工处置**（不自动轮换/删除凭证）：① 看归因明细是否集中在单一 `credential_id`（单点出口/DNS）→ 核对该凭证所在出口代理与宿主机 DNS，临时人工切换出口或停用该凭证需值班确认；② 多凭证同时命中且同模型 → 按上游/本机网络抖动处理；③ 归因到单凭证但该号 `health`/`err_count` 未变（`NETWORK` 零惩罚）时，注意会话粘性会持续复用该号；如确认该号出口不可用，值班人工暂停该凭证并在恢复后 `revive`。
- **静默窗**：同一 `(规则, 对象)` **一整个告警周期只落库 / 推送一次**：确认恢复（写 `resolved_at`）前，投递成功（或未配置外推渠道、仅站内）的告警无论过多久都只折算为 `suppressed`，不再产生「提醒行」；webhook 投递失败时不写入抑制标记，按静默窗限速重投直到成功；`ALERT_SILENCE_MINUTES` 只是额外下限（0 = 显式关闭抑制、每轮照常落库，调试用）；恢复后再次命中才重新落一行。此前按静默窗每 30 分钟放行一条提醒行，持续数小时的状态（`credit_expiring` / `task_failed`）会把 `/api/alerts` 刷出几百条未恢复行。**后台失败账本**（`task_failed` 的 `quota_probe:` / `refresh:` / `model_probe:` 三元组）同一告警周期也只落一行，直到对应任务成功一轮清掉聚合。**对象展示**：`alert_events.scope` 存去重用的内部标识（`pool` / 任务 key / 凭证 id / 渠道 key）。管理台「对象」列按规则换成可读名——凭证类联查 `credentials` 取当前昵称并带渠道（`045920（灵犀）`），已删除则显示短 id +「凭证已删除」；任务告警取任务名；渠道告警取渠道展示名。
- **签到失败只看活凭证**：`checkin_failing` 只统计 `enabled=1` 且未硬禁用的凭证——暂停/禁用的号签到任务直接跳过，事件里那段失败会一直停着，不过滤会让告警每轮命中且永不恢复。**未配侧车 / 凭证未存手机号密码**这类按设计无法自动签到的结果记为 `manual_required`（非失败）：不计入失败 streak、不触发本告警，也不让已有 streak 因它被清零；真实成功行才清零。
- **到期额度去重**：`credit_expiring` 的 `scope` 为 `<凭证 id>:<到期 epoch>`，复用现有静默窗与落库状态：同一档位重复评估 / 重启后不重发、也不再按静默窗补提醒行，进入下一档位（新到期 epoch 进入窗口）时再报一次。
- **迟滞**：连续命中 N 轮才告警，连续未命中 M 轮才确认恢复；恢复时给该 `(规则, 对象)` 全部未恢复行写 `resolved_at` 并外推 `status="resolved"`。
- **多出口与自愈**：通用 Webhook（完整 JSON + 签名）+ 飞书机器人 + Slack Incoming Webhook 可同时配，任一失败不影响其它但整体记未投递；迟滞计数进程内维护、「哪些未恢复」从库重建，人工「标记恢复」需 admin + CSRF + 审计，保留期同明细（`RETENTION_DAYS`）。

### 数据库备份与恢复

**自动备份**（`BACKUP_INTERVAL_MINUTES`，默认每日）写一致性快照到 `DATA_DIR/backups/`，只留最近 `BACKUP_KEEP` 份（默认 7）。用 `VACUUM INTO`（WAL 下直接 `cp` 会丢未 checkpoint 事务），落盘即 `PRAGMA integrity_check`，不过 → 删半成品；产物 `0600`、目录 `0700`；失败只记日志。**启动时立即跑一轮**（不等第一个周期）：否则每天重启的部署永远轮不到 1440 分钟的第一次执行，等于没有自动备份。
```bash
uv run python scripts/backup_db.py                 # 备份，保留 7 份
uv run python scripts/backup_db.py --keep 14       # 保留 14 份（0 = 不清理）
uv run python scripts/backup_db.py --out /path/dir
```
**清理失败明细（`usage_events.ok = 0`）**：禁止直连生产库预览或删除，顺序固定为「快照 → 只读预览 → 人工确认 → 在快照副本上 `--apply`」。筛选条件为 `--provider` / `--error-type` / `--days` / `--before`（`--before T` 为本地时间 `ts < T` 的秒级上界）。
```bash
uv run python scripts/backup_db.py                                     # 1. 取生产一致性快照
uv run python scripts/purge_failure_stats.py --db <快照> --provider qoder   # 2. 只读预览（组 / 行数 / 时间范围）
uv run python scripts/purge_failure_stats.py --db <快照副本> --provider qoder --apply   # 3. 确认后执行
```
预览默认只读（`mode=ro`，不改文件、不建 WAL、不落备份），输出按渠道 + 模型 + 错误分类分组的行数与最早/最晚时间。**巡检只走这一条路径**：`backup_db.py` 取生产一致性快照（部署方运维步骤）→ 只用 `--db <快照>` 只读预览 → 按 provider / model / error_type 分组判断；任何一步都不直连生产库查询。

判断口径与 `scripts/purge_failure_stats.py --help` 一致：预览出 `usage_events=0 行` / 「各分组 0 行」只记「**空数据集·无法判定**」（`empty_dataset`，exit 3）——本机空库（或仅含 `log_events` 的备份）只是基线证据，既不是「无需清理」，**也不能当作「已清理」的依据**；快照数据补齐后按同一路径重跑。空库时说明行还会附上 `log_events` 行数：若该表有行而三表全空，说明这份库只写过日志、没写过用量（本机库或只含日志的备份），**不是生产数据**，须由部署方在生产上重新取快照。**注意：删除会永久改写小时汇总与成功率历史、救援数（failures−rescued）不可恢复。**

四个清理脚本进入判断前都会先做一次只读取证，打印所连库的**绝对路径、文件大小、mtime** 与各表行数（三个删明细的脚本看 `usage_events` / `usage_hourly` / `usage_hourly_dim`，`cleanup_stale_blocked.py` 看 `credential_model_cooldowns`），再给一行四态结论（四脚本同口径）：

| 结论行 | state | exit | 含义 |
| --- | --- | --- | --- |
| 无数据·无法判定 | `empty_dataset` | 3 | 三表全空，本机空库证明不了任何清理结论（≠ 脚本故障） |
| 有数据·无需清理 | `no_matches` | 0 | 有数据，本次条件一行未命中（且取值合法） |
| 参数取值无效 | `invalid_arg` | 2 | ① 开库后校验：`--provider` 不在库内 `DISTINCT provider` 里，或 `--error-type` 不在 `CONTROLLED_ERROR_TYPES` 白名单里（拼错绝不能读成「已清理」，空库时同样如此）；② 显式 `--state` 取值不在 `empty_dataset` / `no_matches` / `matches` / `invalid_arg` 里（四脚本同口径，不抛 IndexError）——`--state` 仅用于 CI/巡检自检结论态映射，不参与数据筛选、不触发开库。**仅 `purge_failure_stats.py`** 有筛选参数必填校验，其 `--state` 取值校验排在筛选参数必填校验之后：缺筛选参数先报「必须给出 --provider / --error-type / --days / --before / --all 之一」（同码 2），不被 invalid_arg 盖掉；其余三脚本无此必填校验 |
| 有待清理行 | `matches` | 4 | 有数据且有待删行（预览与 `--apply` 均如此） |

`matches` 用独立退出码而非 0：巡检脚本照旧 `set -e` 就能把「有待清理行」当成需要人工确认的状态，同时不会和空库的 3 混起来；`invalid_arg` 用 2（与 argparse 用法错误同码），让「参数打错」与「确实没有脏数据」按退出码即可分辨。空库与无匹配路径一律不写 `audit_events`。

**生产库巡检快照（Docker named volume，COD-342）**：仓库内 `data/coding2api.sqlite3` 是开发基线（三张用量表 0 行、仅 `log_events`），据它预览只会得到 `empty_dataset`（COD-292），**禁止直接用仓库 `data/` 空库做巡检预览**。生产库在运行容器 `coding2api-coding2api-1` 的 named volume `coding2api_coding2api-data`（容器内 `/app/data/coding2api.sqlite3`）。巡检固定走「容器内一致性快照 → 拉到宿主机临时副本 → `mode=ro` 只读预览 → 用完删除」：
```bash
# 1. 容器内 VACUUM INTO 生成一致性快照（WAL 下别直接 docker cp 主库，会丢未 checkpoint 事务）
docker exec coding2api-coding2api-1 python scripts/backup_db.py --keep 7
# 2. 把最新快照拉到宿主机（巡检临时副本 + 定期备份留到宿主机目录）
mkdir -p data/tmp data/backups
SNAP=$(docker exec coding2api-coding2api-1 sh -c 'ls -t /app/data/backups/coding2api-*.sqlite3 | head -1')
docker cp "coding2api-coding2api-1:$SNAP" data/tmp/prod-snapshot.sqlite3   # 巡检临时副本
docker cp "coding2api-coding2api-1:$SNAP" data/backups/                     # 定期备份留到宿主机目录
# 3. 只读预览（mode=ro，不写库、不迁移、不碰 docker 卷）
uv run python scripts/purge_failure_stats.py --db data/tmp/prod-snapshot.sqlite3 --all
# 4. 用完删除临时副本（data/tmp/ 不入库；绝不覆盖仓库内 data/coding2api.sqlite3）
rm -f data/tmp/prod-snapshot.sqlite3
```
生产库各表基线参考：`usage_events≈205446`、`usage_hourly=3552`、`usage_hourly_dim=6671`、`alert_events≈743`、`audit_events≈362`；预览得到的是这些非空结果而非 `empty_dataset` 才说明取到的是生产数据。临时副本只读打开、用完即删，不写 docker 卷内生产库、不触发迁移，生产容器 `coding2api-coding2api-1` 保持运行。

恢复（**先停服**）：
```bash
uv run python scripts/restore_db.py data/backups/coding2api-20261014-030000.sqlite3            # 预览：只校验
uv run python scripts/restore_db.py data/backups/coding2api-20261014-030000.sqlite3 --apply    # 校验 → 安全副本 → 原子替换
```
流程：校验完整性 → 主库 `.pre-restore-<时间戳>` 副本 → 原子替换 → 删 `-wal`/`-shm`。**恢复后重启服务。** 管理台「备份与恢复」页（admin）提供同一能力：`GET /api/backups`、`POST /api/backups`、`GET|DELETE /api/backups/{name}`、`POST /api/backups/restore?filename=…`（上传 → 校验 → 暂存 `DATA_DIR/restore/pending.sqlite3`，**运行中不换库**，重启启动时在建连接前原子替换；待恢复文件校验不过留 `.rejected-*` 并继续用当前库）。

## 配置

完整项见 `src/config.py`（权威），每项都透传 `docker-compose.yml`。容器内改监听地址用 `HOST`/`PORT`。

| 变量 | 默认 | 说明 |
|---|---|---|
| `APP_SECRET` | **必填** | 凭证加密密钥，**建议 ≥32 字符随机串**（如 `python -c "import secrets; print(secrets.token_urlsafe(32))"`）；低于 16 字符或低熵/已知占位值拒绝启动。丢失 = 凭证全废。**换密钥后旧凭证解不开**：先用 `scripts/rotate_app_secret.py` 重加密（停机 + 备份） |
| `ADMIN_USERNAMES` | 空 | 仅引导期（库里还没有活跃 admin）：首次启动提权 `admin`。**代码默认空，但 `.env.example` 与 `docker-compose.yml` 给 `admin`**——bootstrap 要求至少一个活跃 admin，模板留空会让首次启动直接失败 |
| `USERS_FILE` | `secrets/users.txt` | 仅引导期：老式用户文件，启动导入一次 |
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8000` | 浏览器可达地址；TRAE 登录回调用；https 下发 HSTS。不决定会话 Cookie 的 `Secure`。配回环 / `0.0.0.0` → 回调基址取当前请求 origin |
| `OAUTH_CALLBACK_BASE` | 空 | OAuth 回调基址强制覆盖（如 `http://127.0.0.1:8000`）。设了就**无视请求 Host** 一律用它，留空 = 旧行为。远程 / NAS 部署 TRAE 登录设回环值；须为 `http(s)://主机` 形态 |
| `DATA_DIR` | `./data` | SQLite 与运行数据目录。**裸机跑**才是 `./data`；**Docker 部署用 named volume `coding2api-data`**（容器内仍挂 `/app/data`），禁止 bind mount 宿主目录——见「[部署注意](#部署注意)」，virtiofs 上放 SQLite 会损坏库 |
| `DEFAULT_MODEL` | `deepseek-v4.1-flash` | 模型为空 / `auto` 时默认 |
| `QUOTA_PROBE_MINUTES` | `60` | 额度探测周期（下限 1） |
| `REFRESH_INTERVAL_MINUTES` | `30` | token 预刷新轮询周期（下限 5） |
| `MODEL_CATALOG_MINUTES` | `30` | 渠道模型列表兜底刷新周期（下限 5） |
| `OPENROUTER_CATALOG_MINUTES` | `1440` | 模型目录刷新周期（下限 60） |
| `OPENROUTER_MODELS_URL` | `https://openrouter.ai/api/v1/models` | 目录来源（匿名可读）；改后重启 |
| `TOOL_OUTPUT_COMPRESS_ENABLED` | `false` | 压缩 `role=tool` 超长纯文本（去 ANSI + 折叠重复行）；可热更 |
| `TOOL_OUTPUT_COMPRESS_MAX_CHARS` | `8000` | 触发压缩阈值，`≤0` 关闭；可热更 |
| `USD_CNY_RATE` | `6.70` | 成本估算汇率；可热更，只影响之后写入 |
| `GROWTH_INTERVAL_MINUTES` | `60` | 成长中心周期（下限 5） |
| `GROWTH_IRREVERSIBLE_ACTIONS` | `true` | 允许抽奖 / 连登兑换 / 开盲盒 / 消耗补登卡 |
| `ACTIVITY_REPORT_ENABLED` | `false` | 活跃上报，默认关闭 |
| `ACTIVITY_REPORT_HOUR` | `10` | 活跃上报本地整点窗口 |
| `CHECKIN_TIMES` | `""` | 签到时点 `HH:MM` 逗号分隔；留空 = 全天每 10 分钟查。可热更 |
| `CHECKIN_JITTER_MINUTES` | `0` | 签到抖动（分钟）；可热更 |
| `CHECKIN_SKIP_PROVIDERS` | `""` | 跳过签到的渠道（如 `raccoon`）：只停签到，聊天不受影响。可热更 |
| `LOG_BUFFER_LINES` | `500` | 服务端日志页缓冲行数；`0` 关该页。可热更 |
| `LOG_PERSIST_LINES` | `2000` | 日志落库行数（`log_events` 环形表）；`0` = 不落库。可热更 |
| `ALERT_ENABLED` | `true` | 运维告警开关 |
| `ALERT_WEBHOOK_URL` | 空 | 通用 Webhook，逗号分隔（≤16，仅 http(s)，拒内网 / 回环防 SSRF），带 `X-Coding2API-Signature` |
| `ALERT_FEISHU_WEBHOOK_URL` | 空 | 飞书群机器人（`msg_type=text`），URL 校验同上 |
| `ALERT_SLACK_WEBHOOK_URL` | 空 | Slack Incoming Webhook（`{text}`），URL 校验同上 |
| `ALERT_INTERVAL_MINUTES` | `5` | 告警评估周期 |
| `ALERT_SILENCE_MINUTES` | `30` | 抑制判定下限：告警周期内本来就不重复落库，`0` 关闭抑制（每轮都报，调试用） |
| `ALERT_FOR_TICKS` | `1` | 进入迟滞轮数 |
| `ALERT_CLEAR_TICKS` | `2` | 恢复迟滞轮数 |
| `ALERT_POOL_READY_MIN` | `1` | 池耗尽阈值；`0` 关闭 |
| `ALERT_TASK_FAILURES` | `3` | 任务连续失败次数阈值；`0` 关闭 |
| `ALERT_TOKEN_EXPIRY_HOURS` | `24` | token 剩余小时阈值；`0` 关闭 |
| `ALERT_ERROR_RATE_THRESHOLD` | `0.5` | 错误率阈值；`0` 关闭 |
| `ALERT_ERROR_RATE_MIN_REQUESTS` | `20` | 错误率最小样本 |
| `ALERT_ERROR_RATE_WINDOW_MINUTES` | `15` | 错误率统计窗 |
| `ALERT_KEY_BURST_TOKENS` | `0` | 单 Key 用量暴涨阈值（token）；`0` 关闭 |
| `ALERT_KEY_BURST_WINDOW_MINUTES` | `15` | 单 Key 用量统计窗；`0` 关闭 |
| `ALERT_CHANNEL_DEAD_MIN_REQUESTS` | `20` | 渠道零成功告警最小样本；`0` 关闭 |
| `ALERT_CHANNEL_DEAD_WINDOW_MINUTES` | `60` | 渠道零成功统计窗 |
| `ALERT_CHECKIN_FAIL_MIN_STREAK` | `3` | 签到连续失败轮数阈值；`0` 关闭 |
| `ALERT_CHECKIN_FAIL_WINDOW_HOURS` | `24` | 签到失败回看窗 |
| `ALERT_OFF_HOURS_START` / `_END` | `0` / `0` | 工作时间 `[start, end)`（本地时区，可跨零点）；相等 = 关闭 |
| `ALERT_OFF_HOURS_MIN_REQUESTS` | `0` | 非工作时段请求数阈值；`0` 关闭 |
| `ALERT_BUDGET_CNY` | `0` | 当月成本预算（元）；`0` 关闭。仅计可定价明细 |
| `ALERT_BUDGET_LEVELS` | `50,80,95,100` | 预算分层档位；只报最高档，100% 为 critical |
| `BACKUP_INTERVAL_MINUTES` | `1440` | 备份周期（下限 60） |
| `BACKUP_KEEP` | `7` | 备份保留份数；`0` = 不清理 |
| `RETENTION_DAYS` | `45` | 明细与运维流水保留期（天）；审计 / 签到 / 积分流水 / 告警 / 成长记录 / 日志 / 内容冻结共用，小时汇总永久 |
| `UPSTREAM_STATUS_ENABLED` | `true` | 上游状态页开关 |
| `UPSTREAM_STATUS_MINUTES` | `5` | 状态抓取周期（下限 1） |
| `UPSTREAM_STATUS_TIMEOUT_SECONDS` | `10.0` | 单源 HTTP 超时 |
| `MODEL_PROBE_MINUTES` | `0` | 主动探活周期（`0` = 关）。成功即恢复展示并清负缓存，其余绝不禁用。可热更 |
| `QUOTA_EXPIRY_WINDOW_SECONDS` | `129600` | 主到期排序窗口；`≤0` 关闭 |
| `QUOTA_EXPIRY_SECONDARY_WINDOW_SECONDS` | `604800` | 次到期窗口；`≤0` 关闭 |
| `CONVERSATION_STICKY_SECONDS` | `3600` | 会话粘性 TTL。优先级：请求体会话标识 > 请求头 > 消息前缀指纹；pin 最高。`≤0` 关 |
| `MODEL_BLOCKLIST` | 见 `src/config.py` | 列表黑名单（fnmatch，仅影响展示），按归一后写法匹配 |
| `TRAE_ACCOUNT_IDENTITIES` | `0` | TRAE 本账号拥有的访问身份（`0`=免费档，`1/2/3/5/100`=各档付费/团队/内部）。白名单不含本账号身份的会员模型选中必回 1005，故拉取时过滤；留空 = 不过滤。可热更 |
| `TRAE_ASSUMED_CACHE_RATIO` | `0.95` | TRAE 未上报缓存命中时的假定命中率（`[0,1]`），只影响积分 / 成本估算，报表仍记 NULL。可热更，校准任务自动回写 |
| `TRAE_CHAT_TRANSPORT` | `create_agent_task` | TRAE 对话通道：`create_agent_task`（默认，官方桌面客户端加密通道，补齐 `X-Helios`/`X-Medusa` 与 `available_tool_list` 准入项）或 `llm_utils_chat`（旧明文通道，上游 2026-12-26 起全量 403 `access_rejected [U002]`）。新通道遇 403 `access_rejected` 自动回退旧通道并告警。非热更，需重启 |
| `CACHE_RATIO_INTERVAL_MINUTES` | `360` | 缓存命中率校准周期（下限 60）。用近 7 天余额差整窗反推实际命中率，漂移 ≥0.01 才回写。可热更 |
| `MODEL_FALLBACK_GROUPS` | `""` | 跨渠道 fallback 组：`组名=成员1,成员2;…`。留空不启用 |
| `ALLOWED_HOSTS` | 空 | Host 白名单，防 DNS rebinding |
| `ALLOW_TEST_HOST` | `false` | 放行 `testserver`，仅测试用 |
| `CORS_ALLOW_ORIGINS` | 空 | 跨源允许来源（逗号分隔的完整 Origin，如 `https://chat.example.com`）。空 = 完全不放开 CORS（默认）。非空时只对精确命中的来源回显 `Access-Control-Allow-Origin`（不用 `*`、不支持子域通配），OPTIONS 预检由中间件直接 204 应答、不进入鉴权，实际请求照常鉴权且 4xx/5xx 同样带头。**范围仅限 `/v1/*`，认证方式限 `Authorization: Bearer` / `X-Api-Key`；不发 `Access-Control-Allow-Credentials`，管理台 API 只支持同源访问** |
| `TRUST_PROXY` | `false` | 是否采信 `X-Forwarded-For`；仅「前恰好一层受信反代」时开 |
| `TRUSTED_PROXIES` | 空 | `TRUST_PROXY=true` 时只对名单内（IP/CIDR，逗号分隔）的对端解析 XFF；留空 = 任意对端 |
| `REQUIRE_TRUSTED_PROXIES` | `false` | 置 `true` 后「`TRUST_PROXY=true` 且名单为空/写坏」直接启动失败。默认 `false` 是为了不打断存量「名单留空」的部署，只由 doctor 给 WARN 提示 |
| `BLOCKED_IPS` | `""` | 全站 IP 黑名单（IP/CIDR，逗号分隔）：命中即 403，拦在鉴权之前、所有路径生效。与 API Key 的 `allowed_ips` 是两层独立策略（那个按 Key 配、空 = 放行；这个全站一层、空 = 不拦）。不替代反代 / 防火墙，读路径 **fail open**；可热更 |
| `ENABLE_DOCS` | `false` | 暴露 `/docs` 与 `/openapi.json` |
| `DUMP_REQUEST_BODIES` | `false` | `/v1` 原始请求体落盘（含对话，仅排查）。可热更，目录 0700 / 文件 0600 / ≤200 份且不超 24h；改动进审计 |
| `GATEWAY_PAUSED` | `false` | 全站暂停（kill switch）：所有 Key 鉴权的 `/v1` 端点返 503（`code=service_paused`），管理台照常。可热更，改动进审计并记 WARNING |
| `GATEWAY_PAUSE_REASON` | 空 | 暂停原因，只进日志与审计（不回显给调用方） |
| `LOG_LEVEL` | `INFO` | 日志级别；审计日志是 INFO，调到 WARNING 一并关 |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | 监听地址与端口（compose 默认 `0.0.0.0`）；`PORT` 同时决定宿主映射 |
| `CODEBUDDY_API_ENDPOINT` | `https://copilot.tencent.com` | 上游地址；改动须同步白名单 |
| `CODEBUDDY_ALLOWED_ENDPOINTS` | 官方两站（见 compose） | 端点白名单；真实 Token 只发名单内 |
| `CODEBUDDY_CLI_VERSION` | `2.191.3` | 国内站出站自称的 CLI 版本（`X-IDE-Version`/UA/`X-Client-Version`）；对齐官方 Linux CLI 2.191.3，旧值 `2.107.0` 可作回退 |
| `CODEBUDDY_INTL_API_ENDPOINT` | `https://www.codebuddy.ai` | 国际站地址 |
| `CODEBUDDY_INTL_CLI_VERSION` | `2.190.0` | 国际站出站 CLI 版本（`X-IDE-Version`/UA），改前先核 npm latest |
| `CODEBUDDY_INTL_ALLOWED_ENDPOINTS` | `https://www.codebuddy.ai` | 国际站白名单，刻意不含国内站 |
| `ZEN_API_ENDPOINT` | `https://opencode.ai` | Zen 上游地址 |
| `ZEN_ALLOWED_ENDPOINTS` | `https://opencode.ai` | Zen 白名单 |
| `ZEN_OPENCODE_VERSION` | `1.18.0` | 门禁伪装 UA 版本（低于阈值 → 426） |
| `ZEN_API_ROOT` | `/zen/v1` | 上游 API 根；可切 `/inference/v1` |
| `ZEN_MODELS_ROOT` | 空 | 模型清单根；空 = 跟随 `ZEN_API_ROOT`。2.x 端点拆分时配 `/inference/v1` |
| `ZEN_CLIENT_PROFILE` | `legacy` | 客户端指纹档位：`legacy`（1.x）/ `v2`（2.x） |
| `ZEN_GATE_TOOLS` | `bash,read` | 门禁 tools 集合；可切 `bash,glob,grep,read`（v2 实测只需 `read`） |
| `ZEN_USER_AGENT` | 空 | UA 模板（`{version}` 代入）；空 = legacy `opencode/<version>`、v2 `opencode/latest/<version>/cli` |
| `ZEN_PROBE_ENABLED` | `false` | 免费档模型探活开关。探活每模型真发一次推理、吃上游免费额度（按请求计），开启会让真实对话恒 429；清单带 `type`/`cost` 时无需探活 |
| `ZEN_BRIDGE_URL` | `http://127.0.0.1:18799` | 免费档出站桥（Bun 侧车）基址。上游按出站 TLS/HTTP 栈指纹分桶免费层，Python/OpenSSL 恒 429，必须经 Bun 侧车；空 = 免费档直连（仅付费档可用）。侧车存活出进程：`/health` 的 `zen_bridge.status`（`down` 时整体 `degraded`，HTTP 仍 200 存活语义）、`/metrics` 的 `coding2api_zen_bridge_up`、`uv run python scripts/doctor.py` 的「zen 侧车」项；镜像 CMD 看守循环在侧车退出后 2s 内重启 |
| `ZEN_BRIDGE_PROXY` | 空 | 侧车出站代理（如 `http://host.docker.internal:7897`）。免费额度还按**出口 IP** 分桶：本机 IP 耗尽时换出口即可继续 |
| `KILO_API_ENDPOINT` | `https://api.kilo.ai/api/gateway` | Kilo 上游地址 |
| `KILO_ALLOWED_ENDPOINTS` | `https://api.kilo.ai/api/gateway` | Kilo 白名单 |
| `QODER_API_ENDPOINT` | `https://openapi.qoder.com.cn` | Qoder openapi 兜底主机（凭证未声明区域时用）；国际站 `https://openapi.qoder.sh` |
| `QODER_GATEWAY_ENDPOINT` | `https://gateway.qoder.com.cn` | Qoder 推理网关；国际站 `https://api1.qoder.sh` |
| `QODER_ALLOWED_ENDPOINTS` | 国内 + 国际站（见 compose） | Qoder 白名单 |
| `CODEARTS_API_ENDPOINT` | `https://snap-access.cn-north-4.myhuaweicloud.com` | CodeArts snap 引擎 |
| `CODEARTS_ALLOWED_ENDPOINTS` | snap 引擎 + STS + 门户（见 compose） | CodeArts 白名单 |
| `OFFICEACE_API_ENDPOINT` | `https://agentarts.cn-southwest-2.myhuaweicloud.com` | OfficeAce 控制面 |
| `OFFICEACE_ALLOWED_ENDPOINTS` | `https://agentarts.cn-southwest-2.myhuaweicloud.com` | 只需控制面（模型网关由上游下发） |
| `OFFICEACE_CHAT_MIN_INTERVAL` | `0` | OfficeAce 聊天最小间隔；可热更 |
| `GENERIC_API_ENDPOINT` | `""` | 通用 OpenAI 兼容上游；留空 = 不启用该渠道 |
| `GENERIC_CHANNELS` | `""` | 额外通用上游实例：`名字=端点[#协议];名字2=端点2`。每个实例独立渠道 id（独立统计/节流/`@名字`/凭证池），端点沿用 `GENERIC_ALLOWED_ENDPOINTS` 校验；`#协议` 可选 `openai`（缺省）/ `anthropic`（出站改打 `/v1/messages`，`x-api-key` + `anthropic-version`）；名字须匹配 `[a-z][a-z0-9_-]*` 且不得重名/叫 `generic` |
| `GENERIC_ALLOWED_ENDPOINTS` | `""` | 通用上游白名单；留空 = 放行任意 **https**（`http://` 仅回环） |
| `GENERIC_MODELS` | `""` | 上游无 `/models` 时的静态模型表（逗号分隔） |
| `GENERIC_USER_AGENT` | `""` | 覆盖出站 UA；空 = 不发自定义 UA |
| `GENERIC_CHAT_MIN_INTERVAL` | `0` | 通用上游聊天最小间隔；可热更 |
| `PROVIDER_PROXIES` | `""` | 按渠道出站代理；启动期项 |
| `CREDENTIAL_PROXY_POOL` | `""` | 出口 IP 粘性：全局代理池（分号分隔），按凭证 id 稳定哈希分配；启动期项 |
| `PRIVACY_RULES` | `""` | 出站隐私脱敏规则（连接串 userinfo / 邮箱 / 手机号 / 内网 IP），只改出站副本；`request.raw`、`tool_calls` 参数与 JSON Schema 不动，占位符不还原。`""` = 关闭 |
| `PRIVACY_PLACEHOLDER_ROUNDTRIP` | `false` | 配合 `PRIVACY_RULES`：开启后命中替换为 `{{KIND_xxxx}}` 占位符，响应 content / reasoning / tool_calls.arguments（含流式跨 chunk）按请求级映射表还原原值；映射表上限 8192 条，超限回落单向脱敏。默认关 |
| `RESPONSE_CACHE_ENABLED` | `false` | 精确响应缓存：同一 API Key + 同模型 + 同请求体（忽略 `stream` / `stream_options`）在首帧前直接返回上次的事件序列，不触达上游。只做**精确匹配**（无语义缓存、不跨 Key / 跨用户共享）；带工具调用、流内错误、已出首帧的响应都**不缓存也不命中**。命中记 `error_type=cache_hit`、`usage_events.cache_hit=1`，token / credit / 成本列为 **NULL**——上游没被调用，零额度消耗、零扣费（月度账单与 Key 配额因此不会把一个没发生的调用算成已发生）。缓存键含 API Key id，无 Key 的调用（Playground 会话直连）不入缓存。进程内 LRU，重启清空；企业合规要求「同 prompt 必出新答案」时保持关闭。可热更 |
| `RESPONSE_CACHE_TTL_SECONDS` | `3600` | 缓存条目存活时长；`0` = 等价关闭。可热更 |
| `RESPONSE_CACHE_MAX_ENTRIES` | `600` | 进程内缓存条数上限（LRU 淘汰最久未用）；`0` = 不缓存。可热更 |
| `MODEL_CHAT_MIN_INTERVALS` | `""` | 按 (渠道, 模型) 的事前最小间隔：`渠道:模型=秒`（渠道可省 = 所有渠道，模型支持 glob，`;` 或 `,` 分隔，如 `codebuddy:glm-*=6`）。与下面的渠道/凭证桶正交：上游按模型限速时只拖慢命中的模型。`""` = 关闭；可热更 |
| `CODEBUDDY_CHAT_MIN_INTERVAL` | `5` | CB 聊天节流（按凭证分桶）；可热更 |
| `CODEBUDDY_INTL_CHAT_MIN_INTERVAL` | `5` | CB 国际节流，独立；可热更 |
| `ZEN_CHAT_MIN_INTERVAL` | `0` | Zen 节流；可热更 |
| `KILO_CHAT_MIN_INTERVAL` | `0` | Kilo 节流；可热更 |
| `RACCOON_API_ENDPOINT` | `https://xiaohuanxiong.com` | 小浣熊上游地址 |
| `RACCOON_ALLOWED_ENDPOINTS` | `https://xiaohuanxiong.com` | 小浣熊白名单 |
| `RACCOON_CHAT_MIN_INTERVAL` | `0` | 小浣熊聊天最小间隔；可热更 |
| `RACCOON_MAX_CONCURRENCY` | `2` | 小浣熊每账号在途并发上限；`0` 关闭；可热更 |
| `RACCOON_CAPTCHA_URL` | 空 | 可选领取侧车地址（如 `http://host.docker.internal:8791`）；空=不启用，签到只提示网页端手动领取（记为 `manual_required`，不计失败/告警）。启用需凭证同时存了手机号与密码，由侧车登录官方网页完成领取 |
| `RACCOON_AUTO_LOGIN` | `false` | 按需登录：当天没拿到每日积分时用凭证里的 `phone`/`password` 登录一次。每天每凭证最多一次，被拒即停手。可热更；开启等于把账号密码纳入 `APP_SECRET` 信任面 |
| `LINGXI_API_ENDPOINT` | `https://lingxi.wps.cn` | 灵犀上游地址 |
| `LINGXI_ALLOWED_ENDPOINTS` | `https://lingxi.wps.cn,https://lingxi.kdocs.cn` | 灵犀白名单（对话面按两域顺序回落） |
| `LINGXI_CHAT_MIN_INTERVAL` | `0` | 灵犀聊天最小间隔；可热更 |
| `COPILOT_API_ENDPOINT` | `https://api.githubcopilot.com` | Copilot 聊天地址 |
| `COPILOT_GITHUB_ENDPOINT` | `https://api.github.com` | 换短期 token / 读额度地址 |
| `COPILOT_ALLOWED_ENDPOINTS` | `https://api.githubcopilot.com,https://api.github.com` | Copilot 白名单 |
| `COPILOT_GITHUB_CLIENT_ID` | `Iv1.b507a08c87ecfe98` | 设备码登录的 OAuth App client id（官方 VS Code 扩展公开值，可换成自注册的） |
| `COPILOT_CHAT_MIN_INTERVAL` | `0` | Copilot 聊天最小间隔；可热更 |
| `QWEN_CODE_API_ENDPOINT` | `https://api.qwen.ai/compatible-mode/v1` | Qwen Code 聊天上游地址 |
| `QWEN_CODE_ALLOWED_ENDPOINTS` | `https://api.qwen.ai/compatible-mode/v1` | Qwen Code 白名单 |
| `QWEN_CODE_CHAT_MIN_INTERVAL` | `0` | Qwen Code 聊天最小间隔；可热更 |
| `MINIMAX_CODE_API_ENDPOINT` | `https://agent.minimax.cn` | MiniMax Code 聊天地址 |
| `MINIMAX_CODE_OAUTH_ENDPOINT` | `https://account.minimax.cn` | MiniMax Code 登录地址 |
| `MINIMAX_CODE_ALLOWED_ENDPOINTS` | `https://agent.minimax.cn,https://account.minimax.cn,https://agent.minimaxi.com,https://www.minimaxi.com` | MiniMax Code 白名单（OAuth token 不能发往未授权主机） |
| `MINIMAX_CODE_REGION` | `cn` | `cn` / `en`；写错装配期报错（两套账号体系互不相通） |
| `MINIMAX_CODE_MODELS` | 空 | 模型表覆盖，`id:名称:上下文:输出`，逗号分隔；空 = 读上游公开目录、失败回落内置表 |
| `MINIMAX_CODE_CHAT_MIN_INTERVAL` | `0` | MiniMax Code 聊天最小间隔；可热更 |
| `QODER_CHAT_MIN_INTERVAL` | `5` | Qoder 节流；可热更 |
| `CODEARTS_CHAT_MIN_INTERVAL` | `5` | CodeArts 节流；可热更 |
| `CODEARTS_MAX_CONCURRENCY` | `3` | CodeArts 每账号在途并发上限；`0` 关闭；可热更 |
| `CODEARTS_REQUEST_WINDOW_SECONDS` | `60` | CodeArts 账号滑动窗口；`0` 关闭；可热更 |
| `CODEBUDDY_SANITIZE_CHANNEL_MARKERS` | `true` | 出站正文/工具说明命中伪装客户端指纹或第三方 agent 身份/工具指导段 → 替换或整段摘掉（上游 11128 风控）。**全局默认值**：渠道策略 `enabled` 未表态时用它；优先级 凭证级三态 > 渠道策略 > 全局 env |
| `CODEBUDDY_SANITIZE_POLICY` / `CODEBUDDY_INTL_SANITIZE_POLICY` | 空 | 指纹清洗规则表（JSON，issue #327）：`{"enabled": true\|false\|null, "rules": [...]}`。`enabled` 缺省/null = 跟随 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`；规则 `{"from": 原文, "to": 改写值}`（`to: ""` 剥离、`to: null` 停用同名内置规则），`{"from": 短语, "action": "strip_paragraph", "match": 同现短语, "strong": true}` 整段摘除。内置规则始终生效，此处只覆盖/追加。国内站与国际站各一份，管理台「渠道配置」页可热更 |
| `REFRESH_SKEW_HOURS` | `24` | token 到期前该窗口预刷新；短寿命渠道自封顶 |
| `TOKEN_EXPIRY_WARNING_SECONDS` | `3600` | 到期预警阈值；`≤0` 关。纯展示 |
| `PACER_MIN_SECONDS` / `PACER_MAX_SECONDS` | `5` / `20` | 全局节流随机等待区间 |
| `AUTO_CONTINUE_MAX` | `10` | `finish_reason=length` 时同凭证自动续写次数；`0` 关闭 |
| `CONTEXT_COMPRESS_ENABLED` | `true` | 按模型输入上限裁剪过长对话 |
| `CONTEXT_COMPRESS_RESERVE_TOKENS` | `4096` | 为回复预留的输出 token |
| `CONTEXT_COMPRESS_MIN_KEEP_MESSAGES` | `4` | 无论多长都保留的最近消息条数 |
| `CONTEXT_COMPRESS_SAFETY_RATIO` | `0.95` | 压缩预算占模型上限比例 |
| `CONTEXT_COMPRESS_STICKY_ENABLED` | `true` | 粘性裁剪：一次裁到预算 60% 并锁定窗口起点，跨轮前缀不变以命中上游缓存 |
| `PREFIX_DEBUG_ENABLED` | `false` | 前缀缓存诊断：每请求一行载荷指纹（只记摘要）。可热更 |
| `UPSTREAM_COMPLETE_TIMEOUT_SECONDS` | `600` | 非流式聚合整体超时；`≤0` 关闭 |
| `STREAM_FIRST_EVENT_TIMEOUT_SECONDS` | `0` | 首事件超时（出帧前可换号）。**默认必须保持关闭**，推荐 60。可热更 |
| `STREAM_IDLE_TIMEOUT_SECONDS` | `0` | 流内空闲超时（已出帧只断流不换号），推荐 300。可热更 |
| `MODEL_IDLE_TIMEOUT_SECONDS` | 空 | 按模型覆盖流式空闲超时：JSON 对象 `{"model": 300, "model|effort": 600}`，值 0–3600 正数秒；`model|effort` 优先于 `model`，未命中回落全局。effort 取**上游实际出站档位**（渠道档位映射改写后、客户端未给时为渠道默认档），不是客户端原始值。非法值写入即拒、存量脏项忽略并告警。可热更 |
| `STREAM_USAGE_INCLUDE` | `true` | 对 OpenAI 兼容渠道的流式请求补 `stream_options.include_usage=true`（客户端显式传了就不动；Anthropic / Gemini 出口不补）。缺它多数上游不回 usage → 成本列与 Key 日额度全 NULL。可热更 |
| `SHORT_COOLDOWN_WAIT_SECONDS` | `60`（compose 显式设 `0`） | 全池短冷却时原地等最短剩余冷却（≤ 该值），等到的号解禁后重取一次；`0` = 快速失败。可热更；非流式建议同时开 `NONSTREAM_KEEPALIVE_SECONDS=15` |
| `NONSTREAM_KEEPALIVE_SECONDS` | `0` | 非流式出口 N 秒未完成 → 转 chunked 吐空白心跳；`0` = 关，仅 CDN 后需要，推荐 15。可热更 |
| `MODEL_ALIASES` | `""` | 自定义别名；留空不启用。可热更 |
| `MODEL_TIER_RULES` | `""` | 按请求特征分档选模型：`background:512=廉价模型;think=;long_context:64000=…`。留空不分档。可热更 |
| `MAX_INFLIGHT_PER_CREDENTIAL` | `0` | 单账号在途上限；`0` = 不限。600s TTL 兜底 |
| `METRICS_ENABLED` | `true` | 暴露 `/metrics`。可热更 |
| `METRICS_TOKEN` | 空 | 设置后 `/metrics` 要求 `Authorization: Bearer <token>`；**空 = 只放行回环对端**（非回环 401）。启动期项 |
| `EXPOSE_UPSTREAM_HEADERS` | `false` | 响应头 `X-Upstream-Attempts` / `X-Upstream-Degraded`。**默认关**：泄露账号池规模、成本与路由指纹；关闭时主动剥离同名头。可热更 |
| `ACCESS_FREEZE_THRESHOLD` | `0` | 内容拒绝（CodeBuddy 11128）冻结阈值：同一发起者 × 渠道累计命中多少次后前置 403 `provider_access_frozen`；`0` = 只记录不冻结。可热更 |
| `OTLP_ENDPOINT` | 空 | OTLP/HTTP JSON 指标出口（`POST {endpoint}/v1/metrics`）；空 = 关闭零出站。只导 `gen_ai.*` 指标，不含提示词/回答。非回环强制 https。启动期项 |
| `OTLP_EXPORT_SECONDS` | `60` | OTLP 导出周期秒（下限 15） |
| `OTLP_HEADERS` | 空 | OTLP 自定义头，`k:v;k2:v2` |
| `REQUEST_LOG_ENABLED` | `true` | 请求级结构化日志（logfmt）；不写 query / 请求体 / 用户名。可热更 |
| `FORCE_DISABLE_THINKING` | `false` | 出站剥离思考内容；只过滤响应。可热更 |
| `REASONING_EFFORT_MAP` | `""` | 出站档位映射 `渠道=from:to;*=from:to`（渠道取 `KNOWN_PROVIDERS`）；`none` = 删键。可热更 |
| `ANTHROPIC_THINKING_EFFORTS` | `""` | Anthropic `thinking.budget_tokens` → 上游 `reasoning_effort`。可热更 |

### 管理台热更

上表只给常用项标了「可热更」；管理台共 **110 项**（`src/runtime_settings.py` 的 `HOT_SETTINGS`）可不改 `.env`、不重启直接改。

**优先级 `DB 覆盖值 > .env`**：覆盖后 `.env` 失效，页面标「DB 覆盖」；点「恢复默认」删覆盖行才回落。值存 `runtime_settings`（新增项免迁移）；白名单外 key、非法类型 / 越界值写入前即拒。启动期项不在白名单：`APP_SECRET` / `PORT` / `DATA_DIR` / `USERS_FILE` / `OPENROUTER_MODELS_URL` / 上游端点白名单。`GET /api/settings` 读快照，`PUT /api/settings` 写（admin + CSRF，`null` 恢复默认）。

### 渠道配置（provider 作用域）

除全局热更外，部分渠道专属项可按**渠道作用域**单独覆盖：同一 key 在渠道页写入后只影响该渠道，不污染全局默认值。**优先级：渠道（provider）覆盖 > 全局热更覆盖 > env / `.env`**。当前仅小浣熊（`raccoon`）3 项纳入：`RACCOON_CHAT_MIN_INTERVAL`、`RACCOON_MAX_CONCURRENCY`、`RACCOON_AUTO_LOGIN`；其余渠道项（含 `CHECKIN_TIMES` / `CHECKIN_SKIP_PROVIDERS`）仍是全局项。

- 存储：`provider_settings(provider, key, value, updated_at)`，只存渠道页改过的行；「恢复默认」删行后回落全局再回落 env。
- 接口：`GET /api/settings/providers` 列渠道页（scoped 项 + 启动期项「配没配」，不回显启动期值）；`PUT /api/settings/providers/{provider}` body `{"values": {key: 值 | null}}`（admin + CSRF，逐项校验，审计 detail 形如 `provider:raccoon:raccoon_chat_min_interval`）。
- 前端：`GET /api/settings` 的 `provider_pages` 下发有渠道页的渠道 id（当前 `["raccoon"]`），据此决定是否显示「渠道配置」一级 tab；渠道列表与 key 清单均由后端下发，不在前端硬编码。
- 启动期项（如 `RACCOON_CAPTCHA_URL`）只在渠道页显示「已配置 / 未配置」，仍需改 `.env` 并重启。

## 部署注意

- **平台范围：仅 Linux / macOS**。单实例锁（`src/instance_lock.py`）依赖 `flock`，Windows 直接跑会以可读中文退出；请用 WSL2 / Docker。`data/` 的 `0700` 信任边界在 Windows 下由 `src/security/private_files.py` 改用 `icacls` 收紧 ACL。
- **同一 `DATA_DIR` 只能一个写者**：宿主进程（`python -m src.main` / launchd）与 Docker 容器共用 `./data` 时**不要同时运行**——macOS virtiofs 下 `flock` 不跨宿主/容器，宿主已持锁容器照样拿到锁，双写 SQLite 会损坏库（实测 `database disk image is malformed`）。切换形态先停一侧（`launchctl bootout` / `docker compose stop`）。`scripts/install-launchd.sh` 的双写防护 fail-closed：查到写者（docker / podman 同名容器或 Compose 生成名 `项目名-服务名-序号`，或占用同一 `DATA_DIR` 的宿主进程——`pgrep -f` 查命令行、`lsof +D` 查打开的目录与 `cwd`，所以 `DATA_DIR=... python -m src.main` 这种形态也能查到）或**查不了**（docker / 探测工具缺失）都拒装，只有「查询成功且无写者」才继续；探测目录按 `显式 DATA_DIR > plist 的 EnvironmentVariables > 项目根 .env > 默认 data` 对齐，冲突直接报错（不静默取其一）。容器名默认 `COMPOSE_PROJECT_NAME`（缺省 `coding2api`），可用 `INSTALL_LAUNCHD_CONTAINER` 覆盖，`ALLOW_DUAL_WRITE=1` 带风险放行。容器运行时也别在宿主删改 `-wal`/`-shm`（会 `disk I/O error`），维护前先停容器。
- **Docker 部署：`DATA_DIR` 必须用 named volume，禁止 bind mount 宿主目录**（`./data:/app/data`，默认已是 `coding2api-data`）。macOS 上 Docker（Desktop / colima，`vmType: vz` + `mountType: virtiofs`）把宿主目录 bind mount 进容器后看到的是 virtiofs/FUSE 共享 fs，SQLite 的 `flock`/POSIX 锁、`mmap`、`fsync`、原子 rename 跨 VM 不成立，WAL 会被写坏——实测反复 `database disk image is malformed`、`integrity_check` 报索引行缺失，最严重时**主库文件头整段清零**（`0000...`）只能从备份抢救；named volume 在 VM 本地 ext4 锁语义可靠。校验：`docker exec coding2api stat -f -c '%T' /app/data` 应为 `ext2/ext3` 一类本地 fs，**出现 `fuse` / `virtiofs` 就是错的**。数据迁移见 `scripts/migrate-data-to-volume.sh`。
- **多 checkout / worktree：只在主仓目录部署**。服务实例只有一个是主仓那套（发布到主仓 `.env` 的 `PORT`，数据在主仓项目的 named volume）。`coding2api-data` 卷名带**项目名前缀**（如 `coding2api_coding2api-data`），而各 worktree / checkout 的 compose 项目名不同（由目录名决定），所以它们各自 `up` 会拿到**不同的卷 + 不同的端口**（worktree 常用自己那份 `.env`，如 `PORT=8000`）→ 变成第二个服务实例、数据与主仓分叉，还可能和主仓抢同一个宿主端口。git worktree 只用来跑 PR 测试 / 贡献代码：改完合并进 main，再在**主仓目录** `docker compose up -d --build` 重建唯一的生产容器。不要在 worktree 目录 `up` 长驻服务。
- **挂载属主 / 时区**：容器内 uid 1001（`appuser`）→ `mkdir -p data secrets && sudo chown -R 1001:1001 data secrets`；镜像默认 `TZ=Asia/Shanghai`；签到 / 额度周期按「今天 9 点」判断 → 必须与宿主一致。
- **TRAE 回调地址**：`PUBLIC_BASE_URL` 默认只在本机可用，远程 / 容器部署改成浏览器能开的地址。忘改也不会静默失败：基址落回环 / `0.0.0.0` → 回调改用当前请求 origin；「添加凭证」显示实际地址。浏览器侧打不开回调时（NAS / 远程常见「网络错误」），把地址栏整条链接粘回 TRAE 粘贴框即可完成登录。**远程 / NAS 专用**：TRAE 授权页硬性要求回调 host 是字面量 `127.0.0.1`，LAN IP 一律「网络错误」——此时设 `OAUTH_CALLBACK_BASE=http://127.0.0.1:8000` 钉死回调（无视请求 Host），走「授权 → 复制地址栏链接 → 粘贴」三步登录，无需端口转发；若同时把 `PUBLIC_BASE_URL` 设成回环，记得 `ALLOWED_HOSTS` 放行 LAN IP。
- **端口**：compose 里 `PORT` 同时决定容器内监听与宿主映射。
- **多 worker / sidecar：签到尝试计数是进程内状态**。防「密码登录轰炸」的每日计数（`_bridge_attempts` / `_bridge_login_rejected`）只在 provider 单例所在进程。管理台「立即签到」会先清这份计数（响应带 `scope: process_local`），但管理台与签到 worker 不在同一进程时清不到对侧，仍可能回「今日自动领取尝试次数已用完」→ 重启真正跑签到的那个 worker（`docker compose restart` / `systemctl restart`）。重置在日志与审计里留一条 `credential.reset_checkin_attempts`。跨进程共享计数不支持（不引入 Redis / 广播）。
- **改代码后重建镜像**：`docker compose up -d` 不带 `--build` 会跑旧代码；改 `src/` 或前端后必须 `docker compose up -d --build`。

### 启动前自检（doctor）
```bash
uv run python scripts/doctor.py                 # 全量检查，PASS/WARN/FAIL + 退出码
uv run python scripts/doctor.py --skip-upstream # 离线 / 内网：跳过上游连通性
uv run python scripts/doctor.py --json          # 机读输出（CI / 部署门禁）
```
覆盖：Python 版本与关键依赖、`APP_SECRET` 强度、`DATA_DIR` 可写与权限、`PUBLIC_BASE_URL` 形态（必须 `http(s)://主机`）与 `ALLOWED_HOSTS` 一致性（`HOST` 绑通配而基址仍是回环 → FAIL）、SQLite `integrity_check` + 待执行迁移、端口 `bind`、`web/dist/index.html` 引用的 js/css 是否存在、各渠道端点连通性（不带凭证）。**只读**（不迁移、不写 `runtime_settings`、不落凭证明文）；退出码 `0` = 无 FAIL（WARN 不拦），`1` = 有 FAIL；上游 `401/403` 判为通过（链路通，鉴权由服务承担）。

### 文件权限

同一套实现（`src/security/private_files.py`）被 `data/`、`backups/`、`dumps/` 共用：POSIX 下 `chmod` 后**读回校验** `mode & 0o077 == 0`；Windows 下 `icacls /inheritance:r` 换成「仅当前用户 + SYSTEM」再读回校验。**为什么不能只靠 `os.chmod`**：Windows 上它只改只读位不改 ACL，而 `data/` 与 `.env` 常从上级目录继承 `Everyone:(F)`——密文凭证与 `APP_SECRET` 一起可读等于明文。

- **`data/`（信任边界）**：校验不过则**启动失败**，报错给出手工修复口径。**backups / dumps 等旁路产物**：失败只 `logger.warning`。

`scripts/doctor.py` 启动前只读复核 `data/` 权限（与服务同口径）。

### 轮换 APP_SECRET（仅怀疑密钥外泄时）

`APP_SECRET` 是 Fernet 密钥的唯一来源（无盐 SHA-256），**直接换值会让已存凭证全部不可解**，必须重加密：
```bash
uv run python scripts/backup_db.py                      # 1. 一致性备份
sudo systemctl stop coding2api                    # 2. 停机
uv run python scripts/rotate_app_secret.py \
    --db data/coding2api.sqlite3 \
    --old-secret-file /path/to/old.env \
    --new-secret-file /path/to/new.env            # 3. 全解 → 校验 → 单事务重写
# 4. .env 换新值、chmod 600 .env、重启
```
任一条解不开就整体回滚。脚本接受 `.env` 或只含密钥的单行文件；不要把密钥写在命令行（会进 history 与 `ps`）。脚本自己会取 `DATA_DIR` 的**实例锁**——服务仍在运行时直接以退出码 2 拒绝（运行中的 refresh/checkin 会用旧钥回写，导致新旧密文混存），重写完成后对库执行 `VACUUM` 清掉旧密文残留。

### 升级后必须重启后端

**改 `src/` 后必须重启进程**，否则「新前端 + 旧后端」错配：页面能开，新端点全 404。前端不需重启（后端每次请求现读 `web/dist`）。
```bash
docker compose up -d --force-recreate   # Docker / compose
sudo systemctl restart coding2api       # systemd
```
确认生效：
```bash
sqlite3 data/coding2api.sqlite3 "PRAGMA user_version; SELECT username, role, enabled FROM users;"
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/users   # 期望 401；404 = 旧后端
```
**前端产物与后端同端口**：后端把 `web/dist` 放 `/` 直接服务（每次请求现读磁盘），只改前端时构建完刷新即可；`localhost:5173` 是 Vite 开发态。构建用 `./scripts/build-web.sh`（`--force` 无条件重建）。

> **`web/.npmrc` 不能删**：它关掉 `auto-install-peers`（否则 `@lobehub/icons` 拖进 `@lobehub/ui` / `antd`），且与 lockfile 的 `settings.autoInstallPeers` 强耦合；`Dockerfile` 必须 `COPY web/.npmrc`，否则 `--frozen-lockfile` 报 `ERR_PNPM_LOCKFILE_CONFIG_MISMATCH`。

> **部署操作见本地文档**：进程管理、路径、工具版本 → `docs/local-environment.md`（已 gitignore）。

## 公网部署（Docker + Caddy 自动 HTTPS）

有公网 IP 的 VPS 用这条：一条 compose 起「Caddy 入口 + 应用」，证书自动申请 / 续期，应用端口不外露。
```
客户端 ──443/TLS──> Caddy（终止 TLS）──compose 内网──> coding2api:8000
```
前提：Docker Compose ≥ 2.24（覆盖文件用了 `!override`）、域名 A / AAAA 已指向本机、80 与 443（tcp + udp）空闲（80 留给 ACME HTTP-01）。
```bash
PUBLIC_DOMAIN=ai-api.example.com     # 必填：证书与该域名的 Host 白名单都按它
# PUBLIC_BASE_URL=https://tunnel.example.com  # 可选：只覆盖对外基址（回调 / HSTS）
#                                     # 它不能替代 PUBLIC_DOMAIN——Caddy 站点名仍取后者
ACME_EMAIL=ops@example.com           # 域名模式必填：Let's Encrypt 到期通知
# TLS_MODE=                          # 留空 = 自动申请证书；公网 IP 自签填 internal
# ALLOWED_HOSTS 留空也可以：public 覆盖文件会把 PUBLIC_DOMAIN 拼进白名单
```
```bash
docker compose -f docker-compose.yml -f docker-compose.public.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.public.yml logs -f caddy
curl -fsS https://ai-api.example.com/health
```
覆盖文件（`docker-compose.public.yml`）改了什么：

| 改动 | 为什么 |
|---|---|
| 应用端口改绑 `${APP_BIND_ADDR:-127.0.0.1}:${PORT}`（**宿主侧**） | 暴露面只由这条映射决定：默认绑回环 → 入口只能走 Caddy，不留明文 http 旁路。需要局域网直连（如回源进程跑在另一台）时才把 `APP_BIND_ADDR` 写成宿主那张网卡的 IP（如 `192.168.31.20`）；Docker Desktop / colima 的 VM 里绑宿主 LAN IP 常报 `cannot assign requested address`，那就退回留空，**别改成 `0.0.0.0`** |
| `TRUST_PROXY=true` | 前面恰好一层 Caddy，Key 的 `allowed_ips` 才看得到真实来源 IP |
| `ALLOWED_HOSTS` 补域名 + `127.0.0.1` | 非空即完全替换语义：`.env` 已有值会顶掉域名（全站 400）；漏回环会让容器 healthcheck 判 400 |
| `HOST=0.0.0.0`（**容器内**） | 容器内只有绑 `0.0.0.0` 才能被同 compose 网络的 Caddy 连上；`.env.example` 的 `HOST=127.0.0.1` 只管非容器直跑，在容器里被覆盖。别把“容器内监听”和上面那条“宿主侧暴露”混为一谈 |
| 新增 Caddy 服务（`deploy/caddy/`） | 自动 HTTPS + HTTP→HTTPS 308；`flush_interval -1` 保流式逐帧；覆盖式写 `X-Forwarded-For`；反代不设超时（交给应用的 `STREAM_*` / `UPSTREAM_COMPLETE_TIMEOUT_SECONDS`） |
| `TLS_MODE` | `acme`（默认，域名）自动申请；`internal`（公网 IP）用 Caddy 自带 CA 自签 |
| `/metrics` 返 404 | 该端点默认无鉴权，公网入口直接摘掉；需要时在宿主 `curl 127.0.0.1:${PORT}/metrics` |

### 只有公网 IP、没有域名

Caddy 的 ACME 只认域名，不给裸 IP 签发。两条路：

1. **要浏览器直接认的证书** → 用 sslip.io / nip.io 这类公共通配 DNS 名当域名：`203-0-113-10.sslip.io`（或 `203.0.113.10.sslip.io`、`.nip.io`）会自动解析到该 IP。`PUBLIC_DOMAIN` 填它、`ACME_EMAIL` 照填，走常规 ACME。代价：证书按「注册域」限流，两个域被所有使用者共享——签不出来就换另一个或退回自签。
2. **只给 API 客户端用** → `PUBLIC_DOMAIN=<公网 IP>` + `TLS_MODE=internal`。Caddy 自签：链路照样加密，证书不在公共信任库（`curl` 要 `-k`，或把根证书装进客户端信任：`docker compose ... exec caddy cat /data/pki/authorities/local/root.crt`）。

> 自签模式依赖 Caddyfile 里的 `default_sni {$PUBLIC_DOMAIN}`：浏览器与 curl 对 **IP 字面量不发 SNI**（RFC 6066 只允许主机名），没有这行 Caddy 选不出证书，客户端只看到 `tlsv1 alert internal error`。已默认写入。

- **证书落具名卷 `caddy_data`**：别 `down -v`，否则重签撞 Let's Encrypt 每域名每周 5 次限额。**改 `src/` 后必须重建应用容器**（只重启 Caddy 无效）。家宽 CGNAT 无入站地址走不了这条 → 用下一节。

## 公网入口（VPS + frp 反向隧道）

家宽 CGNAT 后无入站地址 → 公网入口只能内网侧主动连出。Cloudflare Tunnel 免费版把大陆流量绕洛杉矶（实测 1.1–2.4s、丢包约 60%）；「境外 VPS 入口 + frp 隧道回源」降到 80–150ms。只改入站；出站仍走 `PROVIDER_PROXIES`。
```
客户端 ──443/TLS──> VPS(nginx) ──frp 隧道──> 家中 Mac:8000
```
产物：`deploy/frp/`、`deploy/nginx/`、`deploy/systemd/frps.service`、`deploy/launchd/com.coding2api.frpc.plist`（frp v0.71.1 TOML）。

VPS 侧：
```bash
sudo apt install -y nginx certbot python3-certbot-nginx
sudo install -m 755 frps /usr/local/bin/frps          # 从 frp release 解出
sudo useradd --system --no-create-home --shell /usr/sbin/nologin frps
sudo install -d -m 755 /etc/frp && sudo install -m 644 deploy/frp/frps.toml /etc/frp/
openssl rand -hex 32 | sudo tee /etc/frp/frps-token >/dev/null
sudo chmod 600 /etc/frp/frps-token && sudo chown frps:frps /etc/frp/frps-token
sudo install -m 644 deploy/systemd/frps.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now frps
sed 's/__TUNNEL_DOMAIN__/ai-api.example.com/g' deploy/nginx/coding2api.conf \
    | sudo tee /etc/nginx/sites-available/coding2api.conf >/dev/null
sudo ln -sf /etc/nginx/sites-available/coding2api.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d ai-api.example.com
```
DNS 把域名 A 记录指向 VPS 公网 IP；境外 VPS 无需 ICP 备案。

家中 Mac 侧：
```bash
brew install frp
./scripts/install-frpc.sh --server <VPS 公网地址> --token <与 VPS 一致的 token>
launchctl print gui/$(id -u)/com.coding2api.frpc | grep -E 'state|pid'
./scripts/install-frpc.sh --uninstall
```
`frpc.toml` 用 `{{ .Envs.FRP_SERVER_ADDR }}` 模板取值；地址与 token 由 plist 注入，token 落 `secrets/frpc-token`（600，已 gitignore）。

`.env` 同步三处：

| 变量 | 值 | 漏了会怎样 |
|---|---|---|
| `ALLOWED_HOSTS` | 追加隧道域名 | 隧道侧全部 400 `invalid host header` |
| `PUBLIC_BASE_URL` | `https://<隧道域名>` | TRAE 回调基址错、不下发 HSTS |
| `HOST` | 保持 `127.0.0.1` | 隧道回源到本机回环即可 |

`TRUST_PROXY`：VPS 上恰好一层 nginx 可置 `true` → Key 的 `allowed_ips` 看到真实 IP；仍需局域网直连入口则保持 `false`。

## 日志

应用只写 **stdout / stderr**，不写文件、不轮转。

| 部署形态 | 日志到哪 | 轮转 | 需做什么 |
|---|---|---|---|
| Docker / compose | `docker logs coding2api` | json-file（10m × 5） | 无需操作 |
| Linux（systemd） | `journalctl -u coding2api` | journald 自带 | 无需操作 |
| Linux（非 systemd） | 重定向到文件 | `logrotate` | `sudo cp deploy/logrotate/coding2api /etc/logrotate.d/` |
| macOS（launchd） | `logs/launchd.{out,err}.log` | `scripts/rotate-logs.sh` | `./scripts/install-logrotate.sh` |
| 裸跑 | 终端 stderr | 无 | 自行重定向并轮转 |

> **macOS 不要用 newsyslog**：它只做 rename 式轮转，launchd 给进程的 fd 仍指向旧 inode——轮转后继续写进已归档文件，新路径直到下次重启才出现（本机实测丢过 21.7h）。`rotate-logs.sh` 走「拷贝 → 压缩 → 截断」，与 Linux 侧 `copytruncate` 同语义。

### 可用性看门狗（macOS，可选）

`scripts/watchdog.sh` 每 30s 探一次 `coding2api` 容器，连续 90s 探不到运行中的实例才 `docker compose up -d`——`restart: unless-stopped` 救不了被 compose 删掉的容器（「容器已删、新容器未建」的中间态），只能靠外部拉起。正常部署的秒级 stop→create 窗口不会被打断。
```bash
./scripts/install-launchd.sh watchdog              # 装 com.coding2api.watchdog（渲染 plist + 加载）
launchctl print gui/$(id -u)/com.coding2api.watchdog | grep -E 'state|last exit'
launchctl bootout gui/$(id -u)/com.coding2api.watchdog   # 停用
./scripts/install-launchd.sh watchdog --uninstall  # 停用并移除 plist
```
模板 `deploy/launchd/com.coding2api.watchdog.plist`：`StartInterval` 30s、`RunAtLoad=false`（不打扰主服务冷启动），日志 `logs/watchdog.log`（脚本自身超 5 MiB 原子自截断，`deploy/logrotate/coding2api` 也有对应段）。该任务**不写 `DATA_DIR`**，因此不受 `install-launchd.sh` 的双写防护约束——主服务在容器里跑时，看门狗恰恰是它的兜底。

级别用 `LOG_LEVEL`（默认 `INFO`）；**审计日志 = INFO 级**，调到 `WARNING` 一并关掉。

### 请求级结构化日志

每个业务请求（`/api/*`、`/v1/*`、`/authorize`）额外一行 logfmt：
```
event=request request_id=9f2c… method=POST route=/v1/chat/completions status=200 duration_ms=1234
```
`route` = 路由模板（资源 ID 不进日志），未匹配回落清洗过的原始路径；不写 query string、请求体、响应体、请求头、用户名（身份靠 `request_id` 关联 `usage_events`）。`request_id` 与响应头 `X-Request-ID` 同值；`5xx` → WARNING，其余 INFO；不记静态资源与探针；uvicorn access log 已关。

> 容器里 `data/dumps/`（`DUMP_REQUEST_BODIES=true` 写入）不在 docker 日志体系；应用自行保持 ≤200 份且不超过 24 小时（按 mtime），目录 0700、文件 0600——这是唯一把对话写进磁盘的开关，排查完请立刻关闭。

## 开发
```bash
# 后端：lint + 测试（行/分支覆盖门槛 100%）
uv run ruff check src tests scripts
uv run pytest -q --cov=src --cov-report=term --cov-fail-under=100

# 前端
cd web
pnpm exec tsc --noEmit
pnpm exec vitest run
pnpm build
```
参与贡献（提 issue / PR 门槛 / schema 约束）见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [`PROPOSAL.md`](PROPOSAL.md) | 目标与非目标、上游可行性、架构、数据模型、安全边界 |
| [`TECHNICAL.md`](TECHNICAL.md) | 技术栈、模块规格、Provider 协议、请求时序、测试策略 |
| [`diagrams/coding2api-architecture.html`](diagrams/coding2api-architecture.html) | 系统架构图 |
| [`diagrams/coding2api-request-flow.html`](diagrams/coding2api-request-flow.html) | 请求主链路（`/v1/responses`、`/v1/messages` 共用） |
| [`diagrams/coding2api-account-flow.html`](diagrams/coding2api-account-flow.html) | 账号与 API Key 生命周期 |
| [`diagrams/coding2api-data-model.html`](diagrams/coding2api-data-model.html) | 数据模型与归属关系（以 `src/db/schema.sql` 为准，共 19 张表） |
| [`diagrams/coding2api-permission-matrix.html`](diagrams/coding2api-permission-matrix.html) | 三角色权限矩阵 |
| [`diagrams/coding2api-request-sequence.html`](diagrams/coding2api-request-sequence.html) | 请求主链路时序图 |
| [`diagrams/coding2api-credential-lifecycle.html`](diagrams/coding2api-credential-lifecycle.html) | 凭证调度状态机 |
| [`CHANGELOG.md`](CHANGELOG.md) | 版本变更说明（Keep a Changelog）；每个 GitHub Release 正文由发布流水线自动生成 |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | 提 issue / PR 的流程与门槛 |
| [`SECURITY.md`](SECURITY.md) | 漏洞报告渠道与部署方信任边界 |
| [`CITATION.cff`](CITATION.cff) | 引用信息（GitHub「Cite this repository」） |

## 授权协议

MIT，见 [LICENSE](LICENSE)。上游署名见 [NOTICE](NOTICE)。
