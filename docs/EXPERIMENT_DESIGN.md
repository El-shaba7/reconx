# Experiment Design — Counterexample-Guided Agentic Reconstruction

Status: **pre-registered for the confirmatory pilot**. These rules are frozen
before the confirmatory run and must not change once it has begun. Mock runs
are NON-EXPERIMENTAL pipeline checks only.

*Historical note (see §10).* A non-confirmatory real-model diagnostic run
(`runs/pilot-real-20261016-020531/pilot-v1`) was executed before this version
was written. The prompt text, the failure policy and the output-token budget
were subsequently updated **in response to that diagnostic run's observed
behaviour**. That run was never evaluated and is non-evidential; the rules
below are frozen for the *confirmatory* run, not retroactively for it.

## 1. Research question

Does iterative counterexample feedback improve the held-out behavioral
agreement of a reconstructed program, and does routing feedback through an
evidence ledger with Analyst/Implementer role separation (Arm C) improve on
handing raw counterexamples directly to the implementer (Arm B)?

## 2. System under test

Five custom C targets (`targets/*.c`), each compiled with `-O2`, stripped,
and treated as a black box `B`. Programs read all of stdin and their full
observable behavior is the triple

    O(x) = (stdout_bytes, stderr_bytes, exit_code)

compared **byte-exactly** in every stage. Protocol conventions (applied
identically to oracle and candidates, in every arm):

* timeout → exit code 124, `timed_out=true`, empty streams;
* output above the capture cap → truncated streams, exit 126,
  `output_limit=true`;
* uncompilable candidate → exit 125 sentinel (never produced by targets).

## 3. Input protocol

Per target: 20 initial / 100 refinement / 200 held-out inputs, generated
deterministically from generator seed 20261015 with split-specific edge-case
pools. Disjointness is enforced at the byte-string level by construction
(dedupe during generation) and re-verified by tests and `reconx splits`.

**Leakage rules.** Held-out inputs/outputs never appear in any prompt,
specification, claim, or refinement decision; only the final evaluator opens
the held-out files. Reference sources, filenames, and paths never enter any
prompt. Implementers never receive raw ledgers, raw oracle transcripts, or
tool access.

## 4. Arms (identical budgets, identical seeds, identical initial prompt for A/B)

* **Arm A** — one Implementer call with the 20 initial examples; candidate
  compiled (with the shared compile-repair policy) and differentially tested.
  Counterexamples are recorded in the ledger for measurement but never fed
  back.
* **Arm B** — same initial prompt; each refinement round hands the same
  Implementer the current source plus up to 3 previously undisclosed
  counterexamples (raw oracle/candidate observables).
* **Arm C** — the Analyst first converts the ledger (initial observations)
  into a behavioral specification + claims; the Implementer codes only
  against spec + current candidate. Each refinement round: new
  counterexamples → ledger → Analyst revises spec/claims → Implementer.

Fixed budgets per run: ≤3 refinement rounds, ≤3 new counterexamples per
round, ≤12 model calls, ≤900 s wall clock, ≤4000 oracle and ≤4000 candidate
executions, ≤1 compile-repair attempt (compiler error only, charged to all
arms equally), and a per-call output-token limit whose single committed
source of truth is `backend.max_tokens` in `config/pilot.json`.

**Budget accounting (pre-registered).** Every dispatched model call consumes
exactly one of the ≤12 calls — *including* calls that end with
`finish_reason='length'`, an empty/absent body, or a provider error. A
truncated call is spent, not refunded. Transport-level HTTP retries (429/5xx,
≤4 attempts) are internal to the client and consume no model call. Each
compile-repair call consumes one model call and is available only for
compiler errors. No retry, reseed or budget refund is introduced for
generation failures unless it is preregistered here beforehand.

**Output-token budget (frozen; `max_tokens = 16384`).** Every model call, in
every arm and every model-call role (Analyst, Implementer,
Implementer-repair), is issued with `max_tokens = 16384`. The cap is part of
the experimental treatment conditions, so it must be identical in this
pre-registration and in the executed configuration. `config/pilot.json`
explicitly records the committed value (`backend.max_tokens = 16384`; the key
is present, never inherited from a code default), and
`docs/PREREGISTERED_PROTOCOL.json` is the machine-readable frozen source of
truth that `reconx verify` compares every layer against. A conflicting
`RECON_MAX_TOKENS` override causes `reconx preflight` to fail closed; the
pilot is launched with that variable **unset**.

