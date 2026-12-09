# ReconX — Internal Implementation Audit

**Workspace:** `.`  
**Branch/commit:** `main` at `b60d32e` (per assignment context)  
**Audit mode:** read-only; no application source modified; baseline checks run by Release Manager.  
**Baseline facts supplied (not re-run):** build passed for 5 targets; full pytest suite 327 passed; `python -m reconx smoke --runs-root /tmp/opencode/reconx-smoke` passed.

---

## 1. Verified source of truth

| Fact | Evidence |
|---|---|
| Package name/version `reconx 0.1.0`, Python ≥3.11, runtime dep `requests` only | `pyproject.toml: [project]`, `[build-system]` |
| Package root is `src/reconx` (setuptools `packages.find where=["src"]`) | `pyproject.toml: [tool.setuptools.packages.find]` |
| Pytest collects `tests/`, prepends `src` to path, `-q` | `pyproject.toml: [tool.pytest.ini_options]` |
| Five targets: `pktdec, binint, rld, cksum, kvparse` | `src/reconx/targets.py: TARGET_IDS` |
| Three arms A/B/C; claim statuses Unknown/Supported/Refuted; exit sentinels 124/126/125 | `src/reconx/__init__.py: ALL_ARMS, CLAIM_STATUSES, TIMEOUT_EXIT_CODE, OUTPUT_LIMIT_EXIT_CODE, COMPILE_FAILED_EXIT_CODE` |
| Eight CLI subcommands | `src/reconx/__main__.py: main()` |
| Primary config is `config/pilot.json` (`experiment_id=pilot-v1`), frozen cap 16384 | `config/pilot.json`, `docs/PREREGISTERED_PROTOCOL.json` |
| Current prompt contract is v6, implemented in `prompts.py` | `src/reconx/prompts.py: PROMPT_VERSION = "recon-prompts-v6"` |
| Artifact binding is a deterministic source fingerprint; Git is best-effort | `src/reconx/provenance.py: source_fingerprint(), git_state()` |
| Held-out split is opened only by the evaluator | `src/reconx/evaluate.py` module docstring; `src/reconx/runner.py` docstring |

---

## 2. Repository / package map

```
Agent_based_systems/
├── README.md                     user-facing overview (partially stale; see §9)
├── pyproject.toml                packaging + pytest config
├── .gitignore                    runs/, build/, __pycache__/, *.pyc, .secrets/, .pytest_cache/, *.egg-info/
├── md2pdf.py                     standalone PDF utility at repo root (37 KB, not part of package)
├── src/reconx/                   19 Python modules (below)
├── config/                       9 JSON experiment configs
├── targets/                      5 reference C sources (7.2/2.4/1.9/2.7/2.0 KB)
├── tests/                        18 test modules + conftest.py
├── docs/                         design, preregistration, Pi note, role report, diagnostics, protocol freeze
├── build/                        compiled targets (gitignored, present locally)
├── runs/                         experiment artifacts (gitignored, present locally)
├── .secrets/                     kilo.key, kilo-oauth-access (gitignored, present locally)
├── ReconX-Vault/                 Obsidian vault + development-plan PDF/TeX/MD (NOT gitignored)
├── .ruff_cache/                  ruff cache (NOT gitignored)
├── .pytest_cache/, __pycache__/, src/reconx.egg-info/   caches (ignored)
└── docs/reconx_roles_assets/     assets for docs/ReconX_Roles.*
```

### `src/reconx` module list

| Module | Size | Role |
|---|---|---|
| `__init__.py` | 1.1 KB | version, arm ids, claim statuses, exit sentinels, **stale** `PROMPT_VERSION` |
| `__main__.py` | 8.3 KB | argparse CLI dispatch |
| `config.py` | 8.8 KB | dataclass config + env overrides + validation |
| `runner.py` | 7.8 KB | split generation/verification, matrix execution, mock/smoke config |
| `arms.py` | 66.6 KB | per-arm orchestration, ledger-mediated Arm C, terminal-state policy |
| `backend.py` | 17.3 KB | `ModelResponse`, `BackendBase`, `MockBackend`, `OpenAICompatBackend` |
| `pi_backend.py` | 6.5 KB | `PiBackend` (Pi CLI subprocess) |
| `candidate.py` | 3.6 KB | source extraction, compilation, bounded candidate execution |
| `generator.py` | 17.0 KB | deterministic per-target input generators + split persistence |
| `observe.py` | 4.4 KB | `Observation`, rlimit-bounded `run_observed` |
| `diff.py` | 4.3 KB | `Counterexample`, `diff_test`, `select_new` |
| `ledger.py` | 23.1 KB | SQLite evidence ledger + invariants |
| `targets.py` | 3.8 KB | target registry, native build+strip, `TargetOracle` |
| `prompts.py` | 25.8 KB | versioned prompt builders + deterministic evidence selection |
| `evaluate.py` | 10.2 KB | held-out evaluation and `eval.json`/`eval_summary.json` |
| `report.py` | 32.5 KB | aggregation, decision rules, Markdown report |
| `verify.py` | 32.5 KB | read-only artifact verification + prereg token check |
| `preflight.py` | 12.1 KB | read-only launch readiness check |
| `provenance.py` | 9.0 KB | source fingerprint, git/compiler/runtime/target/prereg identity |

