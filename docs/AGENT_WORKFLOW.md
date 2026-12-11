# ReconX Agent Workflow

**Current implementation, not external agent frameworks.** This document maps
the roles, deterministic CTAP agents, messages, structured outputs, handoffs,
persistence, and failure propagation implemented in `src/reconx/`. It cites
real symbols; no LangChain, LangGraph, CrewAI, AutoGen, or external agent
framework exists (`pyproject.toml` runtime dependency is `requests` only). See
`docs/ARCHITECTURE.md` for components and `docs/DATA_FLOW.md` for artifacts
and schemas.

---

## 1. Orchestration model

### In-process, single-writer Runner

- `src/reconx/__main__.py::cmd_run` loads `config.load_config`, applies CLI
  overrides, checks endpoint conditions, selects `backend`, calls
  `runner.run_experiment`. 
- `src/reconx/runner.py::run_experiment` builds targets, collects
  provenance, loads/generates splits, opens one `ledger.Ledger`, constructs
  one `arms.RunContext` per cell, loops **target × arm × replication**,
  calls `arms.run_arm(ctx)`, writes `experiment_config.json`,
  `experiment_summary.json`, `ledger.sqlite`, per-cell artifacts. 
- `runner.make_backend` returns `MockBackend`, `PiBackend`, or
  `OpenAICompatBackend`. `cmd_run --backend mock|pi`; `openai_compat` is
  selected through config `backend.kind`, not a CLI `--backend
  openai_compat` choice. 
- Cell id `run_id = f"{target_id}_arm{arm}_rep{rep}"`. `out_dir =
  runs/<experiment_id>/<target>/arm<arm>_rep<rep>`. 
- `seed = cfg.model_seed + rep * 1000`. `_model_call` per call `seed =
  ctx.seed + seq`; `seq` is call number within cell. 

### Roles are not separate processes

| ReconX name | What it actually is |
|---|---|
| **Runner** | `runner.run_experiment` + `arms.run_arm` + `_model_call`, called synchronously in one Python process. Owns scheduling, prompt construction, oracle/candidate execution, budget checks, validation, ledger writes, candidate/counterexample persistence, terminal state. |
| **Analyst** | One model role. `ANALYST_SYSTEM`, `prompts.analyst_user`, `_model_call(role="analyst", ...)`. Produces specification + claims at round 0, or strict specification delta + justification + evidence ids in refinement. It cannot call tools, read files/source, run shell, see reference source, or see held-out. |
| **Specification** | The artifact + state `ctx.effective_spec`, `ctx.spec_version`, `ctx.spec_sha256`, `ctx.last_spec_state`, `ctx.spec_updates`, `ctx.spec_deltas`, `ctx.stop_reason`. Runner applies Analyst output with `_apply_spec_update` round 0 and `_apply_delta_response` refinement. **Specification is not a separate model or process.** The contract version is `prompts.PROMPT_VERSION="recon-prompts-v6"`, distinct from spec version. |
| **Implementer** | One model role. `IMPL_SYSTEM`, `_model_call(role="implementer", ...)`. Emits one complete C11 program in one C fenced block (+ optional prose in initial/repair formats; strict raw-JSON replies are only Analyst refinement). No tools/source/filesystem/shell; no held-out; no raw ledger. |
| **Implementer-repair** | Same model role name `implementer_repair`, same `IMPL_SYSTEM`, `compile_repair_user`. Called only inside `_build_candidate` for a **compiler error**, shared across arms, `compile_repair_attempts` (pilot 1). Receives original current user message + compiler stderr truncated `[:4000]`; no oracle information. Charged to `model_calls`. Output extracted C source; invalid/no-code reply leaves current compile failure; `BudgetExhausted`/`ModelCallError` propagate. |
| **Oracle** | `targets.TargetOracle`, not an LLM. The only oracle observations. `observe()` returns `observe.Observation`. Runner records oracle observations; `diff.diff_test` uses oracle + candidate. |

Model roles receive only `messages(system,user)`; no conversation history
beyond content Runner embeds in the current user message. There is no
persistent LLM agent memory. Cross-round state lives in `RunContext`, ledger
SQLite, saved prompts/candidates/counterexamples, and in-memory run lists;
not in a framework checkpointer. 

---

## 2. Arm selection: A / B / C

All arms share targets, initial/refinement splits per target, model seeds,
nominal budgets, `PROMPT_VERSION`, `max_tokens`, compile-repair policy, and
oracle/candidate process limits. **Arm A/B round-0 user prompts are
byte-identical** (`impl_initial_user`); Arm C has its Analyst-mediated round
0. Stopping/feedback per `docs/EXPERIMENT_DESIGN.md` §4.1 + `run_arm`. 

### Arm A — one-shot baseline

1. Oracle observes `ctx.initial`.
2. `impl_initial_user(initial_rows)`; one `implementer` call.
3. `extract_c_source`; `_save_candidate_source(ctx, source, 0, "initial")`.
4. `_build_candidate` (with shared compile repair); 
5. `diff_test` over `ctx.refinement`.
6. `_record_counterexamples(ctx,pool,0,recorded)`. **Recorded for
   measurement, never fed back.** `rounds_used=0`. No refinement. 
7. Counterexample resolution + terminal + `run_result`. 

### Arm B — raw iterative counterexamples

1. Same round 0. 
2. Rounds `1..rounds_max`. Re-run `diff_test`. `_record_counterexamples`.
   `select_new(fresh,disclosed,k=3)`. 
