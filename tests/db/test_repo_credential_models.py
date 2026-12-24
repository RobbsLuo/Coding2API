"""凭证级模型白名单 + 编辑版本号（乐观并发）的仓储层行为。

两个功能的落点都在 `credentials` 行上：
- `allowed_models`：只在**候选生成**（`candidates(model=...)`）时过滤，不改
  库内状态、不影响不带 model 的后台任务；
- `updated_at`：人工编辑推进版本号，`apply_credential_edit` 用它做单条 UPDATE
  的原子比对（冲突返回 None，一行不改）。
"""

from __future__ import annotations


def _add(credentials, **kwargs):
    return credentials.add(provider="trae", credential_data={"accessToken": "a"}, **kwargs)


def test_candidates_filters_by_model_whitelist(repo):
    """命中白名单 → 参与本次选号；不命中 → 被摘掉。"""
    credentials, _db = repo
    hit = _add(credentials)
    miss = _add(credentials)
    assert credentials.apply_credential_edit(hit, allowed_models="glm-*") is not None
    assert credentials.apply_credential_edit(miss, allowed_models="kimi-*") is not None

    ids = {c.credential_id for c in credentials.candidates(model="glm-4.6")}
    assert hit in ids
    assert miss not in ids

    # 换一个模型：结论正好相反（不是硬禁用，库里状态没被动过）
    ids = {c.credential_id for c in credentials.candidates(model="kimi-k3")}
    assert miss in ids
    assert hit not in ids


def test_candidates_empty_whitelist_means_unrestricted(repo):
    """`''` = 不限制：任何模型都参与选号（老库补列后的默认）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    ids = {c.credential_id for c in credentials.candidates(model="anything")}
    assert credential_id in ids


def test_candidates_multiple_globs(repo):
    """多个逗号分隔的 glob 是「或」关系，匹配大小写不敏感。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, allowed_models="GLM-*, kimi-k3")
    for model in ("glm-4.6", "kimi-k3"):
        assert {c.credential_id for c in credentials.candidates(model=model)} == {
            credential_id}
    assert credentials.candidates(model="gpt-5") == []


def test_candidates_without_model_ignores_whitelist(repo):
    """不传 model（签到/刷新/探活/额度探测）看到全量：白名单只管对话选号。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, allowed_models="glm-*")
    assert {c.credential_id for c in credentials.candidates()} == {credential_id}
    assert {c.credential_id for c in credentials.candidates(selectable_only=True)} == {
        credential_id}


def test_candidates_unknown_or_auto_model_is_unattributable(repo):
    """请求没点名具体模型（空 / auto）时无法归因，放行而不是把池子摘空。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, allowed_models="glm-*")
    for model in (None, "", "auto", "AUTO"):
        assert {c.credential_id for c in credentials.candidates(model=model)} == {
            credential_id}


def test_candidates_uses_resolved_name_without_provider_suffix(repo):
    """`model@provider` 的 `@` 后缀不参与匹配（渠道由 provider_binding 管）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, allowed_models="glm-*")
    assert {c.credential_id for c in credentials.candidates(model="glm-4@trae")} == {
        credential_id}


def test_apply_credential_edit_advances_monotonic_version(repo):
    """版本号严格单调：同一秒内的两次编辑也不会取到同一个值。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    first = credentials.apply_credential_edit(
        credential_id, allowed_models="glm-*", now=1_000)
    second = credentials.apply_credential_edit(
        credential_id, allowed_models="glm-*", now=1_000)
    assert first == 1_000
    assert second == 1_001


def test_apply_credential_edit_conflict_changes_nothing(repo):
    """陈旧版本 → None 且不写任何字段（并发两次写只有一次成功）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    version = credentials.apply_credential_edit(
        credential_id, allowed_models="glm-*", now=1_000)
    assert credentials.apply_credential_edit(
        credential_id, allowed_models="kimi-*", expected_updated_at=0,
        now=1_001) is None
    snapshot = credentials.edit_snapshot(credential_id)
    assert snapshot["updated_at"] == version
    assert snapshot["allowed_models"] == "glm-*"


def test_apply_credential_edit_without_expected_version_is_legacy(repo):
    """不传版本 = 兼容口子：保持「最后写入者赢」，且照旧推进版本号。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    assert credentials.apply_credential_edit(
        credential_id, allowed_models="glm-*", now=1_000) == 1_000
    assert credentials.apply_credential_edit(
        credential_id, allowed_models="", now=1_002) == 1_002
    assert credentials.edit_snapshot(credential_id)["allowed_models"] == ""


def test_apply_credential_edit_missing_credential_returns_none(repo):
    credentials, _db = repo
    assert credentials.apply_credential_edit("ghost", allowed_models="") is None


