# DESIGN — Quality Inspection & Scrap Containment Desk

**Stack:** Python 3.12 + FastAPI + SQLite (WAL mode), single process, no external services. LAN-only on `:8080`.

## 1. Data Model (SQLite)

Six tables; every state change is a row, nothing is ever deleted.

- **users** — `name, role (inspector | production_lead | quality_head | scanner), pin_hash / api_key`. Seeded: Deepa/1111, Sanjay/2222, Vikram/3333, Dispatch Scanner (API key, read-only).
- **lots** — `lot_id PK, part_no, machine, qty_good, qty_rework, qty_scrap, qty_in_process, qty_original, status, parent_lot_id, rework_pass (0–2), created_at`. The **four qty buckets always sum to `qty_original`** — enforced in-transaction on every mutation; there is no free-floating counter to drift. Statuses: `IN_PRODUCTION → QUARANTINED | CLEARED_FOR_DISPATCH | CLOSED_SCRAP | SHIPPED`. Genealogy via `parent_lot_id` self-reference; full lineage is a recursive walk (CTE) up/down the tree.
- **readings** — append-only. `insp_id, lot_id, sample_no, measured_mm, disposition (PASS | REWORK | SCRAP), inspector_id, ts, is_voided (0/1), void_reason, voided_by, voided_at`. **Voids never delete a row** — `is_voided` flips and the original value stays queryable forever.
- **splits** — `split_id, parent_lot_id, child_lot_id, qty_moved, qty_remaining_parent, ts, by`. The conservation ledger.
- **quarantine_events** — `event_id, lot_id, trigger (TWO_CONSECUTIVE_SCRAP | FINAL_FAIL | PROPAGATED | CONTAINMENT_SORT_PASS), source_lot_id, ts, released_by (quality_head, nullable)`.
- **audit_log** — every mutating endpoint writes `(ts, actor, action, payload_json)`.

Spec limits (PN-20417/20533/20901) live in a small dict/config, so disposition logic = pure function of `(part_no, measured_mm) → PASS | REWORK | SCRAP`.

## 2. Disposition & Auto-Quarantine