Selecting 16384 is a configuration decision. It is **not** evidence that
truncation has been eliminated, and it does not relax any rule below. No
budget change, retry, reseed or budget refund is permitted once the
experiment has begun unless an amendment is approved and frozen *before*
launch.

### 4.1 Stopping and feedback rules (as implemented)

The executed loop is the normative description; it is documented here so the
protocol matches the code. For refinement rounds 1..`rounds_max`, in order:

1. If the wall-clock or candidate-execution budget is exhausted, stop.
2. If the current candidate compiled, re-run the differential test over the
   refinement pool; record the mismatches (already-disclosed ones are flagged
   recurring instead of re-selected). If the candidate is absent or broken,
   **no** differential test runs and the round's counterexamples are empty.
3. Select at most 3 counterexamples on inputs not yet disclosed.
4. **Convergence stop:** if nothing was selected *and* the candidate is not
   broken, stop the loop. Such a round is **not** counted in `rounds_used`.
5. Otherwise `rounds_used := round`, disclose the selected counterexamples,
   then check the model-call and wall-clock budgets once more. If either is
   exhausted, the run stops with `budget_exhausted` **without** dispatching a
   call (no call is consumed).
6. Send feedback: Arm B dispatches **1** call (implementer); Arm C dispatches
   **2** calls (analyst, then implementer). Each arm may then consume **≤1**
   compile-repair call, charged to the same ≤12-call budget.

**Effect on refinement opportunities and call consumption.** All arms receive
the same ≤3 rounds and ≤3 counterexamples per round. Arm C can issue at most
`2 + 3 × (2 + 1) = 11` calls and Arm B at most `1 + 3 × (1 + 1) = 7`, Arm A
exactly `1 (+≤1 repair)`; the ≤12-call ceiling is therefore reachable only by
Arm C, and only in the worst case where every round needs a repair. When the
candidate is broken the round is **not** skipped: the implementer receives the
current source plus the compiler error only (Arm C's analyst still runs, with
the counterexamples disclosed so far). A reply that contains no code block
leaves the previous source in force; the round then contributes a saved source
only if a repair reply inside that same round produced code.

**Realized resources are not equalised.** No total-token budget exists: only a
per-call cap. Arm C therefore consumes more tokens, more calls and more wall
clock than Arm B at the same nominal rounds and counterexamples. See §4.2 and
the decision memo for how the C−B contrast is to be read.

### 4.2 Realized resources and the meaning of the contrasts

The three pre-registered contrasts are:

* **B − A** — effect of iterative counterexample feedback. Arm A is a single
  implementer call; B re-prompts the same implementer with new
  counterexamples. Model, backend, decoding parameters, initial prompt and
  round-0 seed are identical by construction.
* **C − B** — effect of Evidence Ledger mediation **under equal nominal
  budgets and the implemented per-arm algorithm**. C uses two calls per
  refinement round (analyst then implementer) where B uses one, so this
  contrast compares *the implemented arm policies*, not mediation isolated at
  equal realized compute. **This interpretation was decided on 2026-10-16
  (Memo 1, option A1; see `docs/DECISION_MEMOS_PENDING_APPROVAL.md`).** It
  does **not** estimate the isolated effect of mediation at equal realized
  compute/call/token usage, and realized resource consumption (model calls,
  tokens, wall clock) must be reported alongside every contrast.
* **C − A** — the combined effect of feedback and mediation; it is
  deliberately not interpreted as a mediation-only effect.

Shared nominal budgets are identical across arms (≤3 rounds, ≤3 new
counterexamples per round, ≤12 model calls, ≤1 compile repair, ≤900 s wall
clock, ≤4000 oracle and ≤4000 candidate executions). The 900 s cap is shared
but binds asymmetrically, because C issues more calls: a C run that reaches
the cap stops refining with fewer effective rounds. Any such stop yields a
valid earlier terminal candidate (§9), so it cannot score a cell as zero; it
can only reduce that arm's refinement opportunities, and the realized
per-arm usage is reported alongside every result.

### 4.3 Diagnostic-only configurations

`config/pilot-slice.json`
(`experiment_id = pilot-slice-v1`; 1 target x 3 arms x 1 rep) is a diagnostic
slice with its own output directory and is deliberately **not** synchronized
with the primary budget (it keeps `max_tokens = 8192`). Its runs can never be
read by a stage of the primary experiment, which composes
`runs_root / "pilot-v1"`, and its outputs must never enter the confirmatory
analysis. Mixing them in is detectable: `verify` fails on both the missing
cells and the token-budget drift.

