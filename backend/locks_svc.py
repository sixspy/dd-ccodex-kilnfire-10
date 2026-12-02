"""窑次写口争用锁。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend import auth, db

router = APIRouter(prefix="/api/locks", tags=["locks"])


class AcquireIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 120


@router.get("")
def list_locks(_user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        return {
            "holders": db.rows(conn, "SELECT * FROM lock_holders"),
            "traces": db.rows(conn, "SELECT * FROM contention_traces ORDER BY id DESC LIMIT 50"),
        }
    finally:
        conn.close()


@router.post("/acquire")
def acquire(body: AcquireIn, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        now = datetime.now(timezone.utc)
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (body.lock_key,))
        if holder and holder["holder"] != user["username"]:
            exp = holder.get("expires_at")
            if exp and datetime.fromisoformat(exp) > now:
                conn.execute(
                    "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
                    (body.lock_key, user["username"], "lost", now.isoformat()),
                )
                conn.commit()
                raise HTTPException(status_code=409, detail="锁被占用")
        gen = (holder["generation"] + 1) if holder else 1
        expires = (now + timedelta(seconds=body.ttl_seconds)).isoformat()
        conn.execute(
            """
            INSERT INTO lock_holders(lock_key, holder, generation, expires_at)
            VALUES (?,?,?,?)
            ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
              generation=excluded.generation, expires_at=excluded.expires_at
            """,
            (body.lock_key, user["username"], gen, expires),
        )
        conn.execute(
            "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
            (body.lock_key, user["username"], "won", now.isoformat()),
        )
        conn.commit()
        return {"lock_key": body.lock_key, "holder": user["username"], "generation": gen, "expires_at": expires}
    finally:
        conn.close()


@router.post("/release")
def release(lock_key: str, user=Depends(auth.current_user)):
    conn = db.connect()
    try:
        holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
        if not holder:
            return {"ok": True}
        if holder["holder"] != user["username"]:
            raise HTTPException(status_code=403, detail="非持锁人")
        conn.execute("DELETE FROM lock_holders WHERE lock_key=?", (lock_key,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def require_holder(conn, lock_key: str, username: str) -> dict:
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
    if not holder or holder["holder"] != username:
        raise HTTPException(status_code=409, detail="未持锁不得写正式")
    return holder


def require_active_lock(conn, lock_key: str) -> dict:
    """守门闸：业务写锁存在且未过期即可，不局限持有人。

    用于升正——多会话须能进入归档互斥闸正面对决，故只验证锁有效，
    持有人身份的强一致由归档互斥键按窑次保证。
    """
    now = datetime.now(timezone.utc)
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
    if not holder:
        raise HTTPException(status_code=409, detail="未持锁不得写正式")
    exp = holder.get("expires_at")
    if exp and datetime.fromisoformat(exp) <= now:
        raise HTTPException(status_code=409, detail="业务写锁已过期，请重新持锁")
    return holder


# kilnfire-10 · 占位键「旧稿归档互斥」。键按窑次分区，两写口共用同一互斥。
ARCHIVE_MUTEX_PREFIX = "archive-mutex:firing:"


class ArchiveContention(HTTPException):
    """归档互斥败方：带显式标记，供升正事务托管识别并保住 lost 争用痕。"""

    def __init__(self, detail: str):
        super().__init__(status_code=409, detail=detail)
        self.is_archive_contention = True


def is_archive_contention(exc: Exception) -> bool:
    return getattr(exc, "is_archive_contention", False) is True


def archive_mutex_key(firing_id: int) -> str:
    return f"{ARCHIVE_MUTEX_PREFIX}{firing_id}"


def acquire_archive_mutex(conn, firing_id: int, username: str) -> dict:
    """升正归档闸：同窑次同刻仅一个会话可持。

    依赖外层 run_promotion 的 BEGIN IMMEDIATE 串行化——读 holder 与插 won 在
    同一立即写事务内，败方不可能再读到空键而双成。
    败方写 contention_traces(result=lost) 后抛 ArchiveContention(409)；
    该痕由升正事务托管识别并提交保住，函数自身不提交。
    """
    lock_key = archive_mutex_key(firing_id)
    now = datetime.now(timezone.utc)
    holder = db.one(conn, "SELECT * FROM lock_holders WHERE lock_key=?", (lock_key,))
    if holder:
        exp = holder.get("expires_at")
        if exp and datetime.fromisoformat(exp) > now:
            conn.execute(
                "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
                (lock_key, username, "lost", now.isoformat()),
            )
            raise ArchiveContention("旧稿归档互斥：另一会话正在升正，本次只留争用痕")
    gen = (holder["generation"] + 1) if holder else 1
    expires = (now + timedelta(seconds=120)).isoformat()
    conn.execute(
        """
        INSERT INTO lock_holders(lock_key, holder, generation, expires_at)
        VALUES (?,?,?,?)
        ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
          generation=excluded.generation, expires_at=excluded.expires_at
        """,
        (lock_key, username, gen, expires),
    )
    conn.execute(
        "INSERT INTO contention_traces(lock_key, actor, result, created_at) VALUES (?,?,?,?)",
        (lock_key, username, "won", now.isoformat()),
    )
    return {"lock_key": lock_key, "holder": username, "generation": gen, "expires_at": expires}


def release_archive_mutex(conn, firing_id: int) -> None:
    """升正事务终结即清键，后续会话可正常再争（已封存则由业务闸挡 409）。"""
    conn.execute(
        "DELETE FROM lock_holders WHERE lock_key=?",
        (archive_mutex_key(firing_id),),
    )
