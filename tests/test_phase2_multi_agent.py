"""Phase 2 multi-agent coordination, bounded tool agents, planner, and tournament tests.

Covers:
1. Tool Agents Isolation & Containment:
   - ``static_inspector`` refuses ``targets/*.c`` and protected directories even
     when passed permissive roots, extracts structural metadata, and redacts
     target identifiers and source filenames.
   - ``dynamic_probe`` routes every execution through ``run_observed()``,
     enforcing timeouts (exit 124), streaming output caps (exit 126), and
     ``max_execs`` execution budgets with deterministic ``evidence_id`` tags.
   - ``diff_analyzer`` classifies and clusters byte-level divergences, exit
     mismatches, crashes, timeouts, and output-cap breaches accurately.
2. Non-Linear Planner State Machine:
   - Dynamic non-linear branching (bootstrap inspection/probing, targeted
     ``REPAIR_COMPILE`` on broken candidates, early ``TERMINATE`` on zero
     counterexamples, and failure-cluster probing).
   - Anti-cycle, stagnation, step-limit, and call-budget guards.
   - Strict ``recon-plan-v1`` JSON parsing and fail-closed ``guard_override``
     adjudication on illegal or malformed model proposals.
3. Multi-Candidate Tournament Ranking & ``infra_error`` Isolation:
   - Independent compilation, ``run_observed()`` evaluation, 4-tier
     deterministic ranking (compile > pass count > zero faults > smaller source
     bytes), runner-up distinct failure extraction, and ``TournamentInfraError``
     isolation from candidate C syntax errors.
4. End-to-End Coordinated Arm D (``D`` / ``armD`` / ``coordinated``):
   - Full mock-backend multi-target run -> eval -> report -> verify passing with
     0 errors, SQLite ledger parity, traceable ``evidence_ids``, and fail-closed
     verification on tampered multi-agent metadata.
   - Scripted non-linear repair + tournament convergence run.
5. Baseline Preservation (``armA``, ``armB``, ``armC``):
   - Default config arms, prompt isolation, and baseline artifacts remain 100%
     untouched.
"""

from __future__ import annotations

import json

import pytest

from reconx import ALL_ARMS, ARM_D, BASELINE_ARMS, PROMPT_VERSION
from reconx.backend import BackendBase, MockBackend, ModelResponse
from reconx.candidate import compile_candidate
from reconx.config import ExperimentConfig, ProcessLimits, load_config, normalize_arm
from reconx.diff import Counterexample
from reconx.evaluate import evaluate_experiment
from reconx.ledger import Ledger
from reconx.planner import (
    ACTION_IMPLEMENT_CANDIDATES,
    ACTION_INSPECT_STATIC,
    ACTION_PROBE_DYNAMIC,
    ACTION_REFINE_SPEC,
    ACTION_REPAIR_COMPILE,
    ACTION_TERMINATE,
    PLANNER_VERSION,
    PlannerState,
    adjudicate_planner_step,
    allowed_actions,
    parse_planner_reply,
    select_next_action,
)
from reconx.prompts import PLANNER_SCHEMA_VERSION
from reconx.provenance import collect as collect_provenance
from reconx.report import build_report
from reconx.runner import generate_splits, run_experiment, smoke_config
from reconx.targets import DEFAULT_BIN_DIR, REPO_ROOT, TARGET_IDS, TARGET_SRC_DIR
from reconx.tool_agents import (
    TOOL_AGENTS_VERSION,
    TOOL_NAMES,
    ToolAccessError,
    analyze_counterexamples,
    classify_counterexample,
    extract_strings,
    first_divergence,
    inspect_static,
    resolve_tool_binary,
    run_probes,
    select_probe_inputs,
)
from reconx.tournament import (
    TOURNAMENT_VERSION,
    TournamentInfraError,
    evaluate_tournament,
    strategies_for_k,
)
from reconx.verify import REPRO_ERROR, frozen_token_budget, verify_artifacts

FROZEN_MAX_TOKENS = frozen_token_budget()[0]


# ===========================================================================
# 1. Tool Agents Isolation, Containment & Accuracy
# ===========================================================================


