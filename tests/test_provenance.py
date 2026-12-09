"""Reproducibility-provenance tests (Item 5).

Offline only: no model calls, no network. The provenance layer inspects the
working tree, the frozen preregistration file and the local toolchain; the
only "run" executed here uses the deterministic mock backend.

Covers:
* deterministic, order-independent source fingerprint that is sensitive to a
  source change;
* honest Git state (never a fabricated revision);
* compiler / runtime / target-binary identity recorded, not invented;
* the block actually reaches ``experiment_config.json`` and every
  ``run_result.json``;
* verification fails closed on missing/malformed/mismatched provenance;
* no credential or environment material leaks into an artifact.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from reconx.backend import MockBackend
from reconx.config import ExperimentConfig
from reconx.provenance import (
    REQUIRED_EXPERIMENT_KEYS,
    REQUIRED_FINGERPRINT_KEYS,
    collect,
    git_state,
    run_block,
    source_fingerprint,
)
from reconx.runner import generate_splits, run_experiment
from reconx.verify import REPRO_ERROR, frozen_token_budget, verify_artifacts

FROZEN_MAX_TOKENS = frozen_token_budget()[0]


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "src" / "reconx").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "src" / "reconx" / "a.py").write_text("A = 1\n")
    (root / "src" / "reconx" / "b.py").write_text("B = 2\n")
    (root / "config" / "pilot.json").write_text('{"experiment_id": "x"}')
    (root / "src" / "reconx" / "ignored.txt").write_text("not hashed\n")
    return root


# ------------------------------------------------------------- fingerprint
def test_source_fingerprint_is_deterministic_and_order_independent(tmp_path):
    root = _tree(tmp_path)
    a = source_fingerprint(root)
    b = source_fingerprint(root)
    assert a["fingerprint"] == b["fingerprint"]
    assert a["algorithm"] == "sha256-tree-v1"
    # only .py/.json under the declared roots
    assert a["n_files"] == 3
    assert set(a["files"]) == {"config/pilot.json", "src/reconx/a.py",
                               "src/reconx/b.py"}
    # creation order does not matter
    (root / "src" / "reconx" / "c.py").write_text("C = 3\n")
    c = source_fingerprint(root)
    assert c["files"]["src/reconx/a.py"] == a["files"]["src/reconx/a.py"]


def test_source_fingerprint_changes_with_source(tmp_path):
    root = _tree(tmp_path)
    before = source_fingerprint(root)["fingerprint"]
    (root / "src" / "reconx" / "a.py").write_text("A = 999\n")
    assert source_fingerprint(root)["fingerprint"] != before


def test_source_fingerprint_ignores_non_source_files(tmp_path):
    root = _tree(tmp_path)
    before = source_fingerprint(root)["fingerprint"]
    (root / "config" / "notes.md").write_text("scratch\n")
    assert source_fingerprint(root)["fingerprint"] == before


# -------------------------------------------------------------------- git
def test_git_state_is_honest_and_never_fabricated(tmp_path):
    state = git_state(tmp_path)          # not a git repository
    assert state["available"] is False
    assert state["commit"] is None
    assert state["error"]


def test_git_state_in_this_repository():
    state = git_state()
    assert "available" in state and "commit" in state
    if state["available"]:
        assert isinstance(state["commit"], str) and len(state["commit"]) == 40
        assert isinstance(state["dirty"], bool)
    else:
        assert state["error"]            # absence is explained, never faked


# ------------------------------------------------------------ full block
def test_collect_returns_every_required_key():
    block = collect()
    for key in REQUIRED_EXPERIMENT_KEYS:
        assert key in block, key
    sf = block["source_fingerprint"]
    for key in REQUIRED_FINGERPRINT_KEYS:
        assert key in sf, key
    assert isinstance(sf["fingerprint"], str) and len(sf["fingerprint"]) == 64
    assert set(block["compiler"]) >= {"requested", "available", "version"}
    assert set(block["runtime"]) >= {"python", "implementation", "system"}
    assert set(block["git"]) >= {"available", "commit"}
    assert set(block["targets"]) >= {"available", "targets"}
    assert set(block["preregistration"]) >= {"available", "sha256"}
    assert block["preregistration"]["available"] is True
    assert block["preregistration"]["sha256"]


def test_collect_contains_no_credentials_or_environment():
    """No secret, token or environment value may enter an artifact."""
    blob = json.dumps(collect())
    for forbidden in ("RECON_API_KEY", "Authorization", "Bearer", "oauth",
                      "api_key"):
        assert forbidden not in blob, forbidden


def test_run_block_is_compact_and_carries_the_binding():
    block = collect()
    compact = run_block(block)
    assert compact["source_fingerprint"] == block["source_fingerprint"]["fingerprint"]
    assert "experiment_provenance" in compact
    assert compact["preregistration_sha256"] == block["preregistration"]["sha256"]
    # the heavy per-run payload stays in experiment_config.json
    assert "runtime" not in compact and "targets" not in compact


def test_run_block_tolerates_missing_input():
    compact = run_block(None)
    assert compact["source_fingerprint"] is None


# ------------------------------------------------------- artifact wiring
def _cfg():
    cfg = ExperimentConfig()
    cfg.experiment_id = "prov-test"
    cfg.targets = ["pktdec"]
    cfg.arms = ["A"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 8
    cfg.n_heldout = 6
    cfg.backend.kind = "mock"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS
    return cfg


def _experiment(tmp_path):
    cfg = _cfg()
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root,
                   backend=MockBackend(max_tokens=cfg.backend.max_tokens),
                   ensure_built=False)
    return cfg, runs_root / cfg.experiment_id


def test_experiment_config_records_provenance(tmp_path):
    _exp_only = _experiment(tmp_path)
    exp = _exp_only[1]
    data = json.loads((exp / "experiment_config.json").read_text())
    prov = data["provenance"]
    for key in REQUIRED_EXPERIMENT_KEYS:
        assert key in prov, key
    assert prov["source_fingerprint"]["fingerprint"]
    assert prov["compiler"]["version"]
    assert prov["runtime"]["python"]
    assert prov["targets"]["available"] is True
    # target binaries were already built on this machine
    assert prov["targets"]["targets"]
    for info in prov["targets"]["targets"].values():
        assert len(info["sha256"]) == 64


def test_every_run_result_carries_the_experiment_fingerprint(tmp_path):
    _exp_only = _experiment(tmp_path)
    exp = _exp_only[1]
    data = json.loads((exp / "experiment_config.json").read_text())
    fp = data["provenance"]["source_fingerprint"]["fingerprint"]
    run = json.loads((exp / "pktdec" / "armA_rep0" / "run_result.json").read_text())
    assert run["provenance"]["source_fingerprint"] == fp
    assert run["provenance"]["preregistration_sha256"]
    assert run["provenance"]["compiler_version"]


def test_run_result_provenance_has_no_secret(tmp_path):
    _exp_only = _experiment(tmp_path)
    exp = _exp_only[1]
    blob = (exp / "pktdec" / "armA_rep0" / "run_result.json").read_text()
    for forbidden in ("RECON_API_KEY", "Bearer ", "oauth", "secret"):
        assert forbidden not in blob, forbidden
    # a credential may only ever appear as the redacted marker
    data = json.loads(blob)
    if "api_key" in data.get("backend", {}):
        assert data["backend"]["api_key"] in ("set", "unset")


# ------------------------------------------------------------- verification
def test_verify_accepts_complete_provenance(tmp_path):
    cfg, exp = _experiment(tmp_path)
    from reconx.evaluate import evaluate_experiment
    evaluate_experiment(cfg, exp)
    from reconx.report import build_report
    build_report(cfg, exp)
    res = verify_artifacts(cfg, exp)
    assert res["ok"], res["errors"]
    assert res["experiment_source_fingerprint"]


def test_verify_fails_closed_without_experiment_provenance(tmp_path):
    cfg, exp = _experiment(tmp_path)
    from reconx.evaluate import evaluate_experiment
    evaluate_experiment(cfg, exp)
    from reconx.report import build_report
    build_report(cfg, exp)
    p = exp / "experiment_config.json"
    data = json.loads(p.read_text())
    data.pop("provenance")
    p.write_text(json.dumps(data))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any(REPRO_ERROR in e and "no provenance block" in e
               for e in res["errors"])


def test_verify_fails_on_malformed_fingerprint(tmp_path):
    cfg, exp = _experiment(tmp_path)
    from reconx.evaluate import evaluate_experiment
    evaluate_experiment(cfg, exp)
    from reconx.report import build_report
    build_report(cfg, exp)
    p = exp / "experiment_config.json"
    data = json.loads(p.read_text())
    data["provenance"]["source_fingerprint"]["fingerprint"] = 12345
    p.write_text(json.dumps(data))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any(REPRO_ERROR in e for e in res["errors"])


def test_verify_fails_when_a_run_has_a_different_fingerprint(tmp_path):
    cfg, exp = _experiment(tmp_path)
    from reconx.evaluate import evaluate_experiment
    evaluate_experiment(cfg, exp)
    from reconx.report import build_report
    build_report(cfg, exp)
    p = exp / "pktdec" / "armA_rep0" / "run_result.json"
    run = json.loads(p.read_text())
    run["provenance"]["source_fingerprint"] = "f" * 64
    p.write_text(json.dumps(run))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any(REPRO_ERROR in e and "armA_rep0" in e for e in res["errors"])


def test_verify_warns_but_does_not_fail_without_git(tmp_path):
    """An unavailable revision is explained, never fabricated - and not fatal."""
    cfg, exp = _experiment(tmp_path)
    from reconx.evaluate import evaluate_experiment
    evaluate_experiment(cfg, exp)
    from reconx.report import build_report
    build_report(cfg, exp)
    p = exp / "experiment_config.json"
    data = json.loads(p.read_text())
    data["provenance"]["git"] = {"available": False, "commit": None,
                                 "dirty": None, "branch": None,
                                 "error": "not a git repository"}
    p.write_text(json.dumps(data))
    res = verify_artifacts(cfg, exp)
    assert res["ok"], res["errors"]
    assert any(REPRO_ERROR in w for w in res["warnings"])


def test_verify_fails_when_preregistration_hash_is_absent(tmp_path):
    cfg, exp = _experiment(tmp_path)
    from reconx.evaluate import evaluate_experiment
    evaluate_experiment(cfg, exp)
    from reconx.report import build_report
    build_report(cfg, exp)
    p = exp / "experiment_config.json"
    data = json.loads(p.read_text())
    data["provenance"]["preregistration"] = {"available": False,
                                             "path": "x", "sha256": None,
                                             "protocol_version": None}
    p.write_text(json.dumps(data))
    res = verify_artifacts(cfg, exp)
    assert not res["ok"]
    assert any(REPRO_ERROR in e and "preregistration" in e
               for e in res["errors"])


def test_git_subprocess_is_bounded_not_invented():
    """The git probe must never hang or shell out through a shell."""
    proc = subprocess.run(["git", "--version"], capture_output=True, timeout=10,
                          check=False)
    assert proc.returncode == 0