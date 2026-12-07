"""Gemini CLI 免费档（cloudcode-pa）的**契约层**：只有 `events.py`，无 `client.py`。

渠道本身按 PROPOSAL §8.4 缓接（风控按账号 + IP）；本包只把报文形状与错误
分类钉成 fixture 契约，等真号抓包或评估结论变化时再补 client / 登录轨。
"""
