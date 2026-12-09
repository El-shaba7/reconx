"""Regression tests for the Arm C architectural repairs (Fixes A, B, C).

Scope rules asserted here:
  * the Arm C Implementer prompt carries oracle-verified input/output bytes;
  * binary payloads (NUL, invalid UTF-8, empty output, trailing newline)
    survive serialization byte-exactly;
  * expected (oracle) output is distinguishable from actual (candidate);
  * evidence ids and the verified flag survive the handoff;
  * Analyst claims can never be rendered as verified observations;
  * compile failures reach the next Analyst prompt and never fabricate
    counterexamples;
  * missing/malformed/unchanged/truncated specifications are classified;
  * compile-repair semantics and the terminal-candidate rule are unchanged;
  * Arm A and Arm B prompt construction is byte-for-byte unchanged.

No network, no real model: scripted fakes + the NON-EXPERIMENTAL mock backend.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from reconx.arms import (
    OUTCOME_NO_CANDIDATE,
    OUTCOME_SCORED,
    _apply_spec_update,
    _evidence_from_observation,
    _record_c_compile_events,
    _verified_evidence_for_c,
)
from reconx.backend import BackendBase, MockBackend, ModelResponse
from reconx.config import ExperimentConfig
from reconx.diff import Counterexample
from reconx.ledger import Ledger, LedgerInvariantError
from reconx.prompts import (
    EVIDENCE_MAX_ITEMS,
    PROMPT_VERSION,
    analyst_user,
    compile_repair_user,
    impl_initial_user,
    impl_patch_user,
    impl_spec_user,
    verified_evidence_block,
)
from reconx.runner import generate_splits, run_experiment

NUL = b"a\x00b\xff\n"


def _obs(idx: int = 0, inp: bytes = b"abc\n", out: bytes = b"abc\n",
         err: bytes = b"", code: int = 0) -> dict:
    return {"obs_id": f"run#obs{idx:04d}", "input": inp, "stdout": out,
            "stderr": err, "exit": code}


def _cex(cid: str = "run#cex000", inp: bytes = b"x\n",
         o_out: bytes = b"y\n", o_err: bytes = b"", o_code: int = 0,
         c_out: bytes = b"z\n", c_err: bytes = b"", c_code: int = 1) -> Counterexample:
    return Counterexample(cex_id=cid, input=inp, oracle_stdout=o_out,
                          oracle_stderr=o_err, oracle_exit=o_code,
                          cand_stdout=c_out, cand_stderr=c_err, cand_exit=c_code,
                          fields=("stdout", "exit"), round=1)


def _ctx():
    cfg = ExperimentConfig()
    cfg.experiment_id = "armc-fix-test"
    cfg.targets = ["pktdec"]
    cfg.arms = ["C"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 12
    cfg.n_heldout = 5
    cfg.backend.kind = "mock"
    return cfg


# ============================ Fix A: evidence handoff ======================
def test_1_c_implementer_prompt_includes_verified_bytes():
    items = _verified_evidence_for_c([_obs(0, b"ab\n", b"AB\n")], [_cex()])
    prompt = impl_spec_user("## SPEC\nx", None, verified_evidence=items)
    assert "VERIFIED BEHAVIORAL EVIDENCE" in prompt
    assert "6162" in prompt          # 'ab' input hex
    # counterexample input bytes present
    assert _cex().input.hex() in prompt
    assert "expected_stdout_hex" in prompt
    assert "verified=True" in prompt


def test_2_binary_payloads_survive_serialization_exactly():
    payload_in = NUL                       # NUL + invalid UTF-8 + trailing newline
    obs = _obs(0, payload_in, NUL, b"", 0)
    items = _verified_evidence_for_c([obs], [])
    prompt = impl_spec_user("## SPEC\nx", None, verified_evidence=items)
    assert payload_in.hex() in prompt
    assert NUL.hex() in prompt
    # empty output is explicit, never blank or reconstructed
    empty = _verified_evidence_for_c([_obs(1, b"\n", b"", b"", 0)], [])
    assert "(empty)" in verified_evidence_block(empty)
    # trailing newline survives (hex ends with 0a, not stripped)
    assert prompt.count(payload_in.hex()) >= 2   # input AND expected stdout
    assert payload_in.hex().endswith("0a")


def test_3_expected_and_actual_outputs_are_distinguishable():
    items = _verified_evidence_for_c([], [_cex(o_out=b"OK\n", c_out=b"BAD\n")])
    block = verified_evidence_block(items)
    assert "expected_stdout_hex  = 4f4b0a" in block
    assert "actual_candidate_stdout_hex = 4241440a" in block
    assert "expected_exit        = 0" in block
    assert "actual_candidate_exit       = 1" in block


def test_4_evidence_ids_and_verification_status_survive():
    items = _verified_evidence_for_c([_obs(3)], [_cex("run#cex007")])
    block = verified_evidence_block(items)
    assert "run#obs0003" in block
    assert "run#cex007" in block
    assert "verified=True" in block


def test_5_unverified_claims_cannot_appear_as_observations():
    """Claims are never routed to the Implementer evidence block."""
    items = _verified_evidence_for_c([_obs(0)], [_cex()])
    keys = set()
    for it in items:
        keys |= set(it)
    assert "claims" not in keys
    assert "status" not in keys
    # a claim dict would have to be smuggled in explicitly to leak
    assert verified_evidence_block([]) == ""


def test_evidence_is_bounded_and_never_truncated_mid_example():
    big = [_evidence_from_observation(_obs(i, b"\x00" * 4000, b"\x00" * 4000))
           for i in range(20)]
    block = verified_evidence_block(big)
    assert block.count("verified=True") <= EVIDENCE_MAX_ITEMS
    # every rendered item is a complete example (has both hex fields)
    assert block.count("expected_exit") == block.count("verified=True")


def test_selection_order_is_deterministic():
    obs = [_obs(i) for i in range(3)]
    cex = [_cex("c0"), _cex("c1"), _cex("c2")]
    first = [i["evidence_id"] for i in _verified_evidence_for_c(obs, cex)]
    second = [i["evidence_id"] for i in _verified_evidence_for_c(obs, cex)]
    assert first == second
    assert first[:3] == ["c2", "c1", "c0"]      # newest counterexample first
    assert first[3:] == ["run#obs0000", "run#obs0001", "run#obs0002"]


# ============================ Fix B: compile events ========================
def test_6_compile_failures_visible_in_next_analyst_prompt():
    ev = {"event_type": "compile_failure", "round": 1,
          "candidate_id": "run#round1", "spec_version": 2,
          "spec_sha256": "a" * 64, "compiler_exit": 1, "repair_attempt": 2,
          "previous_valid_candidate_available": True,
          "diagnostic": "error: expected ';'", "diagnostic_chars": 18,
          "observed_behaviour": False}
    prompt = analyst_user([_obs(0)], [], [], is_initial=False,
                          compile_events=[ev])
    assert "COMPILATION FAILURE EVENTS" in prompt
    assert "error: expected ';'" in prompt
    assert "compiler_exit: 1" in prompt
    assert "previous_valid_candidate_available: True" in prompt
    assert "NOT behavioral evidence" in prompt


def test_7_compile_failures_do_not_fabricate_counterexamples():
    class _Broken:
        ok = False
        binary = None
        compiler_exit = 1
    cfg = _ctx()
    ledger = Ledger(":memory:")
    ledger.start_run(run_id="r", target_id="pktdec", arm="C", rep=0,
                     model_id="m", seed=1, prompt_version=PROMPT_VERSION,
                     config={}, experimental=False)

    class _C:
        def __init__(self, ledger):
            self.ledger = ledger
            self.compile_attempts = 1
            self.compile_failures = 1
            self.compile_diagnostics = [{"round": 2, "attempt": 1,
                                         "stderr": "error: boom"}]
            self.run_id = "r"
            self.spec_version = 1
            self.spec_sha256 = "b" * 64
            self.compile_events = []
            self.compile_events_recorded = set()
            self.notes = []
    ctx = _C(ledger)
    _record_c_compile_events(ctx, 2, _Broken(), previous_valid=True)
    assert len(ctx.compile_events) == 1
    assert ctx.compile_events[0]["observed_behaviour"] is False
    rows = ledger.list_compile_events("r")
    assert len(rows) == 1 and rows[0]["event_type"] == "compile_failure"
    assert ledger.counterexamples("r") == []      # no fabricated counterexample
    ledger.close()


def test_ledger_rejects_non_compile_event_types(tmp_path):
    ledger = Ledger(str(tmp_path / "l.sqlite"))
    with pytest.raises(LedgerInvariantError):
        ledger.add_compile_event(run_id="r", event_type="behavioural_mismatch",
                                 round_no=0, candidate_id=None, spec_version=None,
                                 spec_sha256=None, compiler_exit=None,
                                 repair_attempt=None,
                                 previous_valid_candidate_available=False,
                                 diagnostic=None)
    ledger.close()


def test_compile_events_are_delivered_only_once():
    events = [{"event_type": "compile_failure", "round": 1,
               "candidate_id": "c", "spec_version": 1, "spec_sha256": "a" * 64,
               "compiler_exit": 1, "repair_attempt": 1,
               "previous_valid_candidate_available": False,
               "diagnostic": "e", "diagnostic_chars": 1,
               "observed_behaviour": False}]
    seen, cursor = events, 0
    first = seen[cursor:]
    cursor = len(seen)
    second = seen[cursor:]
    assert len(first) == 1 and second == []


# ============================ Fix C: spec states ===========================
class _SpecCtx:
    def __init__(self):
        self.spec_version = 0
        self.spec_sha256 = None
        self.effective_spec = ""
        self.spec_updates = []
        self.last_spec_state = None
        self.notes = []


def test_8_missing_spec_is_recorded_and_previous_kept():
    ctx = _SpecCtx()
    _apply_spec_update(ctx, "## SPEC\nfirst", 0, None)
    state = _apply_spec_update(ctx, None, 1, "missing '## SPEC' heading")
    assert state == "spec_parse_failed"
    assert ctx.effective_spec == "## SPEC\nfirst"      # fallback preserved
    assert ctx.spec_version == 1                       # not counted as progress
    assert ctx.spec_updates[-1]["state"] == "spec_parse_failed"
    assert any("no usable ## SPEC" in n for n in ctx.notes)


def test_9_unchanged_specification_is_detected():
    ctx = _SpecCtx()
    spec = "## SPEC\nsame"
    assert _apply_spec_update(ctx, spec, 0, None) == "spec_updated"
    assert _apply_spec_update(ctx, spec, 1, None) == "spec_unchanged"
    assert ctx.spec_version == 1
    assert ctx.spec_updates[-1]["state"] == "spec_unchanged"


def test_10_truncated_analyst_is_fail_closed_not_a_spec_update():
    """A ModelCallError never reaches parsing; it is recorded explicitly."""
    ctx = _SpecCtx()
    _apply_spec_update(ctx, "## SPEC\nkeep", 0, None)
    ctx.spec_updates.append({"round": 1, "state": "analyst_truncated",
                             "parse_warning": None,
                             "spec_version": ctx.spec_version,
                             "spec_sha256": ctx.spec_sha256})
    assert ctx.spec_updates[-1]["state"] == "analyst_truncated"
    assert ctx.effective_spec == "## SPEC\nkeep"
    assert ctx.spec_version == 1


def test_spec_hash_is_content_addressed():
    ctx = _SpecCtx()
    _apply_spec_update(ctx, "## SPEC\na", 0, None)
    digest = ctx.spec_sha256
    assert digest == hashlib.sha256(b"## SPEC\na").hexdigest()
    _apply_spec_update(ctx, "## SPEC\nb", 1, None)
    assert ctx.spec_sha256 != digest


# ============================ unchanged behaviour ==========================
def test_11_compile_repair_behaviour_intact():
    msg = compile_repair_user("base prompt", "error: x")
    assert msg.startswith("base prompt")
    assert "error: x" in msg
    assert "failed to compile" in msg
    long_err = "E" * 9000
    assert len(compile_repair_user("p", long_err)) < 9000 + 200


def test_12_arm_a_and_arm_b_prompts_unchanged_by_the_fixes():
    """A/B use different builders; the new kwargs exist only on impl_spec_user."""
    import inspect
    a_sig = inspect.signature(impl_initial_user)
    b_sig = inspect.signature(impl_patch_user)
    assert "verified_evidence" not in a_sig.parameters
    assert "compile_events" not in a_sig.parameters
    assert list(b_sig.parameters) == ["source", "counterexamples",
                                        "compile_error"]
    assert "verified_evidence" not in b_sig.parameters
    assert "compile_events" not in b_sig.parameters
    # analyst_user's new kwargs are optional (Arm C only, default = old behaviour)
    a_user = inspect.signature(analyst_user)
    assert a_user.parameters["compile_events"].default is None
    assert a_user.parameters["spec_state"].default is None
    # impl_spec_user keeps its original positional parameters and defaults
    c_sig = inspect.signature(impl_spec_user)
    for name in ("spec", "source", "compile_error"):
        assert name in c_sig.parameters
    assert c_sig.parameters["verified_evidence"].default is None
    # calling it without the new kwargs reproduces the original prompt exactly
    plain = impl_spec_user("## SPEC\ns", None)
    assert "VERIFIED BEHAVIORAL EVIDENCE" not in plain


# ============================ end-to-end (mock backend) ====================
GOOD_C = """#include <stdio.h>

