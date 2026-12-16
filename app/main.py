"""FastAPI app entrypoint. Run: uvicorn app.main:app --port 8080"""
import hmac
import json
import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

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
