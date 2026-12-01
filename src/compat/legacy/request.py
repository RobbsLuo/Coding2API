"""Legacy 文本补全入站：`prompt` → 单条 user message。

`POST /v1/completions` 是 text-davinci 时代的协议，本服务只实现 chat 子集，
因此这里把 prompt 包成一条 user 消息交给现有 chat 管线（选号 / 冷却 /
粘性 / 限流 / 统计 / 审计全部复用），并**显式**处理两类 legacy 差异：

- `prompt`：字符串直接成消息；字符串数组按 `PROMPT_JOINER` 拼接（本服务
  结构上只产出单个 choice，逐条补全会静默只回第一条）；token id 数组显式
  400（本服务不做分词，无法还原成文本）。
- 无法语义实现的参数：`echo=true` / `logprobs!=0` / `best_of!=1` / 非空
  `suffix` 显式 400（静默忽略会给出「看起来对、语义错」的结果）；
  默认值（`echo=false`、`logprobs=0`、`best_of=1`）放行。

`n>1` 由 `validate_numeric_fields` 统一拒绝（出口只能产生单个 choice，
与 chat 出口同一口径）。
"""

from __future__ import annotations

from typing import Any

from ..openai.request import (
    MAX_OUTPUT_TOKENS,
    ChatRequest,
    InvalidRequest,
    require_positive_int,
    validate_numeric_fields,
)

# 字符串数组 prompt 的拼接符：只做一个请求（单个 choice）时的确定性口径。
PROMPT_JOINER = "\n"

# 入站放行、但下游 chat 管线不认识的 legacy 字段：校验后从 raw 摘掉，
# 避免透传到上游换来一个「未知参数」4xx（等于让老客户端把凭证打凉）。
DROPPED_KEYS = ("prompt", "echo", "logprobs", "best_of", "suffix")


def _prompt_text(prompt: Any) -> str:
    """prompt → 纯文本：只接受字符串或字符串数组。"""
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list) and prompt and all(
            isinstance(item, str) for item in prompt):
        return PROMPT_JOINER.join(prompt)
    raise InvalidRequest("prompt must be a string or a non-empty array of strings")


def _reject_unsupported(raw: dict[str, Any]) -> None:
    """legacy 独有语义：没有实现就明确拒绝，不静默忽略。"""
    if raw.get("echo") is True:
        raise InvalidRequest("echo is not supported")
    if raw.get("logprobs") not in (None, 0):
        raise InvalidRequest("logprobs is not supported")
    if raw.get("best_of") not in (None, 1):
        raise InvalidRequest("best_of is not supported")
    if raw.get("suffix") not in (None, ""):
        raise InvalidRequest("suffix is not supported")


def parse_completion_request(body: Any) -> ChatRequest:
    """`/v1/completions` 请求体 → 内部 `ChatRequest`（单条 user 消息）。"""
    if not isinstance(body, dict):
        raise InvalidRequest("request body must be a JSON object")
    if "prompt" not in body:
        raise InvalidRequest("prompt is required")
    text = _prompt_text(body["prompt"])
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        raise InvalidRequest("model must be a string")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise InvalidRequest("stream must be a boolean")
    # 与 chat 出口同一套数值边界：畸形值在入口 400，不打上游、不冷却凭证。
    raw = dict(body)
    _reject_unsupported(raw)
    validate_numeric_fields(raw)
    if raw.get("max_tokens") is not None:
        require_positive_int(raw["max_tokens"], "max_tokens",
                             maximum=MAX_OUTPUT_TOKENS)
    for key in DROPPED_KEYS:
        raw.pop(key, None)
    return ChatRequest(model=model or "", stream=stream,
                       messages=[{"role": "user", "content": text}], raw=raw)
