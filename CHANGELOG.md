# Changelog

本项目的所有重要变更都记录在此文件。

格式遵循 [Keep a Changelog 1.1](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [SemVer](https://semver.org/lang/zh-CN/)。
版本号以 `pyproject.toml` 的 `project.version` 为唯一真源；打 tag 前在同一个 PR 内更新本文件。
每个 GitHub Release 的正文由发布流水线（`.github/workflows/publish.yml`）依据 `.github/release.yml` 的标签分类自动生成，并附当次镜像 tag 与 digest。

## [Unreleased]

### Added

- Anthropic 兼容链路的 `/anthropic` 前缀别名：`/anthropic/v1/messages`、`/anthropic/v1/messages/count_tokens` 复用同一 handler，与既有 `/anthropic/v1/models` 同前缀；`ANTHROPIC_BASE_URL` 指 `.../anthropic` 时列模型、发消息、计 token 全通，根路径 `/v1/*` 行为不变。

### Changed

### Fixed

### Security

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

[Unreleased]: https://github.com/RobbsLuo/Coding2API/compare/v0.15.1...HEAD
[0.15.1]: https://github.com/RobbsLuo/Coding2API/releases/tag/v0.15.1
