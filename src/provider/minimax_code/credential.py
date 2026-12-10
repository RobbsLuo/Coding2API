"""MiniMax Code 凭证：设备码换出的 access / refresh token 对 + 账号身份。

与其它 OAuth 渠道的差异（决定本包这样切）：

* **token 形态是标准 OAuth 授权码/设备码对**：`access_token` 寿命短（实测
  `expires_in` 约 1~2h，以响应为准，**不猜 TTL**），`refresh_token` 长寿命。
  官方 SDK 的刷新是 `grant_type=refresh_token`，且**可能轮转 refresh_token**
  （`oauth-client.ts` 里 `refresh_token ?? previousRefreshToken`），所以落库
  必须写回新值，否则下次刷新拿废票。
* **`region`**：国内站 `cn`（`agent.minimax.cn` / `account.minimax.cn`）与
  国际站 `en`（`agent.minimax.io` / `account.minimax.io`）是两套账号体系，
  端点不同。默认 `cn`；登录接口按 region 选主机。
* **`account_id`**：官方桌面端叫 `realUserID`，从 `/v1/api/user/info` 取。
  额度接口（`coding_plan/remains`）要它拼 query 与 `X-Group-Id`，所以它不只是
  展示字段。拿不到时为空串，额度探测降级为「未知」，不影响聊天。
* **`account`**：邮箱/用户名，仅用于展示与登录合并键（`login_identity`）。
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
#: 签发时刻：token 响应只给相对 `expires_in`，这里用 `expires_at - expires_in`
#: 反推落库，供 `token_expiry.credential_token_times` 算出真实寿命（≈ 12h）。
#: 否则该渠道寿命永远未知，`token_expiring`（默认 24h 窗）会每轮必报且不恢复。
ISSUED_AT_KEY = "issued_at"
ACCOUNT_KEY = "account"
ACCOUNT_ID_KEY = "account_id"
#: 签到网关要的 `realUserID`（数字），与矩阵族的短 `account_id` 不是同一个值。
REAL_USER_ID_KEY = "real_user_id"
REGION_KEY = "region"

#: 预刷新提前量：官方桌面端 `refreshLeadMs = 10 * 60 * 1000`，同口径。
REFRESH_SKEW_SECONDS = 600

#: 支持的 region；配置写错在解析期就报错（不静默回落，避免把国内账号的
#: token 发到国际站主机）。
REGIONS: tuple[str, ...] = ("cn", "en")
DEFAULT_REGION = "cn"


@dataclass(slots=True)
class MiniMaxCodeCredential:
    """归一后的 MiniMax Code 凭证。"""

    access_token: str
    refresh_token: str = ""
    expires_at: int = 0
    #: 签发时刻（秒）：`expires_at - expires_in` 反推，供到期告警算寿命。
    issued_at: int = 0
    account: str = ""
    account_id: str = ""
    #: 签到网关要求的数字 `realUserID`；矩阵族（额度/会员）用短 `account_id`。
    real_user_id: str = ""
    region: str = DEFAULT_REGION

    @classmethod
    def from_dict(cls, raw: Any) -> MiniMaxCodeCredential:
        """落库 JSON → 凭证；缺 access token 返回空凭证（调用方据此报错）。"""
        if not isinstance(raw, dict):
            return cls(access_token="")
        expires = raw.get(EXPIRES_AT_KEY)
        expires_at = (expires if isinstance(expires, int) and not isinstance(expires, bool)
                      else 0)
        issued = raw.get(ISSUED_AT_KEY)
        issued_at = (issued if isinstance(issued, int) and not isinstance(issued, bool)
                     else 0)
        region = text_field(raw, REGION_KEY).lower()
        return cls(
            access_token=text_field(raw, ACCESS_TOKEN_KEY, "token", "bearer_token"),
            refresh_token=text_field(raw, REFRESH_TOKEN_KEY),
            expires_at=expires_at,
            issued_at=issued_at,
            account=text_field(raw, ACCOUNT_KEY, "email", "username", "nickname"),
            account_id=text_field(raw, ACCOUNT_ID_KEY, "userId"),
            real_user_id=text_field(raw, REAL_USER_ID_KEY),
            region=region if region in REGIONS else DEFAULT_REGION,
        )

    @classmethod
    def from_import(cls, raw: Any) -> MiniMaxCodeCredential:
        """手工导入入口：形态非法（不是对象 / 没有 token）直接拒绝。

        手工导入只支持贴 token（没有 refresh token 时不可自愈）；设备码登录
        是本渠道的推荐路径，会同时拿到 refresh token。
        """
        if not isinstance(raw, dict):
            raise UpstreamProtocolViolation(
                "credential is not an object: paste {\"access_token\": \"…\"} "
                "or finish the device-code login")
        credential = cls.from_dict(raw)
        if not credential.access_token:
            raise UpstreamProtocolViolation(
                "missing access_token: paste the MiniMax Code token "
                "({\"access_token\": \"…\"}) or finish the device-code login")
        return credential

    def to_dict(self) -> dict[str, Any]:
        """落库形态：只留非空字段（空串回写会让界面显示空行）。"""
        out: dict[str, Any] = {
            ACCESS_TOKEN_KEY: self.access_token,
            REGION_KEY: self.region,
        }
        if self.refresh_token:
            out[REFRESH_TOKEN_KEY] = self.refresh_token
        if self.expires_at:
            out[EXPIRES_AT_KEY] = self.expires_at
        if self.issued_at:
            out[ISSUED_AT_KEY] = self.issued_at
        if self.account:
            out[ACCOUNT_KEY] = self.account
        if self.account_id:
            out[ACCOUNT_ID_KEY] = self.account_id
        if self.real_user_id:
            out[REAL_USER_ID_KEY] = self.real_user_id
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
        """稳定身份：账号 id 优先，其次邮箱，缺省用 token 的哈希。

        **不落 token 原文**：这个值会进运行缓存键与登录合并键。
        """
        if self.account_id:
            return f"mm-{self.account_id}"
        if self.account:
            return f"mm-{self.account}"
        seed = self.refresh_token or self.access_token
        if not seed:
            return ""
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return f"mm-{digest[:16]}"

    def sanitized(self) -> MiniMaxCodeCredential:
        """清掉会破坏 HTTP 头的裸控制字符。"""
        return MiniMaxCodeCredential(
            access_token=sanitize_header_value(self.access_token),
            refresh_token=sanitize_header_value(self.refresh_token),
            expires_at=self.expires_at,
            issued_at=self.issued_at,
            account=sanitize_header_value(self.account),
            account_id=sanitize_header_value(self.account_id),
            real_user_id=sanitize_header_value(self.real_user_id),
            region=self.region,
        )


def credential_from_token(body: dict[str, Any], access_token: str,
                          old: MiniMaxCodeCredential | None = None) -> MiniMaxCodeCredential:
    """token 响应 → 凭证（登录与刷新共用的唯一字段映射）。

    `expires_in` 现算 `expires_at`（不猜 TTL），并反推 `issued_at`；`refresh_token`
    / `account_id` / `region` 缺省时回落 `old`（刷新要沿用旧值），登录传 `None`
    即不继承。
    """
    import time

    expires_in = body.get("expires_in")
    has_ttl = (isinstance(expires_in, int) and not isinstance(expires_in, bool)
               and expires_in > 0)
    issued_at = int(time.time()) if has_ttl else 0
    expires_at = issued_at + expires_in if has_ttl else 0
    region = text_field(body, REGION_KEY).lower()
    return MiniMaxCodeCredential(
        access_token=access_token,
        refresh_token=text_field(body, REFRESH_TOKEN_KEY) or (
            old.refresh_token if old is not None else ""),
        expires_at=expires_at,
        # 签发时刻 = 到期 - 相对寿命；上游没给 expires_in 时留 0（寿命未知）。
        issued_at=issued_at,
        account=text_field(body, ACCOUNT_KEY, "email", "username") or (
            old.account if old is not None else ""),
        account_id=text_field(body, ACCOUNT_ID_KEY, "userId") or (
            old.account_id if old is not None else ""),
        real_user_id=text_field(body, REAL_USER_ID_KEY) or (
            old.real_user_id if old is not None else ""),
        region=(region if region in REGIONS else (
            old.region if old is not None else DEFAULT_REGION)),
    )


__all__ = [
    "ACCESS_TOKEN_KEY",
    "ACCOUNT_ID_KEY",
    "ACCOUNT_KEY",
    "DEFAULT_REGION",
    "EXPIRES_AT_KEY",
    "ISSUED_AT_KEY",
    "MiniMaxCodeCredential",
    "REGIONS",
    "REFRESH_SKEW_SECONDS",
    "REAL_USER_ID_KEY",
    "REFRESH_TOKEN_KEY",
    "REGION_KEY",
    "credential_from_token",
]
