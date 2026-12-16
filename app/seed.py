"""Idempotent seed: 3 users, 3 part specs, LOT-901/902, the 3 brief readings.

Note: the Dispatch Scanner user (API key) is added together with the
dispatch endpoint, per the brief; only the 3 human users are seeded here.
"""
import json
import os
import sqlite3

from .auth import hash_pin
from .classify import classify, typo_plausible

# Default key suits the LAN-only slice; override via env in a real deployment.
SCANNER_API_KEY = os.environ.get("QUALITY_DESK_SCANNER_KEY", "dispatch-scanner-local-key")


USERS = [
    # name, role, pin
    ("Deepa", "inspector", "1111"),
    ("Sanjay", "production_lead", "2222"),
    ("Vikram", "quality_head", "3333"),
]

PARTS = [
    # part_no, description, critical_dim, spec_min, spec_max, rework_min, rework_max, scrap_below, scrap_above
    ("PN-20417", "Hydraulic Valve Body", "Bore Diameter",
     24.985, 25.015, 24.960, 24.984, 24.960, 25.015),
    ("PN-20533", "Drive Shaft Pinion", "Outer Diameter",
     41.980, 42.020, 42.021, 42.080, 41.980, None),
    ("PN-20901", "Flange Housing", "Flatness",
     0.000, 0.030, 0.031, 0.060, None, 0.060),
]

LOTS = [
    # lot_id, part_no, machine, qty, status
    ("LOT-901", "PN-20417", "M05", 100, "IN_PRODUCTION"),
    ("LOT-902", "PN-20533", "M09", 50, "QUARANTINED"),
]

READINGS = [
    # sample_no, lot_id, measured_mm, ts  (disposition computed by classify())
    (1, "LOT-901", 25.004, "2026-11-10T07:10:00+05:30"),
    (2, "LOT-901", 24.972, "2026-11-10T08:15:00+05:30"),   # REWORKABLE
    (3, "LOT-901", 25.028, "2026-11-10T09:00:00+05:30"),   # SCRAP
]


def run(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()

    for name, role, pin in USERS:
        cur.execute(
            "INSERT OR IGNORE INTO users (name, role, pin_hash) VALUES (?, ?, ?)",
            (name, role, hash_pin(pin)),
        )

    for part in PARTS:
        cur.execute(
            "INSERT OR IGNORE INTO parts_spec "
            "(part_no, description, critical_dim, spec_min, spec_max, rework_min, rework_max, scrap_below, scrap_above) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            part,
        )

    deepa_id = cur.execute("SELECT user_id FROM users WHERE name = 'Deepa'").fetchone()[0]

    cur.execute(
        "INSERT OR IGNORE INTO users (name, role, api_key) VALUES (?, ?, ?)",
        ("Dispatch Scanner", "scanner", SCANNER_API_KEY),
    )

    for lot_id, part_no, machine, qty, status in LOTS:
        cur.execute(
            "INSERT OR IGNORE INTO lots (lot_id, part_no, machine, qty_original, "
            "qty_good, qty_rework, qty_scrap, qty_in_process, status) "
            "VALUES (?, ?, ?, ?, 0, 0, 0, ?, ?)",
            (lot_id, part_no, machine, qty, qty, status),
        )

    # The 3 brief readings: seed once, and move one part per reading out of
    # qty_in_process into its disposition bucket so the conservation check holds.
    if cur.execute("SELECT COUNT(*) FROM inspections").fetchone()[0] == 0:
        for sample_no, lot_id, measured, ts in READINGS:
            spec = cur.execute(
                "SELECT * FROM parts_spec WHERE part_no = "
                "(SELECT part_no FROM lots WHERE lot_id = ?)",
                (lot_id,),
            ).fetchone()
            disposition = classify(spec, measured)
            flag = 1 if typo_plausible(spec, measured) else 0
            cur.execute(
                "INSERT INTO inspections (lot_id, sample_no, measured_mm, disposition, "
                "typo_flag, inspector_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (lot_id, sample_no, measured, disposition, flag, deepa_id, ts),
            )
            bucket = {"PASS": "qty_good", "REWORK": "qty_rework", "SCRAP": "qty_scrap"}[disposition]
            cur.execute(
                f"UPDATE lots SET {bucket} = {bucket} + 1, qty_in_process = qty_in_process - 1 "
                "WHERE lot_id = ?",
                (lot_id,),
            )
        cur.execute(
            "INSERT INTO audit_log (actor_id, action, payload_json) VALUES (?, ?, ?)",
            (deepa_id, "SEED_SAMPLE_DATA", json.dumps({"source": "brief", "readings": len(READINGS)})),
        )

    conn.commit()


if __name__ == "__main__":
    from .db import get_conn, init_db

    conn = get_conn()
    init_db(conn)
    run(conn)
    print("seeded", conn.execute("SELECT COUNT(*) FROM lots").fetchone()[0], "lots")
