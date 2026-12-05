"""登录限流：回环豁免只针对本机直连，带 XFF 时必须正常计数。

docker-compose 端口绑 127.0.0.1、TRUST_PROXY 默认 false 时，经 nginx/frp/
Caddy 回源的 peer 恒为 127.0.0.1；若无条件豁免回环，IP 窗口完全失效，
只剩用户名窗口（5/60s），攻击者可跨用户名撞库。
"""

from __future__ import annotations

import pytest

from src.auth.throttle import LoginThrottle, ThrottledError, ThrottleLimits


def test_loopback_without_forwarded_stays_exempt():
    """本机直连（无 XFF）：回环桶即使超过 IP 上限也不限流。"""
    throttle = LoginThrottle(ThrottleLimits(max_per_ip=1, max_per_user=100))
    for _ in range(5):
        throttle.record_failure(ip="127.0.0.1", username="x")
    # 先确认计数确实超限：豁免来自回环判定，而不是窗口根本没记上
    assert len(throttle._events[("i", "127.0.0.1")]) == 5
    assert len(throttle._events[("u", "x")]) == 5
    assert throttle._ip_blocked("127.0.0.1") is False
    assert throttle.check_transport_windows(ip="127.0.0.1") is None
    # 另一个用户名窗口干净：check 不应被 x 的 IP 失败牵连
    assert throttle.check(ip="127.0.0.1", username="other") is None


def test_loopback_with_forwarded_counts_and_blocks():
    """带 XFF：说明前面有反代，回环 peer 代表不了来源，IP 窗口必须生效。"""
    throttle = LoginThrottle(ThrottleLimits(max_per_ip=2, max_per_user=100))
    for _ in range(2):
        throttle.record_failure(ip="127.0.0.1", username="a")
    with pytest.raises(ThrottledError):
        throttle.check_transport_windows(ip="127.0.0.1", forwarded=True)
    with pytest.raises(ThrottledError):
        throttle.check(ip="127.0.0.1", username="b", forwarded=True)
    # 未超限时放行（forwarded 只影响回环豁免，不额外收紧）
    fresh = LoginThrottle(ThrottleLimits(max_per_ip=2, max_per_user=100))
    fresh.record_failure(ip="::1", username="a")
    fresh.check_transport_windows(ip="::1", forwarded=True)
    fresh.check(ip="::1", username="b", forwarded=True)


def test_non_loopback_unaffected_by_forwarded_flag():
    """非回环地址：两个入口、有无 forwarded 的口径完全一致。"""
    for forwarded in (False, True):
        throttle = LoginThrottle(ThrottleLimits(max_per_ip=1, max_per_user=100))
        throttle.record_failure(ip="9.9.9.9", username="a")
        with pytest.raises(ThrottledError):
            throttle.check_transport_windows(ip="9.9.9.9", forwarded=forwarded)
        with pytest.raises(ThrottledError):
            throttle.check(ip="9.9.9.9", username="b", forwarded=forwarded)


def test_at_limit_uses_same_loopback_exemption():
    """淘汰候选判定与拒绝判定同口径：回环带 forwarded 才算已限流。"""
    throttle = LoginThrottle(ThrottleLimits(max_per_ip=1, max_per_user=100))
    throttle.record_failure(ip="127.0.0.1", username="a")
    # 默认（本机直连）不算已限流
    assert throttle._at_limit(("i", "127.0.0.1")) is False
    assert throttle._at_limit(("i", "127.0.0.1"), forwarded=True) is True
    # 全局键与用户名键不受影响
    throttle.record_failure(ip="127.0.0.1", username="b")
    assert throttle._at_limit(("g", "")) is False
    assert throttle._at_limit(("u", "nobody")) is False


# ------------------------------------------- 跨 IP 的用户名窗口（max_per_username_global）


