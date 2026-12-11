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
    _sanitize_backend_describe,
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


def _rewrite_all_fingerprints(root: Path, fingerprint: str, components: dict) -> None:
    manifest_path = root / "benchmark_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["config_fingerprint"] = fingerprint
    manifest["config_components"] = components
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")

    report_path = root / "benchmark_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["config_fingerprint"] = fingerprint
    report["config_components"] = components
    if isinstance(report.get("controlled_constants"), dict):
        report["controlled_constants"]["config_fingerprint"] = fingerprint
        report["controlled_constants"]["config_components"] = components
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")

    for exp_cfg_path in sorted(root.glob("*/experiment_config.json")):
        exp_cfg = json.loads(exp_cfg_path.read_text(encoding="utf-8"))
        exp_cfg["config_fingerprint"] = fingerprint
        exp_cfg["config_components"] = components
        exp_cfg_path.write_text(json.dumps(exp_cfg, indent=2, sort_keys=True), encoding="utf-8")

    for cell_meta_path in sorted(root.glob("*/*/arm*_rep*/cell_meta.json")):
        cell_meta = json.loads(cell_meta_path.read_text(encoding="utf-8"))
        cell_meta["config_fingerprint"] = fingerprint
        cell_meta["config_components"] = components
        cell_meta_path.write_text(json.dumps(cell_meta, indent=2, sort_keys=True), encoding="utf-8")


def test_backend_metadata_sanitization_redacts_nested_secrets_urls_and_headers():
    secret_a = "secret-alpha-123"
    secret_b = "secret-beta-456"
    data = {
        "kind": "openai_compat",
        "model": "test-model",
        "base_url": f"https://user:{secret_a}@example.test/v1?api_key={secret_a}&mode=ok",
        "api_key": secret_a,
        "extra_headers": {
            "Authorization": f"Bearer {secret_a}",
            "X-Normal": "visible",
        },
        "extra_body": {
            "access_token": secret_a,
            "nested": {"client_secret": secret_a, "items": [{"token": secret_a}, "Bearer " + secret_a]},
            "note": f"api_key={secret_a} https://user:{secret_a}@host.test/x?token={secret_a}",
        },
    }
    changed = copy.deepcopy(data)
    changed["base_url"] = f"https://other:{secret_b}@example.test/v1?api_key={secret_b}&mode=ok"
    changed["api_key"] = secret_b
    changed["extra_headers"]["Authorization"] = f"Bearer {secret_b}"
    changed["extra_body"]["access_token"] = secret_b
    changed["extra_body"]["nested"]["client_secret"] = secret_b
    changed["extra_body"]["nested"]["items"] = [{"token": secret_b}, "Bearer " + secret_b]
    changed["extra_body"]["note"] = f"api_key={secret_b} https://user:{secret_b}@host.test/x?token={secret_b}"

    sanitized = _sanitize_backend_describe(data)
    sanitized_changed = _sanitize_backend_describe(changed)
    serialized = json.dumps(sanitized, sort_keys=True)

    assert secret_a not in serialized
    assert secret_b not in json.dumps(sanitized_changed, sort_keys=True)
    assert "api_key" not in sanitized
    assert sanitized["base_url"].startswith("https://[REDACTED]:[REDACTED]@example.test/v1?")
    assert "mode=ok" in sanitized["base_url"]
    assert sanitized["extra_headers"] == {
        "Authorization": "[REDACTED]",
        "X-Normal": "visible",
    }
    assert sanitized["extra_body"]["access_token"] == "[REDACTED]"
    assert sanitized["extra_body"]["nested"]["client_secret"] == "[REDACTED]"
    # Secret rotation alone must not change sanitized backend identity.
    assert sanitized == sanitized_changed


def test_verify_rejects_consistently_rewritten_metadata_against_expected_cfg(tmp_path, built_targets):
    root = tmp_path / "bench_consistent_tamper"
    _report, cfg = _run_mock_benchmark(root)
    manifest = json.loads((root / "benchmark_manifest.json").read_text(encoding="utf-8"))
    stored_components = manifest["config_components"]
    changed_cfg = copy.deepcopy(cfg)
    changed_cfg.model_seed += 1
    tampered_fp, tampered_components = compute_benchmark_config_fingerprint(
        changed_cfg,
        backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
        agent_mode=AGENT_MODE_DETERMINISTIC,
        deep_re=False,
        split_hashes=stored_components["split_hashes"],
        analysis_tool_settings=stored_components["analysis_tool_settings"],
    )
    _rewrite_all_fingerprints(root, tampered_fp, tampered_components)

    suite = verify_benchmark_suite(
        root,
        expected_cfg=cfg,
        expected_agent_mode=AGENT_MODE_DETERMINISTIC,
        expected_deep_re=False,
        expected_backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
    )
    assert suite["ok"] is False
    assert suite["config_fingerprint_ok"] is False
    assert any("independent recomputation" in error for error in suite["errors"])


def test_verify_rejects_split_tamper_even_when_all_conditions_match_each_other(tmp_path, built_targets):
    root = tmp_path / "bench_split_tamper"
    _report, cfg = _run_mock_benchmark(root)
    # Mutate the same actual split input in shared + every condition copy so
    # cross-condition split agreement still holds, but stored components no longer
    # match independently recomputed split hashes.
    split_paths = [root / "shared_splits" / "pktdec.initial.hex"]
    split_paths.extend(sorted(root.glob("*/splits/pktdec.initial.hex")))
    for split_path in split_paths:
        split_path.write_bytes(split_path.read_bytes() + b"\n")

    suite = verify_benchmark_suite(
        root,
        expected_cfg=cfg,
        expected_agent_mode=AGENT_MODE_DETERMINISTIC,
        expected_deep_re=False,
        expected_backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
    )
    assert suite["ok"] is False
    assert suite["config_fingerprint_ok"] is False
    assert any("independent recomputation" in error for error in suite["errors"])


def test_missing_malformed_and_partial_condition_metadata_reject_resume(tmp_path, built_targets):
    root = tmp_path / "bench_condition_metadata"
    _report, cfg = _run_mock_benchmark(root)
    arm_b_cfg = root / "arm_b" / "experiment_config.json"
    original_arm_b = arm_b_cfg.read_bytes()

    arm_b_cfg.unlink()
    before = _snapshot(root)
    with pytest.raises(BenchmarkResumeMismatchError, match="arm_b/experiment_config.json"):
        _resume(cfg, root)
    assert _snapshot(root) == before

    arm_b_cfg.write_bytes(original_arm_b)
    arm_b_cfg.write_text("{broken json", encoding="utf-8")
    before = _snapshot(root)
    with pytest.raises(BenchmarkResumeMismatchError, match="arm_b/experiment_config.json"):
        _resume(cfg, root)
    assert _snapshot(root) == before

    parsed = json.loads(original_arm_b.decode("utf-8"))
    parsed.pop("config_components", None)
    arm_b_cfg.write_text(json.dumps(parsed, indent=2, sort_keys=True), encoding="utf-8")
    before = _snapshot(root)
    with pytest.raises(BenchmarkResumeMismatchError, match="config_components"):
        _resume(cfg, root)
    assert _snapshot(root) == before
