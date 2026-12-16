# ASSUMPTIONS

Decisions taken where the brief is ambiguous or stakeholders conflict. Each one is small enough to revisit; the risky ones are flagged.

1. **Conflict: Vikram (freeze whole lots) vs Sanjay (ship verified-good sub-lots).** Resolution: auto-quarantine applies to the parent's *remaining* in-process quantity and to child lots still open/in-rework at trigger time; sub-lots already verified good (or shipped) before the trigger stay shippable. Rationale: "zero escapes" is satisfied because anything shipped was positively covered by PASS readings before the fault. Revisit if: the plant wants stricter retroactive containment (then verified sub-lots would also freeze).

2. **"Verified good" is proven and signed off, not assumed.** A sub-lot may be carved out of a quarantined parent only if every part in it is covered by a PASS reading **and** a quality_head signs the release (production_lead can request, not approve); the carve-out is logged. We do not trust "40 pieces were packed" without readings and a signature backing them.

3. **Consecutive means back-to-back non-voided SCRAP readings on the same lot.** A PASS, REWORK, or voided reading between two SCRAPS breaks the streak. A reading only leaves the streak once its void is **approved** (quality_head for SCRAP voids) — pending void requests don't change containment.

4. **Voids are request/approve, never delete.** An inspector requests a void with a mandatory written reason; a **quality_head must approve** any void of a SCRAP reading. Only after approval is the streak recomputed and quarantine lifted. Inspectors alone cannot lift a quarantine. The system flags **plausible 10× typos** — `value × 10` or `value ÷ 10` lands in spec (250.04 vs 25.004) — as a hint for the approver, but a flag never auto-voids or auto-lifts anything; it just makes the reason verifiable. *Riskiest assumption:* a quality_head must be reachable mid-shift; until approval, a genuine typo keeps the lot frozen (fail-closed by design). Revisit if: shifts need a delegate approver role.

5. **Never-delete applies to readings specifically; lots get terminal statuses** (`CLOSED_SCRAP`, `SHIPPED`) rather than deletion. No destructive endpoint exists at all.

6. **Part conservation is enforced in-transaction, not by convention.** Lots carry four quantity buckets (`good / rework / scrap / in_process`) that must always sum to `qty_original`; every split/scrap/return moves parts between buckets and writes a `splits` row in one `BEGIN IMMEDIATE` transaction; a split that would drive any bucket negative is rejected. SQLite's single-writer model is relied on for concurrency — acceptable at plant scale (12 machines, hourly samples).

7. **Rework cap counts passes per lineage branch.** A child rework lot inherits its parent's `rework_pass + 1`; at the 3rd failure the child is forced to terminal SCRAP, not the untouched parent siblings.

8. **Dispatch requires explicit clearance — no sample-based shipping.** Sampling during production (60 samples/shift) is for early defect detection only; it never clears a lot. A lot is cleared solely by `POST /lots/{id}/final-inspection` passing with **zero parts left in process** (status → `CLEARED_FOR_DISPATCH`); a final FAIL auto-quarantines. A quarantined lot clears only via a quality_head-signed 100% containment sort. The dispatch gate therefore never allows on sampling evidence alone. Revisit if: the plant wants rolling clearance during production.

9. **Spec gaps and missing limits are NOT-PASS.** The brief's tolerance table has gaps between defined bands (e.g. PN-20417 between 24.984 and 24.985 mm; PN-20901 between 0.030 and 0.031 mm) and **PN-20533 has no upper auto-scrap limit** (> 42.080 mm is undefined). Rule: a value is PASS only if strictly inside spec tolerance; anything else is NOT-PASS and is classified conservatively — inside a stated reworkable band *or in a gap between bands* → REWORK (borderline parts keep a rework chance, but never ship unverified); beyond a rework ceiling, including PN-20533's undefined upper region → SCRAP. The classifier is **total**: every measurable value maps to exactly one disposition, so the streak/containment logic has no undefined inputs. Revisit if: metrology supplies exact boundary semantics.

10. **Dispatch check scope:** allow only `CLEARED_FOR_DISPATCH`/`SHIPPED` lots with clean lineage. Deny on quarantined lot, quarantined ancestor/descendant, still-in-production, or any unresolved non-voided SCRAP reading on the lot or its rework children. Anything unknown/erroring = deny (fail-closed), enforced with a hard query-timeout guard so a slow DB still answers within the 50 ms budget.

11. **Scale & runtime:** single FastAPI process, SQLite WAL, LAN-only :8080, no Docker required. Plant load (12 machines, hourly samples, one dispatch poller) is orders of magnitude below SQLite limits, which is what makes the < 50 ms guarantee realistic without caching.

12. **Auth is minimal:** 4-digit PINs (hashed at rest) for humans, one API key for the dispatch scanner, no sessions/JWTs — the threat model is plant-floor misuse, not the internet.

13. **Seed data:** the brief's LOT-901/902 and three INSP readings are loaded by a seed script so every flow is demoable immediately; the seed is clearly marked as demo data, not production.
