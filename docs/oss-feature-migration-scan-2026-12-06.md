# 增量扫描（2026-12-06）：11-30 清单回核

> 本轮不新增发现，只做**回核**：把 [`oss-feature-migration-scan-2026-11-30.md`](oss-feature-migration-scan-2026-11-30.md) §2 的 P1 六项 + P2 八项逐条对代码，避免下一轮把已落地项重复评估。
> 基线：`21e21ad` / schema 46 / `KNOWN_PROVIDERS` 15 项（12 内置渠道 + `generic`；12-11 订正，原文误记为 13 项）。回核方式：每行代码锚点均按当日 HEAD 实际 `grep` 确认，行号即当前行号。
> 口径提醒：11-30 文档里的「位置」列是**当日的缺口位置**，不是今日实现位置；本表「落地位置」列才是可抽查的锚点。
> **二次复核（COD-113，HEAD `45067c7`）**：逐行 `sed -n "<行>p"` 抽查下表锚点，已修正四处漂移——P1-4 的 `limits.py` 行号、P2-7 的 IP 黑名单调用点（实现是 `access.py:103` `ip_blocked`，调用在 `webapp/security.py:163`）、P2-9 的 `refreshable` 列与 `_refreshable_flag` 行号、P2-10 的日志截断调用点（实际走 `truncate_line`）。抽查命令：
> `grep -n "_record_empty_output" src/engine/executor.py`、`grep -n "blocked_models" src/db/schema.sql src/db/repo.py`、`grep -n "sanitize_header_value" src/provider/credential_fields.py`、`grep -n "_content_encoding\|decompressobj" src/webapp/limits.py`、`grep -n "class ModelRateLimiter" src/engine/model_rate.py`、`grep -n "credentials/export" src/api/admin_credentials.py`、`grep -n "ip_blocked" src/auth/access.py src/webapp/security.py`、`grep -n "refreshable" src/db/schema.sql src/db/repo.py`、`grep -n "truncate_line" src/webapp/log_buffer.py`。

---

## 1. 11-30 清单回核（先确认哪些已落地，避免重复提）

### P1

| 11-30 项 | 状态 | 落地位置 | 结论 |
|---|---|---|---|
| P1-1 零输出被记成成功 | ✅ 已落地 | `src/engine/executor.py:2011` `_record_empty_output`；判据 `_empty_output`（定义 `:3720`，调用 `:1593` / `:2457`）；重试一次仍空 → `empty_final` 走失败记账（`:1617-1641`） | 收下请求零输出记 `ok=False` + `error_type="empty_output"`，零冷却、同号重试 1 次 |
| P1-2 账号级模型黑名单 | ✅ 已落地 | `src/db/schema.sql:97` `credentials.blocked_models`；选号过滤 `src/db/repo.py:105` `model_matched` / `:125` 返回判定；写入 `src/db/repo.py:885`；面板整表替换 `src/api/admin_credentials.py:625-641` | glob 逗号分隔，逐号编辑与 `allowed_models` 同语义 |
| P1-3 凭证含控制字符 → 500 | ✅ 已落地 | `src/provider/credential_fields.py:27` `_HEADER_UNSAFE` + `:30` `sanitize_header_value`；调用点如 `src/provider/qwen_code/credential.py:115` | 导入期剥 `[\x00-\x1f\x7f]`，其余字节无损，归 `INVALID` 不罚号 |
| P1-4 入站 gzip 请求体 | ✅ 已落地 | `src/webapp/limits.py`：`_content_encoding:74`、非 gzip 显式 415（`:59` `unsupported_content_encoding`）、流式 `zlib.decompressobj` 解压（`:136`）后按明文计数 | 支持 gzip；`br`/`zstd` 明确 415 并说明，限额改按解压后字节 |
| P1-5 按模型限流映射 | ✅ 已落地 | `src/engine/model_rate.py:98` `ModelRateLimiter`（桶键 `(渠道, 模型)`）；配置 `src/runtime_settings.py:152` `model_chat_min_intervals`；装配 `src/main.py:937`；调用点 `src/engine/executor.py:1460` / `:2389` → `:3243` `_wait_model_rate`（在 `_lease` 之前） | **事前**节流桶已在，键从「渠道+凭证」扩到「渠道+模型」，留空 = 零开销；`per_model_tokens` 是并存的日额度熔断层，不替代 |
| P1-6 凭证批量导出 | ✅ 已落地 | `src/api/admin_credentials.py:1016` `POST /api/credentials/export` | 复用单条脱敏与 `credential.export` 审计，导出条目与 `batch-import` 同形可回灌 |

