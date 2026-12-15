# docs 索引

> `docs/` 不入库（`.gitignore`），是本地工作区。先读「现状文档」即可掌握系统；存档只在追查某个决定的来龙去脉时翻。
>
> 最后核对：2026-12-06。

## 一、现状文档（与代码同步维护）

| 文件 | 内容 | 维护时机 |
|---|---|---|
| [`../README.md`](../README.md) / [`../README.en.md`](../README.en.md) | 安装、使用、配置、运维（中英镜像，结构一一对应） | 行为 / 配置变更 |
| [`../TECHNICAL.md`](../TECHNICAL.md) | 技术栈、模块、协议、时序、测试 | 实现变更 |
| [`../PROPOSAL.md`](../PROPOSAL.md) | 目标、上游可行性、架构、数据模型、安全边界 | 方向变更 |
| [`../AGENTS.md`](../AGENTS.md) | 提交前质量门槛与纪律 | 流程变更 |
| [`../SECURITY.md`](../SECURITY.md) | 漏洞报告方式与部署信任边界 | 少见 |
| [`local-environment.md`](local-environment.md) | 本机部署形态（Docker Compose + Caddy、launchd 已禁用、端口、库、排障） | 本机环境变更 |
| [`site-map.md`](site-map.md) / [`page-inventory.md`](page-inventory.md) / [`site-map.html`](site-map.html) | 管理台路由、页面清单与可视化站点地图 | 新增页面 |
| [`nav-badges-plan.md`](nav-badges-plan.md) | 侧栏角标口径与角色矩阵（已落地，文件名沿用） | 角标口径变更 |
| [`11128-channel-content-guard.md`](11128-channel-content-guard.md) | 渠道风控 11128 排查手册 | 规则变更 |
| [`oss-watchlist.md`](oss-watchlist.md) | 开源跟踪仓库清单（扫描唯一来源） | 每轮扫描 |
| [`codebuddy-intl-analysis-2026-10-29.md`](codebuddy-intl-analysis-2026-10-29.md) | 国际站两套门 / 指纹 / 11140 冷却的实测依据 | 国际站协议变更 |
| [`optimization-backlog-2026-11-23.md`](optimization-backlog-2026-11-23.md) | 性能 / 健壮性优化清单与验收（#25 阻塞，其余已落地） | 优化落地时 |

## 二、待执行规划（未落地，勿当现状读）

| 文件 | 状态 |
|---|---|
| [`cc-switch-replacement-plan-2026-10-26.md`](cc-switch-replacement-plan-2026-10-26.md) | 未落地。配置层（写各 agent 本机配置）仍是缺口；路由层已由本仓覆盖 |
| [`zcode-integration-design-2026-10-30.md`](zcode-integration-design-2026-10-30.md) | 未落地。接入前须先跑 P0 验证（claim / 队列 / 免费额度归属） |
| [`portable-features-and-fixes-2026-10-23.md`](portable-features-and-fixes-2026-10-23.md) | 部分落地：F1/F2/F4/F5/F6/F7 已修，F3 降级，F8/F9/F10 未做 |

## 三、时点存档（结论已过期或被后续轮次取代，不再更新）

按时间倒序。**最新一轮 = [`oss-feature-migration-scan-2026-12-14.md`](oss-feature-migration-scan-2026-12-14.md)**（12-14 四路扫描：新渠道 0，watchlist 增 2 仓，功能缺口 P1 7 / P2 6；下一轮从这里起步）。

### 3.1 调研与扫描（最近 3 个月）