Dependency direction (verified from imports): `__main__` → `config`/`runner`/`targets` and lazily `preflight`/`verify`/`evaluate`/`report`/`backend`; `runner` → `arms`, `backend`, `pi_backend`, `generator`, `ledger`, `provenance`, `targets`; `arms` → `backend`, `candidate`, `diff`, `ledger`, `observe`, `prompts`, `provenance`, `targets`; `evaluate` → `candidate`, `generator`, `observe`, `targets`; `report`/`verify`/`preflight` → `config`, `prompts`/`verify`, `provenance`.

---

## 3. Actual CLI surface

Defined in `src/reconx/__main__.py:main()`. Every subcommand accepts `--config` and `--runs-root` via `_add_config_arg` (except `build`).

| Command | Options | Behavior (code evidence) |
|---|---|---|
| `build` | none | `targets.build_targets(DEFAULT_BIN_DIR)`; prints path + `stripped` (`cmd_build`) |
| `splits` | `--config`, `--runs-root` | generates splits under `<runs-root>/<experiment_id>/splits`, verifies disjointness, exit 1 if any target not disjoint (`cmd_splits`) |
| `run` | `--config`, `--runs-root`, `--targets`, `--arms`, `--reps`, `--backend {mock,pi}` | overrides config, optional mock/pi backend, runs full matrix, prints next-stage commands (`cmd_run`) |
| `eval` | `--config`, `--runs-root` | `evaluate_experiment`; prints per-cell agreement; exit 1 on `_pipeline_defects` (`cmd_eval`) |
| `report` | `--config`, `--runs-root` | `report.build_report`; prints decision + rationale; always exit 0 (`cmd_report`) |
| `verify` | `--config`, `--runs-root` | `verify.verify_artifacts`; exit 1 if `ok` false (`cmd_verify`) |
| `preflight` | `--config`, `--runs-root` | read-only checks; exit 1 if `ok` false (`cmd_preflight`) |
| `smoke` | `--config`, `--runs-root` | **ignores `--config`**, uses `runner.smoke_config()`; mock run + eval + report; exit 0 only if decision is `NON-EXPERIMENTAL` (`cmd_smoke`) |

Notes:
- `--backend` accepts only `mock` or `pi`; the OpenAI-compatible backend is selected only through `backend.kind` in JSON (`choices=["mock", "pi"]`).
- `cmd_smoke` registers `--config` but never calls `load_config`, so passing `--config` has no effect (verified in `cmd_smoke`: `cfg = smoke_config()`).
- The module docstring in `__main__.py` says “End-to-end experimental workflow (all four stages are required)” but immediately lists **five** stages (preflight, run, eval, report, verify). README says five. Documentation defect only.

---

## 4. Implemented module inventory

### 4.1 `config.py`
- **Purpose:** load experiment JSON + environment overrides; validate effective backend.
- **Types:** `BackendConfig` (kind, base_url, model, api_key, extra_headers, temperature, seed, max_tokens=4096, timeout_s=180, max_http_attempts=4, extra_body, `committed_max_tokens`), `Budgets` (rounds 3, cex/round 3, calls/run 12, repairs 1, wall 900 s, oracle/candidate exec 4000), `ProcessLimits` (2 s, 512 MB, 1 MiB), `ExperimentConfig` (5 targets, 20/100/200, 2 reps, A/B/C, seeds 20261015/777).
- **Key functions:** `load_config(path)`, `_apply_env(backend)`, `_validate_backend(backend)`.
- **Env contract:** `RECON_BASE_URL`, `RECON_MODEL`, `RECON_API_KEY`, `RECON_API_KEY_FILE`, `RECON_EXTRA_HEADERS`, `RECON_EXTRA_BODY`, `RECON_MAX_TOKENS` (module docstring + `_apply_env`).
- **Inputs/outputs:** JSON path → validated `ExperimentConfig`; raises `ValueError` on unknown top-level keys, invalid `RECON_EXTRA_BODY`, non-positive/non-integer `RECON_MAX_TOKENS`, out-of-range `max_tokens` (1..1,000,000), reserved `extra_body` keys, invalid arm, or `n_heldout <= n_initial`.
- **Failure behavior:** unknown **backend** keys are silently dropped: `bk = {kk: vv for kk, vv in v.items() if kk in {fields of BackendConfig}}` — no error. (Consequence in §7.) Malformed `RECON_EXTRA_HEADERS` is silently ignored (`pass` comment).
- **Degradation:** `_apply_env` rewrites `kind="openai_compat"` to `"mock"` when no `base_url` is set.

### 4.2 `runner.py`
- **Purpose:** generate/verify splits and execute the target × arm × replication matrix.
- **Key symbols:** `RUNS_ROOT`, `SPLITS_DIR_NAME`, `generate_splits`, `verify_splits`, `make_backend`, `run_experiment`, `smoke_config`.
- **Inputs/outputs:** `ExperimentConfig` → run directories under `<runs-root>/<experiment_id>/<target>/arm<X>_rep<k>/`; writes `experiment_config.json` (redacted config + provenance), `experiment_summary.json`, ledger, splits.
- **Notable behavior:** always calls `build_targets(DEFAULT_BIN_DIR)` when `ensure_built=True`; only regenerates splits if the **first configured target's** `*.initial.hex` is absent (`if not (splits_dir / f"{(targets or cfg.targets)[0]}.initial.hex").exists()`), so partial split sets are not repaired. `make_backend` maps `mock` → `MockBackend`, `pi` → `PiBackend(model=..., thinking=None, timeout_s=...)`, else `OpenAICompatBackend`.
- **Failure behavior:** `BackendError` if `backend.experimental and not cfg.backend.configured`; compiler absence raises `NativeBuildError` from `targets`.

