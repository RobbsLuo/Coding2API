# kiro 协议样本

- **渠道**：Kiro（CodeWhisperer 血统，`PROPOSAL §8.2`），provider id `kiro`
- **协议**：`runtime.*.kiro.dev/generateAssistantResponse` 私有 AWS EventStream
  （`application/vnd.amazon.eventstream` 二进制帧；`:event-type` 头 + JSON 载荷）
- **出处**：OAuth 端点（`oidc.us-east-1.amazonaws.com/client/register` /
  `device_authorization` / `token`）与 runtime 端点 2026-12-29 实测探针
  （见 `tests/provider/kiro/fixtures/live-probes.jsonl`）；事件类型与字段名取自
  Kiro 1.4.5 官方客户端静态反编译（`docs/Kiro-1.4.5/re/stream-*.txt`）与
  kiro-gateway / OmniRoute 线上抓包口径。
- **样本**：`chat-success.eventstream`（真实 EventStream 二进制帧，含
  `assistantResponseEvent` / `reasoningContentEvent` / `toolUseEvent` /
  `metadataEvent`）；`error-quota.eventstream`（`ThrottlingException` 异常帧）；
  `error-unauth.json`（runtime 未授权 400 实测响应）。均脱敏：无真实凭证 /
  账号 / 正文，`toolUseId` 与 signature 占位。
