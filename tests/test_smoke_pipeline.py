"""End-to-end NON-EXPERIMENTAL pipeline test with the mock backend.

Covers: fixed-budget runs for all three arms, ledger writes, prompt
versioning, held-out evaluation, report generation, and the NON-EXPERIMENTAL
decision marking.  No network access is used.
"""

from __future__ import annotations

import json

import pytest

from reconx.backend import MockBackend
from reconx.config import ExperimentConfig
from reconx.evaluate import evaluate_experiment
from reconx.generator import load_splits
from reconx.ledger import Ledger
from reconx.report import aggregate, build_report, collect_data, decide
from reconx.runner import generate_splits, run_experiment
from reconx.prompts import PROMPT_VERSION


@pytest.fixture(scope="module")
def smoke(tmp_path_factory):
    root = tmp_path_factory.mktemp("smoke")
    cfg = ExperimentConfig()
    cfg.experiment_id = "smoke"
    cfg.targets = ["pktdec"]
    cfg.n_initial = 5
    cfg.n_refinement = 10
    cfg.n_heldout = 15
    cfg.repetitions = 1
    cfg.arms = ["A", "B", "C"]
    cfg.budgets.rounds_max = 2
    cfg.budgets.counterexamples_per_round = 2
    cfg.budgets.model_calls_max_per_run = 8
    cfg.backend.kind = "mock"
    backend = MockBackend()
    runs_root = root / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    summary = run_experiment(cfg, runs_root, backend=backend)
    ev = evaluate_experiment(cfg, runs_root / cfg.experiment_id)
    rep = build_report(cfg, runs_root / cfg.experiment_id)
    return cfg, runs_root, summary, ev, rep


def test_smoke_runs_all_arms(smoke):
    cfg, runs_root, summary, ev, rep = smoke
    assert summary["n_runs"] == 3
    assert (runs_root / cfg.experiment_id / "experiment_config.json").exists()


def test_smoke_ledger_rows(smoke):
    cfg, runs_root, *_ = smoke
    led = Ledger(str(runs_root / cfg.experiment_id / "ledger.sqlite"))
    try:
        for arm in ("A", "B", "C"):
            rid = f"pktdec_arm{arm}_rep0"
            stats = led.stats(rid)
            # initial observations + one refinement observation per disclosed
            # counterexample (materialised for evidence traceability)
            assert stats["observations"] >= cfg.n_initial, (arm, stats)
            assert stats["model_calls"] >= 1, arm
            # refinement-pool mismatches are recorded for every arm (A never
            # feeds them back, but they are measured)
            assert stats["counterexamples"] > 0, arm
            if arm == "C":
                assert stats["claims"] >= 1, arm
        rows = led.counterexamples("pktdec_armC_rep0")
        assert all(r["oracle_stdout_hex"] != r["cand_stdout_hex"]
                   or r["oracle_exit"] != r["cand_exit"] for r in rows)
    finally:
        led.close()


def test_smoke_evaluation_and_report(smoke):
    cfg, runs_root, summary, ev, rep = smoke
    assert len(ev) == 3
    for run_id, e in ev.items():
        assert e["final"]["n"] == cfg.n_heldout
        assert 0.0 <= e["final"]["agreement"] <= 100.0
        assert e["initial"] is not None
    assert rep["decision"]["decision"] == "NON-EXPERIMENTAL"
    assert (runs_root / cfg.experiment_id / "report.md").exists()
    assert (runs_root / cfg.experiment_id / "report.json").exists()


def test_arm_ab_initial_prompt_identical(smoke):
    cfg, runs_root, *_ = smoke
    base = runs_root / cfg.experiment_id / "pktdec"
    a = json.loads((base / "armA_rep0" / "prompts" / "001_implementer.json").read_text())
    b = json.loads((base / "armB_rep0" / "prompts" / "001_implementer.json").read_text())
    assert a["messages"] == b["messages"]  # byte-identical initial prompt
    assert a["prompt_version"] == PROMPT_VERSION
    # Arm C's implementer never sees raw examples; it sees the spec instead
    c_files = sorted((base / "armC_rep0" / "prompts").glob("*_implementer.json"))
    c0 = json.loads(c_files[0].read_text())
    assert "BEHAVIORAL SPECIFICATION" in c0["messages"][1]["content"]
    assert "input_hex:" not in c0["messages"][1]["content"]


