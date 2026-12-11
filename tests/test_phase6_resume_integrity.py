"""Phase 6 resume fingerprint, CLI, and verification integrity tests."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from reconx.__main__ import main as cli_main
from reconx.agent_runtime import AGENT_MODE_DETERMINISTIC, AGENT_MODE_LLM
from reconx.backend import MockBackend
from reconx.benchmark import (
    BenchmarkResumeMismatchError,
    compute_benchmark_config_fingerprint,
    run_full_benchmark,
)
from reconx.runner import smoke_config
from reconx.verify import frozen_token_budget, verify_benchmark_suite

FROZEN_MAX_TOKENS = frozen_token_budget()[0]


class FakeBackend:
    """Secret-free backend shape; no calls are made in these tests."""

    def __init__(self, *, kind: str = "mock", model: str = "mock-nonexperimental") -> None:
        self.kind = kind
        self.model = model

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "model": self.model,
            "seed": None,
            "max_tokens": FROZEN_MAX_TOKENS,
            "experimental": False,
            "api_key": "must-not-appear",
            "key_source": "must-not-appear",
        }


def _cfg():
    cfg = smoke_config()
    cfg.experiment_id = "phase6_resume_integrity"
    cfg.targets = ["pktdec"]
    cfg.repetitions = 1
    cfg.backend.kind = "mock"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS
    return cfg


def _split_hashes(label: bytes = b"") -> dict[str, dict[str, str]]:
    sha = hashlib.sha256(label).hexdigest()
    return {"pktdec": {"initial": sha, "refinement": sha, "heldout": sha}}


def _fingerprint(cfg=None, **overrides):
    base_cfg = _cfg() if cfg is None else cfg
    kwargs = {
        "backend": FakeBackend(),
        "agent_mode": AGENT_MODE_DETERMINISTIC,
        "deep_re": False,
        "split_hashes": _split_hashes(),
    }
    kwargs.update(overrides)
    return compute_benchmark_config_fingerprint(base_cfg, **kwargs)


def _run_mock_benchmark(root: Path, *, agent_mode: str = AGENT_MODE_DETERMINISTIC, deep_re: bool = False):
    cfg = _cfg()
    return run_full_benchmark(
        cfg,
        root,
        backend_factory=lambda _cfg_cond: MockBackend(max_tokens=FROZEN_MAX_TOKENS),
        ensure_built=False,
        progress=False,
        agent_mode=agent_mode,
        deep_re=deep_re,
        resume=False,
    ), cfg


def _resume(cfg, root: Path, *, agent_mode: str = AGENT_MODE_DETERMINISTIC, deep_re: bool = False):
    return run_full_benchmark(
        cfg,
        root,
        backend_factory=lambda _cfg_cond: MockBackend(max_tokens=FROZEN_MAX_TOKENS),
        ensure_built=False,
        progress=False,
        agent_mode=agent_mode,
        deep_re=deep_re,
        resume=True,
    )


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_fingerprint_deterministic_and_sensitive_to_model_backend_budgets_modes_and_seeds():
    base_fp, base_components = _fingerprint()
    base_fp2, base_components2 = _fingerprint()
    assert base_fp == base_fp2
    assert base_components == base_components2
    serialized = json.dumps(base_components, sort_keys=True)
    assert "must-not-appear" not in serialized
    assert "api_key" not in serialized
    assert "key_source" not in serialized

    changed_cfg = _cfg()
    changed_cfg.backend.model = "different-model"
    variants = []

    changed_model_fp, _ = _fingerprint(backend=FakeBackend(model="different-model"))
    variants.append(("model", changed_model_fp))
    changed_backend_fp, _ = _fingerprint(backend=FakeBackend(kind="openai_compat", model="different-model"))
    variants.append(("backend/model", changed_backend_fp))

    changed_cfg = _cfg()
    changed_cfg.budgets.rounds_max += 1
    changed_budget_fp, _ = _fingerprint(changed_cfg)
    variants.append(("budget", changed_budget_fp))

    changed_cfg = _cfg()
    changed_cfg.budgets.model_calls_max_per_run += 1
    changed_budget_fp, _ = _fingerprint(changed_cfg)
    variants.append(("budget.model_calls", changed_budget_fp))

    changed_cfg = _cfg()
    changed_cfg.model_seed += 1
    changed_seed_fp, _ = _fingerprint(changed_cfg)
    variants.append(("model_seed", changed_seed_fp))

    changed_cfg = _cfg()
    changed_cfg.generator_seed += 1
    changed_seed_fp, _ = _fingerprint(changed_cfg)
    variants.append(("generator_seed", changed_seed_fp))

    changed_cfg = _cfg()
    changed_cfg.repetitions += 1
    changed_reps_fp, _ = _fingerprint(changed_cfg)
    variants.append(("reps", changed_reps_fp))

    changed_cfg = _cfg()
    changed_cfg.targets = ["binint"]
    changed_targets_fp, _ = _fingerprint(changed_cfg, split_hashes={"binint": _split_hashes(b"x")["pktdec"]})
    variants.append(("targets", changed_targets_fp))

    changed_mode_fp, _ = _fingerprint(agent_mode=AGENT_MODE_LLM)
    variants.append(("agent_mode", changed_mode_fp))
    changed_deep_re_fp, _ = _fingerprint(deep_re=True)
    variants.append(("deep_re", changed_deep_re_fp))
    changed_splits_fp, _ = _fingerprint(split_hashes=_split_hashes(b"changed split"))
    variants.append(("split_hashes", changed_splits_fp))

    for name, variant_fp in variants:
        assert variant_fp != base_fp, name


def test_same_config_resumes_and_artifacts_are_preserved(tmp_path, built_targets):
    root = tmp_path / "bench"
    _report, cfg = _run_mock_benchmark(root)
    before_resume = _snapshot(root)
    resumed = _resume(cfg, root)
    assert resumed["resume_stats"]["executed_cells"] == 0
    assert resumed["resume_stats"]["skipped_cells"] == 5
    after_resume = _snapshot(root)
    # benchmark_report.json is intentionally rewritten by every successful
    # report render; protected per-cell/split evidence must not be rewritten.
    protected = [
        key for key in before_resume
        if key.startswith("shared_splits/") or key.endswith(("cell_meta.json", "run_result.json", "eval.json"))
    ]
    for key in protected:
        assert after_resume[key] == before_resume[key], key
    assert verify_benchmark_suite(root, expected_cfg=cfg)["ok"] is True


@pytest.mark.parametrize(
    "mutation",
    ["model", "backend", "budget", "model_seed", "generator_seed", "agent_mode", "deep_re"],
)
def test_incompatible_config_resume_rejected_without_touching_artifacts(tmp_path, built_targets, mutation):
    root = tmp_path / f"bench_{mutation}"
    _report, cfg = _run_mock_benchmark(root)
    changed = copy.deepcopy(cfg)
    agent_mode = AGENT_MODE_DETERMINISTIC
    deep_re = False
    if mutation == "model":
        # Mock's resolved model cannot change; verify model identity at the
        # fingerprint unit layer. Here test a resolved backend change instead.
        mutation = "backend"
    if mutation == "backend":
        changed.backend.kind = "openai_compat"
        changed.backend.base_url = "http://127.0.0.1:1"
        changed.backend.model = "changed-model"
    elif mutation == "budget":
        changed.budgets.rounds_max += 1
    elif mutation == "model_seed":
        changed.model_seed += 1
    elif mutation == "generator_seed":
        changed.generator_seed += 1
    elif mutation == "agent_mode":
        agent_mode = AGENT_MODE_LLM
    elif mutation == "deep_re":
        deep_re = True

    before = _snapshot(root)
    with pytest.raises(ValueError, match="configuration mismatch"):
        _resume(changed, root, agent_mode=agent_mode, deep_re=deep_re)
    after = _snapshot(root)
    assert after == before


def test_resume_rejects_same_seed_with_modified_split_manifest_without_touching_results(tmp_path, built_targets):
    root = tmp_path / "bench_split"
    _report, cfg = _run_mock_benchmark(root)
    split_file = root / "shared_splits" / "pktdec.initial.hex"
    original = split_file.read_bytes()
    assert original
    split_file.write_bytes(original + b"\n")
    before_failed_resume = _snapshot(root)
    with pytest.raises(BenchmarkResumeMismatchError, match="split_hashes"):
        _resume(cfg, root)
    assert _snapshot(root) == before_failed_resume


def test_legacy_unfingerprinted_completed_benchmark_rejected(tmp_path, built_targets):
    root = tmp_path / "bench_legacy"
    _report, cfg = _run_mock_benchmark(root)
    (root / "benchmark_manifest.json").unlink()
    before = _snapshot(root)
    with pytest.raises(BenchmarkResumeMismatchError, match="legacy/unfingerprinted"):
        _resume(cfg, root)
    assert _snapshot(root) == before


def test_tampered_cell_meta_rejected_and_suite_verification_fails(tmp_path, built_targets):
    root = tmp_path / "bench_tampered"
    _report, cfg = _run_mock_benchmark(root)
    cell_meta_path = root / "arm_a" / "pktdec" / "armA_rep0" / "cell_meta.json"
    meta = json.loads(cell_meta_path.read_text(encoding="utf-8"))
    meta["config_fingerprint"] = "tampered"
    cell_meta_path.write_text(json.dumps(meta), encoding="utf-8")

    before = _snapshot(root)
    with pytest.raises(BenchmarkResumeMismatchError, match="cell_meta"):
        _resume(cfg, root)
    assert _snapshot(root) == before

    suite = verify_benchmark_suite(root, expected_cfg=cfg)
    assert suite["ok"] is False
    assert suite["config_fingerprint_ok"] is False
    assert any("cell_meta" in error.lower() or "fingerprint" in error.lower() for error in suite["errors"])


def test_cli_resume_mismatch_exit_2_and_matching_resume_success(tmp_path, built_targets, capsys):
    root = tmp_path / "bench_cli"

    def args(*, resume: bool, reps: int) -> list[str]:
        out = [
            "benchmark",
            "--backend",
            "mock",
            "--targets",
            "pktdec",
            "--reps",
            str(reps),
            "--runs-root",
            str(root),
        ]
        if resume:
            out.append("--resume")
        return out

    rc_initial = cli_main(args(resume=False, reps=1))
    assert rc_initial == 0, capsys.readouterr().err
    capsys.readouterr()

    rc_match = cli_main(args(resume=True, reps=1))
    assert rc_match == 0, capsys.readouterr().err
    capsys.readouterr()

    rc_mismatch = cli_main(args(resume=True, reps=2))
    captured = capsys.readouterr()
    assert rc_mismatch == 2
    assert "mismatch" in captured.err.lower()
    assert "reps" in captured.err or "rep" in captured.err
