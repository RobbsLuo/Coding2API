# 增量扫描（2026-11-30）：功能缺口与可新增渠道

> 结论：**新渠道 0 个「免费 + 合规 + 可共享」**；唯一 P0 是 **OpenCode Go**（官方、$10/月、零逆向）。**12-11 订正：该 P0 与 P1 的 MiniMax M Plan 均已落地，见 §2 状态订正。**
> 功能侧 P0 0 项（11-23 那批已全落地），P1 6 项、P2 8 项。
> 基线：`aafbf51` / v0.15.1 / schema 40 / `KNOWN_PROVIDERS` 11 项。窗口 2026-11-23 → 11-30。
> 事实边界：仓库 star / pushed 与提交信息为当日 GitHub API 实拉；官方端点与价格取自厂商文档原文（下文标 URL）。标 `[未核实]` 的不得排期。
>
> **回核（2026-12-06）**：本文 §2 的 P1 六项、P2 八项已逐条对代码复核，见 [`oss-feature-migration-scan-2026-12-06.md`](oss-feature-migration-scan-2026-12-06.md) §1。**本清单已开工且 P1 全部落地**（含 P1-5 按模型限流，当日 `41a97ab` 已扩到 `(渠道, 模型)` 桶）；下一轮只余 P2-8 / P2-12 / P2-13；**12-11 再订正**：P2-12 / P2-13 已于 12-10 定论不做，OpenCode Go / MiniMax M Plan 已落地入库——**下一轮只剩 P2-8 与 §3.1 中尚未核实的 P2 渠道**，勿重复评估已落地项。
> **过时指针（2026-12-06 轮取代）**：文中 P2-8 协议样本计数（5/13）为 11-30 时点存档，已被 2026-12-06 轮订正为 5/14（12-06 文档按 14 项内置渠道基线重算，分子取 fixtures ∩ 内置渠道，`gemini_cli` 非内置不计入；本条指针于本轮订正为 5/14，订正来源见 [`oss-feature-migration-scan-2026-12-06.md`](oss-feature-migration-scan-2026-12-06.md) §2 与 §4），最新计数见 [`oss-feature-migration-scan-2026-12-06.md`](oss-feature-migration-scan-2026-12-06.md)。本文原始数字保留不改。

---

## 1. 11-23 清单回核（先确认哪些已落地，避免重复提）

| 11-23 项 | 状态 | 证据 |
|---|---|---|
| P0-1 `_classify` 漏网 | ✅ | `ErrKind.UPSTREAM_PROTOCOL` + `NO_PENALTY_KINDS`（`src/provider/base.py:110-113`） |
| P0-2 413 回填大小 | ✅ | `src/webapp/limits.py:41` `request body N bytes exceeds limit M bytes` |
| P0-3 `/v1/models` 别名 | ✅ | `src/api/model_merge.py:91` `_META_ALIASES` 双发 `context_length` / `max_completion_tokens` |
| 4 尝试链响应头 | ✅ 默认关 | `src/webapp/upstream_headers.py:39-40`，热更开关 `EXPOSE_UPSTREAM_HEADERS`，关时主动剥离 |
| 5 非流式早断 | ✅ | `src/engine/executor.py:1893` `_record_complete_disconnect` |
| 6 `provider_access_frozen` | ✅ | `src/api/admin_access_freezes.py` + `runtime_settings` 阈值项 |
| 7 出口熔断 | ✅ | `EgressBreaker`（`src/provider/proxy.py` / `lazy_clients.py`） |
| 9 `generic` 401 拆分 | ✅ | `src/provider/generic/client.py` `_status_hint` 把 model_not_found / quota 文案拆到 INVALID / CREDIT |
| 10 API Key 可编辑 | ✅ | `src/api/admin_keys.py:222` `PUT /api/api-keys/{id}` |
| 12 凭证可用性时间线 | ✅ | `credential_events`（`src/db/schema.sql`）+ `retention` 独立保留期 |
| 14 OTLP 指标出口 | ✅ | `src/tasks/otlp_export.py` + `observability/otlp.py`（只导 `gen_ai.*` 聚合，不导 messages） |
| 17/18/21/22/23 工程卫生 | ✅ | 候选快照 / TTL 收敛 / `json_snapshot` / `json_or_raise` / `body_text` |
| 25 真实协议样本 8 家 | ❌ 仍缺 | `src/provider/fixtures/` 只有 codebuddy / trae |
| `generic` 多渠道 | ✅ 已落地 | `GENERIC_CHANNELS` + `provider_catalog()` 动态登记（`src/engine/model_resolver.py`、`src/main.py::_generic_channel_endpoints`） |
| 图像 / 视频 / embeddings 出口 | ❌ 仍缺 | `grep -rn "v1/embeddings\|images/generations" src/` 零命中 |