def test_arm_c_implementer_receives_verified_evidence_only(smoke):
    """Arm C Implementer evidence contract (Fix A, recorded deviation).

    The Implementer now receives bounded, oracle-verified, hex-encoded
    behavioural evidence together with the Analyst specification. What it must
    still never receive is the raw ledger, an oracle transcript dump, or ledger
    claims presented as observed facts.
    """
    cfg, runs_root, *_ = smoke
    base = runs_root / cfg.experiment_id / "pktdec" / "armC_rep0" / "prompts"
    checked = 0
    for p in base.glob("*_implementer*.json"):
        joined = json.dumps(json.loads(p.read_text())["messages"])
        assert "VERIFIED BEHAVIORAL EVIDENCE" in joined, p.name
        assert "input_hex" in joined, p.name
        # evidence is explicitly marked verified, never an analyst claim
        assert "verified=True" in joined, p.name
        # the Analyst's raw ledger views are NOT forwarded to the Implementer
        assert "ORACLE OBSERVATIONS" not in joined, p.name
        assert "CURRENT CLAIMS" not in joined, p.name
        assert "COMPILATION FAILURE EVENTS" not in joined, p.name
        checked += 1
    assert checked, "no Arm C implementer prompts were produced"


def test_arm_b_implementer_unchanged_by_armc_repairs(smoke):
    """Arm B keeps its own prompt contract (no Arm C evidence block)."""
    cfg, runs_root, *_ = smoke
    base = runs_root / cfg.experiment_id / "pktdec" / "armB_rep0" / "prompts"
    for p in base.glob("*_implementer*.json"):
        joined = json.dumps(json.loads(p.read_text())["messages"])
        assert "VERIFIED BEHAVIORAL EVIDENCE" not in joined, p.name


def test_budgets_respected(smoke):
    cfg, runs_root, *_ = smoke
    for arm in "ABC":
        res = json.loads((runs_root / cfg.experiment_id / "pktdec" /
                          f"arm{arm}_rep0" / "run_result.json").read_text())
        assert res["model_calls"] <= cfg.budgets.model_calls_max_per_run
        assert res["rounds_used"] <= cfg.budgets.rounds_max
        assert res["status"] in ("ok", "candidate_broken", "budget_exhausted")
        assert res["experimental"] is False


def test_no_error_runs_in_smoke(smoke):
    cfg, runs_root, *_ = smoke
    data = collect_data(cfg, runs_root / cfg.experiment_id)
    assert data["technical_failures"] == []
    assert data["nonexperimental"] is True


# --------------------------------------------------------------------------
# decision-rule unit tests on synthetic aggregates
# --------------------------------------------------------------------------

def _agg(macros):
    arms = {}
    for arm, (ini, fin) in macros.items():
        arms[arm] = {"n_runs": 1, "final_macro_agreement": fin,
                     "initial_macro_agreement": ini,
                     "per_target_final": {"t": fin}, "per_target_initial": {"t": ini},
                     "per_rep_macro_std": 0.0, "resources": {}}
    paired = {}
    for x, y in (("C", "A"), ("B", "A"), ("C", "B")):
        if x in arms and y in arms:
            d = round(arms[x]["final_macro_agreement"] - arms[y]["final_macro_agreement"], 3)
            paired[f"{x}-{y}"] = {"per_target": {"t": d}, "mean_diff": d,
                                  "wins": 1 if d > 0 else 0, "n_targets": 1}
    return {"arms": arms, "paired": paired}


def _cfg():
    cfg = ExperimentConfig()
    cfg.repetitions = 1
    cfg.targets = ["t"]
    return cfg


def _data(agg=None, **over):
    """Synthetic decision input with a complete, unambiguous cell matrix."""
    data = {
        "nonexperimental": False,
        "technical_failures": [],
        "pipeline_defects": [],
        "duplicate_cells": [],
        "evaluated_cells": [("t", "A", 0), ("t", "B", 0), ("t", "C", 0)],
        "rows": [{}] * 3,
    }
    data.update(over)
    return data


def test_decision_go():
    agg = _agg({"A": (30, 30), "B": (30, 45), "C": (30, 60)})
    d = decide(_cfg(), agg, _data())
    assert d["decision"] == "GO"


def test_decision_partial_go():
    agg = _agg({"A": (20, 20), "B": (20, 40), "C": (20, 43)})
    d = decide(_cfg(), agg, _data())
    assert d["decision"] == "PARTIAL GO"


def test_decision_no_go():
    agg = _agg({"A": (50, 50), "B": (50, 51), "C": (50, 52)})
    d = decide(_cfg(), agg, _data())
    assert d["decision"] == "NO-GO"


def test_decision_itt_outcomes_do_not_block_the_verdict():
    """P4-OP: technical failures / NO_CANDIDATE are ITT outcomes, not defects."""
    agg = _agg({"A": (30, 30), "B": (30, 45), "C": (30, 60)})
    agg["failure_counters"] = {"scored": 2, "no_candidate": 1,
                               "candidate_broken": 1, "model_call_failures": 2,
                               "truncations": 2, "budget_exhausted": 0,
                               "infrastructure_failures": 0,
                               "initial_generation_failures": 1,
                               "refinement_failures": 1}
    d = decide(_cfg(), agg, _data(
        technical_failures=["armC_rep0: status=error (model_call)"]))
    assert d["decision"] == "GO"
    assert any("intention-to-treat" in r for r in d["rationale"])


