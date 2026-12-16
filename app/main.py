"""FastAPI app entrypoint. Run: uvicorn app.main:app --port 8080"""
import hmac
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import seed
from .auth import create_token, get_current_user, hash_pin, require_roles
from .classify import classify, classify_measured, load_spec, typo_plausible
from .containment import (TRIGGER_TWO_CONSECUTIVE_SCRAP, quarantine_lot_tree,
                          two_consecutive_scrap)
from .db import db_session, get_conn, immediate_tx, init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = get_conn()
    try:
        init_db(conn)
        seed.run(conn)
    finally:
        conn.close()
    yield


app = FastAPI(title="Quality Inspection & Scrap Containment Desk", version="0.1.0", lifespan=lifespan)


@app.get("/health")
def health():
    return {"ok": True}


# ---------- auth ----------

class LoginRequest(BaseModel):
    name: str
    pin: str


@app.post("/auth/login")
def login(body: LoginRequest, conn=Depends(db_session)):
    user = conn.execute("SELECT * FROM users WHERE name = ?", (body.name,)).fetchone()
    if user is None or user["pin_hash"] is None or \
            not hmac.compare_digest(user["pin_hash"], hash_pin(body.pin)):
        raise HTTPException(status_code=401, detail="invalid credentials")
    return {
        "token": create_token(user),
        "user": {"user_id": user["user_id"], "name": user["name"], "role": user["role"]},
    }


@app.get("/users/me")
def whoami(user=Depends(get_current_user)):
    return dict(user)


# ---------- inspection readings ----------

class ReadingRequest(BaseModel):
    sample_no: int
    measured_mm: float


_BUCKET_BY_DISPOSITION = {"PASS": "qty_good", "REWORK": "qty_rework", "SCRAP": "qty_scrap"}


