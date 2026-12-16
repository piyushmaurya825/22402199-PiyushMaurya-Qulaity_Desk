-- Quality Desk schema (SQLite)
-- Quantities live in four buckets that must always sum to qty_original.

CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    role       TEXT NOT NULL CHECK (role IN ('inspector', 'production_lead', 'quality_head', 'scanner')),
    pin_hash   TEXT,
    api_key    TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS parts_spec (
    part_no      TEXT PRIMARY KEY,
    description  TEXT NOT NULL,
    critical_dim TEXT NOT NULL,
    unit         TEXT NOT NULL DEFAULT 'mm',
    spec_min     REAL NOT NULL,
    spec_max     REAL NOT NULL,
    rework_min   REAL,
    rework_max   REAL,
    scrap_below  REAL,          -- measured < scrap_below -> SCRAP (NULL = no lower limit)
    scrap_above  REAL           -- measured > scrap_above -> SCRAP (NULL = undefined, see ASSUMPTIONS #9)
);

CREATE TABLE IF NOT EXISTS lots (
    lot_id         TEXT PRIMARY KEY,
    part_no        TEXT NOT NULL REFERENCES parts_spec(part_no),
    machine        TEXT NOT NULL,
    parent_lot_id  TEXT REFERENCES lots(lot_id),
    qty_original   INTEGER NOT NULL CHECK (qty_original >= 0),
    qty_good       INTEGER NOT NULL DEFAULT 0 CHECK (qty_good >= 0),
    qty_rework     INTEGER NOT NULL DEFAULT 0 CHECK (qty_rework >= 0),
    qty_scrap      INTEGER NOT NULL DEFAULT 0 CHECK (qty_scrap >= 0),
    qty_in_process INTEGER NOT NULL DEFAULT 0 CHECK (qty_in_process >= 0),
    rework_count   INTEGER NOT NULL DEFAULT 0 CHECK (rework_count BETWEEN 0 AND 2),
    status         TEXT NOT NULL DEFAULT 'IN_PRODUCTION'
                   CHECK (status IN ('IN_PRODUCTION', 'QUARANTINED', 'CLEARED_FOR_DISPATCH',
                                     'CLOSED_SCRAP', 'CLOSED_MERGED', 'SHIPPED')),
    dispatch_status TEXT NOT NULL DEFAULT 'BLOCKED' CHECK (dispatch_status IN ('BLOCKED', 'ALLOWED')),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    -- Part Conservation Law: good + rework + scrap + in_process == original
    CHECK (qty_good + qty_rework + qty_scrap + qty_in_process = qty_original)
);
CREATE INDEX IF NOT EXISTS idx_lots_parent ON lots(parent_lot_id);
CREATE INDEX IF NOT EXISTS idx_lots_status ON lots(status);

CREATE TABLE IF NOT EXISTS inspections (
    insp_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    lot_id       TEXT NOT NULL REFERENCES lots(lot_id),
    sample_no    INTEGER NOT NULL,
    measured_mm  REAL NOT NULL,
    disposition  TEXT NOT NULL CHECK (disposition IN ('PASS', 'REWORK', 'SCRAP')),
    typo_flag    INTEGER NOT NULL DEFAULT 0,           -- SUSPECTED_TYPO hint (10x plausibility)
    inspector_id INTEGER NOT NULL REFERENCES users(user_id),
    ts           TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (lot_id, sample_no)
);
CREATE INDEX IF NOT EXISTS idx_inspections_lot ON inspections(lot_id);

-- inspections is append-only: the DB itself refuses UPDATE/DELETE.
CREATE TRIGGER IF NOT EXISTS inspections_no_update
BEFORE UPDATE ON inspections
BEGIN
    SELECT RAISE(ABORT, 'inspections is append-only: UPDATE denied');
END;

CREATE TRIGGER IF NOT EXISTS inspections_no_delete
BEFORE DELETE ON inspections
BEGIN
    SELECT RAISE(ABORT, 'inspections is append-only: DELETE denied');
END;

CREATE TABLE IF NOT EXISTS voids (
    void_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    inspection_id  INTEGER NOT NULL REFERENCES inspections(insp_id),
    requested_by   INTEGER NOT NULL REFERENCES users(user_id),
    reason         TEXT NOT NULL CHECK (length(reason) >= 5),
    typo_plausible INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED')),
    decided_by     INTEGER REFERENCES users(user_id),
    decided_at     TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_voids_inspection ON voids(inspection_id);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    actor_id     INTEGER REFERENCES users(user_id),
    action       TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
