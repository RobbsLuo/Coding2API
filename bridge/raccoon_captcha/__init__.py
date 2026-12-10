"""小浣熊领取验证码侧车（可选组件，不随主镜像构建）。"""

from .browser import (
    CaptchaUnavailable,
    ClaimRejected,
    LoginRejected,
    SolverError,
    claim_daily_points,
)

__all__ = [
    "CaptchaUnavailable",
    "ClaimRejected",
    "LoginRejected",
    "SolverError",
    "claim_daily_points",
]
