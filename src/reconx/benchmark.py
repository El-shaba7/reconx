"""Resumable 5-condition empirical benchmark harness (Phase 6).

Evaluates all targets across five matched experimental conditions under
identical seeds, byte-disjoint splits, process limits, and budgets:

1. ``arm_a`` — Single-agent one-shot baseline (Arm A)
2. ``arm_b`` — Fixed iterative counterexample loop (Arm B)
3. ``arm_c`` — Ledger-mediated Analyst -> Spec -> Implementer (Arm C)
4. ``arm_d_without_ctap`` — Exploratory multi-agent Arm D with ``ctap_enabled=False``
5. ``arm_d_with_ctap`` — Exploratory multi-agent Arm D with ``ctap_enabled=True``

Supports ``--resume`` (skipping already-completed and ``verify_artifacts``-valid
cells so interrupted live-API runs never waste quota) and ``--deep-re``
(Round-0 SHA-256-cached deep RE pre-analysis).  Reports strictly separate
**Engineering Correctness** from **Empirical Observations** and label ``mock``
runs as ``NON-EXPERIMENTAL`` vs real LLM runs as ``EXPERIMENTAL``.
"""

from __future__ import annotations

import copy
import json
import shutil
import statistics
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .agent_runtime import (
    AGENT_MODE_DETERMINISTIC,
    AGENT_MODE_LLM,
    normalize_agent_mode,
)
from .arms import RESULT_BROKEN, RESULT_OK, RunContext, run_arm
from .backend import BackendBase
from .config import ExperimentConfig
from .evaluate import (
    evaluate_run,
    load_heldout_oracle_cache,
    save_heldout_oracle_cache,
)
from .generator import load_splits
from .ledger import Ledger
from .provenance import collect as collect_provenance
from .report import build_report
from .runner import (
    RUNS_ROOT,
    generate_splits,
    make_backend,
    verify_splits,
)
from .targets import DEFAULT_BIN_DIR, build_targets, load_oracle
from .verify import verify_artifacts, verify_benchmark_suite

BENCHMARK_SCHEMA_VERSION = "recon-benchmark-v1"

BENCHMARK_CONDITIONS: tuple[tuple[str, str, bool], ...] = (
    ("arm_a", "A", True),
    ("arm_b", "B", True),
    ("arm_c", "C", True),
    ("arm_d_without_ctap", "D", False),
    ("arm_d_with_ctap", "D", True),
)


def _clone_condition_config(
    base: ExperimentConfig, cond_name: str, arm_code: str
) -> ExperimentConfig:
    cloned = copy.deepcopy(base)
    cloned.experiment_id = cond_name
    cloned.arms = [arm_code]
    return cloned


def _summary_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "min": 0.0, "max": 0.0, "std": 0.0}
    mean_v = round(sum(values) / len(values), 3)
    std_v = round(statistics.pstdev(values), 3) if len(values) >= 2 else 0.0
    return {
        "mean": mean_v,
        "min": round(min(values), 3),
        "max": round(max(values), 3),
        "std": std_v,
    }


def _cell_tokens(res: dict[str, Any]) -> int:
    usage = res.get("usage") or {}
    core_pt = int(usage.get("prompt_tokens") or 0)
    core_ct = int(usage.get("completion_tokens") or 0)
    agent_usage = res.get("agent_llm_usage") or {}
    agent_tok = int(agent_usage.get("total_accepted_tokens") or 0)
    return core_pt + core_ct + agent_tok


