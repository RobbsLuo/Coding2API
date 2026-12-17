"""凭证仓储：token 到期时间解析（JWT/显式）与持久化。"""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.provider.codebuddy.client import CodeBuddyCredential
from tests.helpers.chat import b64url as _b64
from tests.helpers.chat import jwt_token as _jwt
from tests.helpers.constants import SECRET


def jwt_expiry_of(token: str) -> int:
    from src.provider.token_expiry import jwt_expiry

    return jwt_expiry(token)

def test_jwt_expiry_decodes_exp():
    """JWT payload 的 exp 是可用的到期来源；非 JWT / 坏结构一律 0。"""
    from src.provider.token_expiry import jwt_expiry

    assert jwt_expiry(_jwt(1794389367)) == 1794389367
    # 毫秒时间戳归一
    assert jwt_expiry(_jwt(1794389367000)) == 1794389367
    # 非 JWT、段数不足、payload 非 base64、payload 非对象、exp 非法
    assert jwt_expiry("not-a-jwt") == 0
    assert jwt_expiry("a.b") == 0
    assert jwt_expiry("h.!!!.s") == 0
    # payload 是合法 base64 但不是 JSON 对象（数组）→ 0
    assert jwt_expiry(f"h.{_b64([1, 2])}.s") == 0
    assert jwt_expiry(_jwt(0)) == 0
    assert jwt_expiry(_jwt(True)) == 0
    assert jwt_expiry(_jwt("soon")) == 0      # type: ignore[arg-type]
    assert jwt_expiry(12345) == 0             # type: ignore[arg-type]
    # 缺 payload 段（"a..c"）也要挡住，不能把空串当 JSON 解
    assert jwt_expiry("a..c") == 0

def test_jwt_times_decodes_iat_and_exp():
    """`(iat, exp)` 一起取：进度条要 iat 当满量程，缺它就只能退化（见 display）。"""
    from src.provider.token_expiry import jwt_times

    token = _jwt(1794389367, iat=1793189367)
    assert jwt_times(token) == (1793189367, 1794389367)
    # iat 缺失 / 非法 → 0（而 exp 照常给），两者互不拖累
    assert jwt_times(_jwt(1794389367)) == (0, 1794389367)
    assert jwt_times(_jwt(1794389367, iat=0)) == (0, 1794389367)
    assert jwt_times(_jwt(1794389367, iat=True)) == (0, 1794389367)
    assert jwt_times(_jwt(1794389367, iat="x")) == (0, 1794389367)  # type: ignore[arg-type]
    # 毫秒时间戳归一（两个 claim 各自归一）
    assert jwt_times(_jwt(1794389367000, iat=1793189367000)) == (1793189367, 1794389367)
    # 非 JWT / 坏结构 → (0, 0)
    assert jwt_times("not-a-jwt") == (0, 0)
    assert jwt_times("a..c") == (0, 0)
    assert jwt_times(f"h.{_b64([1, 2])}.s") == (0, 0)
    assert jwt_times(12345) == (0, 0)         # type: ignore[arg-type]

def test_credential_expiry_prefers_explicit_then_jwt():
    """显式 expires_at 优先；缺失才回落 JWT exp；两者都没有 → 0（未知）。"""
    from src.provider.token_expiry import credential_expiry

    token = _jwt(1794389367)
    assert credential_expiry({"expires_at": 100}) == 100
    assert credential_expiry({"expiresAt": 200}) == 200
    # `expiration`：华为云系（CodeArts STS 临时凭证）的字段名。漏掉它时该渠道
    # `token_expires_at` 恒为 0 → 管理台无到期预览、到期预警对它完全失效。
    assert credential_expiry({"expiration": 300}) == 300
    assert credential_expiry({"expiration": 1794389367000}) == 1794389367   # 毫秒
    assert credential_expiry({"expires_at": 100, "expiration": 300}) == 100  # 前者优先
    assert credential_expiry({"expiration": "soon"}) == 0                   # 非数字
    # 显式值为 0 / 非数字 → 视作缺失，回落 JWT
    assert credential_expiry({"expires_at": 0, "bearer_token": token}) == 1794389367
    assert credential_expiry({"expires_at": True, "accessToken": token}) == 1794389367
    assert credential_expiry({"access_token": token}) == 1794389367
    assert credential_expiry({"token": token}) == 1794389367
    # 无任何 token / 键值类型不对 → 0，绝不猜本地 TTL
    assert credential_expiry({}) == 0
    assert credential_expiry({"bearer_token": None}) == 0
    assert credential_expiry({"bearer_token": "plain-token"}) == 0
    assert credential_expiry([]) == 0         # type: ignore[arg-type]

