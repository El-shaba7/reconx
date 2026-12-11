"""Phase 6 tests: Deep RE pre-analysis caching/sanitization and 5-condition benchmark."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from reconx.__main__ import main as cli_main
from reconx.agent_runtime import AGENT_MODE_LLM
from reconx.backend import MockBackend
from reconx.benchmark import (
    BENCHMARK_CONDITIONS,
    BENCHMARK_SCHEMA_VERSION,
    run_full_benchmark,
)
from reconx.config import ProcessLimits
from reconx.observe import Observation
from reconx.runner import smoke_config
from reconx.targets import REPO_ROOT
from reconx.tool_agents import (
    inspect_disassembly,
    run_deep_re_preanalysis,
)
from reconx.verify import frozen_token_budget, verify_benchmark_suite

FROZEN_MAX_TOKENS = frozen_token_budget()[0]


def test_inspect_disassembly_and_deep_re_preanalysis_caching_and_sanitization(
    tmp_path, monkeypatch, built_targets
):
    bin_path = built_targets["pktdec"]["path"]
    cache_dir = tmp_path / "re_cache"

    # Mock tool path discovery and run_observed so rizin & ghidra are simulated
    # deterministically across Windows/Linux CI without requiring host binaries.
    import reconx.tool_agents as ta
    from reconx import deep_re_cache

    monkeypatch.setattr(
        deep_re_cache,
        "detect_rizin_version",
        lambda exe, limits=None, **_kwargs: "0.7.0" if exe else deep_re_cache.TOOL_UNAVAILABLE,
    )
    monkeypatch.setattr(
        deep_re_cache,
        "detect_ghidra_version",
        lambda exe, limits=None, **_kwargs: "11.2" if exe else deep_re_cache.TOOL_UNAVAILABLE,
    )
    monkeypatch.setattr(
        ta,
        "_resolve_re_tool_paths",
        lambda: {
            "objdump": ("/usr/bin/objdump", "PATH"),
            "rizin": ("/usr/bin/rizin", "PATH"),
            "ghidra": ("/opt/ghidra/analyzeHeadless", "GHIDRA_HOME"),
        },
    )

    observed_calls: list[list[str]] = []

    def fake_run_observed(argv, stdin_bytes, **kwargs):
        observed_calls.append(list(argv))
        exe = argv[0]
        if "rizin" in exe:
            aflj = json.dumps(
                [
                    {
                        "name": "sym.main",
                        "offset": 4096,
                        "size": 120,
                        "nbbs": 4,
                        "ninstrs": 32,
                        "edges": 5,
                        "outdegree": 2,
                    },
                    {
                        "name": f"leak_{bin_path}_pktdec.c",
                        "offset": 4256,
                        "size": 40,
                        "nbbs": 2,
                        "ninstrs": 10,
                        "edges": 1,
                        "outdegree": 0,
                    },
                ]
            )
            return Observation(stdout=aflj.encode("utf-8"), stderr=b"", exit_code=0)
        if "analyzeHeadless" in exe:
            out_idx = argv.index("-postScript") + 2
            out_path = Path(argv[out_idx])
            out_path.write_text(
                json.dumps(
                    {
                        "provenance": "ghidra_decomp_interface",
                        "program_name": "pktdec",
                        "functions_decompiled": [
                            {
                                "name": "decode_header",
                                "entry": "00401000",
                                "signature": "int decode_header(void)",
                                "c_code": "int decode_header(void) { return 0; }",
                            }
                        ],
                        "total_functions_seen": 1,
                        "truncated": False,
                    }
                ),
                encoding="utf-8",
            )
            gh_out = (
                f"INFO Analyzing {bin_path} inside {REPO_ROOT}\n"
                "DECOMPILE_HINT: stdout must be ignored as pseudocode\n"
            )
            return Observation(stdout=gh_out.encode("utf-8"), stderr=b"", exit_code=0)
        # objdump
        obj_out = (
            "0000000000001000 <main>:\n"
            "  1000: cmp eax, 0x2a\n"
            "  1003: jne 1010\n"
            "  1005: call 1040\n"
        )
        return Observation(stdout=obj_out.encode("utf-8"), stderr=b"", exit_code=0)

    monkeypatch.setattr(ta, "run_observed", fake_run_observed)

    # 1. inspect_disassembly extracts structured rizin aflj alongside objdump
    dis = inspect_disassembly(bin_path, evidence_id="r#dis001")
    assert dis["available"] is True
    assert dis["tool"] == "objdump+rizin"
    assert dis["execs"] == 2
    assert dis["function_count"] == 2
    assert dis["instruction_count"] == 42  # max(objdump=3, rizin=42)
    assert "0x2a" in dis["immediate_constants"]
    assert len(dis["functions"]) == 2
    assert dis["functions"][1]["name"] == "<redacted>"
    assert str(REPO_ROOT) not in json.dumps(dis)

    # 2. run_deep_re_preanalysis executes rizin + ghidra ONCE on cache miss, then
    # hits SHA-256 cache with 0 external tool invocations on repeat calls.
    observed_calls.clear()
    first = run_deep_re_preanalysis(
        bin_path,
        cache_dir=cache_dir,
        evidence_id="r#deep001",
    )
    assert first["available"] is True
    assert first["cached"] is False
    assert first["tools_used"] == ["rizin", "ghidra"]
    assert first["execs"] == 2
    assert len(observed_calls) == 2
    serialized = json.dumps(first)
    assert str(bin_path) not in serialized
    assert str(REPO_ROOT) not in serialized
    assert first["ok"] is True
    assert first["cache_ok"] is True
    assert first["pseudocode_extracted"] is True
    assert first["provenance"] == "ghidra_decomp_interface"
    assert first["ghidra_analysis_metadata"]["status"] == "ok"
    assert any("decode_header" in h for h in first["pseudoc_hints"])
    assert not any("DECOMPILE_HINT" in h for h in first["pseudoc_hints"])

    second = run_deep_re_preanalysis(
        bin_path,
        cache_dir=cache_dir,
        evidence_id="r#deep002",
    )
    assert second["cached"] is True
    assert second["execs"] == 0
    assert second["external_execs"] == 0
    assert second["evidence_id"] == "r#deep002"
    assert len(observed_calls) == 2  # zero additional tool runs

    # 3. Graceful fallback when no RE tools exist
    monkeypatch.setattr(
        ta,
        "_resolve_re_tool_paths",
        lambda: {"objdump": (None, "missing"), "rizin": (None, "missing"), "ghidra": (None, "missing")},
    )
    fallback = run_deep_re_preanalysis(
        bin_path,
        cache_dir=tmp_path / "empty_re_cache",
        evidence_id="r#deep003",
        limits=ProcessLimits(),
    )
    assert fallback["available"] is False
    assert fallback["execs"] == 0


def test_full_5_condition_benchmark_and_resume_with_mock_backend(
    tmp_path, monkeypatch, built_targets
):
    cfg = smoke_config()
    cfg.experiment_id = "phase6_bench"
    cfg.targets = ["pktdec", "binint"]
    cfg.repetitions = 2
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS

    bench_root = tmp_path / "bench_runs"
    report = run_full_benchmark(
        cfg,
        bench_root,
        ensure_built=False,
        progress=False,
        agent_mode=AGENT_MODE_LLM,
        deep_re=True,
        resume=False,
    )

    assert report["schema_version"] == BENCHMARK_SCHEMA_VERSION
    assert report["experimental"] is False
    assert "NON-EXPERIMENTAL" in report["evidence_tier"]
    assert report["resume_stats"]["executed_cells"] == 20  # 2 targets * 2 reps * 5 conditions
    assert report["resume_stats"]["skipped_cells"] == 0

    eng = report["engineering_correctness"]
    assert eng["ok"] is True
    assert eng["all_conditions_verify_ok"] is True
    assert eng["budgets_and_splits_matched"] is True
    assert eng["zero_cross_agent_when_disabled"] is True
    assert eng["no_terminate_in_pool"] is True
    assert eng["no_planner_llm_calls"] is True

    # Independent suite verification passes with 0 errors
    suite_ver = verify_benchmark_suite(
        bench_root,
        expected_cfg=cfg,
        expected_agent_mode=AGENT_MODE_LLM,
        expected_deep_re=True,
        expected_backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
    )
    assert suite_ver["ok"] is True, suite_ver["errors"]

    conds = report["empirical_observations"]["conditions"]
    assert set(conds.keys()) == {c[0] for c in BENCHMARK_CONDITIONS}
    assert conds["arm_d_without_ctap"]["cross_agent_proposals"] == 0
    assert conds["arm_d_without_ctap"]["cross_agent_authorized_reuses"] == 0
    assert conds["arm_d_with_ctap"]["cross_agent_proposals"] > 0

    # Verify ledger parity for arm_d_with_ctap
    conn = sqlite3.connect(str(bench_root / "arm_d_with_ctap" / "ledger.sqlite"))
    try:
        n_agent_calls = conn.execute("SELECT COUNT(*) FROM agent_llm_calls").fetchone()[0]
        n_planner = conn.execute(
            "SELECT COUNT(*) FROM model_calls WHERE role='planner'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n_agent_calls == conds["arm_d_with_ctap"]["agent_llm_calls"]
    assert n_planner == 0

    # Verify Markdown & JSON report files exist and match metrics
    assert (bench_root / "benchmark_report.json").is_file()
    md_text = (bench_root / "benchmark_report.md").read_text(encoding="utf-8")
    assert "`arm_a`" in md_text
    assert "`arm_d_with_ctap`" in md_text
    assert "`arm_d_with_ctap - arm_d_without_ctap`" in md_text

    # --resume test: verify already-completed cells are skipped without re-running run_arm
    import reconx.benchmark as bm

    calls_on_resume: list[str] = []

    def fail_if_called(ctx: Any) -> dict[str, Any]:
        calls_on_resume.append(ctx.run_id)
        raise AssertionError(f"run_arm should have been skipped on --resume for {ctx.run_id}")

    monkeypatch.setattr(bm, "run_arm", fail_if_called)
    resumed = run_full_benchmark(
        cfg,
        bench_root,
        ensure_built=False,
        progress=False,
        agent_mode=AGENT_MODE_LLM,
        deep_re=True,
        resume=True,
    )
    assert calls_on_resume == []
    assert resumed["resume_stats"]["executed_cells"] == 0
    assert resumed["resume_stats"]["skipped_cells"] == 20
    assert resumed["engineering_correctness"]["ok"] is True

    # CLI smoke test for `reconx benchmark` with --resume
    rc = cli_main(
        [
            "benchmark",
            "--backend",
            "mock",
            "--agent-mode",
            "llm",
            "--targets",
            "pktdec,binint",
            "--reps",
            "2",
            "--deep-re",
            "--resume",
            "--runs-root",
            str(bench_root),
        ]
    )
    assert rc == 0


def test_benchmark_resume_cleans_partial_ledger_collision(
    tmp_path: Path,
    built_targets: Path,
) -> None:
    """--resume recovers cleanly when an interrupted cell left partial ledger rows."""
    from reconx.ledger import Ledger

    cfg = smoke_config()
    cfg.experiment_id = "phase6_resume_partial"
    cfg.targets = ["pktdec"]
    cfg.repetitions = 1
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS

    bench_root = tmp_path / "bench_partial"
    arm_c_dir = bench_root / "arm_c"
    partial_cell_dir = arm_c_dir / "pktdec" / "armC_rep0"
    partial_cell_dir.mkdir(parents=True, exist_ok=True)
    (partial_cell_dir / "stale.txt").write_text("partial", encoding="utf-8")
    (arm_c_dir / "eval_summary.json").write_text("{broken", encoding="utf-8")

    # Simulate an interrupted run that registered pktdec_armC_rep0 in ledger.sqlite
    # without producing eval.json or eval_summary.json.
    ledger = Ledger(str(arm_c_dir / "ledger.sqlite"))
    try:
        ledger.start_run(
            run_id="pktdec_armC_rep0",
            target_id="pktdec",
            arm="C",
            rep=0,
            model_id=cfg.backend.model,
            seed=0,
            prompt_version="test",
            config={"max_model_calls": 10},
            experimental=False,
        )
    finally:
        ledger.close()

    report = run_full_benchmark(
        cfg,
        bench_root,
        ensure_built=False,
        progress=False,
        resume=True,
    )
    assert report["engineering_correctness"]["ok"] is True
    assert report["resume_stats"]["executed_cells"] == 5
    assert report["resume_stats"]["skipped_cells"] == 0
    assert not (partial_cell_dir / "stale.txt").exists()
    suite_ver = verify_benchmark_suite(
        bench_root,
        expected_cfg=cfg,
        expected_backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
    )
    assert suite_ver["ok"] is True, suite_ver["errors"]