| 文件 | 说明 |
|---|---|
| [`oss-feature-migration-scan-2026-12-14.md`](oss-feature-migration-scan-2026-12-14.md) | 最新一轮：watchlist 回核 + 新渠道候选 + 新开源反代 + 头部网关特性；下一轮扫描入口 |
| [`research-2026-12-13-deveco-feasibility.md`](research-2026-12-13-deveco-feasibility.md) | DevEco 渠道可行性（ToS gray，待决策） |
| [`oss-feature-migration-scan-2026-12-06.md`](oss-feature-migration-scan-2026-12-06.md) | 11-30 清单回核（P1 六项全落地，含 P1-5 按模型限流；P2 余 8 / 12 / 13 未做） |
| [`oss-feature-migration-scan-2026-11-30.md`](oss-feature-migration-scan-2026-11-30.md) | 上一轮：渠道 0 个「免费+合规+可共享」，P0 = OpenCode Go；功能 P1 6 / P2 8（P1 全部、P2 3 项 + `generic` 多渠道已落地） |
| [`research-2026-11-23-internal-audit.md`](research-2026-11-23-internal-audit.md) 等 5 篇 | 5 路扩面调研：内部审计 / 渠道（[`channels-vendor`](research-2026-11-23-channels-vendor.md)、[`channels-oss-free`](research-2026-11-23-channels-oss-free.md)）/ 功能（[`features-ecosystem`](research-2026-11-23-features-ecosystem.md)、[`features-gateways`](research-2026-11-23-features-gateways.md)）。可执行项已整理为 `optimization-backlog` |
| [`zen-console-scan-2026-12-01.md`](zen-console-scan-2026-12-01.md) | Console 付费 Key / Go 接入缺口与免费层 429 实测 |
| [`zen-console-scan-2026-11-19.md`](zen-console-scan-2026-11-19.md) | Zen 控制台与端点实测 |
| [`oss-feature-migration-scan-2026-11-23.md`](oss-feature-migration-scan-2026-11-23.md) | 11-23 轮扫描 |
| [`oss-feature-migration-scan-2026-11-19.md`](oss-feature-migration-scan-2026-11-19.md) | F1（tools/search + fetch）与 F3 之外的候选仍未排期 |
| [`oss-feature-migration-scan-2026-11-18.md`](oss-feature-migration-scan-2026-11-18.md) | P0-1～P0-4 当晚落地；P1-1（generic）/ P1-2（tools）/ P1-3（Gemini）/ P1-5（图片上传）均已落地 |
| [`oss-feature-migration-scan-2026-11-15.md`](oss-feature-migration-scan-2026-11-15.md) | 渠道 4 个新候选条款全核 → 否决 / 观察；功能 4 条已落地 |
| [`oss-feature-migration-scan-2026-11-04-round2.md`](oss-feature-migration-scan-2026-11-04-round2.md) | 当日第二轮；小浣熊已接入 |
| [`oss-feature-migration-scan-2026-11-04.md`](oss-feature-migration-scan-2026-11-04.md) | `thread-id` 粘性键已落地 |
| [`oss-feature-migration-scan-2026-11-03.md`](oss-feature-migration-scan-2026-11-03.md) | 含 CodeArts 001001005 误判 PLAN 的 P0（已修） |
| [`channel-live-verification-2026-11-03.md`](channel-live-verification-2026-11-03.md) | 候选渠道真号实测（判据：能否承载 coding agent 请求） |
| [`copilot-oss-research-2026-11-03.md`](copilot-oss-research-2026-11-03.md) | Copilot 开源实现调研；协议可借鉴、鉴权路径不成立 |
| [`.scan-2026-11-06/SUMMARY.md`](.scan-2026-11-06/SUMMARY.md) | 11-06 轮：渠道无可立即接入项；功能 3 条缺口（2 条 P0，均已修）。明细 `agent1-watchlist` / `agent2-discovery` / `agent3-products` / `agent4-clients` |
| [`oss-feature-migration-scan-2026-10-31.md`](oss-feature-migration-scan-2026-10-31.md) | Qoder `queueCount=0` 空等已修（`parse_queue_hint` 现认 `queueCount`）；11128 `@路径` 指纹族已补 |
| [`oss-feature-migration-scan-2026-10-30.md`](oss-feature-migration-scan-2026-10-30.md) | 出站密钥脱敏已部分落地（`src/engine/privacy.py`，单向不可还原）；个人模型表未做 |
| [`oss-feature-migration-scan-2026-10-29-delta.md`](oss-feature-migration-scan-2026-10-29-delta.md) / [`oss-feature-migration-scan-2026-10-29.md`](oss-feature-migration-scan-2026-10-29.md) | 当日增量 / 日更扫描 |
| [`oss-feature-migration-scan-2026-10-28-delta.md`](oss-feature-migration-scan-2026-10-28-delta.md) / [`oss-feature-migration-scan-2026-10-28.md`](oss-feature-migration-scan-2026-10-28.md) | 当日增量 / 日更扫描 |
| [`oss-feature-migration-scan-2026-10-27.md`](oss-feature-migration-scan-2026-10-27.md) | 五路复核；文中四项 P0 后续已全部补齐 |

### 3.2 竞品与渠道早期调研（2026-10 上旬）

| 文件 | 说明 |
|---|---|
| [`competitor-comparison.md`](competitor-comparison.md) | 10-05 ~ 10-09 快照，被 10-14 之后各轮取代 |
| [`competitor-scan-2026-10-22.md`](competitor-scan-2026-10-22.md) | 渠道与功能缺口 |
| [`competitor-scan-2026-10-20.md`](competitor-scan-2026-10-20.md) | 增量 |
| [`competitor-scan-2026-10-18.md`](competitor-scan-2026-10-18.md) | 重扫与迁移候选 |
| [`competitor-scan-2026-10-14.md`](competitor-scan-2026-10-14.md) | 首轮全扫；后几轮只留增量 |
| [`migration-plan-2026-10-18.md`](migration-plan-2026-10-18.md) | A–E 全部落地，已压缩为「条目 → 落点」索引 |
| [`channel-free-quota-analysis-2026-10-22.md`](channel-free-quota-analysis-2026-10-22.md) | 免费额度随时变，落地前必须重核 |
| [`channel-integration-recommendation-2026-10-23.md`](channel-integration-recommendation-2026-10-23.md) | 接入判定，被 ZCode / WorkBuddy 后续封堵修正 |
| [`channel-oss-implementation-scan-2026-10-23.md`](channel-oss-implementation-scan-2026-10-23.md) | 候选渠道是否存在开源实现的核实 |
| [`upstream-channel-candidates.md`](upstream-channel-candidates.md) | 候选渠道判据与矩阵；额度 / 可用性行需重核 |
| [`officeace-orcaterm-feasibility.md`](officeace-orcaterm-feasibility.md) | OfficeAce 已接（`src/provider/officeace/`）；OrcaTerm 未接 |
| [`trae-endpoint-verification-2026-10-18.md`](trae-endpoint-verification-2026-10-18.md) | TRAE 端点实测；结论已进 `_CHANNEL_WINDOW_FLOOR`（`src/api/context.py`） |

## 四、写作约定

- 存档标题带日期，**只追加不回头改结论**；新结论写进最新一篇，并在本索引更新状态。
- 每篇开头一行 `> 结论：…`；正文短句 + 列表 / 表格，删过程叙事。
- 引用上游实测写清「日期 + 实测环境」；超过 30 天的额度 / 协议数字默认不可信。
- 现状文档（第一节）不写计划与推演；计划一律进第二节。
- 已落地的扫描条目在本索引标注「已修 / 已接」，不改写存档正文。
