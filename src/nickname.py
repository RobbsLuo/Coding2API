"""凭证备注名称（nickname）：校验与规范化纯函数。

添加凭证（单条 / 批量导入）与后续修改共用同一份校验口径，避免两处漂移：
- 必须是字符串；去首尾空白后允许为空串（= 清空备注名称）；
- 拒绝换行 / NUL 等控制字符（展示在列表与告警文案里，且防止脏数据）；
- 长度上限 64 字符（中文备注名 20 字左右足够，纯防脏数据与界面撑爆）。
"""

from __future__ import annotations

import re

# 备注名称长度上限（与前端 CredentialNicknameDialog 的 MAX_NICKNAME_LENGTH 对齐）。
MAX_NICKNAME_LENGTH = 64

# 与凭证字段清洗同口径：拒绝 CR / LF / NUL / TAB / DEL 等裸控制字符。
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def normalize_nickname(raw: object) -> str:
    """API 输入 → 落库备注名称；非法（非字符串 / 含控制字符 / 超长）抛 ValueError。"""
    if not isinstance(raw, str):
        raise ValueError("nickname must be a string")
    nickname = raw.strip()
    if _CONTROL_CHARS.search(nickname):
        raise ValueError("nickname must not contain control characters")
    if len(nickname) > MAX_NICKNAME_LENGTH:
        raise ValueError(f"nickname too long (max {MAX_NICKNAME_LENGTH} characters)")
    return nickname