### 4.3 `arms.py`
- **Purpose:** the experimental arms and their information boundaries.
- **Key types:** `RunContext` (config, ledger, backend, oracle, ids, splits, counters, saved sources, provenance, Arm-C spec/delta state), exceptions `BudgetExhausted`, `ModelCallError`, `_RoundAbort`, `PromptBudgetExceeded`, sentinel `_CAbort`.
- **Key functions:** `_model_call`, `save_prompt`, `_save_candidate_source`, `_evidence_from_counterexample`, `_verified_evidence_for_c`, `_record_c_compile_events`, `_parse_spec_delta`, `_apply_spec_delta`, `_guard_analyst_prompt`, `_b_refinement_exchange`, `_c_refinement_exchange`, `_parse_delta_strict`, `_validate_delta`, `_commit_delta`, `_terminal_candidate`, `_build_candidate`, `_record_counterexamples`, `_apply_claims`, `_disclose`, `run_arm`.
- **Constants:** `ARMS`, result statuses `ok/candidate_broken/budget_exhausted/error`, outcomes `SCORED/NO_CANDIDATE`, failure categories `model_call/budget_exhausted/infrastructure/prompt_budget`, `RESPONSE_STORE_LIMIT=65536`.
- **Inputs/outputs:** `RunContext` → `run_result.json` payload; prompts under `prompts/NNN_role.json` with bounded raw response and diagnostics; candidates under `candidates/round<N>_<tag>.c`; counterexamples under `counterexamples/`; ledger rows.
- **Failure behavior:** a failed/truncated model reply raises `ModelCallError`, is recorded in `model_failure`, and is never saved as a candidate; compile failure is recorded separately (`compile_events`) and never conflated with a model failure. `status=ok` is explicitly documented as execution-only.

### 4.4 `backend.py`
- **Purpose:** model invocation layer.
- **Types:** `ModelResponse` (text/ok/model/error/usage/finish_reason/response_model/content_chars/reasoning_field_chars), `BackendBase`, `MockBackend` (`experimental=False`), `OpenAICompatBackend` (`experimental=True`).
- **Functions:** `_extract_content` (string or list of text parts only; rejects other shapes), `RESERVED_PAYLOAD_KEYS = {model, messages, temperature, max_tokens, stream, seed}`, `_scrub` (API key replaced with `***`), `_headers`, `chat`.
- **Failure behavior:** `BackendError` for missing base_url/model or reserved `extra_body` keys; retries only on 429 (`_RETRYABLE = {429}`) with exponent backoff; non-retryable errors fail fast; `requests.RequestException` becomes a normalized `ModelResponse(ok=False, ...)`.
- **Mock behavior:** returns a canned echo-C candidate and a canned analyst spec; usage genuinely unavailable; never evidence.

### 4.5 `pi_backend.py`
- **Purpose:** invoke the locally installed `pi` CLI instead of HTTP.
- **Key symbol:** `PiBackend(BackendBase)` with `describe()`, `chat()`, `_split_messages`, `_failure`, `_error_text`; constants `_PI_BIN="pi"`, `_DEFAULT_THINKING="xhigh"`.
- **Inputs/outputs:** chat messages → `ModelResponse`; system messages via `--system-prompt`, user content as trailing positional; `--print --no-session --model ... --thinking ... --mode text`. `seed` accepted but not forwarded (Pi has no seed).
- **Failure behavior:** missing `pi` binary → `ok=False` with “pi CLI not found on PATH; install Pi or use the kilo backend” (stale backend name); timeout/OSError/non-zero exit/empty stdout → failure; never falls back.
- **Provenance limitation:** usage always unavailable (`usage_available=False`).

### 4.6 `candidate.py`
- **Purpose:** extract, compile, and execute candidate programs.
- **Key symbols:** `_FENCE_RE`, `extract_c_source` (last fenced block containing `#include`/`int main`), `Candidate` (`ok`, `binary`, `compile_stderr`, `compile_attempts`, `compiler_exit`, `broken`), `compile_candidate` (`gcc -O1 -std=c11`, absolute workdir, 30 s timeout, never raises on compile failure), `candidate_observe`, `cleanup_dir`.
- **Failure behavior:** returns `Candidate(ok=False)` with stderr or “compile timed out”/“compiler unavailable: ...”; execution of a broken candidate returns the documented exit-125 sentinel via `compile_failed_observation`.