3. `_b_refinement_exchange`. Current `source`; `impl_patch_user`; up to 3
   **previously undisclosed** counterexamples with raw oracle + candidate
   `(stdout,stderr,exit)`, `fields`, `cex_id`, input; optional compiler
   error. No spec, no Analyst. 
4. `extract_c_source`; `_save_candidate_source(roundN_patched)`; 
   `_build_candidate`. 
5. Convergence/stop; finalize. 

### Arm C — ledger-mediated Analyst + Specification + Implementer

1. **Round 0 Analyst.** `_guard_analyst_prompt`; `analyst_user`;
   `ANALYST_SYSTEM`. Initial observations `initial_rows` ids
   `<run_id>#obsNNNN`, input, `stdout`, `stderr`, `exit`; no counterexamples
   or claims or compile events; `current_spec=None`, `spec_version=0`,
   `spec_sha256=None`, `spec_state=None`, `is_initial=true`. 
2. **Round 0 Specification + claims.** `_parse_analyst_reply`. Required
   `## SPEC`; optional `json` `claims`. `_apply_spec_update`. `_apply_claims`.
   `spec=ctx.effective_spec`. 
3. **Round 0 Implementer.** `impl_spec_user`. `_verified_evidence_for_c
   (initial_rows, [])`. `_save_candidate_source(ctx, source, 0, "initial")`.
   `_build_candidate`.
   `_record_c_compile_events`. 
4. **Refinement.** `_c_refinement_exchange`. New counterexamples are
   recorded + disclosed first. `_disclose` adds `<cex_id>#oracle`. 
   `_guard_analyst_prompt` receives `initial_rows`, **all disclosed**
   `disclosed_cexps`, `_claims_view`, pending `compile_events`, current
   spec + version + hash + `spec_state`. Bounded `selected` + `omitted` +
   `citable_ids`. 
5. **Analyst refinement.** Strict `recon-delta-v2`. `_apply_delta_response`.
   `_claims_from_strict_json` + `_apply_claims`. 
6. **Implementer refinement.** `impl_spec_user`. Current source; optional
   compiler error if `candidate is None or candidate.broken`; 
   `_verified_evidence_for_c(initial_rows,disclosed_cexps)`; `spec_state`.
   Save `roundN_spec`. `_build_candidate`. `_record_c_compile_events`. 
7. **Stop.** Convergence; `valid_no_change` + no `selected`; rounds;
   budgets; `_CAbort`; `stop_reason`. Finalize. 

**What the Implementer is *not* given in Arm C.** Raw `counterexamples` as
such; raw ledger dumps; raw oracle transcripts; Analyst claims as verified
facts; reference source; hidden tests; held-out; shell/tools; arbitrary
repository content. The bounded verified evidence block is oracle-verified
only. Claims are shown to Analyst, not Implementer. 

**Arm C refined-spec handoff (resolved in Phase 1).** `_apply_delta_response`
updates `ctx.effective_spec`, `ctx.spec_version`, and `ctx.spec_sha256`, and
`_c_refinement_exchange` passes the up-to-date `ctx.effective_spec` directly
into `impl_spec_user` on every refinement round (verified by
`tests/test_phase1_stabilization.py`).

### Arm D (exploratory) — CTAP Multi-Agent Coordination, Tool Agents & Fair Tournament

Arm D (`D` / `armD` / `coordinated`, `arms._run_arm_d`) is an **exploratory**
multi-agent arm outside the frozen confirmatory A/B/C pilot (`config/pilot.json`):

1. **Five CTAP agents (`agent_runtime.py`, `agent_mode="deterministic" | "llm"`):**
   `AgentRegistry` registers `agt-static`, `agt-probe`, `agt-analyst`,
   `agt-implement`, and `agt-repair`. In the default `"deterministic"` mode,
   `AgentRunner.run_step` drives each active agent deterministically with zero
   agent LLM calls. In opt-in `"llm"` mode (`--agent-mode llm`), each agent may
   invoke the configured backend (`GeminiBackend`, `OpenAICompatBackend`,
   `PiBackend`, or `MockBackend`) within `AgentBudgetPolicy` call/token caps to
   synthesize grounded `ActionInstance` hypotheses/probes and evaluate visible
   pool instances (`evaluate_pool_instance`), falling back deterministically on
   budget exhaustion or malformed JSON. All invocations are recorded in
   `agent_llm_calls` (SQLite) and `run_result.json.agent_llm_usage` and checked
   by `verify.py`.
2. **Pool freshness, eligibility & `ctap_enabled` ablation toggle (`action_pool.py`):**
   `ActionPool.rank` enforces `MATERIAL_STATE_KEYS` /
   `material_state_fingerprint()` freshness, `legal_actions`, and
   `BudgetContext` (`cand_execs_remaining >= tournament_k`,
   `probe_k <= oracle_execs_remaining`). `TERMINATE` is never published or
   adopted in CTAP; historical performance scoring and cross-run transfer are
   disabled. When `ctap_enabled=True` (default), agents evaluate all eligible
   pool instances (creating `AdoptionIntent` + `AgentProposal` with
   `source="own"` or `"cross_agent"`). When `ctap_enabled=False` (controlled
   ablation baseline via `ablation.run_ctap_ablation` / `reconx ablate-ctap`),
   the exact same 5 agents and budgets run with pool visibility restricted to
   `creator_agent_id == agent_id` (zero cross-agent adoptions/reuses).
