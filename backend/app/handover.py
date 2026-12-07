"""夜班批次交班领域模块。

接收端原本只能逐站登记，本模块补上夜班长一次交接多个在途站点的能力：

* 一个交班批次包含多个站点，逐站办理、逐站签收，回执可按原批次号恢复重送；
* 同一时刻同一站点只有一个持有人（旧班或新班互斥），靠 SQLite 事务保证；
* 续约请求先落库与交班先落库两种次序都成立，旧班一份「已送达但结果未明」的
  续约只能按原请求号核对，不能借查询再延一次，也不能覆盖新班的领取；
* 交班已签收后迟到的旧回执不会改状态，但旧签名与原时刻仍可在审计事件中查到。
"""
from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from os import environ
from typing import Any, Iterator

# 站点级状态
PENDING = "待交班"        # 已登记在批次里，尚未办理
CLAIMED = "新班已领取"    # 新班已签收，持有人是新班
SKIPPED = "无在途跳过"    # 该站没有在途工作，本次不办理
UNCHECKED = "未勾选"      # 夜班长未勾选，保留新班领取资格

# 续约请求状态
RENEW_RECORDED = "已送达"   # 请求已落库，结果未明
RENEW_EFFECTIVE = "已生效"  # 已作用到站点租约
RENEW_SUPERSEDED = "已被交班取代"  # 交班先落库，旧续约不再能延长或覆盖

# 批次状态
BATCH_OPEN = "办理中"
BATCH_DONE = "整批完成"

# 事件类型
EVT_RENEW = "续约登记"
EVT_HANDOVER = "逐站交班"
EVT_SIGN = "新班签收"
EVT_RENEW_CONFIRM = "续约核对"
EVT_RESEND = "整批重送"


class HandoverError(Exception):
    """业务冲突：携带 HTTP 状态码与中文说明。"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _db_path() -> Path:
    return Path(environ.get("HANDOVER_DB", "runtime/handover.sqlite3"))


@contextmanager
def handover_db() -> Iterator[sqlite3.Connection]:
    """开启一个即时事务：整段处理在同一快照内串行化，保证单持有人不变量。"""
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        _create_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS handover_batches (
            id INTEGER PRIMARY KEY,
            batch_no TEXT UNIQUE NOT NULL,
            outgoing_shift TEXT NOT NULL,
            incoming_shift TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS handover_stations (
            id INTEGER PRIMARY KEY,
            batch_id INTEGER NOT NULL,
            station_code TEXT NOT NULL,
            station_name TEXT NOT NULL,
            checked INTEGER NOT NULL,
            has_inflight INTEGER NOT NULL,
            status TEXT NOT NULL,
            holder TEXT,
            old_token TEXT,
            new_token TEXT,
            sign_no TEXT,
            lease_until REAL,
            lease_renew_no TEXT,
            signed_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE(batch_id, station_code),
            FOREIGN KEY(batch_id) REFERENCES handover_batches(id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS renew_requests (
            id INTEGER PRIMARY KEY,
            renew_no TEXT UNIQUE NOT NULL,
            batch_id INTEGER,
            station_id INTEGER,
            station_code TEXT NOT NULL,
            holder TEXT NOT NULL,
            old_token TEXT NOT NULL,
            duration_seconds INTEGER NOT NULL,
            status TEXT NOT NULL,
            requested_at REAL NOT NULL,
            effective_at REAL,
            lease_until REAL,
            note TEXT,
            FOREIGN KEY(batch_id) REFERENCES handover_batches(id),
            FOREIGN KEY(station_id) REFERENCES handover_stations(id)
        )
        """
    )
    # 审计流：任何状态变化都追加一条，迟到回执也留痕，绝不覆盖。
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS handover_events (
            id INTEGER PRIMARY KEY,
            batch_no TEXT,
            station_code TEXT,
            event_type TEXT NOT NULL,
            actor TEXT NOT NULL,
            ref_no TEXT,
            occurred_at REAL NOT NULL,
            recorded_at REAL NOT NULL,
            payload TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_station_lookup "
        "ON handover_stations(batch_id, station_code)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_renew_lookup ON renew_requests(renew_no)"
    )