def test_credential_token_times_borrows_iat_from_co_issued_refresh_token():
    """access token 不是 JWT 时，借**同时签发**的 refresh_token JWT 的 `iat`。

    CodeArts 的 access token 是 STS AK/SK（取不到 iat），但签发它的那次响应同时
    轮转出一张 refresh_token JWT，`iat` 就是临时凭证的签发时刻（实测
    `iat + 7200 == expiration`）。只借 iat：它自己的 `exp` 是「登录 +30 天」，
    拿来做 access token 的到期会把 2h 的临时凭证画成 30 天。
    """
    from src.provider.token_expiry import credential_token_times

    issued = 1_700_000_000
    refresh_token = _jwt(issued + 30 * 86400, iat=issued)
    # CodeArts 形态：到期来自 `expiration`，签发借 refresh_token 的 iat
    assert credential_token_times({"expiration": issued + 7200,
                                   "refresh_token": refresh_token}) == (issued, issued + 7200)
    # access token 本身是 JWT 时优先用它自己的 iat（借 iat 只在兜底时发生）
    assert credential_token_times({
        "expiration": issued + 7200, "refresh_token": refresh_token,
        "bearer_token": _jwt(issued + 7200, iat=issued - 5),
    }) == (issued - 5, issued + 7200)
    # refresh_token 不是 JWT / 没有 iat → 签发时间仍旧 0（绝不拿回填时刻冒充）
    assert credential_token_times({"expiration": 1_700_007_200,
                                   "refresh_token": "plain"}) == (0, 1_700_007_200)
    assert credential_token_times({"expiration": 1_700_007_200, "refresh_token": ""}) == (
        0, 1_700_007_200)

def test_credential_token_times_pairs_issued_with_expiry():
    """签发时间只来自 JWT `iat`：上游不单独回传，拿不到就是 0（绝不拿回填时刻冒充）。"""
    from src.provider.token_expiry import credential_token_times

    token = _jwt(1794389367, iat=1793189367)
    # 显式 expires_at 优先；iat 仍从 JWT 取（两者不同源，各取所长）
    assert credential_token_times(
        {"expires_at": 100, "bearer_token": token}) == (1793189367, 100)
    assert credential_token_times(
        {"expiresAt": 200, "accessToken": token}) == (1793189367, 200)
    # 无显式值 → 到期回落 JWT exp
    assert credential_token_times({"bearer_token": token}) == (1793189367, 1794389367)
    # 无 iat 的 JWT：到期照给，签发时间未知 → 0
    assert credential_token_times({"bearer_token": _jwt(42)}) == (0, 42)
    # 非 JWT 的明文 token / 没有 token 字段 → 全 0（不猜）
    assert credential_token_times({"bearer_token": "plain"}) == (0, 0)
    assert credential_token_times({"expires_at": 7}) == (0, 7)
    assert credential_token_times({"bearer_token": None}) == (0, 0)
    assert credential_token_times([]) == (0, 0)   # type: ignore[arg-type]
    # 高优先键是明文、低优先键才是 JWT → 继续找，别丢签发时间
    assert credential_token_times(
        {"bearer_token": "plain", "token": token}) == (1793189367, 1794389367)
    # 高优先键是坏 JWT 也一样跳过
    assert credential_token_times(
        {"bearer_token": _jwt(0), "access_token": token}) == (1793189367, 1794389367)