3. **Neutral Planner arbitration & centralized stop (`planner.py`):**
   Phase 3 intentionally removed the Phase 2 `planner` LLM role — Arm D issues
   **zero `planner` LLM calls**. `planner_stop_decision` evaluates hard stop
   guards (`PlannerStopDecision`); otherwise `arbitrate_agent_proposals`
   neutrally selects the highest-scoring valid `AgentProposal` independent of
   agent identity, `adjudicate_planner_step` validates without silent
   rewriting, and `ActionPool.record_authorization` emits `AuthorizedReuse`
   prior to execution (`ActionPool.record_execution`).
4. **Sandboxed Tool Agents & Fair Tournament (`tool_agents.py`, `tournament.py`):**
   - `INSPECT_STATIC` invokes `inspect_static` (4 MiB `max_read_bytes` cap,
     ELF/PE sections/entropy, refined `_is_sensitive_string` redacting
     paths/secrets while preserving benign `/` tokens, `discover_re_tools`
     checking local tool/Ghidra availability; bounded `DecompInterface`
     decompilation is wired only by opt-in Phase 6 `--deep-re`, not by
     `inspect_disassembly` itself, which uses `run_observed` for bounded
     static instruction statistics rather than symbolic execution or formal
     equivalence).
   - `PROBE_DYNAMIC` invokes `select_probe_inputs` (with optional deterministic
     seeded mutation generator `generate_fuzz_probes` when
     `fuzz_probes_enabled=True`, not coverage-guided fuzzing) and `run_probes`
     strictly via `run_observed` (`can_probe` requires remaining oracle/probe
     budget and zero LLM calls).
   - `REFINE_SPEC` invokes `tool_assisted_analyst_user` (`analyst` LLM role)
     with Phase 1 hardened JSON delta parsing (`recon-delta-v2`).
   - `IMPLEMENT_CANDIDATES` dispatches $K$ strategy-diverse `implementer` calls
     into `evaluate_tournament`, which allocates `max_cand_execs` via
     equal-prefix quota (or order-independent `code_sha256` subset selection
     when `0 < max_cand_execs < num_compiling`), records `allocation_policy`,
     `evaluation_complete`, `unevaluated_indices`, and per-entrant
     `evidence_strength` (`"full"` / `"partial"` / `"none"`), and ranks
     deterministically by compilation, evaluation tier, pass rate,
     evaluated-input parity, zero faults, source byte size, and `code_sha256`.
   - `REPAIR_COMPILE` dispatches targeted `implementer_repair` compiler-error
     recovery.
   - `--deep-re` enables opt-in Round-0 SHA-256-cached `run_deep_re_preanalysis()`
     (running `rizin` / `ghidra` at most once per binary SHA-256), feeding
     sanitized structural hints into `evidence_context` for `agt-static` and
     `agt-analyst`.
   - `NON-EXPERIMENTAL` mock ablation (`reconx ablate-ctap --backend mock`)
     and mock benchmarks (`reconx benchmark --backend mock`) validate
     engineering invariants only, never empirical CTAP superiority.

---

## 3. Information passed, per handoff

### 3.1 Runner → Oracle

- raw `input_bytes` from `ctx.initial` or `ctx.refinement` or held-out in
  evaluator. 
- per-run `ProcessLimits`. `diff_test` per-call timeout/mem/cap.
- no target source shown to model; Runner itself can execute stripped oracle
  binary `build/bin/<tid>`. 

### 3.2 Oracle → Runner/Ledger

`Observation(stdout,stderr,exit_code,timed_out,output_limit,duration_ms)`.
Runner stores `input_hex`, `stdout_hex`, `stderr_hex`, `exit_code`,
`timed_out`, `output_limit`, `source`, `test_set`, `round`, `seq`. Oracle
observations `source="oracle"`. Initial observation ids
`<run_id>#obs0000`...; `render_observation`. Disclosed counterexample
oracle observations `<cex_id>#oracle`, `test_set="refinement"`. 

### 3.3 Runner → Analyst

**Round 0.** `ANALYST_SYSTEM` + rendered `initial` observations. Byte
rendering `render_observation`: `input_hex`, `input_text`, `stdout_hex`,
`stdout_text`, `stderr_text`, `exit`. `escaped_text`. (No `stderr_hex`
from `render_observation`; `stderr_text` itself is lossless.) 

**Refinement.** Current rendered `Counterexample.as_prompt_dict`:
`input`, `oracle_stdout`, `oracle_stderr`, `oracle_exit`, `cand_stdout`,
`cand_stderr`, `cand_exit`, `fields`, `cex_id`, `obs_id`; rendered with
`render_counterexample`. `fields` ∈ `stdout`, `stderr`, `exit`,
`timeout_flag`, `output_limit_flag`. `render_counterexample` renders
oracle/candidate `stdout_hex`, `stdout_text`, `stderr_text`, `exit`, not
necessarily `stderr_hex`. Claims view; compile events; current spec;
version/sha; `spec_state`. 

**Citable evidence ids.** `_guard_analyst_prompt` `_shown` returns shown
`obs_id` + `cex_id`; rendered `CITABLE EVIDENCE IDS`. `_validate_delta`
requires every `evidence_ids` element ∈ `known_evidence_ids` (this call's
list). `_apply_claims` separately checks ledger traceability, not this
call's shown-list; contract instructs Analyst to cite only shown ids. 
`Ledger._normalize_evidence_id`, `_resolve`. 

### 3.4 Analyst → Runner