---

## 2. 需要完善（现有能力的真实缺口）

### P1

> 2026-12-06 回核：本节 6 项**全部已落地**，逐条锚点见 [`oss-feature-migration-scan-2026-12-06.md`](oss-feature-migration-scan-2026-12-06.md) §1。下表的「位置」是当日缺口位置，勿当现状读。

| # | 项 | 位置 | 现状 / 后果 | 修法 | 成本 |
|---|---|---|---|---|---|
| 1 | **零输出被记成成功** | `src/engine/executor.py:1446-1466` | 只要见过 FINISH 就 `ok=True`；`content_chars == 0` 且无 usage 的「收下请求、零输出」在统计里是成功，健康度不降、不换号。`streaming.py:154` 空流还回 200 空 body。`10router 861c6660` 已把它改成「同模型重试一次 + 明确 504」 | 成功分支加判据：`saw_finish and content_chars == 0 and not tool_calls` → 归 `ErrKind.OTHER`（零冷却、留痕 `empty_output`），同号重试 1 次后仍空则 502/504；开关默认关 | M |
| 2 | **账号级模型黑名单** | 无表；现有 `credentials.routing_weight`（`schema.sql:69`）、`credential_limits.per_model_tokens` | 只有 Key 级 `allowed_models` 与全局 `MODEL_BLOCKLIST`。某号被某模型封（11102/6004）只能整号停用或等负缓存 TTL | `credentials.blocked_models`（glob，逗号分隔）+ 选号过滤 + 面板逐号编辑；与 `model_availability` 页联动 | M |
| 3 | **凭证含控制字符 → 500** | `src/provider/credential_fields.py:20-45`（只 `strip()`）；`base.py:121` 注释已承认 CRLF → `LocalProtocolError` | 粘贴带裸控制字符的 token，httpx 抛非 `TransportError` → 500，且该号每次被选中都炸一次（`dsh-providers-hub` issue #182 实测） | 导入期 `re.sub(r"[\x00-\x1f\x7f]", "", value)`；出站 header 统一过 `header_model_name` 同级校验；归 `INVALID` 不罚号 | S |
| 4 | **入站 gzip 请求体** | `src/webapp/limits.py`（按压缩后字节计数，无解压） | 客户端发 `Content-Encoding: gzip`（部分 SDK / 反代默认开）→ JSON 解析失败 400，且 413 口径按压缩后算，限额失效 | 解压后再计数（解压上限 = 配置上限），或显式 415 说清「不支持压缩入站」 | S |
| 5 | **按模型限流映射** | `runtime_settings.py:216-259` 只有 `*_chat_min_interval` / `*_max_concurrency`（渠道级） | 上游按 (账号, 模型) 限流（raccoon 429 已按 `CONCURRENCY` 冷却，但没有**事前**节流），只能靠失败后冷却学习 | 节流桶键从 `渠道+凭证` 扩到 `渠道+凭证+模型`，配置走 `per_model` 文本项；默认空 = 逐字节不变 | M |
| 6 | **凭证批量导出** | `admin_credentials.py:953` 只有单条 `/export` | 换机 / 迁移只能逐条点，或整库备份（含全部用户与 Key） | `POST /api/credentials/export`（ids 列表，≤200），复用单条的脱敏与 `credential.export` 审计；`batch-import` 已能读回 | S |