def _audit(
    conn: sqlite3.Connection,
    event_type: str,
    actor: str,
    *,
    batch_no: str | None = None,
    station_code: str | None = None,
    ref_no: str | None = None,
    occurred_at: float | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    now = time.time()
    conn.execute(
        "INSERT INTO handover_events(batch_no,station_code,event_type,actor,ref_no,"
        "occurred_at,recorded_at,payload) VALUES (?,?,?,?,?,?,?,?)",
        (
            batch_no,
            station_code,
            event_type,
            actor,
            ref_no,
            occurred_at if occurred_at is not None else now,
            now,
            _json(payload or {}),
        ),
    )


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _new_batch_no() -> str:
    return f"HB-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"


def _new_sign_no() -> str:
    return f"SIGN-{uuid.uuid4().hex[:10]}"


def _get_batch(conn: sqlite3.Connection, batch_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM handover_batches WHERE batch_no=?", (batch_no,)
    ).fetchone()
    if row is None:
        raise HandoverError(404, f"交班批次 {batch_no} 不存在")
    return row


def _get_station(
    conn: sqlite3.Connection, batch_id: int, station_code: str
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM handover_stations WHERE batch_id=? AND station_code=?",
        (batch_id, station_code),
    ).fetchone()
    if row is None:
        raise HandoverError(404, f"站点 {station_code} 不在本交班批次内")
    return row


def _remaining_seconds(lease_until: float | None) -> float | None:
    if lease_until is None:
        return None
    return round(max(0.0, lease_until - time.time()), 3)


def _station_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "station_code": row["station_code"],
        "station_name": row["station_name"],
        "checked": bool(row["checked"]),
        "has_inflight": bool(row["has_inflight"]),
        "status": row["status"],
        "holder": row["holder"],
        "sign_no": row["sign_no"],
        "old_token": row["old_token"],
        "new_token": row["new_token"],
        "lease_until": row["lease_until"],
        "lease_remaining_seconds": _remaining_seconds(row["lease_until"]),
        "lease_renew_no": row["lease_renew_no"],
        "signed_at": row["signed_at"],
    }


def _batch_public(conn: sqlite3.Connection, batch: sqlite3.Row) -> dict[str, Any]:
    stations = conn.execute(
        "SELECT * FROM handover_stations WHERE batch_id=? ORDER BY id",
        (batch["id"],),
    ).fetchall()
    counts = {"total": len(stations), CLAIMED: 0, SKIPPED: 0, UNCHECKED: 0, PENDING: 0}
    for st in stations:
        counts[st["status"]] = counts.get(st["status"], 0) + 1
    return {
        "batch_no": batch["batch_no"],
        "outgoing_shift": batch["outgoing_shift"],
        "incoming_shift": batch["incoming_shift"],
        "status": batch["status"],
        "created_at": batch["created_at"],
        "updated_at": batch["updated_at"],
        "stations": [_station_public(st) for st in stations],
        "counts": counts,
    }


# --------------------------------------------------------------------------- #
# 1. 建立交班批次（逐站登记，幂等）
# --------------------------------------------------------------------------- #
def create_batch(
    batch_no: str | None,
    outgoing_shift: str,
    incoming_shift: str,
    stations: list[dict[str, Any]],
) -> dict[str, Any]:
    if not stations:
        raise HandoverError(400, "交班批次至少包含一个站点")
    codes = [str(s.get("station_code", "")).strip() for s in stations]
    if any(not code for code in codes):
        raise HandoverError(400, "每个站点都必须提供 station_code")
    if len(set(codes)) != len(codes):
        raise HandoverError(409, "同一批次内站点编号不能重复")

    with handover_db() as conn:
        if batch_no:
            existing = conn.execute(
                "SELECT * FROM handover_batches WHERE batch_no=?", (batch_no,)
            ).fetchone()
            if existing is not None:
                # 幂等重放：原样返回，不重复建批。
                return _batch_public(conn, existing)
        else:
            batch_no = _new_batch_no()

        now = time.time()
        cur = conn.execute(
            "INSERT INTO handover_batches(batch_no,outgoing_shift,incoming_shift,"
            "status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            (batch_no, outgoing_shift, incoming_shift, BATCH_OPEN, now, now),
        )
        batch_id = cur.lastrowid
        for item in stations:
            conn.execute(
                "INSERT INTO handover_stations(batch_id,station_code,station_name,"
                "checked,has_inflight,status,holder,old_token,lease_until,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id,
                    item["station_code"].strip(),
                    str(item.get("station_name", "")).strip(),
                    1 if item.get("checked", True) else 0,
                    1 if item.get("has_inflight", True) else 0,
                    PENDING,
                    outgoing_shift,
                    item.get("old_token") or f"TOKEN-{uuid.uuid4().hex[:8]}",
                    item.get("lease_until"),
                    now,
                    now,
                ),
            )
        _audit(
            conn,
            "建立交班批次",
            outgoing_shift,
            batch_no=batch_no,
            payload={"stations": codes, "incoming_shift": incoming_shift},
        )
        return _batch_public(conn, _get_batch(conn, batch_no))