def test_credential_token_times_reads_explicit_issued_at():
    """非 JWT 渠道可用显式 issued_at（`expires_at - expires_in` 反推）补寿命。

    MiniMax Code 的 access/refresh token 都是 opaque，JWT 拿不到 iat；上游只给
    相对 `expires_in`，不补显式签发时刻的话寿命永远未知，24h 预警窗口对 12h
    的 token 恒真 → 每轮必报且不恢复。
    """
    from src.provider.token_expiry import credential_token_times

    # JWT iat 优先于显式 issued_at（两者都可信时仍以 token 自身为准）
    token = _jwt(1794389367, iat=1793189367)
    assert credential_token_times(
        {"bearer_token": token, "issued_at": 1793000000}) == (1793189367, 1794389367)
    # 无 JWT 信息时回落显式 issued_at
    assert credential_token_times(
        {"access_token": "opaque", "expires_at": 1794389367,
         "issued_at": 1794348000}) == (1794348000, 1794389367)
    # 毫秒级 issued_at 归一到秒
    assert credential_token_times(
        {"access_token": "opaque", "expires_at": 1794389367,
         "issued_at": 1794348000_000}) == (1794348000, 1794389367)
    # 非法/非正的显式值当没有
    assert credential_token_times(
        {"expires_at": 7, "issued_at": 0}) == (0, 7)
    assert credential_token_times(
        {"expires_at": 7, "issued_at": True}) == (0, 7)   # type: ignore[dict-item]

def test_codebuddy_token_expiry_falls_back_to_jwt():
    """实测 CB 的 token 响应不带到期字段：必须回落到 JWT exp，否则预刷新永不触发。"""
    token = _jwt(int(time.time()) + 50 * 86400)
    credential = CodeBuddyCredential.from_dict(
        {"bearer_token": token, "refresh_token": "r", "auth_source": "oauth"})
    assert credential.expires_at == 0                       # JSON 里确实没有显式值
    assert credential.token_expires_at() == jwt_expiry_of(token)
    # 预刷新：进入 24h 窗口才 True，早于此 False（修复前恒 False）
    assert credential.needs_refresh(24 * 3600) is False
    assert credential.needs_refresh(50 * 86400) is True
    # 显式 expires_at 仍然优先于 JWT
    explicit = CodeBuddyCredential.from_dict(
        {"bearer_token": token, "refresh_token": "r", "expires_at": 12345})
    assert explicit.token_expires_at() == 12345

def test_codebuddy_token_expiry_unknown_is_not_expired():
    """拿不到到期时间 → 过期未知，不刷新（none 分支），绝不猜本地 TTL。"""
    credential = CodeBuddyCredential.from_dict(
        {"bearer_token": "plain", "refresh_token": "r", "auth_source": "oauth"})
    assert credential.token_expires_at() == 0
    assert credential.needs_refresh(0) is False
    # bearer-only 手动凭证永不刷新（AGENTS.md），即便 token 里带 exp
    manual = CodeBuddyCredential.from_dict({"bearer_token": _jwt(1), "refresh_token": "r"})
    assert manual.needs_refresh(999_999_999) is False

def test_trae_token_expiry_summary_and_jwt_fallback():
    """TRAE 侧同一口径：`expires_at` 只存显式值，缺失时由派生方法回落 JWT exp。"""
    from src.provider.trae.credential import TraeCredential

    token = _jwt(int(time.time()) + 10 * 86400)
    plain = TraeCredential.from_dict({"accessToken": token, "expiresAt": 0})
    # 显式字段缺失/为 0 → 仍存 0（JWT 派生值不进字段，避免写回后变「权威」）
    assert plain.expires_at == 0
    assert plain.token_expires_at() > time.time() + 9 * 86400
    explicit = TraeCredential.from_dict({"accessToken": token, "expiresAt": 12345})
    assert explicit.expires_at == 12345
    # 刷新写回时 to_dict() 只带显式值，JWT 派生值不会残留在 JSON 里
    assert plain.to_dict()["expiresAt"] == 0
    # 完全拿不到到期时间：TRAE 保守刷新（既有契约）
    unknown = TraeCredential.from_dict({"accessToken": "plain-token"})
    assert unknown.expires_at == 0
    assert unknown.token_expires_at() == 0
    assert unknown.needs_refresh(3600) is True