### P2

| # | 项 | 位置 | 说明 | 成本 |
|---|---|---|---|---|
| 7 | 全局 IP 黑名单 | 只有 Key 级 `allowed_ips`（`auth/access.py:77`） | 撞库 / 扫描来源只能靠反代拦；进程内一层可在 `BodySizeLimitMiddleware` 前 | S |
| 8 | 真实协议样本 8 家 | `src/provider/fixtures/` | 只有 2/11 家。上游改名/改信封时测试仍绿 | M（需真号抓包） |
| 9 | 不可续期标注 | `token_expires_at` + `mark_relogin_required` 已有，但无「该号刷新令牌本身不存在」的显式标记 | 面板上「还有 20h 到期」的号可能根本续不回来（`dsh` #296 的 `不可续期` 标签） | S |
| 10 | 日志截断按 rune | `webapp/log_buffer.py:238` | `message[:4000]` 可能劈开汉字 → 前端乱码 | S |
| 11 | ~~`generic` 多渠道~~ | ✅ 已落地（`GENERIC_CHANNELS`，见 README「通用上游」） | 免费 Key 池不再需要每家一个进程 | L |
| 12 | 图像生成出口 | 未做 | CodeBuddy `/v2/images/generations`（`docs/oss-feature-migration-scan-2026-11-19.md` §1 已解包出请求体三支）；需真号确认免费号是否放行 + `data[]` 形状 | M |
| 13 | 视频生成（异步任务） | 未做 | `/v2/videos/generations` → `taskId` 轮询；本仓只有同步请求模型 | L |
| 14 | `embeddings` 出口 | 未做 | 只在实测某渠道**免费**暴露 `/v1/embeddings` 时才做纯透传 `[未核实]` | S/M |

### 明确不做（沿用，不重复评估）

语义/SDE 压缩、MCP 网关、多副本共享 SQLite / K8s 多副本、自托管 Langfuse/Helicone、`rerank`/`audio`/`batch`、Codex WebSocket 增量、按 token 计量计费、uTLS 侧车（除非接 Grok）。

---

## 3. 可新增渠道

判据不变：① 有编程订阅/额度；② 官方或成熟逆向协议；③ ToS 不撞「公共凭证池 + 多人共享」；④ 额度 ≥ 现网月需求 5%（≈11.3 万请求）。

### 3.1 接

| 优先级 | 渠道 | 价格 | 端点（官方原文） | ToS | 阻塞 |
|---|---|---|---|---|---|
| **P0** | **OpenCode Go** | $10 Go / $40 Go Plus / $20·人 Go Teams | `https://opencode.ai/inference/go` + `/openai/v1/chat/completions`、`/anthropic/v1/messages`、`/openai/v1/responses`、`/google/v1beta/models/<m>:generateContent`；模型 `GET /inference/go/v1/models`；会话头 `x-opencode-session`（`https://opencode.ai/docs/console/harnesses`） | 「designed for OpenCode **and other coding agents**」，validated clients 明列 Claude Code / Codex / Hermes / OpenClaw / Pi / Kilo Code CLI —— 第三方 agent 明确允许；Teams 按席位 → **共享池灰区**，Go 单人订阅更安全 | 真号确认三协议 + `x-opencode-session` 是否强校验；与已接 `zen` 同厂不同套餐，**base_url / 认证 / 模型目录全不同**，不能复用 zen 客户端（`zen/client.py:79-84` 只覆盖付费 Console 档） |