def test_edit_snapshot_missing_credential_returns_empty(repo):
    """并发删除后没有行可读：返回空 dict（调用方 `.get(..., 默认)` 即可）。"""
    credentials, _db = repo
    assert credentials.edit_snapshot("ghost") == {}


def test_manual_edits_advance_version_background_writes_do_not(repo):
    """人工编辑推进版本；后台自动写（冷却/额度/健康度）不推进。

    否则 30s 一次的轮询（save_error/save_quota）会把打开中的编辑页写成
    「已过期」，冲突检测退化成永远 409。
    """
    from src.engine.scheduler import ErrorOutcome

    credentials, _db = repo
    credential_id = _add(credentials)
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 0

    credentials.set_tags(credential_id, ["a"], now=10)
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 10

    credentials.set_routing_weight(credential_id, 3, now=11)
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 11

    credentials.set_enabled(credential_id, False, now=12)
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 12

    credentials.revive(credential_id, now=13)
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 13

    # 后台写：不推进版本
    credentials.save_error(credential_id, ErrorOutcome(
        err_count=1, cooling_until=99, cooling_kind="soft"))
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 13

    credentials.set_web_cookie_state(credential_id, "ok")
    assert credentials.edit_snapshot(credential_id)["updated_at"] == 13


def test_list_all_exposes_edit_version_and_whitelist(repo):
    """管理台列表带 updated_at / allowed_models（编辑对话框据此带版本号）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, allowed_models="glm-*", now=42)
    row = credentials.list_all()[0]
    assert row["updated_at"] == 42
    assert row["allowed_models"] == "glm-*"

# ------------------------------------------------------------ 账号级模型黑名单


def test_candidates_filters_by_model_blacklist(repo):
    """黑名单命中 → 被摘掉；其余模型照常可选（不整号停用）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    assert credentials.apply_credential_edit(
        credential_id, blocked_models="glm-5.3") is not None

    assert credentials.candidates(model="glm-5.3") == []
    # 换一个模型立即可用：库里状态一点没动
    assert {c.credential_id for c in credentials.candidates(model="glm-4.6")} == {
        credential_id}


def test_candidates_empty_blacklist_means_no_exclusion(repo):
    """`''` = 不限制（黑名单语义：空列表一条都不命中）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    assert credentials.apply_credential_edit(
        credential_id, blocked_models="") is not None
    assert {c.credential_id for c in credentials.candidates(model="anything")} == {
        credential_id}


def test_blacklist_wins_over_whitelist(repo):
    """两者是交集、黑名单优先：同时命中时该模型不可选。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, allowed_models="glm-*",
                                      blocked_models="glm-5.3")
    assert credentials.candidates(model="glm-5.3") == []
    assert {c.credential_id for c in credentials.candidates(model="glm-4.6")} == {
        credential_id}


def test_blacklist_supports_globs_and_case_insensitive(repo):
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, blocked_models="GLM-*, kimi-k3")
    for model in ("glm-4.6", "Kimi-K3", "glm-5.3@trae"):
        assert credentials.candidates(model=model) == []
    assert {c.credential_id
            for c in credentials.candidates(model="gpt-5")} == {credential_id}


def test_blacklist_without_model_does_not_filter(repo):
    """不传 model（签到/刷新/探活）看到全量：与白名单同一口径。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, blocked_models="glm-*")
    assert {c.credential_id for c in credentials.candidates()} == {credential_id}


def test_empty_or_auto_model_bypasses_blacklist(repo):
    """无法归因（空 / auto）时黑名单 fail open：摘号需要具体模型名。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, blocked_models="*")
    for model in (None, "", "auto"):
        assert {c.credential_id for c in credentials.candidates(model=model)} == {
            credential_id}


def test_edit_snapshot_and_conflict_include_blocked_models(repo):
    """快照带上黑名单（409 响应体要能显示「别人改成了什么」）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    version = credentials.apply_credential_edit(
        credential_id, allowed_models="glm-*", blocked_models="glm-5.3", now=1_000)
    snapshot = credentials.edit_snapshot(credential_id)
    assert snapshot == {"id": credential_id, "updated_at": version,
                        "allowed_models": "glm-*", "blocked_models": "glm-5.3"}
    # 冲突时一行不改：黑名单仍是旧值
    assert credentials.apply_credential_edit(
        credential_id, blocked_models="kimi-*", expected_updated_at=0,
        now=1_001) is None
    assert credentials.edit_snapshot(credential_id)["blocked_models"] == "glm-5.3"


def test_apply_credential_edit_leaves_untouched_columns(repo):
    """只写白名单时黑名单不动；只写黑名单时白名单不动（None = 不写）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, allowed_models="glm-*",
                                      blocked_models="glm-5.3")
    credentials.apply_credential_edit(credential_id, allowed_models="kimi-*")
    snapshot = credentials.edit_snapshot(credential_id)
    assert snapshot["allowed_models"] == "kimi-*"
    assert snapshot["blocked_models"] == "glm-5.3"


