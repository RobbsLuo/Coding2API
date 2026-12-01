"""Legacy 文本补全（`POST /v1/completions`）的入站/出站适配。

本服务内部只有 chat 管线，这里只做一层薄转换：`prompt` → 单条 user 消息，
chat completion → `text_completion`。不新增上游链路，不实现 legacy 独有语义。
"""