> P1-5 订正：11-30 文档把它记成「只有渠道级 `*_chat_min_interval`」，实际同一批 P1 落地（`41a97ab`，2026-11-30）就把桶键扩到了 `(渠道, 模型)`。`per_model_tokens`（`src/engine/limits.py:48`）是**另一层**——日额度熔断，不是节流桶；两者并存，不互相替代。故本轮**无未落地 P1**。
>
> **COD-113 复核**：工单描述称「P1-5 仍只有 `per_model_tokens` 日额度，没有事前节流桶」——按 HEAD `45067c7` 复查**不成立**：`src/engine/model_rate.py:98` `ModelRateLimiter` 存在，配置项 `src/runtime_settings.py:152` `model_chat_min_intervals`，装配 `src/main.py:937`，调用在 `src/engine/executor.py:1460` / `:2389`（`_wait_model_rate`，在 `_lease` 之前）。**事前节流桶已落地**，故不把它写成未落地项；未落地只余 P2-8；P2-12 / P2-13 已于 2026-12-10 定论不做（见下表与 §2）。

### P2

| 11-30 项 | 状态 | 落地位置 | 结论 |
|---|---|---|---|
| P2-7 全局 IP 黑名单 | ✅ 已落地 | `src/runtime_settings.py:92` `blocked_ips`；判定 `src/auth/access.py:103` `ip_blocked`；拦在鉴权前 `src/webapp/security.py:163`（命中 403 `ip_blocked`）；`src/config.py:125`；域名解析结果也过一遍（`src/runtime_settings.py:690` `getaddrinfo`） | 逗号分隔 IP/CIDR，命中即 403，拦在鉴权之前，读路径 fail open |
| P2-8 真实协议样本 8 家 | ✅ 已完成（14/14） | `src/provider/fixtures/`（全部内置渠道，含 codebuddy_intl 独立目录；gemini_cli 额外保留）；回放测试 `tests/provider/test_protocol_samples.py` 覆盖率断言（分母派生自 `KNOWN_PROVIDERS` 排除 `generic`，已覆盖数派生自「fixtures 目录 ∩ 内置渠道」− PENDING，PENDING 已清空）| COD-334 补齐 zen / kilo / officeace / lingxi / copilot / qwen_code / codebuddy_intl / opencode_go / minimax_code 的脱敏结构样本；内置渠道 14/14 均有成功流与错误样本，上游信封或业务码一变即由离线回放挡下 |
| P2-9 不可续期标注 | ✅ 已落地 | `src/db/schema.sql:78` `refreshable`（第 42 版补列）；派生 `src/db/repo.py:135` `_refreshable_flag` | NULL=未知/可续期，1=结构性不可续期；只由写入口派生，读路径不猜 |
| P2-10 日志截断按 rune | ⚪ 无需修 | `src/webapp/log_buffer.py:285` `truncate_line(message)`（定义 `:49`，阈值 `:46` `MAX_LINE_CHARS = 4000`） | Python `str` 按码位切片，汉字不会被劈开；仅 ZWJ/组合字符簇可被切，与 11-30 的「劈开汉字」判断不符，不再排期 |
| P2-11 `generic` 多渠道 | ✅ 已落地 | `GENERIC_CHANNELS` + `src/engine/model_resolver.py`、`src/main.py::_generic_channel_endpoints` | 11-30 已标，沿用 |
| P2-12 图像生成出口 | ⚪ 已定论：不做 | `grep -rn "images/generations" src/ web/src` 有意保持零命中；证据 `scripts/probe_image_video_export.py --real-upstream` | 2026-12-10 免费档实测 `POST /zen/v1/images/generations` → HTTP 404（空回包、无 `data[]`），路由不存在，纯透传无对象，故不做 |
| P2-13 视频生成（异步任务） | ⚪ 已定论：不做 | `grep -rn "videos/generations" src/ web/src` 有意保持零命中；证据同 P2-12 脚本 `--kind videos` | 2026-12-10 实测 `POST /zen/v1/videos/generations` → HTTP 404；异步任务还需任务状态存储，本轮不做 |
| P2-14 `embeddings` 出口 | ✅ 已落地 | `src/api/embeddings.py:32` `POST /v1/embeddings`；挂载 `src/main.py:1359` | 复用白名单与配额准入，超限 429 不消耗上游额度 |

