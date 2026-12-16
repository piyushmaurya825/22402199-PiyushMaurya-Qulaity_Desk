# Quality Inspection & Scrap Containment Desk

FastAPI + SQLite (WAL) API for Unit-2 quality desk: sample inspection with
automatic PASS/REWORK/SCRAP disposition, lot genealogy with strict part-count
conservation, auto-quarantine of a lot tree on 2 consecutive SCRAP readings,
and a 2-cycle rework cap that forces terminal SCRAP on the 3rd failure.

Design decisions live in `DESIGN.md` and `ASSUMPTIONS.md`.

## Requirements

- Python 3.11+ (tested on 3.13)

## Run

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

On startup the app creates `data/quality_desk.db` in WAL mode, applies
`app/schema.sql`, and runs an idempotent seed (3 users, dispatch scanner key,
3 part specs, LOT-901 / LOT-902, the 3 brief readings). No separate migrate or
seed step is needed. Delete `data/quality_desk.db*` to reset.

Interactive API docs: http://127.0.0.1:8080/docs

## Configuration

Set via environment variables (see `.env.example`); `.env` is gitignored.

| Variable | Purpose | Default |
|---|---|---|
| `QUALITY_DESK_SECRET` | HMAC secret for login tokens | auto-generated into `data/secret.key` |
| `QUALITY_DESK_SCANNER_KEY` | API key for the dispatch scanner (`X-API-Key`) | `dispatch-scanner-local-key` (local dev only) |

> `.env` is not auto-loaded by the app. Export the variables in your shell, or
> use uvicorn's `--env-file .env`: `uvicorn app.main:app --port 8080 --env-file .env`.

## Seed data

| User | PIN | Role |
|---|---|---|
| Deepa | 1111 | `inspector` |
| Sanjay | 2222 | `production_lead` |
| Vikram | 3333 | `quality_head` |
| Dispatch Scanner | (API key) | `scanner` |

- Part specs: PN-20417 (bore 25.000 ± 0.015), PN-20533 (OD 42.000 ± 0.020, no upper scrap limit), PN-20901 (flatness 0–0.030).
- Lots: `LOT-901` (PN-20417, M05, 100 pcs, `IN_PRODUCTION`) with readings 25.004 → PASS, 24.972 → REWORK, 25.028 → SCRAP, leaving buckets good=1, rework=1, scrap=1, in_process=97; `LOT-902` (PN-20533, M09, 50 pcs, `QUARANTINED`).

## Auth

- Humans: `POST /auth/login` with `{"name": "Deepa", "pin": "1111"}` → returns
  `{"token", "user"}`. Send `Authorization: Bearer <token>` on protected routes.
  The token is HMAC-signed and carries the role; it expires after 8 hours.
- Scanner: `X-API-Key: <QUALITY_DESK_SCANNER_KEY>`.
- Role checks are enforced per endpoint (`require_roles(...)`); missing or
  invalid tokens get 401, wrong roles get 403.

## Endpoints

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/health` | none | liveness |
| POST | `/auth/login` | none | PIN login → token + role |
| GET | `/users/me` | any bearer | current user |
| GET | `/parts-specs` | none | list part specs |
| GET | `/lots` | none | list lots |
| GET | `/lots/{lot_id}` | none | lot + its readings, genealogy fields |
| POST | `/lots/{lot_id}/inspections` | inspector | record reading; classifies, moves one part between buckets, auto-quarantines the lot tree if last 2 non-voided readings are both SCRAP |
| POST | `/lots/{lot_id}/split` | inspector | split `qty` REWORK-dispositioned parts into child lot `...-RW1` (rework cycle `rework_count+1`, max 2) |
| POST | `/lots/{lot_id}/rework-return` | inspector | `result: PASS` merges good parts to parent; `result: FAIL` on cycle 2 forces terminal SCRAP |

### Example

```powershell
# login
$login = Invoke-RestMethod -Method Post http://127.0.0.1:8080/auth/login `
  -ContentType 'application/json' -Body '{"name":"Deepa","pin":"1111"}'
$h = @{ Authorization = "Bearer $($login.token)" }

# inspect LOT-901 — 4th reading 25.030 is the 2nd consecutive SCRAP -> quarantine
Invoke-RestMethod -Method Post http://127.0.0.1:8080/lots/LOT-901/inspections `
  -Headers $h -ContentType 'application/json' `
  -Body '{"sample_no":4,"measured_mm":25.030}'

Invoke-RestMethod http://127.0.0.1:8080/lots/LOT-901
```

Response fields on a reading: `insp_id, lot_id, disposition, typo_flag,
lot_status, dispatch_status, quarantined, quarantined_lots`.

## Rules enforced

- **Disposition**: PASS only inside `[spec_min, spec_max]`; gaps between bands and PN-20533's missing upper scrap limit are NOT-PASS (classified REWORK up to the rework ceiling, SCRAP beyond).
- **Part conservation**: `qty_good + qty_rework + qty_scrap + qty_in_process = qty_original` per lot, enforced by a DB `CHECK` and re-checked in every mutating transaction; splits/returns shift `qty_original` scope by the same qty so the lineage total never changes.
- **Auto-quarantine**: last 2 non-voided readings both SCRAP, or a failed final inspection, quarantines the lot and all open descendants (`QUARANTINED`, `dispatch_status = BLOCKED`) in the same `BEGIN IMMEDIATE` transaction. Already cleared/shipped sub-lots are untouched.
- **Rework cap**: max 2 cycles per lineage branch (DB `CHECK` on `rework_count`); the 3rd failure forces terminal `CLOSED_SCRAP`.
- **Append-only readings**: DB triggers reject `UPDATE`/`DELETE` on `inspections`; void state lives in the separate `voids` table.

## Tests

```powershell
pip install -r requirements.txt
python -m pytest tests -q
```

86 tests covering disposition classifier boundaries for all 3 parts, part
conservation and append-only triggers, PIN/API-key auth and role checks,
reading auto-quarantine (incl. the brief's 25.004 / 24.972 / 25.028 / 25.030
sequence), and split / rework-return flows.

## Not yet implemented

Void request/approve endpoints, final inspection and containment-sort release,
verified-good sub-lot release, `GET /dispatch/check/{lot_id}`, and a
genealogy endpoint — see `DESIGN.md` section 7.
