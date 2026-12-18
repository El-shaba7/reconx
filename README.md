# reconx — Counterexample-Guided Agentic Reconstruction of Closed-Source Binary Behavior

A minimal, reproducible **go/no-go experiment** testing whether iterative
counterexample feedback — and specifically an **evidence-ledger-mediated
Analyst → Specification → Implementer** workflow — improves held-out
behavioral agreement of reconstructed programs compared with direct one-shot
reimplementation.

**Scope:** black-box, sandboxed binary-only reconstruction across POSIX and
Windows (`observe.run_observed`). All "Supported" claims mean *consistency
with finite cited evidence*, never formal equivalence proof.

## Question and arms

Given an unknown compiled native binary `B`:

| Arm | Status | Workflow | Feedback & Tooling |
|-----|--------|----------|--------------------|
| **A** (baseline) | Frozen confirmatory (`config/pilot.json`) | one-shot Implementer from 20 examples | none (round-0 prompt byte-identical to B) |
| **B** | Frozen confirmatory (`config/pilot.json`) | iterative Implementer | raw counterexamples + current source |
| **C** | Frozen confirmatory (`config/pilot.json`) | Analyst → **Evidence Ledger** → Specification → Implementer | counterexamples mediated by Analyst (`ctx.effective_spec` propagated every round); Implementer sees only spec + candidate + compiler errors |
| **D** (`armD` / `coordinated`) | **Exploratory** (opt-in; outside frozen A/B/C pilot) | 5 deterministic CTAP agents (`agent_runtime.py`) + **CTAP Action Pool** (`action_pool.py`) + neutral **Planner** arbitration (`planner.py`) + bounded **Tool Agents** (`tool_agents.py`) + fair **Candidate Tournament** (`tournament.py`) | bounded static binary/disassembly inspection, targeted + deterministic mutation dynamic probes, neutral CTAP proposal arbitration (zero `planner` LLM calls), and fair multi-candidate tournament ranking |

Primary metric: **held-out exact behavioral agreement** — byte-exact equality
of `(stdout, stderr, exit_code)` over 200 held-out inputs per target,
macro-averaged across 5 targets.

## Targets

Five custom C programs compiled to stripped native binaries
(`targets/*.c` → `build/bin/*`), each with nontrivial validation/boundary
behavior: `pktdec` (binary packet decoder), `binint` (mixed-base integer
parser), `rld` (run-length decoder), `cksum` (multi-checksum utility),
`kvparse` (config parser). Sources are reference-only and are **never**
shown to any model role (enforced by leakage tests).

## Input protocol

Per target, three **byte-level disjoint** splits (deterministic, seeded,
manifest-hashed):

* 20 initial examples (all arms see the identical rendering),
* 100 refinement inputs (differential-testing pool; only disclosed
  counterexamples may reach a model role),
* 200 held-out inputs — **opened only by the final evaluator**, never
  present in any prompt, spec, claim, or decision.

## Evidence Ledger

SQLite (`runs/<exp>/ledger.sqlite`) with enforced invariants:

* claim statuses ∈ {Unknown, Supported, Refuted} — "Proved" is rejected;
* Supported requires ≥1 traceable supporting observation and no
  contradicting observation; Refuted requires a concrete contradictory
  observation;
* untraceable evidence ids are rejected;
* counterexamples are append/update-only, never deleted;
* every status change appends a revision row.

## Installation / Setup

```bash
# toolchain: gcc/clang + strip, python >= 3.11 with requests + pytest
PYTHONPATH=src python -m reconx build                    # compile + strip the 5 targets
PYTHONPATH=src python -m reconx splits --config config/pilot.json
python -m pytest tests/ -q                # unit + pipeline tests
PYTHONPATH=src python -m reconx smoke                    # NON-EXPERIMENTAL mock pipeline check
PYTHONPATH=src python -m reconx ablate-ctap --backend mock --targets pktdec  # paired exploratory CTAP ablation check
```

Run with any OpenAI-compatible endpoint (local or remote) via environment
variables — never committed:

