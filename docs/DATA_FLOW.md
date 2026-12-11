# ReconX Data Flow

Current implementation only. See `docs/ARCHITECTURE.md` and
`docs/AGENT_WORKFLOW.md`. Source symbols are in `src/reconx/*.py`. 

## Data-flow diagram

```mermaid
flowchart LR
  subgraph Inputs["Deterministic inputs"]
    SEED["cfg.generator_seed"]
    T["TARGET_IDS"]
    GEN["generator.build_splits\n_draw_* + _fixed_pool"]
    SPLITS["initial / refinement / heldout\nBYTE-DISJOINT per target"]
    HEX["save_splits\n<target>.<split>.hex + manifests"]
  end
  subgraph Oracle["Binary oracle"]
    REF["targets/*.c\nnever in prompts"]
    BUILD["targets.build_targets\n-O2 + strip"]
    BIN["build/bin/<target>"]
    OBS["observe.run_observed\nObservation"]
  end
  subgraph Cell["arms.run_arm per cell"]
    INIT["initial_rows"]
    CANDSRC["extract_c_source"]
    SAVE["_save_candidate_source\nround<N>_<tag>.c"]
    COMPILE["candidate.compile_candidate\ngcc -O1 -std=c11"]
    REPAIR["_build_candidate\noptional implementer_repair"]
    DIFF["diff.diff_test\ncandidate vs oracle\nrefinement pool"]
    SELECT["diff.select_new\nk new undisclosed\nrecurrence"]
    CEX["Counterexample"]
  end
  subgraph Prompts["prompts.py"]
    RENDER["render_observation\nrender_counterexample"]
    EVID["_verified_evidence_for_c"]
    SPEC["impl_spec_user\nimpl_patch_user\nimpl_initial_user\ncompile_repair_user"]
    ANALYST["analyst_user\nrendered ledger view\nCITABLE IDS\ncurrent_spec"]
    BACKEND["BackendBase.chat\nMockBackend | OpenAICompatBackend | PiBackend"]
  end
  subgraph Ledger["ledger.Ledger SQLite"]
    RUNS["runs"]
    OBSDB["observations"]
    CLAIMS["claims + claim_revisions"]
    CEXDB["counterexamples\nappend-only"]
    CALLS["model_calls"]
    CEVENTS["compile_events\nnon-behavioral"]
  end
  subgraph Eval["evaluate.py — held-out only"]
    HELDOUT["heldout"]
    EVAL["evaluate_experiment\ncompile_round_candidate\n_compare"]
    EVALFILE["eval.json\neval_summary.json"]
  end
  subgraph Output["Output"]
    REPORT["report.build_report\nreport.json report.md\nITT + paired + verdict"]
    VERIFY["verify.verify_artifacts"]
    PREFLIGHT["preflight.preflight"]
  end
  CELLS["run_result + prompts + candidates + counterexamples"]
  SEED --> GEN
  T --> GEN
  GEN --> SPLITS --> HEX
  HEX --> INIT
  HEX --> DIFF
  REF --> BUILD --> BIN --> OBS
  OBS --> INIT
  BIN --> DIFF
  CANDSRC --> SAVE --> COMPILE
  COMPILE --> REPAIR
  REPAIR --> COMPILE
  COMPILE --> DIFF
  DIFF <--> OBS
  DIFF --> CEX
  CEX --> SELECT
  CEX --> CEXDB
  SELECT --> CEXDB
  INIT --> OBSDB
  CEX --> ANALYST
  INIT --> ANALYST
  CLAIMS --> ANALYST
  CEVENTS --> ANALYST
  RENDER --> SPEC
  RENDER --> ANALYST
  EVID --> SPEC
  SPEC --> BACKEND
  ANALYST --> BACKEND
  BACKEND --> CANDSRC
  BACKEND --> CALLS
  CEXDB --> CLAIMS
  OBSDB --> CLAIMS
  RUNS --> OBSDB
  RUNS --> CEXDB
  RUNS --> CLAIMS
  RUNS --> CALLS
  RUNS --> CEVENTS
  SAVE -.-> EVAL
  CELLS -.-> EVAL
  CELLS -.-> REPORT
  CELLS -.-> VERIFY
  HELDOUT --> EVAL
  BIN --> EVAL
  EVAL --> EVALFILE
  EVALFILE --> REPORT
  EVALFILE --> VERIFY
  REPORT --> VERIFY
  PREFLIGHT -.-> RUNS
```

