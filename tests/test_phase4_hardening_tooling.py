"""Phase 4 regression, deep RE/fuzz tooling, controlled CTAP ablation, and docs parity tests.

Covers:
1. Tournament Fairness, Order Independence & Evidence Strength Under Shared Caps:
   - Order-independent sub-quota selection (``0 < max_cand_execs < num_compiling``)
     via ``code_sha256`` so permuting ``[cand_A, cand_B]`` vs ``[cand_B, cand_A]``
     evaluates and promotes the exact same candidate code with zero positional
     bias, reporting ``allocation_policy == "order_independent_hash_subset"``,
     ``evaluation_complete is False``, and ``unevaluated_indices``.
   - Budget regimes ``max_cand_execs == 0``, ``max_cand_execs < num_compiling``,
     ``max_cand_execs == num_compiling``, and ``max_cand_execs > num_compiling``
     (both partial-bank and full-bank), verifying equal-prefix evaluation parity
     and per-entrant ``evidence_strength`` (``"none"`` / ``"partial"`` / ``"full"``).
2. Stagnation Counter & Probe Budget Guard Fixes:
   - ``stagnant_rounds`` resets to ``0`` when ``spec_version`` advances so active
     multi-round specification progress is not killed prematurely by
     ``stagnation_guard``.
   - ``can_probe`` allows zero-LLM-call ``PROBE_DYNAMIC`` when ``calls_remaining < 2``
     as long as oracle and probe budgets remain.
3. Static Inspector Hardening & Deep Cross-Platform RE / Mutation Fuzzing:
   - ``max_read_bytes`` bounded binary read cap and ``read_truncated`` reporting.
   - Refined ``_is_sensitive_string`` preserving benign ``/`` protocol strings
     (``HTTP/1.1``, ``a/b``, ``key/val``) while redacting target IDs, filesystem
     paths, repo directories, and credential tokens.
   - Path-free ``discover_re_tools()`` (``PATH``, ``GHIDRA_HOME``, ``RIZIN_BIN``).
   - Bounded ``inspect_disassembly()`` via ``run_observed()`` with black-box
     containment and graceful fallback when external tools are absent.
   - Deterministic seeded ``generate_fuzz_probes()`` + ``select_probe_inputs``
     mutation fallback routed strictly through ``run_probes()`` ->
     ``run_observed()``.
4. Controlled CTAP Ablation (``ablation.py`` & ``reconx ablate-ctap``):
   - Paired ``without_ctap`` (``ctap_enabled=False``) vs ``with_ctap``
     (``ctap_enabled=True``) under identical 5-agent budgets and shared splits.
   - Zero cross-agent proposals/reuses when disabled, active cross-agent
     proposals when enabled, fail-closed ``verify_artifacts()`` check on
     isolation violation, and strict report separation of engineering
     correctness vs empirical observations.
5. Documentation & Frozen Baseline Parity:
   - Active Markdown docs reflect Phases 0-4, mark Arm D / CTAP exploratory, and
     keep ``config/pilot.json`` fixed to ``["A", "B", "C"]``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil

import pytest

import reconx.arms as arms_mod
from reconx.__main__ import main as cli_main
from reconx.ablation import ABLATION_SCHEMA_VERSION, run_ctap_ablation
from reconx.arms import RunContext, run_arm
from reconx.backend import BackendBase, ModelResponse
from reconx.config import ProcessLimits, load_config
from reconx.ledger import Ledger
from reconx.planner import (
    ACTION_IMPLEMENT_CANDIDATES,
    ACTION_PROBE_DYNAMIC,
    PlannerState,
    allowed_actions,
    select_next_action,
)
from reconx.runner import smoke_config
from reconx.targets import DEFAULT_BIN_DIR, REPO_ROOT, TARGET_SRC_DIR, load_oracle
from reconx.tool_agents import (
    ToolAccessError,
    _is_sensitive_string,
    discover_re_tools,
    extract_strings,
    generate_fuzz_probes,
    inspect_disassembly,
    inspect_static,
    run_probes,
    select_probe_inputs,
)
from reconx.tournament import (
    ALLOC_EQUAL_PREFIX,
    ALLOC_HASH_SUBSET,
    ALLOC_ZERO_BUDGET,
    EVIDENCE_FULL,
    EVIDENCE_NONE,
    EVIDENCE_PARTIAL,
    OUTCOME_INCONCLUSIVE_BUDGET,
    OUTCOME_VERIFIED_WINNER,
    _code_hashes,
    _subset_priority_hash,
    evaluate_tournament,
)
from reconx.verify import REPRO_ERROR, frozen_token_budget, verify_artifacts

FROZEN_MAX_TOKENS = frozen_token_budget()[0]


# ===========================================================================
# 1. Tournament Fairness Under Shared Candidate-Execution Caps
# ===========================================================================


_BUGGY_C = """\
#include <stdio.h>
int main(void) {
    puts("DEFINITELY_WRONG_OUTPUT_FOR_RLD");
    return 99;
}
"""

# Minimal program matching empty input on rld (empty stdin -> empty stdout, exit 0)
_EMPTY_OK_RLD_C = """\
#include <stdio.h>
int main(void) {
    int c = getchar();
    if (c == EOF) {
        return 0;
    }
    putchar(c);
    return 0;
}
"""


def _salt_for_seeded_priority(
    first_src: str,
    second_src: str,
    *,
    selection_seed: int | str,
    tournament_id: str,
) -> tuple[str, str]:
    """Deterministically salt ``first_src`` so it wins seeded subset priority over ``second_src``."""
    sha2, norm2 = _code_hashes(second_src)
    prio2 = _subset_priority_hash(selection_seed, tournament_id, sha2, norm2)
    for nonce in range(512):
        cand1 = f"/* salt={nonce:03d} */\n{first_src}"
        sha1, norm1 = _code_hashes(cand1)
        prio1 = _subset_priority_hash(selection_seed, tournament_id, sha1, norm1)
        if prio1 < prio2:
            return cand1, second_src
    raise AssertionError("unreachable: failed to find seeded priority nonce")


def test_tournament_never_promotes_unevaluated_entrant_and_seeded_order_independence(
    tmp_path, built_targets
):
    limits = ProcessLimits(timeout_s=2.0, mem_mb=256, out_cap_bytes=65536)
    oracle = load_oracle("rld", limits, DEFAULT_BIN_DIR)
    o_empty = oracle.observe(b"")
    assert o_empty.exit_code == 0 and o_empty.stdout == b""

    eval_bank = [
        ("rld#obs0000", b""),
        ("rld#obs0001", b"\x03A"),
        ("rld#obs0002", b"\x02B"),
        ("rld#obs0003", b"\x01Z"),
    ]

    fixed_seed = 777
    fixed_tid = "rld_armD_rep0#tourn00"

    # 1. Unevaluated non-promotion + order-independence test (max_cand_execs=1):
    # The evaluated entrant is falsified (0/1) while the second compiling entrant
    # remains unevaluated (evidence_strength == "none").  In BOTH [A, B] and [B, A]
    # entrant orders, the exact same candidate is evaluated, outcome.inconclusive is
    # True, outcome.winner_promoted is False, outcome.winner is None, and the
    # unevaluated entrant is NEVER promoted!
    falsified_eval, unevaluated_ok = _salt_for_seeded_priority(
        _BUGGY_C,
        _EMPTY_OK_RLD_C,
        selection_seed=fixed_seed,
        tournament_id=fixed_tid,
    )
    out_ab = evaluate_tournament(
        [("spec_strict", falsified_eval), ("defensive_boundary", unevaluated_ok)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "cap1_inconc_ab",
        tournament_id=fixed_tid,
        step=1,
        round_no=0,
        max_cand_execs=1,
        selection_seed=fixed_seed,
    )
    out_ba = evaluate_tournament(
        [("defensive_boundary", unevaluated_ok), ("spec_strict", falsified_eval)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "cap1_inconc_ba",
        tournament_id=fixed_tid,
        step=1,
        round_no=0,
        max_cand_execs=1,
        selection_seed=fixed_seed,
    )
    for out, expected_uneval in ((out_ab, (1,)), (out_ba, (0,))):
        assert out.allocation_policy == ALLOC_HASH_SUBSET
        assert out.evaluation_complete is False
        assert out.candidate_execs == 1
        assert out.unevaluated_indices == expected_uneval
        assert out.inconclusive is True
        assert out.outcome_status == OUTCOME_INCONCLUSIVE_BUDGET
        assert out.winner_promoted is False
        assert out.winner is None
        assert out.winner_index is None
        assert out.winner_evidence_strength == EVIDENCE_NONE
        d = out.as_dict()
        assert d["inconclusive"] is True
        assert d["outcome_status"] == OUTCOME_INCONCLUSIVE_BUDGET
        assert d["winner_promoted"] is False
        assert d["winner_index"] is None
        assert d["winner_evidence_strength"] == EVIDENCE_NONE

    eval_ent_ab = next(e for e in out_ab.entrants if e.evaluated_count == 1)
    eval_ent_ba = next(e for e in out_ba.entrants if e.evaluated_count == 1)
    assert eval_ent_ab.code_sha256 == eval_ent_ba.code_sha256
    assert eval_ent_ab.pass_count == 0
    assert eval_ent_ab.evidence_strength == EVIDENCE_PARTIAL

    # 2. Seed & tournament_id variation test:
    # Varying selection_seed or tournament_id varies which candidate hash receives
    # the sub-quota evaluation, while remaining 100% order-independent for every
    # fixed (selection_seed, tournament_id) pair.
    selected_hashes_by_seed: set[str] = set()
    selected_hashes_by_tid: set[str] = set()
    for s_val in range(16):
        r_forward = evaluate_tournament(
            [("spec_strict", _BUGGY_C), ("defensive_boundary", _EMPTY_OK_RLD_C)],
            eval_bank,
            oracle=oracle,
            limits=limits,
            workdir=tmp_path / f"seed_var_fwd_{s_val}",
            tournament_id="step-fixed",
            step=1,
            round_no=0,
            max_cand_execs=1,
            selection_seed=s_val,
        )
        r_reverse = evaluate_tournament(
            [("defensive_boundary", _EMPTY_OK_RLD_C), ("spec_strict", _BUGGY_C)],
            eval_bank,
            oracle=oracle,
            limits=limits,
            workdir=tmp_path / f"seed_var_rev_{s_val}",
            tournament_id="step-fixed",
            step=1,
            round_no=0,
            max_cand_execs=1,
            selection_seed=s_val,
        )
        h_fwd = next(e.code_sha256 for e in r_forward.entrants if e.evaluated_count == 1)
        h_rev = next(e.code_sha256 for e in r_reverse.entrants if e.evaluated_count == 1)
        assert h_fwd == h_rev  # strictly order-independent for every seed
        selected_hashes_by_seed.add(h_fwd)

        t_fwd = evaluate_tournament(
            [("spec_strict", _BUGGY_C), ("defensive_boundary", _EMPTY_OK_RLD_C)],
            eval_bank,
            oracle=oracle,
            limits=limits,
            workdir=tmp_path / f"tid_var_fwd_{s_val}",
            tournament_id=f"tourn-{s_val}",
            step=s_val,
            round_no=0,
            max_cand_execs=1,
            selection_seed=42,
        )
        t_rev = evaluate_tournament(
            [("defensive_boundary", _EMPTY_OK_RLD_C), ("spec_strict", _BUGGY_C)],
            eval_bank,
            oracle=oracle,
            limits=limits,
            workdir=tmp_path / f"tid_var_rev_{s_val}",
            tournament_id=f"tourn-{s_val}",
            step=s_val,
            round_no=0,
            max_cand_execs=1,
            selection_seed=42,
        )
        th_fwd = next(e.code_sha256 for e in t_fwd.entrants if e.evaluated_count == 1)
        th_rev = next(e.code_sha256 for e in t_rev.entrants if e.evaluated_count == 1)
        assert th_fwd == th_rev  # strictly order-independent for every tournament_id
        selected_hashes_by_tid.add(th_fwd)
        if len(selected_hashes_by_seed) == 2 and len(selected_hashes_by_tid) == 2:
            break

    assert len(selected_hashes_by_seed) == 2
    assert len(selected_hashes_by_tid) == 2

    # 3. Positive verified partial evaluation (1/1 pass): evaluated entrant has
    # evidence_strength == "partial" (!= "none") and pass_count == 1, so it is a
    # verified partial winner in both [ok, buggy] and [buggy, ok] orders.
    ok_prio, buggy_other = _salt_for_seeded_priority(
        _EMPTY_OK_RLD_C,
        _BUGGY_C,
        selection_seed=fixed_seed,
        tournament_id="rld#verified_partial",
    )
    pass_ab = evaluate_tournament(
        [("spec_strict", ok_prio), ("defensive_boundary", buggy_other)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "cap1_pass_ab",
        tournament_id="rld#verified_partial",
        step=3,
        round_no=0,
        max_cand_execs=1,
        selection_seed=fixed_seed,
    )
    pass_ba = evaluate_tournament(
        [("defensive_boundary", buggy_other), ("spec_strict", ok_prio)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "cap1_pass_ba",
        tournament_id="rld#verified_partial",
        step=3,
        round_no=0,
        max_cand_execs=1,
        selection_seed=fixed_seed,
    )
    for out in (pass_ab, pass_ba):
        assert out.inconclusive is False
        assert out.outcome_status == OUTCOME_VERIFIED_WINNER
        assert out.winner_promoted is True
        assert out.winner is not None and out.winner.source == ok_prio
        assert out.winner_evidence_strength == EVIDENCE_PARTIAL


class _InconclusiveRound1ArmDBackend(BackendBase):
    """Round 0 promotes a verified candidate; Round 1 hits max_cand_execs=1 with 1 fail + 1 unevaluated."""

    experimental = False
    model_id = "scripted-inconclusive-round1"

    def __init__(self, r0_src: str, r1_falsified: str, r1_unevaluated: str) -> None:
        self.r0_src = r0_src
        self.r1_falsified = r1_falsified
        self.r1_unevaluated = r1_unevaluated
        self.analyst_calls = 0
        self.r1_impl_calls = 0

    def describe(self) -> dict:
        return {
            "kind": "mock",
            "model": self.model_id,
            "seed": 1,
            "max_tokens": FROZEN_MAX_TOKENS,
            "experimental": False,
        }

    def chat(self, messages, *, role=None, seed=None) -> ModelResponse:
        user_text = messages[-1]["content"]
        if role == "analyst":
            self.analyst_calls += 1
            if self.analyst_calls == 1:
                return ModelResponse(
                    text="## SPEC\nInitial RLD draft.\n\n```json\n{\"claims\": []}\n```\n",
                    ok=True,
                    model=self.model_id,
                    finish_reason="stop",
                )
            citable_section = user_text.rsplit("CITABLE EVIDENCE IDS", 1)[-1]
            matches = re.findall(
                r"\b[A-Za-z0-9_]+#(?:obs|cex)\d+\b(?!#oracle)", citable_section
            )
            ev_id = matches[0] if matches else "rld_armD_rep0#obs0000"
            delta = {
                "schema_version": "recon-delta-v2",
                "spec_delta": [{"op": "add", "text": "Round-1 refinement clause."}],
                "no_change": False,
                "justification": "Refine specification for counterexample.",
                "evidence_ids": [ev_id],
            }
            return ModelResponse(
                text=json.dumps(delta),
                ok=True,
                model=self.model_id,
                finish_reason="stop",
            )

        if "Round-1 refinement clause." not in user_text:
            return ModelResponse(
                text=f"```c\n{self.r0_src}\n```\n",
                ok=True,
                model=self.model_id,
                finish_reason="stop",
            )

        self.r1_impl_calls += 1
        chosen = (
            self.r1_falsified if self.r1_impl_calls == 1 else self.r1_unevaluated
        )
        return ModelResponse(
            text=f"```c\n{chosen}\n```\n",
            ok=True,
            model=self.model_id,
            finish_reason="stop",
        )


def test_arm_d_preserves_existing_candidate_on_inconclusive_tournament(
    tmp_path, monkeypatch, built_targets
):
    run_id = "rld_armD_rep0"
    run_seed = 101
    r0_winner_src = (
        "/* PREEXISTING_ROUND0_WINNER */\n"
        + _EMPTY_OK_RLD_C
    )
    r1_fail_base = (
        "/* ROUND1_FALSIFIED_ENTRANT */\n"
        + _BUGGY_C
    )
    r1_uneval_base = (
        "/* ROUND1_UNEVALUATED_ENTRANT */\n"
        "#include <stdio.h>\n"
        "int main(void) { int c; while ((c = getchar()) != EOF) putchar(c); return 0; }\n"
    )
    # Salt r1_fail_base so in Round-1 tournament (rld_armD_rep0#tourn01, seed=101)
    # under max_cand_execs=1, r1_falsified is evaluated (0/1 fail) and r1_unevaluated
    # stays unevaluated (0/0, evidence_strength == "none").
    r1_falsified, r1_unevaluated = _salt_for_seeded_priority(
        r1_fail_base,
        r1_uneval_base,
        selection_seed=run_seed,
        tournament_id=f"{run_id}#tourn01",
    )

    # Force 2 entrants per tournament so Round 1 exercises K=2 entrants under
    # remaining candidate execution budget rem_cand == 1.
    monkeypatch.setattr(
        arms_mod,
        "strategies_for_k",
        lambda _k: ("spec_strict", "defensive_boundary"),
    )

    cfg = smoke_config()
    cfg.arms = ["D"]
    cfg.targets = ["rld"]
    cfg.budgets.rounds_max = 2
    cfg.budgets.model_calls_max_per_run = 10
    # Budget math:
    # - Round 0 tournament: 2 entrants * 2 eval inputs (initial b"" + probed b"\x01A") = 4 execs
    # - Round 0 diff_test on refinement ([b"\x01A"]): +1 exec => 5 execs used
    # - Round 1 tournament receives rem_cand = 6 - 5 = 1 (max_cand_execs=1)!
    cfg.budgets.candidate_exec_max_per_run = 6

    oracle = load_oracle("rld", cfg.process, DEFAULT_BIN_DIR)
    out_dir = tmp_path / "rld" / "armD_rep0"
    ledger = Ledger(str(tmp_path / "ledger.sqlite"))
    backend = _InconclusiveRound1ArmDBackend(
        r0_winner_src, r1_falsified, r1_unevaluated
    )
    try:
        ctx = RunContext(
            config=cfg,
            ledger=ledger,
            backend=backend,
            oracle=oracle,
            target_id="rld",
            arm="D",
            rep=0,
            seed=run_seed,
            run_id=run_id,
            out_dir=out_dir,
            initial=[b""],
            refinement=[b"\x01A"],
        )
        res = run_arm(ctx)
        db_tourns = ledger.list_tournaments(run_id)
    finally:
        ledger.close()

    assert len(res["tournaments"]) == 2
    assert len(db_tourns) == 2

    t0, t1 = res["tournaments"][0], res["tournaments"][1]
    assert t0["winner_promoted"] is True
    assert t0["inconclusive"] is False

    assert t1["candidate_execs"] == 1
    assert t1["allocation_policy"] == ALLOC_HASH_SUBSET
    assert t1["inconclusive"] is True
    assert t1["outcome_status"] == OUTCOME_INCONCLUSIVE_BUDGET
    assert t1["winner_promoted"] is False
    assert t1["winner_index"] is None
    assert t1["winner_evidence_strength"] == EVIDENCE_NONE
    assert len(t1["unevaluated_indices"]) == 1

    # Arm D MUST preserve the pre-existing Round-0 candidate and never replace
    # it with the unevaluated Round-1 entrant!
    assert res["final_candidate_compiles"] is True
    assert res["final_candidate"]["present"] is True
    assert res["final_candidate"]["round"] == 0
    saved_terminal = (out_dir / res["final_candidate"]["path"]).read_text(
        encoding="utf-8"
    )
    assert "PREEXISTING_ROUND0_WINNER" in saved_terminal
    assert "ROUND1_UNEVALUATED_ENTRANT" not in saved_terminal
    assert "ROUND1_FALSIFIED_ENTRANT" not in saved_terminal
    assert list((out_dir / "candidates").glob("round1_*.c")) == []
    assert any("preserved existing candidate" in n for n in res["notes"])


def test_tournament_budget_regimes_equal_prefix_and_evidence_strength(
    tmp_path, built_targets
):
    limits = ProcessLimits(timeout_s=2.0, mem_mb=256, out_cap_bytes=65536)
    oracle = load_oracle("rld", limits, DEFAULT_BIN_DIR)
    # Use 4 literal-run rld inputs where full passthrough passes 4/4 while _EMPTY_OK_RLD_C
    # passes b"" and 1-byte output? Wait: on b"\x01A" (2 bytes), _EMPTY_OK_RLD_C only outputs
    # 1 byte (fails!), whereas passthrough outputs all bytes (passes 4/4!).
    passthrough_c = (
        "#include <stdio.h>\n"
        "int main(void) { int c; while ((c = getchar()) != EOF) putchar(c); return 0; }\n"
    )
    eval_bank = [
        ("rld#obs0000", b""),
        ("rld#obs0001", b"\x01A"),
        ("rld#obs0002", b"\x02B"),
        ("rld#obs0003", b"\x03C"),
    ]

    # Regime 0: max_cand_execs == 0 -> zero_budget_unverified, evidence_strength == "none"
    out_zero = evaluate_tournament(
        [("spec_strict", _BUGGY_C), ("defensive_boundary", passthrough_c)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "tourn_cap0",
        tournament_id="rld#tourn_cap0",
        step=1,
        round_no=0,
        max_cand_execs=0,
    )
    assert out_zero.allocation_policy == ALLOC_ZERO_BUDGET
    assert out_zero.evaluation_complete is False
    assert out_zero.candidate_execs == 0
    assert out_zero.unevaluated_indices == (0, 1)
    assert out_zero.inconclusive is True
    assert out_zero.outcome_status == OUTCOME_INCONCLUSIVE_BUDGET
    assert out_zero.winner_promoted is False
    assert out_zero.winner is None
    assert all(e.evidence_strength == EVIDENCE_NONE for e in out_zero.entrants)

    # Regime 1: max_cand_execs == num_compiling (cap=2, 2 compiling entrants, 4 inputs) ->
    # equal_prefix_quota (1 input each), evaluation_complete=False, evidence_strength="partial"
    out_eq = evaluate_tournament(
        [("spec_strict", _BUGGY_C), ("defensive_boundary", passthrough_c)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "tourn_cap_eq",
        tournament_id="rld#tourn_cap_eq",
        step=2,
        round_no=0,
        max_cand_execs=2,
    )
    assert out_eq.allocation_policy == ALLOC_EQUAL_PREFIX
    assert out_eq.evaluation_complete is False
    assert out_eq.unevaluated_indices == ()
    assert out_eq.candidate_execs == 2
    assert [e.evaluated_count for e in out_eq.entrants] == [1, 1]
    assert [e.evidence_strength for e in out_eq.entrants] == [
        EVIDENCE_PARTIAL,
        EVIDENCE_PARTIAL,
    ]
    assert out_eq.winner_index == 1
    assert out_eq.as_dict()["winner_evidence_strength"] == EVIDENCE_PARTIAL

    # Regime 2: max_cand_execs > num_compiling with remainder (cap=5, 2 compiling, 4 inputs) ->
    # equal_quota = 5 // 2 = 2 inputs each (4 total execs; remainder 1 is NOT given to
    # Entrant 0, preserving identical prefix parity), evidence_strength="partial"
    out_partial_gt = evaluate_tournament(
        [("spec_strict", _EMPTY_OK_RLD_C), ("defensive_boundary", passthrough_c)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "tourn_cap5",
        tournament_id="rld#tourn_cap5",
        step=3,
        round_no=0,
        max_cand_execs=5,
    )
    assert out_partial_gt.allocation_policy == ALLOC_EQUAL_PREFIX
    assert out_partial_gt.evaluation_complete is False
    assert out_partial_gt.unevaluated_indices == ()
    assert out_partial_gt.candidate_execs == 4
    assert [e.evaluated_count for e in out_partial_gt.entrants] == [2, 2]
    assert out_partial_gt.entrants[0].pass_count == 1  # passes b"", fails b"\x01A"
    assert out_partial_gt.entrants[1].pass_count == 2  # passes both
    assert out_partial_gt.winner_index == 1
    assert out_partial_gt.winner.evidence_strength == EVIDENCE_PARTIAL

    # Regime 3: max_cand_execs >= num_compiling * len(eval_bank) (cap=8, 2 compiling, 4 inputs) ->
    # evaluation_complete=True, evidence_strength="full"
    out_full = evaluate_tournament(
        [("spec_strict", _EMPTY_OK_RLD_C), ("defensive_boundary", passthrough_c)],
        eval_bank,
        oracle=oracle,
        limits=limits,
        workdir=tmp_path / "tourn_cap8",
        tournament_id="rld#tourn_cap8",
        step=4,
        round_no=0,
        max_cand_execs=8,
    )
    assert out_full.allocation_policy == ALLOC_EQUAL_PREFIX
    assert out_full.evaluation_complete is True
    assert out_full.unevaluated_indices == ()
    assert out_full.candidate_execs == 8
    assert [e.evaluated_count for e in out_full.entrants] == [4, 4]
    assert [e.evidence_strength for e in out_full.entrants] == [
        EVIDENCE_FULL,
        EVIDENCE_FULL,
    ]
    assert out_full.winner_index == 1
    assert out_full.as_dict()["winner_evidence_strength"] == EVIDENCE_FULL


# ===========================================================================
# 2. Stagnation Reset on Spec Advancement & Zero-LLM-Call Probe Budget Guard
# ===========================================================================


def test_can_probe_allows_zero_llm_call_probing_when_calls_remaining_below_two():
    state_one_call = PlannerState(
        step=4,
        round_no=1,
        calls_remaining=1,
        oracle_execs_remaining=50,
        cand_execs_remaining=50,
        time_remaining_s=120.0,
        static_inspected=True,
        probe_batches_run=1,
        unprobed_pool_remaining=10,
        has_spec=True,
        spec_version=1,
        last_spec_state="initial_spec_accepted",
        spec_updated_since_impl=False,
        new_evidence_since_spec=False,
        has_candidate=True,
        candidate_compiles=True,
        repair_attempts_this_round=0,
        repair_attempts_max=1,
        open_cex_count=3,
        disclosed_cex_count=3,
        refinement_pool_size=12,
        dominant_failure_mode="stdout_divergence",
        fault_count=0,
        citable_evidence_ids=("r#obs0000", "r#cex000"),
        action_history=(ACTION_IMPLEMENT_CANDIDATES,),
        stagnant_rounds=0,
        max_rounds=3,
    )
    legal = allowed_actions(state_one_call)
    assert ACTION_PROBE_DYNAMIC in legal
    dec = select_next_action(state_one_call)
    assert dec.action == ACTION_PROBE_DYNAMIC

    state_zero_calls = PlannerState(
        **{**state_one_call.__dict__, "calls_remaining": 0}
    )
    assert ACTION_PROBE_DYNAMIC in allowed_actions(state_zero_calls)


class _MultiRoundSpecProgressBackend(BackendBase):
    """Advances spec_version across rounds 1 and 2 before converging in round 3.

    If stagnant_rounds failed to reset on spec_version advancement, round 2
    would hit stagnant_rounds == 2 (DEFAULT_MAX_STAGNANT_ROUNDS) and abort via
    stagnation_guard before round 3 could synthesize the winning candidate.
    """

    experimental = False
    model_id = "scripted-spec-progress-v1"

    def __init__(self) -> None:
        self.analyst_calls = 0
        self.impl_rounds_seen: list[int] = []

    def describe(self) -> dict:
        return {
            "kind": "mock",
            "model": self.model_id,
            "seed": 1,
            "max_tokens": FROZEN_MAX_TOKENS,
            "experimental": False,
        }

    def chat(self, messages, *, role=None, seed=None) -> ModelResponse:
        user_text = messages[-1]["content"]
        if role == "analyst":
            self.analyst_calls += 1
            if self.analyst_calls == 1:
                return ModelResponse(
                    text="## SPEC\nBase protocol draft v1.\n\n```json\n{\"claims\": []}\n```\n",
                    ok=True,
                    model=self.model_id,
                    finish_reason="stop",
                )
            # Extract first real citable evidence id from the final CITABLE EVIDENCE IDS list
            citable_section = user_text.rsplit("CITABLE EVIDENCE IDS", 1)[-1]
            matches = re.findall(
                r"\b[A-Za-z0-9_]+#(?:obs|cex)\d+\b(?!#oracle)", citable_section
            )
            ev_id = matches[0] if matches else "rld_armD_rep0#obs0000"
            delta = {
                "schema_version": "recon-delta-v2",
                "spec_delta": [
                    {
                        "op": "add",
                        "text": f"Refinement clause v{self.analyst_calls}.",
                    }
                ],
                "no_change": False,
                "justification": f"Advance specification to version {self.analyst_calls}.",
                "evidence_ids": [ev_id],
            }
            return ModelResponse(
                text=json.dumps(delta),
                ok=True,
                model=self.model_id,
                finish_reason="stop",
            )

        # Implementer: stay wrong while spec is at v1/v2/v3, then match the 6-input
        # refinement pool once spec reaches v4 (round 3)!
        if "Refinement clause v4." in user_text:
            self.impl_rounds_seen.append(3)
            c_code = (
                "```c\n#include <stdio.h>\n"
                "int main(void) { int c; while ((c = getchar()) != EOF) putchar(c); return 0; }\n```\n"
            )
        else:
            self.impl_rounds_seen.append(self.analyst_calls - 1)
            c_code = (
                "```c\n#include <stdio.h>\n"
                "int main(void) { puts(\"MISMATCH\"); return 7; }\n```\n"
            )
        return ModelResponse(
            text=c_code, ok=True, model=self.model_id, finish_reason="stop"
        )


def test_stagnant_rounds_resets_when_spec_version_advances(tmp_path, built_targets):
    cfg = smoke_config()
    cfg.arms = ["D"]
    cfg.targets = ["rld"]
    cfg.budgets.rounds_max = 3
    cfg.budgets.model_calls_max_per_run = 16
    limits = cfg.process
    oracle = load_oracle("rld", limits, DEFAULT_BIN_DIR)
    ledger = Ledger(str(tmp_path / "ledger.sqlite"))
    backend = _MultiRoundSpecProgressBackend()
    try:
        ctx = RunContext(
            config=cfg,
            ledger=ledger,
            backend=backend,
            oracle=oracle,
            target_id="rld",
            arm="D",
            rep=0,
            seed=101,
            run_id="rld_armD_rep0",
            out_dir=tmp_path / "rld" / "armD_rep0",
            initial=[b""],
            refinement=[b"", b"\x01A", b"\x02B", b"\x03C", b"\x01X\x02Y", b"\x04Z"],
        )
        res = run_arm(ctx)
    finally:
        ledger.close()

    assert res["status"] == "ok"
    assert res["spec_version"] == 4
    assert 3 in backend.impl_rounds_seen
    assert "stagnation_guard" not in (res.get("stop_reason") or "")
    assert "verified_zero_counterexamples" in (res.get("stop_reason") or "")


# ===========================================================================
# 3. Static Inspector Hardening & Deep RE / Mutation Fuzzing Tooling
# ===========================================================================


def test_static_inspector_bounded_read_and_refined_sensitive_string_filter(built_targets):
    bin_path = built_targets["pktdec"]["path"]
    capped = inspect_static(
        bin_path,
        evidence_id="pktdec_armD_rep0#static001",
        max_read_bytes=512,
    )
    assert capped["bytes_inspected"] == 512
    assert capped["max_read_bytes"] == 512
    assert capped["size_bytes"] > 512
    assert capped["read_truncated"] is True

    with pytest.raises(ValueError, match="max_read_bytes"):
        inspect_static(bin_path, evidence_id="bad", max_read_bytes=0)

    # Benign protocol/format tokens containing '/' MUST be preserved
    for benign in ("HTTP/1.1", "a/b", "key/val", "application/json", "N/A"):
        assert _is_sensitive_string(benign) is False, f"over-redacted benign string: {benign}"

    # Actual filesystem paths, repo directories, target names, and secrets MUST be redacted
    for sensitive in (
        "pktdec",
        "helper.c",
        "/home/alice/project/main",
        "/tmp/probe_input",
        r"C:\Users\alice\Desktop\secret",
        r"\\fileserver\share\dump",
        "targets/custom_bin",
        ".secrets/api_token",
        "../outside/file",
        "sk-proj-1234567890abcdef",
        "OPENAI_API_KEY=secret",
        "Authorization: Bearer abcdefghijklmnop",
    ):
        assert _is_sensitive_string(sensitive) is True, f"failed to redact: {sensitive}"

    payload = (
        b"\x00HTTP/1.1\x00key/val\x00/home/user/targets/pktdec.c\x00"
        b"C:\\Users\\admin\\key\x00fmt/v1\x00sk-1234567890abcdef\x00"
    )
    kept, total, redacted = extract_strings(payload)
    assert total == 6
    assert redacted == 3
    assert kept == ["HTTP/1.1", "key/val", "fmt/v1"]


def test_discover_re_tools_and_bounded_disassembly_with_fallback(
    tmp_path, monkeypatch, built_targets
):
    # 1. Path-free discovery via GHIDRA_HOME and RIZIN_BIN env vars
    fake_ghidra = tmp_path / "ghidra_install" / "support"
    fake_ghidra.mkdir(parents=True)
    ghidra_script = fake_ghidra / (
        "analyzeHeadless.bat" if os.name == "nt" else "analyzeHeadless"
    )
    ghidra_script.write_text("echo ghidra\n", encoding="utf-8")

    fake_rizin = tmp_path / ("rizin.exe" if os.name == "nt" else "rizin")
    fake_rizin.write_text("echo rizin\n", encoding="utf-8")

    monkeypatch.setenv("GHIDRA_HOME", str(tmp_path / "ghidra_install"))
    monkeypatch.setenv("RIZIN_BIN", str(fake_rizin))
    caps = discover_re_tools()
    assert caps["ghidra"]["available"] is True
    assert caps["ghidra"]["source"] == "GHIDRA_HOME"
    assert caps["rizin"]["available"] is True
    assert caps["rizin"]["source"] == "RIZIN_BIN"
    # Host filesystem paths must never appear in prompt-visible discovery dicts
    assert str(tmp_path) not in json.dumps(caps)

    monkeypatch.delenv("GHIDRA_HOME", raising=False)
    monkeypatch.delenv("RIZIN_BIN", raising=False)

    # 2. Sandbox containment: inspect_disassembly blocks targets/*.c
    with pytest.raises(ToolAccessError):
        inspect_disassembly(
            TARGET_SRC_DIR / "pktdec.c",
            evidence_id="bad#disasm",
            allowed_roots=(REPO_ROOT, TARGET_SRC_DIR),
        )

    # 3. Live bounded disassembly via run_observed() when objdump is available
    bin_path = built_targets["cksum"]["path"]
    if shutil.which("objdump") is not None:
        disasm = inspect_disassembly(bin_path, evidence_id="cksum_armD_rep0#disasm001")
        assert disasm["available"] is True
        assert disasm["tool"] in ("objdump", "objdump+rizin")
        assert disasm["execs"] >= 1
        assert disasm["function_count"] >= 1
        assert len(disasm["snippet"]) <= 16
        assert len(disasm["immediate_constants"]) <= 24
        serialized = json.dumps(disasm)
        assert str(DEFAULT_BIN_DIR) not in serialized
        assert "cksum" not in json.dumps(disasm["snippet"]).lower()

        static_ext = inspect_static(
            bin_path,
            evidence_id="cksum_armD_rep0#static002",
            use_external=True,
            include_disassembly=True,
        )
        assert static_ext["disassembly"] is not None
        assert static_ext["disassembly"]["available"] is True
        assert static_ext["external_execs"] >= 2

    # 4. Graceful fallback when no external RE binaries exist on PATH
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    missing_disasm = inspect_disassembly(bin_path, evidence_id="cksum#disasm_missing")
    assert missing_disasm["available"] is False
    assert missing_disasm["tool"] is None
    assert missing_disasm["execs"] == 0


def test_deterministic_seeded_mutation_fuzzer_and_probe_routing(built_targets):
    seeds = [b"\x01\x04ABCD", b"mode=fast\n"]
    p1 = generate_fuzz_probes(seeds, target_hint="pktdec", step_index=2, seed=42, k=10)
    p2 = generate_fuzz_probes(seeds, target_hint="pktdec", step_index=2, seed=42, k=10)
    p3 = generate_fuzz_probes(seeds, target_hint="pktdec", step_index=3, seed=42, k=10)
    assert p1 == p2
    assert p1 != p3
    assert len(p1) == 10
    assert len({inp for inp, _r in p1}) == 10

    reasons = {reason for _inp, reason in p1}
    # Interleaved families guarantee diverse black-box mutation coverage
    assert any(r.startswith(("fuzz_bit_flip", "fuzz_byte")) for r in reasons)
    assert any("length" in r or "truncation" in r or "oversized" in r for r in reasons)
    assert any("boundary" in r for r in reasons)
    assert any("delimiter_kv" in r for r in reasons)

    # Default select_probe_inputs (allow_mutations=False) never leaves pool
    pool = [b"only_pool_item"]
    strict_sel = select_probe_inputs(pool, exclude={b"only_pool_item"}, k=4)
    assert strict_sel == []

    # Opt-in allow_mutations=True supplies deterministic mutation probes when pool is exhausted
    mut_sel = select_probe_inputs(
        pool,
        exclude={b"only_pool_item"},
        k=4,
        allow_mutations=True,
        mutation_seeds=seeds,
        step_index=1,
        seed=99,
    )
    assert len(mut_sel) == 4
    assert all(r.startswith("fuzz_") for _inp, r in mut_sel)

    # Execute generated fuzz probes exclusively through run_probes -> run_observed
    bin_path = built_targets["pktdec"]["path"]
    limits = ProcessLimits(timeout_s=1.0, mem_mb=256, out_cap_bytes=16384)
    records, fresh = run_probes(
        bin_path,
        mut_sel,
        limits=limits,
        id_prefix="fuzz_test#obs",
        start_index=0,
    )
    assert fresh == 4
    assert [r.evidence_id for r in records] == [
        "fuzz_test#obs0000",
        "fuzz_test#obs0001",
        "fuzz_test#obs0002",
        "fuzz_test#obs0003",
    ]


# ===========================================================================
# 4. Controlled CTAP Ablation Harness & CLI Verification
# ===========================================================================


def test_controlled_ctap_ablation_harness_and_cli(tmp_path, built_targets):
    cfg = smoke_config()
    cfg.targets = ["pktdec"]
    cfg.repetitions = 1
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS

    report = run_ctap_ablation(
        cfg,
        tmp_path / "ablation_runs",
        ensure_built=False,
        progress=False,
    )
    assert report["schema_version"] == ABLATION_SCHEMA_VERSION
    assert report["exploratory"] is True
    assert report["experimental"] is False
    assert "NON-EXPERIMENTAL" in report["evidence_tier"]

    eng = report["engineering_correctness"]
    assert eng["ok"] is True
    assert eng["without_ctap_verify_ok"] is True
    assert eng["with_ctap_verify_ok"] is True
    assert eng["splits_disjoint_and_identical"] is True
    assert eng["equal_cell_counts"] is True
    assert eng["zero_cross_agent_proposals_when_disabled"] is True
    assert eng["zero_cross_agent_reuses_when_disabled"] is True
    assert eng["no_terminate_in_pool"] is True
    assert eng["no_planner_llm_calls"] is True

    emp = report["empirical_observations"]
    cond_no = emp["conditions"]["without_ctap"]
    cond_yes = emp["conditions"]["with_ctap"]
    assert cond_no["n_cells"] == 1
    assert cond_yes["n_cells"] == 1
    assert cond_no["cross_agent_proposals"] == 0
    assert cond_no["cross_agent_authorized_reuses"] == 0
    assert cond_yes["cross_agent_proposals"] > 0

    ablation_dir = tmp_path / "ablation_runs" / f"{cfg.experiment_id}_ctap_ablation"
    assert (ablation_dir / "ablation_report.json").is_file()
    md_text = (ablation_dir / "ablation_report.md").read_text(encoding="utf-8")
    assert "## 1. Engineering Correctness & Invariant Verification" in md_text
    assert "## 2. Empirical Observations (Paired Conditions)" in md_text
    assert "NON-EXPERIMENTAL" in md_text

    # Tampering check: injecting a cross_agent proposal into a ctap_enabled=False
    # run_result.json must fail verify_artifacts() closed.
    no_ctap_dir = ablation_dir / "without_ctap"
    cell_json = no_ctap_dir / "pktdec" / "armD_rep0" / "run_result.json"
    tampered = json.loads(cell_json.read_text(encoding="utf-8"))
    assert tampered["ctap_enabled"] is False
    assert len(tampered["agent_proposals"]) >= 1
    tampered_copy = copy.deepcopy(tampered)
    tampered_copy["agent_proposals"][0]["source"] = "cross_agent"
    cell_json.write_text(json.dumps(tampered_copy), encoding="utf-8")

    cfg_no = copy.deepcopy(cfg)
    cfg_no.experiment_id = "without_ctap"
    cfg_no.arms = ["D"]
    v_tampered = verify_artifacts(cfg_no, no_ctap_dir)
    assert v_tampered["ok"] is False
    assert any(
        REPRO_ERROR in err and "ctap_enabled=False" in err
        for err in v_tampered["errors"]
    )

    # CLI subcommand verification
    cli_root = tmp_path / "cli_ablation"
    rc = cli_main(
        [
            "ablate-ctap",
            "--backend",
            "mock",
            "--targets",
            "pktdec",
            "--runs-root",
            str(cli_root),
        ]
    )
    assert rc == 0
    assert (
        cli_root / "ablation_smoke_ctap_ablation" / "ablation_report.json"
    ).is_file()


# ===========================================================================
# 5. Documentation & Frozen Baseline Parity Check
# ===========================================================================


def test_docs_and_frozen_baseline_parity():
    pilot_cfg = load_config(REPO_ROOT / "config" / "pilot.json")
    assert pilot_cfg.arms == ["A", "B", "C"]

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    arch = (REPO_ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    workflow = (REPO_ROOT / "docs" / "AGENT_WORKFLOW.md").read_text(encoding="utf-8")
    design = (REPO_ROOT / "docs" / "EXPERIMENT_DESIGN.md").read_text(encoding="utf-8")

    for doc_name, text in (
        ("README.md", readme),
        ("docs/ARCHITECTURE.md", arch),
        ("docs/AGENT_WORKFLOW.md", workflow),
    ):
        assert "action_pool.py" in text, f"{doc_name} missing action_pool.py"
        assert "agent_runtime.py" in text, f"{doc_name} missing agent_runtime.py"
        assert "ablate-ctap" in text, f"{doc_name} missing ablate-ctap"
        assert "exploratory" in text.lower(), f"{doc_name} must mark Arm D/CTAP exploratory"

    assert "Exploratory Multi-Agent & CTAP Extensions" in design