```bash
export RECON_BASE_URL=http://127.0.0.1:11434/v1   # example: local Ollama
export RECON_MODEL=qwen2.5-coder-7b-instruct
# RECON_API_KEY / RECON_API_KEY_FILE optional for local endpoints
# RECON_EXTRA_BODY='{"reasoning_effort": "none"}'   optional JSON object merged over
#     backend.extra_body from the config file (env wins per key; '{}' never discards
#     config-file settings; keys that would override model, messages, temperature,
#     max_tokens, stream or seed are rejected)
# RECON_MAX_TOKENS=8192   optional positive-integer override of backend.max_tokens
#
# Full workflow - ALL FIVE stages are required. Evaluation is the only stage
# that opens the held-out split, and a pilot is NOT complete without it.
PYTHONPATH=src python -m reconx preflight --config config/pilot.json --runs-root runs/pilot-real-<DATE>
PYTHONPATH=src python -m reconx run       --config config/pilot.json --runs-root runs/pilot-real-<DATE>
PYTHONPATH=src python -m reconx eval      --config config/pilot.json --runs-root runs/pilot-real-<DATE>
PYTHONPATH=src python -m reconx report    --config config/pilot.json --runs-root runs/pilot-real-<DATE>
PYTHONPATH=src python -m reconx verify    --config config/pilot.json --runs-root runs/pilot-real-<DATE>
```

* `preflight` is read-only: it prints the run matrix, backend presence
  (secrets as `set`/`unset` only), the configured `max_tokens`, split sizes,
  the required stages, and refuses a runs root that already contains a
  previous run (runs are never overwritten). No model call is made.
* `verify` is read-only and exits **non-zero** unless every expected
  `target x arm x rep` cell has a `run_result.json` *and* a held-out
  `eval.json`, and `report.json` names every technical failure. This is the
  gate that the `pilot-real-20261016-020531` run would have failed: it had 30
  `run_result.json` files and zero `eval.json`.
* `status=ok` in `run_result.json` is an **execution record only** (it
  compiled and ran against refinement inputs). It is never a measure of
  behavioral correctness; only held-out exact agreement in `eval.json` is.
  `run_result.json` intentionally carries no evaluation field.

`run` requires a real configured backend for an experimental run. With the
default OpenAI-compatible config but no endpoint/model configured, the current
implementation degrades to the **NON-EXPERIMENTAL mock backend** and prints a
warning (it does not refuse). To force an explicit backend, use
`--backend mock` (NON-EXPERIMENTAL) or `--backend pi` (local Pi CLI). Mock
results are pipeline checks only and are never experimental evidence. All
model usage is local/free-tier as configured by you, with fixed seeds and
temperature 0.

Generation truncation (`finish_reason='length'`) is treated as an incomplete
generation: the call fails closed with full diagnostics (usage, response
model and reasoning-field sizes are recorded in the run's `prompts/*.json`,
and `run_result.json` carries a structured `model_failure` block with stage,
round, call type, finish reason and token usage), and no partial source or
specification reaches later stages. Initial-generation and refinement
truncation are distinguishable from the run record alone. There are no
automatic retries: the pre-registered protocol does not permit them, so
retrying would silently change the experimental conditions. If calls fail
this way, raise the output budget explicitly with `RECON_MAX_TOKENS` and/or
disable the provider's reasoning channel via `RECON_EXTRA_BODY` — do not edit
prompts, budgets or splits mid-experiment, and do not raise the cap after a
run has started.

## Outputs

```
runs/<experiment_id>/
  ledger.sqlite                evidence ledger (all runs, all arms)
  experiment_config.json       redacted configuration actually used
  splits/                      frozen input splits + sha256 manifests
  <target>/arm<X>_rep<k>/
    run_result.json            budgets, usage, counters, status
    prompts/*.json             exact effective prompts + model replies
    candidates/round<N>_*.c    per-round candidate sources
    counterexamples/*          recorded mismatches (append-only)
    eval.json                  held-out agreement (round-0 and final)
  eval_summary.json            every run's held-out evaluation
  report.md / report.json      macro metrics + pre-registered decision
```

`reconx verify` checks the complete set of these artifacts, read-only, and
exits non-zero on any gap.

## Decision rules (pre-registered)

Documented in `docs/EXPERIMENT_DESIGN.md`:

* **GO** — C beats A by ≥10pp and C beats B by ≥5pp (macro, paired).
* **PARTIAL GO** — B beats A by ≥10pp but C adds <5pp over B.
* **NO-GO** — neither B nor C improves on A by ≥5pp.
* **INCONCLUSIVE** — a **pipeline defect** (a planned `(target, arm, replication)`
  cell that is missing, duplicated, unexpected, or whose bound artifact is
  missing/malformed), instability (per-rep macro std >15pp), missing
  arms/targets, or results in the ambiguous middle band.

