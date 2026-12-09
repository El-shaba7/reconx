"""Report-transparency regression tests.

Guarantee that a final candidate scoring 0% held-out agreement because it
*did not compile* is visibly distinguishable, in both report.md and
report.json, from a final candidate that compiled and genuinely matched
nothing.

These tests also pin the invariant that the pre-registered primary metric and
the decision rules are unaffected by the added diagnostics: a 0.0 produced by
a build failure and a 0.0 produced by zero matches drive identical decisions.

No model calls and no network access; the pilot artifacts under runs/ are read
only (any regenerated report goes to tmp_path).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reconx.config import ExperimentConfig
from reconx.evaluate import evaluate_run
from reconx.report import build_report, collect_data, decide, render_markdown

REPO_ROOT = Path(__file__).resolve().parents[1]
PILOT_DIR = REPO_ROOT / "runs" / "pilot-slice-v1"


def _write_run(root: Path, run_id: str, *, target: str = "pktdec", arm: str,
               rep: int = 0, status: str = "ok", final_round: int = 0,
               agreement: float = 0.0, matches: int | None = 0, n: int = 200,
               compiles: bool = True, compile_attempts: int = 1,
               compile_failures: int = 0, notes: list[str] | None = None,
               model_calls: int = 1, rounds_used: int = 0,
               include_matches: bool = True) -> Path:
    """Create a minimal run artifact pair (run_result.json + eval.json)."""
    d = root / target / f"arm{arm}_rep{rep}"
    d.mkdir(parents=True, exist_ok=True)
    failed = status not in ("ok", "candidate_broken")
    category = None
    if failed:
        category = "budget_exhausted" if status == "budget_exhausted" else "model_call"
    (d / "run_result.json").write_text(json.dumps({
        "run_id": run_id, "target_id": target, "arm": arm, "rep": rep,
        "status": status, "rounds_used": rounds_used, "model_calls": model_calls,
        "http_attempts": model_calls, "usage": {"available": True,
                                                "prompt_tokens": 10,
                                                "completion_tokens": 10,
                                                "calls_without_usage": 0},
        "oracle_execs": n, "candidate_execs": n, "wall_clock_s": 1.5,
        "counterexamples_recorded": 0, "counterexamples_disclosed": 0,
        "compile_attempts": compile_attempts, "compile_failures": compile_failures,
        "outcome": "SCORED",
        "final_candidate": {"present": True, "round": final_round,
                            "tag": "initial", "compiles": compiles,
                            "path": f"candidates/round{final_round}_initial.c"},
        "technical_failure": {"present": failed, "category": category,
                              "stage": "refinement" if failed else None,
                              "round": 1 if failed else None,
                              "call_type": "implementer" if failed else None,
                              "finish_reason": None,
                              "initial_generation": False,
                              "refinement": failed,
                              "candidate_available": True,
                              "model_calls_used": model_calls,
                              "http_attempts": model_calls},
        "failure_category": category,
        "experimental": True, "notes": notes or [],
    }), encoding="utf-8")
    final: dict = {"round": final_round, "agreement": agreement,
                   "compiles": compiles, "n": n}
    if include_matches:
        final["matches"] = matches
    (d / "eval.json").write_text(json.dumps({
        "run_dir": str(d), "heldout_n": n,
        "result": "SCORED",
        "scoring": "measured" if compiles else "measured_zero_uncompilable",
        "terminal_candidate": {"present": True, "round": final_round,
                               "compiles": compiles, "agreement": agreement,
                               "n": n, "source_tags": ["initial"],
                               "rounds_saved": [final_round]},
        "initial": {"round": 0, "agreement": agreement, "compiles": compiles,
                    "n": n, "matches": matches},
        "final": final, "rounds": [final],
        "oracle_execs": n, "candidate_execs": n,
    }), encoding="utf-8")
    return d


def _cfg(targets=("pktdec",), arms=("A", "B")) -> ExperimentConfig:
    cfg = ExperimentConfig()
    cfg.experiment_id = "transparency-test"
    cfg.targets = list(targets)
    cfg.arms = list(arms)
    cfg.repetitions = 1
    cfg.backend.kind = "mock"          # no network; affects only the marker line
    return cfg


# --------------------------------------------------------------------------
# 1. the core distinguisher: broken vs. compiling-but-zero
# --------------------------------------------------------------------------

def test_uncompilable_vs_zero_match_distinguishable(tmp_path):
    root = tmp_path / "runs" / "exp"
    _write_run(root, "pktdec_armA_rep0", arm="A", status="candidate_broken",
               compiles=False, compile_attempts=7, compile_failures=5,
               agreement=0.0, matches=0, n=200)
    _write_run(root, "pktdec_armB_rep0", arm="B", status="ok",
               compiles=True, compile_attempts=2, compile_failures=0,
               agreement=0.0, matches=0, n=200)

    rep = build_report(_cfg(), root, out_dir=root)
    md = (root / "report.md").read_text()

    # both runs score exactly 0.0pp (primary metric untouched) ...
    assert "0/200 (0.0pp)" in md
    # ... but only the build failure is marked as such
    assert "0/200 (0.0pp) - **UNCOMPILABLE**" in md
    assert md.count("UNCOMPILABLE") >= 1
    broken_line = next(l for l in md.splitlines() if "| A |" in l)
    zero_line = next(l for l in md.splitlines() if "| B |" in l)
    assert "UNCOMPILABLE" in broken_line
    assert "UNCOMPILABLE" not in zero_line
    assert "**NO - build failed**" in broken_line
    assert "| yes |" in zero_line
    assert "7 (5 failed)" in broken_line       # compile attempts/failures
    assert "2 (0 failed)" in zero_line
    assert "`candidate_broken`" in broken_line  # run status
    assert "`ok`" in zero_line

    # the JSON report carries the same distinction
    rows = {r["arm"]: r for r in rep["runs"]}
    assert rows["A"]["final_compiles"] is False
    assert rows["B"]["final_compiles"] is True
    assert rows["A"]["final_matches"] == rows["B"]["final_matches"] == 0
    assert rows["A"]["final_n"] == rows["B"]["final_n"] == 200
    assert rows["A"]["final_agreement"] == rows["B"]["final_agreement"] == 0.0
    assert rows["A"]["compile_attempts"] == 7
    assert rows["A"]["compile_failures"] == 5


def test_arm_level_compile_summary_marks_broken_arm(tmp_path):
    root = tmp_path / "runs" / "exp"
    _write_run(root, "pktdec_armA_rep0", arm="A", status="candidate_broken",
               compiles=False, compile_attempts=7, compile_failures=5)
    rep = build_report(_cfg(arms=("A",)), root, out_dir=root)
    md = (root / "report.md").read_text()
    assert "compile status: 0/1 run(s) compiling" in md
    assert "5 failure(s)" in md
    assert "UNCOMPILABLE final candidate" in md
    assert rep["aggregate"]["arms"]["A"]["resources"]["runs_final_uncompilable"] == 1
    assert rep["aggregate"]["arms"]["A"]["resources"]["compile_attempts_total"] == 7


# --------------------------------------------------------------------------
# 2. semantics preserved: metric value + decision identical
# --------------------------------------------------------------------------

def test_primary_metric_and_decision_unaffected_by_compile_status(tmp_path):
    """Same numbers, only the compile flag differs -> same metric and verdict."""
    broken = tmp_path / "broken" / "exp"
    zero = tmp_path / "zero" / "exp"
    _write_run(broken, "pktdec_armA_rep0", arm="A", status="candidate_broken",
               compiles=False, compile_attempts=7, compile_failures=5)
    _write_run(broken, "pktdec_armB_rep0", arm="B", status="candidate_broken",
               compiles=False, compile_attempts=7, compile_failures=5)
    _write_run(zero, "pktdec_armA_rep0", arm="A", status="ok", compiles=True)
    _write_run(zero, "pktdec_armB_rep0", arm="B", status="ok", compiles=True)

    cfg = _cfg()
    rep_broken = build_report(cfg, broken, out_dir=broken)
    rep_zero = build_report(cfg, zero, out_dir=zero)

    # identical aggregate metric, and the same verdict + decisive rule line
    assert (rep_broken["aggregate"]["arms"]["A"]["final_macro_agreement"]
            == rep_zero["aggregate"]["arms"]["A"]["final_macro_agreement"] == 0.0)
    assert (rep_broken["decision"]["decision"]
            == rep_zero["decision"]["decision"])
    assert (rep_broken["decision"]["rationale"][-1]
            == rep_zero["decision"]["rationale"][-1])
    # ... while the (informational) failure counters legitimately differ
    assert rep_broken["aggregate"]["failure_counters"]["candidate_broken"] == 2
    assert rep_zero["aggregate"]["failure_counters"]["candidate_broken"] == 0

    # explicit unit-level check on decide(): same verdict and same decisive
    # rule line; the reported failure counters differ by construction
    d_broken = decide(cfg, rep_broken["aggregate"],
                      collect_data(cfg, broken))
    d_zero = decide(cfg, rep_zero["aggregate"], collect_data(cfg, zero))
    assert d_broken["decision"] == d_zero["decision"] == "NO-GO"
    assert d_broken["rationale"][-1] == d_zero["rationale"][-1]


def test_uncompilable_candidate_still_scores_zero_agreement(tmp_path):
    root = tmp_path / "runs" / "exp"
    _write_run(root, "pktdec_armA_rep0", arm="A", status="candidate_broken",
               compiles=False, agreement=0.0, matches=0)
    data = collect_data(_cfg(arms=("A",)), root)
    row = data["rows"][0]
    assert row["final_agreement"] == 0.0
    assert row["final_matches"] == 0
    assert row["final_compiles"] is False


# --------------------------------------------------------------------------
# 3. status / budget exhaustion surfaced
# --------------------------------------------------------------------------

def test_budget_exhaustion_and_compile_fields_rendered(tmp_path):
    root = tmp_path / "runs" / "exp"
    _write_run(root, "pktdec_armB_rep0", arm="B", status="budget_exhausted",
               compiles=False, compile_attempts=3, compile_failures=2,
               model_calls=8, rounds_used=2,
               notes=["budget exhausted before refinement call"])
    cfg = _cfg(arms=("B",))
    cfg.budgets.model_calls_max_per_run = 8
    cfg.budgets.rounds_max = 2
    data = collect_data(cfg, root)
    row = data["rows"][0]
    assert row["budget_notes"] == ["budget exhausted before refinement call"]
    md = render_markdown({
        "experiment_id": cfg.experiment_id, "model": "mock",
        "prompt_version": "recon-prompts-v1",
        "protocol": {"targets": cfg.targets, "arms": cfg.arms,
                     "repetitions": 1, "splits": {"initial": 1, "refinement": 1,
                                                  "heldout": 1},
                     "budgets": cfg.to_dict()["budgets"],
                     "comparison": "byte-exact (stdout, stderr, exit_code)"},
        "aggregate": {"arms": {}, "paired": {}}, "runs": data["rows"],
        "technical_failures": data["technical_failures"],
        "decision": {"decision": "INCONCLUSIVE", "rationale": []},
        "decision_rules": "", "scope_note": "",
    })
    assert "**BUDGET EXHAUSTED**" in md
    assert "model calls 8/8" in md
    assert "rounds 2/2" in md
    assert "budget exhausted before refinement call" in md
    assert "3 (2 failed)" in md
    # status guard still classifies this as a technical failure (unchanged rule)
    assert data["technical_failures"]


def test_legacy_eval_without_matches_field_renders(tmp_path):
    root = tmp_path / "runs" / "exp"
    _write_run(root, "pktdec_armA_rep0", arm="A", compiles=True,
               agreement=25.0, matches=50, n=200, include_matches=False)
    rep = build_report(_cfg(arms=("A",)), root, out_dir=root)
    md = (root / "report.md").read_text()
    assert "50/200 (25.0pp)" in md          # derived from agreement when absent
    assert rep["runs"][0]["final_matches"] == 50


# --------------------------------------------------------------------------
# 4. end-to-end with the real evaluator (no model calls)
# --------------------------------------------------------------------------

BROKEN_SOURCE = """\
#include <stdio.h>
int main(void) {
    auto emit = []() { return 0; };   /* C++ lambda in a C11 TU: must fail */
    return emit();
}
"""

ZERO_MATCH_SOURCE = """\
#include <stdio.h>
int main(void) { return 3; }   /* compiles, matches nothing */
"""


def test_evaluator_artifacts_are_distinguishable(tmp_path, oracle_factory, limits):
    """Real compile+evaluate path: broken vs. compiling-zero are separated."""
    root = tmp_path / "runs" / "exp"
    heldout = [b"", b"\xa5"]
    oracle = oracle_factory("pktdec")

    for run_id, arm, src in (("pktdec_armA_rep0", "A", BROKEN_SOURCE),
                             ("pktdec_armB_rep0", "B", ZERO_MATCH_SOURCE)):
        d = root / "pktdec" / f"arm{arm}_rep0"
        (d / "candidates").mkdir(parents=True, exist_ok=True)
        (d / "candidates" / "round0_initial.c").write_text(src, encoding="utf-8")
        (d / "run_result.json").write_text(json.dumps({
            "run_id": run_id, "target_id": "pktdec", "arm": arm, "rep": 0,
            "status": "ok" if arm == "B" else "candidate_broken",
            "rounds_used": 0, "model_calls": 1, "http_attempts": 1,
            "usage": {}, "oracle_execs": 0, "candidate_execs": 0,
            "wall_clock_s": 0.1, "counterexamples_recorded": 0,
            "counterexamples_disclosed": 0, "compile_attempts": 1,
            "compile_failures": 0 if arm == "B" else 1,
            "experimental": True, "notes": [],
        }), encoding="utf-8")
        evaluate_run(d, oracle, heldout, limits)

    rep = build_report(_cfg(), root, out_dir=root)
    md = (root / "report.md").read_text()
    rows = {r["arm"]: r for r in rep["runs"]}
    assert rows["A"]["final_compiles"] is False
    assert rows["B"]["final_compiles"] is True
    assert rows["A"]["final_matches"] == rows["B"]["final_matches"] == 0
    assert rows["A"]["final_agreement"] == rows["B"]["final_agreement"] == 0.0
    assert "0/2 (0.0pp) - **UNCOMPILABLE**" in md
    assert "0/2 (0.0pp) | yes" in md
    assert rep["aggregate"]["arms"]["A"]["final_macro_agreement"] == 0.0
    assert rep["aggregate"]["arms"]["B"]["final_macro_agreement"] == 0.0
    assert rep["aggregate"]["arms"]["A"]["resources"]["runs_final_uncompilable"] == 1
    assert rep["aggregate"]["arms"]["B"]["resources"]["runs_final_uncompilable"] == 0


# --------------------------------------------------------------------------
# 5. real pilot artifacts render with the same guarantees (read-only)
# --------------------------------------------------------------------------

@pytest.mark.skipif(not PILOT_DIR.is_dir(),
                    reason="pilot-slice-v1 artifacts not present")
def test_real_pilot_artifacts_render_compile_status(tmp_path):
    cfg = ExperimentConfig()
    cfg.experiment_id = "pilot-slice-v1"
    cfg.targets = ["pktdec"]
    cfg.arms = ["A", "B", "C"]
    cfg.repetitions = 1
    cfg.n_initial, cfg.n_refinement, cfg.n_heldout = 20, 100, 200

    rep = build_report(cfg, PILOT_DIR, out_dir=tmp_path)   # writes only to tmp
    md = (tmp_path / "report.md").read_text()
    rows = {r["arm"]: r for r in rep["runs"]}

    assert rows["C"]["final_compiles"] is False
    assert rows["C"]["final_matches"] == 0 and rows["C"]["final_n"] == 200
    assert rows["A"]["final_compiles"] is True
    assert rows["B"]["final_compiles"] is True
    assert "0/200 (0.0pp) - **UNCOMPILABLE**" in md     # arm C
    assert "24/200 (12.0pp) | yes" in md                # arm A
    assert "39/200 (19.5pp) | yes" in md                # arm B
    # decision mechanics unchanged by the added diagnostics
    assert rep["decision"]["decision"] == "INCONCLUSIVE"
    assert "rule 6" in " ".join(rep["decision"]["rationale"])
