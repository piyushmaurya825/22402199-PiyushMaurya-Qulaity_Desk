import pytest

from app import db as app_db


def post_reading(client, token, lot_id, sample_no, measured_mm):
    return client.post(
        f"/lots/{lot_id}/inspections",
        json={"sample_no": sample_no, "measured_mm": measured_mm},
        headers={"Authorization": f"Bearer {token}"},
    )


def post_split(client, token, lot_id, qty, purpose="REWORK"):
    return client.post(
        f"/lots/{lot_id}/split",
        json={"qty": qty, "purpose": purpose},
        headers={"Authorization": f"Bearer {token}"},
    )


def post_return(client, token, lot_id, qty, result):
    return client.post(
        f"/lots/{lot_id}/rework-return",
        json={"qty": qty, "result": result},
        headers={"Authorization": f"Bearer {token}"},
    )


def make_lot(conn, lot_id, part_no, machine, qty, **kw):
    conn.execute(
        "INSERT INTO lots (lot_id, part_no, machine, qty_original, "
        "qty_good, qty_rework, qty_scrap, qty_in_process, status, dispatch_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (lot_id, part_no, machine, qty, *kw.get("buckets", (0, 0, 0, qty)),
         kw.get("status", "IN_PRODUCTION"), kw.get("dispatch", "BLOCKED")))
    conn.commit()


def get_lot(client, lot_id):
    return client.get(f"/lots/{lot_id}").json()


def three_rework_readings(client, token, lot_id, start=1):
    """Record 3 REWORK readings so qty_rework == 3."""
    for i, v in enumerate([24.972, 24.970, 24.980], start=start):
        r = post_reading(client, token, lot_id, i, v)
        assert r.status_code == 201 and r.json()["disposition"] == "REWORK"


# ---------- split of 3 out of 100 ----------

def test_split_3_out_of_100(client, tokens):
    conn = app_db.get_conn()
    make_lot(conn, "LOT-T100", "PN-20417", "M05", 100)
    conn.close()

    three_rework_readings(client, tokens["inspector"], "LOT-T100")
    parent = get_lot(client, "LOT-T100")
    assert (parent["qty_good"], parent["qty_rework"], parent["qty_scrap"],
            parent["qty_in_process"]) == (0, 3, 0, 97)

    r = post_split(client, tokens["inspector"], "LOT-T100", 3)
    assert r.status_code == 201, r.text
    child = r.json()
    assert child["lot_id"] == "LOT-T100-RW1"
    assert child["parent_lot_id"] == "LOT-T100"
    assert child["part_no"] == "PN-20417"
    assert (child["qty_original"], child["qty_good"], child["qty_rework"],
            child["qty_scrap"], child["qty_in_process"]) == (3, 0, 0, 0, 3)
    assert (child["rework_count"], child["status"], child["dispatch_status"]) == \
        (1, "IN_PRODUCTION", "BLOCKED")

    # parent scope shrank to its remaining parts; buckets still sum to original
    parent = get_lot(client, "LOT-T100")
    assert parent["qty_original"] == 97
    assert (parent["qty_good"], parent["qty_rework"], parent["qty_scrap"],
            parent["qty_in_process"]) == (0, 0, 0, 97)

    # genealogy conservation: 97 + 3 == the 100 the lot started with
    conn = app_db.get_conn()
    total = conn.execute(
        "SELECT (SELECT qty_original FROM lots WHERE lot_id='LOT-T100') + "
        "(SELECT qty_original FROM lots WHERE lot_id='LOT-T100-RW1')").fetchone()[0]
    conn.close()
    assert total == 100

    # the split is audited
    conn = app_db.get_conn()
    audits = [dict(r) for r in conn.execute(
        "SELECT action, payload_json FROM audit_log WHERE action='SPLIT'").fetchall()]
    conn.close()
    assert len(audits) == 1
    assert '"child": "LOT-T100-RW1"' in audits[0]["payload_json"].replace("'", '"') or \
        "LOT-T100-RW1" in audits[0]["payload_json"]


def test_split_of_sibling_second_split(client, tokens):
    """A second rework split from the same parent gets the next RW suffix."""
    conn = app_db.get_conn()
    make_lot(conn, "LOT-T2", "PN-20417", "M05", 10)
    conn.close()
    three_rework_readings(client, tokens["inspector"], "LOT-T2")
    assert post_split(client, tokens["inspector"], "LOT-T2", 2).status_code == 201
    three_rework_readings(client, tokens["inspector"], "LOT-T2", start=4)  # 3 more -> qty_rework 3
    r = post_split(client, tokens["inspector"], "LOT-T2", 3)
    assert r.status_code == 201
    assert r.json()["lot_id"] == "LOT-T2-RW2"


# ---------- bad split ----------