**Reproducibility binding.** Every run is bound to an exact code, compiler and
runtime state recorded in `experiment_config.json → provenance`:

* `source_fingerprint` — a deterministic SHA-256 over every `*.py`/`*.json`
  under `src/` and `config/` (algorithm `sha256-tree-v1`). This is the
  authoritative binding, and it exists even when the working tree is
  uncommitted.
* `git` — the revision, branch and dirty flag **when a Git repository is
  available**. If it is not, `available: false` with the reason; a revision is
  never fabricated and a clean tree is never claimed.
* `compiler` — resolved path and version banner of the C compiler used to
  build both the oracle binaries and the candidates.
* `runtime` — Python version/implementation and OS platform (no hostname, no
  environment variables).
* `targets` — SHA-256 of every oracle binary, reusing the hash computed by
  `targets.build_targets`.
* `preregistration` — SHA-256 of the frozen `docs/PREREGISTERED_PROTOCOL.json`
  the run claims to follow.

Each `run_result.json` carries a compact `provenance` block (source
fingerprint, git commit, preregistration hash, compiler version). `reconx
verify` fails closed with a `REPRODUCIBILITY METADATA` error when a
provenance block is missing or malformed, or when a run's fingerprint differs
from the experiment's; an *unavailable* fact (e.g. no Git repository) is
reported as a warning, never invented. No credential, token or environment
value is written to any artifact.

## 5. Evidence Ledger (SQLite)

Tables: runs, observations, claims (+claim_revisions), counterexamples,
model_calls. Invariants:

1. Statuses are exactly {Unknown, Supported, Refuted}; "Proved" is rejected.
2. Supported ⇔ cited finite evidence supports the claim within its stated
   scope; requires ≥1 traceable supporting observation and zero
   contradicting ones.
3. Refuted requires a concrete contradictory observation id.
4. Untraceable evidence ids are rejected — such claims must stay Unknown.
   Canonical id form: `<run_id>#obsNNNN` / `<run_id>#cexNNN`
   (`<run_id>` = actual run identifier, e.g. `<target>_arm<X>_rep<N>`).
   The Analyst prompt states this form explicitly and forbids inventing or
   substituting a literal `run` prefix; the validator is unchanged
   (exact membership + unique run-scoped suffix resolution only).
5. Counterexamples are append/update-only; oracle payloads immutable.
6. Every claim status change appends a revision row.

## 6. Metrics

Primary: held-out exact agreement of the **final candidate** (defined in §9),
macro-averaged over targets; initial (round-0) agreement reported alongside
for paired differences. Secondary: per-target agreement, rounds used, model
calls, HTTP attempts, token usage (recorded only when the provider reports it
— never estimated), oracle/candidate executions, compile failures,
counterexamples recorded/disclosed/resolved, wall clock.

### Primary estimand (approved P4-OP, intention-to-treat)

> The mean held-out exact agreement, over the **fixed set of five
> author-selected targets** (`pktdec`, `binint`, `rld`, `cksum`, `kvparse`)
> and the **two pre-registered replications** per target and arm, of the arm's
> terminal artifact, under the pre-registered budgets and the tested
> endpoint/model configuration, using intention-to-treat over all intended
> target × arm × replication cells.

**Scope of any conclusion.** The estimand is an average over a *finite,
fixed, author-selected* set of five targets and one tested model/endpoint. It
is **not** a population expectation over randomly sampled binaries, and
nothing here supports generalization to arbitrary binaries, to other models,
or to other endpoints. A future study that broadens the target or model
sampling frame would be a different estimand and is not covered by this
pre-registration.

* A cell whose terminal candidate exists contributes its **measured**
  agreement (0.0 when that candidate never compiled).
* A **NO_CANDIDATE** cell — no candidate source was ever saved — contributes
  the **predefined 0.0** and stays in the primary denominator.
* **candidate_broken** (a genuine compilation failure) also contributes the
  predefined 0.0 and stays in the denominator.
* A refinement-stage failure after a candidate existed is scored on the
  **highest successfully saved candidate**.
* Complete-case analysis over terminally scored cells is reported as a
  **secondary, non-verdict** analysis and never replaces the ITT primary.
* Missing, duplicate, unexpected or malformed artifacts are **pipeline
  defects**, not zero outcomes, and make the experiment INCONCLUSIVE.
* **No post-hoc exclusions.** No run is ever dropped, reweighted or
  reclassified after the fact.

## 7. Pre-registered decision rules (pilot heuristics)