def test_static_inspector_strictly_blocks_target_sources_and_outside_paths(
    tmp_path, built_targets
):
    for tid in TARGET_IDS:
        c_src = TARGET_SRC_DIR / f"{tid}.c"
        assert c_src.is_file()
        # Rejected under default roots AND even if a caller passes REPO_ROOT
        with pytest.raises(ToolAccessError):
            resolve_tool_binary(c_src)
        with pytest.raises(ToolAccessError):
            inspect_static(
                c_src,
                evidence_id="r#static001",
                allowed_roots=(REPO_ROOT, TARGET_SRC_DIR),
            )

    # Protected repo paths (src/, config/, docs/) and non-binary files are blocked
    with pytest.raises(ToolAccessError):
        resolve_tool_binary(REPO_ROOT / "config" / "pilot.json", allowed_roots=(REPO_ROOT,))
    with pytest.raises(ToolAccessError):
        resolve_tool_binary(REPO_ROOT / "src" / "reconx" / "arms.py", allowed_roots=(REPO_ROOT,))

    outside_bin = tmp_path / "stray_copy.bin"
    outside_bin.write_bytes(b"\x7fELF" + b"\x00" * 60)
    with pytest.raises(ToolAccessError):
        inspect_static(outside_bin, evidence_id="r#static002")  # not in DEFAULT_BIN_DIR


def test_static_inspector_extracts_path_free_redacted_facts(built_targets):
    for tid in ("pktdec", "cksum"):
        bin_path = built_targets[tid]["path"]
        facts = inspect_static(bin_path, evidence_id=f"{tid}_armD_rep0#static001")
        assert facts["error"] is None
        assert facts["format"] in ("ELF", "PE/COFF")
        assert facts["arch"] != "unknown"
        assert facts["size_bytes"] > 0
        assert len(facts["binary_sha256"]) == 64
        assert isinstance(facts["sections"], list) and len(facts["sections"]) >= 1
        assert facts["entropy_bits_per_byte"] > 0.0

        serialized = json.dumps(facts)
        # No filesystem paths or target identifiers may leak into prompt-visible facts
        assert str(DEFAULT_BIN_DIR) not in serialized
        for forbidden_tid in TARGET_IDS:
            for s in facts["strings"]:
                assert forbidden_tid not in s.lower()
                assert ".c" not in s.lower()

    # Direct redaction unit check on synthetic embedded debug strings
    raw = b"\x00pktdec.c\x00/home/user/targets/binint.c\x00VALID_MODE_TOKEN\x00!crc16\x00"
    kept, total, redacted = extract_strings(raw)
    assert total == 4
    assert redacted == 2
    assert kept == ["VALID_MODE_TOKEN", "!crc16"]


def test_dynamic_probe_enforces_run_observed_timeout_outcap_and_budget(tmp_path):
    probe_dir = tmp_path / "sandbox_bins"
    probe_dir.mkdir()

    # Compile a tiny cross-platform C probe target controlled by first input byte:
    # 'T' -> infinite loop (timeout 124), 'F' -> 64 KiB flood (output_limit 126),
    # otherwise -> echo uppercase + exit 7.
    harness_c = """\
#include <stdio.h>

int main(void) {
    int c = getchar();
    if (c == 'T') {
        for (;;) {}
    }
    if (c == 'F') {
        for (int i = 0; i < 65536; ++i) {
            putchar('X');
        }
        fflush(stdout);
        return 0;
    }
    if (c != EOF) {
        putchar(c);
    }
    return 7;
}
"""
    cand = compile_candidate(harness_c, probe_dir, name="probe_target")
    assert cand.ok and cand.binary is not None

    tight_limits = ProcessLimits(timeout_s=0.35, mem_mb=256, out_cap_bytes=1024)
    probes = [
        (b"A", "normal_probe"),
        (b"T", "timeout_probe"),
        (b"F", "flood_probe"),
    ]
    cache: dict = {}
    records, fresh = run_probes(
        cand.binary,
        probes,
        limits=tight_limits,
        id_prefix="test_run#obs",
        start_index=10,
        cache=cache,
        allowed_roots=(probe_dir,),
    )
    assert fresh == 3
    assert [r.evidence_id for r in records] == [
        "test_run#obs0010",
        "test_run#obs0011",
        "test_run#obs0012",
    ]
    assert records[0].observation.exit_code == 7
    assert records[0].observation.stdout == b"A"
    assert records[1].observation.timed_out is True
    assert records[1].observation.exit_code == 124
    assert records[2].observation.output_limit is True
    assert records[2].observation.exit_code == 126

    # Re-running cached input consumes 0 fresh executions; max_execs caps new ones
    more_probes = [(b"A", "cached"), (b"B", "fresh_1"), (b"C", "capped_out")]
    capped_records, fresh2 = run_probes(
        cand.binary,
        more_probes,
        limits=tight_limits,
        id_prefix="test_run#obs",
        start_index=20,
        cache=cache,
        allowed_roots=(probe_dir,),
        max_execs=1,
    )
    assert fresh2 == 1
    assert len(capped_records) == 2
    assert capped_records[0].cached is True
    assert capped_records[1].cached is False