### 4.7 `generator.py`
- **Purpose:** deterministic, byte-level-disjoint input splits.
- **Key symbols:** `_mk_pkt`, `_rl_literal`, `_rand_token`, `_draw_pktdec`, `_draw_binint`, `_draw_rld`, `_draw_cksum`, `_draw_kvparse`, `_fixed_pool`, `build_splits`, `save_splits`, `load_splits`, `verify_all_disjoint`; `SPLIT_ORDER` imported by `runner`.
- **Inputs/outputs:** `(target, n_initial, n_refinement, n_heldout, base_seed)` → `{split: [bytes]}`; `save_splits` writes `<target>.<split>.hex` + manifest JSON; `load_splits` treats empty lines as the empty input.
- **Failure behavior:** `build_splits` rejects unknown targets (`target not in _DRAWERS`); disjointness re-verified by `verify_all_disjoint`.

### 4.8 `observe.py`
- **Purpose:** bounded, byte-exact process observation.
- **Key symbols:** `Observation` (frozen; stdout/stderr/exit_code/timed_out/output_limit/duration_ms; `key`, `matches`, `differing_fields`), `compile_failed_observation`, `_preexec` (CPU, AS, FSIZE, CORE rlimits, `setsid`), `run_observed`, `BASE_ENV` (PATH, LANG/LC_ALL=C, HOME=/nonexistent).
- **Failure behavior:** spawn `OSError` → exit 127 with harness message; timeout → kill process group, exit 124, empty streams; over-cap output → truncate, exit 126.

### 4.9 `diff.py`
- **Purpose:** differential testing.
- **Key symbols:** `Counterexample` (oracle/candidate observables, differing fields, round, recurring, obs_id), `diff_test` (returns cexs, oracle execs, candidate execs; cache-aware), `select_new` (≤limit undisclosed; flags already-disclosed as `recurring`).
- **Failure behavior:** a broken candidate executes via the exit-125 sentinel, so every comparison path is uniform.

### 4.10 `ledger.py`
- **Purpose:** SQLite evidence ledger with enforced invariants.
- **Schema tables:** `runs`, `observations`, `claims`, `claim_revisions`, `counterexamples`, `model_calls`, `compile_events` (plus indexes).
- **Key types/methods:** `LedgerInvariantError`, `Claim`, `Ledger.{start_run,finish_run,add_observation,observation_ids,get_observation,upsert_claim,list_claims,claim_history,add_counterexample,disclose_counterexample,bump_recurrence,resolve_counterexample,counterexamples,delete_counterexample,record_model_call,add_compile_event,list_compile_events,claims_view,disclosed_counterexample_ids,counterexample_input_hex,set_counterexample_status,analyst_observation_view,stats}`.
- **Enforced behavior:** statuses restricted to `CLAIM_STATUSES`; Supported requires supporting ids and no contradicting ids; Refuted requires a contradicting id; unknown evidence ids rejected (per docstring); counterexample deletion always raises; every status change appends a revision.
- **Schema wart:** `finish_run` attempts `ALTER TABLE runs ADD COLUMN result_json TEXT` on every call, swallowing “already exists”.

### 4.11 `targets.py`
- **Purpose:** target registry, native build/strip, oracle wrapper.
- **Key symbols:** `TARGET_IDS`, `REPO_ROOT`, `TARGET_SRC_DIR`, `DEFAULT_BIN_DIR`, `find_compiler` (`cc`, `gcc`, `clang`), `NativeBuildError`, `build_targets` (`-O2`, optional `strip --strip-all`, sha256), `TargetOracle` (per-input cache, `exec_count`), `load_oracle`.
- **Failure behavior:** no compiler → `NativeBuildError`; missing source/binary → `NativeBuildError`; build never substitutes a mock.

### 4.12 `prompts.py`
- **Purpose:** versioned prompt construction with leakage rules.
- **Current version:** `PROMPT_VERSION = "recon-prompts-v6"`.
- **Key symbols:** `escaped_text`, `render_observation`, `render_counterexample`, `estimate_token_upper_bound` (byte length), `select_analyst_evidence` (bounded evidence selection), `verified_evidence_block`, `impl_initial_user`, `impl_patch_user`, `analyst_user`, `impl_spec_user`, `compile_repair_user`, `messages`; limits imported by `arms` (`ANALYST_SYSTEM`, `IMPL_SYSTEM`, `COMPILE_EVENT_MAX_DIAGNOSTIC`, `ANALYST_PROMPT_TOKEN_UPPER_BOUND`, `PROMPT_BUDGET_ESTIMATE`, `ANALYST_MAX_COMPILE_EVENTS`, `ANALYST_MAX_COUNTEREXAMPLES`).
- **Leakage contract (module docstring):** prompts only from constructed observations/disclosed cexs/spec; no reference source, filenames, paths, comments, tools, filesystem, or shell.

### 4.13 `evaluate.py`
- **Purpose:** the only stage that opens held-out inputs.
- **Key symbols:** `_ROUND_RE`, `_TAG_ORDER` (`initial`0, `spec`1, `patched`2, others 5), `collect_round_sources`, `compile_round_candidate`, `_compare`, `load/save_heldout_oracle_cache`, `evaluate_run`, `evaluate_experiment`.
- **Inputs/outputs:** run dir + held-out bytes → `eval.json` (`result` SCORED/NO_CANDIDATE, `scoring`, `terminal_candidate`, `initial`, `final`, per-round rows, exec counters); experiment → `eval_summary.json` + `_pipeline_defects`.
- **Failure behavior:** missing run directory or missing cell is recorded as a pipeline defect (never a 0.0); no candidate → predefined zero; uncompilable terminal candidate → `measured_zero_uncompilable`.
- **Minor dead import:** `extract_c_source` imported with `# noqa: F401` but unused.