Macros are means over targets of per-target means over repetitions.

1. **INCONCLUSIVE** if any planned target×arm×rep cell is missing,
   duplicated or unexpected, or any bound artifact (`run_result.json`,
   `eval.json`) is missing or malformed (**pipeline defect**), or any arm ran
   on the mock backend (**NON-EXPERIMENTAL** verdict instead). Cell identity
   is exact `(target, arm, replication)`; a count of rows is not sufficient
   and duplicates must not be able to mask a missing cell. A technical or
   model-call failure, a NO_CANDIDATE cell and a candidate_broken cell are
   **not** pipeline defects: each is a legitimate intention-to-treat outcome
   carrying the pre-registered value 0.0.
2. **INCONCLUSIVE** if any arm's per-rep macro agreement has std > 15 pp.
3. **GO** if macro(C−A) ≥ 10 pp AND macro(C−B) ≥ 5 pp AND C beats A on a
   strict majority of targets.
4. **PARTIAL GO** if macro(B−A) ≥ 10 pp AND macro(C−B) < 5 pp
   (feedback helps; mediation not justified at this scale).
5. **NO-GO** if macro(B−A) < 5 pp AND macro(C−A) < 5 pp.
6. Otherwise **INCONCLUSIVE**.

### 7.1 Uncertainty and multiplicity (decided: P1, 2026-10-16)

The thresholds in rules 2–6 are **operational decision heuristics**, not
hypothesis tests. The pre-registered thresholds (≥10 pp, ≥5 pp, >15 pp, ≥3 of
5 targets) are preserved unchanged.

The protocol specifies **no inferential method**: no interval, test, resampling
scheme or multiplicity correction is preregistered. The only quantification
pre-registered is the rule-2 stability guard (per-rep macro std > 15 pp ⇒
INCONCLUSIVE), computed over just two replications. Consequently a GO/NO-GO
label is a **decision under a stated rule**, not a claim of statistical
significance, and must never be reported as one.

**Decided policy (Memo 2, option P1, 2026-10-16).** This is a pilot-scale
decision-heuristic comparison. The three paired contrasts (C−A, B−A, C−B) and
the per-target win counts are reported **descriptively**, with realized
resource usage reported alongside them. **No inferential p-values or confidence
intervals are produced**, and the thresholds are never described as
statistical significance. The `GO` / `NO-GO` / `INCONCLUSIVE` thresholds are
unchanged.

Introducing any inferential analysis, or treating the three contrasts as a
family, would require a separate amendment **frozen before launch**. The
options considered and the recorded decision are retained in
`docs/DECISION_MEMOS_PENDING_APPROVAL.md`.

## 8. Limitations (documented, not hidden)

* Pilot scale: 5 targets, 2 reps, ≤3 rounds; decisions are indicative.
* Byte-exact agreement on a finite pool is not semantic or formal
  equivalence; no proof claims are made anywhere in the system.
* Free-tier model endpoints can be rate-limited or non-deterministic
  despite seeds; runs record seeds, HTTP attempts, and usage availability.
* The mock backend exercises only the pipeline; its results carry
  `experimental=false` through every artifact and report.
* Arm C issues two model calls per refinement round while Arm B issues one,
  so Arm C has more exposure to endpoint non-determinism. This is a property
  of the deployed workflow; it is measured and reported per arm, never
  corrected post hoc.
* Under intention-to-treat the estimand is budget- and endpoint-inclusive. It
  is **not** "the arm's reconstructive ability if generation always
  succeeded", which is unobservable here and is not claimed.

## 9. Terminal state and failure definitions (pre-registered)

**Final (terminal) candidate.** Within the highest round for which any
candidate source was saved, the first source that compiles (tag order
`initial` < `spec` < `patched` < `repair<N>`); if none in that round
compiles, the last source tried in it. A round that saved no source at all
(its implementer reply failed, or contained no code block *and* produced no
repair source) does not become the terminal round — "last candidate" means the
last *successfully saved, evaluable* candidate, never the last attempted
response. Note that a round whose main reply contained no code block still
contributes a source if a compile-repair reply *within that same round*
produced code (§4.1 step 6); that source is a complete, non-truncated
generation and may therefore be the terminal candidate.

**Terminal state.** Every planned cell ends in exactly one of:

* **SCORED** — a candidate source was saved. Its held-out agreement is
  measured; `agreement = 0.0` if it never compiled.