def test_select_probe_inputs_prioritizes_focus_and_boundaries():
    pool = [b"medium", b"", b"zzzz_longest_payload", b"\x00nul", b"medium"]
    selected = select_probe_inputs(
        pool,
        exclude={b"\x00nul"},
        k=3,
        focus=[b"medium"],
    )
    assert selected[0] == (b"medium", "tournament_discriminator")
    assert selected[1] == (b"", "boundary_min_length")
    assert selected[2] == (b"zzzz_longest_payload", "boundary_max_length")


def test_diff_analyzer_clusters_all_failure_modes_and_byte_offsets():
    cexs = [
        Counterexample(
            cex_id="r#cex000",
            input=b"1",
            oracle_stdout=b"abcdef",
            oracle_stderr=b"",
            oracle_exit=0,
            cand_stdout=b"abXdef",
            cand_stderr=b"",
            cand_exit=0,
            fields=("stdout",),
            round=1,
        ),
        Counterexample(
            cex_id="r#cex001",
            input=b"2",
            oracle_stdout=b"abcd",
            oracle_stderr=b"",
            oracle_exit=0,
            cand_stdout=b"abcdef",
            cand_stderr=b"",
            cand_exit=0,
            fields=("stdout",),
            round=1,
        ),
        Counterexample(
            cex_id="r#cex002",
            input=b"3",
            oracle_stdout=b"",
            oracle_stderr=b"",
            oracle_exit=2,
            cand_stdout=b"",
            cand_stderr=b"",
            cand_exit=0,
            fields=("exit",),
            round=1,
        ),
        Counterexample(
            cex_id="r#cex003",
            input=b"4",
            oracle_stdout=b"",
            oracle_stderr=b"",
            oracle_exit=0,
            cand_stdout=b"",
            cand_stderr=b"",
            cand_exit=124,
            fields=("exit", "timeout_flag"),
            round=1,
        ),
        Counterexample(
            cex_id="r#cex004",
            input=b"5",
            oracle_stdout=b"",
            oracle_stderr=b"",
            oracle_exit=0,
            cand_stdout=b"x",
            cand_stderr=b"",
            cand_exit=126,
            fields=("stdout", "exit", "output_limit_flag"),
            round=1,
        ),
        Counterexample(
            cex_id="r#cex005",
            input=b"6",
            oracle_stdout=b"",
            oracle_stderr=b"",
            oracle_exit=0,
            cand_stdout=b"",
            cand_stderr=b"",
            cand_exit=-11,
            fields=("exit",),
            round=1,
        ),
    ]
    assert first_divergence(b"abcdef", b"abXdef") == 2
    assert first_divergence(b"abcd", b"abcdef") == 4
    assert first_divergence(b"same", b"same") is None
    assert classify_counterexample(cexs[3]) == "timeout"
    assert classify_counterexample(cexs[4]) == "output_limit"
    assert classify_counterexample(cexs[5]) == "crash"

    report = analyze_counterexamples(cexs)
    assert report["n_counterexamples"] == 6
    assert report["fault_count"] == 3
    assert report["dominant_mode"] == "stdout_divergence"
    by_mode = {c["mode"]: c for c in report["clusters"]}
    assert by_mode["stdout_divergence"]["stdout_first_divergence"] == {
        "min": 2,
        "max": 4,
    }
    assert by_mode["exit_code_mismatch"]["exit_pairs"] == [[2, 0]]


