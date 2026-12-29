"""Kiro（AWS CodeWhisperer 血统）凭证：AWS SSO OIDC 设备码换出的 token 对。

字段口径按 AWS SSO OIDC `CreateToken` 的 camelCase 响应（`accessToken` /
`refreshToken` / `expiresIn`；落库统一成 snake_case，并保留刷新所需的
`client_id` / `client_secret` —— AWS 刷新必须带同一套注册客户端）：
`access_token` 短寿命、`refresh_token` 长寿命，`expires_at` 由上游
`expiresIn` 现算（**不猜 TTL**）。Kiro 额外带 `region`（`oidc.*.amazonaws.com`
与 `runtime.*.kiro.dev` 都按 region 分族）与 `profile_arn`（runtime 请求体 /
`x-amzn-kiro-profile-arn` 头都带它），都可能缺省。

`identity()` 只用于展示与登录合并键，**不落 token 原文**。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any

from ..base import UpstreamProtocolViolation
from ..credential_fields import sanitize_header_value, text_field

ACCESS_TOKEN_KEY = "access_token"
REFRESH_TOKEN_KEY = "refresh_token"
EXPIRES_AT_KEY = "expires_at"
REGION_KEY = "region"
ACCOUNT_KEY = "account"
PROFILE_ARN_KEY = "profile_arn"
CLIENT_ID_KEY = "client_id"
CLIENT_SECRET_KEY = "client_secret"

DEFAULT_REGION = "us-east-1"
REFRESH_SKEW_SECONDS = 300


@dataclass(slots=True)
class KiroCredential:
    """归一后的 Kiro 凭证。"""

    access_token: str
    refresh_token: str = ""
    expires_at: int = 0
    region: str = DEFAULT_REGION
    account: str = ""
    profile_arn: str = ""
    client_id: str = ""
    client_secret: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> KiroCredential:
        """落库 JSON → 凭证；缺 access token 返回空凭证（调用方据此报错）。"""
        if not isinstance(raw, dict):
            return cls(access_token="")
        expires = raw.get(EXPIRES_AT_KEY)
        expires_at = (expires if isinstance(expires, int) and not isinstance(expires, bool)
                      else 0)
        region = text_field(raw, REGION_KEY)
        return cls(
            access_token=text_field(raw, ACCESS_TOKEN_KEY, "accessToken"),
            refresh_token=text_field(raw, REFRESH_TOKEN_KEY, "refreshToken"),
            expires_at=expires_at,
            region=region or DEFAULT_REGION,
            account=text_field(raw, ACCOUNT_KEY, "email", "username"),
            profile_arn=text_field(raw, PROFILE_ARN_KEY, "profileArn"),
            client_id=text_field(raw, CLIENT_ID_KEY, "clientId"),
            client_secret=text_field(raw, CLIENT_SECRET_KEY, "clientSecret"),
        )

    @classmethod
    def from_import(cls, raw: Any) -> KiroCredential:
        """手工导入：`{"access_token": "…"}`（可选 refresh_token / region / profile_arn）。"""
        if not isinstance(raw, dict):
            raise UpstreamProtocolViolation(
                "credential is not an object: paste {\"access_token\": \"…\"} "
                "or finish the device-code login")
        credential = cls.from_dict(raw)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "missing access_token: paste the Kiro token "
                "({\"access_token\": \"…\"}) or finish the device-code login")
        return credential

    def to_dict(self) -> dict[str, Any]:
        """落库形态：只留非空字段（空串回写会让界面显示空行）。"""
        out: dict[str, Any] = {ACCESS_TOKEN_KEY: self.access_token,
                               REGION_KEY: self.region}
        if self.refresh_token:
            out[REFRESH_TOKEN_KEY] = self.refresh_token
        if self.expires_at:
            out[EXPIRES_AT_KEY] = self.expires_at
        if self.account:
            out[ACCOUNT_KEY] = self.account
        if self.profile_arn:
            out[PROFILE_ARN_KEY] = self.profile_arn
        if self.client_id:
            out[CLIENT_ID_KEY] = self.client_id
        if self.client_secret:
            out[CLIENT_SECRET_KEY] = self.client_secret
        return out

    def needs_refresh(self, skew_seconds: int = REFRESH_SKEW_SECONDS,
                      now: int | None = None) -> bool:
        """预刷新判定：有 refresh token 且 access token 到期 / 临近到期。"""
        if not self.refresh_token or not self.expires_at:
            return False
        current = int(time.time()) if now is None else now
        return self.expires_at - skew_seconds <= current

    def identity(self) -> str:
        """稳定身份：账号（邮箱）优先，缺省用 refresh / access token 哈希。"""
        if self.account:
            return self.account
        seed = self.refresh_token or self.access_token
        if not seed:
            return ""
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return f"kiro-{digest[:16]}"

    def sanitized(self) -> KiroCredential:
        """清掉会破坏 HTTP 头的裸控制字符。"""
        return KiroCredential(
            access_token=sanitize_header_value(self.access_token),
            refresh_token=sanitize_header_value(self.refresh_token),
            expires_at=self.expires_at,
            region=self.region,
            account=sanitize_header_value(self.account),
            profile_arn=sanitize_header_value(self.profile_arn),
            client_id=sanitize_header_value(self.client_id),
            client_secret=sanitize_header_value(self.client_secret),
        )


def credential_from_token(body: dict[str, Any], access_token: str,
                          old: KiroCredential | None = None) -> KiroCredential:
    """token 响应 → 凭证（登录与刷新共用的唯一字段映射）。

    兼容 AWS SSO OIDC `CreateToken`（camelCase）与刷新返回的 snake_case；
    `refreshToken` / `region` / `profile_arn` / 客户端注册件缺省回落 `old`。
    """
    raw_ttl = body.get("expiresIn", body.get("expires_in"))
    has_ttl = (isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool)
               and raw_ttl > 0)
    expires_at = int(time.time()) + raw_ttl if has_ttl else 0
    return KiroCredential(
        access_token=access_token,
        refresh_token=text_field(body, REFRESH_TOKEN_KEY, "refreshToken") or (
            old.refresh_token if old is not None else ""),
        expires_at=expires_at,
        region=(text_field(body, REGION_KEY) or (
            old.region if old is not None else DEFAULT_REGION)),
        account=text_field(body, ACCOUNT_KEY, "email", "username") or (
            old.account if old is not None else ""),
        profile_arn=text_field(body, PROFILE_ARN_KEY, "profileArn") or (
            old.profile_arn if old is not None else ""),
        client_id=text_field(body, CLIENT_ID_KEY, "clientId") or (
            old.client_id if old is not None else ""),
        client_secret=text_field(body, CLIENT_SECRET_KEY, "clientSecret") or (
            old.client_secret if old is not None else ""),
    )


__all__ = [
    "ACCESS_TOKEN_KEY",
    "ACCOUNT_KEY",
    "CLIENT_ID_KEY",
    "CLIENT_SECRET_KEY",
    "DEFAULT_REGION",
    "EXPIRES_AT_KEY",
    "KiroCredential",
    "PROFILE_ARN_KEY",
    "REFRESH_SKEW_SECONDS",
    "REFRESH_TOKEN_KEY",
    "REGION_KEY",
    "credential_from_token",
]