**Round 0** `_parse_analyst_reply` returns `(spec, claims, warn)`. 
- `spec` begins `## SPEC`; complete specification. 
- `claims`: list of dicts; fields `text`, `scope`, `status`,
  `supporting_evidence`, `contradicting_evidence`, `notes`. `status`
  `Unknown|Supported|Refuted`. `_apply_claims`. 
- warnings recorded in `notes`; don't necessarily fail run. 

**Refinement** `_parse_delta_strict`. Raw JSON object only. 
```json
{
  "schema_version": "recon-delta-v2",
  "spec_delta": [
    {"op": "add", "text": "..."},
    {"op": "modify", "match": "verbatim substring", "replacement": "..."},
    {"op": "retire", "match": "verbatim substring", "reason": "..."}
  ],
  "no_change": false,
  "justification": "...",
  "evidence_ids": ["<run_id>#obs0000", "<run_id>#cex000", "..."]
}
```
Exactly `DELTA_TOP_LEVEL_KEYS`. `match` verbatim + exactly one occurrence
in `ctx.effective_spec`. **No-change** `spec_delta=[]`, `no_change=true`,
non-empty `justification`, `evidence_ids` per contract. `_validate_delta`. 
Invalid JSON/schema/anchor/evidence/truncated → return classified invalid
state; last valid spec kept. `_apply_delta_response`; `_commit_delta`. 
`spec_deltas`, `spec_updates`. `claims`, if an extra `claims` array is
present, `_claims_from_strict_json`, but strict contract has no claims
key. 

### 3.5 Runner → Implementer

**Arm B** `impl_patch_user`: current source + rendered selected
counterexamples + optional `compile_error`. 
**Arm C** `impl_spec_user`: `spec`, current source or `None`, optional
`compile_error`, `verified_evidence`, `spec_state`. See actual spec
discrepancy above. 
**Round 0 A/B** `impl_initial_user`. **Round 0 C** `impl_spec_user`. 
**Repair** `compile_repair_user(first_user_msg,compile_error)`. 
`CONTRACT_SUMMARY`. `messages(IMPL_SYSTEM,user)`. 

### 3.6 Implementer → Runner → Candidate

`resp.text`. `extract_c_source`. Saved `candidates/round<N>_<tag>.c`. 
`_save_candidate_source`. `Candidate`. `_build_candidate`. 

### 3.7 Runner → Evaluation → Report → Verify

Per cell `run_result.json`. `eval.json`. Experiment `eval_summary.json`.
`report.json` + `report.md`. Verify reads only. See
`docs/DATA_FLOW.md`. 

---

## 4. Agent interaction sequence (Arm C; A/B variants noted)

```mermaid
sequenceDiagram
  autonumber
  participant Runner
  participant Oracle
  participant Ledger
  participant Analyst
  participant Specification
  participant Implementer
  participant Candidate
  participant Diff

  Runner->>Oracle: observe(initial bytes)
  Oracle-->>Runner: Observation(stdout, stderr, exit, flags)
  Runner->>Ledger: add_observation(run#obsNNNN, test_set=initial)
  Runner->>Analyst: analyst_user(rendered initial evidence, no claims, no cexs, is_initial=true)
  Analyst-->>Runner: "## SPEC" + claims JSON
  Runner->>Specification: _apply_spec_update(round0)
  Runner->>Ledger: _apply_claims(validated claims + traceable ids + revision)
  Runner->>Implementer: impl_spec_user(spec, source=null, verified_evidence=initial, spec_state)
  Implementer-->>Runner: one C11 fenced block
  Runner->>Candidate: extract_c_source + compile_candidate
  alt compiler error
    Runner->>Implementer: compile_repair_user(original_user, compiler_error)
    Implementer-->>Runner: corrected C11 fenced block
    Runner->>Candidate: compile repaired source
  end
  Candidate-->>Runner: Candidate(ok, binary, compile_stderr, compiler_exit) or broken
  Runner->>Diff: diff_test(oracle, candidate, refinement pool)
  Diff->>Oracle: observe(unseen refinement inputs, cached)
  Diff->>Candidate: candidate_observe(input)
  Diff-->>Runner: Counterexample list + fields + oracle/candidate observables
  Runner->>Ledger: add_counterexample(oracle + candidate + fields, cex_id)
  Runner->>Ledger: disclose_counterexample + add_observation(cex#oracle)
  Runner->>Analyst: analyst_user(initial + disclosed cexs + claims + compile events + current_spec + citable ids)
  Analyst-->>Runner: recon-delta-v2 raw JSON + justification + evidence_ids
  Runner->>Specification: _apply_delta_response / _commit_delta(validated ops)
  Runner->>Ledger: _apply_claims(optional validated claims)
  Runner->>Implementer: impl_spec_user(current_spec_argument, current_source, compile_error?, verified_evidence, spec_state)
  Implementer-->>Runner: complete corrected C11 block
  Runner->>Candidate: extract + compile + optional repair
  Runner->>Diff: re-run refinement pool
  Diff-->>Runner: remaining + recurring + new mismatches
```

**Arm B variant.** No Analyst/Specification; `_b_refinement_exchange` sends
current source + `impl_patch_user` + `select_new` + compiler error; 
**Arm A variant.** Stops after round 0 + recorded round-0 counterexamples. 

---

## 5. Refinement cycle