def test_repo_persists_token_times_on_add_and_save(tmp_path):
    """add / save_credential_data 都写回 token_expires_at 与 token_issued_at。"""
    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    credentials = CredentialRepository(db, CredentialCipher(SECRET))
    now = int(time.time())
    token = _jwt(now + 30 * 86400, iat=now)
    cid = credentials.add(provider="codebuddy",
                          credential_data={"bearer_token": token}, now=now)
    stored = db.connect().execute(
        "SELECT token_expires_at, token_issued_at FROM credentials WHERE id = ?",
        (cid,)).fetchone()
    assert tuple(stored) == (now + 30 * 86400, now)
    # 刷新写回：两个时间一并推进（旧值被替换，不残留成「权威」到期）
    rotated = _jwt(now + 60 * 86400 + 100, iat=now + 100)
    credentials.save_credential_data(cid, {"bearer_token": rotated})
    assert tuple(db.connect().execute(
        "SELECT token_expires_at, token_issued_at FROM credentials WHERE id = ?",
        (cid,)).fetchone()) == (now + 60 * 86400 + 100, now + 100)
    # 上游没给任何到期信息 → 写 0（未知），不得猜本地 TTL
    unknown = credentials.add(provider="codebuddy",
                              credential_data={"bearer_token": "plain"}, now=now)
    assert tuple(db.connect().execute(
        "SELECT token_expires_at, token_issued_at FROM credentials WHERE id = ?",
        (unknown,)).fetchone()) == (0, 0)
    db.close()

def test_short_lived_opaque_token_is_silenced_from_expiring_alerts(tmp_path):
    """寿命短于预警窗口的 opaque token 不进到期告警（MiniMax Code 实测 12h）。

    上游只给相对 `expires_in`、token 非 JWT。不落显式 `issued_at` 时寿命算不出，
    `expiring_tokens` 的「寿命≤窗口则静音」失效 → 12h 的 token 在默认 24h 窗口里
    每 30 分钟报一次且永不恢复。这里走 `save_credential_data` 的真实落库路径，
    断言反推出的签发时刻让告警静音。
    """
    from src.provider.minimax_code.credential import (
        ISSUED_AT_KEY,
        credential_from_token,
    )

    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    credentials = CredentialRepository(db, CredentialCipher(SECRET))
    now = int(time.time())
    # 12h 寿命：expires_in=43200，反推 issued_at = expires_at - 43200
    fresh = credential_from_token({"access_token": "opaque-at", "expires_in": 43_200}, "opaque-at")
    fresh.expires_at = now + 43_200
    fresh.issued_at = fresh.expires_at - 43_200
    data = fresh.to_dict()
    assert data[ISSUED_AT_KEY] == now
    cid = credentials.add(provider="minimax_code", credential_data=data, now=now)
    stored = db.connect().execute(
        "SELECT token_expires_at, token_issued_at FROM credentials WHERE id = ?",
        (cid,)).fetchone()
    assert tuple(stored) == (now + 43_200, now)
    # 12h 寿命 ≤ 24h 窗口 → 静音，不再每轮必报
    assert credentials.expiring_tokens(within_seconds=24 * 3600, now=now) == []
    # 窗口收到 13h 也静音：只要落进窗口，寿命必然 ≤ 窗口（这正是恒真告警的成因）
    assert credentials.expiring_tokens(within_seconds=13 * 3600, now=now) == []
    # 对照：同一份 token 抹掉签发时刻（修复前的状态）→ 寿命算不出 → 立刻误报
    db.connect().execute(
        "UPDATE credentials SET token_issued_at = 0 WHERE id = ?", (cid,))
    assert [hit["id"] for hit in credentials.expiring_tokens(
        within_seconds=24 * 3600, now=now)] == [cid]
    db.close()


def test_list_all_derives_token_times_from_legacy_rows(tmp_path):
    """老库升级后两列为 NULL：列表读到时按需从密文派生。"""
    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    credentials = CredentialRepository(db, CredentialCipher(SECRET))
    now = int(time.time())
    token = _jwt(now + 5 * 86400, iat=now)
    cid = credentials.add(provider="codebuddy", credential_data={"bearer_token": token},
                          now=now)
    # 模拟升级前写入的行：两列都清空（迁移只加列，不回填）
    db.connect().execute(
        "UPDATE credentials SET token_expires_at = NULL, token_issued_at = NULL WHERE id = ?",
        (cid,))
    db.connect().commit()
    row = credentials.list_all(now=now)[0]
    assert row["token_expires_at"] == now + 5 * 86400
    assert row["token_issued_at"] == now
    # data_enc 绝不进响应
    assert "data_enc" not in row
    db.close()