- **Sample entry (Deepa):** `POST /readings` → value is classified instantly → returns PASS / REWORK / SCRAP. No wall charts. Each reading moves exactly one part between buckets (`qty_in_process → qty_good / qty_rework / qty_scrap`) in the same transaction, so counts and dispositions never diverge.
- **Rework split:** `POST /lots/{id}/split` with `qty` and `purpose=REWORK` → creates child lot `LOT-901-RW1` and atomically moves `qty` parts out of the parent's `qty_rework` bucket into the child's (both lots' buckets re-sum to their own originals in the same transaction). Child starts `IN_PRODUCTION` with `rework_pass = parent.rework_pass + 1` when it comes back from rework.
- **Rework cap:** a lot with `rework_pass == 2` that fails again is force-dispositioned **terminal SCRAP**; the API refuses further rework splits on it.
- **Auto-quarantine:** 2 *consecutive* SCRAP readings (only non-voided, **approved** readings count — see §5) or a failed final inspection → lot status flips to `QUARANTINED` and its `qty_in_process` bucket is frozen; event logged. Dispatch is then hard-blocked.

## 3. Quarantine Propagation to Children (the LOT-901-A question)

Rule: **quarantine is contagious downstream, never upstream, and never retroactively removes an already-good disposition.**

At trigger time on LOT-901:
- Parent's remaining `in_process` qty → QUARANTINED.
- Child lots split **before** the trigger that are already `CLEARED_FOR_DISPATCH`/`SHIPPED` (verified good, e.g. the 40 packed pieces) → untouched, still shippable.
- Child lots split before the trigger but still `IN_PRODUCTION` or in rework → **propagated QUARANTINED** (source = parent event), because their process context is suspect.
- Any split created **after** a parent is quarantined inherits QUARANTINED at creation.
- Escape hatch (Sanjay's truck): `POST /quarantine/{lot_id}/release-sublot` — production_lead may *request* a verified-good sub-lot be carved out of a quarantined parent, but it takes effect only if (a) every part in it is covered by a PASS reading **and** (b) a **quality_head signs off** with their PIN. A full quarantine is released only by quality_head after a 100% containment sort (`CONTAINMENT_SORT_PASS`).

This resolves the Deepa/Vikram vs Sanjay conflict: containment defaults to maximum safety; shippable sub-lots must be *positively proven* good, not assumed.

## 4. Part-Count Conservation

Invariant: for every lot, `qty_good + qty_rework + qty_scrap + qty_in_process == qty_original`, checked in the same SQLite transaction as every split/return/scrap. Conservation holds across genealogy too: every split or rework return moves `qty` parts *and* shifts `qty_original` scope between parent and child by the same amount, so the sum of `qty_original` over a lot's whole lineage always equals what the root lot was created with — parts are never created or lost. Concurrency is handled by SQLite's single-writer lock + `BEGIN IMMEDIATE` on mutation endpoints, so two concurrent splits serialize; each re-reads the buckets inside the transaction and the split is rejected if it would drive any bucket negative. A CHECK constraint at the DB level plus an in-transaction guard in the service layer make conservation enforced, not just asserted.

## 5. Typo Void Flow (never delete a reading)

- `POST /readings/{id}/void-request` with mandatory `reason` (≥ 5 chars) + inspector PIN. The row is **never deleted or edited**: the request is recorded against the reading (`VOID_REQUESTED` + reason + actor + timestamp). Until approved, the reading still counts in streaks and counters.
- **Quality_head gate:** if the original disposition was **SCRAP** — i.e. voiding it could change the containment streak — the request stays `PENDING` until a quality_head approves (`POST /void-requests/{id}/approve|reject`, PIN). Only then does `is_voided=1` take effect, the consecutive-SCRAP streak is **recomputed excluding the voided reading**, and an auto-quarantine it triggered is **lifted** — the lift is itself an audit event naming the voided reading. PASS/REWORK voids (cosmetic typos that can't affect containment) may be closed by the inspector alone.
- **10× typo flag:** at entry time the system checks whether `value × 10` or `value ÷ 10` lands inside the part's spec or reworkable range and flags the reading `SUSPECTED_TYPO` (e.g. 250.04 → 25.004 ∈ spec for PN-20417). The flag is a *hint surfaced in the approval UI* — it makes Deepa's fat-finger claim plausible for Vikram to approve — but it never auto-voids or auto-lifts anything. A SCRAP void approved without a 10× flag still works, but the audit trail shows it was not a flagged plausible typo.
- **Inspectors alone can never lift a quarantine.** Reversal happens only through the quality_head-approved void path or a later containment sort.
- Original value stays queryable forever; quality_head reviews all voids via `GET /readings?voided=true`.

## 6. Dispatch Check — fail-closed, < 50 ms

`GET /dispatch/check/{lot_id}` (API key, read-only):

1. **Deny on anything but an explicit clearance.** ALLOW **only** for a lot whose status is `CLEARED_FOR_DISPATCH` (or already `SHIPPED`) with clean lineage. Everything else DENYs: unknown lot → DENY; `QUARANTINED` → DENY; any ancestor or descendant lot quarantined (one indexed recursive CTE) → DENY; `IN_PRODUCTION` (never final-inspected) → DENY; any **unresolved non-voided SCRAP** reading on the lot or its rework children → DENY.

   **How a lot gets cleared:** `POST /lots/{id}/final-inspection` (inspector/quality_head) is the only path to `CLEARED_FOR_DISPATCH` for a normal production lot. It first rejects if any `qty_in_process` parts remain undispositioned; then records the final result — PASS → `CLEARED_FOR_DISPATCH` (dispatch gate now allows), FAIL → auto-`QUARANTINED` (`FINAL_FAIL` trigger). A quarantined lot reaches `CLEARED_FOR_DISPATCH` only via quality_head's signed 100% containment sort (`CONTAINMENT_SORT_PASS`), which requires every part in the lot to have a final disposition. There is no sample-based shipping shortcut: the final inspection covers the lot, not a sample.
2. **Exceptions fail closed:** DB error, timeout (hard 25 ms statement guard), or any unexpected condition → HTTP 403 `status=AMBIGUOUS, allowed=false`. The check never returns "allow" by default.
3. **Latency:** SQLite in WAL mode — dispatch reads don't block behind inspection writes; `lot_id`/`parent_lot_id`/`status` are indexed; the whole check is 1–2 indexed queries against a local file (sub-ms). No caching layer, so there's no stale-allow risk. Load test in README verifies p99 < 50 ms with concurrent writers.

## 7. API Surface (vertical slice)

Auth: PIN in header for humans, API key for scanner. Endpoints: `POST /readings`, `POST /readings/{id}/void-request`, `POST /void-requests/{id}/approve|reject` (quality_head required for SCRAP), `POST /lots`, `POST /lots/{id}/split`, `POST /lots/{id}/final-inspection`, `POST /quarantine/{id}/release-sublot` (production_lead request + quality_head sign-off), `POST /quarantine/{id}/sort-pass` (quality_head), `GET /lots/{id}/genealogy`, `GET /dispatch/check/{lot_id}`, `GET /audit`. Seed script loads the brief's LOT-901/902 sample data. Tests cover: bucket conservation (sum == original) under concurrent splits, rework cap, consecutive-scrap quarantine + child propagation, typo void request → quality_head approval → streak recompute + quarantine lift, dispatch fail-closed (including DB-error injection).
