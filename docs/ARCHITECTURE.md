# ReconX Technical Architecture

**Scope.** This documents what is implemented in the current repository, not
aspirational capabilities. Primary sources are `README.md`,
`docs/EXPERIMENT_DESIGN.md`, `docs/INTERNAL_IMPLEMENTATION_AUDIT.md`, and the
package under `src/reconx/`. Symbols below name real classes/functions; file
paths are repository-relative.

---

## 1. What ReconX is

ReconX ("Counterexample-Guided Agentic Reconstruction") is a minimal,
reproducible **go/no-go experiment**. It asks whether iterative
counterexample feedback, especially **evidence-ledger-mediated
Analyst → Specification → Implementer** reconstruction (Arm C), improves
held-out behavioral agreement over one-shot and raw-counterexample baselines
(Arms A/B).

Implemented scope (`src/reconx/__init__.py`, `README.md`):

- **Black-box, oracle-guided reconstruction only.** The model roles never see
  reference source, target file names, target paths, shell, filesystem, tools,
  or held-out data (`src/reconx/prompts.py`, leakage contract; tests under
  `tests/`).
- **Five custom C targets**, compiled to stripped native binaries, each
  treated as a black box `B`. `src/reconx/targets.py::TARGET_IDS` =
  `("pktdec", "binint", "rld", "cksum", "kvparse")`. Reference sources live
  in `targets/*.c`; they are used to build oracle binaries, **never** shown to
  any model role. Targets are author-selected custom programs, not arbitrary
  closed-source binaries. Target behaviors per `README.md`: `pktdec` binary
  packet decoder; `binint` mixed-base integer parser; `rld` run-length
  decoder; `cksum` multi-checksum utility; `kvparse` config parser.
- **Three frozen baseline arms (`A`, `B`, `C`) plus exploratory Arm `D`**
  (`src/reconx/__init__.py::BASELINE_ARMS`, `ARM_D`, `ALL_ARMS`):
  - **A** — one-shot Implementer from 20 initial examples; no counterexample
    feedback (`src/reconx/arms.py::run_arm`, `ctx.arm == "A"`).
  - **B** — iterative Implementer; raw counterexamples + current source;
    no Analyst, no specification
    (`src/reconx/arms.py::_b_refinement_exchange`,
    `src/reconx/prompts.py::impl_patch_user`).
  - **C** — Analyst → Evidence Ledger → Specification → Implementer;
    Analyst mediates counterexamples into spec revisions + claims; Implementer
    receives the latest refined `ctx.effective_spec` every round (fixed in
    Phase 1) + current source + compiler error + bounded verified oracle
    evidence + `spec_state`, never raw ledger/transcripts/counterexamples
    (`src/reconx/arms.py::_c_refinement_exchange`,
    `src/reconx/prompts.py::impl_spec_user`, `_verified_evidence_for_c`).
  - **D (`armD` / `coordinated`, exploratory — opt-in outside frozen
    `config/pilot.json`)** — 5 deterministic CTAP agents (`agent_runtime.py`)
    publishing/adopting bounded actions in `action_pool.ActionPool`, neutral
    deterministic Planner arbitration (`planner.py`, zero `planner` LLM calls),
    sandboxed black-box Tool Agents (`tool_agents.py`), and fair multi-candidate
    tournaments (`tournament.py`), plus paired with/without-CTAP ablation
    (`ablation.py` / `python -m reconx ablate-ctap`).
- **Primary observable:** byte-exact equality of
  `(stdout, stderr, exit_code)`; the implemented `Observation.key()`
  (`src/reconx/observe.py`) also includes `timed_out` and `output_limit`
  flags, and `Observation.differing_fields()` / `diff_test`
  (`src/reconx/diff.py`) can report `timeout_flag` / `output_limit_flag`.
  Comparison is byte-exact; nothing is normalized
  (`src/reconx/diff.py` module docstring; `src/reconx/observe.py`).
- **Fixed budgets** per run (`src/reconx/config.py::Budgets`;
  `config/pilot.json`): `rounds_max=3`, `counterexamples_per_round=3`,
  `model_calls_max_per_run=12`, `compile_repair_attempts=1`,
  `wall_clock_max_s_per_run=900`, `oracle_exec_max_per_run=4000`,
  `candidate_exec_max_per_run=4000`. `ProcessLimits`
  (`src/reconx/config.py`): `timeout_s=2.0`, `mem_mb=512`,
  `out_cap_bytes=1_048_576`. Pilot splits
  (`src/reconx/config.py::ExperimentConfig`, `config/pilot.json`):
  20 initial / 100 refinement / 200 held-out per target; 5 targets;
  `repetitions=2`; arms A,B,C; `generator_seed=20261015`;
  `model_seed=777`. Backend pilot: `kind="openai_compat"`,
  `temperature=0.0`, `max_tokens=16384`, `timeout_s=180.0`,
  `max_http_attempts=4`, `extra_body={"reasoning_effort": "none"}`;
  endpoint (`base_url`, `model`, API key) comes from environment, not the
  committed file. Frozen `max_tokens=16384` for every call/role/arm is
  independently pinned in `docs/PREREGISTERED_PROTOCOL.json`
  (`protocol_version="recon-prereg-v1"`; `applies_to_experiment_id="pilot-v1"`;
  `PREREG_PATH` in `src/reconx/verify.py`; `frozen_token_budget()`).
- **No agent framework.** Orchestration is plain in-process Python. There is
  **no LangChain, LangGraph, CrewAI, AutoGen, or other agent runtime**; the
  only runtime dependency in `pyproject.toml` is `requests`. "Analyst" and
  "Implementer" are model roles implemented as prompts + validation +
  persistence, not separate autonomous processes; `Runner` is
  `src/reconx/runner.py::run_experiment` driving `src/reconx/arms.py::run_arm`
  cells. No autonomous planning agents. See `docs/AGENT_WORKFLOW.md`.

---

## 2. System architecture

```mermaid
flowchart TB
  subgraph CLI["CLI — src/reconx/__main__.py"]
    BUILD["cmd_build → targets.build_targets"]
    SPLITS["cmd_splits → generate_splits / verify_splits"]
    RUN["cmd_run → runner.run_experiment"]
    EVAL["cmd_eval → evaluate.evaluate_experiment"]
    REPORT["cmd_report → report.build_report"]
    VERIFY["cmd_verify → verify.verify_artifacts"]
    PRE["cmd_preflight → preflight.preflight"]
    SMOKE["cmd_smoke → mock smoke_config"]
  end

  CFG["config.load_config\nExperimentConfig / BackendConfig / Budgets / ProcessLimits\n+ env overrides"] --> RUN
  CFG --> EVAL
  CFG --> REPORT
  CFG --> VERIFY
  CFG --> PRE

  TGT["targets/*.c"] --> BUILD
  BUILD --> BINS["build/bin/<target>\nstripped native binaries"]
  BINS --> ORACLE["targets.TargetOracle\ntargets.load_oracle"]
  BINS --> PROV["provenance.target_binaries\nsha256"]

  SPLITSRC["generator.build_splits\n_draw_* per target\nfixed pools + seeded RNG"] --> SPLITS
  SPLITS --> SPLITFILES["runs/<exp>/splits/\n<target>.{initial,refinement,heldout}.hex\n<target>.manifest.json\nSPLITS_FROZEN.md"]
  SPLITFILES --> RUN

  RUN --> PROV["provenance.collect\nsource_fingerprint / git / compiler /\nruntime / targets / preregistration"]
  RUN --> LEDGER[("ledger.Ledger\nSQLite runs/<exp>/ledger.sqlite\nobservations / claims / claim_revisions /\ncounterexamples / model_calls / compile_events")]
  RUN --> BACKEND["backend.BackendBase\nMockBackend | OpenAICompatBackend\npi_backend.PiBackend"]
  RUN --> ARMS["arms.run_arm per cell\nRunContext; arms A/B/C"]
  ORACLE --> ARMS
  SPLITFILES --> ARMS
  BACKEND --> ARMS
  LEDGER --> ARMS

  ARMS --> PROMPTS["prompts.py\nPROMPT_VERSION=recon-prompts-v6\nANALYST_SYSTEM / IMPL_SYSTEM\nimpl_initial_user / impl_patch_user / impl_spec_user\nanalyst_user / compile_repair_user\nrender_observation / render_counterexample\nverified_evidence_block\nselect_analyst_evidence\n_delta protocol (recon-delta-v2)"]
  PROMPTS --> BACKEND

  ARMS --> CAND["candidate.extract_c_source\ncandidate.compile_candidate\nCandidate\nshared compile-repair _build_candidate"]
  CAND --> GCC["gcc -O1 -std=c11\n30 s compile timeout\ncandidates/round<N>_<tag>.c"]
  CAND --> CEX["diff.diff_test\ndiff.select_new\nCounterexample\noracle vs candidate over refinement pool"]
  ORACLE --> CEX
  CEX --> LEDGER
  CEX --> ARMS
  ARMS --> OBS["observe.run_observed\nObservation\nrlimits + timeout + output cap\n124 / 126 / 125 sentinels"]
  ORACLE --> OBS
  CAND --> OBS

  RUN --> CELLS["runs/<exp>/<target>/arm<X>_rep<k>/\nrun_result.json\nprompts/NNN_<role>.json\ncandidates/*.c\ncounterexamples/*.input + *.json"]
  RUN --> ECFG["runs/<exp>/experiment_config.json\nredacted config + provenance"]
  RUN --> ESUM["runs/<exp>/experiment_summary.json"]
  LEDGER --> CELLS

  EVAL --> HELDOUT["heldout split — opened ONLY here\ngenerator.load_splits(..., 'heldout')"]
  HELDOUT --> EVAL
  ORACLE --> EVAL
  CELLS --> EVAL
  EVAL --> EVALOUT["eval.json per cell\neval_summary.json\n(per-round + final + initial agreement)"]
  EVALOUT --> REPORT
  CELLS --> REPORT
  REPORT --> ROUT["report.json / report.md\nmacro ITT + paired + resource +\ntechnical-failure + pre-registered verdict"]
  CELLS --> VERIFY
  EVALOUT --> VERIFY
  EVALSUM["eval_summary.json"] --> VERIFY
  ROUT --> VERIFY
  ECFG --> VERIFY
  LEDGER -. read-only checks of artifacts,\nnot a substitute for verify .- VERIFY
  PRE -. read-only readiness .- RUN
```

(`render_observation`, `render_counterexample`, `verified_evidence_block` are
called inside `prompts.analyst_user`, `prompts.impl_initial_user`,
`prompts.impl_patch_user`, `prompts.impl_spec_user`; `render_observation` /
`render_counterexample` render lossless byte escaping. The diagram names
modules, not extra runtime services.)

---

## 3. Components

### 3.1 CLI — `src/reconx/__main__.py`

`main()` dispatches eight subcommands (all except `build` accept `--config`
and `--runs-root` via `_add_config_arg`; `cmd_run` also accepts `--targets`,
`--arms`, `--reps`, `--backend {mock,pi}`; `_runs_root_for`):

| Command | Handler | Behavior |
|---|---|---|
| `build` | `cmd_build` | `targets.build_targets(DEFAULT_BIN_DIR)`; prints path + `stripped`. |
| `splits` | `cmd_splits` | `generate_splits`, then `verify_splits`; writes under `<runs-root>/<experiment_id>/splits`; exit 1 if any target not disjoint. |
| `run` | `cmd_run` | Applies CLI overrides; refuses (exit 2) when `cfg.backend.kind != "mock" and not cfg.backend.configured`; constructs `MockBackend` when `args.backend=="mock"` or kind `mock`; `args.backend=="pi"` sets kind `pi`; calls `run_experiment`; prints next eval/report/verify commands. **Caveat:** `config._apply_env` rewrites unconfigured `openai_compat` → `mock`, so the documented refusal is not reached on the default no-endpoint path; see contradictions. |
| `eval` | `cmd_eval` | `evaluate_experiment`; prints per-cell agreement; exit 1 when `_pipeline_defects`. |
| `report` | `cmd_report` | `report.build_report`; prints verdict + rationale; always returns 0. |
| `verify` | `cmd_verify` | `verify.verify_artifacts`; `render_verification`; exit 1 unless `ok`. |
| `preflight` | `cmd_preflight` | `preflight.preflight`; `render_preflight`; exit 1 unless `ok`. |
| `smoke` | `cmd_smoke` | NON-EXPERIMENTAL `runner.smoke_config()` (mock; 2 targets; 1 rep; arms A/B/C/D; small splits/budgets); `run_experiment` + `evaluate_experiment` + `build_report`; exit 0 iff decision `NON-EXPERIMENTAL`. |
| `ablate-ctap` | `cmd_ablate_ctap` | Paired exploratory Arm D ablation (`ablation.run_ctap_ablation`) comparing `ctap_enabled=False` vs `ctap_enabled=True` under identical 5-agent budgets and shared splits; writes `ablation_report.json` + `ablation_report.md`; exit 0 iff `engineering_correctness.ok`. |

The `__main__` docstring says "all four stages are required" but lists five;
README and `preflight.required_stages` name **preflight → run → eval → report
→ verify**. Only `evaluate` opens held-out.

### 3.2 Configuration — `src/reconx/config.py`