# ===========================================================================
# 2. Non-Linear Planner State Machine, Stagnation & Budget Guards
# ===========================================================================


def _base_state(**overrides) -> PlannerState:
    defaults = {
        "step": 0,
        "round_no": 0,
        "calls_remaining": 10,
        "oracle_execs_remaining": 500,
        "cand_execs_remaining": 500,
        "time_remaining_s": 300.0,
        "static_inspected": False,
        "probe_batches_run": 0,
        "unprobed_pool_remaining": 20,
        "has_spec": False,
        "spec_version": 0,
        "last_spec_state": None,
        "spec_updated_since_impl": False,
        "new_evidence_since_spec": True,
        "has_candidate": False,
        "candidate_compiles": False,
        "repair_attempts_this_round": 0,
        "repair_attempts_max": 1,
        "open_cex_count": 0,
        "disclosed_cex_count": 0,
        "refinement_pool_size": 20,
        "dominant_failure_mode": None,
        "fault_count": 0,
        "citable_evidence_ids": ("r#obs0000", "r#obs0001"),
        "action_history": (),
        "stagnant_rounds": 0,
        "max_rounds": 3,
    }
    defaults.update(overrides)
    return PlannerState(**defaults)


def test_planner_nonlinear_branching_and_termination_guards():
    # Step 0: static inspection first (0 LLM calls)
    s0 = _base_state()
    assert select_next_action(s0).action == ACTION_INSPECT_STATIC

    # Step 1: initial dynamic probing before first spec
    s1 = _base_state(step=1, static_inspected=True, action_history=(ACTION_INSPECT_STATIC,))
    assert select_next_action(s1).action == ACTION_PROBE_DYNAMIC

    # Step 2: initial specification synthesis
    s2 = _base_state(
        step=2,
        static_inspected=True,
        probe_batches_run=1,
        action_history=(ACTION_INSPECT_STATIC, ACTION_PROBE_DYNAMIC),
    )
    assert select_next_action(s2).action == ACTION_REFINE_SPEC

    # Non-linear branch A: broken candidate triggers targeted REPAIR_COMPILE directly
    s_broken = _base_state(
        step=4,
        static_inspected=True,
        probe_batches_run=1,
        has_spec=True,
        spec_version=1,
        has_candidate=True,
        candidate_compiles=False,
        repair_attempts_this_round=0,
        action_history=(ACTION_REFINE_SPEC, ACTION_IMPLEMENT_CANDIDATES),
    )
    assert select_next_action(s_broken).action == ACTION_REPAIR_COMPILE

    # Once repair_attempts_max is reached, broken candidate escalates to REFINE_SPEC
    s_repair_spent = _base_state(
        **{
            **s_broken.__dict__,
            "step": 5,
            "repair_attempts_this_round": 1,
            "action_history": (ACTION_IMPLEMENT_CANDIDATES, ACTION_REPAIR_COMPILE),
        }
    )
    assert select_next_action(s_repair_spent).action == ACTION_REFINE_SPEC

    # Non-linear branch B: compiling candidate with 0 counterexamples terminates immediately
    s_converged = _base_state(
        step=4,
        static_inspected=True,
        has_spec=True,
        spec_version=1,
        has_candidate=True,
        candidate_compiles=True,
        open_cex_count=0,
        action_history=(ACTION_IMPLEMENT_CANDIDATES,),
    )
    dec_conv = select_next_action(s_converged)
    assert dec_conv.action == ACTION_TERMINATE
    assert "verified_zero_counterexamples" in dec_conv.rationale

    # Stagnation guard terminates after consecutive non-improving cycles
    s_stagnant = _base_state(
        step=8,
        static_inspected=True,
        has_spec=True,
        spec_version=2,
        has_candidate=True,
        candidate_compiles=True,
        open_cex_count=5,
        stagnant_rounds=2,
    )
    dec_stag = select_next_action(s_stagnant)
    assert dec_stag.action == ACTION_TERMINATE
    assert "stagnation_guard" in dec_stag.rationale

    # Hard budget guard: with only 1 call remaining and no spec yet, do NOT burn
    # the sole call on REFINE_SPEC without any call left to implement
    s_one_call = _base_state(
        step=2,
        calls_remaining=1,
        static_inspected=True,
        probe_batches_run=1,
    )
    assert ACTION_REFINE_SPEC not in allowed_actions(s_one_call)
    assert select_next_action(s_one_call).action == ACTION_TERMINATE


