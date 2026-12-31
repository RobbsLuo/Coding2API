"""CodeBuddy 凭证类型与解析（独立模块，避免 client 与其他子模块循环导入）。"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from ..token_expiry import credential_expiry
from .events import UpstreamProtocolViolation

# 合法主机名（可带端口）：只允许字母数字、`-`、`.`、`:`。用 fullmatch，挡掉
# CRLF / 空白 / 路径 / `@` 等会被塞进 Host 头的畸形值。
_HOSTNAME_RE = re.compile(r"[A-Za-z0-9.\-]+(?::\d{1,5})?")


def validate_domain(domain: str) -> str:
    """校验上游下发的 `domain`（会直接进 `Host`/`X-Domain` 头）。

    OAuth / refresh 路径从上游响应里取 domain，**绕过了 `parse_credential`
    的校验**；一旦上游（或中间人）返回畸形 domain，每次请求都会发出被改写
    的 Host，改变上游路由与租户判定。统一在这里挡掉。
    """
    if domain and not _HOSTNAME_RE.fullmatch(domain):
        raise UpstreamProtocolViolation("credential domain is not a valid hostname")
    return domain


@dataclass(slots=True)
class CodeBuddyCredential:
    """归一化凭证。bearer-only 手动凭证只有 bearer_token 也是合法的。"""

    bearer_token: str = ""
    user_id: str = ""
    account_uid: str = ""
    domain: str = ""
    enterprise_id: str = ""
    department_full_name: str = ""
    refresh_token: str = ""
    expires_at: int = 0
    auth_source: str = "unknown"          # manual | oauth | unknown
    quota_probe_mode: str = "personal"    # personal | enterprise
    nickname: str = ""
    # 登录时 `auth/state` 携带的设备标识（`X-Device-Id`）：上游把会话 JWT 的
    # `device_id` claim 与它绑定；多账号各自独立，随凭据持久化。
    device_id: str = ""
    # 出站指纹清洗开关（三态）：None = 跟随全局 `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`；
    # True / False = 该凭证显式覆盖。清洗是逐号的行为差异（客户端指纹不同），
    # 所以粒度下沉到凭证，全局值只当默认。
    sanitize_markers: bool | None = None

    @property
    def is_oauth(self) -> bool:
        return self.auth_source == "oauth"

    def token_expires_at(self) -> int:
        """access token 到期 epoch（秒）：显式 expires_at 缺失时回落 JWT `exp`。

        实测 CodeBuddy 的 token 响应（OAuth 登录与刷新）都不带 `expires_at` /
        `created_at` / `expires_in`，只看 `expires_at` 会得到恒为 0 的未知值，
        预刷新永不触发——token 过期后被上游 401 硬禁用，而 revive 不自愈。
        """
        return credential_expiry(self.to_dict())

    def needs_refresh(self, skew_seconds: int, now: int | None = None) -> bool:
        """只有 OAuth 凭证参与刷新；bearer-only 手动凭证永不刷新（AGENTS.md）。

        到期时间取 `token_expires_at()`（含 JWT 回落），不能直接用 `expires_at`：
        后者对 CodeBuddy 恒为 0，会让预刷新永不触发。
        """
        if not self.is_oauth or not self.refresh_token:
            return False
        expires_at = self.token_expires_at()
        if expires_at <= 0:
            return False
        current = int(now if now is not None else time.time())
        return current + skew_seconds >= expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "bearer_token": self.bearer_token, "user_id": self.user_id,
            "account_uid": self.account_uid, "domain": self.domain,
            "enterprise_id": self.enterprise_id,
            "department_full_name": self.department_full_name,
            "refresh_token": self.refresh_token, "expires_at": self.expires_at,
            "auth_source": self.auth_source, "quota_probe_mode": self.quota_probe_mode,
            "nickname": self.nickname,
            "sanitize_markers": self.sanitize_markers,
            "device_id": self.device_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CodeBuddyCredential:
        source = raw.get("auth_source")
        # 三态只认真正的 bool：缺失 / null / 脏值（如字符串 "false"）一律按
        # 「跟随全局」处理，不能用 truthy 判断把字符串误读成显式开。
        sanitize = raw.get("sanitize_markers")
        return cls(
            bearer_token=str(raw.get("bearer_token") or raw.get("bearerToken") or ""),
            user_id=str(raw.get("user_id") or ""),
            account_uid=str(raw.get("account_uid") or ""),
            domain=str(raw.get("domain") or ""),
            enterprise_id=str(raw.get("enterprise_id") or ""),
            department_full_name=str(raw.get("department_full_name") or ""),
            refresh_token=str(raw.get("refresh_token") or ""),
            # 只存上游显式给出的 expires_at；JWT 派生值走 token_expires_at()，
            # 不落回 JSON——否则刷新换到新 token 后旧派生值会残留成「权威」到期。
            expires_at=int(raw.get("expires_at") or 0),
            auth_source=source if source in ("manual", "oauth") else "unknown",
            quota_probe_mode="enterprise"
            if raw.get("quota_probe_mode") == "enterprise" else "personal",
            nickname=str(raw.get("nickname") or ""),
            sanitize_markers=sanitize if isinstance(sanitize, bool) else None,
            device_id=str(raw.get("device_id") or ""),
        )


def parse_credential(raw: bytes | dict[str, Any], *,
                     auth_source: str = "manual") -> CodeBuddyCredential:
    """手动导入路径：接受 token / access_token / bearer_token 任一键名。

    auth_source 只能由可信创建入口显式写入：手动添加为 manual，OAuth 为 oauth。
    """
    if isinstance(raw, bytes):
        try:
            raw = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise UpstreamProtocolViolation("credential is not valid JSON") from error
    if not isinstance(raw, dict):
        raise UpstreamProtocolViolation("credential is not an object")

    token = raw.get("bearer_token") or raw.get("access_token") or raw.get("token")
    if not isinstance(token, str) or not token.strip():
        raise UpstreamProtocolViolation("credential missing bearer token")
    credential = CodeBuddyCredential.from_dict(raw)
    credential.bearer_token = token.strip()
    # domain 会直接进 `Host` / `X-Domain` 头：只接受合法主机名（字母数字、
    # `-`、`.`，可带端口），挡掉 CRLF / 空格 / 路径等畸形值——否则凭证一旦
    # 被写入畸形 domain，每次请求都会发出被改写的 Host（httpx 拒 CRLF，
    # 但任意域名仍会改变上游路由与租户判定）。
    validate_domain(credential.domain)
    # AGENTS.md 约束：来源只能由可信创建入口显式写入。
    # - 字段缺失 → 由入口决定（手动导入 = manual）
    # - 字段存在但非法 → 保持 unknown，绝不能默认成 manual
    if "auth_source" not in raw:
        credential.auth_source = auth_source
    return credential