- `ExperimentConfig`, `BackendConfig`, `Budgets`, `ProcessLimits`;
  `to_dict(redact=True)`.
- `BackendConfig.kind` ∈ `{"mock", "openai_compat", "pi"}` (checked by
  `_validate_backend`); default `openai_compat`. `BackendConfig.configured`
  returns true for `mock`/`pi`, else requires `base_url` + `model`.
  `describe()` is secret-free (`api_key` only `"set"`/`"unset"`; extra header
  **names** only; never values); `RESERVED_PAYLOAD_KEYS` (in
  `src/reconx/backend.py`) = `{model, messages, temperature, max_tokens,
  stream, seed}` cannot appear in `extra_body`.
- `load_config(path)` reads JSON; rejects unknown **top-level** keys;
  constructs `Budgets`/`ProcessLimits`; **silently drops unknown `backend`
  keys**; `_apply_env`; `_validate_backend`; checks `n_heldout > n_initial`;
  checks arms ∈ {A,B,C}. Unknown `backend.kind`, invalid `max_tokens`
  (1..1,000,000 int; `MAX_TOKENS_FLOOR/CEILING`), invalid `extra_body`,
  clashing reserved keys → `ValueError`. `max_tokens` may be overridden by
  `RECON_MAX_TOKENS`; `committed_max_tokens` records the config-file value
  **before** env override; committed/effective/frozen must agree for launch
  (`preflight`, `verify`; `docs/EXPERIMENT_DESIGN.md` §4).
- Environment (`_apply_env`, module docstring):
  - `RECON_BASE_URL` (trailing `/` stripped); `RECON_MODEL`;
    `RECON_API_KEY`; `RECON_API_KEY_FILE` (read text, strip);
    `RECON_EXTRA_HEADERS` (JSON object → `{str:str}`; **malformed silently
    ignored**); `RECON_EXTRA_BODY` (JSON object merged over config
    `extra_body`, env wins per key; `'{}'` does not discard file settings;
    malformed/non-object → `ValueError`; reserved keys rejected);
    `RECON_MAX_TOKENS` (positive integer; `ValueError` otherwise).
  - If kind `openai_compat` and no `RECON_BASE_URL`, kind → `mock`
    ("never configured -> only mock backend is available"). `pi` and `mock`
    are not rewritten. **No network call unless a base URL is configured.**
  - No credentials, API keys, or secrets are committed; `.secrets/` in this
    workspace is not read by ReconX config except explicitly passed
    `RECON_API_KEY_FILE`.

### 3.3 Binary targets — `src/reconx/targets.py`

- `REPO_ROOT`, `TARGET_SRC_DIR=REPO_ROOT/targets`,
  `DEFAULT_BIN_DIR=REPO_ROOT/build/bin`.
- `find_compiler()` → first of `cc`, `gcc`, `clang` on `PATH`;
  `NativeBuildError` when no compiler, missing source, or compile failure.
  **No mock substitution for the oracle.**
- `build_targets(bin_dir=None, strip_symbols=True)`:
  - per `TARGET_IDS`, `targets/<tid>.c` → `bin_dir/<tid>`;
  - compiler `-O2`; environment `observe.BASE_ENV`;
  - `strip --strip-all <out>` when `strip` is on `PATH`; `stripped` records
    whether strip succeeded;
  - returns `{tid: {"path", "stripped", "sha256"}}`; `sha256` of binary
    bytes; `provenance.target_binaries()` reuses this hash.
  - `runner.run_experiment(ensure_built=True)` calls
    `build_targets(DEFAULT_BIN_DIR)`.
- `TargetOracle(target_id, binary, limits)`. The **only source of oracle
  observations.** `observe(stdin_bytes, *, use_cache=True, timeout=None,
  mem_mb=None, out_cap=None) -> Observation`. Per-input `_cache`;
  `exec_count`; `use_cache=False` bypasses reads/writes (still counts);
  optional per-call `timeout_s`/`mem_mb`/`out_cap`. Execution via
  `observe.run_observed([binary], ..., env=BASE_ENV)`.
- `load_oracle(target_id, limits, bin_dir=None)` → `TargetOracle`; raises
  `NativeBuildError` if binary missing (`run python -m reconx build`).
- **Binary metadata (`inspect_binary`):** pure-stdlib `ELF` and `PE/COFF`
  header inspection extracting `format`, `arch`, `size_bytes`, `stripped`, and
  `sha256` (fail-closed on truncated/corrupt headers), recorded in
  `provenance.target_binaries()` and checked by `preflight` and `verify`. On
  Windows, `targets.build_targets` and `candidate.compile_candidate` link the
  cached `observe.ensure_win32_binmode_obj()` CRT shim (`_O_BINARY` on
  `stdin`/`stdout`) and resolve `.exe` suffixes transparently without touching
  `targets/*.c`.

### 3.4 Bounded observation — `src/reconx/observe.py`

`Observation` (frozen): `stdout: bytes`, `stderr: bytes`, `exit_code: int`,
`timed_out=False`, `output_limit=False`, `duration_ms=0`. `key()` returns
`(stdout, stderr, exit_code, timed_out, output_limit)`. `matches()`.
`differing_fields()` returns any of `stdout`, `stderr`, `exit`,
`timeout_flag`, `output_limit_flag`. `render_observation` renders the core
triple for model prompts (`exit`, byte-exact escaped/hex renderings), not
necessarily `timed_out`/`output_limit`; the `fields` list on a
counterexample records which observables differed.

`run_observed(cmd, stdin_bytes, *, timeout_s, mem_mb, out_cap_bytes, cwd=None,
env=None)`:

- spawns `subprocess.Popen`, pipes stdin, captures raw `stdout`/`stderr`;
- `_preexec`: `RLIMIT_CPU` (`int(timeout_s)+1`, +1 hard),
  `RLIMIT_AS` (`mem_mb` MiB; failure tolerated), `RLIMIT_FSIZE`
  (`2*out_cap`; failure tolerated), `RLIMIT_CORE=0`, `os.setsid()`;
- `communicate(..., timeout=timeout_s)`; on `TimeoutExpired`,
  `os.killpg(proc.pid, SIGKILL)` (`ProcessLookupError` tolerated); drain;
  return `Observation(b"", b"", exit_code=124, timed_out=True,
  duration_ms=...)`;
- `TIMEOUT_EXIT_CODE=124`; `OUTPUT_LIMIT_EXIT_CODE=126`;
  `COMPILE_FAILED_EXIT_CODE=125`. `src/reconx/__init__.py`. `124`, `126`,
  `125` are applied identically to oracle and candidates; `125` is never
  produced by any target; `124`/`126` are not produced by targets either,
  only by this harness (`docs/EXPERIMENT_DESIGN.md` §2).
- output cap **per stream**: `stdout`/`stderr` each truncated to
  `out_cap_bytes`; if either exceeded, return truncated streams with
  `exit_code=126`, `output_limit=True`. **Timeout takes precedence** (checked
  first): timed-out output is empty, exit `124`, `timed_out`, not
  `output_limit`, regardless of bytes read.
- spawn `OSError` → `Observation(b"", b"harness: spawn failed: ...",
  exit_code=127)`. `exit_code` otherwise `proc.returncode or 0`. No output
  normalization; `LANG=C`, `LC_ALL=C`.
- `compile_failed_observation(msg=b"")` → `stderr=msg`,
  `exit_code=125`. `candidate.candidate_observe` returns it for
  `Candidate.broken`. (`diff_test`, when called directly with a broken
  candidate, runs all inputs through `candidate_observe`, which returns the
  126/125-style observation per `candidate_observe`; in `run_arm`, `diff_test`
  is only called when `candidate is not None and not candidate.broken`.)
- `BASE_ENV`: `PATH`, `LANG=C`, `LC_ALL=C`, `HOME=/nonexistent`; no secrets
  or experiment configuration passed to target/candidate processes.

### 3.5 Deterministic input generation + splits — `src/reconx/generator.py`

- `SPLIT_ORDER = ("initial", "refinement", "heldout")`;
  `_SPLIT_OFFSET = {initial:11, refinement:2222, heldout:33333}`;
  `MAX_INPUT_BYTES=4096`.
