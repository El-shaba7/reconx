"""Artifact verification + read-only preflight.

Regression guard for the forensic finding on
``runs/pilot-real-20261016-020531/pilot-v1``: 30 runs executed but no
``eval.json`` / ``eval_summary.json`` / report existed, and nothing in the
workflow said so. ``verify_artifacts`` must fail loudly (nonzero) in exactly
that situation, and must never confuse ``status=ok`` with behavioral
correctness.

No network access and no real model calls: the mock backend is used, and the
NON-EXPERIMENTAL verdict is irrelevant to artifact verification.
"""

from __future__ import annotations

import json
import shutil

import pytest

from reconx.backend import MockBackend
from reconx.config import ExperimentConfig
from reconx.evaluate import evaluate_experiment
from reconx.preflight import preflight, render_preflight
from reconx.report import build_report
from reconx.runner import generate_splits, run_experiment
from reconx.verify import (
    expected_cells,
    frozen_token_budget,
    render_verification,
    verify_artifacts,
)

# the single frozen source of truth for the preregistered output budget
FROZEN_MAX_TOKENS = frozen_token_budget()[0]


def _cfg(experiment_id="vtest"):
    cfg = ExperimentConfig()
    cfg.experiment_id = experiment_id
    cfg.targets = ["pktdec"]
    cfg.n_initial = 5
    cfg.n_refinement = 10
    cfg.n_heldout = 15
    cfg.repetitions = 1
    cfg.arms = ["A"]
    cfg.backend.kind = "mock"
    # artifacts must carry the frozen preregistered token budget so that
    # `verify` can check every run against it
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS
    return cfg


@pytest.fixture()
def complete(tmp_path):
    """A fully evaluated + reported experiment (mock backend)."""
    cfg = _cfg()
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root,
                   backend=MockBackend(max_tokens=cfg.backend.max_tokens))
    evaluate_experiment(cfg, runs_root / cfg.experiment_id)
    build_report(cfg, runs_root / cfg.experiment_id)
    return cfg, runs_root / cfg.experiment_id


def _run_dir(exp, tid="pktdec", arm="A", rep=0):
    return exp / tid / f"arm{arm}_rep{rep}"


# ------------------------------------------------------------- happy path
def test_complete_experiment_verifies(complete):
    cfg, exp = complete
    res = verify_artifacts(cfg, exp)
    assert res["ok"], res["errors"]
    assert res["n_expected"] == 1
    assert res["n_present"] == 1
    assert res["n_evaluated"] == 1
    assert "VERIFY OK" in render_verification(res)
    # the note must deny that status=ok means correctness
    assert "execution record only" in res["note"]
    assert "held-out exact agreement" in res["note"]


def test_expected_cells_is_full_matrix():
    cfg = _cfg()
    cfg.targets = ["pktdec", "binint"]
    cfg.arms = ["A", "B", "C"]
    cfg.repetitions = 2
    assert len(expected_cells(cfg)) == 12


# ------------------------------------------- the observed pilot failure mode
def test_missing_eval_artifacts_fail_verification(complete):
    """The exact pilot failure: run_result.json files but no eval.json."""
    cfg, exp = complete
    shutil.rmtree(_run_dir(exp))          # drop the run's eval.json etc.
    run_dir = _run_dir(exp)
    run_dir.mkdir(parents=True)
    (run_dir / "run_result.json").write_text(json.dumps({
        "run_id": "pktdec_armA_rep0", "status": "ok", "experimental": True,
    }))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any("MISSING EVAL ARTIFACT: pktdec_armA_rep0" in e
               for e in res["errors"])
    assert res["n_evaluated"] == 0
    assert "VERIFY FAILED" in render_verification(res)


def test_missing_run_dir_fails_verification(complete):
    cfg, exp = complete
    shutil.rmtree(_run_dir(exp))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any("MISSING RUN DIR: pktdec/armA_rep0" in e for e in res["errors"])


def test_missing_report_fails_verification(complete):
    cfg, exp = complete
    (exp / "report.json").unlink()
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any("report.json" in e for e in res["errors"])


def test_missing_eval_summary_fails_verification(complete):
    cfg, exp = complete
    (exp / "eval_summary.json").unlink()
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any("eval_summary.json" in e for e in res["errors"])


# ------------------------------------------------- primary-metric integrity
def test_heldout_n_mismatch_fails_verification(complete):
    """The primary metric must come from the configured held-out split."""
    cfg, exp = complete
    p = _run_dir(exp) / "eval.json"
    ev = json.loads(p.read_text())
    ev["heldout_n"] = 3
    p.write_text(json.dumps(ev))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any("BAD heldout_n" in e for e in res["errors"])


def test_uncompilable_candidate_must_score_zero(complete):
    """Documented convention: no compilable candidate => agreement 0.0."""
    cfg, exp = complete
    p = _run_dir(exp) / "eval.json"
    ev = json.loads(p.read_text())
    ev["final"] = {"round": 0, "agreement": 42.0, "compiles": False, "n": 15}
    p.write_text(json.dumps(ev))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any("INCONSISTENT SCORE" in e for e in res["errors"])


