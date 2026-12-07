"""Responses 会话前缀缓存：三键隔离、TTL、条数上限与坏行容错。"""

from __future__ import annotations

from src.db.response_session_repo import ResponseSessionRepository

MESSAGES = [{"role": "user", "content": "hi"}]


def _store(repo):
    _credentials, db = repo
    return ResponseSessionRepository(db)


def _put(store, response_id="resp_1", *, key="k1", model="m", output="hello",
         ttl=100, cap=10, now=1000):
    store.put(response_id, api_key_id=key, model=model, messages=MESSAGES,
              output=output, ttl_seconds=ttl, max_per_key=cap, now=now)


def test_put_then_get_round_trip(repo):
    store = _store(repo)
    _put(store)
    assert store.get("resp_1", api_key_id="k1", model="m", ttl_seconds=100,
                     now=1001) == {"messages": MESSAGES, "output": "hello"}


def test_get_defaults_to_wall_clock(repo):
    store = _store(repo)
    store.put("resp_1", api_key_id="k1", model="m", messages=MESSAGES,
              output="hello", ttl_seconds=100, max_per_key=10)
    assert store.get("resp_1", api_key_id="k1", model="m",
                     ttl_seconds=100) is not None


def test_get_isolates_by_key_model_and_ttl(repo):
    store = _store(repo)
    _put(store)
    assert store.get("resp_1", api_key_id="k2", model="m", ttl_seconds=100,
                     now=1001) is None
    assert store.get("resp_1", api_key_id="k1", model="other", ttl_seconds=100,
                     now=1001) is None
    assert store.get("resp_2", api_key_id="k1", model="m", ttl_seconds=100,
                     now=1001) is None
    assert store.get("resp_1", api_key_id="k1", model="m", ttl_seconds=100,
                     now=1100) is None


def test_put_skips_rows_without_key_context(repo):
    _credentials, db = repo
    store = ResponseSessionRepository(db)
    _put(store, "")
    _put(store, key="")
    assert db.connect().execute(
        "SELECT COUNT(*) FROM response_sessions").fetchone()[0] == 0


def test_put_overwrites_same_response_id(repo):
    _credentials, db = repo
    store = ResponseSessionRepository(db)
    _put(store, output="first")
    _put(store, output="second")
    assert store.get("resp_1", api_key_id="k1", model="m", ttl_seconds=100,
                     now=1001) == {"messages": MESSAGES, "output": "second"}
    assert db.connect().execute(
        "SELECT COUNT(*) FROM response_sessions").fetchone()[0] == 1


def test_put_prunes_expired_rows(repo):
    store = _store(repo)
    _put(store, "resp_old", now=1000)
    _put(store, "resp_new", now=1200)
    assert store.get("resp_old", api_key_id="k1", model="m", ttl_seconds=100,
                     now=1201) is None


def test_put_evicts_oldest_beyond_capacity(repo):
    store = _store(repo)
    _put(store, "resp_1", cap=2, now=1000)
    _put(store, "resp_2", cap=2, now=1001)
    _put(store, "resp_3", cap=2, now=1002)
    assert store.get("resp_1", api_key_id="k1", model="m", ttl_seconds=1000,
                     now=1003) is None
    assert store.get("resp_2", api_key_id="k1", model="m", ttl_seconds=1000,
                     now=1003) is not None
    assert store.get("resp_3", api_key_id="k1", model="m", ttl_seconds=1000,
                     now=1003) is not None


def test_put_with_zero_capacity_keeps_nothing(repo):
    store = _store(repo)
    _put(store, "resp_1", cap=0)
    assert store.get("resp_1", api_key_id="k1", model="m", ttl_seconds=100,
                     now=1001) is None


def test_get_treats_corrupt_prefix_as_miss(repo):
    _credentials, db = repo
    store = ResponseSessionRepository(db)
    conn = db.connect()
    for index, (rid, prefix) in enumerate((("resp_bad", "not json"),
                                           ("resp_dict", "{}"))):
        conn.execute(
            "INSERT INTO response_sessions"
            " (response_id, api_key_id, model, prefix, output, created_at)"
            " VALUES (?, 'k1', 'm', ?, 'x', ?)", (rid, prefix, 1000 + index))
    conn.commit()
    for response_id in ("resp_bad", "resp_dict"):
        assert store.get(response_id, api_key_id="k1", model="m",
                         ttl_seconds=100, now=1001) is None