* **NO_CANDIDATE** — no candidate source was ever saved (initial-stage
  truncation, transport failure, or budget exhaustion before any source). The
  run takes the predefined primary agreement 0.0 and remains in the ITT
  denominator. `eval.json` records
  `final = {round: null, compiles: false, agreement: 0.0, n: heldout_n}`.

Both states produce an `eval.json`; the state is named explicitly in
`run_result.json` (`outcome`) and `eval.json` (`result`, `scoring`).

**Truncation.** `finish_reason = "length"` is an incomplete generation. It
fails the call closed: the partial content is never parsed, compiled,
disclosed, saved or accepted, and it consumes one of the ≤12 model calls. A
truncation is a **model-call failure, never a compile failure**, and it is
never reclassified as `candidate_broken`. The frozen cap of §4 applies
uniformly to every call for the whole experiment: under this protocol a
truncated call **cannot be reissued with a larger cap**, re-seeded, retried
or refunded, and the run continues with whatever candidate it already holds
(or becomes `NO_CANDIDATE`).

**Failure classes.** `model_call` (including truncation), `budget_exhausted`
and `infrastructure` are technical failures, recorded explicitly in
`run_result.json` (`technical_failure`). `candidate_broken` is a *candidate*
failure and is deliberately not a technical failure: it is a scored 0.0
outcome. A `ModelCallError` is never converted into `candidate_broken`.

**Initial vs refinement failure.** `technical_failure.initial_generation`
means the failure left no candidate at all (NO_CANDIDATE).
`technical_failure.refinement` means the failure happened while a candidate
already existed, so the run stays SCORED on that terminal candidate. The
`stage` and `round` fields name the failing call precisely.

**Pipeline defect.** A missing, malformed, duplicated or unexpected cell or
artifact. A pipeline defect is never converted into a 0.0 outcome; it makes
the experiment INCONCLUSIVE. A legitimate NO_CANDIDATE cell is never reported
as a pipeline defect.

**`status="ok"`** is an execution record only. It is never evidence of
behavioral correctness: only `eval.json`'s final held-out agreement is the
primary behavioral outcome.

## 10. Prior runs

Earlier run directories under `runs/` are diagnostic artifacts. In
particular `runs/pilot-real-20261016-020531/pilot-v1` is non-evidential: it
was never evaluated, must not be modified, re-run or evaluated post hoc, and
no scientific claim may be derived from it.

## 11. Exploratory Multi-Agent & CTAP Extensions (Arm D — Non-Confirmatory)

All rules in §§1–10 above define the **frozen confirmatory A/B/C pilot**
(`config/pilot.json`, pinned by `docs/PREREGISTERED_PROTOCOL.json` and
`docs/BC_V6_PROTOCOL_FREEZE.json`). The repository also implements an
**exploratory** fourth arm (`D` / `armD` / `coordinated`) and a controlled
ablation harness (`python -m reconx ablate-ctap` / `src/reconx/ablation.py`)
for multi-agent coordination research:

* **Exploratory isolation:** `config/pilot.json` lists only `["A", "B", "C"]`.
  Arm D is opt-in (`--arms D` or `smoke_config()` / `ablate-ctap`) and never
  alters A/B/C prompts, budgets, splits, or confirmatory decision rules.
* **Arm D + Phase 3 CTAP architecture:** Five deterministic in-process agents
  (`agt-static`, `agt-probe`, `agt-analyst`, `agt-implement`, `agt-repair` in
  `agent_runtime.py`) publish and evaluate bounded action instances in a
  run-scoped Cross-Agent Transferable Action Pool (`action_pool.py`), followed
  by neutral deterministic proposal arbitration (`planner.arbitrate_agent_proposals`)
  and centralized stop guards (`PlannerStopDecision`). `TERMINATE` is never
  transferable, cross-run transfer and historical performance scoring are
  disabled, and no `planner` LLM call is issued.
* **Bounded Tool Agents & Fair Tournament (`tool_agents.py`, `tournament.py`):**
  All target/candidate/disassembler executions route exclusively through
  `observe.run_observed()` under sanitized `BASE_ENV`, process containment,
  and streaming output caps, never accessing `targets/*.c`. Multi-candidate
  tournaments allocate `max_cand_execs` fairly across compiling entrants and
  rank by pass rate and evaluated-input parity.