@app.post("/lots/{lot_id}/inspections", status_code=201)
def add_reading(lot_id: str, body: ReadingRequest,
                user=Depends(require_roles("inspector")), conn=Depends(db_session)):
    """Record a sample reading, move one part between buckets, and auto-quarantine
    the lot tree when the last 2 non-voided readings are both SCRAP — all in ONE
    BEGIN IMMEDIATE transaction."""
    from datetime import datetime, timezone

    with immediate_tx(conn):
        lot = conn.execute("SELECT * FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()
        if lot is None:
            raise HTTPException(status_code=404, detail="lot not found")
        if lot["status"] != "IN_PRODUCTION":
            raise HTTPException(status_code=409,
                                detail=f"lot is {lot['status']}; readings allowed only while IN_PRODUCTION")
        if lot["qty_in_process"] <= 0:
            raise HTTPException(status_code=409, detail="no parts left in process")

        spec = load_spec(conn, lot["part_no"])
        disposition = classify(spec, body.measured_mm)
        flag = 1 if typo_plausible(spec, body.measured_mm) else 0
        ts = datetime.now(timezone.utc).isoformat()

        try:
            cur = conn.execute(
                "INSERT INTO inspections (lot_id, sample_no, measured_mm, disposition, "
                "typo_flag, inspector_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (lot_id, body.sample_no, body.measured_mm, disposition, flag,
                 user["user_id"], ts),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(status_code=409,
                                detail=f"sample_no {body.sample_no} already recorded on {lot_id}")

        bucket = _BUCKET_BY_DISPOSITION[disposition]
        moved = conn.execute(
            f"UPDATE lots SET {bucket} = {bucket} + 1, qty_in_process = qty_in_process - 1 "
            "WHERE lot_id = ? AND qty_in_process > 0",
            (lot_id,),
        )
        if moved.rowcount != 1:  # defensive: conservation guard can never be bypassed
            raise HTTPException(status_code=409, detail="no parts left in process")

        conn.execute(
            "INSERT INTO audit_log (actor_id, action, payload_json) VALUES (?, ?, ?)",
            (user["user_id"], "READING_RECORDED", json.dumps(
                {"lot_id": lot_id, "insp_id": cur.lastrowid, "sample_no": body.sample_no,
                 "measured_mm": body.measured_mm, "disposition": disposition})),
        )

        quarantined = False
        quarantined_lots: list[str] = []
        if disposition == "SCRAP" and two_consecutive_scrap(conn, lot_id):
            quarantined_lots = quarantine_lot_tree(
                conn, lot_id, TRIGGER_TWO_CONSECUTIVE_SCRAP, actor_id=user["user_id"])
            quarantined = True

        lot_now = conn.execute("SELECT status, dispatch_status FROM lots WHERE lot_id = ?",
                               (lot_id,)).fetchone()
        return {
            "insp_id": cur.lastrowid,
            "lot_id": lot_id,
            "disposition": disposition,
            "typo_flag": bool(flag),
            "lot_status": lot_now["status"],
            "dispatch_status": lot_now["dispatch_status"],
            "quarantined": quarantined,
            "quarantined_lots": quarantined_lots,
        }


# ---------- lot split & rework return ----------

class SplitRequest(BaseModel):
    qty: int = Field(gt=0)
    purpose: Literal["REWORK"] = "REWORK"


class ReworkReturnRequest(BaseModel):
    qty: int = Field(gt=0)
    result: Literal["PASS", "FAIL"]


_RW_SUFFIX = re.compile(r"-RW\d+$")
_BUCKET_SUM_SQL = ("SELECT qty_good + qty_rework + qty_scrap + qty_in_process "
                   "FROM lots WHERE lot_id = ?")


def _bucket_sum(conn, lot_id: str) -> int:
    return conn.execute(_BUCKET_SUM_SQL, (lot_id,)).fetchone()[0]


def _next_rework_lot_id(conn, parent) -> str:
    """LOT-901 -> LOT-901-RW1; a child of LOT-901-RW1 becomes LOT-901-RW2
    (the suffix tracks the rework cycle, per the 2-cycle cap)."""
    base = _RW_SUFFIX.sub("", parent["lot_id"])
    n = parent["rework_count"] + 1
    while conn.execute("SELECT 1 FROM lots WHERE lot_id = ?", (f"{base}-RW{n}",)).fetchone():
        n += 1
    return f"{base}-RW{n}"


def _assert_conserved(conn, lot_id: str):
    """Per-lot Part Conservation Law: buckets must sum to the lot's own
    qty_original. Rejects (and rolls back) anything that breaks it."""
    row = conn.execute(
        "SELECT qty_original, qty_good + qty_rework + qty_scrap + qty_in_process AS total "
        "FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()
    if row is None or row["total"] != row["qty_original"]:
        raise HTTPException(status_code=409, detail="quantities do not add up")


@app.post("/lots/{lot_id}/split", status_code=201)
def split_lot(lot_id: str, body: SplitRequest,
              user=Depends(require_roles("inspector")), conn=Depends(db_session)):
    """Split `qty` REWORK-dispositioned parts into a child rework lot
    (LOT-901 -> LOT-901-RW1). One BEGIN IMMEDIATE transaction; any quantity
    mismatch rolls the whole split back."""
    with immediate_tx(conn):
        lot = conn.execute("SELECT * FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()
        if lot is None:
            raise HTTPException(status_code=404, detail="lot not found")
        if lot["status"] != "IN_PRODUCTION":
            raise HTTPException(status_code=409,
                                detail=f"lot is {lot['status']}; splits allowed only while IN_PRODUCTION")
        if body.qty > lot["qty_rework"]:
            raise HTTPException(status_code=409, detail=(
                f"split rejected: only {lot['qty_rework']} part(s) dispositioned REWORK on {lot_id}; "
                "record REWORK readings first"))
        new_count = lot["rework_count"] + 1
        if new_count > 2:
            raise HTTPException(status_code=409, detail=(
                "rework cap reached: max 2 cycles; a 3rd failure forces terminal SCRAP"))

        child_id = _next_rework_lot_id(conn, lot)
        try:
            conn.execute(
                "UPDATE lots SET qty_rework = qty_rework - ?, qty_original = qty_original - ? "
                "WHERE lot_id = ?", (body.qty, body.qty, lot_id))
            conn.execute(
                "INSERT INTO lots (lot_id, part_no, machine, parent_lot_id, qty_original, "
                "qty_good, qty_rework, qty_scrap, qty_in_process, rework_count, status) "
                "VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, ?, 'IN_PRODUCTION')",
                (child_id, lot["part_no"], lot["machine"], lot_id,
                 body.qty, body.qty, new_count))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409,
                                detail=f"split rejected: quantities do not add up ({exc})")

        _assert_conserved(conn, lot_id)
        _assert_conserved(conn, child_id)

        conn.execute(
            "INSERT INTO audit_log (actor_id, action, payload_json) VALUES (?, ?, ?)",
            (user["user_id"], "SPLIT", json.dumps(
                {"parent": lot_id, "child": child_id, "qty": body.qty,
                 "purpose": body.purpose, "child_rework_count": new_count})))

        child = conn.execute("SELECT * FROM lots WHERE lot_id = ?", (child_id,)).fetchone()
        return dict(child)


@app.post("/lots/{lot_id}/rework-return")
def rework_return(lot_id: str, body: ReworkReturnRequest,
                  user=Depends(require_roles("inspector")), conn=Depends(db_session)):
    """Return re-inspected parts of a rework child lot to its parent.
    PASS: verified-good parts merge back into the parent's good bucket.
    FAIL: on a lot already in its 2nd rework cycle this is the 3rd failure ->
    forced terminal SCRAP; below the cap the operator must split again."""
    with immediate_tx(conn):
        lot = conn.execute("SELECT * FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()
        if lot is None:
            raise HTTPException(status_code=404, detail="lot not found")
        if lot["parent_lot_id"] is None:
            raise HTTPException(status_code=409, detail="rework return applies to rework child lots only")
        if lot["status"] != "IN_PRODUCTION":
            raise HTTPException(status_code=409,
                                detail=f"lot is {lot['status']}; returns allowed only while IN_PRODUCTION")
        parent = conn.execute("SELECT * FROM lots WHERE lot_id = ?",
                              (lot["parent_lot_id"],)).fetchone()
        if parent is None:
            raise HTTPException(status_code=409, detail="parent lot missing")

        if body.result == "PASS":
            if body.qty > lot["qty_good"]:
                raise HTTPException(status_code=409, detail=(
                    f"only {lot['qty_good']} part(s) re-inspected good on {lot_id}; "
                    "record PASS readings on the rework lot first"))
            if parent["status"] not in ("IN_PRODUCTION", "CLOSED_MERGED"):
                raise HTTPException(status_code=409,
                                    detail=f"parent lot is {parent['status']}; cannot return into it")
            try:
                conn.execute(
                    "UPDATE lots SET qty_good = qty_good - ?, qty_original = qty_original - ? "
                    "WHERE lot_id = ?", (body.qty, body.qty, lot_id))
                conn.execute(
                    "UPDATE lots SET qty_good = qty_good + ?, qty_original = qty_original + ? "
                    "WHERE lot_id = ?", (body.qty, body.qty, parent["lot_id"]))
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409,
                                    detail=f"return rejected: quantities do not add up ({exc})")
            _assert_conserved(conn, lot_id)
            _assert_conserved(conn, parent["lot_id"])
            # a merged shell that receives lineage parts back is active again
            if parent["status"] == "CLOSED_MERGED":
                conn.execute("UPDATE lots SET status = 'IN_PRODUCTION' WHERE lot_id = ?",
                             (parent["lot_id"],))
            if _bucket_sum(conn, lot_id) == 0:
                conn.execute("UPDATE lots SET status = 'CLOSED_MERGED' WHERE lot_id = ?", (lot_id,))
            conn.execute(
                "INSERT INTO audit_log (actor_id, action, payload_json) VALUES (?, ?, ?)",
                (user["user_id"], "REWORK_RETURNED", json.dumps(
                    {"child": lot_id, "parent": parent["lot_id"], "qty": body.qty,
                     "result": "PASS"})))
            child = conn.execute("SELECT * FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()
            return dict(child)

        # FAIL: re-inspection did not clear these parts
        if body.qty > lot["qty_rework"]:
            raise HTTPException(status_code=409, detail=(
                f"only {lot['qty_rework']} failed-rework part(s) on {lot_id}; "
                "record REWORK readings on the rework lot first"))
        if lot["rework_count"] >= 2:
            # 3rd failure -> no more cycles, force terminal SCRAP
            try:
                conn.execute(
                    "UPDATE lots SET qty_rework = qty_rework - ?, qty_scrap = qty_scrap + ? "
                    "WHERE lot_id = ?", (body.qty, body.qty, lot_id))
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=409,
                                    detail=f"scrap rejected: quantities do not add up ({exc})")
            _assert_conserved(conn, lot_id)
            conn.execute(
                "UPDATE lots SET status = 'CLOSED_SCRAP', dispatch_status = 'BLOCKED' "
                "WHERE lot_id = ?", (lot_id,))
            conn.execute(
                "INSERT INTO audit_log (actor_id, action, payload_json) VALUES (?, ?, ?)",
                (user["user_id"], "FORCED_SCRAP", json.dumps(
                    {"lot_id": lot_id, "qty": body.qty,
                     "reason": "3rd rework failure - rework cap (2) reached"})))
            child = conn.execute("SELECT * FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()
            return dict(child)

        raise HTTPException(status_code=409, detail=(
            f"re-inspection failed but {lot_id} has used {lot['rework_count']} of 2 rework cycles; "
            "split the failed parts into the next rework lot"))


# ---------- read-only views ----------

@app.get("/parts-specs")
def list_specs(conn=Depends(db_session)):
    rows = conn.execute("SELECT * FROM parts_spec ORDER BY part_no").fetchall()
    return JSONResponse([dict(r) for r in rows])


@app.get("/lots")
def list_lots(conn=Depends(db_session)):
    rows = conn.execute("SELECT * FROM lots ORDER BY lot_id").fetchall()
    return JSONResponse([dict(r) for r in rows])


@app.get("/lots/{lot_id}")
def get_lot(lot_id: str, conn=Depends(db_session)):
    row = conn.execute("SELECT * FROM lots WHERE lot_id = ?", (lot_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="lot not found")
    readings = conn.execute(
        "SELECT insp_id, sample_no, measured_mm, disposition, typo_flag, ts "
        "FROM inspections WHERE lot_id = ? ORDER BY sample_no",
        (lot_id,),
    ).fetchall()
    lot = dict(row)
    lot["readings"] = [dict(r) for r in readings]
    return lot