# --------------------------------------------------------------------------- #
# 2. 旧班续约（结果未明也先落库），返回续约号供核对
# --------------------------------------------------------------------------- #
def record_renewal(
    renew_no: str | None,
    batch_no: str,
    station_code: str,
    holder: str,
    old_token: str,
    duration_seconds: int,
) -> dict[str, Any]:
    with handover_db() as conn:
        batch = _get_batch(conn, batch_no)
        station = _get_station(conn, batch["id"], station_code)

        if renew_no:
            dup = conn.execute(
                "SELECT * FROM renew_requests WHERE renew_no=?", (renew_no,)
            ).fetchone()
            if dup is not None:
                # 同号重放：核对而非再次延长，直接回原记录。
                return _renew_public(dup)
        else:
            renew_no = f"RENEW-{uuid.uuid4().hex[:10]}"

        # 旧班身份以批次登记的旧班与原始租约令牌为准：交班后 holder 已切换给新班，
        # 但 old_token 不变，因此迟到的旧续约仍能被辨认并正确判定为「被取代」。
        if batch["outgoing_shift"] != holder or station["old_token"] != old_token:
            raise HandoverError(
                409, "续约签名与旧班身份或原租约令牌不符，拒绝续约"
            )

        now = time.time()
        # 交班先落库：站点已被新班领取，旧续约只能登记为「已被取代」，不延长。
        if station["status"] == CLAIMED:
            cur = conn.execute(
                "INSERT INTO renew_requests(renew_no,batch_id,station_id,station_code,"
                "holder,old_token,duration_seconds,status,requested_at,note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    renew_no,
                    batch["id"],
                    station["id"],
                    station_code,
                    holder,
                    old_token,
                    duration_seconds,
                    RENEW_SUPERSEDED,
                    now,
                    "交班已签收，旧班续约不再生效",
                ),
            )
            _audit(
                conn,
                EVT_RENEW,
                holder,
                batch_no=batch_no,
                station_code=station_code,
                ref_no=renew_no,
                payload={"result": RENEW_SUPERSEDED},
            )
            row = conn.execute(
                "SELECT * FROM renew_requests WHERE id=?", (cur.lastrowid,)
            ).fetchone()
            return _renew_public(row)

        # 续约先落库：记为「已送达/结果未明」，同时立即把延长作用到租约，
        # 这样无论服务何时重启，生效事实都已持久化。
        base = max(now, station["lease_until"] or now)
        new_lease = base + duration_seconds
        cur = conn.execute(
            "INSERT INTO renew_requests(renew_no,batch_id,station_id,station_code,"
            "holder,old_token,duration_seconds,status,requested_at,effective_at,lease_until)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                renew_no,
                batch["id"],
                station["id"],
                station_code,
                holder,
                old_token,
                duration_seconds,
                RENEW_EFFECTIVE,
                now,
                now,
                new_lease,
            ),
        )
        conn.execute(
            "UPDATE handover_stations SET lease_until=?,lease_renew_no=?,updated_at=? "
            "WHERE id=?",
            (new_lease, renew_no, now, station["id"]),
        )
        _audit(
            conn,
            EVT_RENEW,
            holder,
            batch_no=batch_no,
            station_code=station_code,
            ref_no=renew_no,
            payload={"result": RENEW_EFFECTIVE, "lease_until": new_lease},
        )
        row = conn.execute(
            "SELECT * FROM renew_requests WHERE id=?", (cur.lastrowid,)
        ).fetchone()
        return _renew_public(row)


