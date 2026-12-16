import sqlite3

import pytest

from app.classify import classify, classify_measured, typo_plausible
from app.db import get_conn, init_db
from app.seed import run as seed_run

SPEC_ROWS = {
    "PN-20417": {"spec_min": 24.985, "spec_max": 25.015, "rework_min": 24.960,
                 "rework_max": 24.984, "scrap_below": 24.960, "scrap_above": 25.015},
    "PN-20533": {"spec_min": 41.980, "spec_max": 42.020, "rework_min": 42.021,
                 "rework_max": 42.080, "scrap_below": 41.980, "scrap_above": None},
    "PN-20901": {"spec_min": 0.000, "spec_max": 0.030, "rework_min": 0.031,
                 "rework_max": 0.060, "scrap_below": None, "scrap_above": 0.060},
}


@pytest.fixture()
def conn(tmp_path):
    conn = get_conn(tmp_path / "test.db")
    init_db(conn)
    seed_run(conn)
    yield conn
    conn.close()


# ---------- conservation check ----------

def test_bucket_sum_mismatch_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError, match="qty_original"):
        conn.execute(
            "INSERT INTO lots (lot_id, part_no, machine, qty_original, qty_good, "
            "qty_rework, qty_scrap, qty_in_process) "
            "VALUES ('LOT-X', 'PN-20417', 'M05', 100, 10, 0, 0, 80)"  # sums to 90
        )


def test_negative_bucket_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO lots (lot_id, part_no, machine, qty_original, "
            "qty_good, qty_rework, qty_scrap, qty_in_process) "
            "VALUES ('LOT-Y', 'PN-20417', 'M05', 100, -5, 0, 0, 105)"
        )


def test_seed_buckets_conserve(conn):
    for row in conn.execute("SELECT * FROM lots").fetchall():
        total = row["qty_good"] + row["qty_rework"] + row["qty_scrap"] + row["qty_in_process"]
        assert total == row["qty_original"], row["lot_id"]