- `build_splits(target, n_initial, n_refinement, n_heldout, base_seed)`.
  Unknown target → `KeyError`. Deterministic; pure. Requested counts
  (config validation requires `n_heldout > n_initial`; no requirement
  `n_heldout=200`, though pilot uses it).
  - `_fixed_pool(target, split)` split-specific fixed edge cases, injected
    first; cross-split collision in fixed pools → `ValueError`.
  - `_DRAWERS` per target: `_draw_pktdec`, `_draw_binint`, `_draw_rld`,
    `_draw_cksum`, `_draw_kvparse`. Format knowledge lives only in the
    harness, not in any model prompt.
  - `_draw_pktdec` constructs packets (`_mk_pkt`, magic `0xA5`, version/type,
    length, payload, checksum byte) plus malformed magic/version/type,
    oversize/truncated/corrupted, multi-packet, random cases.
  - `_draw_binint` mixed-base integer tokens (`_rand_token`: decimal, `0x`,
    `0X`, `0b`, `0o`-like `0<octal>`, hex-like; valid boundaries; invalid
    tokens; separators; leading/trailing whitespace; occasional NUL/high
    bytes; `MAX_INPUT_BYTES`).
  - `_draw_rld` literal + `*N;x` run escapes (`_rl_literal` escapes `*`,
    `\`); malformed runs; dangling escape; output boundary/over-limit; mixed.
  - `_draw_cksum` optional `!mode\n` header with `_CK_MODES` =
    `all,sum8,xor8,f16,crc16`, `!bogus`, malformed headers, `\r\n`, data
    (including NUL, `!`, mode-like) etc.
  - `_draw_kvparse` `[section]`, `key=value`, comments (`#`, `;`),
    whitespace around `=`, quoted values (`'...'`, `"..."`; escapes),
    duplicate keys/sections, malformed lines/sections, CRLF, key-before-
    section, bad keys, bad quoting, `\x00`, etc.
  - Each split's `random.Random` seed is
    `f"{base_seed}:{target}:{_SPLIT_OFFSET[split]}"`. Draws are rejected if
    over `MAX_INPUT_BYTES`, duplicated within/across splits, or overlapping;
    guard 200000. Explicit final pairwise disjointness checks; `build_splits`
    returns exactly `counts[split]`.
  - `base_seed` = `cfg.generator_seed`. **Byte-string disjointness** across
    initial / refinement / heldout per target. Split generation is per
    target. Note disjointness does not mean no output overlap; only inputs.
- `save_splits(out_dir, target, splits, base_seed, counts)`:
  `<target>.<split>.hex`, one lowercase hex input per line; **empty line =
    empty input** `b""`; manifest `<target>.manifest.json` with `target`,
  `generator_seed`, `counts`, per-split `file`, `n`, `sha256`
  (SHA-256 of newline-joined hex lines); returns manifest.
- `load_splits(out_dir, target, split)`. `verify_all_disjoint(out_dir,
  targets)`. `runner.generate_splits(cfg, out_dir, targets=None)` (also
  writes `SPLITS_FROZEN.md`). `runner.verify_splits`.
- `runner.run_experiment` generates splits **only if**
  `splits_dir / f"{(targets or cfg.targets)[0]}.initial.hex"` is absent; it
  does not verify/repair a partially populated splits directory. `splits`
  command always regenerates.
- **Split usage:** per target, per cell, `initial` (`n_initial=20`) and
  `refinement` (`n_refinement=100`) are loaded; `initial` is rendered to
  models in Arm A/B or passed to Analyst in Arm C; `refinement` is only
  **differential testing**, disclosing only `select_new`-capped mismatches;
  `heldout` (`n_heldout=200`) is loaded **only** by
  `evaluate.evaluate_experiment`, never by `run_arm`. Oracle + candidate
  executions in `run_arm` are against `initial` (oracle observation only)
  and `refinement`; held-out outputs are not read in run. (No separate
  "oracle-candidate validation split" beyond `refinement`; `SPLIT_ORDER`
  splits are exactly initial/refinement/heldout.)
- Model seeds are independent of input seeds: `RunContext.seed =
  cfg.model_seed + rep*1000`; per call `_model_call` uses `seed =
  ctx.seed + seq` where `seq = ctx.model_calls + 1` (already-incremented
  call number +... precisely `seq` computed before `ctx.model_calls`
  increments). Backend receives per-call `seed`; `OpenAICompatBackend`
  sends it when not `None`. `PiBackend` accepts and discards `seed`. Fixed
  seeds do not guarantee provider determinism (`docs/EXPERIMENT_DESIGN.md`
  §8).

### 3.6 LLM backend — `src/reconx/backend.py`, `src/reconx/pi_backend.py`

**Contract.** `BackendBase`: `model_id`, `experimental`, `describe()`,
`chat(messages, *, role=None, seed=None) -> ModelResponse`. `messages(system,
user)` (`src/reconx/prompts.py`) returns `[{"role":"system",...},
{"role":"user",...}]`. `role` is passed by `_model_call`
(`"implementer"`, `"analyst"`, `"implementer_repair"`); roles are
**Analyst**, **Implementer**, **Implementer-repair** per
`docs/PREREGISTERED_PROTOCOL.json`; `save_prompt` uses `role` for artifact
naming. Chat content must be `str`; `_extract_content` accepts a non-empty
string or a list of `{"type":"text","text":...}` parts (type may be omitted
with string `text`); anything else → explicit error; nothing is coerced.
No tools/filesystem/shell are exposed to the model.

**`ModelResponse`.** `text`, `ok`, `model`, `error=None`,
`usage_available=False`, `prompt_tokens`, `completion_tokens`,
`reasoning_tokens`, `http_attempts=0`, `latency_ms`, `finish_reason`,
`response_model`, `content_chars=0`, `reasoning_field_chars`.
`usage_dict()`, `diagnostics_dict()`. `arms._model_call` accumulates
`prompt_tokens`/`completion_tokens` only when `usage_available`; otherwise
`usage_unavailable += 1`; **usage is recorded only when the provider reports
it, never invented.** Saved prompt artifacts (`RunContext.save_prompt`) store
`response_usage`, `response_text` (bounded to `RESPONSE_STORE_LIMIT=65536`),
`response_text_chars`, `response_text_truncated`, `response_error`,
`response_finish_reason`, `response_model`, `response_diagnostics`
(`content_chars`, `reasoning_field_chars`), backend `describe()` (no
secrets), `messages`, `prompt_version`, `role`, `target`, `arm`, `rep`,
`seed`, `call_seed`, `round`, `model`, `phase`, `arm`, plus call-specific
extra fields. `Ledger.record_model_call` records run/role/round/prompt_path/
model/seed/usage/http_attempts/latency/status/error; `Ledger` `model_calls`
is per run.

**`MockBackend`.** `experimental=False`. Deterministic canned replies;
`model_id="mock-nonexperimental"`. `describe()` includes `kind="mock"`,
`max_tokens`, `experimental=False`, warning. Analyst calls receive
`_MOCK_ANALYST_REPLY` (a `## SPEC` + `claims` JSON; `Unknown` claim, no
evidence); other roles receive a canned echo-C fenced program
(`_MOCK_C_SOURCE`; reads stdin, writes it unchanged, returns 0; fence
emitted with a leading C fence). `ok=True`, `http_attempts=1`,
`finish_reason="stop"`, `usage_available=False`, no usage. `seed` accepted
but irrelevant. **Mock runs are NON-EXPERIMENTAL; never evidence; every
artifact carries `experimental=false`; report verdict `NON-EXPERIMENTAL`.**
`runner.make_backend` maps kind `mock` → `MockBackend(seed=...,
max_tokens=...)`. `cmd_run --backend mock` constructs `MockBackend()`
(directly, overriding kind; `max_tokens` then defaults to `MockBackend`
default `4096`, not `cfg.backend.max_tokens`, but mock `max_tokens` is
recorded for schema uniformity only) — the checked-in `MockBackend` path in
`cmd_run` constructs `MockBackend()`, while `runner.make_backend` would map
kind `mock` with `cfg.backend.max_tokens`; both are NON-EXPERIMENTAL.

**`OpenAICompatBackend`.** `experimental=True`. `base_url` (trailing `/`
stripped; required); `model` (required); `api_key` optional; `extra_headers`
optional; `timeout=180`; `retries=3` (`runner.make_backend` passes
`max(0, cfg.backend.max_http_attempts - 1)`; pilot `max_http_attempts=4` →
4 attempts total); `temperature=0.0`; `seed`; `max_tokens=4096`
(config/pilot passes 16384); `extra_body`. `BackendError` for missing
endpoint or reserved `extra_body` keys. `runner.make_backend` kind
`openai_compat` (default fall-through) constructs this with `base_url`,
`model`, `api_key or None`, `extra_headers`, `timeout`, `retries`,
`temperature`, `seed`, `max_tokens`, `extra_body`. 

`chat()` POSTs `{base_url}/chat/completions`, `Content-Type:
application/json`, optional `Authorization: Bearer <key>`, `extra_headers`.
Payload: `model`, `messages`, `temperature`, `max_tokens`, `stream=false`,
optional `seed`, then `payload.update(extra_body)`. `extra_body` cannot
override reserved keys (checked at config + backend); pilot adds
`reasoning_effort: "none"`. `RECON_EXTRA_BODY` merges. `RECON_MAX_TOKENS`
overrides `max_tokens` (committed value must still match preregistration at
launch). Provider-specific knobs are passed through; nothing is silently
dropped except rejected keys.

**Retries.** `_RETRYABLE={429}`; `retryable = status in _RETRYABLE or
status >= 500`. On `requests.RequestException`, on 429, on any 5xx, or on
retryable status when `attempt < retries`, sleep `min(2**attempt, 8)` and
retry; `attempts` counts HTTP attempts. Non-retryable (e.g. auth/config
4xx) fail fast; non-429/5xx errors break. Transport-level retries consume
**no** model call; `_model_call` is called once. `max_http_attempts` total
attempts. **Model-call / generation failures are not retried**;
`finish_reason="length"`, empty content, provider error on HTTP 200,
malformed content, truncation → `ok=False`, `ModelCallError`, call consumed,
no partial output. No re-seed, no retry, no refund
(`docs/EXPERIMENT_DESIGN.md` §4, §9).

**Response parsing (`_parse`).** Usage read before early returns when a dict
`usage` exists; `prompt_tokens`, `completion_tokens` ints;
`completion_tokens_details.reasoning_tokens`; `response_model`; `finish`
from `choices[0].finish_reason`; `msg.content`. Reasoning channels
(`reasoning`, `reasoning_content`) are counted in `reasoning_field_chars`
(only) and **never substituted** for answer content; content itself is only
taken from `message.content`. `content_chars`. Failure cases: no choices
(with provider error extraction); `content_error`; `finish_reason=="length"`
→ `ok=False`, `error="incomplete generation: finish_reason='length'
(content_chars=..., reasoning_field_chars=..., completion_tokens=...)"`,
**partial content discarded** (`text=""`); empty/missing content. `_scrub`
replaces API key with `***`; `_provider_error` returns bounded scrubbed
provider error; error output in `save_prompt` is stored but secrets are not.
`ModelResponse.text` on `ok=False` is `""` in backend error paths.

**`PiBackend`.** `experimental=True`. Strictly a model-invocation adapter;
ReconX keeps orchestration. Requires `model`; `thinking or
_DEFAULT_THINKING="xhigh"`; `timeout_s`; `pi_bin=shutil.which("pi")`.
`runner.make_backend` kind `pi` constructs `PiBackend(model=b.model,
thinking=None, timeout_s=b.timeout_s)`. Invocation (noninteractive, one
turn per call; `_split_messages`: system → `--system-prompt`, user contents
→ trailing positional; roles not otherwise forwarded; `del role, seed`):

```
pi --print --no-session --model <model> --thinking <level>
   [--system-prompt <system>] --mode text -- <user>
```

`subprocess.run(capture_output=True, text=True, timeout=..., check=False)`.
Return `ok=True`, `text=stdout`, `finish_reason="stop"`,
`http_attempts=1`, `usage_available=False`, `content_chars=len(stdout)` iff
returncode==0 and `stdout.strip()`. Failure: `pi` not found; timeout
(`subprocess.TimeoutExpired`, stderr trimmed `_STDERR_TRIM=500`); `OSError`;
non-zero exit (`_error_text`, `_trim`, stderr/stdout, trimmed 500); empty
stdout. **No fallback** to any other backend/model; no retries; no injected
reasoning; `seed` not forwarded; **`max_tokens` is not passed**; no
`finish_reason="length"` truncation check; `usage_available=False`;
`response_model` unset. `describe()` has `kind="pi"`, `pi_bin`, `model`,
`thinking`, `timeout_s`, `experimental`; **no `max_tokens`**. **Caveat:**
`verify._check_token_budget` requires `run_result.backend.max_tokens`, which
`PiBackend.describe()` does not provide; a Pi run would fail token-budget
verification against the frozen preregistration. Stale error text says
"install Pi or use the kilo backend"; stale `docs/PI_BACKEND.md` says
`kind="kilo"`, `backend.thinking`, and Kilo default, but code's valid kinds
are `mock`/`openai_compat`/`pi`. `docs/PI_BACKEND.md` records that the
intended Space Bunny models were not reachable in this environment; no live
Pi experiment is implied. `cmd_run --backend pi` help mentions "Pi
CLI/Space Bunny"; `docs/PI_BACKEND.md` names a possible
`config/pilot-bc-pi.json` + `--arms B,C` invocation but that config's model
id (`opencode-free/space-bunny-free`) was not among reachable models per
that document. (Pi backend `thinking` cannot be set through `BackendConfig`;
unknown `backend.thinking` in JSON would be silently dropped.)

### 3.7 Prompts — `src/reconx/prompts.py`

`PROMPT_VERSION="recon-prompts-v6"`. **Note:** `src/reconx/__init__.py`
also defines `PROMPT_VERSION="recon-prompts-v2"`, but `arms.py` /
`report.py` import `PROMPT_VERSION` from `prompts`, `Ledger.start_run`
receives `prompts.PROMPT_VERSION`, run `prompt_version`, and `save_prompt`
uses it; the `__init__` constant is dead/stale. (The `__init__` comment
saying it is recorded in the ledger is inaccurate.)

**System prompts.** `IMPL_SYSTEM` (Implementer): one complete **C11**
program; reads entire raw stdin to EOF; stdout/stderr; exit status; match;
deterministic; no files/network/cwd/environment; compile `gcc -O1 -std=c11
-o prog prog.c`; no extra libraries. Observation encoding: `*_hex`
lowercase hexadecimal lossless; `*_text` printable ASCII as itself, `\` as
`\\`, other bytes `\xNN`. `escaped_text`. Strict response: **exactly one
fenced C block** containing complete program incl. `#include`, `int
main`; short summary outside allowed; no tools. `ANALYST_SYSTEM` (Analyst):
reads ledger (oracle observations + counterexamples); writes/maintains
**behavioral specification** for Implementer who cannot see raw evidence;
precision (formats, field order, validation order, exact messages, exits,
bounds); claims statuses **Unknown/Supported/Refuted only**; Supported =
cited finite evidence within scope, ≥1 traceable id, no contradicting;
Refuted = concrete contradictory id; untraceable stays Unknown; **Proved
forbidden**; no claim finite tests prove universal/formal equivalence;
mark observed/inferred/contradicted/unknown; canonical evidence ids
`<run_id>#obsNNNN`, `<run_id>#cexNNN`, `<run_id>#cexNNN#oracle`; `<run_id>`
placeholder, actual run id, never literal `run`, no invented ids, no
`obs_id:`/`oracle_obs_id:`/`cex_id:` label prefixes; revise not delete;
rejected Supported → Refuted or scoped; no tools. 

**Leakage rules.** Prompts are built only from constructed observations,
disclosed counterexamples, current spec; no held-out; no reference source /
names / paths / comments; no tools. 

**Initial user prompts.** `impl_initial_user(observations)`: **shared
byte-identical rendering for Arms A/B**; 20 (`n_initial`) records; each:
`render_observation(input, stdout, stderr, exit, label="example N")`;
`CONTRACT_SUMMARY`; produce one C block. (`label` in `render_observation`
is a rendered `###` heading.) `render_observation` fields: `input_hex`,
`input_text`, `stdout_hex`, `stdout_text`, `stderr_text`, `exit`; `stderr`
is lossless `\xNN`/escape rendering, **no `stderr_hex` in this renderer**;
`render_counterexample` `stdout_hex` + `stdout_text`, `stderr_text`,
oracle/candidate `exit`, `differing_fields`; it emits `COUNTEREXAMPLE`
(not `### COUNTEREXAMPLE`). 

**Arm B refinement `impl_patch_user`.** Current source; optional up to
`k=3` rendered counterexamples; optional `compile_error` truncated `[:4000]`.
`render_counterexample` sections `### expected (original program)` vs
`### observed (your current implementation)`. Counterexample in-memory
`Counterexample.as_prompt_dict()` includes `input`, `oracle_stdout`,
`oracle_stderr`, `oracle_exit`, `cand_stdout`, `cand_stderr`, `cand_exit`,
`fields`, `cex_id`, optional `obs_id`. `impl_patch_user` intends
`.replace("### COUNTEREXAMPLE", "### counterexample N")` but
`render_counterexample` returns `COUNTEREXAMPLE`, so the replacement is a
no-op in current code; counterexamples are appended in order without an
applied `### counterexample N` header. Reply one complete C block.

**Arm C implementer `impl_spec_user`.** Inputs `spec`, `source` (current
candidate or `None`), `compile_error`, `verified_evidence`, `spec_state`.
Rendered: `CONTRACT_SUMMARY`; `BEHAVIORAL SPECIFICATION` + `spec`; optional
`verified_evidence_block`; optional `SPECIFICATION STATE`; current source;
optional compile error `[:4000]`; one C block. **`spec_state`** carries
`_apply_delta_response` returned state / round-0 `_apply_spec_update` state;
note contract says if unchanged, only new verified evidence. **`_verified
evidence` handoff `_verified_evidence_for_c`.** Order: (1) disclosed
counterexamples **reverse disclosure order (newest first)**; (2) initial
oracle observations ascending. `_evidence_from_counterexample`:
`kind="counterexample"`, `evidence_id`, `verified=true`, `round`, `input`,
`expected_stdout`, `expected_stderr`, `expected_exit`, `actual_stdout`,
`actual_stderr`, `actual_exit`, `fields`. `_evidence_from_observation`:
`kind="observation"`, `evidence_id`, `verified`, `round=0`, `input`,
`expected_stdout`, `expected_stderr`, `expected_exit`. **Only
oracle-produced records; Analyst claims excluded.** `verified_evidence_block`
bounds `EVIDENCE_MAX_ITEMS=6`, `EVIDENCE_MAX_ITEM_CHARS=3000` per rendered
item, `EVIDENCE_MAX_TOTAL_CHARS=12000`; **whole items omitted, bytes never
truncated mid-example**; rendered hex lossless. `_render_evidence_item`
prints `input_hex`, `expected_stdout_hex`, `expected_stderr_hex`,
`expected_exit`, + `actual_candidate_stdout_hex`,
`actual_candidate_stderr_hex`, `actual_candidate_exit`,
`differing_fields`, kind/id/verified/round. 

**Analyst `analyst_user`.** Inputs `observations`, `counterexamples`,
`claims_view`, `is_initial`, `compile_events`, `spec_state`,
`current_spec`, `spec_version`, `spec_sha256`, `selected`, `omitted`,
`citable_ids`. `_guard_analyst_prompt` pre-bounds. Renders compilation
failure events separately ("NOT behavioral evidence; NOT citable in
evidence_ids"; fields event_type/round/candidate_id/spec_version/spec_sha256/
compiler_exit/repair_attempt/previous_valid_candidate_available/
compiler_diagnostics bounded `COMPILE_EVENT_MAX_DIAGNOSTIC=2000`; emitted
diagnostic field `diagnostic_chars`; `diagnostic_chars` reflects truncated
diagnostic length); current spec + version + sha + `<<<SPEC_BEGIN>>>` /
`<<<SPEC_END>>>` (never dropped); `CITABLE EVIDENCE IDS` authoritative;
oracle observations `obs_id`; counterexamples `cex_id` + rendered
oracle/candidate + `oracle_ref` cross-reference "NOT citable"; claims
`claim_id`, status, scope, support/contradict, text; omitted count; claims
list. 

**Round-0 Analyst output.** `## SPEC` complete specification; then a
fenced `json` claims block. Claim fields: `text`, `scope`, `status`,
`supporting_evidence`, `contradicting_evidence`, `notes`; `status` is
`Unknown|Supported|Refuted`. `_parse_analyst_reply` extracts last `json`
block, `claims`; finds `## SPEC`; spec runs until `json`; without `## SPEC`,
falls back to pre-json/full text with warning; malformed claims JSON →
warning + empty claims; `spec_parse_failed` if no spec; never raises here;
invalid claims later rejected by `_apply_claims`.

**Refinement Analyst output (strict v6).** `DELTA_SCHEMA_VERSION =
"recon-delta-v2"`. `DELTA_TOP_LEVEL_KEYS` exactly `schema_version`,
`spec_delta`, `no_change`, `justification`, `evidence_ids`. `DELTA_OPS =
("add","modify","retire")`. Reply must be **one raw JSON object and nothing
else**; no prose, no markdown fences, no `## SPEC`, no restating spec;
schema_version match; `spec_delta` list; `no_change` bool; `justification`
non-empty string; `evidence_ids` list of verbatim ids from this call's
CITABLE list; no extra keys; no heuristic salvage. Ops:
`{"op":"add","text":...}`; `{"op":"modify","match":<verbatim substring
occurring EXACTLY ONCE in current spec>,"replacement":...}`;
`{"op":"retire","match":<verbatim substring occurring exactly once>,"reason":
...}`. `add` appends `text.strip()` at end; `modify` replaces first (only)
match; `retire` removes it; `add` cannot have empty text; `modify`
replacement cannot be empty; `retire` reason non-empty. `no_change=true`
with non-empty `spec_delta` invalid; `no_change=true` + empty `spec_delta`
valid; `evidence_ids` required whenever any op is present; empty
`evidence_ids` allowed only for pure no-change; if `no_change=true`, ids
may still cite one citable id. `no_change=true` + ops invalid; empty ops +
`no_change=false` invalid. **No-change output shape** per contract. Claims
array, if present anyway, is read by `_claims_from_strict_json` and passed
to `_apply_claims`, but `ANALYST_SYSTEM` v6 contract itself requires
exactly five keys; unparseable replies yield no claims. `_validate_delta`
returns `(ops, no_change, justification, state, error)`; `_commit_delta`
atomically applies all validated ops in listed order; **all-or-nothing
validation before any mutation**. Failure states `invalid_json`,
`schema_validation_failed`, `anchor_validation_failed`,
`evidence_validation_failed`, `output_truncated`; plus `valid_no_change`,
`valid_delta_applied`. `_apply_delta_response` returns those;
`_c_refinement_exchange` separately appends `analyst_truncated` on
`ModelCallError`; `PromptBudgetExceeded` ends with `prompt_budget` abort;
`DELTA_STATES` enumerates a broader vocabulary
(`prompt_budget_exceeded`, `analyst_call_failed`, `spec_written`, ...).
**On any invalid/no-change/failed reply, `ctx.effective_spec` remains the
last valid specification; invalid claims are rejected; `model_call`
truncation/failure `_model_call` raises; `_c_refinement_exchange` converts
it to `analyst_truncated` + abort.** Spec on invalid delta not changed;
`spec_version`/`spec_sha256` not advanced. `_record_spec_state`,
`_apply_spec_delta`, `_parse_spec_delta`, `_apply_spec_update`'s sibling
machinery `_apply_spec_delta` are implemented helpers; **`_apply_spec_
delta` + `_parse_spec_delta` are not called by `run_arm`**; current
refinement uses `_apply_delta_response`. `_apply_spec_update` **is** used
for round-0 spec. `_apply_spec_update` states `spec_updated`,
`spec_unchanged`, `spec_parse_failed`. 

**Compile repair `compile_repair_user`.** Identical in every arm: original
`first_user_msg` + `ADDITIONAL FEEDBACK — your source failed to compile`
+ compiler stderr `[:4000]`; "only compiler output is added, no oracle
info"; one complete C block. 

**Prompt budget.** `_guard_analyst_prompt`. `select_analyst_evidence`
keeps per-prompt bounded view; full ledger untouched. Bounds
`ANALYST_MAX_COMPILE_EVENTS=3`, `ANALYST_MAX_COUNTEREXAMPLES=3`,
`ANALYST_MAX_OBSERVATIONS=4`, `ANALYST_MAX_CLAIMS=8`,
`ANALYST_ITEM_MAX_CHARS=2500`, `ANALYST_PROMPT_TOKEN_UPPER_BOUND=24000`.
`omitted` entries `{id,kind,reason}` with reasons
`older_than_bounded_window`, `beyond_observation_window`,
`beyond_claim_window`, `prompt_budget_guard`. `select_analyst_evidence`
orders newest-first for compile events/counterexamples; first-N initial
observations; first-N claims; per item whole-item handling downstream.
`_guard_analyst_prompt` **deterministically reduces** (up to 12 steps):
pop oldest/first item from first non-empty `compile_events`,
`counterexamples`, `observations`, `claims`, record `prompt_budget_guard`;
spec + instructions + provenance ids + current spec + version/sha never
removed. `estimate_token_upper_bound` = UTF-8 byte length (safe upper
bound, **not** exact tokens; no offline tokenizer; `PROMPT_BUDGET_ESTIMATE =
"utf8-byte-upper-bound (no offline tokenizer available)"`). If still over
limit, raise `PromptBudgetExceeded`; no oversized prompt is submitted.
`prompt_budget_checks`, `omitted_evidence`. `PromptBudgetExceeded` distinct
from provider output truncation. **No formatting/linting implied.** 

### 3.8 Runner + arm orchestration — `src/reconx/runner.py`, `src/reconx/arms.py`

**`RunContext`.** Dataclass per cell: `config`, `ledger`, `backend`,
`oracle`, `target_id`, `arm`, `rep`, `seed`, `run_id`, `out_dir`, `initial`
(`list[bytes]`), `refinement` (`list[bytes]`), `cc="gcc"`, `oracle_cache`
(shared per run; an input is executed at most once per run on oracle side in
every arm alike for cached diff inputs; `TargetOracle._cache` also caches
oracle across calls), counters `model_calls`, `http_attempts`,
`prompt_tokens`, `completion_tokens`, `usage_unavailable`, `cand_execs`,
`compile_attempts`, `compile_failures`, `compile_diagnostics`,
`model_failure`, `saved_sources`, `provenance`, Arm-C `compile_events`,
`compile_events_delivered`, `compile_events_recorded`, `spec_version`,
`spec_sha256`, `last_spec_state`, `spec_updates`, `effective_spec`,
`stop_reason`, `omitted_evidence`, `prompt_budget_checks`, `spec_deltas`,
`round_compiles`, `obs_seq`, `wall_start`, `notes`. `prompts_dir` =
`out_dir/prompts`; `candidates_dir` = `out_dir/candidates`. Budgets from
`ctx.config.budgets`; process `ctx.config.process`. `calls_left()`;
`time_left()`; `oracle_budget_left()`; `cand_budget_left()`. 

**`_model_call`.** Single dispatch point. `role`, `msgs`, `rnd`, `extra`.
- `BudgetExhausted` before dispatch if `model_calls >=
  model_calls_max_per_run` or wall clock; 
- `seq = model_calls + 1`; `seed = ctx.seed + seq`; 
- `resp = ctx.backend.chat(msgs, role=role, seed=seed)`; `model_calls +=
  1`; `http_attempts += resp.http_attempts`. A failed/truncated call
  **still consumes one of ≤12**; transport retries inside backend consume
  no model call. 
- `save_prompt(seq, role, msgs, resp, {"round", "call_seed", ...extra})`
  → `prompts/NNN_role.json`. 
- `Ledger.record_model_call`. 
- If `not resp.ok`: `ctx.model_failure = {stage: extra.get("phase"),
  round, call_type: role, seq, finish_reason, content_chars,
  completion_tokens, prompt_tokens, reasoning_tokens, usage_available,
  error, prompt_path}`; raise `ModelCallError`. Nothing returned to caller;
  caller cannot parse/save `resp`. `BudgetExhausted` + `ModelCallError`
  propagation per arm; `_RoundAbort`, `_CAbort`. 

**`run_arm(ctx)`.** Validates arm. `Ledger.start_run(run_id, target_id,
arm, rep, model_id, seed, prompt_version, config=ctx.config.to_dict(),
experimental=ctx.backend.experimental)`. `run_id` convention
`<target>_arm<arm>_rep<rep>`. Creates `prompts`, `candidates`. 

1. **Initial oracle observations.** For `i,inp in enumerate(ctx.initial)`:
   `ctx.oracle.observe(inp)`; `obs_id=<run_id>#obs%04d`; `Ledger.add_observation`
   `source="oracle"`, `test_set="initial"`, `round_no=0`, `seq=i`, input
   bytes, `obs`. `_obs_row(obs_id, obs, inp)`. `ctx.obs_seq=len(initial)`.
   These are shared across arms per target per rep; initial observations are
   not rendered to Arm C implementer directly except through Analyst spec +
   `_verified_evidence_for_c`, while Arms A/B render them. (Per target,
   `oracle` object shared across arms/reps for the target; its `_cache`
   persists across runs within `run_experiment`.) 
2. **Round-0 candidate.**
   - **A/B:** `first_user_msg=impl_initial_user(initial_rows)`; `_model_call`
     role `implementer`, `messages(IMPL_SYSTEM, first_user_msg)`, `rnd=0`,
     `phase="initial"`, `arm`. **Arm A/B round-0 prompts byte-identical.**
   - **C:** `_guard_analyst_prompt(... observations=initial_rows, cexs=[],
     claims=[], events=[], current_spec=None, spec_version=0,
     spec_sha256=None, spec_state=None, is_initial=True)`; `_model_call`
     role `analyst`, `messages(ANALYST_SYSTEM, user)`, `phase=
     "initial_analysis"`, arm C; `_parse_analyst_reply`; `_apply_claims`;
     `_apply_spec_update(ctx, spec, 0, warn)`; `spec=ctx.effective_spec`;
     `first_user_msg=impl_spec_user(spec, None,
     verified_evidence=_verified_evidence_for_c(initial_rows, []),
     spec_state=ctx.last_spec_state)`; `_model_call` role `implementer`,
     `phase="initial"`, arm C. `PromptBudgetExceeded` at round 0 →
     status `error`, `failure_category="prompt_budget"`, `_RoundAbort`. 
   - `source = extract_c_source(resp.text)`. If `None`, note; no source
     saved. Else `_save_candidate_source(ctx, source, 0, "initial")`. 
   - `candidate, compile_error = _build_candidate(ctx, source, 0,
     first_user_msg)`; `ctx.round_compiles[0]`. For Arm C,
     `_record_c_compile_events(ctx, 0, candidate, previous_valid=False)`. 
   - `_build_candidate` source `None` → no compile attempt, no compile
     repair; compile repair only after an actual extracted source fails to
     compile. 
3. **Differential test round 0.** `run_diff()`: if `candidate is None or
   candidate.broken`, return `[]`; if `oracle_budget_left` +
   `cand_budget_left`, `diff_test(ctx.oracle, candidate, ctx.refinement,
   timeout=ctx.limits.timeout_s, mem_mb=ctx.limits.mem_mb,
   out_cap=ctx.limits.out_cap_bytes, oracle_cache=ctx.oracle_cache)`;
   `cand_execs += c_execs`. `final_mismatch_ids`. `_record_counterexamples
   (ctx, pool, 0, recorded)`. **Round-0 mismatches are recorded only;**
   reaching any model in rounds 1..k only through `select_new` per-round
   disclosure cap. If no compile/exec budget, diff skipped + note; not
   convergence proof. 
4. **Refinement rounds 1..`rounds_max`.** **Arm A skipped.** For B/C:
   - stop if `not time_left`, `not cand_budget_left`, convergence; 
   - if `candidate` compiling: `pool=run_diff()`; `final_mismatch_ids`;
     recurrence `bump_recurrence` for pool inputs already in `disclosed`
     (keyed by `recorded[input.hex()]`); `fresh=_record_counterexamples(
       ctx, pool, rnd, recorded)`. Else `fresh=[]`. 
   - `selected = select_new(fresh, disclosed, k)`. `select_new` returns
     up to `k` counterexamples whose `input` is not in `disclosed`; keeps
     scanning to mark already-disclosed `recurring=true`. 
   - **Convergence stop:** `if not selected and not has_compile_error:
     break`. `has_compile_error = candidate is None or candidate.broken`.
   - `rounds_used=rnd`. Disclose `selected`: `disclosed.add(cx.input)`;
     `_disclose(ctx, cx, rnd, obs_recorded)`; `disclosed_cexps.append`. 
     `_disclose` `Ledger.disclose_counterexample(cex_id,rnd)`; create
     `<cex_id>#oracle` observation `source="oracle"`, `test_set=
     "refinement"`, `round_no=rnd`, oracle observation, set `cx.obs_id`. 
   - Budget recheck; `BudgetExhausted` conditions here don't throw; status
     `budget_exhausted`, break, **no call dispatched**. 
   - **Arm B `_b_refinement_exchange`.** `fb=[c.as_prompt_dict()...]`;
     `user=impl_patch_user(source or "", fb, compile_error if
       has_compile_error else None)`; `_model_call` role `implementer`,
     `phase="refinement"`, arm B, `cex_count`. `BudgetExhausted` /
     `ModelCallError` → `_CAbort`. `new_src=extract_c_source`; if none,
     note; else `source=new_src`, `_save_candidate_source(...,"patched")`.
     `_build_candidate(ctx, source, rnd, user)`. `round_compiles`. 
   - **Arm C `_c_refinement_exchange`.** `pending_events =
     compile_events[compile_events_delivered:]`. `_guard_analyst_prompt`;
     `_model_call` role `analyst`, `phase="refinement_analysis"`, arm C,
     `new_cex_count=len(selected)`, `compile_events_delivered`. 
     `_apply_delta_response(ctx, resp.text, rnd, shown_ids,
     resp.finish_reason)`. `_claims_from_strict_json`; `_apply_claims`. 
     `compile_events_delivered=len(compile_events)`. `spec_state`. 
     **Stop `_CAbort(None,None,None)`** if `spec_state=="valid_no_change"
     and not selected`, `stop_reason="no_new_information..."`. 
     `user=impl_spec_user(spec, source, compile_error if has_compile_error,
       verified_evidence=_verified_evidence_for_c(initial_rows,
       disclosed_cexps), spec_state=spec_state)`. `_model_call` role
     `implementer`, `phase="refinement"`, arm C. `new_src`; save
     `round<N>_spec`. `_build_candidate`. `_record_c_compile_events`. 
   - `_CAbort`: apply note; `status=abort.status or status`; failure
     category `abort.category or failure_category`; break. 
5. **Counterexample resolution.** If `final_mismatch_ids is not None`, for
   every disclosed ledger counterexample, `input_bytes`, `ok_final =
   candidate ok and input not in final_mismatch_ids`;
   `Ledger.resolve_counterexample(cex_id, "resolved" if ok_final else
   "open")`. `final_mismatch_ids` reflects the pool at the last evaluation
   point in `run_arm`, not an automatic fresh post-feedback diff (unless a
   later convergence check ran). Counterexamples are never deleted. 
6. **Status.** If `candidate is None or candidate.broken` and status
   `ok`, `status="candidate_broken"`. `BudgetExhausted` → `budget_exhausted`;
   `_RoundAbort`; `PromptBudgetExceeded` → error + `prompt_budget`;
   `ModelCallError` → error + `model_call`; other `Exception` → error +
   `infrastructure` + `unexpected error` note; **run record survives**. 
   `failure_category`; `model_failure`. `RESULT_*`. 

**Terminal state.** `_terminal_candidate`. `saved_sources` entries
`{round,tag,path}`; terminal round = max round any source saved; last
saved in that round; `compiles=ctx.round_compiles.get(top)`;
`n_saved_sources`, `n_rounds_saved`. `outcome="SCORED"` if any source
saved else `"NO_CANDIDATE"`. **Source saved ⇔ extracted complete reply;
not saved on truncation/failed/missing-code replies; truncated output can
never become candidate or artifact.** Terminal = last saved in highest
round; `evaluate.py` independently scans `candidates/round*_*.c`, picks
highest round, then **first source in that round that compiles** in tag
order `initial(0) < spec(1) < patched(2) < repair/unknown(5)`, tie tag
name; if none compiles, **last source tried**; if highest round saved no
source, it isn't highest. Round-0 tags `initial`, `repair1`, ...;
Arm-B `patched`, `repair1`, ...; Arm-C `spec`, `repair1`, ...; repairs
`repair<N>`. A round that saved no source doesn't become terminal round;
repair-only source in a round can be terminal; a no-code reply contributes
no source unless an in-round repair produced one. **Later model-call
failure doesn't invalidate already-saved candidate; terminal scoring
falls back to highest successfully saved candidate.** 

**Candidate + compilation.** `candidate.extract_c_source`. `_FENCE_RE`
accepts optional `c`, `C`, or `cpp` tags and non-greedy fenced bodies
(`re.DOTALL`); **last fenced block wins**; prefer last block containing
`#include` or `int main`; fall back last block; raw unfenced `#include...int
main`. `Candidate`: `source`, `ok`, `binary`, `compile_stderr`,
`compile_attempts`, `compiler_exit`, `broken`. `compile_candidate(source,
workdir, name="cand", cc="gcc", timeout=30)`. Workdir resolved absolute;
writes `<name>.c`; output `<name>`; `gcc -O1 -std=c11 -o out src`;
**not `gcc -O2`**; `cwd=workdir`; `BASE_ENV`. Compile timeout `Candidate(
ok=False, compile_stderr="compile timed out")`; `OSError` `compiler
unavailable`; compile stderr or `compiler exited N`, `compiler_exit`; **no
raise on compile failure**; `Candidate.compiler_exit=0` on success. 
`compile_attempts`, `compile_failures`. `_build_candidate` shared by all
arms; `_repair_max(ctx)=budgets.compile_repair_attempts`. For `attempt in
range(_repair_max+1)`, compile; on failure record diagnostic `{round,
attempt, stderr[:500]}`; if attempts remain, `_model_call` role
`implementer_repair`, `repair=attempt+1`, `feedback="compile-error-only
(identical in all arms)"`, `messages(IMPL_SYSTEM,
compile_repair_user(first_user_msg, compile_error))`. Repair receives
**only compiler error appended to this arm's own current user message; no
new oracle information**. `_model_call` `BudgetExhausted`/`ModelCallError`
**propagate**, no longer reclassified `candidate_broken`. Repair reply
`extract_c_source`; `None` → return broken candidate + compile error;
else `_save_candidate_source(...,f"repair{attempt+1}")`; recompile. 
**Compile failure is never conflated with a model-call failure.**
`compile_diagnostics` persisted in `run_result.json`; Arm C `compile_events`
`event_type="compile_failure"`, `candidate_id=<run_id>#round<N>`,
`round`, `spec_version`, `spec_sha256`, `compiler_exit`, `repair_attempt`,
`previous_valid_candidate_available`, `diagnostic` truncated
`COMPILE_EVENT_MAX_DIAGNOSTIC=2000`,
`observed_behaviour=false`; `Ledger.add_compile_event`; `_record_c_
compile_events`. `_record_c_compile_events` filters fresh diagnostics by
round/attempt; `compile_events_recorded`; **compilation failure is not
behavioral evidence; no counterexample**; `LedgerInvariantError` /
`sqlite3.DatabaseError` when persisting compile event → note `compile event
not persisted`, run not broken. `candidate_broken` run status is scored
0.0 if no candidate compiled; `technical_failure` excludes
`candidate_broken`; `NO_CANDIDATE` if no source saved. 

**`_save_candidate_source`.** `candidates/round<N>_<tag>.c`, UTF-8
`surrogateescape`? (`Path.write_text(..., encoding="utf-8")` for saved
model output; source extracted from Python `str`, so no surrogateescape on
save; `compile_candidate` writes with `errors="surrogateescape"`.)
`saved_sources`. `round_compiles[rnd]=False` at save; `_build_candidate`
callers update true on compiling. 

**Run result.** `run_result.json`. Fields: `run_id`, `target_id`, `arm`,
`rep`, `seed`, `model`, `backend`, `experimental`, `prompt_version`,
`status` (`ok`,`candidate_broken`,`budget_exhausted`,`error`),
`started_at`, `ended_at`, `wall_clock_s`, `rounds_used`, `model_calls`,
`http_attempts`, `usage{available,prompt_tokens,completion_tokens,
calls_without_usage}`, `oracle_execs`, `candidate_execs`,
`compile_attempts`, `compile_failures`, `compile_diagnostics`,
`counterexamples_disclosed`, `counterexamples_recorded`,
`final_candidate_compiles`, `outcome`, `final_candidate`,
`technical_failure{present,category,stage,round,call_type,finish_reason,
initial_generation,refinement,candidate_available,model_calls_used,
http_attempts}`, `spec_version`, `spec_sha256`, `last_spec_state`,
`spec_updates`, `spec_deltas`, `omitted_evidence`, `prompt_budget_checks`,
`compile_events`, `compile_events_delivered`, `stop_reason`, `provenance`,
`failure_category`, `model_failure`, `notes`. **`status="ok"` is execution
only, never behavioral correctness; `run_result.json` intentionally has no
evaluation field.** `failure_category` ∈ `model_call`, `budget_exhausted`,
`infrastructure`, `prompt_budget`; `model_failure` truncation vs
initial/refinement; `truncated` reporting checks
`model_failure.finish_reason=="length"`. `ledger.finish_run` status mapped
`completed` (ok/candidate_broken), `budget_exhausted`, `error`; other
statuses... `Ledger.finish_run` accepts `completed`, `failed`,
`budget_exhausted`, `error`, `candidate_broken`, but `run_arm` passes
`completed`, `budget_exhausted`, `error`. `run_result.json` is always
written in `finally`-style reachable end after caught exceptions (not
written only if `start_run` itself or ledger finish fails). 

**`runner.run_experiment`.** `runs_root` (`RUNS_ROOT=REPO_ROOT/runs` or
argument) + `cfg.experiment_id`. `mkdir(exist_ok=True)`. `splits_dir`.
`ensure_built`. `provenance`. `experiment_config.json` `to_dict(redact=True)
+ provenance`. `Ledger(runs_root/ledger.sqlite)`. Close in `finally`.
Per `tid in targets or cfg.targets`; `oracle=load_oracle(tid,cfg.process,
DEFAULT_BIN_DIR)`; `initial`; `refinement`. Per `arm in arms or cfg.arms`;
`rep in range(reps if reps is not None else cfg.repetitions)`. `run_id`.
`out_dir`. `RunContext`. `seed=cfg.model_seed + rep*1000`. `run_arm`. 
`experiment_summary.json`. **No per-cell isolation inside `run_experiment`:**
a cell exception not caught by `run_arm` (e.g. `start_run`, oracle setup,
split loading, ledger close errors, unexpected re-raise) would propagate
and stop later cells; `run_arm` itself catches in-run exceptions. Preflight
checks output root is empty; `run_experiment` uses `exist_ok`, doesn't
itself reject a previous run, doesn't clean old files; verify detects
extras. `experiment_config.json`, `experiment_summary`. 

**CLI pilot lifecycle.** `preflight` (read-only) → `run` → `eval` →
`report` → `verify`; all on same `--config` + `--runs-root`, runs root +
`experiment_id`. `run` prints eval/report/verify next commands. `smoke`
separate NON-EXPERIMENTAL. 

### 3.9 Differential testing — `src/reconx/diff.py`, `src/reconx/candidate.py`

- `Counterexample`. `cex_id`, `input`, `oracle_stdout`, `oracle_stderr`,
  `oracle_exit`, `cand_stdout`, `cand_stderr`, `cand_exit`, `fields`,
  `round`, `recurring=false`, `obs_id`. `oracle_observation()`,
  `cand_observation()`, `as_prompt_dict()`. 
- `diff_test(oracle, candidate, inputs, *, timeout, mem_mb, out_cap,
  oracle_cache=None, start_index=0)`. Every `inp`; oracle observation
  from `oracle_cache` or `oracle.observe(..., use_cache=False,
  timeout=..., mem_mb=..., out_cap=...)`; candidate `candidate_observe(
  candidate, inp, ProcessLimits(timeout_s=timeout, mem_mb=mem_mb,
  out_cap_bytes=out_cap))`. `oracle_execs`, `cand_execs`. **Oracle
  executed at most once per unique input per run cache** (within
  `oracle_cache`; `TargetOracle._cache` may already hold); candidate
  executed for every input each diff round. Mismatch if `o.differing_fields
  (c)` non-empty. `fields` tuple. `Counterexample` ids provisional
  `cex-NNNNN`, **rewritten by `_record_counterexamples`.** 
- `select_new`. `disclosed` set of raw input bytes; `limit`; picks new;
  marks recurring. 
- `candidate_observe`. `run_observed([binary], input_bytes, ...,
  env=BASE_ENV)`; `Candidate.broken` → `compile_failed_observation(
  b"candidate did not compile")`. `candidate_observe` returns a
  non-candidate observation but `run_arm` skips calling `diff_test` on
  broken candidates. `cleanup_dir`. 

**Candidate execution budget.** `ctx.cand_execs` incremented by returned
`candidate_execs`; `oracle.exec_count`. `run_diff` checks budgets before a
round but `diff_test` itself doesn't stop mid-pool when
`oracle_exec_max_per_run` / `candidate_exec_max_per_run` would be crossed;
run-level checks stop future rounds. `oracle_execs` in run_result reports
`oracle.exec_count`, which counts actual oracle executions (not cached
hits); `oracle_execs` returned by `diff_test` isn't separately accumulated
in `ctx`. `candidate_execs` only counts diff-test candidate runs in
`ctx`, not evaluator runs (separate `eval.json` `candidate_execs`).

### 3.10 Evidence Ledger — `src/reconx/ledger.py`

`Ledger` (SQLite `sqlite3`, `row_factory=Row`, `PRAGMA foreign_keys=ON`;
`SCHEMA`; transactions `with self.conn`; stable ids `_new_id`; `_now`
UTC; `LedgerInvariantError(ValueError)`). Construct creates tables.
**Persistence location:** `runs/<experiment_id>/ledger.sqlite`;
**one ledger for all runs/arms/targets/reps**. `runs` keyed `run_id`;
`start_run`; `finish_run`. 

**Tables.**
- `runs`: `run_id PK`, `target_id`, `arm`, `rep`, `model_id`, `seed`,
  `prompt_version`, `experimental`, `started_at`, `ended_at`, `status`
  CHECK-less runtime, `config_json`, `result_json` added defensively by
  `finish_run` (`ALTER TABLE runs ADD COLUMN result_json TEXT`, `OperationalError`
  swallowed); `result_json` only set when passed (not passed by `run_arm`).
- `observations`: `obs_id PK`, `run_id`, `target_id`, `input_hex`,
  `stdout_hex`, `stderr_hex`, `exit_code`, `timed_out`, `output_limit`,
  `source` ∈ `oracle`/`candidate`/`heldout_oracle`, `test_set` ∈
  `initial`/`refinement`/`heldout`, `round`, `seq`, `created_at`. Arm
  `_record` uses `source="oracle"`. `render_observation` prompts don't
  necessarily include timed_out/output_limit. 
- `claims`: `claim_id PK`, `run_id`, `target_id`, `claim_text`, `scope`,
  `status` CHECK `Unknown/Supported/Refuted`, `revision`, `sup_evidence`
  JSON, `con_evidence` JSON, `created_at`, `updated_at`. 
- `claim_revisions`: `(claim_id, revision) PK`, claim_text, scope,
  status, sup, con, `note`, created_at; append-only history; every
  `upsert_claim` inserts revision; revision increments; status change
  appends; **nothing silently overwrites history**; `_apply_claims`
  revises in place `(claim_text,scope)` match by calling `upsert_claim`
  with existing `claim_id`. 
- `counterexamples`: `cex_id PK`, `run_id`, `target_id`, `round`,
  `input_hex`, `oracle_stdout_hex`, `oracle_stderr_hex`, `oracle_exit`,
  `cand_stdout_hex`, `cand_stderr_hex`, `cand_exit`, `fields` JSON,
  `disclosed`, `disclosed_round`, `recurrence`, `status`, `created_at`.
  `add_counterexample` inserts `disclosed=0`, `recurrence=0`,
  `status="open"`. `_record_counterexamples` dedupes per run by raw input
  hex in `recorded`, reuses `cex_id`, sets `cx.round`. Payloads immutable;
  **`delete_counterexample` always raises `LedgerInvariantError`; no
  deletion; counterexamples append/update-only.** Updatable metadata:
  `disclosed`, `disclosed_round`, `recurrence`, `status`; `status` ∈
  `open`, `disclosed`, `resolved`, `stale`; `resolve_counterexample`
  rejects other; `disclose_counterexample` sets `disclosed=1`,
  `disclosed_round`, `status="disclosed"`; `bump_recurrence`. 
- `model_calls`: `call_id`, `run_id`, `role`, `round`, `prompt_path`,
  `model_id`, `seed`, `usage_available`, `prompt_tokens`,
  `completion_tokens`, `http_attempts`, `latency_ms`, `status`, `error`,
  `created_at`. 
- `compile_events`: `event_id`, `run_id`, `event_type="compile_failure"`,
  `round`, `candidate_id`, `spec_version`, `spec_sha256`, `compiler_exit`,
  `repair_attempt`, `previous_valid_candidate_available`, `diagnostic`,
  `created_at`. `list_compile_events`. 
- Indexes `idx_obs_run`, `idx_cex_run`. 

**Claim invariants.** `_validate_claims_input` + evidence checks.
`CLAIM_STATUSES`. Supported: `sup` non-empty, `con` empty. Refuted: `con`
non-empty. Supported means cited finite evidence supports within scope,
**not** proof; "Proved" rejected. `sup`/`con` `_normalize_evidence_id`
(strip `obs_id:`, `observation_id:`, `cex_id:` labels), dedupe; ids must
reference real `observations.obs_id` or `counterexamples.cex_id`, checked
against global `known`. **Run-scoped disambiguation:** unresolved `eid`
may resolve iff exactly one id of this run `endswith(eid)`; never fuzzy
across runs, never invented. Unknown ids → `LedgerInvariantError`.
`_apply_claims` catches `LedgerInvariantError`, logs `claim rejected
round N`, keeps run going; empty text rejected; status invalid rejected;
note suffix `[round N]`; `author="analyst"`. **Claims cannot override
oracle observations; cannot mark anything "Proved"; claims don't feed
Implementer directly** (only Analyst, and per current wiring claims affect
Implementer only insofar as Analyst changes spec; implementer spec
discrepancy in `docs/AGENT_WORKFLOW.md`). 

**Observation/rendering views.** `analyst_observation_view` returns
initial + disclosed refinement observations, excludes heldout; **not
called by `_c_refinement_exchange`**, which uses in-memory `initial_rows`
+ `disclosed_cexps`. `claims_view` / `_claims_view`. `observation_ids`;
`get_observation`; `counterexamples`; `disclosed_counterexample_ids`;
`counterexample_input_hex`; `set_counterexample_status`. 

### 3.11 Candidate outputs + counterexample artifacts

Per cell `out_dir`. `prompts/`, `candidates/`, `counterexamples/`. 
`_save_counterexample`. `base=cex_id.replace("/","_").replace("#","_")`. 
`<base>.input` raw bytes. `<base>.json`: `cex_id`, `round`, `fields`,
`input_hex`, `oracle{stdout_hex,stderr_hex,exit}`,
`candidate{stdout_hex,stderr_hex,exit}`, `recurring`. **Auxiliary JSON
counterexample files are written once when first recorded; `_record_
counterexamples` sets `cx.round` after `_save_counterexample`, and
`_save_counterexample` reads `cx.round` (still `0` for diff output) before
it is set; `recurring` is read before `select_new` can set it.** The
SQLite ledger has the accurate `round`, `disclosed`, `recurrence`; these
auxiliary `.json` snapshots are not authoritative for verify. (Empirically
checked.) 

### 3.12 Evaluation — `src/reconx/evaluate.py`

**Only stage that opens held-out.** `evaluate_experiment(cfg, runs_root,
cc="gcc")`. `cache_dir=eval_cache`. Per `tid in cfg.targets`, planned
`[(arm,rep) for arm in cfg.arms for rep in range(cfg.repetitions)]`. 
If target root missing / cell dir missing → `_pipeline_defects`; **pipeline
defect, never a 0.0.** Existing cells always get `eval.json`. `oracle`.
`heldout = load_splits(runs_root/"splits", tid, "heldout")`. Per-run
`cache`; `exec_counter`. Held-out oracle cache `load_heldout_oracle_cache`
/ `save_heldout_oracle_cache`, key `heldout_oracle_<target>.json`, checks
`inputs` equals current held-out hex list; `Observation` restored; shared
per target across arms/reps; cache does not alter comparisons. 
`evaluate_run`. `eval_summary.json` keyed `<tid>/arm<X>_rep<k>`, `target`
+ eval fields; `_pipeline_defects`. `cmd_eval` rejects defects. 

`evaluate_run(run_dir, oracle, heldout, limits, cc="gcc", cache=None,
exec_counter=None)`. 

**Candidate snapshots.** `collect_round_sources`. `_ROUND_RE
^round(\d+)_(.+)\.c$`. Per round sorted. `_TAG_ORDER` initial 0, spec 1,
patched 2; `_tag_rank` other (incl. repairN) 5. `compile_round_candidate`
recompiles source(s), picks **first successfully compiling source for this
round (repair-aware)** in `(tag_rank, tag)` order; work `eval_build/
round<N>`, output `round<N>_<tag>`; returns last attempted `Candidate`
if none compiles; `None` if round absent. 

**Per-round evaluation.** Every saved round. `_compare(candidate, heldout,
oracle, limits, exec_counter)`. `n=len(heldout)`. Broken/no candidate →
`compiles=false`, `matches=0`, `agreement=0.0`, empty mismatch examples,
`n`. Compiling: run every held-out input; oracle `_CachedOracle` →
`evaluate.obs` cache; `oracle.observe(inp,use_cache=False)` on oracle
cache miss; candidate `candidate_observe`. **Match `Observation.matches`
(five fields).** `matches`; `agreement = round(100*matches/n,3)`;
`mismatch_examples` first 5 `{input_hex,differing_fields}`; **agreement
units are percentage points**, not fraction. `exec_counter`. per-round
`source_tags`, `round`. `initial` round 0; `final` = last round evaluated
or predefined NO_CANDIDATE shape. Because `_compare` for compiling checks
all held-out, uncompilable round agreement 0.0. 

**Terminal `eval.json`.** `heldout_n`, `result` `SCORED`/`NO_CANDIDATE`,
`scoring`, `terminal_candidate`, `initial`, `final`, `rounds`,
`oracle_execs`, `candidate_execs`, `run_dir`. 
- `SCORED` if any source; `scoring="measured"` if `final.compiles`, else
  `measured_zero_uncompilable`. `terminal_candidate.present=true`;
  `round`; `compiles`; `agreement`; `n`; `source_tags`; `rounds_saved`. 
- `NO_CANDIDATE`: `scoring="predefined_zero_no_candidate"`;
  `terminal_candidate.present=false`, round null, compiles false,
  agreement 0.0, n=len(heldout); `final={round:null, compiles:false,
  agreement:0.0, n:heldout_n}`; `initial=null`. 
- `final.round`, `final.agreement`, `final.compiles`, `final.n`. 
- `initial` includes round0 agreement + compiles when round0 exists. 
- **Final candidate terminal per `docs/EXPERIMENT_DESIGN.md` §9;
  highest saved round; first compiling tag order; all planned cells
  terminal SCORED/NO_CANDIDATE; candidate never compiled SCORED
  `measured_zero_uncompilable` agreement 0.0; refinement-stage failure
  after candidate existed scored on highest saved candidate.** 

### 3.13 Reporting — `src/reconx/report.py`

`render_markdown`.

`build_report(cfg, runs_root, out_dir=None)`. `collect_data`. `aggregate`
(if rows else empty). `decide`. Writes `report.json` + `report.md`.
**Report exit always 0**, defects → INCONCLUSIVE + verify catches. 

**Cells.** `verify.expected_cells` = `(target,arm,rep)`. `cell_id`. 
`collect_data` scans `arm*_rep*`; `_CELL_RE`. Detects `MISSING RUN
DIR`, `UNKNOWN RUN DIR`, `UNPLANNED CELL`, `MISSING/INVALID
run_result.json`, `CELL IDENTITY MISMATCH`, `MISSING EVAL ARTIFACT
(pipeline defect)`, `MISSING CELL`, `UNEXPECTED CELL`, `DUPLICATE CELL`
(scan/verify), `duplicate_cells`. Required artifacts `run_result.json`,
`eval.json`. `res.run_id==cell_id`. Runs outside planned matrix
UNPLANNED; `experimental=false` → NON-EXPERIMENTAL. `technical_failures`
for `status not ok/candidate_broken`, missing eval; includes
failure_category + `model_failure` stage/round/call_type/finish_reason.
Rows include run/arm/rep/status/failure_category/outcome/scoring/
final_candidate_present/initial_generation_failure/refinement_failure/
truncated/agreements/rounds_used/model_calls/http_attempts/usage/
oracle_execs/candidate_execs/wall_clock/counterexamples
recorded/disclosed/compile attempts+failures/experimental/final metrics/
budget notes. `_final_metrics`. `_failure_counter`. 

**Aggregation.** `macro_X` = mean per target of mean per rep final
held-out agreement; per-target; `initial`; `final`. Primary
**intention-to-treat over all planned target×arm×rep cells**; NO_CANDIDATE
+ `candidate_broken` + technical/model-call + refinement failure etc =
legitimate **0.0/predefined** or measured terminal; **no post-hoc
exclusions**; cell with terminal contributes measured (0.0 if never
compiles); no candidate contributes predefined 0.0. **Complete-case
(`scored` only) secondary non-verdict.** `per_rep_macro_std`
(`statistics.pstdev`, per-rep macro means; 0 if <2). `paired` C-A, B-A,
C-B: per-target diffs on common targets; `mean_diff`; `wins`; `n_targets`.
**Resources:** model calls, http attempts, prompt/completion tokens when
available + unavailable calls, oracle/candidate execs, wall clock,
counterexamples recorded/disclosed, compile attempts/failures, runs final
compiles/uncompilable. 

**Decision.** `DECISION_RULES_TEXT`. Order:
1. `NON-EXPERIMENTAL` if any `experimental=false`. 
2. `INCONCLUSIVE` on `pipeline_defects`, `duplicate_cells`, missing
   arms, evaluated cell set mismatch (absent/unexpected/duplicate),
   malformed/missing artifacts. 
3. `INCONCLUSIVE` stability guard `per_rep_macro_std > 15.0`. 
4. `GO` if `macro(C-A) >= 10.0`, `macro(C-B) >= 5.0`, `C-A wins >=
   (n_targets // 2) + 1` ("strict majority"; pilot C beats A on ≥3 of 5;
   README simplifies). 
5. `PARTIAL GO` if `macro(B-A) >= 10.0`, `macro(C-B) < 5.0`. 
6. `NO-GO` if `macro(B-A) < 5.0`, `macro(C-A) < 5.0`. 
7. `INCONCLUSIVE`. 
`C-A`/`B-A`/`C-B`; `d_ca`,`d_ba`,`d_cb`. `c_wins`. `n_targets`. 

Report metadata: experiment id, model, `PROMPT_VERSION`, protocol targets/
arms/reps/splits/budgets/`max_tokens`/byte-exact; `scope_note` no lifting/
decompilation/symbolic/formal; MVP claims finite evidence. 

### 3.14 Verification + preflight

**`verify.verify_artifacts(cfg, runs_root)` read-only; no writes; no model
calls.** Returns `ok`, `errors`, `warnings`, counts, cells, runs,
`pipeline_defects`, `duplicate_cells`, `n_pipeline_defects`,
`token_budget_preregistered`, `n_runs_token_budget_ok`, provenance
fingerprint, etc. `render_verification`. 

Checks per `expected_cells`. No missing / unexpected / duplicated cell;
`run_result.json` + `eval.json`; `run_id`, arm/rep/target; `experimental`
(NON-EXPERIMENTAL warning); `status` ∈ `TERMINAL_STATUSES`
(`ok`,`candidate_broken`,`error`,`budget_exhausted`); `OK_STATUSES`
(`ok`,`candidate_broken`); `failure_category` ∈ `FAILURE_CATEGORIES`
(`model_call`,`budget_exhausted`,`infrastructure`,`prompt_budget`);
**no `candidate_broken` category**; `final_candidate` keys `present`,
`round`,`tag`,`compiles`,`path`, `path` file exists, `round>=0`,
non-empty tag; absent-candidate consistency; `outcome` `SCORED` /
`NO_CANDIDATE`; `technical_failure` `present`, `category`, `stage`? 
Actually `_check_candidate_metadata` checks `technical_failure.present`,
`category`, `initial_generation`, `refinement`, consistency with status;
it doesn't check `technical_failure.stage` etc. `status=ok` requires
compiling present. 

**`_check_eval`.** `heldout_n==cfg.n_heldout`; result/scoring; terminal
present match; `initial` (required for SCORED; `n==n_heldout`; agreement
0..100; uncompilable `compiles=false` agreement==0.0); `final` (`n`;
agreement; uncompilable zero; `compiles` match `final_candidate`; `round`
match; final.round null etc); `final_compiles`; `initial_agreement`;
`initial_compiles`. `NO_CANDIDATE` exact `final={round:null,
compiles:false, agreement:0.0,n:n_heldout}` + scoring
`predefined_zero_no_candidate`; SCORED not `predefined_zero_no_candidate`;
SCORED `measured`/`measured_zero_uncompilable`; `rounds==[]` + SCORED
warning. `scoring`. `n_truncations`. 

**Experiment artifacts.** `experiment_config.json`; `eval_summary.json`
(required; exactly planned keys; no `_pipeline_defects`; no extras; no
duplicates; summary `_pipeline_defects`); `report.json` + `report.md`;
report names technical failures + pipeline defects + covers every cell;
no duplicated report rows. **Token budget.** `frozen_token_budget()`
reads `docs/PREREGISTERED_PROTOCOL.json.max_tokens` (int; no default;
missing/malformed → `TOKEN_DRIFT`). `frozen == 16384`. Requires
`experiment_config.backend.max_tokens == frozen`; per-run
`run_result.backend.max_tokens == frozen`; `report.protocol.max_tokens ==
frozen`. `_check_token_budget`. **Caveat `PiBackend.describe()` no
`max_tokens`.** 

**Provenance.** `_check_experiment_provenance`. `REQUIRED_EXPERIMENT_KEYS`
(schema, source_fingerprint, git, compiler, runtime, targets,
preregistration); `REQUIRED_FINGERPRINT_KEYS` (algorithm,n_files,
fingerprint); `provenance.source_fingerprint.fingerprint` non-empty;
compiler `available` + version; runtime python; `preregistration.sha256`;
`targets.available`; `git.available=false` warning; source fingerprint
per-run must equal experiment fingerprint; per-run `provenance` required.
Reproducibility error `REPRO_ERROR`. 

**`preflight.preflight(cfg, runs_root=None)`.** read-only; no model call;
no filesystem write; no network. `expected_cells`; matrix; splits sizes;
backend presence `set`/`unset`, not secret material; kind; base_url/model
`(unset)`; `configured`; api_key unset warning; output root `exp_root =
runs_root/experiment_id`; **refuses non-empty exp_root**; splits manifest
count; token budget `committed` vs `effective` vs `frozen`; `RECON_
MAX_TOKENS`; `committed_max_tokens`; `matches_preregistration`; provenance
(source fingerprint, git, compiler, preregistration sha); required stages;
artifact expectations; truncation `max_tokens`; `TRUNCATION_EVIDENCE_
NEEDED`; mock warning; endpoint error. **`run` itself doesn't invoke
preflight.** `smoke_config`. 

### 3.15 Provenance — `src/reconx/provenance.py`

`FINGERPRINT_ROOTS=("src","config")`; `FINGERPRINT_SUFFIXES=(".py",
".json")`; `TREE_ALGORITHM="sha256-tree-v1"`. `source_fingerprint(root)`:
all files under `src` + `config` with those suffixes; per-file SHA-256;
sorted `"<relpath>\0<filehash>\n"` lines; combined SHA-256; returns
`algorithm`, `roots`, `suffixes`, `n_files`, `fingerprint`, `files`.
**Authoritative reproducibility binding; works on uncommitted tree; no
network/env/secrets.** `git_state`: best-effort `git rev-parse HEAD`,
branch, `git status --porcelain`; `available=false`, `commit=null` etc if
no git; never invented. `compiler_identity`: `gcc` or requested;
`gcc→cc` fallback; path + `--version` first line; `runtime_identity`:
python version + implementation + system + release + machine; no hostname;
no env. `target_binaries`. `preregistration`: SHA-256 +
`protocol_version`. `collect`. `run_block` per run. `REPO_ROOT`. 
`experiment_config.json.provenance`. `run_result.json.provenance`.
**No credential, token or environment value is written.**

### 3.16 Bounded Tool Agents & Fair Tournament — `src/reconx/tool_agents.py`, `src/reconx/tournament.py`

- **`tool_agents.py` (`TOOL_AGENTS_VERSION="recon-tools-v1"`):**
  - `resolve_tool_binary`: enforces strict black-box sandbox containment,
    blocking `targets/*.c`, `.secrets/`, `src/`, `config/`, `docs/`, `runs/`,
    and paths outside `allowed_roots`.
  - `inspect_static`: reads at most `STATIC_MAX_READ_BYTES` (4 MiB), extracts
    pure-stdlib `ELF`/`PE` metadata, section names, byte entropy, and bounded
    strings filtered by `_is_sensitive_string` (redacting target names,
    filesystem/repo paths, and secret tokens while preserving benign `/`
    protocol strings such as `HTTP/1.1` or `a/b`), plus path-free
    `discover_re_tools()` (`objdump`, `rizin`, `ghidra` — path-free
    availability checks; bounded `DecompInterface` decompilation is wired only
    by opt-in Phase 6 `--deep-re`, not by `inspect_disassembly()` itself) and
    optional `inspect_disassembly()` (`objdump -d --no-show-raw-insn` or
    `rizin`, executed strictly via `observe.run_observed` for bounded static
    instruction statistics, not symbolic execution or formal equivalence).
  - `select_probe_inputs`, `generate_fuzz_probes`, `run_probes`: deterministic
    targeted probe selection plus a deterministic seeded black-box mutation
    generator (`generate_fuzz_probes`, not coverage-guided fuzzing), executed
    exclusively via `observe.run_observed`.
  - `analyze_counterexamples`: deterministic failure-mode clustering and first
    byte-divergence offset summaries.
- **`tournament.py` (`TOURNAMENT_VERSION="recon-tournament-v1"`):**
  - `evaluate_tournament`: compiles $K$ strategy-diverse candidates (failing
    closed via `TournamentInfraError` on toolchain `infra_error`), allocates
    `max_cand_execs` via equal-prefix quota when `max_cand_execs >=
    num_compiling` or order-independent `code_sha256` subset selection when
    `0 < max_cand_execs < num_compiling` (zero positional bias), records
    `allocation_policy`, `evaluation_complete`, `unevaluated_indices`, and
    per-entrant `evidence_strength` (`"full"` / `"partial"` / `"none"`), and
    ranks deterministically by compilation, evaluation tier, `pass_rate`,
    `evaluated_count` parity, zero faults, C source byte size, and
    `code_sha256`.

### 3.17 Phase 3 CTAP Core, Agent Runtime & Planner Arbitration — `src/reconx/action_pool.py`, `src/reconx/agent_runtime.py`, `src/reconx/planner.py`

- **`action_pool.py` (`POOL_VERSION="recon-action-pool-v1"`):**
  - Run-scoped, in-memory `ActionPool` holding immutable `ActionInstance`
    objects for transferable actions (`INSPECT_STATIC`, `PROBE_DYNAMIC`,
    `REFINE_SPEC`, `IMPLEMENT_CANDIDATES`, `REPAIR_COMPILE`; `TERMINATE` is
    explicitly non-transferable).
  - Enforces `MATERIAL_STATE_KEYS` / `material_state_fingerprint()` freshness,
    `BudgetContext` (`cand_execs_remaining >= tournament_k`,
    `probe_k <= oracle_execs_remaining`), immutable creator attribution with
    `parent_action_ref` derivation lineage, and strict separation between
    `AdoptionIntent`, `AgentProposal`, `AuthorizedReuse`, and `Execution`.
    Cross-run transfer and historical performance scoring are disabled.
- **`agent_runtime.py`:**
  - `AgentRegistry` and `AgentRunner` running 5 agents
    (`agt-static`, `agt-probe`, `agt-analyst`, `agt-implement`, `agt-repair`)
    under `AgentBudgetPolicy` ceilings (including `max_llm_calls_per_agent_per_step`,
    `max_llm_calls_per_agent_per_run`, and `max_llm_tokens_per_agent_per_run`).
    Supports `ctap_enabled: bool = True` (`ctap_enabled=False` restricts pool
    ranking to `creator_agent_id == agent_id` for controlled ablation) and
    opt-in `agent_mode` (`"deterministic"` default vs `"llm"`, degrading
    gracefully to deterministic fallback on budget exhaustion or malformed JSON).
- **`backend.py` (`GeminiBackend`, `OpenAICompatBackend`, `PiBackend`, `MockBackend`):**
  - `GeminiBackend` (`--backend gemini`, default `gemini-2.5-flash` or
    `RECONX_GEMINI_MODEL`) resolves its API key at runtime solely from
    `GEMINI_API_KEY` or `.secrets/gemini_api_key.txt`, scrubs secrets from errors,
    and reports token/call accounting in `ModelResponse`.
- **`planner.py` (`PLANNER_VERSION="recon-planner-v1"`):**
  - `PlannerState`, `allowed_actions` (`can_probe` requires remaining
    oracle/probe budget and 0 LLM calls), centralized `planner_stop_decision`
    (`PlannerStopDecision`), neutral deterministic `arbitrate_agent_proposals`
    (agent-identity-blind), and `adjudicate_planner_step` (never silently
    rewrites proposals; Arm D issues zero `planner` LLM calls).

### 3.18 Controlled CTAP Ablation — `src/reconx/ablation.py`

- `run_ctap_ablation` / `python -m reconx ablate-ctap`: executes paired
  `without_ctap` (`ctap_enabled=False`) and `with_ctap` (`ctap_enabled=True`)
  Arm D experiments under identical 5-agent budgets, targets, seeds, `agent_mode`,
  and shared byte-disjoint splits, running full `eval`, `report`, and
  `verify_artifacts` on both conditions and emitting `ablation_report.json` +
  `ablation_report.md` with strict separation between `engineering_correctness`
  and `empirical_observations` (`NON-EXPERIMENTAL` mock runs validate
  engineering invariants only; real LLM runs with `--backend gemini` or `pi`
  and `--agent-mode llm` carry `EXPERIMENTAL (real LLM backend)` with sample-size
  caveats when `targets < 3` or `reps < 3`).

### 3.19 Resumable 5-Condition Benchmark & Suite Verification — `src/reconx/benchmark.py`, `src/reconx/verify.py`

- `run_full_benchmark` / `python -m reconx benchmark`: evaluates all 5
  conditions (`arm_a`, `arm_b`, `arm_c`, `arm_d_without_ctap`,
  `arm_d_with_ctap`) under identical seeds, byte-disjoint splits, and matched
  budgets, supporting `--backend {mock,gemini,pi}`, `--agent-mode`, `--deep-re`,
  and `--resume`. Writes `benchmark_report.json` and `benchmark_report.md`
  with per-target/overall `mean`/`min`/`max`/`std`, paired deltas
  (`arm_d_with_ctap - arm_d_without_ctap`, `arm_d_with_ctap - arm_c`), and
  configuration fingerprint `config_fingerprint` + `config_components`.
- **Resume fingerprint (`recon-benchmark-config-v1`, SHA-256).** Canonical
  components include secret-free backend/kind + resolved model, complete
  process/budgets + `AgentBudgetPolicy`, `agent_mode`, `deep_re`,
  analysis-tool identity/settings, targets, repetitions, actual split hashes,
  `generator_seed`, `model_seed`, derived rep seed schedule, and conditions.
  `benchmark_manifest.json` stores `schema_version`, `config_fingerprint`, and
  `config_components`. Per-condition `experiment_config.json`, per-cell
  `cell_meta.json`, report, and rendered Markdown carry consistent metadata.
  `cell_meta.json` records `config_fingerprint`, `config_components`,
  `condition`, `target`, `rep`, and `run_id`.
- **Fail-closed `--resume`.** Existing artifacts require matching manifest,
  report, per-condition, per-cell, split, backend, budget, seed, target/rep,
  mode, and deep-RE identities. Changed, missing, malformed, legacy, or
  inconsistent fingerprints raise `BenchmarkResumeMismatchError`; nothing is
  silently skipped, purged, or combined across configs. CLI mismatch prints to
  stderr and returns `2`. Only a matching valid completed cell is skipped.
- **Deep RE (`deep-re-cache-v2`).** Opt-in Round-0 `run_deep_re_preanalysis`
  uses `ghidra_scripts/ExportDecompiledFunctions.java`, a bounded `GhidraScript`
  post-script invoking `DecompInterface`. Ghidra `analyzeHeadless` receives
  output JSON, max functions, max output bytes, per-function timeout,
  `-scriptPath`, and `-deleteProject`; project scratch is removed; the
  `DecompInterface` is disposed in `finally`. Valid output has provenance
  `ghidra_decomp_interface`, a non-empty `functions_decompiled` list, and
  non-empty `c_code`. `decompiled_functions`, `pseudocode_hints`,
  `pseudocode_extracted`, `provenance`, and `pseudocode_provenance` are used
  only for genuine validated decompilation; `ghidra_analysis_metadata` contains
  execution/version/function counts/truncation/diagnostic metadata;
  `disasm_snippet_hints` holds Rizin/objdump snippets, not pseudocode.
- **Failure/cache semantics.** Nonzero exit, `OSError`, `subprocess.TimeoutExpired`,
  observed timeout, output-limit, missing output, malformed JSON, wrong/empty
  provenance, invalid/empty `c_code`, `script_missing`, partial, and truncated
  analyses are not `ok`/`cache_ok` and are not cached as success. Only fully
  successful untruncated analyses are cached. Cache files are
  `re_cache/deep_re_<binary-sha256-prefix>_<identity-sha256-prefix>.json`.
  Cache hits require `cache_ok is True`, exact `cache_identity`, matching
  `cache_sha256`, and matching `cache_schema_version`. Identity factors are
  `binary_sha256`, `rizin_version`, `ghidra_version`, `selected_tools`,
  `analysis_settings`, and `cache_schema_version`. Settings include `deep_re`,
  `timeout_sec`, `ghidra_timeout_sec`, `per_function_timeout_sec`,
  `max_functions`, `max_output_bytes`, `mem_mb`, and `post_script_sha256`;
  any material change invalidates cache.
  Versions are sanitized; `unavailable` is not `not_applicable`.
- `verify_benchmark_suite(benchmark_dir)`: validates every condition passes
  `verify_artifacts()` with 0 errors, matched budgets and splits, 0
  cross-agent adoptions when `ctap_enabled=False`, 0 `TERMINATE` in pool, 0
  `planner` LLM calls in Arm D, `config_fingerprint_ok`, and consistent
  fingerprints across manifest/report/condition/cell metadata.
- **Phase 6 exploratory observations (unchanged, not remediation evidence):**
  `D+CTAP vs. D-noCTAP -5.5 pp`; `binint +4 pp`; `pktdec -0.5 pp`;
  `cksum -20 pp`. Label: exploratory.

- `run_ctap_ablation` / `python -m reconx ablate-ctap`: executes paired
  `without_ctap` (`ctap_enabled=False`) and `with_ctap` (`ctap_enabled=True`)
  Arm D experiments under identical 5-agent budgets, targets, seeds, `agent_mode`,
  and shared byte-disjoint splits, running full `eval`, `report`, and
  `verify_artifacts` on both conditions and emitting `ablation_report.json` +
  `ablation_report.md` with strict separation between `engineering_correctness`
  and `empirical_observations` (`NON-EXPERIMENTAL` mock runs validate
  engineering invariants only; real LLM runs with `--backend gemini` or `pi`
  and `--agent-mode llm` carry `EXPERIMENTAL (real LLM backend)` with sample-size
  caveats when `targets < 3` or `reps < 3`).

---

## 4. Run artifacts

```
runs/<experiment_id>/
  ledger.sqlite
  experiment_config.json            # cfg.to_dict(redact=True) + provenance
  experiment_summary.json
  splits/
    <target>.{initial,refinement,heldout}.hex
    <target>.manifest.json
    SPLITS_FROZEN.md
  <target>/arm<X>_rep<k>/          # target × arm × rep cell
    run_result.json
    prompts/NNN_<role>.json        # roles: analyst | implementer | implementer_repair
    candidates/round<N>_<tag>.c    # initial | spec | patched | repair<N>
    counterexamples/<cex...>.input
    counterexamples/<cex...>.json
    eval.json                      # after `reconx eval`
  eval_cache/heldout_oracle_<target>.json
  eval_summary.json
  report.json
  report.md
```

`render_counterexample`. `save_prompt`. `_bounded`. `prompt_version`. 
`model_seed`. 

---

## 5. Current implementation vs future

**Currently implemented (Phases 0–4):** cross-platform POSIX (`rlimit` +
`setsid` + `os.killpg`) and Windows (`CREATE_SUSPENDED` Win32 Job Objects +
`STARTUPINFOEXW` handle allowlist + `win32_binmode` `_O_BINARY` shim)
containment with active streaming `out_cap_bytes` enforcement and dual
Ubuntu/Windows GitHub Actions CI; pure-stdlib `ELF`/`PE/COFF` binary metadata
(`inspect_binary`); unified `PROMPT_VERSION` and hardened `recon-delta-v2` JSON
delta parsing; frozen confirmatory Arms A/B/C (with multi-round refined-spec
propagation); exploratory Arm D with 5 deterministic CTAP agents
(`agent_runtime.py`), run-scoped `ActionPool` (`action_pool.py`), neutral
deterministic Planner arbitration (`planner.py`, zero `planner` LLM calls),
bounded black-box Tool Agents (`tool_agents.py`: 4 MiB read cap, refined
string redaction, `discover_re_tools`, bounded `inspect_disassembly`,
deterministic seeded `generate_fuzz_probes`), fair multi-candidate tournaments
(`tournament.py`), SQLite CTAP/multi-agent ledger tables + `verify.py` parity
gates, and controlled paired `ablate-ctap` ablation (`ablation.py`). All
"Supported" claims mean consistency with finite cited evidence, never formal
equivalence proof.

**Future only / not implemented:** symbolic execution (`angr` / `Z3` SMT
constraint solving), dynamic binary instrumentation (`Frida`), persistent
coverage-guided `AFL++` fuzzing daemons, decompiler AST lifting (`ghidra`
availability is discovered safely via `discover_re_tools()`, while external
disassembly uses bounded `objdump`/`rizin` with graceful fallback when absent),
arbitrary closed-source binary intake outside configured sandbox roots, and
formal equivalence certificates.

**`docs/PI_BACKEND.md`** documents an optional Pi adapter, but parts are
stale (`kilo`, `backend.thinking`, Kilo naming; model catalog status);
trust code + `docs/PREREGISTERED_PROTOCOL.json` + this document over it.
**`docs/ReconX_Roles.md`** is a draft role map, explicitly proposed vs
existing; not runtime wiring. 

---

## 6. Error propagation summary

See `docs/AGENT_WORKFLOW.md`. Short version: `ModelCallError`
(truncation, empty, provider, `ok=false`); `BudgetExhausted`; 
`PromptBudgetExceeded`; `_RoundAbort`; `_CAbort`; `BudgetExhausted`
vs `ModelCallError` vs `candidate_broken` are distinct; compile failure
separate; `NativeBuildError`; `BackendError`; `LedgerInvariantError`
(claims rejected); invalid spec deltas keep last valid spec; no partial
truncated source/spec; `status=ok` execution-only; `candidate_broken`
scored-0.0; `NO_CANDIDATE` predefined-0.0 ITT; pipeline defects not converted to zero; `report` doesn't gate, `eval` +
`verify` do; `preflight` read-only gate.

---

## 7. Component Responsibilities, Arm B vs. Arm D, and Desktop 3D Arena

```mermaid
flowchart LR
  ORCH["Orchestrator\nsrc/reconx/arms.py"] -->|"initial + cex prompts"| IMPL["Implementer\nbackend.py / pi_backend.py"]
  ORCH -->|"black-box stdin/stdout/exit"| ORACLE["Reference Oracle\nTargetOracle (build/bin/*)"]
  IMPL -->|"C11 source"| COMP["Compiler & Runtime\ngcc -O1 -std=c11 + observe.py"]
  COMP -->|"compiled candidate"| DIFF["Differential Tester\nsrc/reconx/diff.py"]
  ORACLE --> DIFF
  DIFF -->|"disclosed counterexamples"| ORCH
  DEEPRE["Deep RE Pre-Analysis (Arm D only)\nobjdump / rizin / ghidra_headless"] -->|"sanitized structural hints"| ORCH
  ORCH -->|"reconx-event-v1 SSE"| ARENA["Desktop 3D Arena\ndesktop-3d/ (React + Three.js)"]
```

### Component Summary

- **Orchestrator (`src/reconx/runner.py`, `src/reconx/arms.py`):** Manages fixed budgets, splits, round progression, SQLite evidence ledger (`ledger.sqlite`), and fail-closed error handling.
- **Implementer (`src/reconx/backend.py`, `src/reconx/pi_backend.py`):** Synthesizes and refines C11 candidate programs from prompts; has no direct access to `targets/*.c` or held-out splits.
- **Reference Oracle (`src/reconx/targets.py::TargetOracle`):** Executes the compiled, stripped target binary under `observe.run_observed` process containment (`timeout_s=2.0`, `mem_mb=512`, `out_cap_bytes=1048576`).
- **Differential Tester (`src/reconx/diff.py::diff_test`):** Compares `(stdout, stderr, exit_code, timed_out, output_limit)` byte-for-byte over the `100`-input refinement pool and records counterexamples.
- **Compiler / Runtime (`src/reconx/candidate.py`, `src/reconx/observe.py`):** Compiles candidate C11 sources with `gcc -O1 -std=c11` and executes them in the same isolated sandbox as the oracle.
- **Deep RE Tool Boundary (`src/reconx/tool_agents.py`, `src/reconx/arms.py`):**
  - **Arm B:** Strictly black-box (`deep_re=False` always); the Implementer sees only initial I/O examples, disclosed counterexamples, and compiler diagnostics.
  - **Arm D (`--deep-re`):** Only when `ctx.deep_re=True` and `ctx.arm == "D"` does ReconX invoke `run_deep_re_preanalysis()` (`objdump`, optional `rizin`/`r2`, optional `ghidra_headless` via `ExportDecompiledFunctions.java`) and cache/record sanitized structural hints (`deep-re-cache-v2`).
- **Desktop 3D Arena (`desktop-3d/`):** Connects to `reconx_arena` over HTTP + SSE (`reconx-event-v1`) to visualize runs in a 3D robotics lab (`BACKEND_EVENT_PROJECTION`). See [`desktop-3d/README.md`](../desktop-3d/README.md).
