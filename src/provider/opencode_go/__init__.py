"""OpenCode Go（$10 订阅档）渠道。

与同厂的 `zen` 是**两套东西**：Go 走 `/inference/go` 根（base_url、认证头、
模型目录都与 zen 不同），所以本包自带客户端与协议适配，**不引用**
`provider/zen` 任何文件（那边改门禁伪装不会影响这里，反之亦然）。

本包只承担三件渠道私有的事：

1. 端点族：`/inference/go` 下三协议各自一个根——OpenAI
   （`/openai/v1/chat/completions`）、Anthropic（`/anthropic/v1/messages`）、
   Gemini（`/google/v1beta/models/<m>:streamGenerateContent`），模型清单在
   `/inference/go/v1/models`；
2. 认证：`Authorization: Bearer <Go API key>` **且**必带
   `x-opencode-session`（实测缺失 → `400 MissingSessionID`；官方口径是同一段
   对话复用同一个值以命中 prompt cache，故按会话线索派生稳定 id）；
3. 额度：读 `/inference/go/v1/usage` 的 rolling / weekly / monthly 三窗口
   （0-100 已用百分比）；读不到或形状不符时 `probe_quota` 返回「未知」而非
   「耗尽」。
"""

from .client import OpenCodeGoClient, OpenCodeGoProvider

__all__ = ["OpenCodeGoClient", "OpenCodeGoProvider"]
