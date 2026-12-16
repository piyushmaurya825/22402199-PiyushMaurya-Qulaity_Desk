import pytest

from app import db as app_db

BRIEF_SEQUENCE = [25.004, 24.972, 25.028, 25.030]


def post_reading(client, token, lot_id, sample_no, measured_mm):
    return client.post(
        f"/lots/{lot_id}/inspections",
        json={"sample_no": sample_no, "measured_mm": measured_mm},
        headers={"Authorization": f"Bearer {token}"},
    )


def _make_tree(conn):
    """LOT-T10 (10 pcs) with an open child and an already-cleared child."""
    conn.execute(
        "INSERT INTO lots (lot_id, part_no, machine, qty_original, "
        "qty_good, qty_rework, qty_scrap, qty_in_process) "
        "VALUES ('LOT-T10', 'PN-20417', 'M05', 10, 0, 0, 0, 10)")
    conn.execute(
        "INSERT INTO lots (lot_id, part_no, machine, parent_lot_id, qty_original, "
        "qty_good, qty_rework, qty_scrap, qty_in_process) "
        "VALUES ('LOT-T10-C', 'PN-20417', 'M05', 'LOT-T10', 4, 0, 0, 0, 4)")
    conn.execute(
        "INSERT INTO lots (lot_id, part_no, machine, parent_lot_id, qty_original, "
        "qty_good, qty_rework, qty_scrap, qty_in_process, status, dispatch_status) "
        "VALUES ('LOT-T10-D', 'PN-20417', 'M05', 'LOT-T10', 4, 4, 0, 0, 0, "
        "'CLEARED_FOR_DISPATCH', 'ALLOWED')")
    conn.commit()


def _lot(client, lot_id):
    return client.get(f"/lots/{lot_id}").json()


def test_two_consecutive_scraps_quarantine_tree(client, tokens):
    conn = app_db.get_conn()
    _make_tree(conn)
    conn.close()

    # the brief's sequence: PASS, REWORK, SCRAP -> no quarantine yet after 3
    r1 = post_reading(client, tokens["inspector"], "LOT-T10", 1, 25.004)
    r2 = post_reading(client, tokens["inspector"], "LOT-T10", 2, 24.972)
    r3 = post_reading(client, tokens["inspector"], "LOT-T10", 3, 25.028)
    assert [r.status_code for r in (r1, r2, r3)] == [201, 201, 201]
    assert [r.json()["disposition"] for r in (r1, r2, r3)] == ["PASS", "REWORK", "SCRAP"]
    assert r3.json()["quarantined"] is False
    assert _lot(client, "LOT-T10")["status"] == "IN_PRODUCTION"

    # reading 4: second consecutive SCRAP -> quarantine in the same transaction
    r4 = post_reading(client, tokens["inspector"], "LOT-T10", 4, 25.030)
    assert r4.status_code == 201
    body = r4.json()
    assert body["disposition"] == "SCRAP"
    assert body["quarantined"] is True
    assert set(body["quarantined_lots"]) == {"LOT-T10", "LOT-T10-C"}
    assert body["lot_status"] == "QUARANTINED"
    assert body["dispatch_status"] == "BLOCKED"

    # persisted state: root and open child quarantined + blocked
    root, child, cleared = (_lot(client, i) for i in ("LOT-T10", "LOT-T10-C", "LOT-T10-D"))
    assert (root["status"], root["dispatch_status"]) == ("QUARANTINED", "BLOCKED")
    assert (child["status"], child["dispatch_status"]) == ("QUARANTINED", "BLOCKED")
    # cleared sub-lot split off earlier stays shippable (DESIGN.md section 3)
    assert (cleared["status"], cleared["dispatch_status"]) == ("CLEARED_FOR_DISPATCH", "ALLOWED")

    # conservation after 4 readings on 10 pcs: 1 good, 1 rework, 2 scrap, 6 in process
    assert (root["qty_good"], root["qty_rework"], root["qty_scrap"],
            root["qty_in_process"]) == (1, 1, 2, 6)
    assert (root["qty_good"] + root["qty_rework"] + root["qty_scrap"]
            + root["qty_in_process"]) == root["qty_original"]

    # audit trail inside the same transaction
    db = app_db.get_conn()
    actions = [r["action"] for r in db.execute(
        "SELECT action FROM audit_log ORDER BY audit_id").fetchall()]
    db.close()
    assert actions.count("READING_RECORDED") == 4
    assert actions.count("QUARANTINE_TRIGGERED") == 1
    assert actions.count("QUARANTINE_PROPAGATED") == 1


def test_brief_lot_901_quarantines_on_4th_reading(client, tokens):
    """Seeded LOT-901 already carries the brief's first 3 readings
    (25.004 PASS, 24.972 REWORK, 25.028 SCRAP); the 4th reading 25.030
    makes the last two non-voided readings SCRAP + SCRAP."""
    r = post_reading(client, tokens["inspector"], "LOT-901", 4, 25.030)
    assert r.status_code == 201
    assert r.json()["quarantined"] is True
    lot = _lot(client, "LOT-901")
    assert (lot["status"], lot["dispatch_status"]) == ("QUARANTINED", "BLOCKED")
    assert (lot["qty_good"], lot["qty_rework"], lot["qty_scrap"],
            lot["qty_in_process"]) == (1, 1, 2, 96)


def test_inspector_only(client, tokens):
    conn = app_db.get_conn()
    _make_tree(conn)
    conn.close()

    # no token
    r = client.post("/lots/LOT-T10/inspections", json={"sample_no": 1, "measured_mm": 25.0})
    assert r.status_code == 401
    # production_lead and quality_head are not inspectors
    assert post_reading(client, tokens["production_lead"], "LOT-T10", 1, 25.0).status_code == 403
    assert post_reading(client, tokens["quality_head"], "LOT-T10", 1, 25.0).status_code == 403
    # inspector passes
    assert post_reading(client, tokens["inspector"], "LOT-T10", 1, 25.004).status_code == 201


def test_duplicate_sample_no_rejected(client, tokens):
    conn = app_db.get_conn()
    _make_tree(conn)
    conn.close()
    assert post_reading(client, tokens["inspector"], "LOT-T10", 1, 25.004).status_code == 201
    r = post_reading(client, tokens["inspector"], "LOT-T10", 1, 25.010)
    assert r.status_code == 409
    # and the failed write must not have moved a part (transaction rolled back)
    lot = _lot(client, "LOT-T10")
    assert (lot["qty_good"], lot["qty_in_process"]) == (1, 9)


def test_reading_on_quarantined_lot_rejected(client, tokens):
    r = post_reading(client, tokens["inspector"], "LOT-902", 1, 42.000)
    assert r.status_code == 409


def test_unknown_lot_404(client, tokens):
    r = post_reading(client, tokens["inspector"], "LOT-NOPE", 1, 25.0)
    assert r.status_code == 404


def test_reading_with_no_parts_left_rejected(client, tokens):
    conn = app_db.get_conn()
    conn.execute(
        "INSERT INTO lots (lot_id, part_no, machine, qty_original, "
        "qty_good, qty_rework, qty_scrap, qty_in_process) "
        "VALUES ('LOT-FULL', 'PN-20417', 'M05', 2, 2, 0, 0, 0)")
    conn.commit()
    conn.close()
    r = post_reading(client, tokens["inspector"], "LOT-FULL", 1, 25.004)
    assert r.status_code == 409