def test_list_all_token_expiry_unknown_stays_zero(tmp_path):
    """到期时间未知写 0：只下发绝对值，剩余时间与预警由前端同一时钟现算。"""
    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    credentials = CredentialRepository(db, CredentialCipher(SECRET))
    now = int(time.time())
    known = credentials.add(provider="codebuddy",
                            credential_data={"bearer_token": _jwt(now + 600)}, now=now)
    unknown = credentials.add(provider="codebuddy",
                              credential_data={"bearer_token": "plain"}, now=now)
    rows = {row["id"]: row for row in credentials.list_all(now=now)}
    assert rows[known]["token_expires_at"] == now + 600
    # 未知 = 0，展示层据此隐藏（绝不当成已过期）
    assert rows[unknown]["token_expires_at"] == 0
    assert rows[unknown]["token_issued_at"] == 0
    # 列表只给绝对值，不替前端算剩余时间（服务端算好的不会随 tick 更新）
    assert "token_remaining_seconds" not in rows[known]
    assert "token_expiring" not in rows[known]
    db.close()

class CountingCipher:
    """`decrypt` 计数器替身：断言「同一行只解一次密」，而不是只看结果值。"""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.calls = 0

    def encrypt(self, plaintext: bytes) -> bytes:
        return self._inner.encrypt(plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        self.calls += 1
        return self._inner.decrypt(ciphertext)


def _legacy_row(tmp_path, token, now=None):
    """建库并造一行老库凭证：token 两列与 refreshable 全为 NULL。

    `now` 由调用方给定：测试要用同一个时刻造 token 和断言列值，若这里再取一次
    `time.time()`，跨秒（CI 上建库 + 加密可能跨 1 秒）就会让 `iat`/`exp` 与断言
    差 1 秒而随机失败。
    """
    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    credentials = CredentialRepository(db, CountingCipher(CredentialCipher(SECRET)))
    now = int(time.time()) if now is None else now
    cid = credentials.add(provider="codebuddy", credential_data={"bearer_token": token},
                          now=now)
    db.connect().execute(
        "UPDATE credentials SET token_expires_at = NULL, token_issued_at = NULL, "
        "refreshable = NULL WHERE id = ?", (cid,))
    db.connect().commit()
    return credentials, db, cid, now


def _columns(db, credential_id, columns):
    return dict(zip(columns, db.connect().execute(
        f"SELECT {', '.join(columns)} FROM credentials WHERE id = ?",
        (credential_id,)).fetchone(), strict=True))


def test_legacy_token_facts_tolerates_bad_ciphertext():
    """密文损坏 / 明文非法 → 派生不出（None），不抛异常。"""
    from src.db.crypto import CredentialCipher as Cipher
    from src.db.repo import _legacy_token_facts

    cipher = Cipher(SECRET)
    assert _legacy_token_facts(None, cipher) is None
    assert _legacy_token_facts(b"", cipher) is None
    assert _legacy_token_facts(b"not-a-fernet-token", cipher) is None
    # 解密成功但内容不是 JSON 对象 / 不是合法 UTF-8
    assert _legacy_token_facts(cipher.encrypt(b"[1, 2]"), cipher) is None
    assert _legacy_token_facts(cipher.encrypt(b"not json"), cipher) is None
    assert _legacy_token_facts(cipher.encrypt(bytes([0xFF, 0xFE])), cipher) is None
    # 正常载荷：三个派生值一起给出，且只解一次密
    counting = CountingCipher(cipher)
    payload = json.dumps({"bearer_token": _jwt(200, iat=100)}).encode("utf-8")
    assert _legacy_token_facts(counting.encrypt(payload), counting) == (100, 200, 1)
    assert counting.calls == 1


def test_legacy_row_read_is_read_only_and_derives_per_read(tmp_path):
    """老库行：读路径只派生展示值、**不写库**（不再有 UPDATE）。"""
    now = int(time.time())
    credentials, db, cid, now = _legacy_row(tmp_path, _jwt(now + 5 * 86400, iat=now), now=now)
    cols = ("token_expires_at", "token_issued_at", "refreshable", "updated_at",
            "enabled", "disabled", "pinned")
    before = _columns(db, cid, cols)
    seen: list[str] = []
    conn = db.connect()
    conn.set_trace_callback(seen.append)
    try:
        first = next(item for item in credentials.list_all(now=now)
                     if item["id"] == cid)
        hits = credentials.expiring_tokens(within_seconds=86400, now=now)
    finally:
        conn.set_trace_callback(None)
    assert (first["token_expires_at"], first["token_issued_at"],
            first["refreshable"]) == (now + 5 * 86400, now, 1)
    assert hits == []           # 寿命 5 天 > 1 天窗口，不报到期告警
    # 一条 UPDATE 都没发：写锁竞争 / 只读库不会再让 GET 500
    assert [sql for sql in seen if sql.strip().upper().startswith(("UPDATE", "INSERT"))] == []
    # 列值原样（含版本号与运维状态）：读路径绝不推进 updated_at
    assert _columns(db, cid, cols) == before
    assert credentials._cipher.calls == 2      # 未回填 → 每次读各派生一次
    db.close()


def test_backfill_token_columns_writes_once_and_is_idempotent(tmp_path):
    """一次性回填：写回三列、可重复执行、之后读路径零解密。"""
    now = int(time.time())
    credentials, db, cid, now = _legacy_row(tmp_path, _jwt(now + 5 * 86400, iat=now), now=now)
    cols = ("token_expires_at", "token_issued_at", "refreshable", "updated_at",
            "enabled", "disabled", "pinned")
    before = _columns(db, cid, cols)
    derived = next(item for item in credentials.list_all(now=now) if item["id"] == cid)
    assert credentials.backfill_token_columns() == 1
    # 只碰这三列：编辑版本号与运维状态一律不动
    assert _columns(db, cid, cols) == {**before, "token_expires_at": now + 5 * 86400,
                                       "token_issued_at": now, "refreshable": 1}
    # 幂等：再跑一次没有待回填行
    assert credentials.backfill_token_columns() == 0
    calls = credentials._cipher.calls
    again = next(item for item in credentials.list_all(now=now) if item["id"] == cid)
    assert credentials._cipher.calls == calls   # 已回填 → 不再解密
    assert (again["token_expires_at"], again["token_issued_at"],
            again["refreshable"]) == (derived["token_expires_at"],
                                      derived["token_issued_at"],
                                      derived["refreshable"])
    db.close()


def test_legacy_row_unknown_expiry_is_backfilled_as_zero(tmp_path):
    """派生结果「未知」也回填 0：不能因为结果恰好是 0 就每次重解。"""
    credentials, db, cid, now = _legacy_row(tmp_path, "plain-token")
    row = next(item for item in credentials.list_all(now=now) if item["id"] == cid)
    assert (row["token_expires_at"], row["token_issued_at"]) == (0, 0)
    assert row["refreshable"] is None
    assert _columns(db, cid, ("token_expires_at", "token_issued_at")) == {
        "token_expires_at": None, "token_issued_at": None}
    assert credentials.backfill_token_columns() == 1
    assert _columns(db, cid, ("token_expires_at", "token_issued_at")) == {
        "token_expires_at": 0, "token_issued_at": 0}
    credentials.list_all(now=now)
    # 1 次读派生 + 1 次回填后，refreshable 仍是 NULL 也不再解密
    assert credentials._cipher.calls == 2
    db.close()


def test_expiring_tokens_reads_legacy_row_without_writing(tmp_path):
    """到期告警与列表同源：老库行只派生、不回写，回填后结果逐条相等。"""
    now = int(time.time())
    # 寿命 20 天、还剩 1 天：落进 3 天窗口，且不会被「寿命短于窗口」静音
    credentials, db, cid, now = _legacy_row(
        tmp_path, _jwt(now + 86400, iat=now - 19 * 86400), now=now)
    hits = credentials.expiring_tokens(within_seconds=3 * 86400, now=now)
    assert [item["id"] for item in hits] == [cid]
    assert _columns(db, cid, ("token_expires_at", "token_issued_at")) == {
        "token_expires_at": None, "token_issued_at": None}
    assert credentials.backfill_token_columns() == 1
    assert _columns(db, cid, ("token_expires_at", "token_issued_at")) == {
        "token_expires_at": now + 86400, "token_issued_at": now - 19 * 86400}
    assert credentials.expiring_tokens(within_seconds=3 * 86400, now=now) == hits
    # 1 次读派生 + 1 次回填，第二遍读零解密
    assert credentials._cipher.calls == 2
    db.close()


def test_backfill_skips_undecryptable_rows(tmp_path):
    """密文坏掉的行不回填半成品，留着下次启动重试；返回 0。"""
    now = int(time.time())
    credentials, db, cid, now = _legacy_row(tmp_path, _jwt(now + 86400, iat=now), now=now)
    db.connect().execute("UPDATE credentials SET data_enc = ? WHERE id = ?",
                         (b"not-a-fernet-token", cid))
    db.connect().commit()
    assert credentials.backfill_token_columns() == 0
    assert _columns(db, cid, ("token_expires_at", "token_issued_at")) == {
        "token_expires_at": None, "token_issued_at": None}
    db.close()


def test_read_path_survives_read_only_connection(tmp_path):
    """只读副本 / PRAGMA query_only：读接口字段完整、不因写而失败。"""
    now = int(time.time())
    credentials, db, cid, now = _legacy_row(tmp_path, _jwt(now + 5 * 86400, iat=now), now=now)
    db.close()
    ro = Database(tmp_path / "t.sqlite3", read_only=True)
    ro_credentials = CredentialRepository(ro, CountingCipher(CredentialCipher(SECRET)))
    row = next(item for item in ro_credentials.list_all(now=now) if item["id"] == cid)
    assert (row["token_expires_at"], row["token_issued_at"], row["refreshable"]) == (
        now + 5 * 86400, now, 1)
    assert row["tags"] == [] and row["quota_expiry_ladder"] is None
    assert ro_credentials.expiring_tokens(within_seconds=86400, now=now) == []
    # 只读库上回填必须抛（证明读路径确实没依赖写），且读路径依旧可用
    with pytest.raises(sqlite3.OperationalError):
        ro_credentials.backfill_token_columns()
    ro.close()


def test_read_path_logs_and_degrades_when_cipher_raises(tmp_path):
    """派生抛非预期异常：只记 WARNING，GET 不会 500，字段退化成未知。"""
    now = int(time.time())
    credentials, db, cid, now = _legacy_row(tmp_path, _jwt(now + 86400, iat=now), now=now)

    class BombCipher:
        calls = 0

        def encrypt(self, plaintext: bytes) -> bytes:  # 由 add 调用 / 本用例不再调用
            return b""

        def decrypt(self, ciphertext: bytes) -> bytes:
            self.calls += 1
            raise RuntimeError("kdf 崩了")

    credentials._cipher = BombCipher()
    row = next(item for item in credentials.list_all(now=now) if item["id"] == cid)
    assert (row["token_expires_at"], row["token_issued_at"], row["refreshable"]) == (
        0, 0, None)
    assert credentials.expiring_tokens(within_seconds=86400, now=now) == []
    assert credentials._cipher.calls == 2
    db.close()


def test_known_expiry_row_never_decrypts_even_with_null_refreshable(tmp_path):
    """token_expires_at 已非 NULL：不解密，refreshable 为 NULL 也不触发派生。"""
    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    credentials = CredentialRepository(db, CountingCipher(CredentialCipher(SECRET)))
    now = int(time.time())
    cid = credentials.add(provider="codebuddy", credential_data={"bearer_token": "t"},
                          now=now)
    row = next(item for item in credentials.list_all(now=now) if item["id"] == cid)
    assert (row["token_expires_at"], row["refreshable"]) == (0, None)
    assert credentials.expiring_tokens(within_seconds=86400, now=now) == []
    assert credentials._cipher.calls == 0
    db.close()


def test_undecryptable_legacy_row_keeps_columns_untouched(tmp_path):
    """密文坏掉：展示值退化、列表不抛异常，且不回写半成品。"""
    now = int(time.time())
    credentials, db, cid, now = _legacy_row(tmp_path, _jwt(now + 86400, iat=now), now=now)
    db.connect().execute("UPDATE credentials SET data_enc = ? WHERE id = ?",
                         (b"not-a-fernet-token", cid))
    db.connect().commit()
    row = next(item for item in credentials.list_all(now=now) if item["id"] == cid)
    assert (row["token_expires_at"], row["token_issued_at"], row["refreshable"]) == (
        0, 0, None)
    assert credentials.expiring_tokens(within_seconds=86400, now=now) == []
    assert _columns(db, cid, ("token_expires_at", "token_issued_at",
                              "refreshable")) == {"token_expires_at": None,
                                                  "token_issued_at": None,
                                                  "refreshable": None}
    db.close()


def test_backfill_refreshable_marks_legacy_rows_only(tmp_path):
    """v42 老库回填：token 两列已写、refreshable 仍 NULL 的老行补回「不可续期」。

    反向约束：有刷新凭据（可续期）的行同样是 NULL，不能被误标；已非 NULL 的
    行不被改写；密文坏掉的行不写、留待重试；连续执行两次结果一致。
    """
    from src.db.migrate import backfill_refreshable

    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    cipher = CredentialCipher(SECRET)
    credentials = CredentialRepository(db, cipher)
    now = int(time.time())
    legacy = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": _jwt(now + 3600, iat=now)}, now=now)
    renewable = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": _jwt(now + 3600, iat=now),
                         "refresh_token": "r"}, now=now)
    decided = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": _jwt(now + 3600, iat=now)}, now=now)
    broken = credentials.add(provider="codebuddy",
                             credential_data={"bearer_token": "t"}, now=now)
    db.connect().execute("UPDATE credentials SET refreshable = NULL WHERE id = ?",
                         (legacy,))
    db.connect().execute("UPDATE credentials SET refreshable = 7 WHERE id = ?",
                         (decided,))
    # 坏密文那行也造出「token 已写回」的形态，才能落进回填范围
    db.connect().execute(
        "UPDATE credentials SET token_expires_at = ?, data_enc = ? WHERE id = ?",
        (now + 3600, b"not-a-fernet-token", broken))
    db.connect().commit()

    backfill_refreshable(db.connect(), cipher)
    assert _columns(db, legacy, ("refreshable",)) == {"refreshable": 1}
    assert _columns(db, renewable, ("refreshable",)) == {"refreshable": None}
    assert _columns(db, decided, ("refreshable",)) == {"refreshable": 7}
    assert _columns(db, broken, ("refreshable",)) == {"refreshable": None}

    # 幂等：再跑一次结果一致（已非 NULL 的行不进范围）
    backfill_refreshable(db.connect(), cipher)
    assert _columns(db, legacy, ("refreshable",)) == {"refreshable": 1}
    assert _columns(db, renewable, ("refreshable",)) == {"refreshable": None}
    assert _columns(db, decided, ("refreshable",)) == {"refreshable": 7}
    db.close()