def test_cross_ip_username_window_blocks_target_only():
    """多 IP 打同一用户名累计达阈值 → 任一 IP 再用该用户名都被拒。

    `max_per_user` 只看单 IP，攻击者每 IP 只打 4 次就永远碰不到它；跨 IP
    窗口是这条绕过路径的唯一防线。
    """
    throttle = LoginThrottle(
        ThrottleLimits(max_per_ip=100, max_per_user=100, max_per_username_global=6))
    ips = [f"9.9.9.{i}" for i in range(1, 4)]
    for index in range(6):
        throttle.record_failure(ip=ips[index % 3], username="root")
    # 3 个 IP 各失败 2 次：任何单 IP 桶都远未到 max_per_ip
    assert all(len(throttle._events[("i", ip)]) == 2 for ip in ips)
    # 换第 4 个干净 IP 用同一用户名 → 仍被拒（跨 IP 维度命中）
    with pytest.raises(ThrottledError):
        throttle.check(ip="8.8.8.8", username="root")
    # 其他用户名不受牵连（同 IP / 新 IP 均放行）
    throttle.check(ip="8.8.8.8", username="other")
    throttle.check(ip="9.9.9.1", username="other")


def test_cross_ip_username_window_not_checked_before_hash():
    """跨 IP 窗口不在哈希前拒绝：否则攻击者 20 次失败就能把账号锁死（DoS）。"""
    throttle = LoginThrottle(
        ThrottleLimits(max_per_ip=100, max_per_user=100, max_per_username_global=2))
    for ip in ("9.9.9.1", "9.9.9.2"):
        throttle.record_failure(ip=ip, username="root")
    throttle.check_transport_windows(ip="8.8.8.8")   # 不抛：密码正确仍能登录
    with pytest.raises(ThrottledError):
        throttle.check(ip="8.8.8.8", username="root")


def test_cross_ip_username_window_uses_longer_window():
    """跨 IP 窗口是 10 分钟：120s 前的失败仍锁，超过 600s 才解锁。"""
    import time as _time

    throttle = LoginThrottle(
        ThrottleLimits(max_per_ip=100, max_per_user=100, max_per_username_global=2))
    now = _time.monotonic()
    # 120s 前的失败：60s 的 IP/用户名窗口早该清掉，跨 IP 窗口（600s）仍生效
    throttle._events[("U", "root")].extend([now - 120, now - 119])
    with pytest.raises(ThrottledError):
        throttle.check(ip="8.8.8.8", username="root")
    assert len(throttle._events[("U", "root")]) == 2   # 未被 60s 的 prune 清掉
    # 超过 600s → prune 清空，用户名解锁
    throttle._events[("U", "root")].clear()
    throttle._events[("U", "root")].extend([now - 601, now - 600])
    throttle.check(ip="8.8.8.8", username="root")
    assert not throttle._events[("U", "root")]


def test_cross_ip_username_window_case_and_space_normalized():
    """大小写 / 首尾空格归一化后同一桶，不能靠变形绕过。"""
    throttle = LoginThrottle(
        ThrottleLimits(max_per_ip=100, max_per_user=100, max_per_username_global=3))
    for name in ("Root", " root ", "ROOT"):
        throttle.record_failure(ip="9.9.9.1", username=name)
    assert list(throttle._events[("U", "root")]) != []
    with pytest.raises(ThrottledError):
        throttle.check(ip="8.8.8.8", username="roOt")
    # 同一 IP 的 per_user 窗口也归一化（避免变形绕过 5/60s）
    assert len(throttle._events[("u", "root")]) == 3


def test_cross_ip_username_window_cleared_on_success():
    """成功登录清空跨 IP 计数（含锁定状态），不误伤其他用户。"""
    throttle = LoginThrottle(
        ThrottleLimits(max_per_ip=100, max_per_user=100, max_per_username_global=2))
    throttle.record_failure(ip="9.9.9.1", username="root")
    throttle.record_failure(ip="9.9.9.2", username="root")
    throttle.record_failure(ip="9.9.9.2", username="other")
    with pytest.raises(ThrottledError):
        throttle.check(ip="8.8.8.8", username="root")
    throttle.record_success(username=" ROOT ")
    throttle.check(ip="8.8.8.8", username="root")     # 解锁
    assert ("U", "root") not in throttle._events
    assert len(throttle._events[("U", "other")]) == 1  # 他人计数不动


def test_at_limit_recognizes_cross_ip_key():
    """淘汰候选判定认得跨 IP 键：已锁的用户名不能最先被淘汰。"""
    throttle = LoginThrottle(
        ThrottleLimits(max_per_ip=100, max_per_user=100, max_per_username_global=2))
    throttle._events[("U", "target")].extend([1.0, 2.0])
    assert throttle._at_limit(("U", "target")) is True
    assert throttle._at_limit(("U", "")) is False
    assert throttle._at_limit(("U", "fresh")) is False
