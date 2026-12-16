# Prompts

1. read the brief pdf, don't write code yet. draft a short DESIGN.md (max 2 pages) and ASSUMPTIONS.md for this quality desk API. use python fastapi + sqlite. cover lot genealogy, part count conservation, quarantine reaching child lots, typo void flow (never delete a reading), and the dispatch check failing closed under 50ms.

2. update DESIGN.md and ASSUMPTIONS.md, no code yet. fixes: 1) lots should use 4 qty columns (good, rework, scrap, in_process) that always sum to original qty, not a single qty_current. 2) voids: inspector requests with a reason, quality_head approves if the original reading was SCRAP, only then recompute the streak and lift quarantine. only plausible 10x typos can be flagged. inspectors alone can't lift a quarantine. 3) remove the sample-based shipping assumption, dispatch is ALLOW only for a lot that was explicitly cleared after final inspection, add how a lot gets cleared. 4) releasing a verified-good sub-lot needs PASS readings plus quality_head sign-off. 5) add an assumption that values in gaps between spec ranges and the missing PN-20533 upper scrap limit are treated as not-pass.

3. set up a fastapi + sqlite project. tables: users, parts_spec, lots (parent_lot_id, qty_good, qty_rework, qty_scrap, qty_in_process, rework_count, status, dispatch_status), inspections (append only), voids, audit_log. add a check so the 4 quantities always add up to the original qty. seed the 3 part specs, LOT-901, LOT-902, the 3 readings and the 3 users from the brief. use wal mode.

4. add a function that classifies a measured value as PASS, REWORK or SCRAP using the parts_spec table. if a value falls in a gap between ranges, treat it as not-pass. write unit tests for all 3 parts including boundary values, and 25.028 on PN-20417 must be SCRAP.

5. add PIN login that returns a token with the user's role, plus a role check helper. dispatch scanner uses an api key.

6. add POST /lots/{id}/inspections (inspector only). after each reading, if the last 2 non-voided readings are both SCRAP, or a final inspection fails, quarantine the lot and all its child lots in one transaction and set dispatch_status to BLOCKED. add a test with readings 25.004, 24.972, 25.028, 25.030.

7. add POST /lots/{id}/split to create child lots like LOT-901-RW1. use one BEGIN IMMEDIATE transaction and reject the split if quantities don't add up. add a rework return endpoint with max 2 cycles, and the 3rd failure forces SCRAP. add tests for a split of 3 out of 100, and a bad split.