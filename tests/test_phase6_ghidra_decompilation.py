"""Phase 6 Ghidra decompilation provenance tests.

These tests mock ``run_observed`` and the deep RE version detectors. They
prove Python-side validation/failure handling only; they do not prove that the
bundled Java post-script compiles inside a real Ghidra installation.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import reconx.tool_agents as ta
from reconx import deep_re_cache
from reconx.config import ProcessLimits
from reconx.deep_re_cache import TOOL_UNAVAILABLE
from reconx.observe import Observation
from reconx.tool_agents import run_deep_re_preanalysis


def _patch_versions(monkeypatch):
    monkeypatch.setattr(
        deep_re_cache,
        "detect_rizin_version",
        lambda exe, limits=None, **_kwargs: "0.7.0" if exe else TOOL_UNAVAILABLE,
    )
    monkeypatch.setattr(
        deep_re_cache,
        "detect_ghidra_version",
        lambda exe, limits=None, **_kwargs: "11.2" if exe else TOOL_UNAVAILABLE,
    )


def _valid_entries():
    return [
        {
            "name": "example",
            "entry": "00401000",
            "signature": "int example(void)",
            "c_code": "int example(void) { return 0; }",
        },
        {
            "name": "helper",
            "entry": "00401020",
            "signature": "int helper(int x)",
            "c_code": "int helper(int x) {\n  return x + 1;\n}",
        },
    ]


def _install_fake(monkeypatch, tmp_path, *, mode="valid", script_path=None):
    _patch_versions(monkeypatch)
    if script_path is not None:
        monkeypatch.setattr(ta, "_ghidra_post_script_path", lambda: Path(script_path))
    monkeypatch.setattr(
        ta,
        "_resolve_re_tool_paths",
        lambda: {
            "objdump": ("/usr/bin/objdump", "PATH"),
            "rizin": ("/usr/bin/rizin", "PATH"),
            "ghidra": ("/opt/ghidra/analyzeHeadless", "PATH"),
        },
    )
    calls: list[list[str]] = []

    def fake_run_observed(argv, stdin_bytes, **kwargs):
        calls.append(list(argv))
        exe = str(argv[0])
        if "rizin" in exe:
            if "-v" in argv:
                return Observation(stdout=b"rizin 0.7.0\n", stderr=b"", exit_code=0)
            payload = [
                {
                    "name": "sym.main",
                    "offset": 4096,
                    "size": 120,
                    "nbbs": 4,
                    "ninstrs": 32,
                    "edges": 5,
                    "outdegree": 2,
                }
            ]
            return Observation(stdout=json.dumps(payload).encode("utf-8"), stderr=b"", exit_code=0)

        if "analyzeHeadless" in exe:
            if mode == "timeout_obs":
                return Observation(
                    stdout=b"DECOMPILE_HINT: fake stdout pseudocode\n",
                    stderr=b"",
                    exit_code=124,
                    timed_out=True,
                )
            if mode == "timeout_exc":
                raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout_s", 60))
            if mode == "nonzero":
                return Observation(
                    stdout=b"DECOMPILE_HINT: fake stdout pseudocode\n",
                    stderr=b"boom",
                    exit_code=3,
                )
            if mode == "oserror":
                raise OSError("missing executable")
            if mode == "stdout_only":
                return Observation(
                    stdout=b"DECOMPILE_HINT: int fake(void) { return 9; }\n",
                    stderr=b"",
                    exit_code=0,
                )

            idx = argv.index("-postScript")
            out_path = Path(argv[idx + 2])
            if mode == "missing_output":
                return Observation(stdout=b"DECOMPILE_HINT: fake\n", stderr=b"", exit_code=0)
            if mode == "malformed":
                out_path.write_text("{not json", encoding="utf-8")
                return Observation(stdout=b"", stderr=b"", exit_code=0)

            entries = _valid_entries()
            provenance = "ghidra_decomp_interface"
            total_seen = 2
            if mode == "partial":
                entries = [_valid_entries()[0], {**_valid_entries()[1], "c_code": ""}]
            elif mode == "wrong_provenance":
                provenance = "stdout"
            elif mode == "empty_functions":
                entries = []
            elif mode == "empty_code":
                entries = [{**_valid_entries()[0], "c_code": "   "}]
            elif mode == "invalid_code":
                entries = [{**_valid_entries()[0], "c_code": 123}]

            out_path.write_text(
                json.dumps(
                    {
                        "provenance": provenance,
                        "program_name": "testbin",
                        "functions_decompiled": entries,
                        "total_functions_seen": total_seen,
                        "truncated": mode == "truncated",
                    }
                ),
                encoding="utf-8",
            )
            return Observation(
                stdout=b"DECOMPILE_HINT: int fake_stdout(void) { return 1; }\n",
                stderr=b"",
                exit_code=0,
            )

        return Observation(stdout=b"0000 <main>:\n 1000: ret\n", stderr=b"", exit_code=0)

    monkeypatch.setattr(ta, "run_observed", fake_run_observed)
    return calls


def _run(bin_path, cache_dir, evidence_id="r#deep-test"):
    return run_deep_re_preanalysis(bin_path, cache_dir=cache_dir, evidence_id=evidence_id)


def test_valid_ghidra_provenance_output_is_accepted_and_cached(tmp_path, monkeypatch, built_targets):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "cache"
    calls = _install_fake(monkeypatch, tmp_path, mode="valid")

    first = _run(bin_path, cache_dir, "r#deep001")
    assert first["ok"] is True
    assert first["cache_ok"] is True
    assert first["status"] == "ok"
    assert first["pseudocode_extracted"] is True
    assert first["provenance"] == "ghidra_decomp_interface"
    assert first["pseudocode_provenance"] == "ghidra_decomp_interface"
    assert [fn["name"] for fn in first["decompiled_functions"]] == ["example", "helper"]
    assert "return 0" in first["decompiled_functions"][0]["c_code"]
    assert first["ghidra_analysis_metadata"]["status"] == "ok"
    assert first["ghidra_analysis_metadata"]["functions_emitted"] == 2
    assert first["ghidra_analysis_metadata"]["functions_failed"] == 0
    assert not any("DECOMPILE_HINT" in hint for hint in first["pseudoc_hints"])
    assert not any("fake_stdout" in hint for hint in first["pseudoc_hints"])
    assert str(bin_path) not in json.dumps(first)
    assert first["execs"] == 2

    calls_after_first = len(calls)
    second = _run(bin_path, cache_dir, "r#deep002")
    assert second["cached"] is True
    assert second["execs"] == 0
    assert second["external_execs"] == 0
    assert len(calls) == calls_after_first


def test_stdout_only_ghidra_output_is_metadata_only_and_not_cached(tmp_path, monkeypatch, built_targets):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "cache"
    _install_fake(monkeypatch, tmp_path, mode="stdout_only")

    result = _run(bin_path, cache_dir)
    assert result["pseudocode_extracted"] is False
    assert result["provenance"] is None
    assert result["pseudoc_hints"] == []
    assert result["decompiled_functions"] == []
    assert result["ghidra_analysis_metadata"]["status"] == "empty_decompiler_output"
    assert "DECOMPILE_HINT" not in json.dumps(result["ghidra_analysis_metadata"])
    assert result["cache_ok"] is False
    assert result["ok"] is False
    assert list(cache_dir.glob("deep_re_*.json")) == []


@pytest.mark.parametrize(
    "mode",
    [
        "nonzero",
        "timeout_obs",
        "timeout_exc",
        "oserror",
        "missing_output",
        "malformed",
        "wrong_provenance",
        "empty_functions",
        "empty_code",
        "invalid_code",
    ],
)
def test_ghidra_failures_are_not_successful_or_cached(tmp_path, monkeypatch, built_targets, mode):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / mode / "cache"
    _install_fake(monkeypatch, tmp_path, mode=mode)

    result = _run(bin_path, cache_dir)
    assert result["ok"] is False
    assert result["cache_ok"] is False
    assert result["pseudocode_extracted"] is False
    assert result["provenance"] is None
    assert result["pseudoc_hints"] == []
    assert result["decompiled_functions"] == []
    assert result["ghidra_analysis_metadata"]["status"] in {
        "error",
        "timeout",
        "empty_decompiler_output",
    }
    assert list(cache_dir.glob("deep_re_*.json")) == []


def test_partial_ghidra_decompilation_is_represented_and_not_cached(tmp_path, monkeypatch, built_targets):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "cache"
    _install_fake(monkeypatch, tmp_path, mode="partial")

    result = _run(bin_path, cache_dir)
    assert result["pseudocode_extracted"] is True
    assert result["provenance"] == "ghidra_decomp_interface"
    assert len(result["decompiled_functions"]) == 1
    assert result["ghidra_analysis_metadata"]["functions_emitted"] == 1
    assert result["ghidra_analysis_metadata"]["functions_failed"] == 1
    assert result["ghidra_analysis_metadata"]["status"] == "partial"
    assert result["status"] == "partial"
    assert result["cache_ok"] is False
    assert list(cache_dir.glob("deep_re_*.json")) == []


def test_truncated_ghidra_decompilation_is_represented_and_not_cached(tmp_path, monkeypatch, built_targets):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "cache"
    _install_fake(monkeypatch, tmp_path, mode="truncated")

    result = _run(bin_path, cache_dir)
    assert result["pseudocode_extracted"] is True
    assert result["decompiled_functions"]
    assert result["ghidra_analysis_metadata"]["truncated"] is True
    assert result["ghidra_analysis_metadata"]["status"] == "partial"
    assert result["cache_ok"] is False
    assert list(cache_dir.glob("deep_re_*.json")) == []


def test_missing_ghidra_script_does_not_invoke_decompile_postscript(tmp_path, monkeypatch, built_targets):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "cache"
    missing_script = tmp_path / "missing" / "ExportDecompiledFunctions.java"
    calls = _install_fake(monkeypatch, tmp_path, mode="valid", script_path=missing_script)

    result = _run(bin_path, cache_dir)
    assert result["ghidra_analysis_metadata"]["status"] == "script_missing"
    assert result["pseudocode_extracted"] is False
    assert result["cache_ok"] is False
    assert not any("-postScript" in argv for argv in calls)


def test_changed_ghidra_script_invalidates_deep_re_cache(tmp_path, monkeypatch, built_targets):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "cache"
    script = tmp_path / "ExportDecompiledFunctions.java"
    script.write_text("// script v1\n", encoding="utf-8")
    calls = _install_fake(monkeypatch, tmp_path, mode="valid", script_path=script)

    first = _run(bin_path, cache_dir, "r#deep-v1")
    assert first["cache_ok"] is True
    calls_after_first = len(calls)

    script.write_text("// script v2 changed\n", encoding="utf-8")
    second = _run(bin_path, cache_dir, "r#deep-v2")
    assert second["cached"] is False
    assert second["cache_identity"] != first["cache_identity"]
    assert second["analysis_settings"]["post_script_sha256"] != first["analysis_settings"]["post_script_sha256"]
    assert len(calls) > calls_after_first

def test_process_limits_are_respected_and_never_silently_increased(tmp_path, monkeypatch, built_targets):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "cache"
    _install_fake(monkeypatch, tmp_path, mode="valid")

    inner_fake = ta.run_observed
    observed_calls: list[tuple[list[str], dict]] = []

    def capture(argv, stdin_bytes, **kwargs):
        observed_calls.append((list(argv), dict(kwargs)))
        return inner_fake(argv, stdin_bytes, **kwargs)

    monkeypatch.setattr(ta, "run_observed", capture)
    monkeypatch.setattr(
        ta,
        "_resolve_re_tool_paths",
        lambda: {
            "objdump": (None, "missing"),
            "rizin": (None, "missing"),
            "ghidra": ("/opt/ghidra/analyzeHeadless", "PATH"),
        },
    )

    result = run_deep_re_preanalysis(
        bin_path,
        cache_dir=cache_dir,
        evidence_id="r#process-limits",
        limits=ProcessLimits(timeout_s=1.25, mem_mb=128, out_cap_bytes=4096),
    )
    assert result["ok"] is True

    ghidra_calls = [
        (argv, kwargs)
        for argv, kwargs in observed_calls
        if argv and "analyzeHeadless" in str(argv[0])
    ]
    assert len(ghidra_calls) == 1
    argv, kwargs = ghidra_calls[0]

    assert kwargs["timeout_s"] == 1.25
    assert kwargs["timeout_s"] <= 1.25
    assert kwargs["mem_mb"] == 128
    assert kwargs["mem_mb"] <= 128
    assert kwargs["mem_mb"] != 512
    assert kwargs["out_cap_bytes"] == 4096
    assert kwargs["out_cap_bytes"] <= 4096

    post_script_idx = argv.index("-postScript")
    max_functions = int(argv[post_script_idx + 3])
    max_output_bytes = int(argv[post_script_idx + 4])
    per_function_timeout = int(argv[post_script_idx + 5])
    assert max_functions <= 16
    assert max_output_bytes == 4096
    assert max_output_bytes <= 4096
    assert per_function_timeout == 1
    assert per_function_timeout <= 1.25

def test_inspect_disassembly_uses_caller_timeout_and_memory_limits(tmp_path, monkeypatch, built_targets):
    captured: list[dict] = []

    def fake(argv, stdin_bytes, **kwargs):
        captured.append(dict(kwargs))
        return Observation(stdout=b"[]\n" if any("rizin" in str(a) for a in argv[:1]) else b"", stderr=b"", exit_code=0)

    monkeypatch.setattr(ta, "run_observed", fake)
    monkeypatch.setattr(
        ta,
        "_resolve_re_tool_paths",
        lambda: {"objdump": (None, "missing"), "rizin": ("/usr/bin/rizin", "PATH"), "ghidra": (None, "missing")},
    )
    result = ta.inspect_disassembly(
        built_targets["pktdec"]["path"],
        evidence_id="r#disasm-limits",
        limits=ProcessLimits(timeout_s=0.35, mem_mb=128, out_cap_bytes=4096),
    )
    assert result["available"] is True
    assert captured
    for kwargs in captured:
        assert kwargs["timeout_s"] <= 0.35
        assert kwargs["timeout_s"] == 0.35
        assert kwargs["mem_mb"] == 128
        assert kwargs["mem_mb"] <= 128
        assert kwargs["out_cap_bytes"] == 4096
