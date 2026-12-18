"""Experiment runner: fixed-budget execution of all arms over all targets.

Layout produced under ``runs/<experiment_id>/``:

    ledger.sqlite                       evidence ledger (all runs)
    experiment_config.json              redacted config actually used
    splits/                             input splits + manifests (copied view)
    <target>/arm<A>_rep<k>/
        run_result.json
        prompts/*.json                  exact effective prompts + responses
        candidates/round<N>_*.c         per-round candidate sources
        counterexamples/*               disclosed + recorded mismatches
        eval.json                       held-out evaluation (after `eval`)

Held-out inputs are NEVER opened by the runner; only ``evaluate`` reads them.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .arms import RunContext, run_arm
from .backend import (
    BackendBase,
    BackendError,
    GeminiBackend,
    MockBackend,
    OpenAICompatBackend,
)
from .config import ExperimentConfig
from .generator import build_splits, load_splits, save_splits
from .ledger import Ledger
from .pi_backend import PiBackend
from .provenance import collect as collect_provenance
from .targets import DEFAULT_BIN_DIR, REPO_ROOT, build_targets, load_oracle

RUNS_ROOT = REPO_ROOT / "runs"
SPLITS_DIR_NAME = "splits"


# --------------------------------------------------------------------------
# splits
# --------------------------------------------------------------------------

def generate_splits(cfg: ExperimentConfig, out_dir: Path,
                    targets: list[str] | None = None) -> dict[str, Any]:
    """(Re)generate all splits deterministically and write manifests."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifests = {}
    for tid in (targets or cfg.targets):
        splits = build_splits(tid, cfg.n_initial, cfg.n_refinement, cfg.n_heldout,
                              cfg.generator_seed)
        manifests[tid] = save_splits(
            out_dir, tid, splits, cfg.generator_seed,
            {"initial": cfg.n_initial, "refinement": cfg.n_refinement,
             "heldout": cfg.n_heldout})
    (out_dir / "SPLITS_FROZEN.md").write_text(
        "# Frozen input splits\n\n"
        "Generated deterministically by `python -m reconx splits` from "
        f"generator seed {cfg.generator_seed}. Byte-level disjointness between "
        "initial / refinement / held-out is enforced by construction and "
        "verified by tests. Held-out outputs may only be produced by the "
        "final evaluator.\n", encoding="utf-8")
    return manifests


def verify_splits(cfg: ExperimentConfig, splits_dir: Path) -> dict[str, bool]:
    from .generator import verify_all_disjoint
    return verify_all_disjoint(splits_dir, cfg.targets)


# --------------------------------------------------------------------------
# experiment execution
# --------------------------------------------------------------------------

def make_backend(cfg: ExperimentConfig) -> BackendBase:
    b = cfg.backend
    if b.kind == "mock":
        return MockBackend(seed=b.seed, max_tokens=b.max_tokens)
    if b.kind == "pi":
        return PiBackend(
            model=b.model, thinking=None,  # defaults to xhigh in PiBackend
            timeout_s=b.timeout_s,
            max_tokens=b.max_tokens,
        )
    if b.kind == "gemini":
        return GeminiBackend(
            model=b.model or None,
            api_key=b.api_key or None,
            timeout=b.timeout_s,
            retries=max(0, b.max_http_attempts - 1),
            temperature=b.temperature,
            seed=b.seed,
            max_tokens=b.max_tokens,
        )
    return OpenAICompatBackend(
        base_url=b.base_url, model=b.model, api_key=b.api_key or None,
        extra_headers=b.extra_headers, timeout=b.timeout_s,
        retries=max(0, b.max_http_attempts - 1), temperature=b.temperature,
        seed=b.seed, max_tokens=b.max_tokens, extra_body=b.extra_body)