def test_planner_reply_parser_and_guard_adjudication():
    state = _base_state(
        step=5,
        round_no=1,
        calls_remaining=6,
        static_inspected=True,
        probe_batches_run=1,
        has_spec=True,
        spec_version=1,
        new_evidence_since_spec=True,
        has_candidate=True,
        candidate_compiles=True,
        open_cex_count=4,
        dominant_failure_mode="exit_code_mismatch",
        action_history=(ACTION_IMPLEMENT_CANDIDATES,),
    )
    legal = allowed_actions(state)
    assert ACTION_PROBE_DYNAMIC in legal and ACTION_REFINE_SPEC in legal

    # Valid fenced JSON proposal for REFINE_SPEC is accepted
    valid_reply = (
        "```json\n"
        + json.dumps(
            {
                "schema_version": PLANNER_SCHEMA_VERSION,
                "action": ACTION_REFINE_SPEC,
                "tournament_k": 2,
                "rationale": "update spec directly from exit mismatch cluster",
                "focus_evidence_ids": ["r#obs0000"],
            }
        )
        + "\n```"
    )
    dec_ok = adjudicate_planner_step(state, valid_reply)
    assert dec_ok.source == "model_validated"
    assert dec_ok.action == ACTION_REFINE_SPEC
    assert dec_ok.evidence_ids == ("r#obs0000",)

    # Disallowed action proposal (INSPECT_STATIC when already inspected) is overridden
    illegal_reply = json.dumps(
        {
            "schema_version": PLANNER_SCHEMA_VERSION,
            "action": ACTION_INSPECT_STATIC,
            "tournament_k": 1,
            "rationale": "repeat static inspection",
            "focus_evidence_ids": [],
        }
    )
    dec_override = adjudicate_planner_step(state, illegal_reply)
    assert dec_override.source == "guard_override"
    assert dec_override.overridden_action == ACTION_INSPECT_STATIC
    assert dec_override.action in legal

    # Malformed JSON or untraceable focus_evidence_ids rejected cleanly
    assert parse_planner_reply("not json", ("r#obs0000",))[0] is None
    bad_ev = json.dumps(
        {
            "schema_version": PLANNER_SCHEMA_VERSION,
            "action": ACTION_REFINE_SPEC,
            "tournament_k": 1,
            "rationale": "bad citation",
            "focus_evidence_ids": ["r#obs9999"],
        }
    )
    assert parse_planner_reply(bad_ev, ("r#obs0000",))[0] is None


# ===========================================================================
# 3. Multi-Candidate Tournament Ranking & infra_error Isolation
# ===========================================================================