def test_list_rows_expose_blocked_models(repo):
    """列表页要能回显黑名单（编辑对话框预填）。"""
    credentials, _db = repo
    credential_id = _add(credentials)
    credentials.apply_credential_edit(credential_id, blocked_models="glm-5.3")
    rows = credentials.list_all()
    row = next(item for item in rows if item["id"] == credential_id)
    assert row["blocked_models"] == "glm-5.3"


def test_credential_add_strips_header_control_chars(repo):
    """落库前清掉裸控制字符：CR/LF/NUL 进上游请求头会让 h11 抛
    `LocalProtocolError`（httpx.TransportError 子类）→ 被判 SOFT 冷却换号，
    表现为「这个号每次被选中都失败一次」。读路径也清一遍（老库遗留行）。"""
    credentials, db = repo
    credential_id = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": "tok\nen\r", "nested": {"k": "a\x00b"}})
    stored = credentials.credential_data(credential_id)
    assert stored == {"bearer_token": "token", "nested": {"k": "ab"}}
    # 导出件同样干净（迁移/回灌不会把坏字符带回去）
    assert credentials.export_entry(credential_id)["credential"] == {
        "bearer_token": "token", "nested": {"k": "ab"}}


def test_credential_read_path_sanitizes_legacy_rows(repo):
    """老库里的行是过滤前落盘的：读路径必须再清一遍，否则继续拿坏值拼请求头。"""
    import json

    credentials, db = repo
    credential_id = credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "ok"})
    # 直接把坏密文写回去，模拟「升级前导入的凭证」
    payload = json.dumps({"bearer_token": "bad\nvalue"}, ensure_ascii=False).encode()
    db.connect().execute("UPDATE credentials SET data_enc = ? WHERE id = ?",
                         (credentials._cipher.encrypt(payload), credential_id))
    db.connect().commit()
    assert credentials.credential_data(credential_id) == {"bearer_token": "badvalue"}


# ------------------------------------------------------ 不可续期标记（v42）


def test_refreshable_none_when_refresh_token_present(repo):
    """有 refresh_token = 可续期（None，不展示标记）。"""
    credentials, _db = repo
    credential_id = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": "t", "refresh_token": "r",
                         "expires_at": 2_000_000_000})
    row = next(item for item in credentials.list_all() if item["id"] == credential_id)
    assert row["refreshable"] is None


def test_refreshable_one_when_expiring_without_refresh_credential(repo):
    """有到期时间、却一个刷新凭据都没有 → 结构性不可续期（1）。"""
    credentials, _db = repo
    credential_id = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": "t", "expires_at": 2_000_000_000})
    row = next(item for item in credentials.list_all() if item["id"] == credential_id)
    assert row["refreshable"] == 1


def test_refreshable_none_when_expiry_unknown(repo):
    """没有到期时间就没有「到期后能不能续」的问题：保持 None，不制造噪声。"""
    credentials, _db = repo
    credential_id = credentials.add(
        provider="codebuddy", credential_data={"bearer_token": "t"})
    row = next(item for item in credentials.list_all() if item["id"] == credential_id)
    assert row["refreshable"] is None


def test_refreshable_cookie_session_counts_as_renewable(repo):
    """Cookie 会话凭据（灵犀 wps_sid / 小浣熊 access_token）本身就是长期会话。"""
    credentials, _db = repo
    for provider, data in (
            ("lingxi", {"wps_sid": "sid", "expires_at": 2_000_000_000}),
            ("raccoon", {"access_token": "at", "expires_at": 2_000_000_000})):
        credential_id = credentials.add(provider=provider, credential_data=data)
        row = next(item for item in credentials.list_all()
                   if item["id"] == credential_id)
        assert row["refreshable"] is None, provider


def test_refreshable_trae_camel_case_refresh_token(repo):
    """TRAE 落库用驼峰 refreshToken（issue #291）：有它 = 可续期（None）。

    只认 snake_case 时会被误标成 1，前端显示「不可续期」；这是纯显示误报，
    实际刷新链路读的也是驼峰，所以误标不阻碍续期。
    """
    credentials, _db = repo
    credential_id = credentials.add(
        provider="trae",
        credential_data={"accessToken": "a", "refreshToken": "r",
                         "expiresAt": 2_000_000_000})
    row = next(item for item in credentials.list_all() if item["id"] == credential_id)
    assert row["refreshable"] is None


