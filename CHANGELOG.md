# Changelog

本项目的所有重要变更都记录在此文件。

格式遵循 [Keep a Changelog 1.1](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。
版本号以 `pyproject.toml` 的 `project.version` 为唯一真源；打 tag 前在同一个 PR 内更新本文件。
每个 GitHub Release 的正文由发布流水线（`.github/workflows/publish.yml`）依据 `.github/release.yml` 的标签分类自动生成，并附当次镜像 tag 与 digest。

## [Unreleased]

### Added

- 新增第 14 个内置渠道 `minimax_code`（MiniMax Code 桌面端 OAuth 档）：设备码 + PKCE 登录轨，聊天走 `{region}/mavis/api/v1/llm/v1/messages`（标准 Anthropic Messages，载荷翻译与 SSE 解析复用 `provider/generic/protocol.py`），额度走 `coding_plan/remains` 两跳（个人 workspace → `op_group_id`，`model_remains[]` 百分比口径），另有每日签到（`signin/status|claim`）。**与「M Plan 订阅 Key」是两条通道**：付费订阅 Key 走官方公开端点，配 `GENERIC_CHANNELS=名字=https://api.minimax.cn/anthropic#anthropic` 即可；本渠道花的是官方限「仅 MiniMax Code 使用」的签到积分。拿不到 `account_id` / `groupId` 时额度判「未知」而非「耗尽」；签到响应缺 `data` 判协议违规而非「已签到」（否则任务按成功封账到当天）。新增 `MINIMAX_CODE_*` 六个配置项，`MINIMAX_CODE_REGION` 写错装配期即报错。ToS 记 `gray`。

### Fixed

- Gemini 原生出口 `/v1beta/*` 与 `GET /v1beta/openai/models` 别名此前不产生请求访问日志行（前缀表漏了 `v1beta/`），现与 `/api`、`/v1`、`/anthropic` 一致记录（COD-140）。
- 账号级风控（`restricted`）在**冷却期内**的重复命中不再升级退避：同一批在途请求的迟到响应（实测 2026-12-08 21:08:52 小浣熊 055920 首撞 200109 写入 3h，一个 61s 后才回来的并发请求把 `err_count` 从 1 抬到 2 → 6h）和人工强制恢复后的重放会把一次命中链越拖越长；现在只保留原冷却（上游点名更晚的恢复时刻仍可延长），冷却到期后的再次命中才按次数翻倍。
- SPA 兜底路由的写方法前缀补齐 `v1beta`：`POST/PUT/PATCH/DELETE /v1beta`（无尾斜杠）不再落回 SPA 返回 200 + HTML，与 GET `/v1beta`、任意方法 `/v1beta/` 统一回 JSON 404。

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

[Unreleased]: https://github.com/RobbsLuo/Coding2API/compare/v0.16.0...HEAD
[0.16.0]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.16.0
[0.15.1]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.15.1