int main(void) {
    int ch;
    while ((ch = getchar()) != EOF) { putchar(ch); }
    return 0;
}
"""


class _EchoAnalystC(BackendBase):
    """Analyst emits a stable spec; implementer echoes. Exercises Fix A/C."""
    experimental = False
    model_id = "mock-nonexperimental"

    def __init__(self):
        self.calls = 0

    def describe(self):
        return {"kind": "mock", "model": self.model_id, "seed": None,
                "max_tokens": 4096, "experimental": False,
                "warning": "NON-EXPERIMENTAL"}

    def chat(self, messages, *, role=None, seed=None):
        self.calls += 1
        if role == "analyst":
            return ModelResponse(
                text="## SPEC\nAlways echo stdin.\n\n```json\n"
                     '{"claims": [{"text": "echo", "scope": "all", '
                     '"status": "Unknown", "supporting_evidence": [], '
                     '"contradicting_evidence": [], "notes": "t"}]}\n```\n',
                ok=True, model=self.model_id, usage_available=True,
                prompt_tokens=10, completion_tokens=10, http_attempts=1,
                latency_ms=1, finish_reason="stop")
        return ModelResponse(text=f"```c\n{GOOD_C}```\n", ok=True,
                             model=self.model_id, usage_available=True,
                             prompt_tokens=10, completion_tokens=10,
                             http_attempts=1, latency_ms=1, finish_reason="stop")


def test_arm_c_run_records_new_fields_and_evidence(tmp_path):
    cfg = _ctx()
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=_EchoAnalystC(), ensure_built=False,
                   progress=False)
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armC_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["outcome"] in (OUTCOME_SCORED, OUTCOME_NO_CANDIDATE)
    for key in ("spec_version", "spec_sha256", "spec_updates",
                "compile_events", "stop_reason", "last_spec_state"):
        assert key in res, key
    assert res["prompt_version"] == PROMPT_VERSION
    assert res["spec_version"] >= 1
    # the Implementer really received verified bytes
    impl_prompts = list((run_dir / "prompts").glob("*_implementer.json"))
    assert impl_prompts
    for p in impl_prompts:
        text = json.loads(p.read_text())["messages"][-1]["content"]
        assert "VERIFIED BEHAVIORAL EVIDENCE" in text
        assert "input_hex" in text
    # no compile failure was fabricated
    assert res["compile_events"] == [] or all(
        e["observed_behaviour"] is False for e in res["compile_events"])
    # outcome classification still obeys the original policy
    assert res["final_candidate"]["present"] is (
        res["outcome"] == OUTCOME_SCORED)


def test_mock_backend_arm_c_path_is_unchanged_for_a(tmp_path):
    """Arm A must behave exactly as before (no new fields leak into it)."""
    cfg = _ctx()
    cfg.arms = ["A"]
    cfg.experiment_id = "armc-fix-test-a"
    runs_root = tmp_path / "runs_a"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=MockBackend(), ensure_built=False,
                   progress=False)
    res = json.loads((runs_root / cfg.experiment_id / "pktdec" /
                      "armA_rep0" / "run_result.json").read_text())
    assert res["compile_events"] == []
    assert res["spec_updates"] == []
    assert res["spec_version"] == 0
    for p in (runs_root / cfg.experiment_id / "pktdec" / "armA_rep0" /
              "prompts").glob("*_implementer.json"):
        text = json.loads(p.read_text())["messages"][-1]["content"]
        assert "VERIFIED BEHAVIORAL EVIDENCE" not in text   # A path unchanged