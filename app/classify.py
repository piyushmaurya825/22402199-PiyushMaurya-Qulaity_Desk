"""Disposition classifier. Pure function of (spec row, measured value).

Rules (ASSUMPTIONS #9):
- PASS only if strictly inside spec tolerance.
- NOT-PASS is classified conservatively: below spec -> REWORK if at or above the
  scrap floor, else SCRAP; above spec -> REWORK if at or below the scrap ceiling
  (or the rework ceiling when the scrap limit is undefined, e.g. PN-20533), else SCRAP.
The classifier is total: every measurable value maps to exactly one disposition.
"""
from typing import Any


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
