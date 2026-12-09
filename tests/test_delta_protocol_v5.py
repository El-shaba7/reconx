"""Structural delta-enforcement tests (prompt v5, schema recon-delta-v1).

The endpoint was probed and SILENTLY IGNORES response_format/json_schema, so
enforcement is strict client-side. These tests pin that contract:

* valid add/modify/retire/no_change deltas apply;
* prose, markdown fences, malformed JSON, full rewrites, unknown ops,
  missing/extra fields, duplicate or missing anchors and unknown evidence ids
  are all classified INVALID and never applied;
* application is atomic (one bad op applies nothing);
* the previous valid specification survives every invalid path;
* compile events never fabricate behavioural counterexamples;
* raw response, failure state and spec hashes are persisted;
* prompt budget and deterministic omission still hold;
* Arm A / Arm B behaviour and the evaluator/scoring invariants are unchanged.
"""

from __future__ import annotations

import json

import pytest

from reconx.arms import (
    DELTA_STATES,
    _apply_delta_response,
    _claims_from_strict_json,
    _parse_delta_strict,
    _validate_delta,
)
from reconx.backend import MockBackend
from reconx.config import ExperimentConfig
from reconx.prompts import (
    DELTA_CONTRACT,
    DELTA_OPS,
    DELTA_SCHEMA_VERSION,
    PROMPT_VERSION,
    analyst_user,
)

SPEC = "## SPEC\nRequirement A: echo every byte.\nRequirement B: exit 0.\n"
EVID = {"r#cex000", "r#obs0000"}


class _Ctx:
    def __init__(self):
        self.spec_version = 1
        self.spec_sha256 = "b" * 64
        self.effective_spec = SPEC
        self.spec_updates = []
        self.spec_deltas = []
        self.notes = []
        self.last_spec_state = None


def _apply(ctx, payload, finish="stop", ids=EVID):
    return _apply_delta_response(ctx, payload, 1, ids, finish)


def _obj(**kw):
    base = {"schema_version": DELTA_SCHEMA_VERSION, "spec_delta": [],
            "no_change": False, "justification": "per r#cex000",
            "evidence_ids": ["r#cex000"]}
    base.update(kw)
    return json.dumps(base)


# ---------------------------------------------------------------- valid deltas
def test_valid_add_modify_retire():
    ctx = _Ctx()
    payload = _obj(spec_delta=[
        {"op": "modify", "match": "Requirement A: echo every byte.",
         "replacement": "Requirement A: echo every byte, NULs included."},
        {"op": "retire", "match": "Requirement B: exit 0.",
         "reason": "superseded by C"},
        {"op": "add", "text": "Requirement C: exit 1 on bad input."}])
    assert _apply(ctx, payload) == "valid_delta_applied"
    assert "NULs included" in ctx.effective_spec
    assert "Requirement B" not in ctx.effective_spec
    assert "Requirement C" in ctx.effective_spec
    assert ctx.spec_version == 2
    assert ctx.spec_deltas[-1]["raw_response"] == payload      # raw persisted
    assert ctx.spec_deltas[-1]["resulting_sha256"] == ctx.spec_sha256


def test_valid_no_change():
    ctx = _Ctx()
    payload = _obj(spec_delta=[], no_change=True,
                   justification="no new evidence warrants a change")
    assert _apply(ctx, payload) == "valid_no_change"
    assert ctx.effective_spec == SPEC and ctx.spec_version == 1
    assert ctx.spec_deltas[-1]["applied"] is False


