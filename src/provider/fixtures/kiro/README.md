# kiro 协议样本

- **渠道**：Kiro（CodeWhisperer 血统，`PROPOSAL §8.2`），provider id `kiro`
- **协议**：`runtime.*.kiro.dev/generateAssistantResponse` 私有 JSON 事件流
- **入库**：COD-359，契约先行；解析实现见 `src/provider/kiro/events.py`，
  回放断言见 `tests/provider/kiro/test_events.py`（同一批样本在
  `tests/provider/kiro/fixtures/`）
- **脱敏**：仅保留字段名、事件形状、错误码与最小文案；`toolUseId` / trace 占位，
  无凭证 / cookie / 邮箱原文。上线前须以真号抓包复核。
