#!/usr/bin/env python3
"""kilnfire-10 · 并发双请求脚本 race_kf_f10_arch。

两路会话（chief / firer）同时对同一窑次发起升正，抢占占位键
「旧稿归档互斥」(archive-mutex:firing:<id>)。

用法（对现网本地库，默认 http://127.0.0.1:12640）：
    KILNFIRE_BASE_URL=http://127.0.0.1:12640 python3 scripts/race_kf_f10_arch.py

退出码：
    0 —— 一成一败，正式戳仅一枚，无锁双成未发生
    2 —— 两路双成 / 叠戳，事故复现
仅用标准库，避免向被测环境注入第三方依赖。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
import uuid

BASE_URL = os.environ.get("KILNFIRE_BASE_URL", "http://127.0.0.1:12640").rstrip("/")
PASSWORD = "kiln-demo"


def _request(method: str, path: str, token: str | None = None, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE_URL + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        except json.JSONDecodeError:
            payload = {}
        return exc.code, payload


def login(username: str) -> str:
    code, body = _request("POST", "/api/login", body={"username": username, "password": PASSWORD})
    if code != 200:
        raise RuntimeError(f"登录失败 {username}: {code} {body}")
    return body["token"]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def main() -> int:
    chief = login("chief")
    firer = login("firer")

    run_no = f"F-RACE-{uuid.uuid4().hex[:8]}"
    code, body = _request(
        "POST",
        "/api/firings",
        chief,
        {"kiln_id": 1, "cart_id": 3, "glaze_batch_id": 1, "run_no": run_no, "target_peak_c": 1250},
    )
    if code != 200:
        print(f"开立窑次失败: {code} {body}", file=sys.stderr)
        return 3
    fid = body["id"]

    code, body = _request("POST", f"/api/curves/{fid}/drafts", chief, {"draft_no": f"D-{run_no}"})
    if code != 201:
        print(f"采集草稿创建失败: {code} {body}", file=sys.stderr)
        return 3
    for minute, temp in [(0, 30), (60, 500), (180, 1250)]:
        _request(
            "POST",
            f"/api/curves/{fid}/points",
            chief,
            {"minute_offset": minute, "temp_c": temp},
        )
    # 业务写锁前置（既有不变量：未持有效锁不得写正式）；
    # 两会话的真正互斥由归档闸 archive-mutex:firing:<id> 兜底。
    code, body = _request(
        "POST", "/api/locks/acquire", chief, {"lock_key": "curve-seal", "ttl_seconds": 120}
    )
    if code != 200:
        print(f"业务写锁获取失败: {code} {body}", file=sys.stderr)
        return 3

    outcomes: list[tuple[str, int]] = []
    barrier = threading.Barrier(2)

    def race(username: str, token: str) -> None:
        # 透传 header 需自走 urllib，这里复用 _request 的 Bearer 即会话身份
        barrier.wait()
        code, body = _request(
            "POST",
            f"/api/firings/{fid}/promote",
            token,
            {"lock_key": "curve-seal", "session_id": f"sess-{username}"},
        )
        outcomes.append((username, code))

    t1 = threading.Thread(target=race, args=("chief", chief))
    t2 = threading.Thread(target=race, args=("firer", firer))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    _, curve = _request("GET", f"/api/curves/{fid}", chief)
    seal_count = 0 if curve.get("seal") is None else 1
    _, search = _request("GET", f"/api/curves/draft-search?run_no=" + run_no, chief)
    _, locks = _request("GET", "/api/locks", chief)
    traces = [t for t in locks.get("traces", []) if t.get("lock_key") == f"archive-mutex:firing:{fid}"]

    print(f"竞态结果: {sorted(outcomes)}")
    print(f"正式戳数: {seal_count} | 旧稿检索计数: {search.get('total')} | 争用痕: {traces}")

    codes = sorted(c for _, c in outcomes)
    double_win = codes != [200, 409] or seal_count != 1 or search.get("total") != 0
    if double_win:
        print("事故复现：两路抢「旧稿归档互斥」无锁双成或正式叠戳", file=sys.stderr)
        return 2
    print("互斥成立：一成一败，旧稿检索读零，正式戳独一枚。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