> **状态订正（12-11）**：OpenCode Go ✅ **已落地**，不再是 P0 待接——落地路径 `src/provider/opencode_go/client.py`（三协议 `openai`/`anthropic`/`gemini`，会话头 `x-opencode-session` 硬门禁已实测）+ `src/provider/opencode_go/__init__.py`；已进 `KNOWN_PROVIDERS`。上表「阻塞」列保留为历史记录，后续不再重复评估。

| **P1** | **MiniMax M Plan** | ¥49 / ¥119 / ¥469（国际 $22/$55/$132） | `https://api.minimax.io/anthropic`（Anthropic）+ `https://api.minimax.io/v1`（OpenAI），官方文档一级支持 Claude Code（`platform.minimax.io/docs/m-plan/claude-code`） | 官方允许接 Claude Code / Codex / Cursor / OpenCode / Pi —— **条款最干净的一家**；多人共享 `[未核实]` | 积分→token 汇率未公布；`MiniMax-M3.1-Flash[1m]` 的 `[1m]` 后缀语义需实测 |

> **状态订正（12-11）**：MiniMax M Plan ✅ **已落地**，不再是 P1 待接——落地路径 `src/provider/minimax_code/`（`client.py` / `oauth.py` / `credential.py` / `events.py`；桌面端 OAuth 通道）+ 公开 M Plan Key 走 `GENERIC_CHANNELS`（`api.minimax.cn/anthropic#anthropic`）。已进 `KNOWN_PROVIDERS`。上表「阻塞」列保留为历史记录，后续不再重复评估。

| **P1** | **Command Code Provider** | $15/月 + 按量零加价（Go $1 / Pro $20） | `api.commandcode.ai/provider/v1/{chat/completions,responses,messages,models}`；OpenAI + Anthropic 双信封，`x-cmd-zdr: 1` 走零保留（`commandcode.ai/docs/provider`） | ToS 明文 personal / non-transferable → **共享池红，只能单账号自用** | 单账号形态与本仓「公共池」定位冲突，需产品决策 |
| **P2** | 京东 JoyBuilder | Lite ¥19.9 | 官方 OpenAI + Anthropic，聚合 DeepSeek-V3.2 / GLM-5 / Kimi-K2.5 / Qwen3-Coder | `[未核实]` | 额度与共享条款未核（证据核实见 §3.4） |
| **P2** | 火山方舟 Coding Plan | ¥40 / ¥200 | 官方双协议、10+ 模型 | 高 | 2026 持续超售，400/429 频繁（稳定性风险；证据核实见 §3.4） |
| **P2** | 小米 MiMo Token Plan | ¥39–659 | 官方 OpenAI 兼容（`mimo.mi.com`） | `[未核实]` | 额度数值未核（证据核实见 §3.4） |

### 3.2 不接（本轮复核结论）

| 渠道 | 理由 |
|---|---|
| 智谱 GLM Coding / Kimi Code / 阿里百炼 / 腾讯云 Token Plan / 讯飞 Astron | ToS 明文「仅限本人 / 禁共享 / 禁 API 调用」 |
| Antigravity / Copilot / Cursor / Windsurf / Devin | 逆向 + ToS 红线；Antigravity 需「身份中和」才 429→200（主动规避内容过滤） |
| Qwen Code / iFlow / Gemini Code Assist 个人免费层 | 已停服（2026-04-15 / 04-17 / 06-18） |
| GitHub Models | 2026-07-30 整体退役 |
| Kiro / Amazon Q | 免费 50 credits/月 ≈ 月需求 0.04%，差 3 个数量级 |
| Amazon Quick（QuickWork） | 协议成熟（`aws-quickwork-2api` 168★，11-25），但 WebSocket EventStream + 桌面端 OAuth，成本 L；`[未核实]` 共享条款 |
| 免费 Key 池（Cloudflare / Groq / NVIDIA / ModelScope / 智谱 Flash） | 前置已解决（`GENERIC_CHANNELS` 可同进程接多家），但总量仍是零花级：Groq 8K TPM 装不下本仓 p95 176K 输入 |

### 3.3 本轮新仓

