"""P4-OP failure-policy regression tests (approved protocol).

Covers the terminal-state contract that replaces the old decision rule 1:

* ``finish_reason="length"`` is fail-closed and is never a compile failure;
* a truncation/failure *before* any candidate exists -> ``NO_CANDIDATE`` with
  the predefined primary agreement 0.0, still in the ITT denominator;
* a truncation/failure *after* a candidate exists -> the run stays ``SCORED``
  on the last successfully saved candidate (round 0, or the highest saved
  round) and is evaluated normally;
* a ``ModelCallError`` raised inside the compile-repair loop stays a
  model-call failure and is never reclassified as ``candidate_broken``;
* ``candidate_broken`` (genuinely non-compiling candidate) remains a distinct,
  legitimately scored 0.0 outcome;
* exact cell-set verification: missing, duplicate and unexpected cells are
  pipeline defects, while a legitimate ``NO_CANDIDATE`` cell is not.

No network access and no model calls: the backends below are scripted fakes.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from reconx.backend import BackendBase, ModelResponse
from reconx.config import ExperimentConfig
from reconx.evaluate import evaluate_experiment, evaluate_run
from reconx.provenance import run_block as provenance_run_block
from reconx.report import build_report, collect_data
from reconx.runner import generate_splits, run_experiment
from reconx.targets import DEFAULT_BIN_DIR, build_targets, load_oracle
from reconx.verify import expected_cells, frozen_token_budget, verify_artifacts

# the single frozen source of truth for the preregistered output budget
FROZEN_MAX_TOKENS = frozen_token_budget()[0]
# synthetic (deterministic) provenance fingerprint for hand-built cells
SYNTH_FINGERPRINT = "a" * 64


def _synth_provenance(fingerprint: str = SYNTH_FINGERPRINT) -> dict:
    """A complete, schema-valid provenance block (no real run needed)."""
    return {
        "schema": "recon-provenance-v1",
        "source_fingerprint": {"algorithm": "sha256-tree-v1",
                               "n_files": 1, "fingerprint": fingerprint},
        "git": {"available": True, "commit": "0" * 40, "dirty": False,
                "branch": "audit", "error": None},
        "compiler": {"requested": "gcc", "path": "/usr/bin/gcc",
                     "version": "gcc (stub) 1.0", "available": True},
        "runtime": {"python": "3.14.0", "implementation": "CPython",
                    "system": "Linux", "release": "0", "machine": "x86_64"},
        "targets": {"available": True, "bin_dir": "/tmp",
                    "targets": {"pktdec": {"sha256": "b" * 64,
                                       "stripped": True}}, "missing": []},
        "preregistration": {"available": True, "path":
                             "PREREGISTERED_PROTOCOL.json",
                             "sha256": "c" * 64, "protocol_version":
                             "recon-prereg-v1"},
    }

GOOD_C = """#include <stdio.h>

int main(void) {
    int ch;
    while ((ch = getchar()) != EOF) {
        putchar(ch);
    }
    return 0;
}
"""

BAD_C = """#include <stdio.h>