### 4.14 `report.py`
- **Purpose:** aggregate results and apply pre-registered decision rules.
- **Key symbols:** `collect_data`, `aggregate`, `decide`, `build_report`, `render_markdown`, `DECISION_RULES_TEXT`, `PREREG_PATH`, `TOKEN_DRIFT`, `frozen_token_budget`; imports `PROMPT_VERSION` from `prompts`.
- **Behavior:** ITT macros are primary; complete-case reported secondarily; decision ∈ GO / PARTIAL GO / NO-GO / INCONCLUSIVE / NON-EXPERIMENTAL.
- **Failure behavior:** `cmd_report` always returns 0, so reporting never blocks on defects (defects surface via `verify`/`eval`).

### 4.15 `verify.py`
- **Purpose:** read-only artifact verification.
- **Key symbols:** `OK_STATUSES`, `TERMINAL_STATUSES`, `OUTCOMES`, `FAILURE_CATEGORIES`, `SCORINGS`, `PREREG_PATH`, `expected_cells`, `cell_id`, `frozen_token_budget`, `verify_artifacts`, `render_verification`; checks candidate metadata, eval schema, token budget vs preregistration, experiment/run provenance.
- **Failure behavior:** returns `{ok, errors, warnings, ...}`; CLI exits 1 when `ok` false. Missing/malformed artifacts are errors, not zeros.

### 4.16 `preflight.py`
- **Purpose:** read-only launch-readiness check (no model call, no write).
- **Key symbols:** `TRUNCATION_EVIDENCE_NEEDED`, `preflight`, `render_preflight`.
- **Checks:** expected matrix, backend presence (secret as `set`/`unset`), `max_tokens`, split sizes on disk, output-dir uniqueness (refuses non-empty run root), `RECON_MAX_TOKENS` vs committed value, committed value vs `docs/PREREGISTERED_PROTOCOL.json`, provenance presence, required stages, artifact expectations.
- **Failure behavior:** errors → `ok=False` → CLI exit 1.

### 4.17 `provenance.py`
- **Purpose:** bind a run to code/compiler/runtime state without network or environment leakage.
- **Key symbols:** `FINGERPRINT_ROOTS=("src","config")`, `FINGERPRINT_SUFFIXES=(".py",".json")`, `TREE_ALGORITHM="sha256-tree-v1"`, `source_fingerprint`, `git_state`, `compiler_identity`, `runtime_identity`, `target_binaries`, `preregistration`, `collect`, `run_block`; `REQUIRED_EXPERIMENT_KEYS`, `REQUIRED_FINGERPRINT_KEYS`.
- **Failure behavior:** missing facts recorded as unavailable, never fabricated (`git.available=False`, `commit=None`).

---

## 5. Config and pre-registered protocol

### 5.1 `config/pilot.json` (primary)
`experiment_id=pilot-v1`; targets `pktdec,binint,rld,cksum,kvparse`; 20 initial / 100 refinement / 200 held-out; 2 repetitions; arms A,B,C; `generator_seed=20261015`; `model_seed=777`; budgets 3 rounds / 3 cexs / 12 calls / 1 repair / 900 s / 4000 oracle / 4000 candidate; process 2 s, 512 MB, 1,048,576-byte cap; backend `openai_compat`, temperature 0.0, `max_tokens=16384`, timeout 180 s, 4 HTTP attempts, `extra_body={"reasoning_effort":"none"}`. No `base_url`/`model` in the file: endpoint comes from env (`config.py` docstring; `load_config`).

### 5.2 `docs/PREREGISTERED_PROTOCOL.json`
`protocol_version=recon-prereg-v1`, `document=docs/EXPERIMENT_DESIGN.md`, `applies_to_experiment_id=pilot-v1`, `config_file=config/pilot.json`, `max_tokens=16384` (scope: every call, every arm, every role), frozen-change policy, and `diagnostic_only_configs` naming `config/pilot-slice.json` (`pilot-slice-v1`, 1 target × 3 arms × 1 rep, `max_tokens=8192` deliberately unsynchronized).

### 5.3 `docs/EXPERIMENT_DESIGN.md`
- Research question and five-target black-box scope.
- Observation triple `(stdout, stderr, exit_code)` compared byte-exactly; sentinels 124/126/125 (§2).
- Input protocol 20/100/200, deterministic generator seed 20261015, byte-level disjointness, leakage rules (§3).
- Arm definitions and budget accounting (§4); stopping/feedback implemented order (§4.1); realized-resource asymmetry and C−B interpretation (§4.2); diagnostic-only config (§4.3).
- Ledger invariants and canonical id form `<run_id>#obsNNNN` / `<run_id>#cexNNN` (§5).
- Primary estimand: ITT over the fixed 5 targets × 2 reps, terminal artifact, finite-scope conclusion (§6).
- Decision rules (§7): INCONCLUSIVE on pipeline defect or per-rep std >15 pp; GO if C−A ≥10 pp, C−B ≥5 pp and C beats A on a strict majority of targets; PARTIAL GO if B−A ≥10 pp and C−B <5 pp; NO-GO if B−A <5 pp and C−A <5 pp; otherwise INCONCLUSIVE. No inferential statistics (§7.1).
- Terminal candidate/state and failure-class definitions (§9); prior diagnostic run declared non-evidential (§10).