`gh search repos "2api created:>2026-11-01"` 25 条，唯一有增量的是 `ThedoRap/free-riding-agent`（3★，11-29）：自述 49 个后端 provider，但**清单与 `iJetLi/dsh-providers-hub`（29 渠道）+ `techysy/10router`（实测 193 个 registry 文件，非自称 248）完全重叠**，无新协议。其余为单渠道小仓（DuMate / QwenWork / Chattex / FunAI / upscale / DoubaoWork），全部命中既有否决项。

跟踪仓活跃度（11-23 → 11-30，实拉）：`OmniRoute` 91.2k（11-30）、`litellm` 64.1k（11-30）、`CLIProxyAPI` 59.7k（11-29）、`new-api` 52.7k（11-27）、`9router` 32.9k（11-23 起停）、`workbuddy-manager` 3.1k（11-29）、`workbuddy2api-panel` 1.58k（11-29）、`ccLoad` 449（11-29）、`dsh-providers-hub` 200（11-29）、`CliRelay` 1.07k（11-27）。**无仓库触发 30 天剔除线**，watchlist 维持 A8 + B12。

### 3.4 三家候选渠道证据核实（COD-336）

> 背景：§3.1 表中京东 JoyBuilder / 火山方舟 Coding Plan / 小米 MiMo Token Plan 三条仍标 `[未核实]`，额度与共享条款是排期前置。本轮（COD-336）无新上游证据，未取得官方价目与条款原文，以下按固定五字段如实登记，**未取到的一律写「未核实」并注明原因，不作无出处推断**，`[未核实]` 标记保留。判定规则（PO 定）：① 官方条款明文允许账号共享；② 入口为公开协议且非高风险逆向；③ 有明确额度与计费口径。**三条全满足才评估新增内置渠道，仅部分满足登记 `GENERIC_CHANNELS` 由用户自备凭证，都不满足则暂不接入。**

| 渠道 | 定价与额度口径 | 共享与转售条款 | 鉴权与接口形态 | 稳定性与风控记录 | 实名/企业资质 | 抓取日期 |
|---|---|---|---|---|---|---|
| 京东 JoyBuilder | Lite ¥19.9（沿用 11-30 记录）；具体额度未核实 | 未核实（无官方条款原文） | 官方 OpenAI + Anthropic 双协议，聚合 DeepSeek-V3.2 / GLM-5 / Kimi-K2.5 / Qwen3-Coder（沿用 11-30 记录） | 未核实 | 未核实 | 未抓取（本轮无新上游原文） |
| 火山方舟 Coding Plan | ¥40 / ¥200（沿用 11-30 记录）；额度上限未核实 | 未核实（无官方条款原文） | 官方 OpenAI + Anthropic 双协议、10+ 模型（沿用 11-30 记录） | 高：2026 持续超售，400/429 频繁（沿用 11-30 记录） | 未核实 | 未抓取（本轮无新上游原文） |
| 小米 MiMo Token Plan | ¥39–659（沿用 11-30 记录）；额度数值未核实 | 未核实（无官方条款原文） | 官方 OpenAI 兼容（`mimo.mi.com`，沿用 11-30 记录） | 未核实 | 未核实 | 未抓取（本轮无新上游原文） |

**逐条结论（对照判定规则）**

| 渠道 | ①共享 | ②公开协议 | ③额度/计费 | 结论 | 依据 |
|---|---|---|---|---|---|
| 京东 JoyBuilder | ❌未核实 | ✅ | ❌未核实 | `GENERIC_CHANNELS`（候补） | 仅满足②；①③缺原文，不新增内置渠道，先登记为用户自备凭证 |
| 火山方舟 Coding Plan | ❌未核实 | ✅ | △有价目、额度与超售未核 | `GENERIC_CHANNELS`（候补） | 仅满足②；稳定性高风险，即便登记通用上游也需用户自行承担 429 |
| 小米 MiMo Token Plan | ❌未核实 | ✅ | ❌未核实 | `GENERIC_CHANNELS`（候补） | 仅满足②；①③缺原文 |