* **Controlled CTAP ablation (`ablate-ctap`) & Phase 5 LLM agents:** Executes
  paired `without_ctap` (`ctap_enabled=False`, zero cross-agent pool adoption)
  vs `with_ctap` (`ctap_enabled=True`, shared pool adoption/reuse) runs under
  identical 5-agent budgets, `agent_mode` (`"deterministic"` default or opt-in
  `"llm"` bounded by `AgentBudgetPolicy`), and shared byte-disjoint splits.
  `GeminiBackend` (`--backend gemini`) resolves keys strictly from
  `GEMINI_API_KEY` or `.secrets/gemini_api_key.txt`. Its JSON/Markdown reports
  strictly separate **Engineering Correctness** (`verify_artifacts`, ledger
  parity, per-agent cap checks) from **Empirical Observations**, labeling `mock`
  runs as `NON-EXPERIMENTAL` and real LLM runs as `EXPERIMENTAL (real LLM
  backend)` (with small-sample caveats when `targets < 3` or `reps < 3`).
* **Resumable 5-condition benchmark (`benchmark`) & `--deep-re` (Phase 6):**
  `run_full_benchmark` / `python -m reconx benchmark` compares `arm_a`, `arm_b`,
  `arm_c`, `arm_d_without_ctap`, and `arm_d_with_ctap` under identical seeds,
  byte-disjoint splits, and matched budgets, with `--resume`, optional
  `--deep-re` Round-0 pre-analysis, and `verify_benchmark_suite` validation.
  A canonical SHA-256 `recon-benchmark-config-v1` `config_fingerprint` covers
  backend/model (secrets excluded), budgets incl. `AgentBudgetPolicy`, agent
  mode, deep-RE tool identity/settings, targets/reps, actual split hashes,
  seeds + rep schedule, and conditions. `benchmark_manifest.json`, report,
  per-condition `experiment_config.json`, per-cell `cell_meta.json`, and
  Markdown retain `config_fingerprint`; `config_components`, `condition`,
  `target`, `rep`, `run_id`, and validity checks are applied. `--resume`
  accepts only identical valid fingerprinted cells; changed, stale, missing,
  legacy, malformed, or inconsistent configuration rejects before skipping or
  overwriting results (CLI exit `2`).
* **Phase 6 exploratory results (unchanged; not remediation evidence):**
  `D+CTAP vs. D-noCTAP -5.5 pp`; `binint +4 pp`; `pktdec -0.5 pp`;
  `cksum -20 pp`. These observations are exploratory, not confirmatory claims.
* **Phase 6 `deep-re-cache-v2` + Ghidra provenance:** Cache key SHA-256 uses
  six factors: `binary_sha256`, `rizin_version`, `ghidra_version`,
  `selected_tools`, `analysis_settings`, `cache_schema_version`.
  `analysis_settings` includes `deep_re`, timeouts incl.
  `per_function_timeout_sec`, `max_functions`, `max_output_bytes`, `mem_mb`,
  `post_script_sha256`; version changes,
  selected-tool changes, script changes, or any setting change invalidate cache.
  `unavailable` differs from `not_applicable`. Only `cache_ok`, exact-identity
  entries are read; failed, incomplete, malformed, empty, partial, truncated,
  timeout, or nonzero analyses are not successfully cached. Bounded Ghidra
  `analyzeHeadless` + `ExportDecompiledFunctions.java` + `DecompInterface`
  output must carry `ghidra_decomp_interface`, non-empty `functions_decompiled`,
  and non-empty `c_code`; output byte limits are enforced. Genuine decompiled
  C is separated from `ghidra_analysis_metadata`, diagnostics, and
  `disasm_snippet_hints`; arbitrary stdout and `DECOMPILE_HINT` are not
  pseudocode. Failure/timeout/`OSError`/missing/malformed output, invalid
  provenance, `script_missing`, and output-limit handling are explicit.
  paired `without_ctap` (`ctap_enabled=False`, zero cross-agent pool adoption)
  vs `with_ctap` (`ctap_enabled=True`, shared pool adoption/reuse) runs under
  identical 5-agent budgets, `agent_mode` (`"deterministic"` default or opt-in
  `"llm"` bounded by `AgentBudgetPolicy`), and shared byte-disjoint splits.
  `GeminiBackend` (`--backend gemini`) resolves keys strictly from
  `GEMINI_API_KEY` or `.secrets/gemini_api_key.txt`. Its JSON/Markdown reports
  strictly separate **Engineering Correctness** (`verify_artifacts`, ledger
  parity, per-agent cap checks) from **Empirical Observations**, labeling `mock`
  runs as `NON-EXPERIMENTAL` and real LLM runs as `EXPERIMENTAL (real LLM
  backend)` (with small-sample caveats when `targets < 3` or `reps < 3`).
