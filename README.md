# reconx — Counterexample-Guided Agentic Reconstruction of Closed-Source Binary Behavior

A minimal, reproducible **go/no-go experiment** testing whether iterative
counterexample feedback — and specifically an **evidence-ledger-mediated
Analyst → Specification → Implementer** workflow — improves held-out
behavioral agreement of reconstructed programs compared with direct one-shot
reimplementation.

**Scope (MVP):** black-box, oracle-guided reconstruction only.
No Ghidra, angr, Z3, AFL++, autonomous planning agents, or formal equivalence
claims. All "Supported" claims mean *consistency with finite cited evidence*,
never proof.

## Question and arms

Given an unknown native binary `B` and only its input/output behavior:

| Arm | Workflow | Feedback |
|-----|----------|----------|
| **A** (baseline) | one-shot Implementer from 20 examples | none (round-0 prompt byte-identical to B) |
| **B** | iterative Implementer | raw counterexamples + current source |
| **C** | Analyst → **Evidence Ledger** → Specification → Implementer | counterexamples mediated by the Analyst; the Implementer sees only spec + candidate + compiler errors |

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

## Current validation (local, this workspace)

- `python -m reconx build`: built 5 native targets (`pktdec`, `binint`, `rld`, `cksum`, `kvparse`) and stripped where available.
- `PYTHONPATH=src python -m pytest tests/ -q`: **327 passed**.
- `PYTHONPATH=src python -m reconx smoke --runs-root /tmp/opencode/reconx-smoke-final`: **SMOKE OK** (NON-EXPERIMENTAL mock backend; pipeline evidence only; decision `NON-EXPERIMENTAL`).

These results validate the pipeline and checks in this environment. They are **not** real-model experimental evidence and do not imply confirmatory pilot results.

## Limitations and future work

- **Implemented now (MVP):** black-box oracle-guided reconstruction, deterministic splits, SQLite Evidence Ledger, Arms A/B/C, byte-exact differential testing, held-out evaluation, verification/reporting, OpenAI-compatible + Pi + mock backends.
- **Mock-only validation observed here:** smoke pipeline only; no real-model confirmatory pilot results are included in this report.
- **Planned future work (not implemented):** integration of real program-analysis tooling (e.g. Ghidra, angr, Z3, AFL++), richer static/dynamic analysis, and autonomous planning agents. These are future possibilities, not current features.
- **No formal proof claim:** “Supported” means consistency with finite cited observations, never proof.

## Repository layout

```
targets/            reference C sources (never shown to models)
src/reconx/         package: config, observe, targets, generator, ledger,
                    backend, prompts, candidate, diff, arms, runner,
                    evaluate, report, verify, preflight, __main__
config/             pilot.json, smoke.json
docs/               EXPERIMENT_DESIGN.md
tests/              pytest suite (generator disjointness, ledger invariants,
                    byte-exact diff, leakage checks, end-to-end smoke)
```

## License

MIT License. Copyright (c) 2026 Youssef Magdy.
See [`LICENSE`](LICENSE).
