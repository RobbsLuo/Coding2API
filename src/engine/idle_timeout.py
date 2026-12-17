"""按 model / effort 覆盖流式空闲超时（`MODEL_IDLE_TIMEOUT_SECONDS`）。

配置是一段 JSON 对象文本：键为 `model` 或 `model|effort`，值为秒数。
- 匹配顺序：`model|effort` 精确命中 → `model` → 全局 `stream_idle_timeout_seconds`；
- 模型名与 effort 都按去空白、转小写归一；无 effort 时只匹配 `model` 键；
- 写入路径严格校验（非空键、正数且 ≤ 3600 秒），读路径宽容：非法条目忽略并
  记 warning，不影响启动与请求；未配置时行为与改动前完全一致。
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

MAX_MODEL_IDLE_TIMEOUT_SECONDS = 3600.0


def _normalize_key(raw_key: Any) -> tuple[str, str | None]:
    if not isinstance(raw_key, str):
        raise ValueError("键必须是字符串")
    text = raw_key.strip()
    if not text:
        raise ValueError("键不能为空")
    if "|" in text:
        model, _, effort = text.partition("|")
        model = model.strip().lower()
        effort = effort.strip().lower()
        if not model or not effort or "|" in effort:
            raise ValueError(f"键格式应为 model 或 model|effort，收到 {raw_key!r}")
        return f"{model}|{effort}", effort
    return text.lower(), None


def _normalize_value(raw_value: Any) -> float:
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        raise ValueError(f"值必须是数字，收到 {raw_value!r}")
    value = float(raw_value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"值必须是正数，收到 {raw_value!r}")
    if value > MAX_MODEL_IDLE_TIMEOUT_SECONDS:
        raise ValueError(
            f"值不能超过 {int(MAX_MODEL_IDLE_TIMEOUT_SECONDS)} 秒，收到 {raw_value!r}")
    return value


def parse_model_idle_timeouts(raw: Any, *, strict: bool = False) -> dict[str, float]:
    """JSON 文本（或 dict）→ `{归一化键: 秒数}`；非法项按 strict 拒绝或忽略告警。"""
    if isinstance(raw, dict):
        data: Any = raw
    else:
        text = raw if isinstance(raw, str) else str(raw or "")
        if not text.strip():
            data = {}
        else:
            try:
                data = json.loads(text)
            except (TypeError, ValueError) as error:
                if strict:
                    raise ValueError(
                        f"model_idle_timeout_seconds 必须是合法 JSON 对象：{error}") from error
                logger.warning("忽略非法的 model_idle_timeout_seconds 配置 %r: %s",
                               raw, error)
                return {}
    if not isinstance(data, dict):
        message = "model_idle_timeout_seconds 必须是 JSON 对象"
        if strict:
            raise ValueError(message)
        logger.warning("忽略非法的 model_idle_timeout_seconds 配置 %r: %s", raw, message)
        return {}
    parsed: dict[str, float] = {}
    for raw_key, raw_value in data.items():
        try:
            key, _ = _normalize_key(raw_key)
            value = _normalize_value(raw_value)
        except ValueError as error:
            if strict:
                raise ValueError(
                    f"model_idle_timeout_seconds 非法：{error}") from error
            logger.warning(
                "忽略非法的 model_idle_timeout_seconds 条目 %r=%r: %s",
                raw_key, raw_value, error)
            continue
        parsed[key] = value
    return parsed


def format_model_idle_timeouts(mapping: dict[str, float]) -> str:
    """映射 → 规范化 JSON 文本（排序键，回显稳定）。"""
    return json.dumps(mapping, ensure_ascii=False, sort_keys=True)


def resolve_idle_timeout(overrides: dict[str, float], model: str | None,
                         effort: str | None, global_value: float) -> float:
    """按 `model|effort` → `model` → 全局值解析生效的空闲超时（秒）。

    真实调用路径传入的是路由后的规范名（`target.model`，已去 `@渠道`），但本函数
    亦容忍未归一的 `model@provider` 入参：剥掉 `@` 后的渠道部分再匹配配置，避免
    调用方漏归一导致匹配不到（防御，与 `model_resolver.resolve` 的剥离口径一致）。
    """
    if not overrides:
        return global_value
    normalized_model = (model or "").strip().lower()
    # 容忍未归一的 `model@provider`：按最后一个 `@` 剥离渠道，保留模型名。
    if "@" in normalized_model:
        normalized_model = normalized_model.rpartition("@")[0].strip()
    normalized_effort = effort.strip().lower() if isinstance(effort, str) else ""
    if normalized_model and normalized_effort:
        hit = overrides.get(f"{normalized_model}|{normalized_effort}")
        if hit is not None:
            return hit
    if normalized_model:
        hit = overrides.get(normalized_model)
        if hit is not None:
            return hit
    return global_value