---

## 2. 下一轮只剩这些（不要重复评估上表 ✅ 项）

| 项 | 状态 | 备注 |
|---|---|---|
| P2-8 协议样本补到 8 家 | 14/14 | COD-334 按现有模板补齐剩余 9 家（脱敏结构样本），覆盖率门禁已覆盖全部内置渠道 |

> **下一轮只剩**：上表 P2-8，加上 11-30 §3.1 中尚未核实的 P2 渠道（京东 JoyBuilder / 火山方舟 Coding Plan / 小米 MiMo Token Plan 的额度与共享条款）。OpenCode Go、MiniMax M Plan 已落地，**不再进入下一轮评估**。

> P2-12（图像）/ P2-13（视频）已于 2026-12-10 定论**不做**（免费档实测 404，证据见上表与 `scripts/probe_image_video_export.py`），不再进入下一轮评估。

---

## 4. 12-11 回核（纯状态订正，未新增评估）

本轮**只订正状态与计数**，不新增渠道评估、不重评 P2-8 的技术可行性。

- **`KNOWN_PROVIDERS` 基线：13 项 → 15 项**（12 项内置渠道 + `opencode_go` + `minimax_code` + `generic`）。常量定义在 `src/engine/model_resolver.py:23-25`：codebuddy / codebuddy_intl / trae / zen / kilo / qoder / codearts / officeace / raccoon / lingxi / copilot / qwen_code 为原 12 项。原文记的 13 项是漏算 `opencode_go` / `minimax_code` 后的旧基线，已作废。
- **渠道段 P0 / P1 状态订正**：11-30 记为 P0 待接的 **OpenCode Go 已落地**——落地路径 `src/provider/opencode_go/client.py`（三协议 `PROTOCOLS = ("openai", "anthropic", "gemini")` + `x-opencode-session` 硬门禁）。记为 P1 待接的 **MiniMax M Plan 已落地**——落地路径 `src/provider/minimax_code/`（`client.py` / `oauth.py` / `credential.py` / `events.py`；公开订阅 Key 走 `GENERIC_CHANNELS`，不新增独立 provider）。两者均已进 `KNOWN_PROVIDERS`。
- **作废结论**：「渠道侧唯一 P0 = OpenCode Go」与「建议顺序第 5/6 步：真号验证 → 建 `src/provider/opencode_go/`」两句已不成立，两项均转为已完成项。
- **下一轮收敛**：只剩 P2-8（真实协议样本补到 8 家）与 11-30 §3.1 中尚未核实的 P2 渠道（京东 JoyBuilder / 火山方舟 Coding Plan / 小米 MiMo Token Plan 的额度与共享条款）。P2-8 的样本覆盖计数已按 14 项内置渠道基线重算为 **5/14**（分母取 `KNOWN_PROVIDERS` 排除 `generic`，已覆盖数取「fixtures 目录 ∩ 内置渠道」− PENDING；非内置的 gemini_cli 保留样本但**不计入分子**，故分子恒为分母子集，比值不超过 100%）。
- **边界**：纯文档改动，不动 `src/`、`tests/`、`schema.sql` 与任何渠道代码；渠道落地路径只写模块路径不带行号，避免下次重构失效。

---

## 3. 明确不做（沿用 11-30，不重复评估）

语义/SDE 压缩、MCP 网关、多副本共享 SQLite / K8s 多副本、自托管 Langfuse/Helicone、`rerank`/`audio`/`batch`、Codex WebSocket 增量、按 token 计量计费、uTLS 侧车（除非接 Grok）。