int main(void) {
    this is not valid C at all
    return 0;
}
"""


# --------------------------------------------------------------- fake backends
def _ok(text: str) -> ModelResponse:
    return ModelResponse(text=text, ok=True, model="scripted-model",
                         usage_available=True, prompt_tokens=100,
                         completion_tokens=50, http_attempts=1, latency_ms=5,
                         finish_reason="stop", response_model="scripted-model")


def _truncated() -> ModelResponse:
    return ModelResponse(
        text="", ok=False, model="scripted-model",
        error="incomplete generation: finish_reason='length' "
              "(content_chars=70000, reasoning_field_chars=None, "
              "completion_tokens=16383)",
        usage_available=True, prompt_tokens=100, completion_tokens=16383,
        http_attempts=1, latency_ms=90000, finish_reason="length",
        response_model="scripted-model", content_chars=70000)


def _code(source: str) -> ModelResponse:
    return _ok(f"Here is the program.\n```c\n{source}```\n")


class ScriptedBackend(BackendBase):
    """Replays a fixed response script, then repeats the last entry."""

    experimental = True
    model_id = "scripted-model"

    def __init__(self, script: list[ModelResponse]):
        self.script = list(script)
        self.calls = 0

    def describe(self):
        return {"kind": "scripted", "model": self.model_id, "experimental": True}

    def chat(self, messages, *, role=None, seed=None):
        i = self.calls
        self.calls += 1
        return self.script[min(i, len(self.script) - 1)]


def _cfg(experiment_id: str, arm: str) -> ExperimentConfig:
    cfg = ExperimentConfig()
    cfg.experiment_id = experiment_id
    cfg.targets = ["pktdec"]
    cfg.arms = [arm]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 12
    cfg.n_heldout = 6
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "scripted-model"
    return cfg


def _run(cfg: ExperimentConfig, tmp_path: Path, script: list[ModelResponse]):
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=ScriptedBackend(script),
                   ensure_built=False)
    exp = runs_root / cfg.experiment_id
    return exp, exp / cfg.targets[0] / f"arm{cfg.arms[0]}_rep0"


def _result(run_dir: Path) -> dict:
    return json.loads((run_dir / "run_result.json").read_text())


def _evaluate(cfg: ExperimentConfig, exp: Path, run_dir: Path) -> dict:
    build_targets(DEFAULT_BIN_DIR, strip_symbols=False)
    oracle = load_oracle(cfg.targets[0], cfg.process, DEFAULT_BIN_DIR)
    heldout = (exp / "splits" / f"{cfg.targets[0]}.heldout.hex").read_text().split()
    inputs = [bytes.fromhex(h) for h in heldout]
    return evaluate_run(run_dir, oracle, inputs, cfg.process)


# =====================================================================
# 1. initial-generation truncation -> NO_CANDIDATE -> predefined 0.0
# =====================================================================
def test_initial_truncation_is_no_candidate_with_predefined_zero(
        built_targets, tmp_path):
    cfg = _cfg("pol-initial-trunc", "A")
    exp, run_dir = _run(cfg, tmp_path, [_truncated()])
    res = _result(run_dir)

    assert res["status"] == "error"
    assert res["failure_category"] == "model_call"
    assert res["model_calls"] == 1              # a failed call consumes budget
    assert res["compile_attempts"] == 0         # never a compile failure
    assert res["status"] != "candidate_broken"

    assert res["outcome"] == "NO_CANDIDATE"
    fc = res["final_candidate"]
    assert fc["present"] is False
    assert fc["round"] is None and fc["tag"] is None and fc["path"] is None
    assert fc["compiles"] is False
    assert not list((run_dir / "candidates").glob("round*_*.c"))

    tf = res["technical_failure"]
    assert tf["present"] is True
    assert tf["category"] == "model_call"
    assert tf["stage"] == "initial" and tf["round"] == 0
    assert tf["call_type"] == "implementer"
    assert tf["finish_reason"] == "length"
    assert tf["initial_generation"] is True    # nothing existed beforehand
    assert tf["refinement"] is False
    assert tf["candidate_available"] is False

    ev = _evaluate(cfg, exp, run_dir)
    assert ev["result"] == "NO_CANDIDATE"
    assert ev["scoring"] == "predefined_zero_no_candidate"
    assert ev["final"] == {"round": None, "compiles": False,
                           "agreement": 0.0, "n": cfg.n_heldout}
    assert ev["initial"] is None
    assert ev["heldout_n"] == cfg.n_heldout


def test_initial_truncation_stays_in_the_itt_denominator(built_targets, tmp_path):
    """The NO_CANDIDATE cell is a legitimate ITT outcome, not a defect."""
    cfg = _cfg("pol-itt", "A")
    exp, _run_dir = _run(cfg, tmp_path, [_truncated()])
    evaluate_experiment(cfg, exp)
    rep = build_report(cfg, exp)
    data = collect_data(cfg, exp)

    assert data["pipeline_defects"] == []
    assert data["evaluated_cells"] == [("pktdec", "A", 0)]
    row = data["rows"][0]
    assert row["outcome"] == "NO_CANDIDATE"
    assert row["initial_generation_failure"] is True
    assert row["refinement_failure"] is False
    assert row["final_agreement"] == 0.0        # predefined, in the denominator
    s = rep["aggregate"]["arms"]["A"]
    assert s["n_runs"] == 1 and s["n_scored"] == 0 and s["n_no_candidate"] == 1
    assert s["itt_final_macro_agreement"] == 0.0
    assert s["complete_case_final_macro_agreement"] is None
    assert rep["decision"]["decision"] != "INCONCLUSIVE"
    assert rep["aggregate"]["failure_counters"]["truncations"] == 1
    assert rep["aggregate"]["failure_counters"]["initial_generation_failures"] == 1


# =====================================================================
# 2. refinement truncation -> the round-0 candidate is evaluated
# =====================================================================
def test_refinement_truncation_evaluates_the_previous_candidate(
        built_targets, tmp_path):
    cfg = _cfg("pol-refine-trunc", "B")
    exp, run_dir = _run(cfg, tmp_path, [_code(GOOD_C), _truncated()])
    res = _result(run_dir)

    assert res["status"] == "error"
    assert res["failure_category"] == "model_call"   # NOT candidate_broken
    assert res["model_calls"] == 2
    assert res["rounds_used"] == 1
    assert (run_dir / "candidates" / "round0_initial.c").exists()
    assert not list((run_dir / "candidates").glob("round1_*"))

    assert res["outcome"] == "SCORED"
    fc = res["final_candidate"]
    assert fc["present"] is True and fc["round"] == 0
    assert fc["tag"] == "initial" and fc["compiles"] is True
    assert fc["path"] == "candidates/round0_initial.c"

    tf = res["technical_failure"]
    assert tf["present"] is True and tf["category"] == "model_call"
    assert tf["stage"] == "refinement" and tf["round"] >= 1
    assert tf["initial_generation"] is False
    assert tf["refinement"] is True              # a candidate already existed
    assert tf["candidate_available"] is True

    ev = _evaluate(cfg, exp, run_dir)
    assert ev["result"] == "SCORED"
    assert ev["scoring"] == "measured"
    assert ev["final"]["round"] == 0
    assert ev["initial"] is not None             # the kept round-0 candidate


def test_partial_round1_output_never_becomes_an_artifact(built_targets, tmp_path):
    """A truncated reply is dropped whole: no round-1 source, no candidate."""
    cfg = _cfg("pol-partial", "B")
    _exp, run_dir = _run(cfg, tmp_path, [_code(GOOD_C), _truncated()])
    assert sorted(p.name for p in (run_dir / "candidates").glob("round1_*")) == []
    ev = json.loads((run_dir / "prompts" / "002_implementer.json").read_text())
    assert ev["response_finish_reason"] == "length"
    assert ev["response_diagnostics"]["content_chars"] == 70000


# =====================================================================
# 3. deterministic terminal round: round0 ok, round1 ok, round2 truncates
# =====================================================================
def test_terminal_round_is_the_last_successfully_saved_round(
        built_targets, tmp_path):
    cfg = _cfg("pol-terminal-round", "B")
    _exp, run_dir = _run(cfg, tmp_path,
                         [_code(GOOD_C), _code(GOOD_C), _truncated()])
    res = _result(run_dir)

    assert res["status"] == "error"
    assert res["failure_category"] == "model_call"
    assert res["rounds_used"] == 2
    assert (run_dir / "candidates" / "round0_initial.c").exists()
    assert (run_dir / "candidates" / "round1_patched.c").exists()
    assert not list((run_dir / "candidates").glob("round2_*"))

    fc = res["final_candidate"]
    assert fc["present"] is True
    assert fc["round"] == 1                      # NOT round 2, NOT round 0
    assert fc["tag"] == "patched"
    assert fc["compiles"] is True
    assert res["final_candidate_compiles"] is True


# =====================================================================
# 4. repair-loop ModelCallError stays a model-call failure
# =====================================================================
def test_repair_truncation_is_a_model_call_failure(built_targets, tmp_path):
    """Regression: this used to be swallowed into candidate_broken."""
    cfg = _cfg("pol-repair-trunc", "A")
    exp, run_dir = _run(cfg, tmp_path, [_code(BAD_C), _truncated()])
    res = _result(run_dir)

    assert res["status"] == "error"              # NOT candidate_broken
    assert res["failure_category"] == "model_call"
    assert res["model_calls"] == 2               # initial + one repair attempt
    assert res["compile_attempts"] == 1          # only the first source compiled
    assert res["compile_failures"] == 1
    assert any("model call failed" in n for n in res["notes"])

    mf = res["model_failure"]
    assert mf["call_type"] == "implementer_repair"
    assert mf["finish_reason"] == "length"

    # the non-compiling source is a real, saved candidate -> SCORED at 0.0
    assert res["outcome"] == "SCORED"
    fc = res["final_candidate"]
    assert fc["present"] is True and fc["round"] == 0
    assert fc["compiles"] is False
    tf = res["technical_failure"]
    assert tf["present"] is True and tf["category"] == "model_call"
    assert tf["candidate_available"] is True

    ev = _evaluate(cfg, exp, run_dir)
    assert ev["result"] == "SCORED"
    assert ev["scoring"] == "measured_zero_uncompilable"
    assert ev["final"]["agreement"] == 0.0
    assert ev["final"]["compiles"] is False


def test_genuine_compile_failure_stays_candidate_broken(built_targets, tmp_path):
    """A non-compiling candidate with a completed repair is NOT a model failure."""
    cfg = _cfg("pol-broken", "A")
    exp, run_dir = _run(cfg, tmp_path, [_code(BAD_C), _code(BAD_C)])
    res = _result(run_dir)

    assert res["status"] == "candidate_broken"
    assert res["failure_category"] is None       # no technical failure at all
    assert res["technical_failure"]["present"] is False
    assert res["technical_failure"]["category"] is None
    assert res["model_failure"] is None
    assert res["compile_attempts"] == 2 and res["compile_failures"] == 2
    assert len(res["compile_diagnostics"]) == 2
    assert all("error:" in d["stderr"] for d in res["compile_diagnostics"])

    assert res["outcome"] == "SCORED"            # a candidate does exist
    fc = res["final_candidate"]
    assert fc["present"] is True and fc["compiles"] is False
    ev = _evaluate(cfg, exp, run_dir)
    assert ev["result"] == "SCORED" and ev["final"]["agreement"] == 0.0


def test_model_call_failure_and_candidate_failure_are_distinguishable(
        built_targets, tmp_path):
    """The two failure classes must never collapse into one another."""
    cfg_a = _cfg("pol-dist-a", "A")
    _, run_a = _run(cfg_a, tmp_path / "a", [_code(BAD_C), _truncated()])
    res_a = _result(run_a)
    cfg_b = _cfg("pol-dist-b", "A")
    _, run_b = _run(cfg_b, tmp_path / "b", [_code(BAD_C), _code(BAD_C)])
    res_b = _result(run_b)

    assert res_a["status"] == "error"
    assert res_b["status"] == "candidate_broken"
    assert res_a["failure_category"] == "model_call"
    assert res_b["failure_category"] is None
    assert res_a["technical_failure"]["present"] is True
    assert res_b["technical_failure"]["present"] is False
    # both produced a (non-compiling) candidate, so both stay SCORED
    assert res_a["outcome"] == res_b["outcome"] == "SCORED"
    assert res_a["final_candidate"]["round"] == res_b["final_candidate"]["round"] == 0


# =====================================================================
# 5. exact cell-set verification (missing / duplicate / 30 unique cells)
# =====================================================================
def _synth_cells() -> ExperimentConfig:
    cfg = ExperimentConfig()
    cfg.experiment_id = "pol-cells"
    cfg.targets = ["pktdec", "binint", "rld", "cksum", "kvparse"]
    cfg.arms = ["A", "B", "C"]
    cfg.repetitions = 2
    cfg.n_heldout = 10
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS
    return cfg


def _write_cell(root: Path, tid: str, arm: str, rep: int,
                no_candidate: bool = False) -> None:
    """Schema-complete synthetic artifact pair (no compilation, no model)."""
    run_id = f"{tid}_arm{arm}_rep{rep}"
    d = root / tid / f"arm{arm}_rep{rep}"
    d.mkdir(parents=True, exist_ok=True)
    n = 10
    if no_candidate:
        outcome, status, category = "NO_CANDIDATE", "error", "model_call"
        fc = {"present": False, "round": None, "tag": None,
              "compiles": False, "path": None}
        tf = {"present": True, "category": category, "stage": "initial",
              "round": 0, "call_type": "implementer",
              "finish_reason": "length", "initial_generation": True,
              "refinement": False, "candidate_available": False,
              "model_calls_used": 1, "http_attempts": 1}
        final = {"round": None, "compiles": False, "agreement": 0.0, "n": n}
        initial = None
        scoring = "predefined_zero_no_candidate"
    else:
        (d / "candidates").mkdir(parents=True, exist_ok=True)
        (d / "candidates" / "round0_initial.c").write_text(GOOD_C)
        outcome, status, category = "SCORED", "ok", None
        fc = {"present": True, "round": 0, "tag": "initial", "compiles": True,
              "path": "candidates/round0_initial.c"}
        tf = {"present": False, "category": None, "stage": None, "round": None,
              "call_type": None, "finish_reason": None,
              "initial_generation": False, "refinement": False,
              "candidate_available": True, "model_calls_used": 1,
              "http_attempts": 1}
        final = {"round": 0, "compiles": True, "agreement": 50.0, "n": n}
        initial = {"round": 0, "compiles": True, "agreement": 50.0, "n": n}
        scoring = "measured"
    (d / "run_result.json").write_text(json.dumps({
        "run_id": run_id, "target_id": tid, "arm": arm, "rep": rep,
        "status": status, "outcome": outcome, "final_candidate": fc,
        "technical_failure": tf, "failure_category": category,
        "backend": {"kind": "fake", "model": "m",
                    "max_tokens": FROZEN_MAX_TOKENS, "experimental": True},
        "provenance": provenance_run_block(_synth_provenance()),
        "model_failure": None, "experimental": True, "notes": [],
        "compile_attempts": 1, "compile_failures": 0, "rounds_used": 0,
        "model_calls": 1, "http_attempts": 1,
        "usage": {"available": True, "prompt_tokens": 10,
                  "completion_tokens": 10, "calls_without_usage": 0},
        "oracle_execs": 1, "candidate_execs": 1, "wall_clock_s": 1.0,
        "counterexamples_recorded": 0, "counterexamples_disclosed": 0,
    }), encoding="utf-8")
    (d / "eval.json").write_text(json.dumps({
        "run_dir": str(d), "heldout_n": n, "result": outcome,
        "scoring": scoring,
        "terminal_candidate": {"present": fc["present"], "round": fc["round"],
                               "compiles": fc["compiles"],
                               "agreement": final["agreement"], "n": n,
                               "source_tags": ["initial"] if fc["present"] else [],
                               "rounds_saved": [0] if fc["present"] else []},
        "initial": initial, "final": final,
        "rounds": [final] if fc["present"] else [],
        "oracle_execs": 1, "candidate_execs": 1,
    }), encoding="utf-8")


def _synthetic_experiment(tmp_path: Path, no_candidate_cell=None):
    cfg = _synth_cells()
    root = tmp_path / "exp"
    for tid, arm, rep in expected_cells(cfg):
        _write_cell(root, tid, arm, rep,
                    no_candidate=(no_candidate_cell == (tid, arm, rep)))
    (root / "experiment_config.json").write_text(json.dumps(
        {"experiment_id": cfg.experiment_id,
         "backend": {"kind": "fake", "model": "m",
                     "max_tokens": cfg.backend.max_tokens},
         "provenance": _synth_provenance()}))
    summary = {f"{tid}/arm{arm}_rep{rep}": {"target": tid}
               for tid, arm, rep in expected_cells(cfg)}
    (root / "eval_summary.json").write_text(json.dumps(summary))
    build_report(cfg, root)
    return cfg, root


def test_verify_ok_on_thirty_unique_cells(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path)
    res = verify_artifacts(cfg, root)
    assert res["ok"], res["errors"]
    assert res["n_expected"] == 30
    assert res["n_present"] == 30
    assert res["n_evaluated"] == 30
    assert res["n_scored"] == 30
    assert res["n_pipeline_defects"] == 0
    assert res["n_duplicate_cells"] == 0


def test_verify_accepts_a_legitimate_no_candidate_cell(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path,
                                      no_candidate_cell=("rld", "C", 1))
    res = verify_artifacts(cfg, root)
    assert res["ok"], res["errors"]
    assert res["n_no_candidate"] == 1
    assert res["n_scored"] == 29
    assert res["n_pipeline_defects"] == 0


def test_verify_fails_on_one_missing_cell(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path)
    shutil.rmtree(root / "kvparse" / "armB_rep1")
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("MISSING RUN DIR: kvparse/armB_rep1" in e for e in res["errors"])
    assert res["n_pipeline_defects"] >= 1


def test_verify_fails_on_one_duplicate_cell(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path)
    rep = json.loads((root / "report.json").read_text())
    rep["runs"].append(dict(rep["runs"][0]))          # duplicate cell row
    (root / "report.json").write_text(json.dumps(rep))
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("DUPLICATE CELL" in e for e in res["errors"])
    assert res["n_duplicate_cells"] >= 1


def test_verify_fails_on_missing_eval_json_as_pipeline_defect(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path)
    (root / "binint" / "armC_rep0" / "eval.json").unlink()
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("MISSING EVAL ARTIFACT: binint_armC_rep0" in e
               for e in res["errors"])
    assert any("pipeline defect" in d for d in res["pipeline_defects"])
    assert res["n_evaluated"] == 29


def test_verify_fails_on_unclassified_technical_failure(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path)
    p = root / "cksum" / "armA_rep0" / "run_result.json"
    res_json = json.loads(p.read_text())
    res_json["status"] = "error"
    res_json["failure_category"] = None
    res_json["technical_failure"] = {"present": False, "category": None,
                                     "initial_generation": False,
                                     "refinement": False}
    p.write_text(json.dumps(res_json))
    build_report(cfg, root)
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("UNCLASSIFIED technical failure" in e for e in res["errors"])


def test_verify_fails_on_candidate_metadata_mismatch(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path)
    p = root / "pktdec" / "armC_rep1" / "eval.json"
    ev = json.loads(p.read_text())
    ev["final"]["round"] = 7                      # disagrees with run_result
    p.write_text(json.dumps(ev))
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("INCONSISTENT final.round" in e for e in res["errors"])


def test_verify_fails_on_missing_candidate_file(tmp_path):
    cfg, root = _synthetic_experiment(tmp_path)
    (root / "pktdec" / "armA_rep0" / "candidates" / "round0_initial.c").unlink()
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("MISSING candidate file" in e for e in res["errors"])


def test_verify_reports_case_b_style_refinement_failure(tmp_path):
    """A refinement failure with a kept candidate must verify cleanly."""
    cfg, root = _synthetic_experiment(tmp_path)
    p = root / "binint" / "armC_rep1" / "run_result.json"
    res_json = json.loads(p.read_text())
    res_json["status"] = "error"
    res_json["failure_category"] = "model_call"
    res_json["technical_failure"] = {
        "present": True, "category": "model_call", "stage": "refinement",
        "round": 1, "call_type": "analyst", "finish_reason": "length",
        "initial_generation": False, "refinement": True,
        "candidate_available": True, "model_calls_used": 3, "http_attempts": 3}
    p.write_text(json.dumps(res_json))
    build_report(cfg, root)          # report must reflect the mutated state
    res = verify_artifacts(cfg, root)
    assert res["ok"], res["errors"]
    assert res["n_technical_failures"] == 1
    assert res["n_model_call_failures"] == 1
    assert res["n_truncations"] == 1
    assert res["n_scored"] == 30


@pytest.mark.parametrize("arm", ["A", "B", "C"])
def test_every_arm_gets_a_terminal_state(built_targets, tmp_path, arm):
    cfg = _cfg(f"pol-arm-{arm}", arm)
    _exp, run_dir = _run(cfg, tmp_path, [_truncated()])
    res = _result(run_dir)
    assert res["outcome"] == "NO_CANDIDATE"
    assert res["technical_failure"]["initial_generation"] is True