def test_bad_split_rejects_and_rolls_back(client, tokens):
    conn = app_db.get_conn()
    make_lot(conn, "LOT-TB", "PN-20417", "M05", 100)
    conn.close()
    three_rework_readings(client, tokens["inspector"], "LOT-TB")  # buckets (0,3,0,97)

    # more than dispositioned REWORK
    r = post_split(client, tokens["inspector"], "LOT-TB", 5)
    assert r.status_code == 409
    assert "do not add up" in r.json()["detail"] or "REWORK" in r.json()["detail"]
    # more than the lot itself
    assert post_split(client, tokens["inspector"], "LOT-TB", 200).status_code == 409
    # non-positive qty and unknown purpose are 422
    assert post_split(client, tokens["inspector"], "LOT-TB", 0).status_code == 422
    assert post_split(client, tokens["inspector"], "LOT-TB", -1).status_code == 422
    assert post_split(client, tokens["inspector"], "LOT-TB", 3, purpose="GOOD").status_code == 422
    # splitting a lot with nothing dispositioned REWORK
    conn = app_db.get_conn()
    make_lot(conn, "LOT-TC", "PN-20417", "M05", 50)
    conn.close()
    assert post_split(client, tokens["inspector"], "LOT-TC", 1).status_code == 409
    # splitting a quarantined lot
    assert post_split(client, tokens["inspector"], "LOT-902", 1).status_code == 409

    # rejected splits left NO partial state: buckets untouched, no child created
    lot = get_lot(client, "LOT-TB")
    assert (lot["qty_good"], lot["qty_rework"], lot["qty_scrap"],
            lot["qty_in_process"], lot["qty_original"]) == (0, 3, 0, 97, 100)
    assert client.get("/lots/LOT-TB-RW1").status_code == 404


def test_split_auth_inspector_only(client, tokens):
    conn = app_db.get_conn()
    make_lot(conn, "LOT-TD", "PN-20417", "M05", 10)
    conn.close()
    three_rework_readings(client, tokens["inspector"], "LOT-TD")
    r = client.post("/lots/LOT-TD/split", json={"qty": 1})
    assert r.status_code == 401
    assert post_split(client, tokens["production_lead"], "LOT-TD", 1).status_code == 403
    assert post_split(client, tokens["quality_head"], "LOT-TD", 1).status_code == 403
    assert post_split(client, tokens["inspector"], "LOT-TD", 1).status_code == 201


# ---------- rework cap: 2 cycles, 3rd failure forces SCRAP ----------

def test_rework_cycle_cap_and_forced_scrap(client, tokens):
    conn = app_db.get_conn()
    make_lot(conn, "LOT-TE", "PN-20417", "M05", 6)
    conn.close()

    # cycle 1: split 3 reworked parts into LOT-TE-RW1
    three_rework_readings(client, tokens["inspector"], "LOT-TE")
    assert post_split(client, tokens["inspector"], "LOT-TE", 3).status_code == 201

    # re-inspection of RW1: 2 parts fail again (still reworkable)
    assert post_reading(client, tokens["inspector"], "LOT-TE-RW1", 1, 24.972).status_code == 201
    assert post_reading(client, tokens["inspector"], "LOT-TE-RW1", 2, 24.970).status_code == 201
    # FAIL below the cap tells the operator to split into the next cycle
    r = post_return(client, tokens["inspector"], "LOT-TE-RW1", 2, "FAIL")
    assert r.status_code == 409
    assert "split" in r.json()["detail"]
    assert post_split(client, tokens["inspector"], "LOT-TE-RW1", 2).status_code == 201
    rw2 = get_lot(client, "LOT-TE-RW2")
    assert rw2["rework_count"] == 2
    # RW1 still holds 1 uninspected part, so it is NOT a merged shell yet
    rw1 = get_lot(client, "LOT-TE-RW1")
    assert (rw1["status"], rw1["qty_original"], rw1["qty_in_process"]) == ("IN_PRODUCTION", 1, 1)

    # cycle 2 re-inspection: REWORK then SCRAP (not 2 consecutive -> no quarantine)
    assert post_reading(client, tokens["inspector"], "LOT-TE-RW2", 1, 24.972).status_code == 201
    assert post_reading(client, tokens["inspector"], "LOT-TE-RW2", 2, 25.028).status_code == 201

    # no 3rd cycle can ever be opened: split on a cycle-2 lot hits the cap
    r = post_split(client, tokens["inspector"], "LOT-TE-RW2", 1)
    assert r.status_code == 409 and "rework cap" in r.json()["detail"]

    # 3rd failure -> forced terminal SCRAP (the last failed part joins the scrapped one)
    r = post_return(client, tokens["inspector"], "LOT-TE-RW2", 1, "FAIL")
    assert r.status_code == 200, r.text
    rw2 = get_lot(client, "LOT-TE-RW2")
    assert (rw2["status"], rw2["dispatch_status"]) == ("CLOSED_SCRAP", "BLOCKED")
    assert (rw2["qty_rework"], rw2["qty_scrap"], rw2["qty_original"]) == (0, 2, 2)

    # forced scrap did not touch the parent; tree total still conserved (6)
    conn = app_db.get_conn()
    parent = conn.execute("SELECT * FROM lots WHERE lot_id='LOT-TE'").fetchone()
    total = conn.execute(
        "SELECT SUM(qty_original) FROM lots WHERE lot_id LIKE 'LOT-TE%'").fetchone()[0]
    audits = [r["action"] for r in conn.execute(
        "SELECT action FROM audit_log").fetchall()]
    conn.close()
    assert (parent["qty_original"], parent["qty_rework"], parent["qty_in_process"]) == (3, 0, 3)
    assert total == 6
    assert audits.count("FORCED_SCRAP") == 1


