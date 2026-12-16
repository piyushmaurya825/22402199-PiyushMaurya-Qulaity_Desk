"""Containment: auto-quarantine triggers and lot-tree propagation.

Quarantine is contagious downstream (DESIGN.md section 3): the trigger freezes
the lot, its in-process/rework descendants, and dispatch is hard-blocked.
Already CLEARED_FOR_DISPATCH / SHIPPED / CLOSED_SCRAP descendants are left
untouched — a verified-good sub-lot stays shippable.
"""
import json
import sqlite3

TRIGGER_TWO_CONSECUTIVE_SCRAP = "TWO_CONSECUTIVE_SCRAP"
TRIGGER_FINAL_FAIL = "FINAL_FAIL"

# Root lot plus every descendant (recursive), restricted to lots that can still
# move material. QUARANTINED is included so re-triggering stays idempotent.
TREE_SQL = """
WITH RECURSIVE tree(id) AS (
    SELECT lot_id FROM lots WHERE lot_id = :root
    UNION ALL
    SELECT l.lot_id FROM lots l JOIN tree t ON l.parent_lot_id = t.id
)
SELECT lot_id, status FROM lots
WHERE lot_id IN (SELECT id FROM tree)
  AND status IN ('IN_PRODUCTION', 'QUARANTINED')
"""


def quarantine_lot_tree(conn: sqlite3.Connection, root_lot_id: str, trigger: str,
                        actor_id: int | None = None) -> list[str]:
    """Quarantine the lot and all open descendants, dispatch BLOCKED, audited.
    Caller owns the transaction."""
    rows = conn.execute(TREE_SQL, {"root": root_lot_id}).fetchall()
    for row in rows:
        conn.execute(
            "UPDATE lots SET status = 'QUARANTINED', dispatch_status = 'BLOCKED' "
            "WHERE lot_id = ?",
            (row["lot_id"],),
        )
        action = "QUARANTINE_TRIGGERED" if row["lot_id"] == root_lot_id else "QUARANTINE_PROPAGATED"
        conn.execute(
            "INSERT INTO audit_log (actor_id, action, payload_json) VALUES (?, ?, ?)",
            (actor_id, action, json.dumps(
                {"lot_id": row["lot_id"], "trigger": trigger, "source_lot": root_lot_id})),
        )
    return [row["lot_id"] for row in rows]


def last_two_non_voided(conn: sqlite3.Connection, lot_id: str):
    """The last 2 non-voided readings on a lot: APPROVED voids are excluded;
    PENDING void requests still count (containment only lifts on approval)."""
    return conn.execute(
        "SELECT i.disposition FROM inspections i "
        "WHERE i.lot_id = ? "
        "  AND NOT EXISTS (SELECT 1 FROM voids v "
        "                  WHERE v.inspection_id = i.insp_id AND v.status = 'APPROVED') "
        "ORDER BY i.insp_id DESC LIMIT 2",
        (lot_id,),
    ).fetchall()


def two_consecutive_scrap(conn: sqlite3.Connection, lot_id: str) -> bool:
    rows = last_two_non_voided(conn, lot_id)
    return len(rows) == 2 and all(r["disposition"] == "SCRAP" for r in rows)
