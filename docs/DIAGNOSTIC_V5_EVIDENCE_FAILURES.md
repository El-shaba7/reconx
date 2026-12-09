# v5 Evidence-Validation Failures — Diagnostic Table

Every row below is established from raw persisted artifacts of
`runs/reconx-bc-v5-20261017-004819/pilot-v1` — `run_result.json`
(`spec_updates[].raw_response`, `.error`), the analyst prompt files, the
`prompt_budget_checks[].evidence_ids_shown` record and the ledger.

**Method note.** The root cause for each row was established by locating the
cited ID in (a) the raw reply, (b) the prompt that reply answered, and (c) the
ledger. Where the artifacts could not settle a question, that is stated rather
than inferred. Prior to v5 the raw replies were not persisted at all, which is
why the v4 "20/22 omitted JSON" claim was never verifiable; v5 persists them
(bounded at 65,536 chars), and every row below is checkable.

Legend for *cited id exists in ledger / shown in prompt*:
**Y/Y** = citable · **Y/N** = real but omitted by bounded selection ·
**N/N** = hallucinated.

| # | cell | rnd | failure class | cited evidence id(s) | in ledger | in prompt | kind | root cause |
|---|------|-----|---------------|----------------------|-----------|-----------|------|-----------|
| 1 | binint_rep0 | 1 | `evidence_validation_failed` | `binint_armC_rep0#round0` | Y | Y (as `candidate_id`) | compile event | **A′ — genuine object, wrong namespace.** Real persisted `compile_events` row (`candidate_id`, `compiler_exit=1`). Serialized into the prompt with no marker that it was not citable. Not a hallucination. |
| 2 | binint_rep0 | 2 | `evidence_validation_failed` | *(empty list)* | – | – | – | **E — missing `evidence_ids`.** 4 citable `obs_id`s were available; the model emitted `evidence_ids: []`. |
| 3 | binint_rep0 | 3 | `evidence_validation_failed` | `binint_armC_rep0#round2` | Y | Y (as `candidate_id`) | compile event | **A′** (as row 1) |
| 4 | binint_rep1 | 1 | `evidence_validation_failed` | `binint_armC_rep1#round0` | Y | Y | compile event | **A′** |
| 5 | binint_rep1 | 2 | `evidence_validation_failed` | `binint_armC_rep1#round1` | Y | Y | compile event | **A′** |
| 6 | binint_rep1 | 3 | `evidence_validation_failed` | `binint_armC_rep1#round2` | Y | Y | compile event | **A′** |
| 7 | cksum_rep1 | 1 | `evidence_validation_failed` | *(empty list)* | – | – | – | **E** — 7 citable ids were available (4 obs + 3 cex). |
| 8 | kvparse_rep0 | 1 | `evidence_validation_failed` | `kvparse_armC_rep0#round0` | Y | Y | compile event | **A′** |
| 9 | kvparse_rep0 | 2 | `evidence_validation_failed` | `kvparse_armC_rep0#round1` | Y | Y | compile event | **A′** |
| 10 | kvparse_rep0 | 3 | `evidence_validation_failed` | `kvparse_armC_rep0#round2` | Y | Y | compile event | **A′** |
| 11 | pktdec_rep1 | 1 | `evidence_validation_failed` | *(empty list)* | – | – | – | **E** — 7 citable ids available. |
| 12 | rld_rep1 | 3 | `evidence_validation_failed` | `rld_armC_rep1#cex007#oracle` | Y | Y (as `oracle_obs_id`) | oracle observation | **C — real ledger id, non-citable by design, indistinguishable in the prompt.** `arms.py:1175` creates `obs_id = f"{cx.cex_id}#oracle"` as a genuine `observations` row. It is deliberately excluded from the citable set (the counterexample already carries the oracle output), but the prompt printed it beside `cex_id` with no marker. **Implementation/prompt defect, not model error.** |

## Summary by category

| Category | Count | Share |
|---|---|---|
| **A′** hallucinated id | **0** | 0 % |
| **B** real ledger id omitted by bounded selection | **0** | 0 % |
| **C** real id serialized in prompt but rejected — parser/normalization/prompt defect | **1** | 8.3 % |
| **D** evidence type not eligible for the operation | **8** | 66.7 % |
| **E** missing/empty `evidence_ids` | **3** | 25.0 % |
| **F** other | **0** | 0 % |

## Findings that change the interpretation

1. **No id in any of the 12 failures was a hallucination.** Every cited id
   names a real persisted object. The failure mode was entirely a
   **contract-declaration defect**: the prompt did not state which ids were
   citable, and it printed two non-citable ids (`oracle_obs_id`, compile-event
   `candidate_id`) in the same visual style as the citable ones.
2. **Bounded selection was never implicated.** In all 8 compile-event rows,
   citable `obs_id`s were present and shown; the model chose to reason about
   the compile failure instead. No row is attributable to prompt-size reduction.
3. **The `#oracle` id is a genuine ledger object**, established at
   `arms.py:1175`. Rejecting it was correct; failing to mark it non-citable was
   the bug.
4. **Eligibility was never expressed as a rule.** The model reasoned
   ("these are only compilation failures, nothing to change") in all 12 rows
   and reached a defensible conclusion each time, but had no way to express
   "I considered only non-citable material" within the contract.

## The repair (v6, `recon-delta-v2`)

Smallest change that fixes the actual mismatches without weakening validation:

1. **`CITABLE EVIDENCE IDS` block** rendered into every refinement prompt from
   exactly the set the validator will accept — so prompt and validator are
   provably the same set (`tests/test_evidence_provenance_v6.py::
   test_prompt_declares_exact_citable_set`).
2. **`oracle_obs_id` → `oracle_ref (cross-reference only, NOT citable)`** —
   fixes the genuine row-12 defect at its source.
3. **`candidate_id` → `candidate_id (NOT CITABLE)`** and the compile-event
   header now says "NOT citable in `evidence_ids`" — fixes A′.
4. **Empty `evidence_ids` admissible only for a pure no-change reply**
   (`spec_delta == []` and `no_change == true`). Such a reply cannot mutate the
   specification, so this is not a weakening; any operation still requires ≥1
   citable id, and invalid citations still reject the whole delta atomically.
5. **Audit persistence**: every attempt now stores `allowed_evidence_ids`,
   `cited_evidence_ids` and a stable `failure_reason`
   (`citation_not_in_citable_set`, `anchor_not_unique_verbatim`,
   `delta_shape_violation`, `unparseable_reply`).

Not done, deliberately: no arbitrary-suffix acceptance, no acceptance of ids
from the full ledger, and no silent dropping of invalid ids.

## Verification of the repair

`evidence_validation_failed` went **12 → 0**. Overall valid-delta compliance
rose **18/30 (60.0 %) → 17/20 (85.0 %)**. The three residual failures are
`invalid_json` — genuine model-side syntax errors (unescaped control characters
and quotes inside long `justification` strings), all at round 3, correctly
classified and correctly rejected. Accuracy did not improve; see
`BC_V6_REPORT.md`.