```mermaid
flowchart TD
  START(["run_arm round-0 candidate"]) --> DIFF0["diff_test on refinement pool\nrecord round-0 mismatches"]
  DIFF0 --> ARM{arm}
  ARM -->|A| FINAL0["finalize round-0\nno feedback"]
  ARM -->|B| RB["rounds_used=N\nre-diff current candidate"]
  ARM -->|C| RC["rounds_used=N\nre-diff current candidate"]
  
  RB --> POOLB["_record_counterexamples\nselect_new(fresh, disclosed, k=3)\nrecurrence on disclosed mismatches"]
  RC --> POOLC["_record_counterexamples\nselect_new(fresh, disclosed, k=3)\nrecurrence on disclosed mismatches"]
  
  POOLB --> CHECKB{selected empty\nand candidate not broken?}
  POOLC --> CHECKC{selected empty\nand candidate not broken?}
  CHECKB -->|yes| CONV(["converged\nstop"])
  CHECKC -->|yes| CONV
  CHECKB -->|no| DISCLOSEB["_disclose selected\ncex + oracle observation"]
  CHECKC -->|no| DISCLOSEC["_disclose selected\ncex + oracle observation"]
  
  DISCLOSEB --> BUDGETB{calls_left + time_left\nrounds_used <= rounds_max\nexec budgets checked at top}
  DISCLOSEC --> BUDGETC{calls_left + time_left\nrounds_used <= rounds_max\nexec budgets checked at top}
  BUDGETB -->|no| BUDGETSTOP(["budget_exhausted\nno call dispatched"])
  BUDGETC -->|no| BUDGETSTOP
  BUDGETB -->|yes| B1["_b_refinement_exchange\n1 implementer call"]
  BUDGETC -->|yes| C1["_c_refinement_exchange\n1 analyst + 1 implementer call"]
  
  B1 --> REPAIRB["_build_candidate\noptional 1 implementer_repair on compiler error\ncompile diagnostics recorded"]
  C1 --> REPAIRC["_build_candidate\noptional 1 implementer_repair on compiler error\ncompile events recorded (C)"]
  
  REPAIRB --> NEXTB["next round\nor broken-candidate round\ncompile_error feedback"]
  REPAIRC --> NEXTC["next round\nor broken-candidate round\ncompile_error feedback\nC compile event to Analyst"]
  
  NEXTB --> RB
  NEXTC --> RC
  
  CONV --> RESOLVE["resolve disclosed counterexamples\nopen/resolved vs current final_mismatch_ids"]
  BUDGETSTOP --> RESOLVE
  FINAL0 --> RESOLVE
  RESOLVE --> TERMINAL["_terminal_candidate\nhighest saved round\nlast saved / evaluator first compiling\nSCORED or NO_CANDIDATE"]
  TERMINAL --> RESULT["run_result.json\nledger.finish_run"]
```

**Stopping rules as implemented.** `rounds_max=3`. Stop if `time_left` false;
`cand_budget_left` false; convergence; `_CAbort`; `BudgetExhausted`;
`ModelCallError`; `PromptBudgetExceeded`; infrastructure error. `calls_left`
checked before dispatch. In convergence, `_record_counterexamples` still
records mismatches; already-disclosed mismatches `recurring`, `recurrence`
bumped; nothing new `select_new`. Broken/no candidate **does not skip a
round**: implementer receives current source + compiler error; **no**
differential test runs; `selected=[]`; Arm C Analyst still runs with
disclosed evidence + compile events. No-code reply leaves previous source
in force; round contributes saved source only if repair in same round
produced one. 

**Budgets.** `model_calls`; `http_attempts`; `wall_start`; `cand_execs`;
`oracle`; `compile_attempts`. Per round Arm B = 1 implementer (+≤1 repair);
Arm C = analyst + implementer (+≤1 repair); max B=1+3·(1+1)=7; max C=
2+3·(2+1)=11; max A=1 (+1); ≤12 shared call ceiling reachable by C; pilot
round-0 + rounds + repair counts. **Convergence check** `valid_no_change`
+ no `selected` stops Arm C early. `valid_delta_applied` + `selected`
doesn't. `no_new_information`. 

---

## 6. Counterexample flow

1. **Generation.** `generator.build_splits` per target creates disjoint
   initial/refinement/heldout byte strings. `refinement` pool only. 
2. **Differential testing.** `diff.diff_test`. Same `run_observed`. 
   Oracle + candidate `Observation`. Mismatch on any `differing_fields`. 
3. **Counterexample record.** `Counterexample`. `_record_counterexamples`. 
   **Deduped by input per run**; stable `cex_id=<run_id>#cexNNN`; append-
   only. Oracle + candidate `(stdout,stderr,exit)` stored hex; `fields`;
   `round`. `_save_counterexample`. `recorded`. 
4. **Disclosure.** `select_new` caps per round; only new undisclosed
   inputs; `_disclose`. `disclosed`. `disclosed_cexps`. `disclosed_round`. 
   `_disclose` adds `<cex_id>#oracle`. `disclosed_counterexample_ids`. 
5. **Feedback.** 
   - B raw `Counterexample.as_prompt_dict`. 
   - C `_guard_analyst_prompt` + `_apply_delta_response`; Analyst must
     cite ids in `CITABLE EVIDENCE IDS`; `evidence_ids` validated against
     ledger-known + call-shown sets as applicable. 
   - Claims can cite observation + counterexample ids if ledger traceable
     and permitted; `Supported` needs no contradicting + ≥1 support; 
     `Refuted` needs contradictory; `Unknown` otherwise. Invalid claims
     rejected + `notes`, not fatal. 
