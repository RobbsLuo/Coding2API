"""小浣熊领取验证码侧车（可选组件，不随主镜像构建）。"""

from .browser import CaptchaUnavailable, SolverError, solve_claim_captcha

__all__ = ["CaptchaUnavailable", "SolverError", "solve_claim_captcha"]