def test_status_ok_is_not_treated_as_correctness(complete):
    """A compiling-but-wrong run verifies; verification is not a score check."""
    cfg, exp = complete
    p = _run_dir(exp) / "eval.json"
    ev = json.loads(p.read_text())
    ev["final"] = {"round": 0, "agreement": 0.0, "compiles": True, "n": 15}
    p.write_text(json.dumps(ev))
    res = verify_artifacts(cfg, exp)
    assert res["ok"], res["errors"]          # artifacts are consistent ...
    assert res["runs"][0]["final_agreement"] == 0.0   # ... score is just 0pp


def test_technical_failures_are_counted_even_without_eval(complete):
    cfg, exp = complete
    run_dir = _run_dir(exp)
    (run_dir / "eval.json").unlink()
    (run_dir / "run_result.json").write_text(json.dumps({
        "run_id": "pktdec_armA_rep0", "status": "error",
        "failure_category": "model_call", "experimental": True,
    }))
    res = verify_artifacts(cfg, exp)
    assert res["n_technical_failures"] == 1
    assert not res["ok"]


# --------------------------------------------------------------- preflight
def test_preflight_ok_on_fresh_dir(tmp_path):
    cfg = _cfg("fresh")
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "some-model"
    cfg.backend.api_key = "SUPER-SECRET-VALUE"
    res = preflight(cfg, tmp_path / "new-runs")
    assert res["ok"], res["errors"]
    assert res["info"]["expected_runs"] == 1
    assert res["info"]["splits"] == {"initial": 5, "refinement": 10,
                                     "heldout": 15}
    text = render_preflight(res)
    assert "SUPER-SECRET-VALUE" not in text
    assert "api_key=set" in text
    assert "max_tokens" in text
    assert "PREFLIGHT OK" in text
    assert "RECON_MAX_TOKENS" in text
    assert "NOT determined here" in text       # no unsubstantiated claim


def test_preflight_blocks_on_existing_populated_dir(complete):
    cfg, exp = complete
    res = preflight(cfg, exp.parent)
    assert not res["ok"]
    assert any("OUTPUT DIR NOT EMPTY" in e for e in res["errors"])
    assert "PREFLIGHT BLOCKED" in render_preflight(res)


def test_preflight_blocks_on_unconfigured_backend(tmp_path):
    cfg = _cfg("noconf")
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = ""
    cfg.backend.model = ""
    res = preflight(cfg, tmp_path / "r")
    assert not res["ok"]
    assert any("no model endpoint configured" in e for e in res["errors"])


def test_preflight_warns_on_mock_backend(tmp_path):
    cfg = _cfg("mockcfg")
    res = preflight(cfg, tmp_path / "r")
    assert any("NON-EXPERIMENTAL" in w for w in res["warnings"])
    assert any("admissible as evidence" in w for w in res["warnings"])


# -------------------------------------------------- token-budget consistency
def test_preflight_blocks_on_token_budget_mismatch(tmp_path, monkeypatch):
    """A RECON_MAX_TOKENS override must not silently diverge from the config."""
    cfg = _cfg("tb-mismatch")
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "some-model"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS      # committed value
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS
    monkeypatch.setenv("RECON_MAX_TOKENS", "4096")
    cfg.backend.max_tokens = 4096         # what _apply_env would produce
    res = preflight(cfg, tmp_path / "r")
    assert not res["ok"]
    assert any("TOKEN BUDGET MISMATCH" in e for e in res["errors"])
    assert any("BLOCKED_ON_HUMAN_TOKEN_BUDGET_DECISION" in e
               for e in res["errors"])
    assert "PREFLIGHT BLOCKED" in render_preflight(res)


def test_preflight_reports_consistent_token_budget_and_human_decision(tmp_path):
    cfg = _cfg("tb-ok")
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "some-model"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS
    res = preflight(cfg, tmp_path / "r")
    assert res["ok"], res["errors"]
    tb = res["info"]["token_budget"]
    assert tb["committed_config_value"] == FROZEN_MAX_TOKENS
    assert tb["effective_value"] == FROZEN_MAX_TOKENS
    assert tb["preregistered_value"] == FROZEN_MAX_TOKENS
    assert tb["matches_preregistration"] is True
    assert tb["consistent_with_config"] is True
    assert tb["env_override_present"] is False
    # the budget value itself is still a human decision
    assert "HUMAN_DECISION_REQUIRED" in tb["decision_status"]
    assert ("token budget       : committed="
            f"{FROZEN_MAX_TOKENS} effective={FROZEN_MAX_TOKENS}") in \
        render_preflight(res)


def test_load_config_captures_committed_max_tokens(tmp_path, monkeypatch):
    """The committed file value must be remembered across an env override."""
    from reconx.config import load_config
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps({
        "experiment_id": "tb-cfg", "targets": ["pktdec"], "arms": ["A"],
        "repetitions": 1, "n_initial": 3, "n_heldout": 5,
        "backend": {"kind": "openai_compat", "base_url": "https://x/v1",
                    "model": "m", "max_tokens": 8192},
    }))
    monkeypatch.setenv("RECON_BASE_URL", "https://x/v1")
    monkeypatch.setenv("RECON_MAX_TOKENS", "16384")
    cfg = load_config(path)
    assert cfg.backend.committed_max_tokens == 8192    # preregistered
    assert cfg.backend.max_tokens == 16384            # would be executed
    # never leaks into a redacted artifact description
    assert "committed_max_tokens" not in json.dumps(cfg.to_dict())
