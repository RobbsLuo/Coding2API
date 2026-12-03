"""GitHub Copilot 凭证：一张长期 GitHub token + 一张约 30 分钟的短期 Copilot token。

为什么是两层（PROPOSAL §8.3）：

* 用户只持有 **GitHub token**（`gho_…` / `ghu_…`，OAuth 设备码换出来的），
  它不会因为上游轮换而失效，是唯一需要落库的长期凭据；
* 真正发给 `api.githubcopilot.com` 的是 `GET /copilot_internal/v2/token`
  换回来的**短期 token**（实测约 30 分钟）。它必须由 `client.exchange`
  现换，过期就重换——不落库、不猜 TTL。

`needs_refresh` 因此只看 `copilot_token` 是否临近过期（提前
`REFRESH_SKEW_SECONDS` 换），有 GitHub token 就能自愈；没有 GitHub token
（手工只贴了短期票）的凭证判 DEAD 后只能重新登录。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from ..base import UpstreamProtocolViolation
from ..credential_fields import sanitize_header_value, text_field

#: 落库字段（导出 / 导入的权威形状）
GITHUB_TOKEN_KEY = "github_token"
COPILOT_TOKEN_KEY = "copilot_token"
EXPIRES_AT_KEY = "expires_at"
USERNAME_KEY = "username"

#: 预刷新提前量：token 寿命约 30 分钟，提前 5 分钟换，避免请求临界失败
REFRESH_SKEW_SECONDS = 300

#: 短期 token 换不出来时退回「直接用 GitHub token」的有效期。
#:
#: GitHub 已对部分账号/客户端在 `copilot_internal/v2/token` 上回 403
#: （文案是防爬提示），但 `api.githubcopilot.com` 的 `/models` 与
#: `/chat/completions` 仍接受同一张 GitHub OAuth token 作 Bearer。此时没有
#: 30 分钟的短期票，GitHub token 本身也不会这么快失效，故给一个偏长的
#: 有效窗口，让预刷新按常规节奏重试换票（换成功了就自动切回短期票）。
FALLBACK_TOKEN_TTL_SECONDS = 1800


@dataclass(slots=True)
class CopilotCredential:
    """归一后的 Copilot 凭证。"""

    #: 空串 = 手工只贴了短期票（换不出新票，过期只能重新登录）
    github_token: str = ""
    copilot_token: str = ""
    expires_at: int = 0
    username: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> CopilotCredential:
        """落库 JSON → 凭证；缺 GitHub token 返回空凭证（调用方据此报错）。"""
        if not isinstance(raw, dict):
            return cls(github_token="")
        expires = raw.get(EXPIRES_AT_KEY)
        # 布尔是 int 的子类，必须显式排除，否则 `true` 会被当成 epoch 1
        expires_at = (expires if isinstance(expires, int) and not isinstance(expires, bool)
                      else 0)
        return cls(
            github_token=text_field(raw, GITHUB_TOKEN_KEY, "token", "access_token"),
            copilot_token=text_field(raw, COPILOT_TOKEN_KEY, "bearer_token"),
            expires_at=expires_at,
            username=text_field(raw, USERNAME_KEY, "login"),
        )

    @classmethod
    def from_import(cls, raw: Any) -> CopilotCredential:
        """导入入口：形态非法（不是对象 / 没有 token）直接拒绝，不落空凭证。"""
        if not isinstance(raw, dict):
            raise UpstreamProtocolViolation(
                "credential is not an object: paste {\"github_token\": \"gho_…\"}")
        credential = cls.from_dict(raw)
        if not credential.github_token:
            raise UpstreamProtocolViolation(
                "missing github_token: paste the GitHub OAuth token "
                "({\"github_token\": \"gho_…\"}) or finish the device-code login")
        return credential

    def to_dict(self) -> dict[str, Any]:
        """落库形态：只留非空字段（空串回写会让界面显示一个空 token 行）。"""
        out: dict[str, Any] = {GITHUB_TOKEN_KEY: self.github_token}
        if self.copilot_token:
            out[COPILOT_TOKEN_KEY] = self.copilot_token
        if self.expires_at:
            out[EXPIRES_AT_KEY] = self.expires_at
        if self.username:
            out[USERNAME_KEY] = self.username
        return out

    def expired(self, skew_seconds: int = REFRESH_SKEW_SECONDS,
                now: int | None = None) -> bool:
        """短期 token 是否已过期 / 临近过期（没有 token 视为过期）。"""
        if not self.copilot_token or not self.expires_at:
            return True
        import time

        current = int(time.time()) if now is None else now
        return self.expires_at - skew_seconds <= current

    def needs_refresh(self, skew_seconds: int = REFRESH_SKEW_SECONDS,
                      now: int | None = None) -> bool:
        """预刷新任务判定：有 GitHub token 且短期票该换了。"""
        return bool(self.github_token) and self.expired(skew_seconds, now)

    def identity(self) -> str:
        """稳定身份：GitHub 用户名优先，缺省用 GitHub token 的哈希前 16 位。

        **不落 token 原文**：这个值会进运行缓存键与登录合并键。用户名在
        手工导入时常常没有（用户只贴 token），此时退回哈希，保证「同一张
        token 重复登录」仍就地合并。
        """
        if self.username:
            return self.username
        if not self.github_token:
            return ""
        digest = hashlib.sha256(self.github_token.encode("utf-8")).hexdigest()
        return f"gh-{digest[:16]}"

    def sanitized(self) -> CopilotCredential:
        """清掉会破坏 HTTP 头的裸控制字符（换回来的 token 也可能带脏字节）。"""
        return CopilotCredential(
            github_token=sanitize_header_value(self.github_token),
            copilot_token=sanitize_header_value(self.copilot_token),
            expires_at=self.expires_at,
            username=sanitize_header_value(self.username),
        )
