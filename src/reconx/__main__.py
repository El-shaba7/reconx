"""Command-line interface.

    python -m reconx build                       compile + strip native targets
    python -m reconx splits [--config C]         (re)generate frozen input splits
    python -m reconx run [--config C] [...]      execute the experiment matrix
    python -m reconx eval [--config C]           held-out evaluation of all runs
    python -m reconx report [--config C]         aggregate + go/no-go decision
    python -m reconx verify [--config C]         verify the artifacts of a run
    python -m reconx preflight [--config C]      read-only readiness check (no calls)
    python -m reconx smoke                       NON-EXPERIMENTAL mock pipeline run
                                                 (smoke -> eval -> report)
    python -m reconx ablate-ctap [--config C]    paired exploratory Arm D ablation
                                                 (without CTAP vs with CTAP)
    python -m reconx benchmark [--config C]      resumable 5-condition empirical benchmark
                                                 (A, B, C, D without CTAP, D with CTAP)

The run command refuses to start an experimental (real-model) run when no
endpoint is configured; it never silently substitutes a mock backend.

End-to-end experimental workflow (all four stages are required):

    python -m reconx preflight --config config/pilot.json --runs-root runs/<id>
    python -m reconx run       --config config/pilot.json --runs-root runs/<id>
    python -m reconx eval      --config config/pilot.json --runs-root runs/<id>
    python -m reconx report    --config config/pilot.json --runs-root runs/<id>
    python -m reconx verify    --config config/pilot.json --runs-root runs/<id>

`verify` is read-only and exits non-zero when any run cell is missing or any
held-out evaluation artifact is absent, so a pilot cannot be mistaken for a
complete one.  `status=ok` is an execution record only, never a measure of
behavioral correctness.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .config import load_config, normalize_arm
from .runner import (
    RUNS_ROOT,
    generate_splits,
    run_experiment,
    smoke_config,
    verify_splits,
)
from .targets import DEFAULT_BIN_DIR, build_targets


def _add_config_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", default=None, help="experiment config JSON")
    p.add_argument("--runs-root", default=None, help="override runs root directory")


def _runs_root_for(args, cfg) -> Path:
    if args.runs_root:
        return Path(args.runs_root)
    return RUNS_ROOT


def cmd_build(_args) -> int:
    info = build_targets(DEFAULT_BIN_DIR)
    for tid, i in info.items():
        print(f"built {tid}: {i['path']} (stripped={i['stripped']})")
    return 0


def cmd_splits(args) -> int:
    cfg = load_config(args.config)
    root = _runs_root_for(args, cfg) / cfg.experiment_id
    manifests = generate_splits(cfg, root / "splits")
    ok = verify_splits(cfg, root / "splits")
    for tid, m in manifests.items():
        sizes = {s: v["n"] for s, v in m["splits"].items()}
        print(f"{tid}: {sizes} disjoint={ok.get(tid)}")
    return 0 if all(ok.values()) else 1


def cmd_run(args) -> int:
    from .agent_runtime import AGENT_MODE_DETERMINISTIC, normalize_agent_mode
    from .backend import BackendError
    cfg = load_config(args.config)
    if args.targets:
        cfg.targets = args.targets.split(",")
    if args.arms:
        cfg.arms = [normalize_arm(a) for a in args.arms.split(",") if a.strip()]
    if args.reps is not None:
        cfg.repetitions = args.reps
    agent_mode = normalize_agent_mode(getattr(args, "agent_mode", AGENT_MODE_DETERMINISTIC))
    deep_re = bool(getattr(args, "deep_re", False))
    if args.backend == "pi":
        cfg.backend.kind = "pi"
    elif args.backend == "gemini":
        cfg.backend.kind = "gemini"
        env_gemini_model = os.environ.get("RECONX_GEMINI_MODEL", "").strip()
        if env_gemini_model:
            cfg.backend.model = env_gemini_model
        elif not cfg.backend.model:
            from .backend import DEFAULT_GEMINI_MODEL
            cfg.backend.model = DEFAULT_GEMINI_MODEL
    elif args.backend == "mock":
        cfg.backend.kind = "mock"
    if cfg.backend.kind != "mock" and not cfg.backend.configured:
        print("ERROR: no model endpoint configured (RECON_BASE_URL/RECON_MODEL). "
              "Refusing to substitute a mock backend for an experimental run.",
              file=sys.stderr)
        return 2
    backend = None
    if cfg.backend.kind == "mock":
        from .backend import MockBackend
        backend = MockBackend()
        print("WARNING: running with the NON-EXPERIMENTAL mock backend; "
              "results are pipeline evidence only.", file=sys.stderr)
    try:
        summary = run_experiment(
            cfg,
            _runs_root_for(args, cfg),
            backend=backend,
            agent_mode=agent_mode,
            deep_re=deep_re,
        )
    except BackendError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    exp_root = Path(summary["runs_root"])
    print(json.dumps({k: v for k, v in summary.items() if k != "runs"}, indent=2))
    print(f"{summary['n_runs']} runs written to {exp_root}")
    print("\nNEXT STEPS - the run is NOT complete until these are done "
          "(evaluation is the only stage that opens the held-out split):")
    overrides = ""
    if args.targets:
        overrides += f" --targets {args.targets}"
    if args.arms:
        overrides += f" --arms {args.arms}"
    if args.reps is not None:
        overrides += f" --reps {args.reps}"
    for stage in ("eval", "report", "verify"):
        print(f"  PYTHONPATH=src python -m reconx {stage} "
              f"--config {args.config or '<config>'} "
              f"--runs-root {exp_root.parent}{overrides}")
    return 0


def cmd_preflight(args) -> int:
    from .preflight import preflight, render_preflight
    cfg = load_config(args.config)
    root = _runs_root_for(args, cfg)
    result = preflight(cfg, root)
    print(render_preflight(result))
    return 0 if result["ok"] else 1


def cmd_verify(args) -> int:
    from .verify import render_verification, verify_artifacts
    cfg = load_config(args.config)
    runs_root = _runs_root_for(args, cfg) / cfg.experiment_id
    result = verify_artifacts(cfg, runs_root)
    print(render_verification(result))
    return 0 if result["ok"] else 1


def cmd_eval(args) -> int:
    from .evaluate import evaluate_experiment
    cfg = load_config(args.config)
    runs_root = _runs_root_for(args, cfg) / cfg.experiment_id
    out = evaluate_experiment(cfg, runs_root)
    defects = out.get("_pipeline_defects") or []
    for run_id, ev in sorted(out.items()):
        if run_id.startswith("_"):
            continue
        print(f"{run_id}: {ev.get('result', '?')} "
              f"final={ev['final']['agreement']}pp "
              f"initial={(ev.get('initial') or {}).get('agreement', 'n/a')}pp")
    if defects:
        for d in defects:
            print(f"PIPELINE DEFECT: {d}")
    print(f"evaluated {len(out) - (1 if defects else 0)} cells; "
          f"summary -> {runs_root / 'eval_summary.json'}")
    return 1 if defects else 0


def cmd_report(args) -> int:
    from .report import build_report
    cfg = load_config(args.config)
    runs_root = _runs_root_for(args, cfg) / cfg.experiment_id
    rep = build_report(cfg, runs_root)
    print(f"decision: {rep['decision']['decision']}")
    for r in rep["decision"]["rationale"]:
        print(f"  - {r}")
    print(f"report -> {runs_root / 'report.md'}")
    return 0


def cmd_smoke(args) -> int:
    """NON-EXPERIMENTAL end-to-end pipeline check with the mock backend."""
    from .evaluate import evaluate_experiment
    from .report import build_report
    cfg = smoke_config()
    runs_root = _runs_root_for(args, cfg)
    print("=== SMOKE RUN (NON-EXPERIMENTAL mock backend) ===")
    summary = run_experiment(cfg, runs_root)
    print(f"runs: {summary['n_runs']} -> {summary['runs_root']}")
    ev = evaluate_experiment(cfg, runs_root / cfg.experiment_id)
    print(f"evaluated {len(ev)} runs")
    rep = build_report(cfg, runs_root / cfg.experiment_id)
    print(f"decision (expected NON-EXPERIMENTAL): {rep['decision']['decision']}")
    ok = rep["decision"]["decision"] == "NON-EXPERIMENTAL"
    print("SMOKE", "OK" if ok else "FAILED")
    return 0 if ok else 1


def cmd_ablate_ctap(args) -> int:
    """Paired exploratory Arm D ablation: without CTAP vs with CTAP."""
    from .ablation import run_ctap_ablation
    from .agent_runtime import AGENT_MODE_DETERMINISTIC, normalize_agent_mode
    from .backend import DEFAULT_GEMINI_MODEL, BackendError
    from .verify import frozen_token_budget
    if args.config is None and args.backend in ("mock", "gemini", "pi"):
        cfg = smoke_config()
        cfg.experiment_id = (
            "ablation_smoke" if args.backend == "mock" else f"ablation_{args.backend}"
        )
        frozen_tok, _ = frozen_token_budget()
        if isinstance(frozen_tok, int):
            cfg.backend.max_tokens = frozen_tok
    else:
        cfg = load_config(args.config)
    cfg.arms = ["D"]
    if args.targets:
        cfg.targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    if args.reps is not None:
        cfg.repetitions = args.reps
    agent_mode = normalize_agent_mode(
        getattr(args, "agent_mode", AGENT_MODE_DETERMINISTIC)
    )
    deep_re = bool(getattr(args, "deep_re", False))
    if args.backend == "pi":
        cfg.backend.kind = "pi"
    elif args.backend == "gemini":
        cfg.backend.kind = "gemini"
        env_gemini_model = os.environ.get("RECONX_GEMINI_MODEL", "").strip()
        if env_gemini_model:
            cfg.backend.model = env_gemini_model
        elif not cfg.backend.model or cfg.backend.model == "mock-backend-v1":
            cfg.backend.model = DEFAULT_GEMINI_MODEL
    elif args.backend == "mock":
        cfg.backend.kind = "mock"
        if not cfg.backend.model:
            cfg.backend.model = "mock-backend-v1"
    if cfg.backend.kind != "mock" and not cfg.backend.configured:
        print(
            "ERROR: no model endpoint configured (RECON_BASE_URL/RECON_MODEL). "
            "Pass --backend mock for a NON-EXPERIMENTAL offline ablation check.",
            file=sys.stderr,
        )
        return 2
    if cfg.backend.kind == "mock":
        print(
            "WARNING: running CTAP ablation with the NON-EXPERIMENTAL mock backend; "
            "results verify engineering invariants only.",
            file=sys.stderr,
        )
    runs_root = _runs_root_for(args, cfg)
    try:
        report = run_ctap_ablation(
            cfg, runs_root, agent_mode=agent_mode, deep_re=deep_re
        )
    except BackendError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    eng = report["engineering_correctness"]
    emp = report["empirical_observations"]
    ablation_dir = Path(report["ablation_root"])
    print(
        f"engineering_correctness: {'OK' if eng['ok'] else 'FAILED'} "
        f"(evidence_tier={report['evidence_tier']})"
    )
    print(
        f"cross_agent_proposals: without_ctap="
        f"{emp['conditions']['without_ctap']['cross_agent_proposals']} "
        f"with_ctap={emp['conditions']['with_ctap']['cross_agent_proposals']}"
    )
    print(f"ablation JSON -> {ablation_dir / 'ablation_report.json'}")
    print(f"ablation MD   -> {ablation_dir / 'ablation_report.md'}")
    return 0 if eng["ok"] else 1


def cmd_benchmark(args) -> int:
    """Resumable 5-condition empirical benchmark across A, B, C, D-noCTAP, D+CTAP."""
    from .agent_runtime import AGENT_MODE_DETERMINISTIC, normalize_agent_mode
    from .backend import DEFAULT_GEMINI_MODEL, BackendError
    from .benchmark import BenchmarkResumeMismatchError, run_full_benchmark
    from .verify import frozen_token_budget

    if args.config is None and args.backend == "mock":
        cfg = smoke_config()
        cfg.experiment_id = "benchmark_mock"
    else:
        cfg = load_config(args.config)
    frozen_tok, _ = frozen_token_budget()
    if isinstance(frozen_tok, int) and args.config is None:
        cfg.backend.max_tokens = frozen_tok

    if args.targets:
        cfg.targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    if args.reps is not None:
        cfg.repetitions = args.reps
    agent_mode = normalize_agent_mode(
        getattr(args, "agent_mode", AGENT_MODE_DETERMINISTIC)
    )
    deep_re = bool(getattr(args, "deep_re", False))
    resume = bool(getattr(args, "resume", False))

    if args.backend == "pi":
        cfg.backend.kind = "pi"
    elif args.backend == "gemini":
        cfg.backend.kind = "gemini"
        env_gemini_model = os.environ.get("RECONX_GEMINI_MODEL", "").strip()
        if env_gemini_model:
            cfg.backend.model = env_gemini_model
        elif not cfg.backend.model or cfg.backend.model == "mock-backend-v1":
            cfg.backend.model = DEFAULT_GEMINI_MODEL
    elif args.backend == "mock":
        cfg.backend.kind = "mock"
        if not cfg.backend.model:
            cfg.backend.model = "mock-backend-v1"

    if cfg.backend.kind != "mock" and not cfg.backend.configured:
        print(
            "ERROR: no model endpoint configured (RECON_BASE_URL/RECON_MODEL). "
            "Pass --backend mock for a NON-EXPERIMENTAL offline benchmark check.",
            file=sys.stderr,
        )
        return 2
    if cfg.backend.kind == "mock":
        print(
            "WARNING: running 5-condition benchmark with the NON-EXPERIMENTAL mock backend; "
            "results verify engineering invariants only.",
            file=sys.stderr,
        )

    runs_root = Path(args.runs_root) if args.runs_root else None
    try:
        report = run_full_benchmark(
            cfg,
            runs_root,
            agent_mode=agent_mode,
            deep_re=deep_re,
            resume=resume,
        )
    except BenchmarkResumeMismatchError as exc:
        print(f"ERROR: benchmark resume config mismatch: {exc}", file=sys.stderr)
        return 2
    except BackendError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    eng = report["engineering_correctness"]
    emp = report["empirical_observations"]
    broot = Path(report["benchmark_root"])
    print(
        f"verify_benchmark_suite: {'OK' if eng['ok'] else 'FAILED'} "
        f"(evidence_tier={report['evidence_tier']})"
    )
    print(
        "paired_deltas: "
        f"D+CTAP-D_noCTAP={emp['paired_deltas']['arm_d_with_ctap_minus_without_ctap_pp']:+.3f}pp, "
        f"D+CTAP-C={emp['paired_deltas']['arm_d_with_ctap_minus_arm_c_pp']:+.3f}pp"
    )
    print(f"benchmark JSON -> {broot / 'benchmark_report.json'}")
    print(f"benchmark MD   -> {broot / 'benchmark_report.md'}")
    return 0 if eng["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="reconx", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("build").set_defaults(func=cmd_build)
    p = sub.add_parser("splits"); _add_config_arg(p); p.set_defaults(func=cmd_splits)
    p = sub.add_parser("run"); _add_config_arg(p)
    p.add_argument("--targets", default=None, help="comma-separated subset")
    p.add_argument("--arms", default=None, help="comma-separated subset, e.g. A,B,C")
    p.add_argument("--reps", type=int, default=None)
    p.add_argument("--backend", default=None, choices=["mock", "pi", "gemini"],
                   help="force backend: mock (NON-EXPERIMENTAL), pi, or gemini")
    p.add_argument("--agent-mode", default="deterministic", choices=["deterministic", "llm"],
                   help="Arm D CTAP agent policy mode (default: deterministic)")
    p.add_argument("--deep-re", action="store_true",
                   help="enable Round-0 SHA-256-cached deep RE pre-analysis in Arm D")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("eval"); _add_config_arg(p); p.set_defaults(func=cmd_eval)
    p = sub.add_parser("report"); _add_config_arg(p); p.set_defaults(func=cmd_report)
    p = sub.add_parser("verify"); _add_config_arg(p); p.set_defaults(func=cmd_verify)
    p = sub.add_parser("preflight"); _add_config_arg(p); p.set_defaults(func=cmd_preflight)
    p = sub.add_parser("smoke"); _add_config_arg(p); p.set_defaults(func=cmd_smoke)
    p = sub.add_parser("ablate-ctap"); _add_config_arg(p)
    p.add_argument("--targets", default=None, help="comma-separated target subset")
    p.add_argument("--reps", type=int, default=None, help="override repetitions")
    p.add_argument(
        "--backend",
        default=None,
        choices=["mock", "pi", "gemini"],
        help="force backend: mock (NON-EXPERIMENTAL), pi, or gemini",
    )
    p.add_argument(
        "--agent-mode",
        default="deterministic",
        choices=["deterministic", "llm"],
        help="Arm D CTAP agent policy mode (default: deterministic)",
    )
    p.add_argument(
        "--deep-re",
        action="store_true",
        help="enable Round-0 SHA-256-cached deep RE pre-analysis in Arm D",
    )
    p.set_defaults(func=cmd_ablate_ctap)
    p = sub.add_parser("benchmark"); _add_config_arg(p)
    p.add_argument("--targets", default=None, help="comma-separated target subset")
    p.add_argument("--reps", type=int, default=None, help="override repetitions")
    p.add_argument(
        "--backend",
        default=None,
        choices=["mock", "pi", "gemini"],
        help="force backend: mock (NON-EXPERIMENTAL), pi, or gemini",
    )
    p.add_argument(
        "--agent-mode",
        default="deterministic",
        choices=["deterministic", "llm"],
        help="Arm D CTAP agent policy mode (default: deterministic)",
    )
    p.add_argument(
        "--deep-re",
        action="store_true",
        help="enable Round-0 SHA-256-cached deep RE pre-analysis in Arm D",
    )
    p.add_argument(
        "--resume",
        action="store_true",
        help="skip already-completed and verified (target, condition, rep) cells",
    )
    p.set_defaults(func=cmd_benchmark)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