def test_tournament_four_tier_ranking_and_runner_up_failures(tmp_path, oracle_factory):
    # Use rld oracle: literal "a" -> "a" (exit 0), "*3;x" -> "xxx" (exit 0), "\\" -> exit 3
    oracle = oracle_factory("rld")
    eval_bank = [
        ("r#obs0000", b"a"),
        ("r#obs0001", b"*3;x"),
        ("r#obs0002", b"\\"),
    ]

    # Entrant 0: syntax error (does not compile)
    c_broken = "#include <stdio.h>\nint main(void) { syntax_error_here }\n"

    # Entrant 1: passes 1/3 ("a"), times out on "\\" (fault_count=1)
    c_faulty = """\
#include <stdio.h>
int main(void) {
    int c = getchar();
    if (c == '\\\\') { for (;;) {} }
    if (c != EOF) putchar(c);
    return 0;
}
"""

    # Entrant 2: passes 2/3 ("a" and "\\"), bloated source size
    c_bloated = (
        "#include <stdio.h>\n"
        "/* " + ("PADDING_" * 40) + " */\n"
        "int main(void) {\n"
        "    int c = getchar();\n"
        "    if (c == '\\\\') return 3;\n"
        "    if (c != EOF) putchar(c);\n"
        "    return 0;\n"
        "}\n"
    )

    # Entrant 3: passes 2/3 ("a" and "\\"), compact clean source -> MUST WIN tie-breaker!
    c_compact = (
        "#include <stdio.h>\n"
        "int main(void) {\n"
        "    int c = getchar();\n"
        "    if (c == '\\\\') return 3;\n"
        "    if (c != EOF) putchar(c);\n"
        "    return 0;\n"
        "}\n"
    )

    limits = ProcessLimits(timeout_s=0.35, mem_mb=256, out_cap_bytes=65536)
    outcome = evaluate_tournament(
        [
            ("spec_strict", c_broken),
            ("defensive_boundary", c_faulty),
            ("minimal_state_machine", c_bloated),
            ("spec_strict_v2", c_compact),
        ],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "tourn_work",
        tournament_id="r#tourn00",
        step=3,
        round_no=0,
    )

    # Expected rank order:
    # 1st: Entrant 3 (compiles, 2 passes, 0 faults, smaller source_bytes)
    # 2nd: Entrant 2 (compiles, 2 passes, 0 faults, larger source_bytes)
    # 3rd: Entrant 1 (compiles, 1 pass, 1 timeout fault)
    # 4th: Entrant 0 (does not compile)
    assert outcome.rankings == (3, 2, 1, 0)
    assert outcome.winner_index == 3
    assert outcome.runner_up_index == 2
    assert outcome.compile_attempts == 4
    assert outcome.compile_failures == 1
    assert b"\\" in outcome.discriminator_inputs
    assert strategies_for_k(3) == (
        "spec_strict",
        "defensive_boundary",
        "minimal_state_machine",
    )


def test_tournament_isolates_infra_error_from_candidate_compile_error(
    tmp_path, oracle_factory
):
    oracle = oracle_factory("pktdec")
    valid_c = "#include <stdio.h>\nint main(void) { return 0; }\n"
    with pytest.raises(TournamentInfraError):
        evaluate_tournament(
            [("spec_strict", valid_c)],
            [("r#obs0000", b"")],
            oracle=oracle,
            limits=ProcessLimits(),
            workdir=tmp_path / "infra_fail",
            tournament_id="r#tourn_err",
            step=1,
            round_no=0,
            cc="nonexistent_compiler_binary_xyz_999",
        )


# ===========================================================================
# 4. End-to-End Coordinated Arm D Execution, Ledger Parity & Verification
# ===========================================================================


def test_config_normalizes_coordinated_arm_aliases(tmp_path):
    assert ARM_D == "D"
    assert BASELINE_ARMS == ("A", "B", "C")
    assert ALL_ARMS == ("A", "B", "C", "D")
    assert normalize_arm("D") == "D"
    assert normalize_arm("armD") == "D"
    assert normalize_arm("coordinated") == "D"
    with pytest.raises(ValueError):
        normalize_arm("Z")

    cfg_path = tmp_path / "coord.json"
    cfg_path.write_text(
        json.dumps(
            {
                "experiment_id": "coord-alias-test",
                "targets": ["pktdec"],
                "arms": ["A", "coordinated"],
                "repetitions": 1,
                "n_initial": 4,
                "n_refinement": 8,
                "n_heldout": 10,
                "backend": {"kind": "mock", "max_tokens": FROZEN_MAX_TOKENS},
            }
        ),
        encoding="utf-8",
    )
    loaded = load_config(cfg_path)
    assert loaded.arms == ["A", "D"]