6. **Revision.** C spec delta `add`/`modify`/`retire`. Atomic validation
   then mutation. `spec_version`, `spec_sha256`, `spec_updates`,
   `spec_deltas`. Claims revise matching `(claim_text,scope)`; 
   `claim_revisions`. **Current revised-spec → Implementer discrepancy
   above.** 
7. **Re-test.** Next round re-runs refinement; recurrence tracked;
   disclosed recurring not reselected; `bump_recurrence`. 
8. **Resolution.** `resolve_counterexample("resolved" if ok_final else
   "open")`. Never deleted; oracle payload immutable. 
9. **Measurement vs held-out.** `counterexamples_recorded`, 
   `counterexamples_disclosed`. Refinement mismatches never leak held-out. 
   Only `evaluate.evaluate_experiment` opens heldout. 

**Compile events are not counterexamples.** `_record_c_compile_events`
records `compile_failure` `compile_events` + SQLite `compile_events`, 
`diagnostic`, `compiler_exit`, `repair_attempt`, `spec_version`, 
`spec_sha256`, `candidate_id`, `previous_valid_candidate_available`, 
`observed_behaviour=false`. No oracle output, no counterexample, no
differential test that round. Analyst receives pending compile events
marked non-citable; can use them to revise spec but cannot cite
`candidate_id`. Compile diagnostics separate from `model_failure`. 

---

## 7. Structured outputs

| Stage | Strict shape | Validation / persistence |
|---|---|---|
| Implementer code | one complete C11 program | `extract_c_source`; `_save_candidate_source`; `compile_candidate`; optional `implementer_repair`. No code → no new source; previous source retained in refinement. |
| Analyst round 0 spec | `## SPEC` + complete spec; optional `json` claims | `_parse_analyst_reply`; `_apply_spec_update`. |
| Claims | `text`, `scope`, `status`, `supporting_evidence`, `contradicting_evidence`, `notes`; status Unknown/Supported/Refuted | `_apply_claims`; `Ledger.upsert_claim`; evidence ids; revision. Rejected claims logged. |
| Analyst refinement | raw JSON `recon-delta-v2`; keys `schema_version`, `spec_delta`, `no_change`, `justification`, `evidence_ids`; ops add/modify/retire | `_parse_delta_strict`; `_validate_delta`; `_commit_delta`. No salvage. `_delta_state`. |
| Spec state | `ctx.effective_spec`, `spec_version`, `spec_sha256`, `last_spec_state`, `spec_updates`, `spec_deltas`, `stop_reason` | in `RunContext`, `run_result.json`, ledger claim/cex evidence, saved prompts. |
| Counterexample | `Counterexample`; ledger `counterexamples`; `.input` + `.json` | `diff`; `_record_counterexamples`. |
| Run result | `run_result.json` | `run_arm`. `status`, `outcome`, `technical_failure`, `model_failure`, `failure_category`, terminal, counters, spec, provenance, notes. |
| Evaluation | `eval.json`, `eval_summary.json` | `evaluate`. |
| Report | `report.json`, `report.md` | `report`. |
| Verification | `{ok,errors,warnings,...}` | `verify`. |

---

## 8. State persistence

### In-memory (`RunContext` + run_arm locals)

`RunContext`. `initial`, `refinement`. `saved_sources`. `oracle_cache`. 
`model_calls`, `http_attempts`, usage, `cand_execs`, `compile_attempts`, 
`compile_failures`, `compile_diagnostics`. `effective_spec`, `spec_*`. 
`compile_events`, `compile_events_delivered`, `compile_events_recorded`. 
`omitted_evidence`, `prompt_budget_checks`. `round_compiles`. `notes`. 
`model_failure`. `wall_start`. Run-local `disclosed`, `recorded`, 
`observations`, `obs_recorded`, `disclosed_cexps`, `initial_rows`, 
`source`, `candidate`, `compile_error`, `pool`, `selected`, `fresh`, 
`rounds_used`, `final_mismatch_ids`, `status`, `failure_category`. 

### SQLite `Ledger`

`runs`, `observations`, `claims`, `claim_revisions`, `counterexamples`, 
`model_calls`, `compile_events`. `LedgerInvariantError`. `add_observation`; 
`upsert_claim`; `add_counterexample`; `disclose_counterexample`; 
`bump_recurrence`; `resolve_counterexample`; `record_model_call`; 
`add_compile_event`; `finish_run`. 

### Files

`experiment_config.json`, `experiment_summary.json`, `splits/`, 
`ledger.sqlite`. Per cell `run_result.json`, `prompts/NNN_*.json`, 
`candidates/`, `counterexamples/`. `prompts` store exact effective 
messages + bounded raw provider reply (`response_text`, bounded 65536 
chars), error, usage, `finish_reason`, `response_model`, diagnostics, 
seed, phase, round, backend `describe`. Secrets scrubbed/not recorded. 
Candidates are complete extracted sources only; no partial truncated 
source. `eval_cache`, `eval_build`. 

**No agent-framework checkpointing.** Crash resume isn't implemented; 
`preflight` rejects non-empty output root; verify checks completeness; 
runs aren't silently overwritten by preflight, but `run_experiment` itself 
uses `exist_ok`, so callers must supply fresh output. 

---

## 9. Error propagation

### Model-call errors

- Backend `ModelResponse(ok=false,error=...)`. Sources: HTTP non-200, 
  network failure after retries, scrubbed provider error, malformed JSON, 
  no choices, unsupported content, empty/missing content, 
  **`finish_reason="length"` truncation**, Pi failure/empty/timeout/
  non-zero/missing binary, Mock only if constructed failed (not normal). 