> 本轮**不接入、不新增内置渠道**（与 PO 决策一致）。三家均只有②成立，①③须拿到官方原文后复核；结论统一为 `GENERIC_CHANNELS` 候补，用户自备凭证可先用。

**证据完整度排序与下一轮动作**

1. 火山方舟 Coding Plan：②明确且有价目与稳定性观测，完整度最高 → 补①共享条款原文 + ③各档额度上限。
2. 小米 MiMo Token Plan：②明确 + 已知端点 `mimo.mi.com` → 补①条款 + ③各档额度数值。
3. 京东 JoyBuilder：仅②与 Lite 价，资料最少 → 补①条款 + ③额度。

| 动作 | 责任人 | 复查时间点 |
|---|---|---|
| 拉取三家官方价目与共享/转售条款原文，回填五字段 | PO（产品；需登录/企业资质时走运营） | 下一轮扫描（2026-12-14） |
| 拿真号确认鉴权头与模型目录，补 `GENERIC_CHANNELS` 配置示例 | builder | 下一轮扫描（2026-12-14） |
| 未取得项继续标 `[未核实]`/`[无法核实]` 并列复查，不阻塞其他渠道 | PO | 每轮扫描 |

---

## 4. 建议顺序

1. **P1-1 零输出假成功**（统计口径污染，最影响「成功率」可信度）
2. **P1-3 控制字符 500**（S，一次修复消掉一类 500）
3. **P1-2 账号级模型黑名单**（M，直接减少无效轮换）
4. **P1-4 入站 gzip / P1-6 批量导出**（各 S，可与上并行）
5. ~~OpenCode Go 真号验证 → 建 `src/provider/opencode_go/`~~ **已完成（12-11 回核）**：三协议 + 会话头 + Go 自有模型目录均已落地，路径 `src/provider/opencode_go/client.py`（`PROTOCOLS = ("openai", "anthropic", "gemini")`）
6. ~~MiniMax M Plan 条款复核 → 干净则接~~ **已完成（12-11 回核）**：落地路径 `src/provider/minimax_code/`（桌面端 OAuth 全套 client/oauth/credential）；公开订阅 Key 走 `GENERIC_CHANNELS`，未新增独立 provider

> **下一轮只剩**：P2-8（协议样本补到 8 家，现 5/13）与 §3.1 中尚未核实的 P2 渠道（京东 JoyBuilder / 火山方舟 Coding Plan / 小米 MiMo Token Plan 的额度与共享条款）。OpenCode Go、MiniMax M Plan 已落地，**不再进入下一轮评估**。

## 5. 未核实清单（排期前必须过）

1. ~~OpenCode Go：`x-opencode-session` 缺失是否 400；Go 与 Console 付费档模型目录差集；Teams 席位制下「一个 Key 多人用」是否被 abuse 检测命中。~~ **已核实并落地（12-11）**：缺失会话头即 `400 MissingSessionID`（`src/provider/opencode_go/client.py` 模块文档记录）；Go 有独立模型目录 `GET /inference/go/v1/models`。
2. ~~MiniMax M Plan 多人共享条款原文；积分→token 汇率。~~ **已落地（12-11）**：见 `src/provider/minimax_code/` 模块文档——每日签到积分为 Code 桌面端独有额度，公开 M Plan Key 走 `GENERIC_CHANNELS`，两条通道分开处理。
3. Command Code Provider 单账号能否稳定承载现有流量。
4. 京东 / 火山 / 小米三家的额度数值与共享条款（COD-336 已按五字段登记，见 §3.4；本轮无新上游原文，未核实项保留）。
5. 本仓 11 渠道是否有 `/v1/embeddings`（决定 embeddings 出口做不做）。
6. 图像生成：免费号是否放行、`usage.credit` 与 `data[]` 成功形状。