The primary analysis is **intention-to-treat over all planned cells**: a cell
whose terminal candidate exists contributes its measured held-out agreement
(0.0 if it never compiled); a `NO_CANDIDATE` cell (no candidate source was
ever saved) contributes the predefined 0.0 and stays in the denominator.
Complete-case macros are reported as a secondary, non-verdict analysis.
Technical/model-call failures, `NO_CANDIDATE` cells and `candidate_broken`
cells are legitimate ITT outcomes — never silent exclusions — while a missing
or malformed artifact is never converted into a 0.0. Truncation
(`finish_reason="length"`) fails the call closed and is always recorded as a
model-call failure, never a compile failure. See
`docs/EXPERIMENT_DESIGN.md` §9.

Mock-backend runs are always reported as **NON-EXPERIMENTAL** and are never
admissible as evidence.

## Architecture evolution (Phases 0–6)

- **Phase 0 — Cross-Platform Containment & Dual CI (`observe.py`, `targets.py`, `candidate.py`, `.github/workflows/ci.yml`):**
  - POSIX process-group isolation (`rlimit` + `setsid` + `os.killpg` even after parent exit) and native Windows containment (`CREATE_SUSPENDED` Win32 Job Objects with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, `STARTUPINFOEXW` + `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` explicit stdio handle allowlist, scoped `SetErrorMode`, and compile-time `win32_binmode` `_O_BINARY` CRT shim).
  - Active streaming `out_cap_bytes` enforcement (exit sentinel `126`) and timeout enforcement (`124`) under sanitized `BASE_ENV`, verified on both `ubuntu-latest` and `windows-latest` CI.
- **Phase 1 — Core Stabilization & Target Metadata (`arms.py`, `prompts.py`, `targets.py`, `provenance.py`, `preflight.py`, `verify.py`):**
  - Unified canonical `PROMPT_VERSION` across package, prompts, ledger, and provenance; fixed multi-round Arm C refined-spec propagation (`ctx.effective_spec`); hardened `recon-delta-v2` JSON delta parsing (tolerating outer markdown fences while strictly rejecting schema/anchor/evidence violations); and added pure-stdlib `ELF` / `PE/COFF` binary metadata (`inspect_binary()`).
- **Phase 2 — Exploratory Arm D Multi-Agent Orchestration (`tool_agents.py`, `planner.py`, `tournament.py`):**
  - Bounded black-box Tool Agents (`static_inspector`, `dynamic_probe`, `diff_analyzer`), stateful non-linear `PlannerState` / `allowed_actions` guards, and multi-candidate `evaluate_tournament` with fair per-entrant candidate-execution quota allocation, pass-rate + evaluated-count parity ranking, and `TournamentInfraError` fail-closed isolation.
- **Phase 3 — Cross-Agent Transferable Action Pool (`action_pool.py`, `agent_runtime.py`, `ledger.py`, `verify.py`):**
  - Run-scoped in-memory `ActionPool` and 5 deterministic agents (`agt-static`, `agt-probe`, `agt-analyst`, `agt-implement`, `agt-repair`) governed by `AgentBudgetPolicy` and `material_state_fingerprint()` freshness checks.
  - Strict event separation (`AdoptionIntent` → `AgentProposal` → `AuthorizedReuse` → `Execution`), centralized `PlannerStopDecision` (`TERMINATE` is never published or adopted in CTAP), neutral `arbitrate_agent_proposals()`, SQLite tables (`action_instances`, `agent_action_proposals`, `action_reuse`), and intentional removal of the `planner` LLM role (zero extra LLM calls).
- **Phase 4 — Controlled CTAP Ablation & Bounded RE/Mutation Tooling (`ablation.py`, `tool_agents.py`, `tournament.py`, `__main__.py`):**
  - Paired controlled CTAP ablation (`python -m reconx ablate-ctap` / `run_ctap_ablation`) running Arm D with `ctap_enabled=False` (own-instance visibility only, zero cross-agent adoptions) vs `ctap_enabled=True` (shared pool adoption/reuse) under identical 5-agent budgets and splits, writing `ablation_report.json` and `ablation_report.md` with strict separation between **Engineering Correctness** and **Empirical Observations**.
  - Order-independent sub-quota tournament selection (`code_sha256` ordering when `0 < max_cand_execs < num_compiling`) plus explicit `allocation_policy`, `evaluation_complete`, `unevaluated_indices`, and per-entrant `evidence_strength` (`"full"` / `"partial"` / `"none"`).
  - Bounded `STATIC_MAX_READ_BYTES` (4 MiB) binary reads, refined `_is_sensitive_string` path/secret redaction preserving benign `/` protocol tokens (`HTTP/1.1`, `a/b`, `key/val`), path-free `discover_re_tools()` capability checks (checks local `objdump`/`rizin`/`ghidra` availability; bounded `DecompInterface` decompilation is wired only by opt-in Phase 6 `--deep-re`, not by `inspect_disassembly()` itself), bounded `run_observed()` static instruction statistics (`inspect_disassembly()`, not symbolic execution or formal equivalence), and a deterministic seeded black-box mutation generator (`generate_fuzz_probes()`, not coverage-guided fuzzing).
