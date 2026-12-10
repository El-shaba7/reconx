"""Controlled CTAP ablation harness (Arm D without CTAP vs Arm D with CTAP).

Executes paired exploratory Arm D experiments under strictly matched conditions:
- identical 5 deterministic agents (``DEFAULT_AGENT_IDS``) and local policies,
- identical targets, repetitions, seeds, and byte-identical frozen input splits,
- identical process limits, collective call/execution/time budgets, and
  ``AgentBudgetPolicy`` bounds,
- identical neutral ``arbitrate_agent_proposals`` Planner arbitration (zero
  ``planner`` LLM calls in either condition).

Only one independent variable changes between the paired runs:
- ``without_ctap`` (``ctap_enabled=False``): each agent only evaluates, adopts,
  and proposes action instances it created itself (zero cross-agent pool
  visibility or adoption).
- ``with_ctap`` (``ctap_enabled=True``): agents evaluate all eligible
  current-run CTAP pool instances across active agents, enabling cross-agent
  adoption and authorized reuse.

Reports strictly separate **Engineering Correctness** (artifact verification,
ledger parity, invariant compliance) from **Empirical Observations** (agreement,
budget consumption, adoption/reuse counts, paired deltas) and explicitly label
``mock`` backend runs as ``NON-EXPERIMENTAL``.
"""

from __future__ import annotations

import copy
import json
import shutil
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .agent_runtime import (
    AGENT_MODE_DETERMINISTIC,
    AGENT_MODE_LLM,
    DEFAULT_AGENT_IDS,
    normalize_agent_mode,
)
from .backend import BackendBase
from .config import ExperimentConfig
from .evaluate import evaluate_experiment
from .report import build_report
from .runner import (
    RUNS_ROOT,
    generate_splits,
    make_backend,
    run_experiment,
    verify_splits,
)
from .targets import DEFAULT_BIN_DIR, build_targets
from .verify import verify_artifacts

ABLATION_SCHEMA_VERSION = "recon-ctap-ablation-v1"


def _clone_arm_d_config(base: ExperimentConfig, exp_id: str) -> ExperimentConfig:
    cloned = copy.deepcopy(base)
    cloned.experiment_id = exp_id
    cloned.arms = ["D"]
    return cloned


def _check_ledger_roles_and_pool(exp_dir: Path) -> dict[str, Any]:
    ledger_path = exp_dir / "ledger.sqlite"
    if not ledger_path.is_file():
        return {
            "ledger_present": False,
            "planner_llm_calls": -1,
            "terminate_instances": -1,
        }
    conn = sqlite3.connect(str(ledger_path))
    try:
        planner_calls = int(
            conn.execute(
                "SELECT COUNT(*) FROM model_calls WHERE role = 'planner'"
            ).fetchone()[0]
        )
        terminate_insts = int(
            conn.execute(
                "SELECT COUNT(*) FROM action_instances WHERE action_type = 'TERMINATE'"
            ).fetchone()[0]
        )
    finally:
        conn.close()
    return {
        "ledger_present": True,
        "planner_llm_calls": planner_calls,
        "terminate_instances": terminate_insts,
    }