- `_model_call` raises `ModelCallError`. It first `save_prompt`, records 
  `Ledger.model_calls`, consumes `model_calls`, fills `ctx.model_failure`. 
  No `resp.text` returned; no `extract_c_source`; no `_save_candidate_
  source`; no `_apply_delta_response`; no `_apply_claims`. Partial output 
  can't become candidate/spec. 
- **Truncation `finish_reason="length"`.** `OpenAICompatBackend` returns 
  `ok=false`, `text=""`, `error="incomplete generation:
  finish_reason='length'..."`. Not reclassified `candidate_broken`. 
  `model_failure.finish_reason="length"`. One call spent. **No retry /
  reseed / refund / reclassification.** `initial_generation=true` if no 
  candidate; `refinement=true` if candidate already saved. `NO_CANDIDATE`
  if no source ever saved; `SCORED` on highest saved if refinement failed. 
- `ModelCallError` at round 0 → `status="error"`, 
  `failure_category="model_call"`. In refinement, `_b_/_c_...` returns 
  `_CAbort(status="error",category="model_call")`, or Runner catches. 
- Arm C Analyst `ModelCallError` refinement → `spec_updates` 
  `analyst_truncated`, fail-closed `spec_update`; `_CAbort`; last valid 
  spec preserved. Specifically truncation at `_apply_delta_response` isn't
  reached on `_model_call` failure because `_model_call` raises first; 
  `_apply_delta_response` itself classifies `finish_reason="length"` if 
  called. 
- **No LLM-level automatic retries.** `OpenAICompatBackend` retries only 
  transport-level HTTP `429`, `5xx`, or `requests.RequestException` within 
  `max_http_attempts`, sleeping `min(2**attempt,8)`. `_RETRYABLE={429}` 
  alone isn't the whole condition. Transport retries consume no model call. 
  `PiBackend` no retries. 

### Budgets

- `BudgetExhausted`. `_model_call` before dispatch; `_build_candidate` 
  repair `_model_call` propagation. `model_calls_max_per_run`; 
  `wall_clock_max_s_per_run`. Refinement pre-checks. `status=
  "budget_exhausted"`, `failure_category="budget_exhausted"`. If thrown 
  after a call was recorded, `model_failure` preserved verbatim. 
- `PromptBudgetExceeded`. `_guard_analyst_prompt`. `status="error"`, 
  `failure_category="prompt_budget"`. No oversized Analyst prompt sent. 
  Round0 `_RoundAbort`. Refinement `_CAbort`. 
- Execution budgets. `oracle_budget_left`, `cand_budget_left`. Round 0 
  diff can be skipped; refinement rounds stop; no mid-pool hard stop in 
  `diff_test`. 
- `_RoundAbort`, `_CAbort`. 

### Candidate + infrastructure

- **Compiler failure** `Candidate(ok=false,compile_stderr=...,
  compiler_exit=...)`. `compile_attempts`, `compile_failures`, 
  `compile_diagnostics`. Shared optional `implementer_repair`. If still 
  uncompilable, `candidate_broken`. **Scored 0.0** if source saved but 
  none compiled; `NO_CANDIDATE` if no source saved; **not**
  `model_call`. `_record_c_compile_events` for Arm C. No differential 
  counterexample from compilation failure. 
- **Source extraction** `extract_c_source→None`. Note; no source saved; 
  refinement previous source retained. 
- `compile_candidate` doesn't raise compile timeout, missing compiler, 
  compile error; returns `Candidate(ok=false...)`. `NativeBuildError` 
  for oracle target build. `BackendError`. `LedgerInvariantError`. 
  Unexpected `Exception` in `run_arm` → `status="error"`, 
  `failure_category="infrastructure"`, note; run_result still written. 
- Invalid spec delta / claims are **not** infrastructure crashes; invalid 
  spec keeps last valid spec; invalid claims rejected; logged. 
- Runner per-cell `run_arm` catches in-cell; not every setup/ledger error. 

### Terminal + evaluation + verification

- `_terminal_candidate`. `outcome`. 
- `status="ok"` doesn't mean correctness. `candidate_broken` doesn't 
  mean model-call failure. 
- `evaluate` `_pipeline_defects`, `MISSING RUN DIR`, `NO_CANDIDATE`, 
  `candidate_broken`, `measured_zero_uncompilable`, 
  `predefined_zero_no_candidate`; `NO_CANDIDATE` + `candidate_broken` + 
  technical + model-call + refinement failure are legitimate ITT 0.0/ 
  measured outcomes, not pipeline defects; missing/malformed artifacts 
  are. `eval.json` `final`, `initial`, `scoring`, `terminal_candidate`. 
- `report.collect_data`, `decide`. `INCONCLUSIVE`, `NON-EXPERIMENTAL`, 
  `GO`, `PARTIAL GO`, `NO-GO`. `report` CLI always returns 0; 
  `eval` + `verify` catch defects. `verify.verify_artifacts` returns 
  errors/warnings; CLI exits 1. `preflight`. 

---

## 10. Current implementation vs future

