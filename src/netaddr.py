"""回环地址判定的唯一口径。

doctor / config / OTLP 导出 / `/metrics` 四处原本各写一份，判定范围不一致
（有的只认 `127.0.0.1`，有的用 `ipaddress`），于是同一份配置在不同入口得到
相反结论。统一放这里，语义固定为：

- 空 / 非法 → False（拿不到可信地址就不能当内网）；
- `localhost`（大小写不敏感）→ True；
- IP 字面量用 `ipaddress.ip_address(...).is_loopback`
  （`127.0.0.2`、`::1` 都算回环，不只 `127.0.0.1`）。
"""

from __future__ import annotations

import ipaddress


def is_loopback_host(host: str | None) -> bool:
    """主机名 / IP 字面量是否回环；IPv6 的方括号会先剥掉。"""
    name = (host or "").strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False