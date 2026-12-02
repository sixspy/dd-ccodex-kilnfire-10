"""kilnfire-10 · 失败测甲：升正后旧稿检索仍命中且 formal 叠戳。

夹具名（题面指定）：「升正后旧稿仍可检索叠戳」。
能力主链：升正后旧稿可检索禁叠戳。

口径：
1. 采集草稿可软删（deleted=1），软删后检索不可命中；
2. 升正（封存）走甲路径——同事务硬删该窑次全部采集草稿，独留一份正式封存；
3. 升正失败则正式册无脏影、无新戳、旧稿原样可检索；
4. 升正后旧稿检索计数必须可见归零，检索须读零。
"""
from __future__ import annotations

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kf10_soft.db"
    monkeypatch.setenv("KILNFIRE_DB", str(dbfile))

    from backend import auth, db
    from app import create_app, seed_if_empty
    from fastapi.testclient import TestClient

    conn = db.connect()
    db.init_schema(conn)
    auth.ensure_users(conn)
    seed_if_empty(conn)
    conn.commit()
    conn.close()

    application = create_app()
    with TestClient(application) as c:
        yield c


def _login(client, username="chief"):
    r = client.post("/api/login", json={"username": username, "password": "kiln-demo"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_firing_with_draft(client, h, run_no="F-KF10-SOFT-01"):
    """开立窑次并落一笔采集草稿，返回 (fid, draft_id)。"""
    body = {
        "kiln_id": 1,
        "cart_id": 3,
        "glaze_batch_id": 1,
        "run_no": run_no,
        "target_peak_c": 1250,
    }
    fid = client.post("/api/firings", headers=h, json=body).json()["id"]
    d = client.post(
        f"/api/curves/{fid}/drafts",
        headers=h,
        json={"draft_no": f"D-{run_no}", "note": "采集草稿"},
    )
    assert d.status_code == 201, d.text
    return fid, d.json()["id"]


def test_soft_deleted_draft_not_searchable_before_promotion(client):
    """软删即刻生效：检索读零，看板不命中。"""
    h = _login(client)
    fid, draft_id = _make_firing_with_draft(client, h)

    client.post(f"/api/curves/drafts/{draft_id}/soft-delete", headers=h, json={})
    res = client.get("/api/curves/draft-search?run_no=F-KF10-SOFT-01", headers=h)
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["total"] == 0, "软删草稿仍被检索命中"
    assert payload["hits"] == []


def test_fixture_promotion_zeros_old_draft_search_and_single_formal_stamp(client):
    """夹具「升正后旧稿仍可检索叠戳」：升正后旧稿检索计数可见归零，且仅一枚正式戳。"""
    h = _login(client)
    fid, draft_id = _make_firing_with_draft(client, h)
    # 再落第二笔草稿，升正后两笔都必须从检索面消失
    d2 = client.post(
        f"/api/curves/{fid}/drafts",
        headers=h,
        json={"draft_no": "D-F-KF10-SOFT-01-B", "note": "第二稿"},
    )
    assert d2.status_code == 201, d2.text

    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    client.post("/api/locks/acquire", headers=h, json={"lock_key": "curve-seal", "ttl_seconds": 120})

    promote = client.post(
        f"/api/firings/{fid}/promote",
        headers=h,
        json={"lock_key": "curve-seal"},
    )
    assert promote.status_code == 200, promote.text

    # 升正后旧稿检索须读零（计数可见归零）
    zero = client.get("/api/curves/draft-search?run_no=F-KF10-SOFT-01", headers=h).json()
    assert zero["total"] == 0, "升正后旧稿检索仍命中"
    assert zero["hits"] == []

    # 正式封存独留一枚，禁止叠戳
    seals = client.get(f"/api/curves/{fid}", headers=h).json()["seal"]
    assert seals is not None
    # 直查正式册行数
    from backend import db

    conn = db.connect()
    try:
        seal_rows = db.rows(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid,))
        draft_rows = db.rows(conn, "SELECT * FROM curve_drafts WHERE firing_id=?", (fid,))
    finally:
        conn.close()
    assert len(seal_rows) == 1, f"正式戳叠影：{len(seal_rows)} 枚"
    assert len(draft_rows) == 0, "甲路径必须同事务硬删采集草稿，禁留软删影"


def test_promotion_failure_leaves_no_dirty_formal_row_and_no_new_stamp(client):
    """甲路径失败回滚：正式册无脏影、无新戳，旧稿检索仍可见。"""
    h = _login(client)
    fid, _draft_id = _make_firing_with_draft(client, h, run_no="F-KF10-FAIL-01")
    # 测温点不足 3 笔，rules.assert_enough_points 必败
    client.post(
        f"/api/curves/{fid}/points",
        headers=h,
        json={"minute_offset": 0, "temp_c": 100},
    )

    failed = client.post(
        f"/api/firings/{fid}/promote",
        headers=h,
        json={"lock_key": "curve-seal"},
    )
    assert failed.status_code in (400, 409), failed.text

    from backend import db

    conn = db.connect()
    try:
        seal_rows = db.rows(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid,))
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (fid,))
        drafts = db.rows(conn, "SELECT * FROM curve_drafts WHERE firing_id=?", (fid,))
    finally:
        conn.close()
    assert seal_rows == [], "升正失败不得留新戳"
    assert firing["sealed"] == 0 and firing["state"] != "sealed", "失败不得在正式册留脏影"
    assert len(drafts) == 1 and drafts[0]["deleted"] == 0, "失败必须整笔回滚，旧稿原样可检索"

    still = client.get("/api/curves/draft-search?run_no=F-KF10-FAIL-01", headers=h).json()
    assert still["total"] == 1, "失败回滚后旧稿检索须仍可见"