def _renew_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "renew_no": row["renew_no"],
        "batch_id": row["batch_id"],
        "station_code": row["station_code"],
        "holder": row["holder"],
        "old_token": row["old_token"],
        "duration_seconds": row["duration_seconds"],
        "status": row["status"],
        "requested_at": row["requested_at"],
        "effective_at": row["effective_at"],
        "lease_until": row["lease_until"],
        "remaining_seconds": _remaining_seconds(row["lease_until"]),
        "note": row["note"],
    }


# --------------------------------------------------------------------------- #
# 3. 逐站交班：新班领取一个站点（单持有人，逐站签收号）
# --------------------------------------------------------------------------- #
def handover_station(
    batch_no: str, station_code: str, incoming_worker: str
) -> dict[str, Any]:
    with handover_db() as conn:
        batch = _get_batch(conn, batch_no)
        station = _get_station(conn, batch["id"], station_code)
        now = time.time()

        if not station["checked"]:
            raise HandoverError(409, f"站点 {station_code} 未勾选，不办理交班，领取资格保留")
        if not station["has_inflight"]:
            # 无在途工作：标记跳过，不发签收号、不转移持有。
            conn.execute(
                "UPDATE handover_stations SET status=?,updated_at=? WHERE id=?",
                (SKIPPED, now, station["id"]),
            )
            _audit(
                conn,
                EVT_HANDOVER,
                incoming_worker,
                batch_no=batch_no,
                station_code=station_code,
                payload={"result": SKIPPED},
            )
            _refresh_batch_status(conn, batch["id"], now)
            return _station_public(_get_station(conn, batch["id"], station_code))

        if station["status"] == CLAIMED:
            # 幂等重放：已被同一新班领取则原样回签收号，不重复发号。
            return _station_public(station)

        new_token = f"NEW-{uuid.uuid4().hex[:12]}"
        sign_no = _new_sign_no()
        # 单持有人切换：旧班 -> 新班，同一行原子更新。
        conn.execute(
            "UPDATE handover_stations SET status=?,holder=?,new_token=?,sign_no=?,"
            "signed_at=?,updated_at=? WHERE id=?",
            (CLAIMED, incoming_worker, new_token, sign_no, now, now, station["id"]),
        )
        # 交班先落库：所有仍「已送达/结果未明」的旧续约一律标记为被取代，
        # 之后迟到的核对只能读到这个结论，不能延长、不能覆盖新班。
        conn.execute(
            "UPDATE renew_requests SET status=?,note=? WHERE station_id=? AND status=?",
            (
                RENEW_SUPERSEDED,
                "交班签收在先，旧续约自动失效",
                station["id"],
                RENEW_RECORDED,
            ),
        )
        _audit(
            conn,
            EVT_SIGN,
            incoming_worker,
            batch_no=batch_no,
            station_code=station_code,
            ref_no=sign_no,
            occurred_at=now,
            payload={
                "old_holder": batch["outgoing_shift"],
                "new_holder": incoming_worker,
                "lease_until": station["lease_until"],
                "lease_renew_no": station["lease_renew_no"],
            },
        )
        _refresh_batch_status(conn, batch["id"], now)
        return _station_public(_get_station(conn, batch["id"], station_code))


def _refresh_batch_status(conn: sqlite3.Connection, batch_id: int, now: float) -> None:
    pending = conn.execute(
                "SELECT COUNT(*) FROM handover_stations WHERE batch_id=? AND status=?",
                (batch_id, PENDING),
            ).fetchone()[0]
    new_status = BATCH_DONE if pending == 0 else BATCH_OPEN
    conn.execute(
        "UPDATE handover_batches SET status=?,updated_at=? WHERE id=?",
        (new_status, now, batch_id),
    )