def _collect_condition_cells(
    cfg: ExperimentConfig, exp_dir: Path
) -> tuple[dict[tuple[str, int], dict[str, Any]], dict[str, Any]]:
    cells: dict[tuple[str, int], dict[str, Any]] = {}
    total_calls = 0
    total_oracle = 0
    total_cand = 0
    total_instances = 0
    total_proposals = 0
    cross_proposals = 0
    own_proposals = 0
    total_reuses = 0
    cross_reuses = 0
    own_reuses = 0
    total_executions = 0
    guard_overrides = 0
    final_agreements: list[float] = []
    initial_agreements: list[float] = []

    for tid in cfg.targets:
        for rep in range(cfg.repetitions):
            run_dir = exp_dir / tid / f"armD_rep{rep}"
            res = json.loads((run_dir / "run_result.json").read_text(encoding="utf-8"))
            ev = json.loads((run_dir / "eval.json").read_text(encoding="utf-8"))

            props = res.get("agent_proposals") or []
            reuses = res.get("authorized_reuses") or []
            insts = res.get("action_instances") or []
            execs = res.get("executions") or []
            plans = res.get("planner_decisions") or []

            c_props = sum(
                1
                for p in props
                if p.get("source") == "cross_agent"
                or p.get("creator_agent_id") != p.get("agent_id")
            )
            o_props = len(props) - c_props
            c_reuses = sum(
                1
                for r in reuses
                if r.get("source") == "cross_agent"
                or r.get("creator_agent_id") != r.get("adopter_agent_id")
            )
            o_reuses = len(reuses) - c_reuses
            g_over = sum(1 for d in plans if d.get("source") == "guard_override")

            fin_ag = float((ev.get("final") or {}).get("agreement") or 0.0)
            init_block = ev.get("initial")
            init_ag = (
                float(init_block["agreement"])
                if isinstance(init_block, dict) and init_block.get("agreement") is not None
                else 0.0
            )

            final_agreements.append(fin_ag)
            initial_agreements.append(init_ag)
            total_calls += int(res.get("model_calls") or 0)
            total_oracle += int(res.get("oracle_execs") or 0)
            total_cand += int(res.get("candidate_execs") or 0)
            total_instances += len(insts)
            total_proposals += len(props)
            cross_proposals += c_props
            own_proposals += o_props
            total_reuses += len(reuses)
            cross_reuses += c_reuses
            own_reuses += o_reuses
            total_executions += len(execs)
            guard_overrides += g_over

            agent_usage = res.get("agent_llm_usage") or {}
            agent_calls = int(agent_usage.get("total_calls") or 0)
            agent_tokens = int(agent_usage.get("total_accepted_tokens") or 0)

            cells[(tid, rep)] = {
                "run_id": res["run_id"],
                "target_id": tid,
                "rep": rep,
                "ctap_enabled": res.get("ctap_enabled"),
                "agent_mode": res.get("agent_mode"),
                "status": res.get("status"),
                "outcome": res.get("outcome"),
                "final_compiles": bool(res.get("final_candidate_compiles")),
                "initial_agreement_pp": round(init_ag, 3),
                "final_agreement_pp": round(fin_ag, 3),
                "model_calls": int(res.get("model_calls") or 0),
                "agent_llm_calls": agent_calls,
                "agent_llm_tokens": agent_tokens,
                "oracle_execs": int(res.get("oracle_execs") or 0),
                "candidate_execs": int(res.get("candidate_execs") or 0),
                "rounds_used": int(res.get("rounds_used") or 0),
                "action_instances": len(insts),
                "proposals": len(props),
                "own_proposals": o_props,
                "cross_agent_proposals": c_props,
                "authorized_reuses": len(reuses),
                "own_authorized_reuses": o_reuses,
                "cross_agent_authorized_reuses": c_reuses,
                "executions": len(execs),
                "guard_overrides": g_over,
                "stop_reason": res.get("stop_reason"),
            }

    n = len(cells)
    total_agent_calls = sum(c["agent_llm_calls"] for c in cells.values())
    total_agent_tokens = sum(c["agent_llm_tokens"] for c in cells.values())
    agg = {
        "n_cells": n,
        "mean_initial_agreement_pp": round(sum(initial_agreements) / n, 3) if n else 0.0,
        "mean_final_agreement_pp": round(sum(final_agreements) / n, 3) if n else 0.0,
        "total_model_calls": total_calls,
        "total_agent_llm_calls": total_agent_calls,
        "total_agent_llm_tokens": total_agent_tokens,
        "total_oracle_execs": total_oracle,
        "total_candidate_execs": total_cand,
        "total_action_instances": total_instances,
        "total_proposals": total_proposals,
        "own_proposals": own_proposals,
        "cross_agent_proposals": cross_proposals,
        "total_authorized_reuses": total_reuses,
        "own_authorized_reuses": own_reuses,
        "cross_agent_authorized_reuses": cross_reuses,
        "total_executions": total_executions,
        "guard_overrides": guard_overrides,
    }
    return cells, agg