### 5.4 Environment contract (verified)
`RECON_BASE_URL`, `RECON_MODEL`, `RECON_API_KEY`, `RECON_API_KEY_FILE`, `RECON_EXTRA_HEADERS`, `RECON_EXTRA_BODY`, `RECON_MAX_TOKENS` (`config.py` docstring and `_apply_env`). Reserved keys that `extra_body` may not override: `model, messages, temperature, max_tokens, stream, seed` (`backend.py: RESERVED_PAYLOAD_KEYS`).

### 5.5 Other configs present
`config/smoke.json` (mock, 2 targets, 5/12/20, 1 rep, budgets 2/2/8/300 s/2000), `config/pilot-slice.json` (diagnostic, 8192), `config/pilot-bc-pi.json` (Pi, arms B,C, model `opencode-free/space-bunny-free`, `thinking: xhigh`), plus `pilot-bc-v5.json`, `pilot-bc-v6.json`, `pilot-bc-kilo-minimax.json`, `pilot-armc-fix.json`, `pilot-armc-fix3.json` (historical variants; not inspected in detail).

---

## 6. Test inventory

18 test modules + `conftest.py` under `tests/` (baseline: 327 collected, all passed; smoke passed — supplied, not re-run):

| File | Coverage focus (from filename/structure) |
|---|---|
| `conftest.py` | shared fixtures |
| `test_targets.py` | target registry/build/oracle behavior |
| `test_generator.py` | deterministic generation, split disjointness |
| `test_ledger.py` | ledger invariants (statuses, evidence traceability, append-only) |
| `test_diff_and_extract.py` | byte-exact diffing, C extraction |
| `test_candidate_paths.py` | candidate compile/execute path handling |
| `test_backend_failures.py` | HTTP backend failure normalization/retries |
| `test_pi_backend.py` | Pi adapter, mocked (17 tests per `docs/PI_BACKEND.md`) |
| `test_failure_policy.py` | terminal states, model-call vs compile failures, truncation policy |
| `test_report_transparency.py` | report aggregation/decision transparency |
| `test_verify_and_preflight.py` | artifact verification + preflight checks |
| `test_token_budget_sync.py` | committed vs env vs preregistered `max_tokens` |
| `test_provenance.py` | source fingerprint, git/compiler/target identity |
| `test_smoke_pipeline.py` | end-to-end mock smoke path |
| `test_armc_repairs.py` | Arm C compile-repair events |
| `test_armc_stabilization.py` | Arm C spec/delta stabilization |
| `test_delta_protocol_v5.py` | strict delta schema/validation |
| `test_evidence_provenance_v6.py` | v6 evidence ids/provenance |
| `test_prompt_evidence_ids.py` | prompt evidence id form/leakage |

`tests/__pycache__` also contains compiled artifacts for 49+ names (older runs), which should not be published.

---

## 7. Dead / duplicated / unfinished / inconsistent items

| # | Item | Evidence | Severity |
|---|---|---|---|
| 1 | **Duplicate, stale `PROMPT_VERSION`** in `__init__.py` (`recon-prompts-v2`) while the real contract lives in `prompts.py` (`recon-prompts-v6`). `__init__` comment claims it is “recorded with every run and stored in the ledger”, but `arms.py` and `report.py` import it from `prompts`, so the v2 value is never recorded. | `src/reconx/__init__.py:10`; `src/reconx/prompts.py:22`; `src/reconx/arms.py:59`; `src/reconx/report.py:43` | Medium (misleading, dead constant) |
| 2 | **Pi `backend.thinking` is silently ignored.** `docs/PI_BACKEND.md` documents `backend.thinking` (default `xhigh`), and `config/pilot-bc-pi.json` sets `"thinking": "xhigh"`, but `BackendConfig` has no `thinking` field and `load_config` filters unknown backend keys without error. `runner.make_backend` always passes `thinking=None`, relying on `PiBackend`'s default. Any other configured value is discarded. | `src/reconx/config.py:BackendConfig`; `src/reconx/config.py:load_config` (`bk = {...}` filter); `src/reconx/runner.py:make_backend`; `config/pilot-bc-pi.json`; `docs/PI_BACKEND.md` | Medium |
| 3 | **“Kilo backend” references remain though no Kilo backend exists.** Pi failure text tells users to “use the kilo backend”; `docs/PI_BACKEND.md` calls Kilo the “existing, default” backend, but `backend.py` only implements `OpenAICompatBackend`/`MockBackend`, and the default `kind` is `openai_compat`. | `src/reconx/pi_backend.py:_failure`; `docs/PI_BACKEND.md`; `src/reconx/backend.py` | Low–Medium |
| 4 | **Pi model id drift.** `docs/PI_BACKEND.md` lists real catalog entries (`opencode/space-bunny-free`, `opencode-acp/opencode/space-bunny-free`, `openrouter/stealth/space-bunny-alpha`) and states Space Bunny cannot be reached, while `config/pilot-bc-pi.json` uses `opencode-free/space-bunny-free` (not among the documented entries). | `config/pilot-bc-pi.json`; `docs/PI_BACKEND.md` | Medium (config would fail at call time) |
| 5 | **“All four stages” docstring vs five listed stages.** | `src/reconx/__main__.py` module docstring | Low |
| 6 | **`cmd_smoke` accepts `--config` but ignores it.** | `src/reconx/__main__.py:cmd_smoke` (`cfg = smoke_config()`) | Low |
| 7 | **Unused import** `extract_c_source` in evaluator (explicitly `# noqa: F401`). | `src/reconx/evaluate.py` import block | Low |
| 8 | **Schema evolution hack** in `Ledger.finish_run` (`ALTER TABLE ... ADD COLUMN`, exception swallowed). | `src/reconx/ledger.py:finish_run` | Low |
| 9 | **Split regeneration only checks the first target's initial split**, so a partially populated splits directory is not repaired. | `src/reconx/runner.py:run_experiment` | Low–Medium |
| 10 | **Silent malformed `RECON_EXTRA_HEADERS`** while `RECON_EXTRA_BODY` fails loudly. Intentional per comment, but asymmetric and can hide operator error. | `src/reconx/config.py:_apply_env` | Low |
| 11 | **`docs/EXPERIMENT_DESIGN.md` cites `docs/DECISION_MEMOS_PENDING_APPROVAL.md`**; directory listing was truncated (“1 more”), so its presence was not confirmed. The filename also implies approval is still pending. | `docs/EXPERIMENT_DESIGN.md` §4.2/§7.1 | Medium for publication |
| 12 | **Root-level `md2pdf.py`** (37.4 KB) is unrelated to the package and is neither referenced by `pyproject.toml` nor by the CLI. | `md2pdf.py`; `pyproject.toml` | Low (packaging hygiene) |
| 13 | **Prompt/version drift risk:** prompt v6 code vs v5/v6 named tests and historical `pilot-bc-v5.json`/`pilot-bc-v6.json` configs coexist. | `tests/test_delta_protocol_v5.py`, `tests/test_evidence_provenance_v6.py`, `config/pilot-bc-v5.json`, `config/pilot-bc-v6.json` | Low |

