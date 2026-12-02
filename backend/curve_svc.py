"""测温曲线采集与封存。封存后禁改点（正式路径）；影子路径另表。"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend import auth, db
from backend import locks_svc, stubs_thermo
from backend import rules

router = APIRouter(prefix="/api/curves", tags=["curves"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def count_live_drafts(conn, firing_id: int) -> int:
    """未软删、未升正硬删的采集草稿数；检索/对账统一读这里。"""
    row = db.one(
        conn,
        "SELECT COUNT(*) AS c FROM curve_drafts WHERE firing_id=? AND deleted=0",
        (firing_id,),
    )
    return int(row["c"]) if row else 0


class PointIn(BaseModel):
    minute_offset: int = Field(ge=0, le=72 * 60)
    temp_c: float = Field(gt=0, lt=1600)
    use_stub: bool = False


class SealIn(BaseModel):
    lock_key: str = "curve-seal"


class ShadowEditIn(BaseModel):
    minute_offset: int
    temp_c: float


class DraftIn(BaseModel):
    draft_no: str = Field(min_length=1, max_length=64)
    note: str = ""


class PromoteIn(BaseModel):
    # 业务写锁（curve-seal）+ 会话标识；归档互斥由服务端按窑次强制，双写口共用。
    lock_key: str = "curve-seal"
    session_id: str | None = None


@router.get("/draft-search")
def search_drafts(run_no: str = "", draft_no: str = "", _user=Depends(auth.current_user)):
    """旧稿检索口：只命中 deleted=0 的草稿；软删稿与升正硬删稿一律读零。

    升正后该窑次草稿已被同事务硬删，故检索计数可见归零。
    静态路由，必须声明在动态 GET /{firing_id} 之前，否则会被吞。
    """
    conn = db.connect()
    try:
        sql = [
            "SELECT d.*, f.run_no AS firing_run_no",
            "FROM curve_drafts d JOIN firings f ON f.id=d.firing_id",
            "WHERE d.deleted=0",
        ]
        args: list = []
        if run_no:
            sql.append("AND f.run_no LIKE ?")
            args.append(f"%{run_no}%")
        if draft_no:
            sql.append("AND d.draft_no LIKE ?")
            args.append(f"%{draft_no}%")
        sql.append("ORDER BY d.id DESC")
        hits = db.rows(conn, " ".join(sql), tuple(args))
        return {"total": len(hits), "hits": hits}
    finally:
        conn.close()


@router.get("/{firing_id}")
def get_curve(firing_id: int, _user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        points = db.rows(
            conn,
            "SELECT * FROM curve_points WHERE firing_id=? ORDER BY minute_offset",
            (firing_id,),
        )
        seal = db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (firing_id,))
        shadows = db.rows(
            conn,
            "SELECT * FROM shadow_curve_edits WHERE firing_id=? ORDER BY id DESC",
            (firing_id,),
        )
        return {"firing": firing, "points": points, "seal": seal, "shadow_edits": shadows}
    finally:
        conn.close()


@router.post("/{firing_id}/points")
def add_point(firing_id: int, body: PointIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if firing["sealed"]:
            raise HTTPException(status_code=409, detail="曲线已封存，正式点禁止改写")
        temp = body.temp_c
        source = "manual"
        if body.use_stub:
            if not stubs_thermo.is_connected(conn):
                raise HTTPException(status_code=409, detail="测温仪空桩未接通，禁止用缓存顶替")
            thermo = db.one(conn, "SELECT * FROM stub_thermo WHERE id=1")
            if thermo and thermo["last_temp_c"] is not None:
                temp = float(thermo["last_temp_c"])
                source = "thermo_stub"
        conn.execute(
            """
            INSERT INTO curve_points(firing_id, minute_offset, temp_c, source)
            VALUES (?,?,?,?)
            ON CONFLICT(firing_id, minute_offset) DO UPDATE SET temp_c=excluded.temp_c, source=excluded.source
            """,
            (firing_id, body.minute_offset, temp, source),
        )
        db.audit(
            conn,
            user["username"],
            "curve.point",
            f"firing:{firing_id}",
            {"minute": body.minute_offset, "temp": temp, "source": source},
        )
        conn.commit()
        return {"ok": True, "temp_c": temp, "source": source}
    finally:
        conn.close()


@router.post("/{firing_id}/drafts", status_code=201)
def add_draft(firing_id: int, body: DraftIn, user=Depends(auth.current_user)):
    """采集草稿写口：仅入 curve_drafts，未升正前可检索、可软删。"""
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if firing["sealed"]:
            raise HTTPException(status_code=409, detail="窑次已升正，禁止再落采集草稿")
        try:
            cur = conn.execute(
                "INSERT INTO curve_drafts(firing_id, draft_no, note, deleted, created_at) VALUES (?,?,?,0,?)",
                (firing_id, body.draft_no, body.note, _now()),
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"草稿号冲突: {exc}") from exc
        draft_id = cur.lastrowid
        db.audit(
            conn,
            user["username"],
            "curve.draft.create",
            f"firing:{firing_id}",
            {"draft_id": draft_id, "draft_no": body.draft_no},
        )
        conn.commit()
        return db.one(conn, "SELECT * FROM curve_drafts WHERE id=?", (draft_id,))
    finally:
        conn.close()


@router.post("/drafts/{draft_id}/soft-delete")
def soft_delete_draft(draft_id: int, user=Depends(auth.current_user)):
    """软删：置 deleted=1，立即从检索/对账命中面消失（不物理删，留痕）。"""
    conn = db.connect()
    try:
        draft = db.one(conn, "SELECT * FROM curve_drafts WHERE id=?", (draft_id,))
        if not draft:
            raise HTTPException(status_code=404, detail="草稿不存在")
        conn.execute("UPDATE curve_drafts SET deleted=1 WHERE id=?", (draft_id,))
        db.audit(
            conn,
            user["username"],
            "curve.draft.soft_delete",
            f"firing:{draft['firing_id']}",
            {"draft_id": draft_id},
        )
        conn.commit()
        return {"ok": True, "id": draft_id, "deleted": 1}
    finally:
        conn.close()


@router.get("/{firing_id}/reconcile")
def reconcile(firing_id: int, _user=Depends(auth.current_user)):
    """对账口：旧稿检索命中数与正式戳真实行数并陈，撕裂即报 mirage 假绿。

    曲线页/看板禁在 draft_hits>0 时映单正式绿。
    """
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        draft_hits = count_live_drafts(conn, firing_id)
        seal_rows = db.rows(
            conn, "SELECT * FROM curve_seals WHERE firing_id=?", (firing_id,)
        )
        stamp_count = len(seal_rows)
        search_zero = draft_hits == 0
        # 假绿(mirage)口径：
        #  - 旧稿检索未归零却映单正式（撕裂）；
        #  - 正式戳叠影（>1）；
        #  - 旧稿仍可检索（未归零）本身即禁映绿，曲线页须显红。
        mirage = (not search_zero) or stamp_count > 1 or (draft_hits > 0 and stamp_count > 0)
        green = search_zero and stamp_count == 1
        return {
            "firing_id": firing_id,
            "draft_hits": draft_hits,
            "formal_stamp_count": stamp_count,
            "search_zero": search_zero,
            "mirage": mirage,
            "green": green,
        }
    finally:
        conn.close()


@contextmanager
def promotion_transaction(conn, firing_id: int):
    """升正事务托管（入口已 BEGIN IMMEDIATE 拿到写锁）。

    成功：提交正式写。归档互斥键保留（TTL 120s 自然到期），使并发败方仍能进闸
          对决并留 lost 争用痕，而非在更早的 sealed 检查被无声挡回。
    失败：归档争用(409)先把败方 lost 痕提交保住；其它失败整体回滚，正式册无脏影。
    """
    try:
        yield
        conn.commit()
    except HTTPException as exc:
        if locks_svc.is_archive_contention(exc):
            # 败方：lost 争用痕在当前写事务内，提交保痕；正式写尚未发生，无脏影。
            conn.commit()
        else:
            conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise


def promote_firing_curve(conn, firing_id: int, user: dict, lock_key: str) -> dict:
    """唯一升正写口（甲路径）：持业务锁 + 归档互斥 + 同事务硬删草稿、独留正式戳。

    本函数不自行提交；调用方须经 run_promotion（BEGIN IMMEDIATE + 事务托管）。
    任一步失败整体回滚——正式册无脏影、无新戳，旧稿原样可检索。
    curve_svc 与 kiln_svc 两闸共用本函数，禁止第二条升正写路。
    外置测温仪空桩(stubs_thermo)不参与本裁决，仅采集加点时把关。
    """
    # 闸二先于 sealed 检查取「旧稿归档互斥」：并发败方在此进闸、留 lost 痕后 409，
    # 不会因胜方先提交 sealed=1 而被静默挡回、丢争用痕。依赖外层 BEGIN IMMEDIATE 串行。
    locks_svc.acquire_archive_mutex(conn, firing_id, user["username"])

    firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
    if not firing:
        raise HTTPException(status_code=404, detail="窑次不存在")
    if firing["sealed"]:
        raise HTTPException(status_code=409, detail="已封存，禁止重复升正叠戳")

    # 闸一（守门）：业务写锁须存在且未过期，确保升正走持锁正式通道，影子写不得升正。
    locks_svc.require_active_lock(conn, lock_key)

    points = db.rows(
        conn,
        "SELECT * FROM curve_points WHERE firing_id=? ORDER BY minute_offset",
        (firing_id,),
    )
    try:
        rules.assert_enough_points(points, 3)
        rules.assert_points_monotonic_time(points)
    except rules.RuleError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    peak = max(p["temp_c"] for p in points)
    blob = json.dumps([(p["minute_offset"], p["temp_c"]) for p in points], ensure_ascii=False)
    token = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]
    now = _now()
    # 甲路径：同事务物理硬删该窑次全部采集草稿（含软删稿），不留软删影
    conn.execute("DELETE FROM curve_drafts WHERE firing_id=?", (firing_id,))
    conn.execute(
        """
        INSERT INTO curve_seals(firing_id, seal_token, point_count, peak_c, sealed_by, sealed_at)
        VALUES (?,?,?,?,?,?)
        """,
        (firing_id, token, len(points), peak, user["username"], now),
    )
    conn.execute(
        "UPDATE firings SET sealed=1, sealed_at=?, state='sealed' WHERE id=?",
        (now, firing_id),
    )
    db.audit(
        conn,
        user["username"],
        "curve.promote",
        f"firing:{firing_id}",
        {"token": token, "peak": peak, "path": "A-in-tx-hard-delete"},
    )
    return db.one(conn, "SELECT * FROM curve_seals WHERE firing_id=?", (firing_id,))


def run_promotion(conn, firing_id: int, user: dict, lock_key: str) -> dict:
    """两写口（curve_svc.seal / firing_svc.promote）共用的单一升正执行体。

    入口即 BEGIN IMMEDIATE：在数据库层串行化同窑次并发升正，从根上杜绝无锁双成。
    """
    db.begin_immediate(conn)
    with promotion_transaction(conn, firing_id):
        return promote_firing_curve(conn, firing_id, user, lock_key)


@router.post("/{firing_id}/seal")
def seal_curve(firing_id: int, body: SealIn, user=Depends(auth.current_user)):
    """甲路径路由：与 /api/firings/{id}/promote 共用唯一升正闸，禁双轨。"""
    conn = db.connect()
    try:
        return run_promotion(conn, firing_id, user, body.lock_key)
    finally:
        conn.close()


@router.post("/{firing_id}/shadow-edit")
def shadow_edit(firing_id: int, body: ShadowEditIn, user=Depends(auth.current_user)):
    """乙路径：封存后改点只进影子表，正式曲线不动。"""
    conn = db.connect()
    try:
        firing = db.one(conn, "SELECT * FROM firings WHERE id=?", (firing_id,))
        if not firing:
            raise HTTPException(status_code=404, detail="窑次不存在")
        if not firing["sealed"]:
            raise HTTPException(status_code=400, detail="未封存请走正式加点")
        payload = body.model_dump()
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            "INSERT INTO shadow_curve_edits(firing_id, payload, created_at, status) VALUES (?,?,?,?)",
            (firing_id, json.dumps(payload, ensure_ascii=False), now, "pending"),
        )
        db.audit(conn, user["username"], "curve.shadow", f"firing:{firing_id}", payload)
        conn.commit()
        return {"shadow_id": cur.lastrowid, "status": "pending"}
    finally:
        conn.close()