# --------------------------------------------------------------------------- #
# 4. 旧班按原续约号核对：只读，绝不再次延长或覆盖新班
# --------------------------------------------------------------------------- #
def confirm_renewal(renew_no: str, holder: str, old_token: str) -> dict[str, Any]:
    with handover_db() as conn:
        row = conn.execute(
            "SELECT * FROM renew_requests WHERE renew_no=?", (renew_no,)
        ).fetchone()
        if row is None:
            raise HandoverError(404, f"续约请求 {renew_no} 不存在")
        if row["holder"] != holder or row["old_token"] != old_token:
            raise HandoverError(409, "续约核对签名不符，不能查询他人续约")
        # 不做任何 UPDATE：纯核对。是否生效、剩余多久以落库记录为准。
        _audit(
            conn,
            EVT_RENEW_CONFIRM,
            holder,
            batch_no=None,
            station_code=row["station_code"],
            ref_no=renew_no,
            payload={"status": row["status"], "lease_until": row["lease_until"]},
        )
        return _renew_public(row)


# --------------------------------------------------------------------------- #
# 5. 整批重送：只补未办站点，已签收号保持，未勾选资格不变
# --------------------------------------------------------------------------- #
def resend_batch(batch_no: str, incoming_worker: str) -> dict[str, Any]:
    with handover_db() as conn:
        batch = _get_batch(conn, batch_no)
        now = time.time()
        stations = conn.execute(
            "SELECT * FROM handover_stations WHERE batch_id=? ORDER BY id",
            (batch["id"],),
        ).fetchall()

        processed: list[dict[str, Any]] = []
        for station in stations:
            if station["status"] == PENDING and station["checked"] and station["has_inflight"]:
                # 仅补办真正未办理的在途勾选站。
                new_token = f"NEW-{uuid.uuid4().hex[:12]}"
                sign_no = _new_sign_no()
                conn.execute(
                    "UPDATE handover_stations SET status=?,holder=?,new_token=?,sign_no=?,"
                    "signed_at=?,updated_at=? WHERE id=?",
                    (CLAIMED, incoming_worker, new_token, sign_no, now, now, station["id"]),
                )
                conn.execute(
                    "UPDATE renew_requests SET status=?,note=? WHERE station_id=? AND status=?",
                    (
                        RENEW_SUPERSEDED,
                        "整批重送补办，旧续约失效",
                        station["id"],
                        RENEW_RECORDED,
                    ),
                )
                _audit(
                    conn,
                    EVT_SIGN,
                    incoming_worker,
                    batch_no=batch_no,
                    station_code=station["station_code"],
                    ref_no=sign_no,
                    payload={"via": EVT_RESEND},
                )
            elif station["status"] == PENDING and station["checked"] and not station["has_inflight"]:
                conn.execute(
                    "UPDATE handover_stations SET status=?,updated_at=? WHERE id=?",
                    (SKIPPED, now, station["id"]),
                )
                _audit(
                    conn,
                    EVT_HANDOVER,
                    incoming_worker,
                    batch_no=batch_no,
                    station_code=station["station_code"],
                    payload={"via": EVT_RESEND, "result": SKIPPED},
                )
            # CLAIMED（签收号保持）/ UNCHECKED（领取资格不变）原样保留。
            processed.append(
                _station_public(
                    conn.execute(
                        "SELECT * FROM handover_stations WHERE id=?", (station["id"],)
                    ).fetchone()
                )
            )

        _refresh_batch_status(conn, batch["id"], now)
        _audit(conn, EVT_RESEND, incoming_worker, batch_no=batch_no,
               payload={"stations": len(stations)})
        return _batch_public(conn, _get_batch(conn, batch_no))


def get_batch(batch_no: str) -> dict[str, Any]:
    with handover_db() as conn:
        return _batch_public(conn, _get_batch(conn, batch_no))


def list_events(batch_no: str | None = None) -> list[dict[str, Any]]:
    import json

    with handover_db() as conn:
        if batch_no:
            _get_batch(conn, batch_no)
            rows = conn.execute(
                "SELECT * FROM handover_events WHERE batch_no=? ORDER BY id", (batch_no,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM handover_events ORDER BY id DESC LIMIT 200"
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            result.append(item)
        return result