def test_refreshable_trae_bearer_only_still_flagged(repo):
    """不认驼峰 accessToken：bearer-only 手工 token（无 refreshToken）仍标 1。

    把 accessToken 也算「刷新凭据」会把真·不可续期的号误判成可续期，掩盖问题。
    """
    credentials, _db = repo
    credential_id = credentials.add(
        provider="trae",
        credential_data={"accessToken": "a", "expiresAt": 2_000_000_000})
    row = next(item for item in credentials.list_all() if item["id"] == credential_id)
    assert row["refreshable"] == 1


def test_refreshable_copilot_github_token_counts_as_renewable(repo):
    """Copilot 的 github_token 是长期宿主凭据，可现换短期 Copilot token。"""
    credentials, _db = repo
    good = credentials.add(
        provider="copilot",
        credential_data={"github_token": "gho_x", "copilot_token": "c",
                         "expires_at": 2_000_000_000})
    short_only = credentials.add(
        provider="copilot",
        credential_data={"copilot_token": "c", "expires_at": 2_000_000_000})
    rows = {row["id"]: row for row in credentials.list_all()}
    assert rows[good]["refreshable"] is None
    # 只有短期票、没有 github_token：换不出来，仍标不可续期
    assert rows[short_only]["refreshable"] == 1


def test_refreshable_derived_on_save_credential_data(repo):
    """刷新/登录写回时重算：换成可续期凭据后标记必须清掉。"""
    credentials, _db = repo
    credential_id = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": "t", "expires_at": 2_000_000_000})
    assert next(item for item in credentials.list_all()
                if item["id"] == credential_id)["refreshable"] == 1
    credentials.save_credential_data(
        credential_id, {"bearer_token": "t2", "refresh_token": "r",
                        "expires_at": 2_000_000_000})
    assert next(item for item in credentials.list_all()
                if item["id"] == credential_id)["refreshable"] is None


def test_refreshable_derived_on_merge_login_credential(repo):
    """重新登录合并也要重算（登录后拿到的就是可续期凭据）。"""
    credentials, _db = repo
    credential_id = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": "t", "expires_at": 2_000_000_000})
    credentials.merge_login_credential(
        credential_id, {"bearer_token": "t2", "refresh_token": "r",
                        "expires_at": 2_000_000_000}, "新名字")
    assert next(item for item in credentials.list_all()
                if item["id"] == credential_id)["refreshable"] is None


def test_refreshable_legacy_row_derived_on_read(repo):
    """老库行（三列全 NULL）：读路径只派生、不写库；回填任务负责落库。"""
    credentials, db = repo
    credential_id = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": "t", "expires_at": 2_000_000_000})
    # 模拟升级前的行：派生列全被清成 NULL
    db.connect().execute(
        "UPDATE credentials SET refreshable = NULL, token_expires_at = NULL, "
        "token_issued_at = NULL WHERE id = ?", (credential_id,))
    db.connect().commit()
    row = next(item for item in credentials.list_all() if item["id"] == credential_id)
    assert row["refreshable"] == 1
    assert tuple(db.connect().execute(
        "SELECT token_expires_at, refreshable FROM credentials WHERE id = ?",
        (credential_id,)).fetchone()) == (None, None)
    assert credentials.backfill_token_columns() == 1
    assert tuple(db.connect().execute(
        "SELECT token_expires_at, refreshable FROM credentials WHERE id = ?",
        (credential_id,)).fetchone()) == (2_000_000_000, 1)


def test_refreshable_legacy_row_undecryptable_is_skipped(repo):
    """老库行解不开时不能崩：标记保持 None（不展示），列表照常返回。"""
    credentials, db = repo
    credential_id = credentials.add(
        provider="codebuddy",
        credential_data={"bearer_token": "t", "expires_at": 2_000_000_000})
    db.connect().execute(
        "UPDATE credentials SET refreshable = NULL, token_expires_at = NULL, "
        "token_issued_at = NULL, data_enc = ? WHERE id = ?",
        (b"not-a-fernet-token", credential_id))
    db.connect().commit()
    row = next(item for item in credentials.list_all() if item["id"] == credential_id)
    assert row["refreshable"] is None


def test_candidates_regex_blacklist_and_glob_whitelist(repo):
    """账号级白名单 glob + 黑名单 re: 混排：选号结果稳定。"""
    credentials, _db = repo
    cid = _add(credentials)
    assert credentials.apply_credential_edit(
        cid, allowed_models="gpt-*,glm-*",
        blocked_models="glm-5.3, re:^gpt-4(o|1)$") is not None
    for order in ("gpt-4o", "gpt-41", "glm-5.3"):
        assert credentials.candidates(model=order) == []
    assert {c.credential_id for c in credentials.candidates(model="gpt-4-turbo")} == {cid}
    assert {c.credential_id for c in credentials.candidates(model="glm-5")} == {cid}