def test_end_to_end_coordinated_arm_d_mock_run_and_verify(tmp_path):
    cfg = smoke_config()
    cfg.experiment_id = "phase2-coord-e2e"
    cfg.targets = ["pktdec", "binint"]
    cfg.arms = ["C", "D"]
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS

    runs_root = tmp_path / "runs"
    exp_dir = runs_root / cfg.experiment_id
    generate_splits(cfg, exp_dir / "splits")
    run_experiment(
        cfg,
        runs_root,
        backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
        ensure_built=False,
        progress=False,
    )
    evaluate_experiment(cfg, exp_dir)
    rep = build_report(cfg, exp_dir)
    vres = verify_artifacts(cfg, exp_dir)
    assert vres["ok"], vres["errors"]
    assert "D" in rep["aggregate"]["arms"]
    assert "D-C" in rep["aggregate"]["paired"]

    # Check provenance records multi-agent versions
    prov = collect_provenance()
    assert prov["multi_agent_versions"] == {
        "tool_agents": TOOL_AGENTS_VERSION,
        "planner": PLANNER_VERSION,
        "tournament": TOURNAMENT_VERSION,
    }

    # Inspect Arm D run_result.json and SQLite ledger parity
    d_dir = exp_dir / "pktdec" / "armD_rep0"
    res = json.loads((d_dir / "run_result.json").read_text(encoding="utf-8"))
    assert res["status"] == "ok"
    assert res["outcome"] == "SCORED"
    assert res["model_calls"] <= cfg.budgets.model_calls_max_per_run
    assert len(res["planner_decisions"]) >= 4
    assert len(res["tool_invocations"]) >= 2
    assert len(res["tournaments"]) >= 1
    assert res["tournaments"][0]["k_candidates"] >= 2

    tools_used = {t["tool"] for t in res["tool_invocations"]}
    assert "static_inspector" in tools_used
    assert "dynamic_probe" in tools_used
    assert all(t["tool"] in TOOL_NAMES for t in res["tool_invocations"])

    ledger = Ledger(str(exp_dir / "ledger.sqlite"))
    try:
        db_tools = ledger.list_tool_invocations("pktdec_armD_rep0")
        db_plans = ledger.list_planner_decisions("pktdec_armD_rep0")
        db_tourns = ledger.list_tournaments("pktdec_armD_rep0")
        assert len(db_tools) == len(res["tool_invocations"])
        assert len(db_plans) == len(res["planner_decisions"])
        assert len(db_tourns) == len(res["tournaments"])
    finally:
        ledger.close()

    # Tampering with a planner decision evidence_id must fail verify_artifacts closed
    res["planner_decisions"][0]["evidence_ids"] = ["pktdec_armD_rep0#obs9999"]
    (d_dir / "run_result.json").write_text(json.dumps(res), encoding="utf-8")
    vres_tampered = verify_artifacts(cfg, exp_dir)
    assert not vres_tampered["ok"]
    assert any(
        REPRO_ERROR in e and "untraceable behavioral evidence_id" in e
        for e in vres_tampered["errors"]
    )


class _NonlinearRepairAndTournamentBackend(BackendBase):
    """Exercises broken Round-0 tournament -> REPAIR_COMPILE -> convergence."""

    experimental = False
    model_id = "scripted-phase2-nonlinear"

    def __init__(self) -> None:
        self.roles_called: list[str] = []

    def describe(self) -> dict:
        return {
            "kind": "mock",
            "model": self.model_id,
            "seed": 1,
            "max_tokens": FROZEN_MAX_TOKENS,
            "experimental": False,
        }

    def chat(self, messages, *, role=None, seed=None) -> ModelResponse:
        self.roles_called.append(str(role))
        if role == "analyst":
            text = "## SPEC\nDecode binary packets.\n\n```json\n{\"claims\": []}\n```\n"
        elif role == "implementer":
            # Both tournament entrants fail compilation initially so Planner
            # dynamically branches to REPAIR_COMPILE!
            text = "```c\n#include <stdio.h>\nint main(void) { broken_ident; }\n```"
        elif role == "implementer_repair":
            # Repair produces a valid compiling program
            text = (
                "```c\n#include <stdio.h>\n"
                "int main(void) { int c; while ((c = getchar()) != EOF) {} return 0; }\n```"
            )
        else:
            text = json.dumps(
                {
                    "schema_version": PLANNER_SCHEMA_VERSION,
                    "action": ACTION_TERMINATE,
                    "tournament_k": 1,
                    "rationale": "done",
                    "focus_evidence_ids": [],
                }
            )
        return ModelResponse(
            text=text,
            ok=True,
            model=self.model_id,
            usage_available=True,
            prompt_tokens=30,
            completion_tokens=25,
            http_attempts=1,
            latency_ms=1,
            finish_reason="stop",
        )


