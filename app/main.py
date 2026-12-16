"""FastAPI app entrypoint. Run: uvicorn app.main:app --port 8080"""
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse

from . import seed
from .db import get_conn, init_db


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


def db():
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/parts-specs")
def list_specs(conn=Depends(db)):
    rows = conn.execute("SELECT * FROM parts_spec ORDER BY part_no").fetchall()
    return JSONResponse([dict(r) for r in rows])


@app.get("/lots")
def list_lots(conn=Depends(db)):
    rows = conn.execute("SELECT * FROM lots ORDER BY lot_id").fetchall()
    return JSONResponse([dict(r) for r in rows])


@app.get("/lots/{lot_id}")
def get_lot(lot_id: str, conn=Depends(db)):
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