No unimplemented stubs/TODOs were found in `src/reconx` in the inspected sections; all referenced entry points resolve to real code.

---

## 8. Files that should NOT be published

| Path | Reason |
|---|---|
| `.secrets/kilo.key`, `.secrets/kilo-oauth-access` | Live credentials/tokens. Gitignored, but present in the workspace; must never be committed, copied into docs, or included in a release archive. |
| `runs/**` | Generated experiment artifacts (ledgers, prompts, candidates, evals, prior diagnostic runs). Gitignored; non-source, potentially large, and some runs are explicitly declared non-evidential. |
| `build/**` | Compiled/stripped target binaries. Gitignored, machine-specific. |
| `__pycache__/**`, `*.pyc`, `.pytest_cache/**`, `src/reconx.egg-info/**` | Build/test caches and generated metadata. |
| `.ruff_cache/**` | Tool cache. **Not covered by `.gitignore`** → risk of accidental commit. |
| `ReconX-Vault/**` | Personal Obsidian vault (`.obsidian/`), development-plan PDF/TeX/MD. **Not covered by `.gitignore`** → highest accidental-publication risk. |
| `md2pdf.py` | Unrelated local utility; no packaging/CLI reference. |
| `docs/ReconX_Roles.{tex,pdf,aux,out,log,md}` + `docs/reconx_roles_assets/` | Derived internal role report and LaTeX build intermediates, not project documentation required by the experiment. |
| `docs/DIAGNOSTIC_V5_EVIDENCE_FAILURES.md`, `docs/BC_V6_PROTOCOL_FREEZE.json` | Internal diagnostic/freeze artifacts; review before publishing (may expose prior failures). |
| `tests/__pycache__/**` | Test bytecode cache. |

---

## 9. README / claims vs implementation