def render_ablation_markdown(report: dict[str, Any]) -> str:
    """Render a human-readable Markdown report strictly separating correctness vs observations."""
    eng = report["engineering_correctness"]
    emp = report["empirical_observations"]
    cond_no = emp["conditions"]["without_ctap"]
    cond_yes = emp["conditions"]["with_ctap"]
    delta = emp["aggregate_delta_with_minus_without"]
    ctrl = report["controlled_constants"]

    lines = [
        f"# Controlled CTAP Ablation Report (`{report['experiment_id']}`)",
        "",
        f"- **Schema:** `{report['schema_version']}`",
        "- **Protocol Status:** Exploratory Arm D ablation (frozen pre-registered A/B/C baseline untouched)",
        f"- **Evidence Tier:** `{report['evidence_tier']}`",
        f"- **Experimental Backend:** `{report['experimental']}`",
        f"- **Agent Policy Mode:** `{ctrl.get('agent_mode', AGENT_MODE_DETERMINISTIC)}`",
        f"- **Targets:** `{', '.join(ctrl['targets'])}` (`repetitions={ctrl['repetitions']}`)",
        f"- **Controlled Agents ({ctrl['agent_count']}):** `{', '.join(ctrl['agents'])}`",
        "",
        "## 1. Engineering Correctness & Invariant Verification",
        "",
        f"- **Overall Engineering Check:** `{'PASS' if eng['ok'] else 'FAIL'}`",
        (
            f"- **`without_ctap` `verify_artifacts`:** "
            f"`{'OK' if eng['without_ctap_verify_ok'] else 'FAILED'}` "
            f"(errors={len(eng['without_ctap_verify_errors'])})"
        ),
        (
            f"- **`with_ctap` `verify_artifacts`:** "
            f"`{'OK' if eng['with_ctap_verify_ok'] else 'FAILED'}` "
            f"(errors={len(eng['with_ctap_verify_errors'])})"
        ),
        f"- **Shared Splits Disjoint & Byte-Identical:** `{eng['splits_disjoint_and_identical']}`",
        f"- **Equal Planned Cell Counts:** `{eng['equal_cell_counts']}`",
        (
            "- **Zero Cross-Agent Proposals When Disabled (`ctap_enabled=False`):** "
            f"`{eng['zero_cross_agent_proposals_when_disabled']}`"
        ),
        (
            "- **Zero Cross-Agent Authorized Reuses When Disabled (`ctap_enabled=False`):** "
            f"`{eng['zero_cross_agent_reuses_when_disabled']}`"
        ),
        f"- **Zero `TERMINATE` Instances Published in CTAP Pool:** `{eng['no_terminate_in_pool']}`",
        f"- **Zero `planner` LLM Calls:** `{eng['no_planner_llm_calls']}`",
        "",
        "## 2. Empirical Observations (Paired Conditions)",
        "",
        f"> **Notice:** {emp['interpretation_notice']}",
        "",
        "| Metric | Without CTAP (`ctap_enabled=False`) | With CTAP (`ctap_enabled=True`) | Delta (`with - without`) |",
        "| --- | ---: | ---: | ---: |",
        f"| Cells evaluated | {cond_no['n_cells']} | {cond_yes['n_cells']} | 0 |",
        (
            f"| Mean held-out final agreement (pp) | {cond_no['mean_final_agreement_pp']:.3f} | "
            f"{cond_yes['mean_final_agreement_pp']:.3f} | {delta['mean_final_agreement_pp_delta']:+.3f} |"
        ),
        (
            f"| Total model calls | {cond_no['total_model_calls']} | "
            f"{cond_yes['total_model_calls']} | {delta['total_model_calls_delta']:+d} |"
        ),
        (
            f"| Total oracle executions | {cond_no['total_oracle_execs']} | "
            f"{cond_yes['total_oracle_execs']} | {delta['total_oracle_execs_delta']:+d} |"
        ),
        (
            f"| Total candidate executions | {cond_no['total_candidate_execs']} | "
            f"{cond_yes['total_candidate_execs']} | {delta['total_candidate_execs_delta']:+d} |"
        ),
        (
            f"| Total action instances published | {cond_no['total_action_instances']} | "
            f"{cond_yes['total_action_instances']} | {delta['total_action_instances_delta']:+d} |"
        ),
        (
            f"| Total agent proposals | {cond_no['total_proposals']} | "
            f"{cond_yes['total_proposals']} | {delta['total_proposals_delta']:+d} |"
        ),
        (
            f"| Cross-agent proposals | {cond_no['cross_agent_proposals']} | "
            f"{cond_yes['cross_agent_proposals']} | {delta['cross_agent_proposals_delta']:+d} |"
        ),
        (
            f"| Total authorized reuses | {cond_no['total_authorized_reuses']} | "
            f"{cond_yes['total_authorized_reuses']} | {delta['total_authorized_reuses_delta']:+d} |"
        ),
        (
            f"| Cross-agent authorized reuses | {cond_no['cross_agent_authorized_reuses']} | "
            f"{cond_yes['cross_agent_authorized_reuses']} | {delta['cross_agent_authorized_reuses_delta']:+d} |"
        ),
        "",
        "## 3. Per-Cell Paired Breakdown",
        "",
        "| Target | Rep | Final pp (No CTAP) | Final pp (With CTAP) | Delta pp | Calls (No / With) | Cross-Agent Proposals (No / With) | Cross-Agent Reuses (No / With) |",
        "| --- | ---: | ---: | ---: | ---: | :---: | :---: | :---: |",
    ]
    for pair in emp["paired_cells"]:
        w0 = pair["without_ctap"]
        w1 = pair["with_ctap"]
        d = pair["delta_with_minus_without"]
        lines.append(
            f"| `{pair['target_id']}` | {pair['rep']} | "
            f"{w0['final_agreement_pp']:.3f} | {w1['final_agreement_pp']:.3f} | "
            f"{d['final_agreement_pp']:+.3f} | "
            f"{w0['model_calls']} / {w1['model_calls']} | "
            f"{w0['cross_agent_proposals']} / {w1['cross_agent_proposals']} | "
            f"{w0['cross_agent_authorized_reuses']} / {w1['cross_agent_authorized_reuses']} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_ctap_ablation(
    cfg: ExperimentConfig,
    runs_root: Path | None = None,
    *,
    backend_factory: Callable[[ExperimentConfig], BackendBase] | None = None,
    ensure_built: bool = True,
    progress: bool = True,
    agent_mode: str = AGENT_MODE_DETERMINISTIC,
    deep_re: bool = False,
) -> dict[str, Any]:
    """Execute paired ``without_ctap`` and ``with_ctap`` Arm D experiments and write reports."""
    effective_agent_mode = normalize_agent_mode(agent_mode)
    base_root = Path(runs_root or RUNS_ROOT)
    ablation_id = f"{cfg.experiment_id}_ctap_ablation"
    ablation_root = base_root / ablation_id
    ablation_root.mkdir(parents=True, exist_ok=True)

    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if ensure_built:
        build_targets(DEFAULT_BIN_DIR)

    cfg_no = _clone_arm_d_config(cfg, "without_ctap")
    cfg_yes = _clone_arm_d_config(cfg, "with_ctap")

    shared_splits = ablation_root / "shared_splits"
    generate_splits(cfg_no, shared_splits, cfg_no.targets)
    disjoint_map = verify_splits(cfg_no, shared_splits)
    if not all(disjoint_map.values()):
        raise RuntimeError(f"shared ablation splits failed disjointness check: {disjoint_map}")

    no_dir = ablation_root / cfg_no.experiment_id
    yes_dir = ablation_root / cfg_yes.experiment_id
    shutil.copytree(shared_splits, no_dir / "splits", dirs_exist_ok=True)
    shutil.copytree(shared_splits, yes_dir / "splits", dirs_exist_ok=True)

    factory = backend_factory or make_backend
    backend_no = factory(cfg_no)
    backend_yes = factory(cfg_yes)

    re_cache_dir = ablation_root / "re_cache"
    run_experiment(
        cfg_no,
        ablation_root,
        backend=backend_no,
        splits_dir=no_dir / "splits",
        ensure_built=False,
        progress=progress,
        ctap_enabled=False,
        agent_mode=effective_agent_mode,
        deep_re=deep_re,
        deep_re_cache_dir=re_cache_dir,
    )
    evaluate_experiment(cfg_no, no_dir)
    build_report(cfg_no, no_dir)
    verify_no = verify_artifacts(cfg_no, no_dir)

    run_experiment(
        cfg_yes,
        ablation_root,
        backend=backend_yes,
        splits_dir=yes_dir / "splits",
        ensure_built=False,
        progress=progress,
        ctap_enabled=True,
        agent_mode=effective_agent_mode,
        deep_re=deep_re,
        deep_re_cache_dir=re_cache_dir,
    )
    evaluate_experiment(cfg_yes, yes_dir)
    build_report(cfg_yes, yes_dir)
    verify_yes = verify_artifacts(cfg_yes, yes_dir)

    cells_no, agg_no = _collect_condition_cells(cfg_no, no_dir)
    cells_yes, agg_yes = _collect_condition_cells(cfg_yes, yes_dir)
    ledger_no = _check_ledger_roles_and_pool(no_dir)
    ledger_yes = _check_ledger_roles_and_pool(yes_dir)

    expected_n = len(cfg_no.targets) * cfg_no.repetitions
    equal_cells = len(cells_no) == expected_n and len(cells_yes) == expected_n
    zero_cross_props = agg_no["cross_agent_proposals"] == 0
    zero_cross_reuses = agg_no["cross_agent_authorized_reuses"] == 0
    no_terminate = (
        ledger_no["ledger_present"]
        and ledger_yes["ledger_present"]
        and ledger_no["terminate_instances"] == 0
        and ledger_yes["terminate_instances"] == 0
    )
    no_planner_llm = (
        ledger_no["ledger_present"]
        and ledger_yes["ledger_present"]
        and ledger_no["planner_llm_calls"] == 0
        and ledger_yes["planner_llm_calls"] == 0
    )

    eng_ok = bool(
        verify_no["ok"]
        and verify_yes["ok"]
        and all(disjoint_map.values())
        and equal_cells
        and zero_cross_props
        and zero_cross_reuses
        and no_terminate
        and no_planner_llm
    )

    paired_cells: list[dict[str, Any]] = []
    for tid in cfg_no.targets:
        for rep in range(cfg_no.repetitions):
            c0 = cells_no[(tid, rep)]
            c1 = cells_yes[(tid, rep)]
            paired_cells.append(
                {
                    "target_id": tid,
                    "rep": rep,
                    "without_ctap": c0,
                    "with_ctap": c1,
                    "delta_with_minus_without": {
                        "final_agreement_pp": round(
                            c1["final_agreement_pp"] - c0["final_agreement_pp"], 3
                        ),
                        "model_calls": c1["model_calls"] - c0["model_calls"],
                        "oracle_execs": c1["oracle_execs"] - c0["oracle_execs"],
                        "candidate_execs": c1["candidate_execs"] - c0["candidate_execs"],
                        "cross_agent_proposals": (
                            c1["cross_agent_proposals"] - c0["cross_agent_proposals"]
                        ),
                        "cross_agent_authorized_reuses": (
                            c1["cross_agent_authorized_reuses"]
                            - c0["cross_agent_authorized_reuses"]
                        ),
                    },
                }
            )

    is_experimental = bool(backend_no.experimental and backend_yes.experimental)
    small_sample = len(cfg_no.targets) < 3 or cfg_no.repetitions < 3
    if not is_experimental:
        evidence_tier = (
            "NON-EXPERIMENTAL (mock backend - pipeline/invariant verification only)"
        )
        notice = (
            "NON-EXPERIMENTAL mock-backend execution. These figures verify pipeline "
            "determinism, budget accounting, and CTAP isolation invariants only; they are "
            "NOT empirical evidence of LLM reconstruction quality."
        )
    elif effective_agent_mode == AGENT_MODE_LLM:
        evidence_tier = "EXPERIMENTAL (real LLM backend)"
        caveat = (
            f" Sample-size caveat: targets={len(cfg_no.targets)}, reps={cfg_no.repetitions} "
            "(<3); treat as small-sample exploratory observation only."
            if small_sample
            else ""
        )
        notice = (
            "Experimental live-model paired observations (agent_mode=llm) on the configured cells. "
            "Interpret empirical deltas solely over the evaluated targets/repetitions."
            + caveat
        )
    else:
        evidence_tier = "EXPERIMENTAL (real LLM backend - deterministic agent policies)"
        caveat = (
            f" Sample-size caveat: targets={len(cfg_no.targets)}, reps={cfg_no.repetitions} "
            "(<3); treat as small-sample exploratory observation only."
            if small_sample
            else ""
        )
        notice = (
            "Experimental live-model paired observations (agent_mode=deterministic) on the configured cells. "
            "Interpret empirical deltas solely over the evaluated targets/repetitions."
            + caveat
        )

    report: dict[str, Any] = {
        "schema_version": ABLATION_SCHEMA_VERSION,
        "experiment_id": ablation_id,
        "started_at": started,
        "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "ablation_root": str(ablation_root),
        "exploratory": True,
        "experimental": is_experimental,
        "evidence_tier": evidence_tier,
        "backend": backend_yes.describe(),
        "controlled_constants": {
            "agents": list(DEFAULT_AGENT_IDS),
            "agent_count": len(DEFAULT_AGENT_IDS),
            "agent_mode": effective_agent_mode,
            "targets": list(cfg_no.targets),
            "repetitions": int(cfg_no.repetitions),
            "generator_seed": int(cfg_no.generator_seed),
            "model_seed": int(cfg_no.model_seed),
            "splits": {
                "n_initial": int(cfg_no.n_initial),
                "n_refinement": int(cfg_no.n_refinement),
                "n_heldout": int(cfg_no.n_heldout),
                "byte_identical_across_conditions": True,
                "disjoint_by_target": disjoint_map,
            },
            "budgets": {
                "rounds_max": int(cfg_no.budgets.rounds_max),
                "counterexamples_per_round": int(cfg_no.budgets.counterexamples_per_round),
                "model_calls_max_per_run": int(cfg_no.budgets.model_calls_max_per_run),
                "wall_clock_max_s_per_run": float(cfg_no.budgets.wall_clock_max_s_per_run),
                "oracle_exec_max_per_run": int(cfg_no.budgets.oracle_exec_max_per_run),
                "candidate_exec_max_per_run": int(cfg_no.budgets.candidate_exec_max_per_run),
            },
            "arbitration": "neutral deterministic arbitrate_agent_proposals (no planner LLM role)",
            "independent_variable": "ctap_enabled (False vs True)",
        },
        "engineering_correctness": {
            "ok": eng_ok,
            "without_ctap_verify_ok": bool(verify_no["ok"]),
            "with_ctap_verify_ok": bool(verify_yes["ok"]),
            "without_ctap_verify_errors": list(verify_no["errors"]),
            "with_ctap_verify_errors": list(verify_yes["errors"]),
            "splits_disjoint_and_identical": bool(all(disjoint_map.values())),
            "equal_cell_counts": equal_cells,
            "zero_cross_agent_proposals_when_disabled": zero_cross_props,
            "zero_cross_agent_reuses_when_disabled": zero_cross_reuses,
            "no_terminate_in_pool": no_terminate,
            "no_planner_llm_calls": no_planner_llm,
        },
        "empirical_observations": {
            "experimental": is_experimental,
            "interpretation_notice": notice,
            "conditions": {
                "without_ctap": agg_no,
                "with_ctap": agg_yes,
            },
            "aggregate_delta_with_minus_without": {
                "mean_final_agreement_pp_delta": round(
                    agg_yes["mean_final_agreement_pp"] - agg_no["mean_final_agreement_pp"], 3
                ),
                "total_model_calls_delta": (
                    agg_yes["total_model_calls"] - agg_no["total_model_calls"]
                ),
                "total_oracle_execs_delta": (
                    agg_yes["total_oracle_execs"] - agg_no["total_oracle_execs"]
                ),
                "total_candidate_execs_delta": (
                    agg_yes["total_candidate_execs"] - agg_no["total_candidate_execs"]
                ),
                "total_action_instances_delta": (
                    agg_yes["total_action_instances"] - agg_no["total_action_instances"]
                ),
                "total_proposals_delta": (
                    agg_yes["total_proposals"] - agg_no["total_proposals"]
                ),
                "cross_agent_proposals_delta": (
                    agg_yes["cross_agent_proposals"] - agg_no["cross_agent_proposals"]
                ),
                "total_authorized_reuses_delta": (
                    agg_yes["total_authorized_reuses"] - agg_no["total_authorized_reuses"]
                ),
                "cross_agent_authorized_reuses_delta": (
                    agg_yes["cross_agent_authorized_reuses"]
                    - agg_no["cross_agent_authorized_reuses"]
                ),
            },
            "paired_cells": paired_cells,
        },
    }

    json_path = ablation_root / "ablation_report.json"
    md_path = ablation_root / "ablation_report.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    md_path.write_text(render_ablation_markdown(report), encoding="utf-8")
    return report
