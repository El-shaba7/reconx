"""Regression tests for the relative-path compilation defect.

Root cause (pilot-real-20261016-013424): the pilot was launched with a
relative `--runs-root`, so `compile_candidate()` handed gcc a source path
that was relative to the repository cwd while running gcc with
`cwd=workdir` — gcc resolved the source against the workdir and died with
`cc1: fatal error ... No such file or directory` on all 36 pktdec compiles,
without ever seeing the model output.  The fix resolves the workdir to an
absolute path before invoking the compiler.

These tests use the real local gcc (fast, deterministic) and mocked model
backends (no model credits, no network).
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from reconx.arms import RunContext
from reconx.backend import BackendBase, ModelResponse
from reconx.candidate import compile_candidate
from reconx.config import ExperimentConfig
from reconx.runner import generate_splits, run_experiment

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
    this is not valid C at all !!!
    return 0;
}
"""


@pytest.mark.parametrize("relative", [False, True])
def test_compile_candidate_with_relative_workdir(tmp_path, monkeypatch, relative):
    """gcc must receive an absolute source path however workdir is given."""
    monkeypatch.chdir(tmp_path)
    workdir = Path("runs") / "rel" / "round0" if relative else tmp_path / "abs" / "round0"
    cand = compile_candidate(GOOD_C, workdir, cc="gcc")
    assert cand.ok is True, cand.compile_stderr
    assert cand.binary is not None and Path(cand.binary).is_absolute()
    assert Path(cand.binary).exists()


def test_invalid_c_fails_with_real_diagnostic_not_path_error(tmp_path, monkeypatch):
    """Genuine invalid C is still a candidate failure, with gcc's diagnostic."""
    monkeypatch.chdir(tmp_path)
    cand = compile_candidate(BAD_C, Path("runs") / "bad" / "round0", cc="gcc")
    assert cand.ok is False
    assert cand.binary is None
    assert "error:" in cand.compile_stderr
    assert "No such file or directory" not in cand.compile_stderr


def test_run_result_schema_has_compile_diagnostics():
    """run_result.json carries the bounded per-attempt diagnostics field."""
    assert "compile_diagnostics" in {f.name for f in dataclasses.fields(RunContext)}


class _Backend(BackendBase):
    """Mocked model backend returning fixed source. NON-EXPERIMENTAL use only."""

    experimental = True
    model_id = "fake-model"

    def __init__(self, source: str):
        self.source = source

    def describe(self):
        return {"kind": "fake", "model": self.model_id, "experimental": True}

    def chat(self, messages, *, role=None, seed=None):
        return ModelResponse(
            text=f"```c\n{self.source}```\n", ok=True, model=self.model_id,
            usage_available=False, http_attempts=0, latency_ms=1,
            finish_reason="stop", response_model=self.model_id)


def _tiny_cfg(experiment_id: str) -> ExperimentConfig:
    cfg = ExperimentConfig()
    cfg.experiment_id = experiment_id
    cfg.targets = ["pktdec"]
    cfg.n_initial = 5
    cfg.n_refinement = 10
    cfg.n_heldout = 15
    cfg.repetitions = 1
    cfg.arms = ["A"]
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "fake-model"
    return cfg


def test_e2e_armA_with_relative_runs_root(built_targets, tmp_path, monkeypatch):
    """End-to-end Arm A under a relative runs-root: compiles and executes.

    This is the exact pilot trigger (relative --runs-root).  Pre-fix the
    run ended candidate_broken with cc1 'No such file'; post-fix the
    compiling echo candidate reaches differential testing.
    """
    monkeypatch.chdir(tmp_path)
    cfg = _tiny_cfg("pathfix-e2e")
    runs_root = Path("runs")
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=_Backend(GOOD_C), ensure_built=False)
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armA_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["status"] == "ok"
    assert res["final_candidate_compiles"] is True
    assert res["failure_category"] is None
    assert res["compile_attempts"] == 1
    assert res["compile_failures"] == 0
    assert res["compile_diagnostics"] == []
    assert res["counterexamples_recorded"] > 0   # diff actually ran
    assert res["candidate_execs"] > 0            # candidate actually executed
    assert (run_dir / "candidates" / "round0").exists()


def test_e2e_invalid_c_records_diagnostic_and_stays_broken(
        built_targets, tmp_path, monkeypatch):
    """Genuine invalid C: candidate_broken with the real gcc diagnostic kept."""
    monkeypatch.chdir(tmp_path)
    cfg = _tiny_cfg("pathfix-broken")
    runs_root = Path("runs")
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=_Backend(BAD_C), ensure_built=False)
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armA_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["status"] == "candidate_broken"
    assert res["failure_category"] is None      # genuine model failure, not infra
    assert res["final_candidate_compiles"] is False
    assert res["compile_attempts"] == 2
    assert res["compile_failures"] == 2
    assert len(res["compile_diagnostics"]) == 2
    for entry in res["compile_diagnostics"]:
        assert "error:" in entry["stderr"]     # real gcc diagnostic preserved
        assert "No such file or directory" not in entry["stderr"]
        assert len(entry["stderr"]) <= 500      # bounded
    # evaluation never started: no executions, no counterexamples
    assert res["candidate_execs"] == 0
    assert res["counterexamples_recorded"] == 0
