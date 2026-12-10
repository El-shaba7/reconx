"""Report generator: aggregate metrics + pre-registered go/no-go decision.

Pre-registered decision rules (pilot heuristics, documented in
docs/EXPERIMENT_DESIGN.md before any experimental run).  The primary analysis
is **intention-to-treat over all planned target x arm x replication cells**:
a cell with a terminal candidate contributes its *measured* held-out exact
agreement (0.0 if that candidate never compiled), and a cell with no
candidate at all (``NO_CANDIDATE``) contributes the *predefined* 0.0.  A
complete-case macro is reported as a secondary, non-verdict analysis.

Let macro_X = mean over targets of (mean over reps of final held-out exact
agreement of arm X), in percentage points, and paired target-wise wins.

1. INCONCLUSIVE if any planned cell is missing, duplicated, or unexpected, or
   any required artifact (run_result.json / eval.json) is missing or
   malformed, or any arm used the mock backend (NON-EXPERIMENTAL).
   A technical/model-call failure, a NO_CANDIDATE cell and a
   candidate_broken cell are NOT pipeline defects: they are legitimate
   ITT outcomes scored with the pre-registered value 0.0.
2. INCONCLUSIVE if any arm's per-rep macro agreement has std > 15pp
   (stability guard).
3. GO if macro_C - macro_A >= 10pp AND macro_C - macro_B >= 5pp AND C beats
   A on >= 3 of 5 targets (paired).
4. PARTIAL GO if macro_B - macro_A >= 10pp AND macro_C - macro_B < 5pp
   (counterexample feedback helps; Analyst mediation not justified).
5. NO-GO if macro_B - macro_A < 5pp AND macro_C - macro_A < 5pp.
6. Otherwise INCONCLUSIVE (ambiguous middle band).

``status="ok"`` is an execution record, never behavioural correctness; only
``eval.json`` final held-out agreement is the primary outcome.
"""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path
from typing import Any

from . import ALL_ARMS as ARMS
from .arms import RESULT_BROKEN, RESULT_BUDGET, RESULT_OK
from .config import ExperimentConfig
from .prompts import PROMPT_VERSION
from .verify import cell_id, expected_cells

_CELL_RE = re.compile(r"^arm([A-Za-z0-9]+)_rep(\d+)$")


def _load_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _final_metrics(ev: dict | None) -> dict[str, Any]:
    """Held-out exact-agreement detail for the final candidate.

    ``compiles``/``matches``/``n`` are copied verbatim from eval.json. The
    primary metric is untouched: an uncompilable candidate keeps agreement
    0.0, and we only report *why* that zero occurred.
    """
    fin = (ev or {}).get("final") or {}
    n = fin.get("n")
    matches = fin.get("matches")
    agreement = fin.get("agreement", 0.0)
    if matches is None and isinstance(n, int) and n > 0 and agreement is not None:
        matches = round(float(agreement) * n / 100.0)  # legacy artifacts
    return {
        "final_round": fin.get("round"),
        "final_matches": matches,
        "final_n": n,
        "final_agreement": agreement,
        "final_compiles": fin.get("compiles"),
        "initial_compiles": ((ev or {}).get("initial") or {}).get("compiles"),
    }


def _failure_suffix(res: dict[str, Any]) -> str:
    """Failure classification + model-call stage/round for one run."""
    cat = res.get("failure_category")
    out = f" ({cat})" if cat else ""
    mf = res.get("model_failure") or {}
    if mf:
        out += (f" [stage={mf.get('stage')} round={mf.get('round')}"
                f" call={mf.get('call_type')}"
                f" finish_reason={mf.get('finish_reason')}]")
    return out


def _budget_notes(res: dict[str, Any]) -> list[str]:
    return [str(n) for n in (res.get("notes") or [])
            if "budget" in str(n).lower()]