- **Phase 5 — Opt-In LLM-Backed CTAP Agents, Gemini Backend & Experimental Ablation (`backend.py`, `agent_runtime.py`, `ablation.py`, `ledger.py`, `verify.py`, `__main__.py`):**
  - Added `GeminiBackend` (`--backend gemini`, configurable via `RECONX_GEMINI_MODEL`, defaulting to `gemini-2.5-flash`) resolving the API key exclusively at runtime from `GEMINI_API_KEY` or `.secrets/gemini_api_key.txt` (never printed, logged, or committed).
  - Added opt-in `agent_mode` (`"deterministic"` default vs `"llm"` via `--agent-mode {deterministic,llm}`) on `run` and `ablate-ctap`: in `"llm"` mode, the 5 CTAP agents invoke the configured backend within per-agent `AgentBudgetPolicy` call/token caps to synthesize grounded proposals and perform semantic pool evaluation (`evaluate_pool_instance`), degrading fail-safely to deterministic fallback on budget exhaustion or malformed JSON while keeping the central Planner at **0 LLM calls**.
  - Recorded per-agent LLM usage in `agent_llm_calls` (SQLite) and `run_result.json.agent_llm_usage` (verified by `verify.py`), and separated `NON-EXPERIMENTAL` mock ablation from `EXPERIMENTAL (real LLM backend)` runs in `ablation.py` (with explicit small-sample caveats when `targets < 3` or `reps < 3`).
- **Phase 6 — Deep RE Pre-Analysis & Resumable 5-Condition Benchmark (`tool_agents.py`, `deep_re_cache.py`, `benchmark.py`, `verify.py`, `__main__.py`):**
  - Enhanced `inspect_disassembly()` to extract structured `rizin` (`aflj`) JSON function lists alongside `objdump` summaries, and added opt-in Round-0 `run_deep_re_preanalysis()` (`--deep-re`) injecting sanitized structural hints into `evidence_context` for `agt-static` and `agt-analyst` with graceful fallback when tools are absent.
  - Ghidra analysis uses the bundled `ghidra_scripts/ExportDecompiledFunctions.java` post-script and `DecompInterface`. Only validated `ghidra_decomp_interface` output populates `decompiled_functions` / genuine pseudocode; `ghidra_analysis_metadata`, disassembly snippets (`disasm_snippet_hints`), and tool diagnostics are separate. Nonzero exits, `OSError`, timeout, output-limit, malformed/empty/invalid output, `script_missing`, and invalid provenance fail closed; failed/partial/truncated analyses are not cached. Successful cache entries are `re_cache/deep_re_<binary-sha256-prefix>_<identity-sha256-prefix>.json`.
  - Cache schema `deep-re-cache-v2` hashes six factors: `binary_sha256`, `rizin_version`, `ghidra_version`, `selected_tools`, `analysis_settings`, and `cache_schema_version`. Analysis settings include `deep_re`, timeouts incl. `per_function_timeout_sec`, `max_functions`, `max_output_bytes`, `mem_mb`, and `post_script_sha256`. Output byte limits are enforced. Missing versions are `unavailable`; unselected tools are `not_applicable`.
  - Added `run_full_benchmark()` / `python -m reconx benchmark` and `verify_benchmark_suite()` across all 5 conditions (`arm_a`, `arm_b`, `arm_c`, `arm_d_without_ctap`, `arm_d_with_ctap`) with per-target/overall `mean`/`min`/`max`/`std`, paired deltas, and `benchmark_report.json` / `benchmark_report.md`.
  - `recon-benchmark-config-v1` canonical SHA-256 `config_fingerprint` covers backend/kind + resolved model (secrets excluded), process + budgets + `AgentBudgetPolicy`, normalized `agent_mode`, `deep_re` + analysis tool identity/settings, targets, reps, actual split hashes, `generator_seed`, `model_seed`, rep seed schedule, and conditions. Fingerprints are recorded in `benchmark_manifest.json`, `benchmark_report.json`, per-condition `experiment_config.json`, per-cell `cell_meta.json`, and rendered Markdown.
  - `--resume` requires matching manifest/cell/report metadata and rejects changed, missing, legacy, malformed, or inconsistent fingerprints before skipping/re-running cells; CLI mismatch returns exit `2`. Matching valid completed cells are skipped.
  - Phase 6 exploratory result preservation (unchanged; not a claim of remediation-driven improvement): `D+CTAP vs D-noCTAP -5.5 pp`; `binint +4 pp`; `pktdec -0.5 pp`; `cksum -20 pp`. These results are exploratory.