# ------------------------------------------------- invalid-output classification
@pytest.mark.parametrize("payload,state,fragment", [
    ("", "invalid_json", "empty response"),
    ("Here is my updated specification:\n## SPEC\n...", "invalid_json",
     "does not start with a JSON object"),
    ('```json\n{"schema_version": "recon-delta-v1"}\n```',
     "schema_validation_failed", "top-level keys invalid"),
    ('```json\n{"schema_version": "recon-delta-v2"}', "invalid_json",
     "unclosed markdown fence"),
    ('{"spec_delta": [', "invalid_json", "malformed JSON"),
    ('{"a": 1}', "schema_validation_failed", "top-level keys invalid"),
    (_obj(evidence_ids=["r#cex999"]), "evidence_validation_failed",
     "unknown evidence id"),
    (_obj(extra_field=1), "schema_validation_failed",
     "top-level keys invalid"),
    (_obj(spec_delta=[{"op": "rename", "text": "x"}]),
     "schema_validation_failed", "unknown operation"),
    (_obj(spec_delta=[{"op": "add"}]), "schema_validation_failed",
     "exactly op,text"),
    (_obj(spec_delta=[{"op": "add", "text": "x", "why": "y"}]),
     "schema_validation_failed", "exactly op,text"),
    (_obj(spec_delta=[{"op": "modify", "match": "absent", "replacement": "z"}]),
     "anchor_validation_failed", "occurs 0x"),
    (_obj(spec_delta=[{"op": "modify", "match": "Requirement", "replacement": "z"}]),
     "anchor_validation_failed", "occurs 2x"),
    (_obj(spec_delta=[{"op": "retire", "match": "Requirement A: echo every byte."}]),
     "schema_validation_failed", "exactly ['match', 'op', 'reason']"),
    (_obj(spec_delta=[{"op": "add", "text": "x"}], no_change=True),
     "schema_validation_failed", "ambiguous payload"),
    (_obj(spec_delta=[]), "schema_validation_failed",
     "empty spec_delta without no_change"),
    (_obj(schema_version="recon-delta-v0"), "schema_validation_failed",
     "schema_version"),
    (_obj(spec_delta="nope"), "schema_validation_failed", "not a list"),
])
def test_invalid_outputs_are_classified_and_never_applied(payload, state, fragment):
    ctx = _Ctx()
    assert _apply(ctx, payload) == state
    assert fragment in str(ctx.spec_updates[-1].get("error") or ""), \
        ctx.spec_updates[-1]
    assert ctx.effective_spec == SPEC            # prior valid spec preserved
    assert ctx.spec_version == 1
    assert ctx.spec_deltas == []                # nothing recorded as applied


def test_empty_citations_admitted_only_for_pure_no_change():
    """v6 rule: an empty citation list cannot mutate the spec, so it is safe.

    It is admitted for a pure no-change reply and REJECTED as soon as any
    operation is present, which is where validation actually protects content.
    """
    ctx = _Ctx()
    payload = _obj(spec_delta=[], no_change=True, evidence_ids=[],
                   justification="no citable evidence this round")
    assert _apply(ctx, payload) == "valid_no_change"
    assert ctx.effective_spec == SPEC and ctx.spec_version == 1
    ctx2 = _Ctx()
    with_ops = _obj(spec_delta=[{"op": "add", "text": "new"}], evidence_ids=[])
    assert _apply(ctx2, with_ops) == "evidence_validation_failed"
    assert ctx2.effective_spec == SPEC


def test_output_truncation_is_its_own_state():
    ctx = _Ctx()
    assert _apply(ctx, '{"schema_version": "recon-del', finish="length") == \
        "output_truncated"
    assert ctx.effective_spec == SPEC
    assert ctx.spec_updates[-1]["raw_response"].startswith('{"schema_version"')


def test_atomicity_one_bad_op_applies_nothing():
    ctx = _Ctx()
    payload = _obj(spec_delta=[
        {"op": "add", "text": "GOOD requirement."},          # valid
        {"op": "modify", "match": "nowhere", "replacement": "x"}])  # invalid
    assert _apply(ctx, payload) == "anchor_validation_failed"
    assert "GOOD requirement" not in ctx.effective_spec        # atomic
    assert ctx.spec_version == 1


def test_failed_delta_does_not_mutate_claims_or_spec():
    ctx = _Ctx()
    before = (ctx.effective_spec, ctx.spec_version, len(ctx.spec_deltas))
    _apply(ctx, "prose, not json")
    assert (ctx.effective_spec, ctx.spec_version, len(ctx.spec_deltas)) == before
    assert _claims_from_strict_json("prose, not json") == []


# --------------------------------------------------------------- state coverage
def test_all_required_states_are_declared():
    for s in ("valid_delta_applied", "valid_no_change", "invalid_json",
              "schema_validation_failed", "anchor_validation_failed",
              "evidence_validation_failed", "output_truncated",
              "prompt_budget_exceeded", "analyst_call_failed"):
        assert s in DELTA_STATES, s