def _is_cell_completed_and_valid(
    cfg_cond: ExperimentConfig,
    cond_dir: Path,
    tid: str,
    arm_code: str,
    rep: int,
) -> bool:
    cell_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
    res_path = cell_dir / "run_result.json"
    eval_path = cell_dir / "eval.json"
    if not res_path.is_file() or not eval_path.is_file():
        return False
    try:
        res = json.loads(res_path.read_text(encoding="utf-8"))
        ev = json.loads(eval_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if res.get("run_id") != f"{tid}_arm{arm_code}_rep{rep}":
        return False
    if res.get("status") not in (RESULT_OK, RESULT_BROKEN):
        return False
    fin = ev.get("final") or {}
    if fin.get("n") != cfg_cond.n_heldout:
        return False
    return isinstance(fin.get("agreement"), (int, float))


def _purge_incomplete_cell_artifacts(
    ledger: Ledger,
    cond_dir: Path,
    out_dir: Path,
    run_id: str,
) -> None:
    """Remove stale cell files and partial ledger rows before re-running a cell."""
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    for summary_name in ("eval_summary.json", "report.json", "report.md"):
        summary_path = cond_dir / summary_name
        if summary_path.is_file():
            summary_path.unlink()

    existing_tables = {
        row[0]
        for row in ledger.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    with ledger.conn:
        if "claim_revisions" in existing_tables and "claims" in existing_tables:
            ledger.conn.execute(
                "DELETE FROM claim_revisions WHERE claim_id IN "
                "(SELECT claim_id FROM claims WHERE run_id = ?)",
                (run_id,),
            )
        for table in (
            "agent_llm_calls",
            "action_reuse",
            "agent_action_proposals",
            "action_instances",
            "tournament_evaluations",
            "planner_decisions",
            "tool_invocations",
            "compile_events",
            "model_calls",
            "counterexamples",
            "claims",
            "observations",
            "runs",
        ):
            if table in existing_tables:
                ledger.conn.execute(
                    f"DELETE FROM {table} WHERE run_id = ?",
                    (run_id,),
                )


def _collect_condition_metrics(
    cfg_cond: ExperimentConfig,
    cond_dir: Path,
    cond_name: str,
    arm_code: str,
    ctap_enabled: bool,
    verify_res: dict[str, Any],
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    by_target: dict[str, list[dict[str, Any]]] = {tid: [] for tid in cfg_cond.targets}

    for tid in cfg_cond.targets:
        for rep in range(cfg_cond.repetitions):
            cell_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
            res = json.loads((cell_dir / "run_result.json").read_text(encoding="utf-8"))
            ev = json.loads((cell_dir / "eval.json").read_text(encoding="utf-8"))
            fin_ag = float((ev.get("final") or {}).get("agreement") or 0.0)
            core_calls = int(res.get("model_calls") or 0)
            agent_usage = res.get("agent_llm_usage") or {}
            agent_calls = int(agent_usage.get("total_calls") or 0)
            tokens = _cell_tokens(res)
            props = res.get("agent_proposals") or []
            reuses = res.get("authorized_reuses") or []
            cross_props = sum(
                1
                for p in props
                if p.get("source") == "cross_agent"
                or p.get("creator_agent_id") != p.get("agent_id")
            )
            cross_reuses = sum(
                1
                for r in reuses
                if r.get("source") == "cross_agent"
                or r.get("creator_agent_id") != r.get("adopter_agent_id")
            )
            row = {
                "run_id": res.get("run_id"),
                "target_id": tid,
                "rep": rep,
                "status": res.get("status"),
                "outcome": res.get("outcome"),
                "final_compiles": bool(res.get("final_candidate_compiles")),
                "final_agreement_pp": round(fin_ag, 3),
                "core_model_calls": core_calls,
                "agent_llm_calls": agent_calls,
                "total_llm_calls": core_calls + agent_calls,
                "total_tokens": tokens,
                "cross_agent_proposals": cross_props,
                "cross_agent_authorized_reuses": cross_reuses,
                "deep_re_available": bool((res.get("deep_re_summary") or {}).get("available")),
                "deep_re_cached": bool((res.get("deep_re_summary") or {}).get("cached")),
            }
            rows.append(row)
            by_target[tid].append(row)

    per_target_agg: dict[str, dict[str, Any]] = {}
    for tid, trows in by_target.items():
        stats = _summary_stats([r["final_agreement_pp"] for r in trows])
        per_target_agg[tid] = {
            **stats,
            "n_cells": len(trows),
            "total_llm_calls": sum(r["total_llm_calls"] for r in trows),
            "total_tokens": sum(r["total_tokens"] for r in trows),
            "cross_agent_proposals": sum(r["cross_agent_proposals"] for r in trows),
            "cross_agent_authorized_reuses": sum(
                r["cross_agent_authorized_reuses"] for r in trows
            ),
        }

    overall_stats = _summary_stats([r["final_agreement_pp"] for r in rows])
    return {
        "condition": cond_name,
        "arm": arm_code,
        "ctap_enabled": ctap_enabled if arm_code == "D" else None,
        "verify_ok": bool(verify_res["ok"]),
        "verify_errors": list(verify_res["errors"]),
        "n_cells": len(rows),
        "agreement_pp": overall_stats,
        "core_model_calls": sum(r["core_model_calls"] for r in rows),
        "agent_llm_calls": sum(r["agent_llm_calls"] for r in rows),
        "total_llm_calls": sum(r["total_llm_calls"] for r in rows),
        "total_tokens": sum(r["total_tokens"] for r in rows),
        "cross_agent_proposals": sum(r["cross_agent_proposals"] for r in rows),
        "cross_agent_authorized_reuses": sum(
            r["cross_agent_authorized_reuses"] for r in rows
        ),
        "per_target": per_target_agg,
        "cells": rows,
    }


def render_benchmark_markdown(report: dict[str, Any]) -> str:
    """Render 5-condition benchmark JSON into structured Markdown."""
    eng = report["engineering_correctness"]
    emp = report["empirical_observations"]
    ctrl = report["controlled_constants"]
    conds = emp["conditions"]
    deltas = emp["paired_deltas"]

    lines = [
        f"# 5-Condition Empirical Benchmark Report (`{report['benchmark_id']}`)",
        "",
        f"- **Schema:** `{report['schema_version']}`",
        f"- **Evidence Tier:** `{report['evidence_tier']}`",
        f"- **Experimental Backend:** `{report['experimental']}`",
        f"- **Agent Policy Mode (Arm D):** `{ctrl['agent_mode']}`",
        f"- **Deep RE Pre-Analysis (`--deep-re`):** `{ctrl['deep_re']}`",
        f"- **Targets ({len(ctrl['targets'])}):** `{', '.join(ctrl['targets'])}` (`repetitions={ctrl['repetitions']}`)",
        "",
        "## 1. Engineering Correctness & Suite Verification",
        "",
        f"- **`verify_benchmark_suite`:** `{'PASS' if eng['ok'] else 'FAIL'}`",
        f"- **All 5 Conditions Verified (`verify_artifacts`):** `{eng['all_conditions_verify_ok']}`",
        f"- **Identical Budgets & Disjoint Splits:** `{eng['budgets_and_splits_matched']}`",
        f"- **Zero Cross-Agent Adoptions (`arm_d_without_ctap`):** `{eng['zero_cross_agent_when_disabled']}`",
        f"- **Zero `TERMINATE` in CTAP Pool:** `{eng['no_terminate_in_pool']}`",
        f"- **Zero `planner` LLM Calls (Arm D):** `{eng['no_planner_llm_calls']}`",
        "",
        "## 2. Empirical Observations (5 Conditions)",
        "",
        f"> **Notice:** {emp['interpretation_notice']}",
        "",
        "| Condition | Mean pp | Min pp | Max pp | Std pp | Total LLM Calls | Total Tokens | Cross-Agent Proposals | Cross-Agent Reuses | Verify |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    for cond_name, _arm, _ctap in BENCHMARK_CONDITIONS:
        c = conds[cond_name]
        ag = c["agreement_pp"]
        vlabel = "OK" if c["verify_ok"] else "FAIL"
        lines.append(
            f"| `{cond_name}` | {ag['mean']:.3f} | {ag['min']:.3f} | {ag['max']:.3f} | "
            f"{ag['std']:.3f} | {c['total_llm_calls']} | {c['total_tokens']} | "
            f"{c['cross_agent_proposals']} | {c['cross_agent_authorized_reuses']} | {vlabel} |"
        )

    lines.extend(
        [
            "",
            "### Paired Deltas (Overall Mean pp)",
            "",
            f"- **`arm_d_with_ctap - arm_d_without_ctap`:** `{deltas['arm_d_with_ctap_minus_without_ctap_pp']:+.3f} pp`",
            f"- **`arm_d_with_ctap - arm_c`:** `{deltas['arm_d_with_ctap_minus_arm_c_pp']:+.3f} pp`",
            "",
            "### Per-Target Breakdown (Mean Held-Out pp)",
            "",
            "| Target | `arm_a` | `arm_b` | `arm_c` | `arm_d_without_ctap` | `arm_d_with_ctap` | `D+CTAP - D-noCTAP` | `D+CTAP - C` |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for tid in ctrl["targets"]:
        a_pp = conds["arm_a"]["per_target"][tid]["mean"]
        b_pp = conds["arm_b"]["per_target"][tid]["mean"]
        c_pp = conds["arm_c"]["per_target"][tid]["mean"]
        d0_pp = conds["arm_d_without_ctap"]["per_target"][tid]["mean"]
        d1_pp = conds["arm_d_with_ctap"]["per_target"][tid]["mean"]
        td = emp["per_target_deltas"][tid]
        lines.append(
            f"| `{tid}` | {a_pp:.3f} | {b_pp:.3f} | {c_pp:.3f} | "
            f"{d0_pp:.3f} | {d1_pp:.3f} | "
            f"{td['arm_d_with_ctap_minus_without_ctap_pp']:+.3f} | "
            f"{td['arm_d_with_ctap_minus_arm_c_pp']:+.3f} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_full_benchmark(
    cfg: ExperimentConfig,
    runs_root: Path | None = None,
    *,
    backend_factory: Callable[[ExperimentConfig], BackendBase] | None = None,
    ensure_built: bool = True,
    progress: bool = True,
    agent_mode: str = AGENT_MODE_DETERMINISTIC,
    deep_re: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Execute or resume the 5-condition benchmark across all configured targets/reps."""
    effective_agent_mode = normalize_agent_mode(agent_mode)
    benchmark_root = (
        Path(runs_root)
        if runs_root is not None
        else (RUNS_ROOT / f"{cfg.experiment_id}_benchmark")
    )
    benchmark_root.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    target_info = build_targets(DEFAULT_BIN_DIR) if ensure_built else None
    provenance = collect_provenance(target_info)

    shared_splits = benchmark_root / "shared_splits"
    need_splits = not resume or any(
        not (shared_splits / f"{tid}.manifest.json").is_file()
        for tid in cfg.targets
    )
    if need_splits:
        generate_splits(cfg, shared_splits, cfg.targets)
    disjoint_map = verify_splits(cfg, shared_splits)
    if not all(disjoint_map.values()):
        raise RuntimeError(
            f"shared benchmark splits failed disjointness check: {disjoint_map}"
        )

    re_cache_dir = benchmark_root / "re_cache"
    factory = backend_factory or make_backend
    backend_sample = factory(cfg)
    is_experimental = bool(backend_sample.experimental)

    condition_summaries: dict[str, dict[str, Any]] = {}
    verify_results: dict[str, dict[str, Any]] = {}
    skipped_cells = 0
    executed_cells = 0

    for cond_name, arm_code, ctap_enabled in BENCHMARK_CONDITIONS:
        cfg_cond = _clone_condition_config(cfg, cond_name, arm_code)
        cond_dir = benchmark_root / cond_name
        cond_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(shared_splits, cond_dir / "splits", dirs_exist_ok=True)

        exp_cfg_path = cond_dir / "experiment_config.json"
        if not (resume and exp_cfg_path.is_file()):
            exp_cfg_path.write_text(
                json.dumps(
                    {**cfg_cond.to_dict(redact=True), "provenance": provenance},
                    indent=2,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            cond_prov = provenance
        else:
            try:
                existing_exp_cfg = json.loads(exp_cfg_path.read_text(encoding="utf-8"))
                cond_prov = existing_exp_cfg.get("provenance") or provenance
            except (OSError, ValueError):
                cond_prov = provenance

        backend = factory(cfg_cond)
        ledger = Ledger(str(cond_dir / "ledger.sqlite"))
        cond_started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        run_ids: list[str] = []
        try:
            for tid in cfg_cond.targets:
                oracle = load_oracle(tid, cfg_cond.process, DEFAULT_BIN_DIR)
                initial = load_splits(cond_dir / "splits", tid, "initial")
                refinement = load_splits(cond_dir / "splits", tid, "refinement")
                for rep in range(cfg_cond.repetitions):
                    run_id = f"{tid}_arm{arm_code}_rep{rep}"
                    run_ids.append(run_id)
                    out_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
                    if resume and _is_cell_completed_and_valid(
                        cfg_cond, cond_dir, tid, arm_code, rep
                    ):
                        skipped_cells += 1
                        if progress:
                            print(f"[resume] {cond_name}/{run_id} (skipped)", flush=True)
                        continue
                    _purge_incomplete_cell_artifacts(ledger, cond_dir, out_dir, run_id)
                    out_dir.mkdir(parents=True, exist_ok=True)
                    ctx = RunContext(
                        config=cfg_cond,
                        ledger=ledger,
                        backend=backend,
                        oracle=oracle,
                        target_id=tid,
                        arm=arm_code,
                        rep=rep,
                        seed=cfg_cond.model_seed + rep * 1000,
                        run_id=run_id,
                        out_dir=out_dir,
                        initial=initial,
                        refinement=refinement,
                        provenance=cond_prov,
                        ctap_enabled=ctap_enabled,
                        agent_mode=effective_agent_mode if arm_code == "D" else AGENT_MODE_DETERMINISTIC,
                        deep_re=bool(deep_re and arm_code == "D"),
                        deep_re_cache_dir=re_cache_dir,
                    )
                    if progress:
                        print(f"[bench] {cond_name}/{run_id} ...", flush=True)
                    res = run_arm(ctx)
                    executed_cells += 1
                    if progress:
                        print(
                            f"[bench] {cond_name}/{run_id} -> {res['status']} "
                            f"(calls={res['model_calls']}, cex={res['counterexamples_recorded']})",
                            flush=True,
                        )
        finally:
            ledger.close()

        cond_summary = {
            "experiment_id": cfg_cond.experiment_id,
            "started_at": cond_started,
            "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "backend": backend.describe(),
            "experimental": bool(backend.experimental),
            "n_runs": len(run_ids),
            "runs": run_ids,
            "runs_root": str(cond_dir),
        }
        (cond_dir / "experiment_summary.json").write_text(
            json.dumps(cond_summary, indent=2, sort_keys=True), encoding="utf-8"
        )

        # Held-out evaluation: evaluate only un-evaluated cells on --resume
        cache_dir = cond_dir / "eval_cache"
        eval_summary: dict[str, Any] = {}
        for tid in cfg_cond.targets:
            oracle = load_oracle(tid, cfg_cond.process, DEFAULT_BIN_DIR)
            heldout = load_splits(cond_dir / "splits", tid, "heldout")
            cache = load_heldout_oracle_cache(cache_dir, tid, heldout) or {}
            exec_counter = {"oracle": 0, "candidate": 0}
            for rep in range(cfg_cond.repetitions):
                run_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
                eval_file = run_dir / "eval.json"
                if resume and eval_file.is_file() and _is_cell_completed_and_valid(
                    cfg_cond, cond_dir, tid, arm_code, rep
                ):
                    ev_res = json.loads(eval_file.read_text(encoding="utf-8"))
                else:
                    ev_res = evaluate_run(
                        run_dir,
                        oracle,
                        heldout,
                        cfg_cond.process,
                        cache=cache,
                        exec_counter=exec_counter,
                    )
                eval_summary[f"{tid}/arm{arm_code}_rep{rep}"] = {
                    "target": tid,
                    **ev_res,
                }
            if cache:
                save_heldout_oracle_cache(cache_dir, tid, cache)
        (cond_dir / "eval_summary.json").write_text(
            json.dumps(eval_summary, indent=2, sort_keys=True), encoding="utf-8"
        )

        build_report(cfg_cond, cond_dir)
        vres = verify_artifacts(cfg_cond, cond_dir)
        verify_results[cond_name] = vres
        condition_summaries[cond_name] = _collect_condition_metrics(
            cfg_cond, cond_dir, cond_name, arm_code, ctap_enabled, vres
        )

    # Suite-level verification (independent audit across all 5 conditions)
    suite_check = verify_benchmark_suite(benchmark_root, expected_cfg=cfg)

    d1 = condition_summaries["arm_d_with_ctap"]
    d0 = condition_summaries["arm_d_without_ctap"]
    c_cond = condition_summaries["arm_c"]

    overall_deltas = {
        "arm_d_with_ctap_minus_without_ctap_pp": round(
            d1["agreement_pp"]["mean"] - d0["agreement_pp"]["mean"], 3
        ),
        "arm_d_with_ctap_minus_arm_c_pp": round(
            d1["agreement_pp"]["mean"] - c_cond["agreement_pp"]["mean"], 3
        ),
    }
    per_target_deltas: dict[str, dict[str, float]] = {}
    for tid in cfg.targets:
        per_target_deltas[tid] = {
            "arm_d_with_ctap_minus_without_ctap_pp": round(
                d1["per_target"][tid]["mean"] - d0["per_target"][tid]["mean"], 3
            ),
            "arm_d_with_ctap_minus_arm_c_pp": round(
                d1["per_target"][tid]["mean"] - c_cond["per_target"][tid]["mean"], 3
            ),
        }

    small_sample = len(cfg.targets) < 3 or cfg.repetitions < 3
    if not is_experimental:
        evidence_tier = (
            "NON-EXPERIMENTAL (mock backend - pipeline/invariant verification only)"
        )
        notice = (
            "NON-EXPERIMENTAL mock-backend execution. Results validate pipeline "
            "correctness, resumability, and CTAP invariants only — NOT empirical LLM performance."
        )
    elif effective_agent_mode == AGENT_MODE_LLM:
        evidence_tier = "EXPERIMENTAL (real LLM backend)"
        caveat = (
            f" Sample-size caveat: targets={len(cfg.targets)}, reps={cfg.repetitions} "
            "(<3); treat as small-sample exploratory observation only."
            if small_sample
            else ""
        )
        notice = (
            "Experimental live-model 5-condition benchmark (agent_mode=llm). "
            "Interpret deltas solely over the evaluated targets and repetitions."
            + caveat
        )
    else:
        evidence_tier = "EXPERIMENTAL (real LLM backend - deterministic agent policies)"
        caveat = (
            f" Sample-size caveat: targets={len(cfg.targets)}, reps={cfg.repetitions} "
            "(<3); treat as small-sample exploratory observation only."
            if small_sample
            else ""
        )
        notice = (
            "Experimental live-model 5-condition benchmark (agent_mode=deterministic). "
            "Interpret deltas solely over the evaluated targets and repetitions."
            + caveat
        )

    report: dict[str, Any] = {
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "benchmark_id": benchmark_root.name,
        "started_at": started,
        "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "benchmark_root": str(benchmark_root),
        "exploratory": True,
        "experimental": is_experimental,
        "evidence_tier": evidence_tier,
        "backend": backend_sample.describe(),
        "resume_stats": {
            "resume_enabled": bool(resume),
            "executed_cells": executed_cells,
            "skipped_cells": skipped_cells,
        },
        "controlled_constants": {
            "conditions": [c[0] for c in BENCHMARK_CONDITIONS],
            "targets": list(cfg.targets),
            "repetitions": int(cfg.repetitions),
            "agent_mode": effective_agent_mode,
            "deep_re": bool(deep_re),
            "generator_seed": int(cfg.generator_seed),
            "model_seed": int(cfg.model_seed),
            "splits": {
                "n_initial": int(cfg.n_initial),
                "n_refinement": int(cfg.n_refinement),
                "n_heldout": int(cfg.n_heldout),
                "disjoint_by_target": disjoint_map,
            },
            "budgets": {
                "rounds_max": int(cfg.budgets.rounds_max),
                "counterexamples_per_round": int(cfg.budgets.counterexamples_per_round),
                "model_calls_max_per_run": int(cfg.budgets.model_calls_max_per_run),
                "wall_clock_max_s_per_run": float(cfg.budgets.wall_clock_max_s_per_run),
                "oracle_exec_max_per_run": int(cfg.budgets.oracle_exec_max_per_run),
                "candidate_exec_max_per_run": int(cfg.budgets.candidate_exec_max_per_run),
            },
        },
        "engineering_correctness": suite_check,
        "empirical_observations": {
            "experimental": is_experimental,
            "interpretation_notice": notice,
            "conditions": condition_summaries,
            "paired_deltas": overall_deltas,
            "per_target_deltas": per_target_deltas,
        },
    }

    (benchmark_root / "benchmark_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
    )
    (benchmark_root / "benchmark_report.md").write_text(
        render_benchmark_markdown(report), encoding="utf-8"
    )
    return report
