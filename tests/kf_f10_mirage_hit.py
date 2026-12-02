"""kilnfire-10 · 失败测乙：测温曲线页把旧稿检索命中映成单正式假绿。

叠影撕裂的表现：检索面仍命中旧采集草稿（甚至软删稿），页面/对账接口却只回
一枚「单正式」绿标，看板与曲线页据此显示假绿。

本测试钉死对账口径——
* draft_hits 必须只数未软删且未升正硬删的草稿；
* formal_stamp_count 必须等于正式册真实戳数，禁止用布尔单绿掩盖；
* 旧稿检索未归零时，mirage（假绿）必须显式告警，curve 页禁映单正式假绿。
"""
from __future__ import annotations

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kf10_mirage.db"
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


def _draft_firing(client, h, run_no):
    fid = client.post(
        "/api/firings",
        headers=h,
        json={
            "kiln_id": 1,
            "cart_id": 3,
            "glaze_batch_id": 1,
            "run_no": run_no,
            "target_peak_c": 1250,
        },
    ).json()["id"]
    d = client.post(
        f"/api/curves/{fid}/drafts",
        headers=h,
        json={"draft_no": f"D-{run_no}"},
    )
    assert d.status_code == 201, d.text
    return fid, d.json()["id"]


def test_reconcile_reflects_draft_hit_without_fake_single_formal_green(client):
    """未升正窑次：草稿检索有命中时，对账不得报「单正式绿」。"""
    h = _login(client)
    fid, _draft_id = _draft_firing(client, h, "F-KF10-MIRAGE-01")

    rec = client.get(f"/api/curves/{fid}/reconcile", headers=h)
    assert rec.status_code == 200, rec.text
    body = rec.json()
    assert body["draft_hits"] >= 1, "草稿检索命中须如实计入"
    assert body["formal_stamp_count"] == 0, "无正式戳不得映绿"
    assert body["mirage"] is True, "旧稿仍可检索却显示单正式 = 假绿，必须标红"


def test_reconcile_green_only_after_draft_search_zero_and_exactly_one_stamp(client):
    """升正完成：旧稿检索归零且正式戳恰一枚，才允许绿。"""
    h = _login(client)
    fid, _draft_id = _draft_firing(client, h, "F-KF10-MIRAGE-02")
    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    client.post("/api/locks/acquire", headers=h, json={"lock_key": "curve-seal", "ttl_seconds": 120})
    promoted = client.post(
        f"/api/firings/{fid}/promote",
        headers=h,
        json={"lock_key": "curve-seal"},
    )
    assert promoted.status_code == 200, promoted.text

    rec = client.get(f"/api/curves/{fid}/reconcile", headers=h).json()
    assert rec["draft_hits"] == 0, "升正后旧稿检索计数必须归零"
    assert rec["formal_stamp_count"] == 1, "正式册独留一枚戳"
    assert rec["mirage"] is False, "归零 + 单戳方可显绿"
    assert rec["search_zero"] is True


def test_soft_deleted_draft_not_counted_as_hit(client):
    """软删稿不得被对账/检索映成命中（堵软删检索漏）。"""
    h = _login(client)
    fid, draft_id = _draft_firing(client, h, "F-KF10-MIRAGE-03")
    client.post(f"/api/curves/drafts/{draft_id}/soft-delete", headers=h, json={})

    rec = client.get(f"/api/curves/{fid}/reconcile", headers=h).json()
    assert rec["draft_hits"] == 0, "软删稿不得命中"
    search = client.get("/api/curves/draft-search?run_no=F-KF10-MIRAGE-03", headers=h).json()
    assert search["total"] == 0