# ---------- rework return: PASS merges back to parent ----------

def test_rework_return_pass_merges_to_parent(client, tokens):
    conn = app_db.get_conn()
    make_lot(conn, "LOT-TF", "PN-20417", "M05", 6)
    conn.close()

    three_rework_readings(client, tokens["inspector"], "LOT-TF")
    assert post_split(client, tokens["inspector"], "LOT-TF", 3).status_code == 201
    # re-inspect RW1: 2 pass, 1 still reworkable
    assert post_reading(client, tokens["inspector"], "LOT-TF-RW1", 1, 25.004).status_code == 201
    assert post_reading(client, tokens["inspector"], "LOT-TF-RW1", 2, 25.010).status_code == 201
    assert post_reading(client, tokens["inspector"], "LOT-TF-RW1", 3, 24.972).status_code == 201

    r = post_return(client, tokens["inspector"], "LOT-TF-RW1", 2, "PASS")
    assert r.status_code == 200, r.text
    child = r.json()
    assert (child["qty_good"], child["qty_original"]) == (0, 1)
    assert child["status"] == "IN_PRODUCTION"  # 1 reworkable part remains

    parent = get_lot(client, "LOT-TF")
    # 2 good parts merged back; parent scope grew to match its buckets
    assert (parent["qty_good"], parent["qty_rework"], parent["qty_in_process"],
            parent["qty_original"]) == (2, 0, 3, 5)

    # cannot return more good parts than exist
    assert post_return(client, tokens["inspector"], "LOT-TF-RW1", 2, "PASS").status_code == 409

    # the remaining reworkable part goes to cycle 2, passes there, and chains home
    assert post_split(client, tokens["inspector"], "LOT-TF-RW1", 1).status_code == 201
    assert get_lot(client, "LOT-TF-RW1")["status"] == "IN_PRODUCTION"  # empty shell
    assert post_reading(client, tokens["inspector"], "LOT-TF-RW2", 1, 25.002).status_code == 201
    r = post_return(client, tokens["inspector"], "LOT-TF-RW2", 1, "PASS")
    assert r.status_code == 200  # merges into RW1 (its direct parent)
    rw1 = get_lot(client, "LOT-TF-RW1")
    assert (rw1["qty_good"], rw1["qty_original"]) == (1, 1)
    # second hop: RW1 hands the part up to the root lot and retires as a shell
    r = post_return(client, tokens["inspector"], "LOT-TF-RW1", 1, "PASS")
    assert r.status_code == 200
    assert get_lot(client, "LOT-TF-RW1")["status"] == "CLOSED_MERGED"

    # everything is home: 3 good on the parent, scope back to the full 6
    parent = get_lot(client, "LOT-TF")
    assert (parent["qty_good"], parent["qty_original"]) == (3, 6)
    conn = app_db.get_conn()
    total = conn.execute(
        "SELECT SUM(qty_original) FROM lots WHERE lot_id LIKE 'LOT-TF%'").fetchone()[0]
    conn.close()
    assert total == 6


def test_rework_return_rejections(client, tokens):
    conn = app_db.get_conn()
    make_lot(conn, "LOT-TG", "PN-20417", "M05", 6)
    conn.close()
    three_rework_readings(client, tokens["inspector"], "LOT-TG")
    assert post_split(client, tokens["inspector"], "LOT-TG", 3).status_code == 201

    # root lots cannot "return"
    assert post_return(client, tokens["inspector"], "LOT-TG", 1, "PASS").status_code == 409
    # more good parts than re-inspected
    assert post_return(client, tokens["inspector"], "LOT-TG-RW1", 1, "PASS").status_code == 409
    # more failed parts than failed
    assert post_return(client, tokens["inspector"], "LOT-TG-RW1", 1, "FAIL").status_code == 409
    # closed lots cannot return (LOT-902 seeded QUARANTINED; use a closed one)
    assert post_return(client, tokens["inspector"], "LOT-902", 1, "PASS").status_code == 409
    # unknown lot
    assert post_return(client, tokens["inspector"], "LOT-NOPE", 1, "PASS").status_code == 404
    # non-positive qty / bad result are 422
    assert post_return(client, tokens["inspector"], "LOT-TG-RW1", 0, "PASS").status_code == 422
    assert post_return(client, tokens["inspector"], "LOT-TG-RW1", 1, "OK").status_code == 422