**Implemented roles/capabilities (Phases 0–4).** Cross-platform POSIX/Windows
`observe.run_observed` containment; Runner orchestration; frozen A/B/C arms
(with Phase 1 unified `PROMPT_VERSION`, refined-spec propagation, hardened
JSON delta parsing, and pure-stdlib ELF/PE `inspect_binary`); exploratory Arm D
with 5 deterministic CTAP agents (`agent_runtime.py`), run-scoped `ActionPool`
(`action_pool.py`), neutral deterministic Planner arbitration (`planner.py`,
no `planner` LLM role), bounded black-box Tool Agents (`tool_agents.py`
including `discover_re_tools`, bounded `inspect_disassembly`, and deterministic
seeded `generate_fuzz_probes`), fair multi-candidate tournaments
(`tournament.py`), and controlled paired CTAP ablation (`ablation.py` /
`reconx ablate-ctap`); SQLite Evidence Ledger; held-out evaluation; ITT
reporting; artifact verification (`verify.py`); and preflight/provenance.

**Future only.** Symbolic execution (`angr` / `Z3` SMT solving), dynamic
instrumentation (`Frida`), persistent coverage-guided `AFL++` fuzzing daemons,
arbitrary closed-source binary intake outside configured sandbox roots, and
formal equivalence proofs are not implemented. Supported claims mean
consistency with finite cited evidence, never formal proof.

---

## Historical audit notes & Phase 1–4 resolutions

1. **[Resolved in Phase 1] Arm C refinement specification handoff.**
   `_c_refinement_exchange` now passes `ctx.effective_spec` to `impl_spec_user`
   on every refinement round (`tests/test_phase1_stabilization.py`).
2. **Initial rendering across arms.** Arms A and B share byte-identical
   `impl_initial_user` prompts; Arm C (and exploratory Arm D) mediate initial
   observations through the Analyst into `## SPEC` before calling the
   Implementer.
3. **Observable tuple & flags.** `Observation.key`, `matches`,
   `differing_fields`, `diff_test`, and `evaluate._compare` compare byte-exact
   `(stdout, stderr, exit_code, timed_out, output_limit)` with sentinels `124`
   (timeout), `126` (streaming output cap), and `125` (compile failed).
4. **[Resolved in Phase 1] Unified `PROMPT_VERSION`.** `prompts.PROMPT_VERSION`
   is the single canonical constant re-exported by `reconx.__init__` and
   recorded identically across prompts, ledger, provenance, and reports.
5. **No-mock refusal contradicted.** `__main__`, README say run refuses 
   without endpoint; mock isn't silently substituted. But 
   `config._apply_env` rewrites kind `openai_compat`→`mock` when 
   `base_url` is empty; `cmd_run` constructs `MockBackend` (NON-
   EXPERIMENTAL warning); `run_experiment` check only triggers for 
   non-mock unconfigured. 
6. **CLI docstring stage count.** `__main__` says "all four stages" then 
   lists five; README + `preflight` + verify say five stages. 
7. **`cmd_smoke --config`.** Registered but ignored; `smoke_config()`. 
8. **`docs/PI_BACKEND.md`.** Stale `kind="kilo"`; says Kilo existing/
   default; `backend.thinking`; wrong model ids. Code valid kinds 
   `mock`,`openai_compat`,`pi`; no `BackendConfig.thinking`; 
   `runner.make_backend` passes `thinking=None`; `PiBackend` internally 
   `xhigh`. `pi_backend` failure says "use the kilo backend"; no Kilo 
   backend. `docs/PI_BACKEND.md` Space Bunny attempts not reachable. 
9. **Retry wording.** `docs/INTERNAL_IMPLEMENTATION_AUDIT.md` says 
   retries only on `_RETRYABLE={429}`; code retries `429`, `>=500`, 
   network `RequestException`; `docs/EXPERIMENT_DESIGN.md` says 
   429/5xx. 
10. **`PiBackend` verification mismatch.** `PiBackend.describe()` lacks 
    `max_tokens`; `verify._check_token_budget` + experiment checks 
    require it; Pi also doesn't receive `max_tokens`, `seed`, or check 
    `finish_reason="length"`; `usage_available=false`. Core OpenAI-
    compatible + mock satisfy `max_tokens` recording. 
11. **Specification machinery.** `_apply_spec_update` (round0); 
    `_apply_spec_delta` + `_parse_spec_delta` implemented/tested but not 
    called; `_record_spec_state` helper used only by `_apply_spec_delta`; 
    current refinement is `_apply_delta_response`; `DELTA_STATES` 
    broader vocabulary than states `_apply_delta_response` emits. 
12. **Counterexample auxiliary JSON.** SQLite ledger accurate 
    `round`, `disclosed`, `recurrence`; `_save_counterexample` writes 
    `.json` once at insertion before `_record_counterexamples` sets 
    `cx.round`; `round` in `.json` can remain `0`; `recurring` read 
    before `select_new`. Auxiliary `.json` isn't verify's authority. 
13. **Counterexample numbering.** `impl_patch_user` tries replace 
    `### COUNTEREXAMPLE`, but `render_counterexample` emits 
    `COUNTEREXAMPLE`; replacement no-op. 
14. **Rendering detail.** `render_observation` renders `stderr_text`, 
    not `stderr_hex`, despite general `*_hex` instructions; 
    `_render_evidence_item` (Arm C verified evidence) uses 
    `expected_stderr_hex`. 
15. **Run artifacts.** `Ledger` has optional `result_json` + `ALTER 
    TABLE`, but `run_arm` doesn't pass it; `_save_candidate_source` 
    writes source already extracted, not partial; `render...`. 
16. **Repo stale claims.** `__init__.py` says no Ghidra/angr/Z3/...; 
    README says no AFL++; both match current absence, but stale Pi/
    README/PROMPT_VERSION docs conflict as above. 