def test_rework_count_capped_at_2(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE lots SET rework_count = 3 WHERE lot_id = 'LOT-901'")


# ---------- append-only inspections ----------

def test_inspections_no_update(conn):
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE inspections SET measured_mm = 0 WHERE insp_id = 1")


def test_inspections_no_delete(conn):
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM inspections WHERE insp_id = 1")


# ---------- WAL mode ----------

def test_wal_mode(conn):
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"


# ---------- seeded data from the brief ----------

def test_seed_users_and_specs(conn):
    users = {r["name"]: r["role"] for r in conn.execute("SELECT * FROM users").fetchall()}
    assert users == {
        "Deepa": "inspector",
        "Sanjay": "production_lead",
        "Vikram": "quality_head",
        "Dispatch Scanner": "scanner",
    }
    specs = {r["part_no"] for r in conn.execute("SELECT * FROM parts_spec").fetchall()}
    assert specs == {"PN-20417", "PN-20533", "PN-20901"}


def test_seed_lots(conn):
    lot = conn.execute("SELECT * FROM lots WHERE lot_id = 'LOT-901'").fetchone()
    assert lot["status"] == "IN_PRODUCTION" and lot["qty_original"] == 100
    assert lot["dispatch_status"] == "BLOCKED"
    lot2 = conn.execute("SELECT * FROM lots WHERE lot_id = 'LOT-902'").fetchone()
    assert lot2["status"] == "QUARANTINED" and lot2["qty_original"] == 50


def test_seed_readings_and_buckets(conn):
    rows = conn.execute(
        "SELECT sample_no, measured_mm, disposition FROM inspections "
        "WHERE lot_id = 'LOT-901' ORDER BY sample_no"
    ).fetchall()
    assert [(r["sample_no"], r["disposition"]) for r in rows] == [
        (1, "PASS"), (2, "REWORK"), (3, "SCRAP"),
    ]
    lot = conn.execute("SELECT * FROM lots WHERE lot_id = 'LOT-901'").fetchone()
    assert (lot["qty_good"], lot["qty_rework"], lot["qty_scrap"], lot["qty_in_process"]) == (1, 1, 1, 97)


def test_typo_flag_on_10x_reading(conn):
    # 25.028 x? no; but check helper directly: 250.04 /10 = 25.004 -> in spec
    assert typo_plausible(SPEC_ROWS["PN-20417"], 250.04) is True
    assert typo_plausible(SPEC_ROWS["PN-20417"], 25.028) is False


# ---------- classifier (ASSUMPTIONS #9: gaps and missing limits are NOT-PASS) ----------

@pytest.mark.parametrize("measured,expected", [
    (25.004, "PASS"), (24.972, "REWORK"), (25.028, "SCRAP"),
    (24.9845, "REWORK"),   # gap between rework band and spec -> NOT-PASS, rework
    (24.950, "SCRAP"),
])
def test_classify_20417(measured, expected):
    assert classify(SPEC_ROWS["PN-20417"], measured) == expected


@pytest.mark.parametrize("measured,expected", [
    (42.000, "PASS"),
    (42.0205, "REWORK"),   # gap between spec_max and rework_min
    (42.080, "REWORK"),
    (42.1, "SCRAP"),       # undefined upper scrap limit -> beyond rework ceiling
    (41.970, "SCRAP"),
])
def test_classify_20533(measured, expected):
    assert classify(SPEC_ROWS["PN-20533"], measured) == expected


@pytest.mark.parametrize("measured,expected", [
    (0.015, "PASS"), (0.0305, "REWORK"), (0.045, "REWORK"), (0.065, "SCRAP"),
])
def test_classify_20901(measured, expected):
    assert classify(SPEC_ROWS["PN-20901"], measured) == expected


# ---------- classify_measured: DB-backed, boundary values per part ----------

def test_classify_measured_uses_parts_spec_table(conn):
    # 25.028 mm on PN-20417 is oversize -> must be SCRAP
    assert classify_measured(conn, "PN-20417", 25.028) == "SCRAP"


@pytest.mark.parametrize("measured,expected", [
    (24.960, "REWORK"),    # rework band lower edge (scrap floor inclusive)
    (24.9599, "SCRAP"),    # just below scrap floor
    (24.972, "REWORK"),    # middle of rework band (brief reading)
    (24.984, "REWORK"),    # rework band upper edge
    (24.9845, "REWORK"),   # GAP between rework band and spec -> not-pass
    (24.985, "PASS"),      # spec_min boundary (inclusive)
    (25.004, "PASS"),      # middle of spec (brief reading)
    (25.015, "PASS"),      # spec_max boundary (inclusive; >25.015 is scrap)
    (25.0151, "SCRAP"),    # just above spec_max
    (25.028, "SCRAP"),     # brief reading, oversize
])
def test_classify_measured_20417_boundaries(conn, measured, expected):
    assert classify_measured(conn, "PN-20417", measured) == expected


@pytest.mark.parametrize("measured,expected", [
    (41.979, "SCRAP"),     # below undersize scrap limit
    (41.980, "PASS"),      # spec_min boundary (inclusive)
    (42.000, "PASS"),      # nominal
    (42.020, "PASS"),      # spec_max boundary (inclusive)
    (42.0205, "REWORK"),   # GAP between spec_max and rework_min -> not-pass
    (42.021, "REWORK"),    # rework band lower edge
    (42.080, "REWORK"),    # rework band upper edge (ceiling)
    (42.081, "SCRAP"),     # undefined upper scrap limit -> beyond rework ceiling
    (45.000, "SCRAP"),     # absurd overshoot still terminal scrap
])
def test_classify_measured_20533_boundaries(conn, measured, expected):
    assert classify_measured(conn, "PN-20533", measured) == expected


@pytest.mark.parametrize("measured,expected", [
    (0.000, "PASS"),       # spec_min boundary (inclusive)
    (0.015, "PASS"),       # middle of spec
    (0.030, "PASS"),       # spec_max boundary (inclusive)
    (0.0305, "REWORK"),    # GAP between spec_max and rework_min -> not-pass
    (0.031, "REWORK"),     # rework band lower edge
    (0.045, "REWORK"),     # middle of rework band
    (0.060, "REWORK"),     # rework band upper edge
    (0.061, "SCRAP"),      # just above auto-scrap limit
    (0.100, "SCRAP"),
])
def test_classify_measured_20901_boundaries(conn, measured, expected):
    assert classify_measured(conn, "PN-20901", measured) == expected


@pytest.mark.parametrize("part_no,measured", [
    ("PN-20417", 24.9845),  # gap below spec
    ("PN-20533", 42.0205),  # gap above spec
    ("PN-20901", 0.0305),   # gap above spec
])
def test_gap_values_are_never_pass(conn, part_no, measured):
    assert classify_measured(conn, part_no, measured) != "PASS"


def test_classify_measured_unknown_part_raises(conn):
    with pytest.raises(ValueError, match="unknown part_no"):
        classify_measured(conn, "PN-99999", 25.0)