def test_backfill_refreshable_repairs_mislabeled_trae_rows(tmp_path):
    """issue #291：历史误标成 1 的 TRAE 行（驼峰 refreshToken）清回 NULL。

    `refreshable=1` 只由 `_refreshable_flag` 派生。早期它只认 snake_case，
    TRAE 的驼峰 `refreshToken` 取不到 → 被写成 1（纯显示误报）。已写成 1 的
    行不会再被「补 NULL」分支覆盖，故这里按明文重算纠正。
    """
    from src.db.migrate import backfill_refreshable

    db = Database(tmp_path / "t.sqlite3")
    apply_schema(db.connect())
    cipher = CredentialCipher(SECRET)
    credentials = CredentialRepository(db, cipher)
    now = int(time.time())
    trae = credentials.add(
        provider="trae",
        credential_data={"accessToken": _jwt(now + 3600, iat=now),
                         "refreshToken": "r"}, now=now)
    bearer_only = credentials.add(
        provider="trae",
        credential_data={"accessToken": _jwt(now + 3600, iat=now)}, now=now)
    broken = credentials.add(provider="trae",
                             credential_data={"accessToken": "t",
                                              "expires_at": now + 3600}, now=now)
    # 模拟 bug：带刷新凭据的行在修复前被错写成 1
    db.connect().execute("UPDATE credentials SET refreshable = 1 WHERE id = ?",
                         (trae,))
    db.connect().execute(
        "UPDATE credentials SET data_enc = ? WHERE id = ?",
        (b"not-a-fernet-token", broken))
    db.connect().commit()

    backfill_refreshable(db.connect(), cipher)
    # 误标行被纠正为 NULL（可续期）；真·bearer-only 保持 1
    assert _columns(db, trae, ("refreshable",)) == {"refreshable": None}
    assert _columns(db, bearer_only, ("refreshable",)) == {"refreshable": 1}
    # 坏密文不写、留待重试（保持原值，不因解不开而清掉）
    assert _columns(db, broken, ("refreshable",)) == {"refreshable": 1}

    # 幂等：再跑一次结果一致
    backfill_refreshable(db.connect(), cipher)
    assert _columns(db, trae, ("refreshable",)) == {"refreshable": None}
    assert _columns(db, bearer_only, ("refreshable",)) == {"refreshable": 1}
    db.close()
