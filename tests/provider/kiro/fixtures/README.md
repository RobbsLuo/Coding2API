# kiro 协议样本

- **渠道**：Kiro（AWS CodeWhisperer 血统，`PROPOSAL §8.2`）
- **账号类型**：部署方自有账号（AWS Builder ID 设备码 + PKCE，AWS SSO OIDC）
- **入库日期**：2026-12（COD-359）
- **协议形状**：`runtime.*.kiro.dev/generateAssistantResponse` 回 AWS EventStream
  二进制帧（12 字节 prelude + 头 + JSON 载荷 + 4 字节 CRC32），由
  `events.FrameDecoder` 按 prelude 总长切帧。
- **样本来源**：
  - `chat-success.eventstream` / `error-quota.eventstream`：按 Kiro 1.4.5 官方
    客户端静态反编译中的事件名与字段（`assistantResponseEvent` /
    `reasoningContentEvent` / `toolUseEvent` / `metadataEvent.usage` /
    `:exception-type=ThrottlingException`）编码的真实 EventStream 帧；
  - `error-unauth.json`：2026-12-29 对
    `https://runtime.us-east-1.kiro.dev/generateAssistantResponse` 的未授权
    实测响应（`{"message":"profileArn is required for this request.","reason":null}`）；
  - `live-probes.jsonl`：同日对 `oidc.us-east-1.amazonaws.com` 的
    `client/register`、`device_authorization`、`token`（pending / refresh）
    实测探针结果（字段名按响应 camelCase）。
- **脱敏方式**：无凭证、cookie、邮箱、手机号或正文原文；`toolUseId` / signature
  一律占位。