def test_coordinated_arm_nonlinear_compile_repair_recovery(tmp_path):
    cfg = ExperimentConfig()
    cfg.experiment_id = "phase2-repair-branch"
    cfg.targets = ["pktdec"]
    cfg.arms = ["D"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 8
    cfg.n_heldout = 10
    cfg.budgets.rounds_max = 2
    cfg.budgets.model_calls_max_per_run = 6
    cfg.budgets.compile_repair_attempts = 1
    cfg.backend.kind = "mock"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS

    backend = _NonlinearRepairAndTournamentBackend()
    runs_root = tmp_path / "runs"
    exp_dir = runs_root / cfg.experiment_id
    generate_splits(cfg, exp_dir / "splits")
    run_experiment(
        cfg, runs_root, backend=backend, ensure_built=False, progress=False
    )
    evaluate_experiment(cfg, exp_dir)
    build_report(cfg, exp_dir)
    vres = verify_artifacts(cfg, exp_dir)
    assert vres["ok"], vres["errors"]

    res = json.loads(
        (exp_dir / "pktdec" / "armD_rep0" / "run_result.json").read_text(
            encoding="utf-8"
        )
    )
    actions = [d["action"] for d in res["planner_decisions"]]
    assert ACTION_REPAIR_COMPILE in actions
    assert "implementer_repair" in backend.roles_called
    assert res["final_candidate"]["compiles"] is True


# ===========================================================================
# 5. Baseline Preservation (armA, armB, armC)
# ===========================================================================


def test_baseline_arms_unaffected_by_phase2(tmp_path):
    default_cfg = ExperimentConfig()
    assert default_cfg.arms == ["A", "B", "C"]

    cfg = ExperimentConfig()
    cfg.experiment_id = "phase2-baseline-guard"
    cfg.targets = ["pktdec"]
    cfg.arms = ["A", "B", "C"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 8
    cfg.n_heldout = 10
    cfg.budgets.rounds_max = 1
    cfg.budgets.model_calls_max_per_run = 6
    cfg.backend.kind = "mock"
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS
    cfg.backend.committed_max_tokens = FROZEN_MAX_TOKENS

    runs_root = tmp_path / "runs"
    exp_dir = runs_root / cfg.experiment_id
    generate_splits(cfg, exp_dir / "splits")
    run_experiment(
        cfg,
        runs_root,
        backend=MockBackend(max_tokens=FROZEN_MAX_TOKENS),
        ensure_built=False,
        progress=False,
    )
    evaluate_experiment(cfg, exp_dir)
    rep = build_report(cfg, exp_dir)
    vres = verify_artifacts(cfg, exp_dir)
    assert vres["ok"], vres["errors"]
    assert set(rep["aggregate"]["arms"]) == {"A", "B", "C"}
    assert set(rep["aggregate"]["paired"]) == {"C-A", "B-A", "C-B"}

    for arm in ("A", "B", "C"):
        arm_dir = exp_dir / "pktdec" / f"arm{arm}_rep0"
        res = json.loads((arm_dir / "run_result.json").read_text(encoding="utf-8"))
        assert res["tool_invocations"] == []
        assert res["planner_decisions"] == []
        assert res["tournaments"] == []
        for p in (arm_dir / "prompts").glob("*.json"):
            content = json.loads(p.read_text(encoding="utf-8"))["messages"][-1]["content"]
            assert "TOOL AGENT EVIDENCE SUMMARY:" not in content
            assert "TOURNAMENT CANDIDATE SYNTHESIS" not in content
            assert json.loads(p.read_text(encoding="utf-8"))["prompt_version"] == PROMPT_VERSION
