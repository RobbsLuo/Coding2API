"""Qwen Code 凭证：设备码换出的 access / refresh token 对。

与其它 OAuth 渠道的差异：

* **只有 token 对**：没有 cookie、没有设备指纹。`access_token` 约 1 小时，
  `refresh_token` 长寿命，`expires_at` 由上游 `expires_in` 现算（不猜 TTL）；
* **带 `resource_url`**：上游会下发本账号的网关地址（也可能给
  `portal.qwen.ai` 这类别名），聊天请求必须打到它上面；缺失时回落默认主机
  `api.qwen.ai/compatible-mode/v1`；
* 刷新是标准 OAuth `grant_type=refresh_token`，`refresh_token` 一次性轮转，
  落库必须写回新值（见 `client.refresh`）。

`needs_refresh` 只看 `expires_at`：没有 refresh token 的老凭证判 DEAD 后只能
重新登录。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from ..base import UpstreamProtocolViolation
from ..credential_fields import sanitize_header_value, text_field

ACCESS_TOKEN_KEY = "access_token"
REFRESH_TOKEN_KEY = "refresh_token"
EXPIRES_AT_KEY = "expires_at"
RESOURCE_URL_KEY = "resource_url"
ACCOUNT_KEY = "account"

#: 预刷新提前量：access token 约 1 小时，提前 5 分钟换
REFRESH_SKEW_SECONDS = 300


@dataclass(slots=True)
class QwenCredential:
    """归一后的 Qwen Code 凭证。"""

    access_token: str
    refresh_token: str = ""
    expires_at: int = 0
    resource_url: str = ""
    account: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> QwenCredential:
        """落库 JSON → 凭证；缺 access token 返回空凭证（调用方据此报错）。"""
        if not isinstance(raw, dict):
            return cls(access_token="")
        expires = raw.get(EXPIRES_AT_KEY)
        expires_at = (expires if isinstance(expires, int) and not isinstance(expires, bool)
                      else 0)
        return cls(
            access_token=text_field(raw, ACCESS_TOKEN_KEY, "token", "bearer_token"),
            refresh_token=text_field(raw, REFRESH_TOKEN_KEY),
            expires_at=expires_at,
            resource_url=text_field(raw, RESOURCE_URL_KEY).rstrip("/"),
            account=text_field(raw, ACCOUNT_KEY, "email", "username"),
        )

    @classmethod
    def from_import(cls, raw: Any) -> QwenCredential:
        """导入入口：形态非法（不是对象 / 没有 token）直接拒绝，不落空凭证。"""
        if not isinstance(raw, dict):
            raise UpstreamProtocolViolation(
                "credential is not an object: paste {\"access_token\": \"…\"} "
                "or finish the device-code login")
        credential = cls.from_dict(raw)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "missing access_token: paste the Qwen Code token "
                "({\"access_token\": \"…\"}) or finish the device-code login")
        return credential

    def to_dict(self) -> dict[str, Any]:
        """落库形态：只留非空字段（空串回写会让界面显示空行）。"""
        out: dict[str, Any] = {ACCESS_TOKEN_KEY: self.access_token}
        if self.refresh_token:
            out[REFRESH_TOKEN_KEY] = self.refresh_token
        if self.expires_at:
            out[EXPIRES_AT_KEY] = self.expires_at
        if self.resource_url:
            out[RESOURCE_URL_KEY] = self.resource_url
        if self.account:
            out[ACCOUNT_KEY] = self.account
        return out

    def needs_refresh(self, skew_seconds: int = REFRESH_SKEW_SECONDS,
                      now: int | None = None) -> bool:
        """预刷新判定：有 refresh token 且 access token 到期/临近到期。"""
        if not self.refresh_token or not self.expires_at:
            return False
        import time

        current = int(time.time()) if now is None else now
        return self.expires_at - skew_seconds <= current

    def identity(self) -> str:
        """稳定身份：账号（邮箱）优先，缺省用 refresh/access token 的哈希。

        **不落 token 原文**：这个值会进运行缓存键与登录合并键。
        """
        if self.account:
            return self.account
        seed = self.refresh_token or self.access_token
        if not seed:
            return ""
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return f"qw-{digest[:16]}"

    def sanitized(self) -> QwenCredential:
        """清掉会破坏 HTTP 头的裸控制字符。"""
        return QwenCredential(
            access_token=sanitize_header_value(self.access_token),
            refresh_token=sanitize_header_value(self.refresh_token),
            expires_at=self.expires_at,
            resource_url=sanitize_header_value(self.resource_url),
            account=sanitize_header_value(self.account),
        )


def credential_from_token(body: dict[str, Any], access_token: str,
                          old: QwenCredential | None = None) -> QwenCredential:
    """token 响应 → 凭证（登录与刷新共用的唯一字段映射）。

    `expires_in` 现算 `expires_at`（不猜 TTL）；`refresh_token` / `resource_url`
    缺省时回落 `old`（刷新要沿用旧值），登录传 `None` 即不继承。
    """
    import time

    expires_in = body.get("expires_in")
    expires_at = (int(time.time()) + expires_in
                  if isinstance(expires_in, int) and not isinstance(expires_in, bool)
                  and expires_in > 0 else 0)
    return QwenCredential(
        access_token=access_token,
        refresh_token=text_field(body, REFRESH_TOKEN_KEY) or (
            old.refresh_token if old is not None else ""),
        expires_at=expires_at,
        resource_url=text_field(body, RESOURCE_URL_KEY).rstrip("/") or (
            old.resource_url if old is not None else ""),
        account=(old.account if old is not None
                 else text_field(body, ACCOUNT_KEY, "email", "username")),
    )