def run_experiment(
    cfg: ExperimentConfig,
    runs_root: Path | None = None,
    *,
    targets: list[str] | None = None,
    arms: list[str] | None = None,
    reps: int | None = None,
    backend: BackendBase | None = None,
    splits_dir: Path | None = None,
    ensure_built: bool = True,
    progress: bool = True,
    ctap_enabled: bool = True,
    fuzz_probes_enabled: bool = False,
    agent_mode: str = "deterministic",
    deep_re: bool = False,
    deep_re_cache_dir: Path | None = None,
    event_sink_factory: Callable[[RunContext], Any] | None = None,
) -> dict[str, Any]:
    """Execute the full experiment matrix under fixed budgets."""
    runs_root = Path(runs_root or RUNS_ROOT) / cfg.experiment_id
    runs_root.mkdir(parents=True, exist_ok=True)
    splits_dir = Path(splits_dir or (runs_root / SPLITS_DIR_NAME))

    target_info = None
    if ensure_built:
        target_info = build_targets(DEFAULT_BIN_DIR)
    # Bind this experiment to an exact code/compiler/runtime state. Facts that
    # cannot be determined locally are recorded as unavailable, never invented.
    provenance = collect_provenance(target_info)

    (runs_root / "experiment_config.json").write_text(
        json.dumps({**cfg.to_dict(redact=True), "provenance": provenance},
                   indent=2, sort_keys=True), encoding="utf-8")

    if not (splits_dir / f"{(targets or cfg.targets)[0]}.initial.hex").exists():
        generate_splits(cfg, splits_dir, targets)

    backend = backend or make_backend(cfg)
    if backend.experimental and not cfg.backend.configured:
        raise BackendError("experimental run requested without a configured endpoint")

    ledger = Ledger(str(runs_root / "ledger.sqlite"))
    results: list[dict[str, Any]] = []
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        for tid in (targets or cfg.targets):
            oracle = load_oracle(tid, cfg.process, DEFAULT_BIN_DIR)
            initial = load_splits(splits_dir, tid, "initial")
            refinement = load_splits(splits_dir, tid, "refinement")
            for arm in (arms or cfg.arms):
                for rep in range(reps if reps is not None else cfg.repetitions):
                    run_id = f"{tid}_arm{arm}_rep{rep}"
                    out_dir = runs_root / tid / f"arm{arm}_rep{rep}"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    ctx = RunContext(
                        config=cfg, ledger=ledger, backend=backend, oracle=oracle,
                        target_id=tid, arm=arm, rep=rep,
                        seed=cfg.model_seed + rep * 1000,
                        run_id=run_id, out_dir=out_dir,
                        initial=initial, refinement=refinement,
                        provenance=provenance,
                        ctap_enabled=ctap_enabled,
                        fuzz_probes_enabled=fuzz_probes_enabled,
                        agent_mode=agent_mode,
                        deep_re=deep_re,
                        deep_re_cache_dir=deep_re_cache_dir,
                    )
                    if event_sink_factory is not None:
                        ctx.event_sink = event_sink_factory(ctx)
                    if progress:
                        print(f"[run] {run_id} ...", flush=True)
                    res = run_arm(ctx)
                    results.append(res)
                    if progress:
                        print(f"[run] {run_id} -> {res['status']} "
                              f"(calls={res['model_calls']}, "
                              f"cex={res['counterexamples_recorded']})", flush=True)
    finally:
        ledger.close()

    summary = {
        "experiment_id": cfg.experiment_id,
        "started_at": started,
        "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "backend": backend.describe(),
        "experimental": bool(backend.experimental),
        "n_runs": len(results),
        "runs": [r["run_id"] for r in results],
        "runs_root": str(runs_root),
    }
    (runs_root / "experiment_summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    return summary


# --------------------------------------------------------------------------
# smoke configuration (mock backend, NON-EXPERIMENTAL)
# --------------------------------------------------------------------------

def smoke_config() -> ExperimentConfig:
    """Small, fast configuration for the NON-EXPERIMENTAL pipeline smoke run."""
    cfg = ExperimentConfig()
    cfg.experiment_id = "smoke"
    cfg.targets = ["pktdec", "binint"]
    cfg.n_initial = 5
    cfg.n_refinement = 12
    cfg.n_heldout = 20
    cfg.repetitions = 1
    cfg.arms = ["A", "B", "C", "D"]
    cfg.budgets.rounds_max = 2
    cfg.budgets.counterexamples_per_round = 2
    cfg.budgets.model_calls_max_per_run = 8
    cfg.budgets.wall_clock_max_s_per_run = 300
    cfg.backend.kind = "mock"
    cfg.backend.model = "mock-backend-v1"
    return cfg
