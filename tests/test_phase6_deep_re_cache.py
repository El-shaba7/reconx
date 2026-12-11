"""Phase 6 deep RE cache identity tests.

These tests are deterministic and do not require Rizin or Ghidra to be
installed. Tool execution is monkeypatched at the
``reconx.deep_re_cache.run_observed`` boundary.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from reconx import deep_re_cache
from reconx.deep_re_cache import (
    DEEP_RE_CACHE_SCHEMA_VERSION,
    TOOL_NOT_APPLICABLE,
    TOOL_UNAVAILABLE,
    build_deep_re_cache_identity,
    deep_re_environment_identity,
    detect_ghidra_version,
    detect_rizin_version,
    is_cache_hit,
    normalize_analysis_settings,
)


def _identity(**overrides):
    settings = {
        "deep_re": True,
        "timeout_sec": 15.0,
        "ghidra_timeout_sec": 60.0,
        "max_functions": 32,
        "max_output_bytes": 65536,
        "mem_mb": 256,
        "post_script_sha256": "script-sha",
    }
    settings.update(overrides.pop("analysis_settings", {}))
    kwargs = {
        "binary_sha256": "a" * 64,
        "rizin_version": "0.7.0",
        "ghidra_version": "11.2",
        "selected_tools": ("ghidra", "rizin"),
        "analysis_settings": settings,
    }
    kwargs.update(overrides)
    return build_deep_re_cache_identity(**kwargs)


def test_same_identity_inputs_produce_same_key_and_selected_tools_are_sorted():
    key1, factors1 = _identity(selected_tools=("rizin", "ghidra", "rizin"))
    key2, factors2 = _identity(selected_tools=("ghidra", "rizin"))
    assert key1 == key2
    assert factors1 == factors2
    assert factors1["selected_tools"] == ["ghidra", "rizin"]
    assert factors1["cache_schema_version"] == DEEP_RE_CACHE_SCHEMA_VERSION


@pytest.mark.parametrize(
    "change",
    [
        {"binary_sha256": "b" * 64},
        {"rizin_version": "0.8.0"},
        {"ghidra_version": "11.3"},
        {"selected_tools": ("ghidra",)},
        {"analysis_settings": {"timeout_sec": 16.0}},
        {"analysis_settings": {"ghidra_timeout_sec": 61.0}},
        {"analysis_settings": {"per_function_timeout_sec": 16}},
        {"analysis_settings": {"max_functions": 33}},
        {"analysis_settings": {"max_output_bytes": 65537}},
        {"analysis_settings": {"mem_mb": 257}},
        {"analysis_settings": {"post_script_sha256": "other-script"}},
    ],
)
def test_each_identity_factor_invalidates_cache(change):
    base_key, _ = _identity()
    changed_key, changed_factors = _identity(**change)
    assert changed_key != base_key
    assert changed_factors["cache_schema_version"] == DEEP_RE_CACHE_SCHEMA_VERSION


def test_cache_schema_version_is_part_of_identity(monkeypatch):
    base_key, _ = _identity()
    monkeypatch.setattr(deep_re_cache, "DEEP_RE_CACHE_SCHEMA_VERSION", "deep-re-cache-v999")
    changed_key, changed_factors = _identity()
    assert changed_key != base_key
    assert changed_factors["cache_schema_version"] == "deep-re-cache-v999"


def test_unavailable_and_not_applicable_are_distinct_from_known_versions():
    known, known_factors = _identity(rizin_version="0.7.0")
    unavailable, unavailable_factors = _identity(rizin_version=TOOL_UNAVAILABLE)
    not_applicable, not_applicable_factors = _identity(rizin_version=TOOL_NOT_APPLICABLE)
    assert len({known, unavailable, not_applicable}) == 3
    assert known_factors["rizin_version"] == "0.7.0"
    assert unavailable_factors["rizin_version"] == TOOL_UNAVAILABLE
    assert not_applicable_factors["rizin_version"] == TOOL_NOT_APPLICABLE


def test_normalize_analysis_settings_coerces_numeric_types_deterministically():
    left = normalize_analysis_settings({"timeout_sec": 15, "max_functions": 32.0})
    right = normalize_analysis_settings({"timeout_sec": 15.0, "max_functions": 32})
    assert left == right
    assert left["timeout_sec"] == 15.0
    assert left["max_functions"] == 32


def _fake_obs(stdout=b"", stderr=b"", exit_code=0, timed_out=False, output_limit=False):
    return SimpleNamespace(
        stdout=stdout,
        stderr=stderr,
        exit_code=exit_code,
        timed_out=timed_out,
        output_limit=output_limit,
    )


def test_detect_rizin_version_success(monkeypatch):
    def fake_run(cmd, stdin, **kwargs):
        assert cmd == ["rizin", "-v"]
        assert stdin == b""
        assert kwargs["env"] is deep_re_cache.BASE_ENV
        return _fake_obs(stdout=b"rizin 0.7.0 @ linux-x86-64\n")

    monkeypatch.setattr(deep_re_cache, "run_observed", fake_run)
    assert detect_rizin_version("rizin") == "0.7.0"


@pytest.mark.parametrize(
    "obs",
    [
        _fake_obs(stdout=b"rizin 0.7.0\n", exit_code=1),
        _fake_obs(stdout=b"rizin 0.7.0\n", timed_out=True),
        _fake_obs(stdout=b"rizin 0.7.0\n", output_limit=True),
        _fake_obs(stdout=b"not a version\n"),
        _fake_obs(stdout=b"/tmp/secret/rizin 9.9.9\n"),
    ],
)
def test_detect_rizin_version_failures_return_unavailable(monkeypatch, obs):
    monkeypatch.setattr(deep_re_cache, "run_observed", lambda *a, **k: obs)
    assert detect_rizin_version("rizin") == TOOL_UNAVAILABLE


def test_detect_rizin_version_none_is_unavailable():
    assert detect_rizin_version(None) == TOOL_UNAVAILABLE


def test_detect_ghidra_version_from_application_properties(tmp_path):
    properties = tmp_path / "Ghidra" / "application.properties"
    properties.parent.mkdir(parents=True)
    properties.write_text("application.version=11.2\n", encoding="utf-8")
    exe = tmp_path / "support" / "analyzeHeadless"
    exe.parent.mkdir()
    exe.write_text("", encoding="utf-8")
    assert detect_ghidra_version(exe) == "11.2"


def test_detect_ghidra_version_fallback_command(monkeypatch):
    def fake_run(cmd, stdin, **kwargs):
        assert cmd == ["/opt/ghidra/support/analyzeHeadless"]
        return _fake_obs(stdout=b"Ghidra 11.4.2\n")

    monkeypatch.setattr(deep_re_cache, "run_observed", fake_run)
    assert detect_ghidra_version("/opt/ghidra/support/analyzeHeadless") == "11.4.2"


def test_detect_ghidra_version_failures_return_unavailable(monkeypatch):
    assert detect_ghidra_version(None) == TOOL_UNAVAILABLE
    monkeypatch.setattr(
        deep_re_cache,
        "run_observed",
        lambda *a, **k: _fake_obs(stdout=b"no version here\n"),
    )
    assert detect_ghidra_version("analyzeHeadless") == TOOL_UNAVAILABLE


def test_deep_re_environment_identity_disabled_uses_not_applicable(tmp_path):
    result = deep_re_environment_identity(
        deep_re=False,
        rizin_exe=tmp_path / "rizin",
        ghidra_exe=tmp_path / "analyzeHeadless",
        post_script_sha256="script-sha",
    )
    assert result["selected_tools"] == []
    assert result["rizin_version"] == TOOL_NOT_APPLICABLE
    assert result["ghidra_version"] == TOOL_NOT_APPLICABLE
    assert result["analysis_settings"]["deep_re"] is False
    assert result["analysis_settings"]["post_script_sha256"] == TOOL_NOT_APPLICABLE
    assert str(tmp_path) not in json.dumps(result)


def test_deep_re_environment_identity_selected_ghidra_without_script_hash():
    result = deep_re_environment_identity(
        deep_re=True,
        selected_tools=("ghidra",),
        ghidra_exe=None,
    )
    assert result["selected_tools"] == ["ghidra"]
    assert result["ghidra_version"] == TOOL_UNAVAILABLE
    assert result["rizin_version"] == TOOL_NOT_APPLICABLE
    assert result["analysis_settings"]["post_script_sha256"] == TOOL_UNAVAILABLE


def test_is_cache_hit_requires_exact_successful_entry():
    key, factors = _identity()
    payload = {
        "cache_ok": True,
        "cache_identity": factors,
        "cache_sha256": key,
        "cache_schema_version": DEEP_RE_CACHE_SCHEMA_VERSION,
    }
    assert is_cache_hit(payload, expected_identity=factors, expected_sha=key) is True
    assert is_cache_hit({**payload, "cache_ok": False}, expected_identity=factors, expected_sha=key) is False
    assert is_cache_hit({**payload, "cache_identity": {}}, expected_identity=factors, expected_sha=key) is False
    assert is_cache_hit({**payload, "cache_sha256": "other"}, expected_identity=factors, expected_sha=key) is False
    assert (
        is_cache_hit(
            {**payload, "cache_schema_version": "deep-re-cache-v1"},
            expected_identity=factors,
            expected_sha=key,
        )
        is False
    )
    assert is_cache_hit(None, expected_identity=factors, expected_sha=key) is False


def test_version_probes_respect_strict_caller_limits(monkeypatch):
    from reconx.config import ProcessLimits

    calls: list[dict] = []

    def fake_run(argv, stdin_bytes, **kwargs):
        calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        if "rizin" in str(argv[0]):
            return _fake_obs(stdout=b"rizin 0.7.0\n")
        return _fake_obs(stdout=b"Ghidra 11.4.2\n")

    monkeypatch.setattr(deep_re_cache, "run_observed", fake_run)
    limits = ProcessLimits(timeout_s=0.35, mem_mb=128, out_cap_bytes=2048)
    assert detect_rizin_version("rizin", limits=limits) == "0.7.0"
    assert detect_ghidra_version("/opt/ghidra/support/analyzeHeadless", limits=limits) == "11.4.2"

    assert calls
    for call in calls:
        kwargs = call["kwargs"]
        assert kwargs["timeout_s"] <= 0.35
        assert kwargs["mem_mb"] <= 128
        assert kwargs["out_cap_bytes"] <= 2048


def test_environment_identity_caps_all_limits_and_per_function_timeout_never_zero(monkeypatch):
    from reconx.config import ProcessLimits

    calls: list[dict] = []

    def fake_run(argv, stdin_bytes, **kwargs):
        calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        if "rizin" in str(argv[0]):
            return _fake_obs(stdout=b"rizin 0.7.0\n")
        return _fake_obs(stdout=b"Ghidra 11.4.2\n")

    monkeypatch.setattr(deep_re_cache, "run_observed", fake_run)
    limits = ProcessLimits(timeout_s=0.35, mem_mb=128, out_cap_bytes=2048)
    result = deep_re_environment_identity(
        deep_re=True,
        limits=limits,
        selected_tools=("ghidra", "rizin"),
        rizin_exe="rizin",
        ghidra_exe="/opt/ghidra/support/analyzeHeadless",
        timeout_sec=99.0,
        ghidra_timeout_sec=99.0,
        per_function_timeout_sec=99,
        max_functions=16,
        max_output_bytes=999999,
        mem_mb=9999,
        post_script_sha256="script-sha",
    )

    settings = result["analysis_settings"]
    assert settings["timeout_sec"] <= 0.35
    assert settings["ghidra_timeout_sec"] <= 0.35
    assert settings["per_function_timeout_sec"] == 1
    assert settings["per_function_timeout_sec"] >= 1
    assert settings["mem_mb"] <= 128
    assert settings["max_output_bytes"] <= 2048

    assert calls
    for call in calls:
        kwargs = call["kwargs"]
        assert kwargs["timeout_s"] <= 0.35
        assert kwargs["mem_mb"] <= 128
        assert kwargs["out_cap_bytes"] <= 2048