def test_prompt_contract_is_strict_raw_json():
    p = analyst_user([], [], [], is_initial=False, current_spec=SPEC,
                     spec_version=1, spec_sha256="b" * 64)
    assert DELTA_CONTRACT.strip() in p
    assert DELTA_SCHEMA_VERSION in p
    for op in DELTA_OPS:
        assert f'"op": "{op}"' in p
    assert "Do NOT write prose" in p


def test_round0_contract_is_unchanged():
    p = analyst_user([{"obs_id": "r#obs0000", "input": b"a", "stdout": b"a",
                       "stderr": b"", "exit": 0}], [], [], is_initial=True)
    assert "## SPEC" in p
    assert DELTA_CONTRACT.strip() not in p      # round 0 keeps full-spec contract


def test_parse_and_validate_helpers_are_pure():
    parsed, err = _parse_delta_strict('{"a":1}')
    assert parsed == {"a": 1} and err is None
    ops, nc, _just, state, err = _validate_delta(
        {"schema_version": DELTA_SCHEMA_VERSION, "spec_delta": [
            {"op": "add", "text": "t"}], "no_change": False,
         "justification": "j", "evidence_ids": ["r#cex000"]},
        SPEC, EVID)
    assert state == "" and err is None and ops and nc is False


# ------------------------------------------- compile events are not behaviour
def test_compile_events_never_fabricate_counterexamples(tmp_path):
    from reconx.ledger import Ledger
    ledger = Ledger(str(tmp_path / "l.sqlite"))
    ledger.start_run(run_id="r", target_id="pktdec", arm="C", rep=0,
                     model_id="m", seed=1, prompt_version=PROMPT_VERSION,
                     config={}, experimental=True)
    ledger.add_compile_event(run_id="r", event_type="compile_failure", round_no=0,
                             candidate_id="c", spec_version=1, spec_sha256="x",
                             compiler_exit=1, repair_attempt=1,
                             previous_valid_candidate_available=False,
                             diagnostic="error: boom")
    assert len(ledger.list_compile_events("r")) == 1
    assert ledger.counterexamples("r") == []       # none fabricated
    ledger.close()


# ------------------------------------------------- Arm A / Arm B unchanged
def test_arm_a_and_b_unchanged(tmp_path):
    from reconx.runner import generate_splits, run_experiment
    for arm in ("A", "B"):
        cfg = ExperimentConfig()
        cfg.experiment_id = f"v5-unchanged-{arm}"
        cfg.targets = ["pktdec"]
        cfg.arms = [arm]
        cfg.repetitions = 1
        cfg.n_initial = 4
        cfg.n_refinement = 8
        cfg.n_heldout = 5
        cfg.backend.kind = "mock"
        root = tmp_path / f"runs_{arm}"
        generate_splits(cfg, root / cfg.experiment_id / "splits")
        run_experiment(cfg, root, backend=MockBackend(), ensure_built=False,
                       progress=False)
        run_dir = root / cfg.experiment_id / "pktdec" / f"arm{arm}_rep0"
        res = json.loads((run_dir / "run_result.json").read_text())
        assert res["spec_deltas"] == []
        assert res["compile_events"] == []
        assert res["prompt_budget_checks"] == []
        for p in (run_dir / "prompts").glob("*_implementer.json"):
            txt = json.loads(p.read_text())["messages"][-1]["content"]
            assert "VERIFIED BEHAVIORAL EVIDENCE" not in txt


def test_scoring_and_evaluator_invariants_unchanged():
    """The evaluator's failure scoring must be untouched by this patch."""
    import inspect

    from reconx import evaluate, verify
    ev_src = inspect.getsource(evaluate.evaluate_run)
    assert '"agreement": 0.0' in ev_src
    assert 'outcome = "NO_CANDIDATE"' in ev_src
    assert 'scoring = "predefined_zero_no_candidate"' in ev_src
    assert 'FAILURE_CATEGORIES' in inspect.getsource(verify)
    assert "prompt_budget" in inspect.getsource(verify)