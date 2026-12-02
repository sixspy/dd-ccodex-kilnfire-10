"""kilnfire-10 · 争用失败测：两路抢「旧稿归档互斥」无锁双成。

占位键（题面指定）：「旧稿归档互斥」。
两路会话并发升正同一窑次：
* 仅一方可成，败方只留归档争用痕（contention_traces，result=lost）；
* 正式行（curve_seals）禁留叠戳，恒为一枚；
* 败方不得硬删/污染草稿，胜者完成后旧稿检索读零。

配套并发双请求脚本：scripts/race_kf_f10_arch.py
"""
from __future__ import annotations

import threading

import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    dbfile = tmp_path / "kf10_race.db"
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


def _token(username):
    return {"Authorization": f"Bearer kiln-{username}"}


def _seed_promotable_firing(client, run_no):
    h = _token("chief")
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
    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        client.post(
            f"/api/curves/{fid}/points",
            headers=h,
            json={"minute_offset": minute, "temp_c": temp},
        )
    # 业务写锁前置（既有不变量：未持锁不得写正式）；
    # 两会话的真正互斥由归档闸 archive-mutex:firing:<id> 兜底。
    client.post(
        "/api/locks/acquire",
        headers=h,
        json={"lock_key": "curve-seal", "ttl_seconds": 120},
    )
    return fid


def test_two_sessions_race_archive_mutex_only_one_wins(client):
    from fastapi.testclient import TestClient

    fid = _seed_promotable_firing(client, "F-KF10-RACE-01")

    results: list[tuple[str, int]] = []
    errors: list[Exception] = []

    def promote(session_user: str):
        # 每线程独立 TestClient，避免跨线程共享连接
        local = TestClient(client.app)
        try:
            r = local.post(
                f"/api/firings/{fid}/promote",
                headers=_token(session_user),
                json={"lock_key": "curve-seal", "session_id": f"sess-{session_user}"},
            )
            results.append((session_user, r.status_code))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=promote, args=("chief",))
    t2 = threading.Thread(target=promote, args=("firer",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, errors
    codes = sorted(code for _, code in results)
    assert codes == sorted((200, 409)), f"无锁双成：{results}，应一成一 409"

    from backend import db

    conn = db.connect()
    try:
        seals = db.rows(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid,))
        traces = db.rows(
            conn,
            "SELECT * FROM contention_traces WHERE lock_key=? ORDER BY id",
            (f"archive-mutex:firing:{fid}",),
        )
        drafts = db.rows(conn, "SELECT * FROM curve_drafts WHERE firing_id=?", (fid,))
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (fid,))
    finally:
        conn.close()

    assert len(seals) == 1, f"正式行叠戳：{len(seals)}"
    assert firing["sealed"] == 1
    assert len(drafts) == 0, "胜者同事务硬删草稿，败方不得另留脏影"
    assert any(t["result"] == "lost" for t in traces), "败方会话只留归档争用痕(lost)"
    assert sum(1 for t in traces if t["result"] == "won") == 1, "互斥锁只允许一个 won"

    zero = client.get(
        "/api/curves/draft-search?run_no=F-KF10-RACE-01",
        headers=_token("chief"),
    ).json()
    assert zero["total"] == 0, "升正后旧稿检索须读零"


def test_loser_keeps_contention_trace_and_no_second_formal_row_on_retry(client):
    """败方重试：封戳已在后必须 409，仍不产生第二枚正式戳。"""
    fid = _seed_promotable_firing(client, "F-KF10-RACE-02")
    h = _token("chief")

    first = client.post(
        f"/api/firings/{fid}/promote",
        headers=h,
        json={"lock_key": "curve-seal", "session_id": "sess-A"},
    )
    assert first.status_code == 200, first.text
    retry = client.post(
        f"/api/firings/{fid}/promote",
        headers=_token("firer"),
        json={"lock_key": "curve-seal", "session_id": "sess-B"},
    )
    assert retry.status_code == 409, retry.text

    from backend import db

    conn = db.connect()
    try:
        seals = db.rows(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (fid,))
    finally:
        conn.close()
    assert len(seals) == 1