def _budget_usage(row: dict[str, Any]) -> str:
    """Human-readable budget/terminal-state annotation for one run."""
    parts: list[str] = []
    if row.get("status") == RESULT_BUDGET:
        parts.append("**BUDGET EXHAUSTED**")
    mc, mc_max = row.get("model_calls"), row.get("model_calls_max")
    if mc is not None and mc_max:
        parts.append(f"model calls {mc}/{mc_max}")
    ru, ru_max = row.get("rounds_used"), row.get("rounds_max")
    if ru is not None and ru_max:
        parts.append(f"rounds {ru}/{ru_max}")
    wc, wc_max = row.get("wall_clock_s"), row.get("wall_clock_max_s")
    if wc is not None and wc_max:
        parts.append(f"wall clock {round(float(wc), 1)}/{wc_max}s")
    parts += [str(n) for n in (row.get("budget_notes") or [])]
    return "; ".join(parts) if parts else "—"


def _compile_attempts(attempts: Any, failures: Any) -> str:
    if attempts is None and failures is None:
        return "n/a"
    return f"{attempts if attempts is not None else '?'}"\
           f" ({failures if failures is not None else '?'} failed)"


def collect_data(cfg: ExperimentConfig, runs_root: Path) -> dict[str, Any]:
    """Join run results + held-out evals into one structure.

    Every *planned* cell is accounted for: either it yields a row (it has a
    usable ``run_result.json`` and an ``eval.json``), or it is recorded as a
    pipeline defect.  Technical failures are reported for information; they
    do not by themselves make the experiment inconclusive.
    """
    runs_root = Path(runs_root)
    rows: list[dict[str, Any]] = []
    technical_failures: list[str] = []
    pipeline_defects: list[str] = []
    duplicate_cells: list[str] = []
    evaluated_cells: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str, int]] = set()
    nonexperimental = False
    for tid in cfg.targets:
        target_root = runs_root / tid
        if not target_root.is_dir():
            pipeline_defects.append(f"MISSING RUN DIR: {tid}/arm*_rep*")
            continue
        for run_dir in sorted(target_root.glob("arm*_rep*")):
            if not run_dir.is_dir():
                continue
            m = _CELL_RE.match(run_dir.name)
            if not m:
                pipeline_defects.append(f"UNKNOWN RUN DIR: {tid}/{run_dir.name}")
                continue
            arm, rep = m.group(1), int(m.group(2))
            cell = (tid, arm, rep)
            if cell in seen:
                duplicate_cells.append(f"{tid}/{run_dir.name}")
                continue
            seen.add(cell)
            if arm not in cfg.arms or not 0 <= rep < cfg.repetitions:
                pipeline_defects.append(f"UNPLANNED CELL: {tid}/{run_dir.name}")
                continue
            res = _load_json(run_dir / "run_result.json")
            if res is None:
                pipeline_defects.append(
                    f"MISSING/INVALID run_result.json: {tid}/{run_dir.name}")
                continue
            if res.get("run_id") != cell_id(cell):
                pipeline_defects.append(
                    f"CELL IDENTITY MISMATCH: {tid}/{run_dir.name} "
                    f"run_id={res.get('run_id')!r} != {cell_id(cell)!r}")
            ev = _load_json(run_dir / "eval.json")
            if ev is None:
                detail = f"{cell_id(cell)}: missing eval.json"
                if res.get("status") not in (RESULT_OK, RESULT_BROKEN):
                    detail += (f"; status={res.get('status', 'unknown')}"
                               + _failure_suffix(res))
                technical_failures.append(detail)
                pipeline_defects.append(
                    f"MISSING EVAL ARTIFACT (pipeline defect): {cell_id(cell)}")
                continue
            if res.get("status") not in (RESULT_OK, RESULT_BROKEN):
                technical_failures.append(
                    f"{cell_id(cell)}: status={res.get('status', 'unknown')}"
                    + _failure_suffix(res))
            if res.get("experimental") is False:
                nonexperimental = True
            evaluated_cells.append(cell)
            tf = res.get("technical_failure") or {}
            fc = res.get("final_candidate") or {}
            rows.append({
                "run_id": res.get("run_id", run_dir.name),
                "target": tid,
                "arm": res.get("arm", arm),
                "rep": res.get("rep", rep),
                "status": res.get("status"),
                "failure_category": res.get("failure_category"),
                # terminal state (P4-OP): SCORED | NO_CANDIDATE
                "outcome": ev.get("result"),
                "scoring": ev.get("scoring"),
                "final_candidate_present": fc.get("present"),
                "initial_generation_failure": bool(tf.get("initial_generation")),
                "refinement_failure": bool(tf.get("refinement")),
                "truncated": bool(
                    (res.get("model_failure") or {}).get("finish_reason") == "length"),
                "initial_agreement": (ev.get("initial") or {}).get("agreement", 0.0),
                "final_agreement": (ev.get("final") or {}).get("agreement", 0.0),
                "rounds_used": res.get("rounds_used"),
                "model_calls": res.get("model_calls"),
                "http_attempts": res.get("http_attempts"),
                "usage": res.get("usage", {}),
                "oracle_execs": res.get("oracle_execs"),
                "candidate_execs": res.get("candidate_execs"),
                "wall_clock_s": res.get("wall_clock_s"),
                "counterexamples_recorded": res.get("counterexamples_recorded"),
                "counterexamples_disclosed": res.get("counterexamples_disclosed"),
                "compile_failures": res.get("compile_failures"),
                "compile_attempts": res.get("compile_attempts"),
                "experimental": res.get("experimental", True),
                # --- reporting transparency (does not affect the metric) ---
                **_final_metrics(ev),
                "budget_notes": _budget_notes(res),
                "model_calls_max": cfg.budgets.model_calls_max_per_run,
                "rounds_max": cfg.budgets.rounds_max,
                "wall_clock_max_s": cfg.budgets.wall_clock_max_s_per_run,
            })
    for cell in expected_cells(cfg):
        if cell not in seen:
            pipeline_defects.append(f"MISSING CELL: {cell_id(cell)}")
    return {"rows": rows, "technical_failures": technical_failures,
            "pipeline_defects": pipeline_defects,
            "duplicate_cells": duplicate_cells,
            "evaluated_cells": evaluated_cells,
            "nonexperimental": nonexperimental}