| README claim | Actual implementation | Evidence |
|---|---|---|
| “Run with any OpenAI-compatible endpoint … `RECON_BASE_URL` / `RECON_MODEL`” and “`run` **refuses** to start an experimental run without a configured endpoint; the mock backend is never silently substituted.” | `load_config` rewrites `kind="openai_compat"` → `"mock"` when `base_url` is empty (`_apply_env`). With no endpoint, `cmd_run` therefore sees `kind == "mock"`, constructs `MockBackend`, prints a warning, and proceeds. The refusal branch (`if cfg.backend.kind != "mock" and not cfg.backend.configured`) is effectively unreachable for the default OpenAI-compatible path; only a directly constructed unconfigured `BackendConfig` could trigger it. The claim is **false for the default config path**. | `src/reconx/config.py:_apply_env`; `src/reconx/__main__.py:cmd_run`; `src/reconx/runner.py:run_experiment` |
| “`--backend` … force backend”/Pi support | README never mentions the Pi backend or `--backend`; `docs/PI_BACKEND.md` does. README is behind the code. | `README.md`; `src/reconx/__main__.py`; `docs/PI_BACKEND.md` |
| Repository layout lists `config, observe, targets, generator, ledger, backend, prompts, candidate, diff, arms, runner, evaluate, report, verify, preflight, __main__` | Actual package also includes `pi_backend.py` and `provenance.py`; layout omits them. | `README.md` “Repository layout”; `src/reconx/` listing |
| “all five stages are required … preflight, run, eval, report, verify” | Correct in README; contradicts `__main__.py` docstring (“four stages”). | `README.md`; `src/reconx/__main__.py` |
| “`splits` … byte-level disjoint” and manifests | Implemented (`generator.save_splits`, `verify_all_disjoint`), but `run` only regenerates when the first target's initial file is missing. | `src/reconx/runner.py:run_experiment` |
| “Preflight … refuses a runs root that already contains a previous run” | Implemented via non-empty `exp_root` check in `preflight()`. | `src/reconx/preflight.py` |
| “verify … exits non-zero unless every expected target × arm × rep cell has `run_result.json` and `eval.json`” | Implemented (`expected_cells`, `verify_artifacts`). | `src/reconx/verify.py` |
| “Decision: GO if C beats A ≥10 pp and C beats B ≥5 pp (macro, paired)” | Implemented rules additionally require “C beats A on a strict majority of targets” (design §7.3), which README does not state. | `docs/EXPERIMENT_DESIGN.md` §7; `src/reconx/report.py:decide` |
| “Mock-backend runs are always reported NON-EXPERIMENTAL and never admissible” | Implemented (`MockBackend.experimental=False`, report decision, ledger `experimental` flag). | `src/reconx/backend.py`; `src/reconx/report.py` |
| Backend env list omits `RECON_EXTRA_HEADERS` | Implemented in `config._apply_env`, documented in `config.py`, not in README. | `src/reconx/config.py` |

---

## 10. Release blockers

| # | Blocker | Evidence / detail |
|---|---|---|
| 1 | **No LICENSE file.** | Root listing contains no `LICENSE`/`COPYING`; `pyproject.toml` declares no `license` field. Distribution is legally ambiguous. |
| 2 | **No Git remote; target GitHub repo does not exist.** | Assignment context: no remote configured; `gh` authenticated as `YMA0G0`; `YMA0G0/reconx` does not exist. Push/publish cannot proceed until a remote/repo is created. |
| 3 | **Uncommitted implementation changes + untracked files.** | Context: working tree has modified implementation files and untracked `pi_backend.py`, `preflight.py`, `verify.py`, `provenance.py`, tests, configs, docs. Branch `main` at `b60d32e` does not describe the delivered tree. Must be committed (and reviewed) before release. |
| 4 | **Placeholder Git user configuration.** | Context: git user config is a placeholder; commits would carry incorrect authorship. Must be fixed before the release commit/tag. |
| 5 | **`.secrets/` present locally.** | Contains `kilo.key` and `kilo-oauth-access`. Gitignored, but release packaging must exclude it; rotate keys if the archive ever included it. |
| 6 | **Local generated artifacts present.** | `runs/` and `build/` exist; both gitignored, but must be excluded from any archive and re-generated by the consumer. |
| 7 | **`.gitignore` gaps.** | `.ruff_cache/` and `ReconX-Vault/` are not ignored; a `git add -A` would commit them. |
| 8 | **Personal vault in repository root.** | `ReconX-Vault/` (Obsidian `.obsidian/`, development plan PDF/TeX/MD) is not project code; must be moved out or ignored. |
| 9 | **Documented Pi path is unusable as configured.** | `docs/PI_BACKEND.md` states Space Bunny cannot be reached (403/503/404) and `config/pilot-bc-pi.json` uses an undocumented model id. Releases must not imply a working Pi/Space Bunny experiment. |
| 10 | **Primary experiment has no completed run.** | `runs/` contains only diagnostic/mock/older runs; `docs/EXPERIMENT_DESIGN.md` §10 declares `pilot-real-20261016-020531` non-evidential and unevaluated. No confirmatory `pilot-v1` artifact set exists. README must not imply results. |
| 11 | **Stale README/doc claims** (§9) and stale duplicate `PROMPT_VERSION` (§7.1). | Fix before tagging a release; otherwise docs contradict the shipped code. |
| 12 | **Unverified/possibly pending approval memo** referenced by the design doc (`docs/DECISION_MEMOS_PENDING_APPROVAL.md`). | `docs/EXPERIMENT_DESIGN.md` §4.2/§7.1. Confirm the file exists and its approval status before publishing the design as frozen. |

Not a blocker (verified working, per supplied baseline): package builds, 5 targets build/strip, 327 tests pass, mock smoke completes with `NON-EXPERIMENTAL` decision.

---

## 11. Limits of this audit

- No test suite, build, or smoke run was executed (read-only mandate and supplied baseline).
- `docs/` listing was truncated by the directory reader; one additional file was not individually inspected, and `docs/DECISION_MEMOS_PENDING_APPROVAL.md` presence was not confirmed.
- `src/reconx/arms.py` (66.6 KB) and `verify.py`/`report.py` were inspected structurally (outlines, docstrings, key functions) rather than line-by-line; claims about them are grounded in the symbols cited, not in exhaustive reading of every branch.
- Historical configs (`pilot-bc-v5/v6`, `pilot-armc-fix*`, `pilot-bc-kilo-minimax`) were listed but not individually audited.
- No Git command was available through the exposed tool set; Git-state blockers rely on the assignment-supplied context rather than direct inspection.