## Limitations and future work

- **Confirmatory vs exploratory boundary:** Arms A, B, and C form the frozen pre-registered confirmatory pilot (`config/pilot.json`, `docs/PREREGISTERED_PROTOCOL.json`, `docs/BC_V6_PROTOCOL_FREEZE.json`). Arm D and CTAP are **exploratory** extensions and must not be conflated with confirmatory A/B/C claims.
- **Mock-only offline checks vs empirical claims:** `reconx smoke` and `reconx ablate-ctap --backend mock` are `NON-EXPERIMENTAL` verification checks that validate engineering invariants and isolation boundaries only — they never establish empirical model performance or CTAP superiority.
- **External RE / symbolic / coverage tools:** `discover_re_tools()` checks local Ghidra/Rizin/objdump availability; `inspect_disassembly()` extracts bounded static instruction statistics via `objdump`/`rizin` (not symbolic execution or formal equivalence); optional `run_deep_re_preanalysis()` uses Ghidra `DecompInterface` for bounded C-like decompilation, not AST-level lifting; and `generate_fuzz_probes()` is a deterministic seeded mutation generator (not coverage-guided fuzzing). Symbolic execution (`angr`/Z3), dynamic instrumentation (`Frida`), and coverage-guided `AFL++` fuzzing remain future work.
- **No formal proof claim:** “Supported” means consistency with finite cited observations, never formal equivalence proof.

## Repository layout

```
targets/            reference C sources (never shown to models or tool agents)
src/reconx/         package: config, observe, targets, generator, ledger,
                    backend, pi_backend, prompts, candidate, diff, tool_agents,
                    planner, tournament, action_pool, agent_runtime, ablation,
                    arms, runner, evaluate, report, verify, preflight,
                    provenance, __main__
config/             pilot.json (frozen A/B/C), smoke.json
desktop-3d/         Electron + React + Three.js 3D Arena visualizer & HUD
docs/               EXPERIMENT_DESIGN.md, ARCHITECTURE.md, DEVELOPMENT.md,
                    AGENT_WORKFLOW.md, DATA_FLOW.md, experiments/,
                    PREREGISTERED_PROTOCOL.json, BC_V6_PROTOCOL_FREEZE.json
tests/              pytest suite (cross-platform containment, Phase 1-6
                    invariants, CTAP unit/integration/ablation, leakage & smoke)
```

## Documentation & Verification

- **Architecture & Data Flow:** [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), [`docs/DATA_FLOW.md`](docs/DATA_FLOW.md), [`docs/AGENT_WORKFLOW.md`](docs/AGENT_WORKFLOW.md)
- **Experiment Design:** [`docs/EXPERIMENT_DESIGN.md`](docs/EXPERIMENT_DESIGN.md)
- **Developer Guide:** [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md)
- **Desktop 3D Arena:** [`desktop-3d/README.md`](desktop-3d/README.md)
- **Latest Exploratory Arm D + Deep RE Record (`pktdec` only):** [`docs/experiments/ARM_D_DEEP_RE_PKTDEC.md`](docs/experiments/ARM_D_DEEP_RE_PKTDEC.md) and focused video [`desktop-3d/docs/verification/ARM_D_DEEP_RE_VIDEO_VERIFICATION.md`](desktop-3d/docs/verification/ARM_D_DEEP_RE_VIDEO_VERIFICATION.md) (`arena-20261218-033534-pktdec-77ab72`: Round 0 `68%` → Round 1 `100%` on `200` `pktdec` held-out cases via `subq-savant-1.4-free` after Bansos `429` failover from requested Nemotron 3.5; `objdump` + `strings` only, no Ghidra/radare2/Rizin)

## License

MIT License. Copyright (c) 2026 Youssef Magdy.
See [`LICENSE`](LICENSE).
