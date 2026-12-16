"""Disposition classifier. Pure function of (spec row, measured value).

Rules (ASSUMPTIONS #9):
- PASS only if strictly inside spec tolerance.
- NOT-PASS is classified conservatively: below spec -> REWORK if at or above the
  scrap floor, else SCRAP; above spec -> REWORK if at or below the scrap ceiling
  (or the rework ceiling when the scrap limit is undefined, e.g. PN-20533), else SCRAP.
The classifier is total: every measurable value maps to exactly one disposition.
"""
from typing import Any

import sqlite3


def load_spec(conn: sqlite3.Connection, part_no: str) -> Any:
    """Fetch a part's spec row from the parts_spec table."""
    spec = conn.execute("SELECT * FROM parts_spec WHERE part_no = ?", (part_no,)).fetchone()
    if spec is None:
        raise ValueError(f"unknown part_no: {part_no}")
    return spec


def classify_measured(conn: sqlite3.Connection, part_no: str, measured: float) -> str:
    """Classify a measured value against the spec stored in parts_spec.

    A value falling in a gap between ranges is NOT-PASS (it can never be PASS);
    it is dispositioned REWORK or SCRAP per the conservative rules below.
    """
    return classify(load_spec(conn, part_no), measured)


def classify(spec: Any, measured: float) -> str:
    if spec["spec_min"] <= measured <= spec["spec_max"]:
        return "PASS"
    if measured < spec["spec_min"]:
        floor = spec["scrap_below"]
        return "SCRAP" if (floor is not None and measured < floor) else "REWORK"
    ceiling = spec["scrap_above"]
    if ceiling is None:
        ceiling = spec["rework_max"]  # undefined upper scrap limit -> rework ceiling bounds rework
    return "SCRAP" if (ceiling is not None and measured > ceiling) else "REWORK"


def typo_plausible(spec: Any, measured: float) -> bool:
    """SUSPECTED_TYPO hint: value x10 or /10 lands in spec or the reworkable range."""
    for candidate in (measured * 10, measured / 10):
        if classify(spec, candidate) in ("PASS", "REWORK"):
            return True
    return False
