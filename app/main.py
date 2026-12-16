"""FastAPI app entrypoint. Run: uvicorn app.main:app --port 8080"""
from contextlib import asynccontextmanager

import hmac
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import seed
from .auth import create_token, get_current_user, hash_pin
from .db import db_session, get_conn, init_db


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
