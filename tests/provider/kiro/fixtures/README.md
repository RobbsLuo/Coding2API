# kiro 协议样本

- **渠道**：Kiro（AWS CodeWhisperer 血统，`PROPOSAL §8.2`）
- **账号类型**：部署方自有账号（AWS Builder ID 设备码 + PKCE）
- **入库日期**：2026-12（COD-359 契约先行入库）
- **脱敏方式**：仅保留字段名、事件形状、错误码与最小可复现文案；`toolUseId` /
  `request_id` 一律占位，正文无凭证、cookie、邮箱、手机号原文。
- **形状**：`runtime.*.kiro.dev/generateAssistantResponse` 私有 JSON 事件流，
  每行一个事件对象；结束无 `[DONE]` 哨兵，末帧后断流（FINISH 由客户端补）。

> 注意：本样本据 CodeWhisperer / Kiro 公开逆向资料构造，**上线前须以真号抓包
> 复核**（PO 决定：先钉契约，解析器按 fixture 实现）。