def test_decision_inconclusive_on_pipeline_defect():
    agg = _agg({"A": (30, 30), "B": (30, 45), "C": (30, 60)})
    d = decide(_cfg(), agg, _data(
        pipeline_defects=["MISSING EVAL ARTIFACT (pipeline defect): t_armA_rep0"],
        evaluated_cells=[("t", "B", 0), ("t", "C", 0)]))
    assert d["decision"] == "INCONCLUSIVE"
    assert "pipeline defect" in d["rationale"][0]


def test_decision_inconclusive_on_missing_cell():
    agg = _agg({"A": (30, 30), "B": (30, 45), "C": (30, 60)})
    d = decide(_cfg(), agg, _data(
        evaluated_cells=[("t", "A", 0), ("t", "B", 0)]))
    assert d["decision"] == "INCONCLUSIVE"
    assert "cell coverage mismatch" in d["rationale"][0]
    assert "t_armC_rep0" in d["rationale"][0]


def test_decision_inconclusive_on_duplicate_cell():
    """A duplicated cell must not be able to mask a missing one."""
    agg = _agg({"A": (30, 30), "B": (30, 45), "C": (30, 60)})
    d = decide(_cfg(), agg, _data(
        duplicate_cells=["t/armA_rep0"],
        evaluated_cells=[("t", "A", 0), ("t", "A", 0), ("t", "B", 0)]))
    assert d["decision"] == "INCONCLUSIVE"
    assert "duplicate" in d["rationale"][0].lower()


def test_decision_nonexperimental_blocks():
    agg = _agg({"A": (30, 30), "B": (30, 45), "C": (30, 60)})
    d = decide(_cfg(), agg, _data(nonexperimental=True))
    assert d["decision"] == "NON-EXPERIMENTAL"


def test_decision_unstable_guard():
    agg = _agg({"A": (30, 30), "B": (30, 45), "C": (30, 60)})
    agg["arms"]["C"]["per_rep_macro_std"] = 20.0
    d = decide(_cfg(), agg, _data())
    assert d["decision"] == "INCONCLUSIVE"


# --------------------------------------------------------------------------
# leakage checks over every prompt produced by the smoke experiment
# --------------------------------------------------------------------------

def _all_prompt_texts(runs_root, experiment_id):
    base = runs_root / experiment_id
    out = []
    for p in base.rglob("prompts/*.json"):
        out.append((p, p.read_text()))
    return out


def test_no_heldout_inputs_in_any_prompt(smoke):
    cfg, runs_root, *_ = smoke
    heldout = load_splits(runs_root / cfg.experiment_id / "splits", "pktdec", "heldout")
    refinement = load_splits(runs_root / cfg.experiment_id / "splits", "pktdec", "refinement")
    prompts = _all_prompt_texts(runs_root, cfg.experiment_id)
    assert prompts, "expected prompts to inspect"
    for path, text in prompts:
        for inp in heldout:
            marker = f"input_hex:  {inp.hex()}\n"
            assert marker not in text, f"held-out input leaked into {path}"
    # Arm A must never see ANY refinement-pool input (it never discloses)
    for path, text in [(p, t) for p, t in prompts if "armA" in str(p)]:
        for inp in refinement:
            marker = f"input_hex:  {inp.hex()}\n"
            assert marker not in text, f"refinement input leaked into Arm A prompt {path}"


def test_no_source_or_filenames_in_any_prompt(smoke):
    from pathlib import Path
    cfg, runs_root, *_ = smoke
    repo = Path(__file__).resolve().parents[1]
    sources = {t: (repo / "targets" / f"{t}.c").read_text() for t in ("pktdec", "binint")}
    for path, text in _all_prompt_texts(runs_root, cfg.experiment_id):
        for tid, code in sources.items():
            assert f"{tid}.c" not in text, f"source filename leaked into {path}"
            # every line of the reference source must be absent
            for line in code.splitlines():
                line = line.strip()
                if len(line) >= 20:
                    assert line not in text, f"reference source line leaked into {path}"


def test_prompts_declare_version_and_no_tools(smoke):
    cfg, runs_root, *_ = smoke
    for path, text in _all_prompt_texts(runs_root, cfg.experiment_id):
        payload = json.loads(text)
        assert payload["prompt_version"] == PROMPT_VERSION
        assert payload["backend"]["experimental"] is False