---

## 2. Binary targets + observation + rendering

**Binary targets.** `targets.TARGET_IDS`; `targets/*.c`. `build_targets`
compiles reference C to stripped native binaries. `targets.load_oracle`. 
Targets: `pktdec`, `binint`, `rld`, `cksum`, `kvparse`. Reference source is
never shown to models. No arbitrary ELF/PE intake. 

**Observation.** `observe.Observation`. `stdout`, `stderr`, `exit_code`, 
`timed_out`, `output_limit`, `duration_ms`. `key`, `matches`, 
`differing_fields`. `matches` checks `stdout`, `stderr`, `exit_code`, 
`timed_out`, `output_limit`. Field names for mismatches: `stdout`, `stderr`, 
`exit`, `timeout_flag`, `output_limit_flag`. Byte-exact; no trimming or 
normalization. 

**Protocol.**
- timeout → `TIMEOUT_EXIT_CODE=124`, `timed_out`, empty streams. 
- output cap → truncated streams, `OUTPUT_LIMIT_EXIT_CODE=126`, 
  `output_limit`. 
- uncompilable candidate → `COMPILE_FAILED_EXIT_CODE=125`, never oracle. 
- `candidate_observe`. `compile_failed_observation`. `run_observed`. 
- spawn failure → `127`. `ProcessLimits`. POSIX `_preexec` (`rlimit` + `setsid` + `os.killpg` post-parent-exit cleanup); Windows `CREATE_SUSPENDED` Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) + `STARTUPINFOEXW` (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST` stdio allowlist) + scoped `SetErrorMode` + `win32_binmode` (`_O_BINARY` CRT shim); real-time streaming `out_cap_bytes` reader threads on both platforms; `BASE_ENV`.
- pure-stdlib binary header inspection → `targets.inspect_binary` (`ELF` / `PE/COFF` format, architecture, `size_bytes`, `stripped`, `sha256`) recorded in `provenance.target_binaries` and verified by `preflight` / `verify`.

**Rendering.** `render_observation`. `render_counterexample`. 
`escaped_text`. `render_observation` renders `input_hex`, `input_text`, 
`stdout_hex`, `stdout_text`, `stderr_text`, `exit`; it doesn't render 
`stderr_hex`. `stderr_text` is lossless. `render_counterexample` renders 
oracle/candidate `stdout_hex`, `stdout_text`, `stderr_text`, `exit`, 
`fields`. `_render_evidence_item` uses `expected_stderr_hex`. Arm C 
`verified_evidence_block`. `EVIDENCE_MAX_ITEMS`, `EVIDENCE_MAX_ITEM_CHARS`, 
`EVIDENCE_MAX_TOTAL_CHARS`. Whole items omitted; no mid-example truncation. 
`compile_error` rendering truncates `[:4000]`. 

---

## 3. Deterministic input generation + splits

`generator.build_splits`. `SPLIT_ORDER`. `initial`, `refinement`, `heldout`. 
Pilot `20/100/200`. `n_heldout > n_initial`. `base_seed=cfg.generator_seed`. 
Byte-level disjointness within target. `_fixed_pool`. `_DRAWERS`. 
`_SPLIT_OFFSET`. `MAX_INPUT_BYTES`. 

**Drawers.** `_draw_pktdec`, `_draw_binint`, `_draw_rld`, `_draw_cksum`, 
`_draw_kvparse`. 

**Persistence.** `save_splits`. `<target>.<split>.hex`. One hex string per 
input. **Empty line means empty input `b""`.** `load_splits`. Manifest. 
`SPLITS_FROZEN.md`. `verify_all_disjoint`. `runner.generate_splits`. 

**Flow.** `initial` → oracle observations + implementer/spec context. 
`refinement` → `diff_test`. `heldout` → `evaluate` only, not `run_arm`. 

**Seeds.** `RunContext.seed=cfg.model_seed+rep*1000`. `_model_call` per-call 
`seed=ctx.seed+seq`. `ctx.seed`, `model_seed`, `generator_seed` are 
different. 

---

## 4. Candidate generation + compilation

**Extraction.** `candidate.extract_c_source`. `_FENCE_RE`. Fenced `c`, `C`, `cpp`, or plain blocks; optional tag; last qualifying block wins; 
prefer `#include`/`int main`; raw unfenced `#include...int main`. 
Leading/trailing newlines stripped; final newline added. `None`. 

**Persistence.** `_save_candidate_source`. `round<N>_<tag>.c`. 
Round 0 tag `initial`. Arm B `patched`. Arm C `spec`. `repair1`, `repair<N>`. Source saved before 
compile; failed compilation doesn't delete. Truncated/failed model output not 
saved. `saved_sources`. 

**`Candidate`.** `source`, `ok`, `binary`, `compile_stderr`, 
`compile_attempts`, `compiler_exit`, `broken`. 

**`_build_candidate`.** `compile_candidate`. `gcc -O1 -std=c11`. 30s. 
`workdir`. `BASE_ENV`. `source=None`. `_repair_max`. `compile_repair_user`. 
`implementer_repair`. `compile_diagnostics`. `{round,attempt,stderr[:500]}`. 

**Compile repair.** `compile_repair_attempts`. Only compiler error. No oracle 
info. `ModelCallError`, incl. truncation, + `BudgetExhausted` propagate. 

**Compilation event.** `_record_c_compile_events`. `add_compile_event`. 
`event_type="compile_failure"`. `candidate_id`. `round`. `spec_version`. 
`spec_sha256`. `compiler_exit`. `repair_attempt`. `previous_valid_candidate_available`.
`diagnostic`. `COMPILE_EVENT_MAX_DIAGNOSTIC=2000`. 

---

## 5. Counterexamples + ledger

### `Counterexample`

`cex_id`. Runner `<run_id>#cexNNN`. `input`. `oracle_stdout`, 
`oracle_stderr`, `oracle_exit`. `cand_stdout`, `cand_stderr`, `cand_exit`. 
`fields`. `round`. `recurring`. `obs_id`. `oracle_observation`. 
`cand_observation`. `as_prompt_dict`. `render_counterexample`. 

**Generation.** `diff_test`. `oracle_cache`. `candidate_observe`. 
`oracle.observe`. `candidate_execs`. `oracle_execs`. 

**Selection.** `select_new`. `k`. `disclosed`. new undisclosed. `recurring`. 
`recurrence`. `_record_counterexamples`. `_save_counterexample`. 

**Flow.** round0 recorded; `_disclose`; `_disclose` adds `<cex_id>#oracle`; 
next rounds re-diff; `bump_recurrence`; new mismatches; `resolve_counterexample`. 
Nothing deleted. 

### `_record_counterexamples`

Dedupe per run by `cx.input.hex()`. `recorded`. `cex_id`. `add_counterexample`. 
`fields`. `oracle_obs`. `cand_obs`. `cx.round`. 

### `_disclose`

`disclose_counterexample`. `<cex_id>#oracle`. `observations`. `obs_seq`. 
`cx.obs_id`. 

### `Ledger` schema

**`runs`.** `run_id`, `target_id`, `arm`, `rep`, `model_id`, `seed`, 
`prompt_version`, `experimental`, `started_at`, `ended_at`, `status`, 
`config_json`, optional `result_json`. 

**`observations`.** `obs_id`, `run_id`, `target_id`, `input_hex`, 
`stdout_hex`, `stderr_hex`, `exit_code`, `timed_out`, `output_limit`, 
`source`, `test_set`, `round`, `seq`, `created_at`. `source` 
`oracle`,`candidate`,`heldout_oracle`. `test_set` 
`initial`,`refinement`,`heldout`. `<run_id>#obsNNNN`. 

**`claims`.** `claim_id`, `run_id`, `target_id`, `claim_text`, `scope`, 
`status`, `revision`, `sup_evidence`, `con_evidence`, `created_at`, 
`updated_at`. `Unknown`,`Supported`,`Refuted`. **"Proved" rejected.** 
Supported: `sup_evidence` non-empty + no `con_evidence`. Refuted: 
`con_evidence` non-empty. Evidence ids traceable. `_apply_claims`. 
`_normalize_evidence_id`. `_resolve`. matching `(claim_text,scope)`. 

**`claim_revisions`.** append-only; revision + text/scope/status/evidence + 
note + created_at. 

**`counterexamples`.** `cex_id`, `run_id`, `target_id`, `round`, 
`input_hex`, `oracle_stdout_hex`, `oracle_stderr_hex`, `oracle_exit`, 
`cand_stdout_hex`, `cand_stderr_hex`, `cand_exit`, `fields`, `disclosed`, 
`disclosed_round`, `recurrence`, `status`, `created_at`. Oracle/candidate 
payloads immutable. `delete_counterexample` raises. `status` 
`open`,`disclosed`,`resolved`,`stale`. 

**`model_calls`.** `call_id`, `run_id`, `role`, `round`, `prompt_path`, 
`model_id`, `seed`, `usage_available`, `prompt_tokens`, `completion_tokens`, 
`http_attempts`, `latency_ms`, `status`, `error`, `created_at`. `record_model_call`.
Roles `implementer`, `analyst`, `implementer_repair`. 

**`compile_events`.** `event_id`, `run_id`, `event_type`, `round`, 
`candidate_id`, `spec_version`, `spec_sha256`, `compiler_exit`, 
`repair_attempt`, `previous_valid_candidate_available`, `diagnostic`, 
`created_at`. 

**Auxiliary counterexample files.** `.input` + `.json`. `.json` fields 
`cex_id`, `round`, `fields`, `input_hex`, `oracle`, `candidate`, 
`recurring`. `oracle`/`candidate` `stdout_hex`, `stderr_hex`, `exit`. 
Not authoritative for verify. 

---

## 6. Model + prompt artifacts

**`ModelResponse`.** `text`, `ok`, `model`, `error`, `usage_available`, 
`prompt_tokens`, `completion_tokens`, `reasoning_tokens`, `http_attempts`, 
`latency_ms`, `finish_reason`, `response_model`, `content_chars`, 
`reasoning_field_chars`. 

**Backends.** `BackendBase`. `MockBackend`. `OpenAICompatBackend`. 
`PiBackend`. `MockBackend` NON-EXPERIMENTAL. `OpenAICompatBackend`. 
`PiBackend`. 

**Saved prompts.** `save_prompt`. `prompts/NNN_<role>.json`. `messages`. 
`system` + `user`. `role`. `target`. `arm`. `rep`. `seed`. `call_seed`. 
`round`. `phase`. `model`. `backend`. `prompt_version`. `response_*`. 
`response_text` bounded 65536. `response_diagnostics`. `usage`. 
Secret-free. No raw partial truncated provider output saved. 

---

## 7. `run_result.json`

`run_arm`. `run_id`, `target_id`, `arm`, `rep`, `seed`, `model`, `backend`, 
`experimental`, `prompt_version`, `status`, `started_at`, `ended_at`, 
`wall_clock_s`, `rounds_used`, `model_calls`, `http_attempts`, `usage`, 
`oracle_execs`, `candidate_execs`, `compile_attempts`, `compile_failures`, 
`compile_diagnostics`, `counterexamples_recorded`, `counterexamples_disclosed`,
`final_candidate_compiles`. 

`status`. `ok`, `candidate_broken`, `budget_exhausted`, `error`. 
**`status=ok` execution only.** 

`final_candidate`. `_terminal_candidate`. `present`. `round`. `tag`. 
`compiles`. `path`. `n_saved_sources`. `n_rounds_saved`. `outcome`. 
`SCORED`. `NO_CANDIDATE`. `candidate_broken`. 

`failure_category`. `model_failure`. `technical_failure`. `notes`. 
`model_call`. `budget_exhausted`. `infrastructure`. `prompt_budget`. 
`stage`. `round`. `call_type`. `finish_reason`. `initial_generation`. 
`refinement`. `candidate_available`. 

`spec_version`. `spec_sha256`. `last_spec_state`. `spec_updates`. 
`spec_deltas`. `omitted_evidence`. `prompt_budget_checks`. `compile_events`. 
`compile_events_delivered`. `stop_reason`. `provenance`.

---

## 8. Evaluation

**Held-out.** `evaluate`. `load_splits(...,"heldout")`. Only stage. Not in 
prompts/claims/specs/counterexamples/refinement. 

**Candidate snapshots.** `collect_round_sources`. `_ROUND_RE`. `_tag_rank`. 
`_TAG_ORDER`. `compile_round_candidate`. 

**Comparison.** `_compare`. `Observation.matches`. `n=n_heldout`. `matches`. 
`agreement`. `mismatch_examples`. `evaluate.obs` cache. `candidate_observe`. 

**`eval.json`.** `result`, `scoring`, `terminal_candidate`, `initial`, 
`final`, `rounds`, `heldout_n`, `oracle_execs`, `candidate_execs`. 
`agreement` percentage points. `measured`. `measured_zero_uncompilable`. 
`predefined_zero_no_candidate`. `SCORED`. `NO_CANDIDATE`. per-round + final + 
initial. 

**`eval_summary`.** `_pipeline_defects`. `MISSING RUN DIR`. 
`eval_summary.json`. `eval_cache`. 

**Consistency.** `verify`. `final.round`. `final.compiles`. `final.n`. 
`agreement`. `result`. `scoring`. `terminal_candidate`. 

---

## 9. Reporting

`report.collect_data`. `aggregate`. `decide`. `build_report`. 

**Cells.** `expected_cells`. `cell_id`. planned `(target,arm,rep)`. 
`pipeline_defects`. `technical_failures`. `duplicate_cells`. 
`evaluated_cells`. `nonexperimental`. no missing/duplicate/unexpected. 

**Macros.** per-target per-arm per-rep. `itt_final_macro_agreement`. 
`final_macro_agreement`. `initial_macro_agreement`. `complete_case_final_macro_agreement`.
Primary intention-to-treat. `NO_CANDIDATE` 0.0; 
`candidate_broken` 0.0; uncompilable 0.0; technical/model-call/refinement/
budget/truncation legitimate ITT when scored; no exclusions. 

**Paired.** `C-A`. `B-A`. `C-B`. `mean_diff`. `wins`. `n_targets`. 

**Decision.** `GO`. `PARTIAL GO`. `NO-GO`. `INCONCLUSIVE`. 
`NON-EXPERIMENTAL`. `per_rep_macro_std`. `max_tokens`. 

**Outputs.** `report.json`. `report.md`. `DECISION_RULES_TEXT`. `report` 
doesn't call `verify`. 

---

## 10. Verification + preflight

`verify_artifacts`. read-only. `render_verification`. Cells. Artifacts. Eval 
schema. Source candidate. Failure classification. No pipeline defect →0.0. 

**Token budget.** `frozen_token_budget`. `docs/PREREGISTERED_PROTOCOL.json`. 
`max_tokens`. `RECON_MAX_TOKENS`. `committed_max_tokens`. 
`experiment_config`. `run_result`. `report`. `TOKEN_DRIFT`. 

**Preflight.** `preflight`. no writes. no model calls. no network. Splits. 
Output root non-empty. backend `set`/`unset`. `required_stages`. 
`artifact_expectations`. `truncation_policy`. 

---

## 11. Provenance + experiment artifacts

**Files.** `experiment_config.json`. `to_dict(redact=true)`. 
`experiment_summary.json`. `ledger.sqlite`. `splits`. `eval_cache`. 

**`experiment_config`.** `BackendConfig.describe`. no secrets. 
`committed_max_tokens` excluded. `provenance`. 

**Provenance.** `source_fingerprint`. `git_state`. `compiler_identity`. 
`runtime_identity`. `target_binaries`. `preregistration`. 
`FINGERPRINT_ROOTS`, `FINGERPRINT_SUFFIXES`, `TREE_ALGORITHM`. 
`docs/PREREGISTERED_PROTOCOL.json`. `PREREG_PATH`. 

---

## 12. State + errors

**Durable.** splits; SQLite; prompts; candidates; counterexamples; 
run_result; experiment; eval; report. 

**Ephemeral.** `RunContext`; current source/candidate/spec; `disclosed`; 
`recorded`; `disclosed_cexps`; `pool`; `selected`; `oracle_cache`; claim 
views. No checkpoint resume. 

**Errors.** `ModelResponse(ok=false)`. `ModelCallError`. `BudgetExhausted`. 
`PromptBudgetExceeded`. `_RoundAbort`. `_CAbort`. `BackendError`. 
`NativeBuildError`. `LedgerInvariantError`. `Candidate(ok=false)`. invalid 
spec + claims. `candidate_broken`. `NO_CANDIDATE`. `SCORED`. `pipeline_defect`.
`model_call`. `infrastructure`. `prompt_budget`. `budget_exhausted`. `INCONCLUSIVE`. 

Failed/truncated model calls don't poison earlier saved candidate/spec; last 
valid spec preserved; terminal uses highest saved candidate; no partial 
output; claims rejected individually; compile events non-behavioral; pipeline 
defects aren't zeros. 

---

## 13. Exploratory Arm D, CTAP & Tooling Data Flow (Phases 2–5)

In exploratory **Arm D** (`arms._run_arm_d`), additional structured artifacts
and SQLite tables extend the run ledger without altering frozen A/B/C schemas:

- **Tool invocations (`tool_agents.py` → `tool_invocations` table & `run_result.json.tool_invocations`):**
  - `static_inspector` (`inspect_static`, bounded `STATIC_MAX_READ_BYTES` = 4 MiB, section names, entropy, refined `_is_sensitive_string` redacting paths/secrets while keeping benign `/` tokens, `discover_re_tools`, and optional `inspect_disassembly` via `run_observed`).
  - `dynamic_probe` (`select_probe_inputs`, optional deterministic seeded `generate_fuzz_probes`, and `run_probes` via `run_observed`, writing oracle observations `<run_id>#obsNNNN` to `observations`).
  - `diff_analyzer` (`analyze_counterexamples`, clustering failure modes and byte-divergence offsets).
- **CTAP action lifecycle (`action_pool.py`, `agent_runtime.py` → SQLite & `run_result.json`):**
  - `action_instances` (`ActionInstance` published by the 5 deterministic agents `agt-static`, `agt-probe`, `agt-analyst`, `agt-implement`, `agt-repair`; `TERMINATE` excluded; validated by `MATERIAL_STATE_KEYS` / `material_state_fingerprint` and `AgentBudgetPolicy`).
  - `agent_action_proposals` (`AdoptionIntent` → `AgentProposal` with `source` ∈ `{"own", "cross_agent"}` and disposition tracked through neutral `planner.arbitrate_agent_proposals`; zero `planner` LLM calls).
  - `planner_decisions` (`PlannerDecision` / centralized `PlannerStopDecision`).
  - `action_reuse` (`AuthorizedReuse` linked to `planner_decision_id`, followed by `Execution` records in `run_result.json.executions`).
- **Tournaments (`tournament.py` → `tournament_evaluations` table & `run_result.json.tournaments`):**
  - `evaluate_tournament` allocates `max_cand_execs` fairly across compiling entrants and ranks by compilation, evaluation tier, pass rate, evaluated-input parity, zero faults, and source size.
- **Controlled CTAP ablation (`ablation.py` / `reconx ablate-ctap`):**
  - Runs paired `without_ctap` (`ctap_enabled=False`) and `with_ctap` (`ctap_enabled=True`) Arm D sub-experiments over shared byte-disjoint splits with configurable `--backend {mock,pi,gemini}` and `--agent-mode {deterministic,llm}`, producing `ablation_report.json` and `ablation_report.md` with separate `engineering_correctness` and `empirical_observations` blocks (`verify.py` enforces zero cross-agent proposals/reuses when `ctap_enabled=False`, per-agent `AgentBudgetPolicy` caps, and zero `planner` LLM calls).
- **Per-agent LLM calls (`agent_llm_calls` table & `run_result.json.agent_llm_usage`, Phase 5):**
  - When `agent_mode="llm"`, `agent_llm_calls` records per-agent `generate` / `evaluate` calls, prompt paths (`prompts/agent_NNN_<agent>_<kind>.json`), accepted/raw token counts, and deterministic fallback reasons; `GeminiBackend` resolves keys solely from `GEMINI_API_KEY` or `.secrets/gemini_api_key.txt`.
- **Deep RE pre-analysis (`--deep-re` → `run_deep_re_preanalysis`, Phase 6):**
  - Opt-in Round-0 `deep-re-cache-v2` cached structural pre-analysis strictly via `run_observed`, injecting sanitized CFG/function hints plus genuine bounded Ghidra pseudocode when validated into `evidence_context` for `agt-static` and `agt-analyst`.
  - Cache files `re_cache/deep_re_<binary-sha256-prefix>_<identity-sha256-prefix>.json` require `cache_ok`, exact `cache_identity`, `cache_sha256`, and `cache_schema_version`. Identity = `binary_sha256` + `rizin_version` + `ghidra_version` + `selected_tools` + `analysis_settings` + `cache_schema_version`. Settings include `deep_re`, timeouts, `max_functions`, `max_output_bytes`, `mem_mb`, `post_script_sha256`; timeouts include `timeout_sec`, `ghidra_timeout_sec`, `per_function_timeout_sec`. `unavailable` vs `not_applicable` are distinct. Failed, incomplete, malformed, empty, partial, truncated, timed-out, output-limited, or nonzero analyses are not cached as successful.
  - Rizin `aflj`, `objdump` disassembly, and diagnostics remain separate. `disasm_snippet_hints` holds disassembly snippets; `pseudoc_hints` / `decompiled_functions` require validated `ghidra_decomp_interface`. `ghidra_analysis_metadata` contains status, version, counts, truncation, and diagnostics. `objdump` fallback may contribute metadata/features but fallback-only results are not `cache_ok`.
  - Ghidra uses `analyzeHeadless` + bundled `ExportDecompiledFunctions.java` + `DecompInterface`, producing JSON `provenance="ghidra_decomp_interface"`, `functions_decompiled[].{name,entry,signature,c_code}`, `total_functions_seen`, and `truncated`. Function-level invalid/empty output is counted; only complete untruncated validated functions are cached. Overall `ok`/`cache_ok` are distinct from `pseudocode_extracted`. Sanitized output enforces byte caps and removes control chars/sensitive paths; scratch projects are deleted; `DecompInterface.dispose()` is in `finally`. Failure modes include `timeout`, `output_limit`, `error`, `empty_decompiler_output`, `script_missing`, `OSError`, malformed output, and `subprocess.TimeoutExpired`.
- **5-Condition Empirical Benchmark (`benchmark.py` / `reconx benchmark` / `verify_benchmark_suite`, Phase 6):**
  - Resumable (`--resume`) 5-condition evaluation across `arm_a`, `arm_b`, `arm_c`, `arm_d_without_ctap`, and `arm_d_with_ctap` under matched splits, seeds, and budgets, outputting `benchmark_report.json`, `benchmark_report.md`, `benchmark_manifest.json`.
  - `recon-benchmark-config-v1` SHA-256 `config_fingerprint` + `config_components` are written per manifest/report/condition/cell. Components include backend + resolved model (no secrets), process + budgets + `AgentBudgetPolicy`, `agent_mode`, `deep_re`, analysis-tool identity/settings, targets/reps, actual split hashes, `generator_seed`, `model_seed`, rep seeds, conditions. Per-cell `cell_meta.json` = `config_fingerprint`, `config_components`, `condition`, `target`, `rep`, `run_id`.
  - `--resume` first validates current vs stored fingerprints and components, split identity, backend/model, budgets, seeds, targets/reps, deep-RE settings, metadata presence, and validity. Mismatch/legacy/missing/inconsistent/stale artifacts reject before any cell is skipped/purged/overwritten; CLI returns `2`. Verification checks `config_fingerprint_ok` + cross-file consistency in addition to existing engineering checks.
  - When `agent_mode="llm"`, `agent_llm_calls` records per-agent `generate` / `evaluate` calls, prompt paths (`prompts/agent_NNN_<agent>_<kind>.json`), accepted/raw token counts, and deterministic fallback reasons; `GeminiBackend` resolves keys solely from `GEMINI_API_KEY` or `.secrets/gemini_api_key.txt`. Phase 6 remediation itself introduces no new LLM calls.

**Future only (not implemented):** symbolic execution (`angr` / `Z3` SMT constraint solving), dynamic binary instrumentation (`Frida`), persistent coverage-guided `AFL++` fuzzing daemons, arbitrary external closed-source binary intake outside configured sandbox roots, and formal equivalence proofs.