def _mean_by_target(rows: list[dict[str, Any]],
                    field: str) -> dict[str, float]:
    out: dict[str, list[float]] = {}
    for r in rows:
        out.setdefault(r["target"], []).append(float(r[field]))
    return {t: statistics.mean(v) for t, v in sorted(out.items())}


def _failure_counter(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Per-arm terminal-state and failure-class counters."""
    return {
        "n_runs": len(rows),
        "scored": sum(1 for r in rows if r.get("outcome") == "SCORED"),
        "no_candidate": sum(1 for r in rows if r.get("outcome") == "NO_CANDIDATE"),
        "candidate_broken": sum(1 for r in rows
                                if r.get("status") == RESULT_BROKEN),
        "model_call_failures": sum(1 for r in rows
                                   if r.get("failure_category") == "model_call"),
        "truncations": sum(1 for r in rows if r.get("truncated")),
        "budget_exhausted": sum(1 for r in rows
                                if r.get("status") == RESULT_BUDGET),
        "infrastructure_failures": sum(
            1 for r in rows if r.get("failure_category") == "infrastructure"),
        "initial_generation_failures": sum(
            1 for r in rows if r.get("initial_generation_failure")),
        "refinement_failures": sum(
            1 for r in rows if r.get("refinement_failure")),
    }


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-arm macro agreement + paired per-target differences.

    ``final_macro_agreement`` / ``itt_final_macro_agreement`` are the PRIMARY
    intention-to-treat estimate over all planned cells (a NO_CANDIDATE cell
    contributes its predefined 0.0 because ``eval.json`` records 0.0 for it).
    ``complete_case_final_macro_agreement`` is the secondary estimate over
    terminally SCORED cells only and never replaces the primary.
    """
    by_arm: dict[str, list[dict[str, Any]]] = {a: [] for a in ARMS}
    for r in rows:
        by_arm.setdefault(r["arm"], []).append(r)

    def per_target_mean(arm: str, field: str) -> dict[str, float]:
        return _mean_by_target(by_arm.get(arm, []), field)

    summary: dict[str, Any] = {
        "primary_analysis": "intention-to-treat over all planned cells "
                            "(NO_CANDIDATE contributes the predefined 0.0)",
        "secondary_analysis": "complete-case over terminally SCORED cells "
                              "(reported, never used for the verdict)",
        "arms": {},
    }
    for arm in ARMS:
        rs = by_arm.get(arm, [])
        if not rs:
            continue
        fin = per_target_mean(arm, "final_agreement")
        ini = per_target_mean(arm, "initial_agreement")
        scored = [r for r in rs if r.get("outcome") == "SCORED"]
        cc = _mean_by_target(scored, "final_agreement")
        rep_macro = []
        reps = sorted({r["rep"] for r in rs if r["rep"] is not None})
        for rep in reps:
            vals = [r["final_agreement"] for r in rs if r["rep"] == rep]
            rep_macro.append(statistics.mean(vals))
        summary["arms"][arm] = {
            "n_runs": len(rs),
            "n_scored": len(scored),
            "n_no_candidate": len(rs) - len(scored),
            "itt_final_macro_agreement": round(statistics.mean(fin.values()), 3),
            "final_macro_agreement": round(statistics.mean(fin.values()), 3),
            "complete_case_final_macro_agreement": (
                round(statistics.mean(cc.values()), 3) if cc else None),
            "complete_case_n_targets": len(cc),
            "initial_macro_agreement": round(statistics.mean(ini.values()), 3),
            "failure_counters": _failure_counter(rs),
            "per_target_final": fin,
            "per_target_initial": ini,
            "per_rep_macro_std": round(statistics.pstdev(rep_macro), 3) if len(rep_macro) > 1 else 0.0,
            "resources": {
                "model_calls_total": sum(r["model_calls"] or 0 for r in rs),
                "http_attempts_total": sum(r["http_attempts"] or 0 for r in rs),
                "prompt_tokens_total": sum((r["usage"] or {}).get("prompt_tokens") or 0 for r in rs),
                "completion_tokens_total": sum((r["usage"] or {}).get("completion_tokens") or 0 for r in rs),
                "usage_unavailable_calls": sum((r["usage"] or {}).get("calls_without_usage") or 0 for r in rs),
                "oracle_execs_total": sum(r["oracle_execs"] or 0 for r in rs),
                "candidate_execs_total": sum(r["candidate_execs"] or 0 for r in rs),
                "wall_clock_s_total": round(sum(r["wall_clock_s"] or 0.0 for r in rs), 1),
                "counterexamples_recorded_total": sum(r["counterexamples_recorded"] or 0 for r in rs),
                "counterexamples_disclosed_total": sum(r["counterexamples_disclosed"] or 0 for r in rs),
                "compile_failures_total": sum(r["compile_failures"] or 0 for r in rs),
                "compile_attempts_total": sum(r.get("compile_attempts") or 0 for r in rs),
                "runs_final_compiles": sum(1 for r in rs if r.get("final_compiles") is True),
                "runs_final_uncompilable": sum(1 for r in rs if r.get("final_compiles") is False),
            },
        }
    # paired target-wise comparisons
    pairs: dict[str, Any] = {}
    for x, y in (
        ("C", "A"),
        ("B", "A"),
        ("C", "B"),
        ("D", "A"),
        ("D", "B"),
        ("D", "C"),
    ):
        if x in summary["arms"] and y in summary["arms"]:
            px = summary["arms"][x]["per_target_final"]
            py = summary["arms"][y]["per_target_final"]
            common = sorted(set(px) & set(py))
            diffs = {t: round(px[t] - py[t], 3) for t in common}
            pairs[f"{x}-{y}"] = {
                "per_target": diffs,
                "mean_diff": round(statistics.mean(diffs.values()), 3) if diffs else 0.0,
                "wins": sum(1 for d in diffs.values() if d > 0),
                "n_targets": len(common),
            }
    summary["paired"] = pairs
    summary["failure_counters"] = {
        **_failure_counter(rows),
        "per_arm": {a: s["failure_counters"]
                    for a, s in summary["arms"].items()},
    }
    return summary


def decide(cfg: ExperimentConfig, agg: dict[str, Any],
           data: dict[str, Any]) -> dict[str, Any]:
    """Apply the pre-registered decision rules. Returns {decision, rationale}.

    The verdict is taken from the INTENTION-TO-TREAT macros.  Technical
    failures, ``NO_CANDIDATE`` cells and ``candidate_broken`` cells are
    legitimate ITT outcomes (predefined 0.0) and never make the experiment
    inconclusive; only missing/malformed artifacts and missing, duplicated or
    unexpected cells do.
    """
    rationale: list[str] = []
    if data.get("nonexperimental"):
        return {
            "decision": "NON-EXPERIMENTAL",
            "rationale": [
                (
                    "one or more arms used the deterministic mock backend; "
                    "results are pipeline evidence only and are inadmissible "
                    "for the go/no-go decision"
                )
            ],
        }
    arms_present = set(agg.get("arms", {}))
    missing = [a for a in cfg.arms if a not in arms_present]
    planned = expected_cells(cfg)
    planned_set = set(planned)

    defects = list(data.get("pipeline_defects") or [])
    if defects:
        rationale.append(f"pipeline defects: {'; '.join(defects)}")
        return {"decision": "INCONCLUSIVE", "rationale": rationale}
    dupes = list(data.get("duplicate_cells") or [])
    if dupes:
        rationale.append(f"duplicate cells: {', '.join(dupes)}")
        return {"decision": "INCONCLUSIVE", "rationale": rationale}
    if missing:
        rationale.append(f"missing arms: {missing}")
        return {"decision": "INCONCLUSIVE", "rationale": rationale}

    evaluated = list(data.get("evaluated_cells") or [])
    evaluated_set = set(evaluated)
    if len(evaluated) != len(evaluated_set):
        rationale.append("duplicate evaluated cells")
        return {"decision": "INCONCLUSIVE", "rationale": rationale}
    absent = sorted(planned_set - evaluated_set)
    unexpected = sorted(evaluated_set - planned_set)
    if absent or unexpected:
        rationale.append(
            "cell coverage mismatch: missing "
            f"{', '.join(cell_id(c) for c in absent) or 'none'}; unexpected "
            f"{', '.join(cell_id(c) for c in unexpected) or 'none'}")
        return {"decision": "INCONCLUSIVE", "rationale": rationale}

    counters = agg.get("failure_counters", {})
    rationale.append(
        f"intention-to-treat over {len(evaluated_set)}/{len(planned_set)} "
        "planned cells "
        f"(scored={counters.get('scored', 0)}, "
        f"no_candidate={counters.get('no_candidate', 0)}, "
        f"candidate_broken={counters.get('candidate_broken', 0)}, "
        f"model_call_failures={counters.get('model_call_failures', 0)}, "
        f"truncations={counters.get('truncations', 0)}, "
        f"budget_exhausted={counters.get('budget_exhausted', 0)}, "
        f"infrastructure_failures="
        f"{counters.get('infrastructure_failures', 0)})")
    if data.get("technical_failures"):
        rationale.append(
            f"technical failures scored as ITT outcomes (not decisive): "
            f"{len(data['technical_failures'])} described in the report")

    for arm, s in agg["arms"].items():
        if s["per_rep_macro_std"] > 15.0:
            rationale.append(
                f"stability guard: arm {arm} per-rep macro std "
                f"{s['per_rep_macro_std']}pp > 15pp")
            return {"decision": "INCONCLUSIVE", "rationale": rationale}

    paired = agg.get("paired", {})
    d_cb = paired.get("C-B", {}).get("mean_diff", 0.0)
    d_ba = paired.get("B-A", {}).get("mean_diff", 0.0)
    d_ca = paired.get("C-A", {}).get("mean_diff", 0.0)
    c_wins = paired.get("C-A", {}).get("wins", 0)
    n_targets = paired.get("C-A", {}).get("n_targets", 0)

    rationale.append("ITT macro final agreement (primary): " + ", ".join(
        f"{a}={s['final_macro_agreement']}pp" for a, s in agg["arms"].items()))
    cc_bits = []
    for a, s in agg["arms"].items():
        v = s.get("complete_case_final_macro_agreement")
        if v is not None:
            cc_bits.append(f"{a}={v}pp ({s.get('n_scored')}/{s.get('n_runs')})")
    if cc_bits:
        rationale.append("complete-case macro (secondary, non-verdict): "
                         + ", ".join(cc_bits))
    rationale.append(f"paired mean diffs (ITT): C-A={d_ca}pp, "
                     f"B-A={d_ba}pp, C-B={d_cb}pp")

    if d_ca >= 10.0 and d_cb >= 5.0 and c_wins >= (n_targets // 2) + 1:
        decision = "GO"
        rationale.append("rule 3: ledger-mediated reconstruction shows the "
                         "pre-registered practically meaningful improvement")
    elif d_ba >= 10.0 and d_cb < 5.0:
        decision = "PARTIAL GO"
        rationale.append("rule 4: counterexample feedback helps; Analyst "
                         "mediation is not justified at this scale")
    elif d_ba < 5.0 and d_ca < 5.0:
        decision = "NO-GO"
        rationale.append("rule 5: neither feedback loop yields a meaningful gain")
    else:
        decision = "INCONCLUSIVE"
        rationale.append("rule 6: result falls in the ambiguous middle band")
    return {"decision": decision, "rationale": rationale}


DECISION_RULES_TEXT = """\
Pre-registered decision rules (pilot heuristics):
- Primary analysis is INTENTION-TO-TREAT over all planned
  target x arm x replication cells.  A cell with a terminal candidate
  contributes its measured held-out agreement (0.0 if uncompilable); a cell
  with no candidate contributes the predefined 0.0.
- A complete-case macro (SCORED cells only) is reported as a secondary,
  non-verdict analysis.
- INCONCLUSIVE if any planned cell is missing, duplicated or unexpected, any
  bound required artifact is missing/malformed, any arm missing, or any arm
  ran on the mock backend (NON-EXPERIMENTAL).
  Technical failures, NO_CANDIDATE cells and candidate_broken cells are
  legitimate ITT outcomes, not pipeline defects.
- INCONCLUSIVE if any arm's per-rep macro agreement std > 15pp.
- GO            if macro(C-A) >= 10pp and macro(C-B) >= 5pp and C beats A on
                a majority of targets.
- PARTIAL GO    if macro(B-A) >= 10pp and macro(C-B) < 5pp.
- NO-GO         if macro(B-A) < 5pp and macro(C-A) < 5pp.
- otherwise     INCONCLUSIVE.
- status="ok" is an execution record only, never behavioural correctness;
  only eval.json final held-out agreement is the primary outcome.
"""


def build_report(cfg: ExperimentConfig, runs_root: Path,
                 out_dir: Path | None = None) -> dict[str, Any]:
    runs_root = Path(runs_root)
    out_dir = Path(out_dir or runs_root)
    data = collect_data(cfg, runs_root)
    agg = aggregate(data["rows"]) if data["rows"] else {"arms": {}, "paired": {}}
    verdict = decide(cfg, agg, data)
    report = {
        "experiment_id": cfg.experiment_id,
        "model": cfg.backend.model,
        "prompt_version": PROMPT_VERSION,
        "protocol": {
            "targets": cfg.targets,
            "arms": cfg.arms,
            "repetitions": cfg.repetitions,
            "splits": {"initial": cfg.n_initial, "refinement": cfg.n_refinement,
                       "heldout": cfg.n_heldout},
            "budgets": cfg.to_dict()["budgets"],
            # effective (validated) output-token budget actually used; the
            # frozen/preregistered value lives in
            # docs/PREREGISTERED_PROTOCOL.json and is compared against this
            # by `reconx verify`
            "max_tokens": cfg.backend.max_tokens,
            "comparison": "byte-exact (stdout, stderr, exit_code)",
        },
        "aggregate": agg,
        "runs": data["rows"],
        "technical_failures": data["technical_failures"],
        "pipeline_defects": data.get("pipeline_defects", []),
        "duplicate_cells": data.get("duplicate_cells", []),
        "evaluated_cells": [cell_id(c) for c in data.get("evaluated_cells", [])],
        "outcome_counters": agg.get("failure_counters", {}),
        "decision": verdict,
        "decision_rules": DECISION_RULES_TEXT,
        "scope_note": ("MVP scope: black-box oracle-guided reconstruction. "
                       "No lifting, decompilation, symbolic reasoning, or formal "
                       "equivalence claims. All 'Supported' claims mean only "
                       "consistency with finite cited evidence."),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True),
                                         encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def render_markdown(report: dict[str, Any]) -> str:
    agg = report["aggregate"]
    p = report["protocol"]
    lines = [
        f"# Reconstruction experiment report — {report['experiment_id']}",
        "",
        f"**Decision: {report['decision']['decision']}**",
        "",
        "## Rationale",
    ]
    lines += [f"- {r}" for r in report["decision"]["rationale"]]
    lines += [
        "",
        "## Protocol",
        f"- model: `{report['model']}`  | prompts: `{report['prompt_version']}`",
        f"- targets: {', '.join(p['targets'])}",
        f"- arms: {', '.join(p['arms'])} | reps: {p['repetitions']}",
        (
            f"- splits per target: {p['splits']['initial']} initial / "
            f"{p['splits']['refinement']} refinement / {p['splits']['heldout']} held-out"
        ),
        f"- comparison: {p['comparison']}",
        "",
        "## Held-out exact agreement (PRIMARY: intention-to-treat, all planned cells)",
        (
            "_A cell with a terminal candidate contributes its measured held-out "
            "agreement (0.0 if uncompilable); a NO_CANDIDATE cell contributes the "
            "predefined 0.0. Both stay in the denominator._"
        ),
    ]
    for arm in ARMS:
        s = agg.get("arms", {}).get(arm)
        if not s:
            continue
        lines.append(f"- Arm {arm}: **{s['final_macro_agreement']}pp** ITT "
                     f"(initial one-shot: {s['initial_macro_agreement']}pp, "
                     f"n_runs={s['n_runs']}, scored={s.get('n_scored')}, "
                     f"no_candidate={s.get('n_no_candidate')})")
        cc = s.get("complete_case_final_macro_agreement")
        lines.append(
            f"    - secondary complete-case macro: "
            f"{cc if cc is not None else 'n/a'}pp "
            f"(over {s.get('n_scored')} SCORED cell(s); non-verdict)")
        for t, v in s["per_target_final"].items():
            ini = s["per_target_initial"].get(t)
            lines.append(f"    - {t}: final {v}pp (round-0 {ini}pp)")
        res = s.get("resources", {})
        if "runs_final_uncompilable" in res:
            broken = res["runs_final_uncompilable"]
            note = (f"  - \u26a0 {broken}/{s['n_runs']} run(s) ended with an "
                    "UNCOMPILABLE final candidate (scored 0 by convention)"
                    if broken else
                    "  - final candidates compile in all runs")
            lines.append(
                f"    - compile status: {res.get('runs_final_compiles', 0)}/"
                f"{s['n_runs']} run(s) compiling, "
                f"{res.get('compile_attempts_total', 0)} compile attempt(s), "
                f"{res.get('compile_failures_total', 0)} failure(s){note}")
    metric_note = (
        "The primary metric is unchanged: an uncompilable final candidate "
        "has **exact behavioral agreement 0** by the pre-registered "
        "convention. Compile success is reported separately below, so a 0 "
        "caused by a build failure is not confused with a compiling "
        "candidate that genuinely matched nothing."
    )
    lines += ["", "## Run diagnostics - final candidate (per run)", "",
              metric_note, "",
              "| target | arm | rep | outcome | final round | final agreement (matches/n) | final compiles | compile attempts | status | budget usage |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for r in sorted(report.get("runs", []),
                    key=lambda r: (str(r.get("target")), str(r.get("arm")),
                                   r.get("rep") if r.get("rep") is not None else -1)):
        n, m = r.get("final_n"), r.get("final_matches")
        ag = r.get("final_agreement", 0.0)
        agreed = f"{m}/{n} ({ag}pp)" if (m is not None and n) else f"n/a ({ag}pp)"
        compiles = r.get("final_compiles")
        if compiles is False:
            agreed += " - **UNCOMPILABLE**"
            cflag = "**NO - build failed**"
        elif compiles is True:
            cflag = "yes"
        else:
            cflag = "unknown"
        lines.append(
            f"| {r.get('target')} | {r.get('arm')} | {r.get('rep')} | "
            f"`{r.get('outcome')}` | "
            f"{r.get('final_round')} | {agreed} | {cflag} | "
            f"{_compile_attempts(r.get('compile_attempts'), r.get('compile_failures'))} | "
            f"`{r.get('status')}` | {_budget_usage(r)} |")
    lines += ["", "## Paired per-target differences (final agreement)"]
    for pair, d in agg.get("paired", {}).items():
        lines.append(f"- {pair}: mean {d['mean_diff']}pp, wins {d['wins']}/{d['n_targets']}")
        for t, v in d["per_target"].items():
            lines.append(f"    - {t}: {v:+}pp")
    lines += ["", "## Resource consumption"]
    for arm in ARMS:
        s = agg.get("arms", {}).get(arm)
        if not s:
            continue
        r = s["resources"]
        usage_note = (f"{r['prompt_tokens_total']}+{r['completion_tokens_total']} tok"
                      if r["usage_unavailable_calls"] == 0 else
                      f"{r['usage_unavailable_calls']} calls without usage")
        lines.append(
            f"- Arm {arm}: {r['model_calls_total']} model calls "
            f"({r['http_attempts_total']} HTTP attempts, {usage_note}), "
            f"{r['oracle_execs_total']}+{r['candidate_execs_total']} executions, "
            f"{r['wall_clock_s_total']}s, "
            f"{r['counterexamples_recorded_total']} cex "
            f"({r['counterexamples_disclosed_total']} disclosed), "
            f"compiles {r.get('compile_attempts_total', 0)} attempt(s) / "
            f"{r.get('compile_failures_total', 0)} failure(s)")
    lines += ["", "## Failure classification (ITT outcomes; never exclusions)"]
    counters = report.get("outcome_counters") or {}
    lines.append(f"- terminal state: SCORED={counters.get('scored', 0)}, "
                 f"NO_CANDIDATE={counters.get('no_candidate', 0)}")
    lines.append(f"- candidate_broken (legitimate zero)="
                 f"{counters.get('candidate_broken', 0)}")
    lines.append(f"- model-call failures={counters.get('model_call_failures', 0)} "
                 f"(truncations={counters.get('truncations', 0)})")
    lines.append(f"- budget exhaustion={counters.get('budget_exhausted', 0)}, "
                 f"infrastructure failures="
                 f"{counters.get('infrastructure_failures', 0)}")
    lines.append("- initial-generation failures with no candidate="
                 f"{counters.get('initial_generation_failures', 0)}")
    lines.append("- refinement failures with the earlier candidate retained="
                 f"{counters.get('refinement_failures', 0)}")
    per_arm = counters.get("per_arm") or {}
    if per_arm:
        lines += ["",
                  ("| arm | cells | SCORED | NO_CANDIDATE | candidate_broken | "
                   "model_call | truncations | budget | infrastructure |"),
                  "|---|---|---|---|---|---|---|---|---|"]
        for arm in ARMS:
            c = per_arm.get(arm)
            if not c:
                continue
            lines.append(
                f"| {arm} | {c['n_runs']} | {c['scored']} | {c['no_candidate']} "
                f"| {c['candidate_broken']} | {c['model_call_failures']} "
                f"| {c['truncations']} | {c['budget_exhausted']} "
                f"| {c['infrastructure_failures']} |")
    if report.get("pipeline_defects"):
        lines += ["", "## Pipeline defects (make the experiment INCONCLUSIVE)"]
        lines += [f"- {d}" for d in report["pipeline_defects"]]
    if report.get("duplicate_cells"):
        lines += ["", "## Duplicate / unexpected cells"]
        lines += [f"- {d}" for d in report["duplicate_cells"]]
    lines += ["", "## Decision rules (pre-registered)", "```",
              report["decision_rules"].rstrip(), "```"]
    if report.get("technical_failures"):
        lines += ["", "## Technical failures", ""] + [f"- {f}" for f in report["technical_failures"]]
    lines += ["", "## Scope note", report["scope_note"], ""]
    return "\n".join(lines)
