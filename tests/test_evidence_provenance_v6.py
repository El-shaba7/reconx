"""Evidence-provenance contract tests (prompt v6, delta schema recon-delta-v2).

Root causes these tests pin, each established from raw v5 artifacts:

* ``oracle_obs_id`` was serialized beside ``cex_id``, so the model cited
  ``...#cex007#oracle`` -> now demoted to a non-citable cross-reference.
* compilation-failure ``candidate_id`` values are genuine persisted objects but
  are NOT behavioral evidence -> now labelled NOT CITABLE and rejected.
* ids that exist in the full ledger but were omitted by bounded selection are
  not citable -> the allowed set is exactly the ids shown in that call.
* an empty citation list is admissible only for a pure no-change reply.
"""

from __future__ import annotations

import json

import pytest

from reconx.arms import (
    _apply_delta_response,
    _cited_ids,
    _failure_reason,
    _guard_analyst_prompt,
    _parse_delta_strict,
    _validate_delta,
)
from reconx.prompts import DELTA_SCHEMA_VERSION, PROMPT_VERSION, analyst_user

SPEC = "## SPEC\nRequirement A: echo every byte.\n"
IDS = {"binint_armC_rep0#obs0000", "binint_armC_rep0#cex000"}


class _Ctx:
    def __init__(self):
        self.spec_version = 1
        self.spec_sha256 = "c" * 64
        self.effective_spec = SPEC
        self.spec_updates = []
        self.spec_deltas = []
        self.notes = []
        self.last_spec_state = None
        self.prompt_budget_checks = []
        self.omitted_evidence = []


def _apply(ctx, payload, ids=IDS, finish="stop"):
    return _apply_delta_response(ctx, payload, 1, ids, finish)


def _obj(**kw):
    base = {"schema_version": DELTA_SCHEMA_VERSION, "spec_delta": [],
            "no_change": False, "justification": "per obs0000",
            "evidence_ids": ["binint_armC_rep0#obs0000"]}
    base.update(kw)
    return json.dumps(base)


# ------------------------------------------------- versions moved forward only
def test_versions_advanced_and_not_rewritten():
    assert PROMPT_VERSION == "recon-prompts-v6"
    assert DELTA_SCHEMA_VERSION == "recon-delta-v2"


# ------------------------------------------------------- citable-id semantics
def test_valid_canonical_id_from_current_prompt_applies():
    ctx = _Ctx()
    payload = _obj(spec_delta=[{"op": "modify",
                                "match": "Requirement A: echo every byte.",
                                "replacement": "Requirement A: echo all bytes."}])
    assert _apply(ctx, payload) == "valid_delta_applied"
    assert "all bytes" in ctx.effective_spec


def test_invented_id_rejected_atomically():
    ctx = _Ctx()
    payload = _obj(evidence_ids=["binint_armC_rep0#obs9999"])
    assert _apply(ctx, payload) == "evidence_validation_failed"
    assert ctx.effective_spec == SPEC and ctx.spec_version == 1


def test_ledger_id_omitted_from_prompt_is_not_citable():
    """A real ledger id that bounded selection left out must be rejected."""
    ctx = _Ctx()
    payload = _obj(evidence_ids=["binint_armC_rep0#obs0007"])  # real, not shown
    assert _apply(ctx, payload) == "evidence_validation_failed"
    assert ctx.spec_updates[-1]["allowed_evidence_ids"] == sorted(IDS)
    assert ctx.effective_spec == SPEC


def test_oracle_cross_reference_alias_rejected():
    ctx = _Ctx()
    payload = _obj(evidence_ids=["binint_armC_rep0#cex000#oracle"])
    assert _apply(ctx, payload) == "evidence_validation_failed"
    assert ctx.spec_updates[-1]["failure_reason"] == "citation_not_in_citable_set"


def test_compile_event_candidate_id_rejected():
    ctx = _Ctx()
    payload = _obj(evidence_ids=["binint_armC_rep0#round0"])
    assert _apply(ctx, payload) == "evidence_validation_failed"
    assert "NOT citable" in str(ctx.spec_updates[-1]["error"])
    assert ctx.spec_updates[-1]["cited_evidence_ids"] == ["binint_armC_rep0#round0"]


def test_duplicate_citations_of_valid_ids_are_accepted():
    ctx = _Ctx()
    payload = _obj(evidence_ids=["binint_armC_rep0#obs0000",
                                "binint_armC_rep0#obs0000"],
                   no_change=True, spec_delta=[])
    assert _apply(ctx, payload) == "valid_no_change"
    assert _cited_ids(json.loads(payload)) == ["binint_armC_rep0#obs0000"] * 2


def test_any_invalid_citation_rejects_whole_delta():
    ctx = _Ctx()
    payload = _obj(spec_delta=[{"op": "add", "text": "Requirement B."}],
                   evidence_ids=["binint_armC_rep0#obs0000", "nope#x"])
    assert _apply(ctx, payload) == "evidence_validation_failed"
    assert "Requirement B" not in ctx.effective_spec


def test_missing_evidence_ids_key_still_rejected():
    payload = json.dumps({"schema_version": DELTA_SCHEMA_VERSION,
                          "spec_delta": [], "no_change": True,
                          "justification": "j"})     # key absent entirely
    ctx = _Ctx()
    assert _apply(ctx, payload) == "schema_validation_failed"
    assert ctx.effective_spec == SPEC


def test_prior_spec_preserved_on_every_invalid_path():
    ctx = _Ctx()
    for bad in ("prose only", '```json\n{}\n```', "{", _obj(schema_version="x")):
        before = ctx.effective_spec
        _apply(ctx, bad)
        assert ctx.effective_spec == before
        assert ctx.spec_version == 1


def test_audit_fields_persisted_with_stable_reason():
    ctx = _Ctx()
    _apply(ctx, _obj(evidence_ids=["bogus"]))
    e = ctx.spec_updates[-1]
    assert e["allowed_evidence_ids"] == sorted(IDS)
    assert e["cited_evidence_ids"] == ["bogus"]
    assert e["failure_reason"] == "citation_not_in_citable_set"
    assert e["spec_sha256_before"] == ctx.spec_sha256
    assert e["raw_response"]
    assert _failure_reason("anchor_validation_failed") == "anchor_not_unique_verbatim"


# ------------------------------------------------- serialization consistency
def _ctx_for_guard():
    return _Ctx()


def test_prompt_declares_exact_citable_set():
    obs = [{"obs_id": "t#obs0000", "input": b"a", "stdout": b"a",
            "stderr": b"", "exit": 0}]
    ctx = _ctx_for_guard()
    prompt, _om, shown = _guard_analyst_prompt(
        ctx, 1, observations=obs, cexs=[], claims=[], events=[],
        current_spec=SPEC, spec_version=1, spec_sha256="c" * 64,
        spec_state=None)
    assert shown == {"t#obs0000"}
    assert "CITABLE EVIDENCE IDS" in prompt
    assert "- t#obs0000" in prompt
    assert ctx.prompt_budget_checks[-1]["evidence_ids_shown"] == sorted(shown)
    # the declared list must equal exactly what the validator will accept
    block = prompt.split("CITABLE EVIDENCE IDS", 1)[1].split("LEDGER -", 1)[0]
    declared = {ln[2:].strip() for ln in block.splitlines() if ln.startswith("- ")}
    assert declared == shown


def test_compile_events_are_labelled_non_citable():
    ev = [{"event_type": "compile_failure", "round": 0,
           "candidate_id": "t#round0", "spec_version": 1, "spec_sha256": "x",
           "compiler_exit": 1, "repair_attempt": 1,
           "previous_valid_candidate_available": False, "diagnostic": "err",
           "diagnostic_chars": 3}]
    p = analyst_user([], [], [], is_initial=False, current_spec=SPEC,
                     spec_version=1, spec_sha256="c" * 64,
                     selected={"compile_events": ev}, citable_ids=set())
    assert "NOT citable" in p
    assert "NOT CITABLE" in p
    assert "- (none: no behavioral evidence is available this round)" in p


def test_oracle_ref_is_demoted_from_citable_id():
    cx = {"cex_id": "t#cex000", "obs_id": "t#cex000#oracle", "fields": ["exit"],
          "input": b"x", "oracle_stdout": b"", "oracle_stderr": b"",
          "oracle_exit": 0, "cand_stdout": b"1", "cand_stderr": b"",
          "cand_exit": 0}
    p = analyst_user([], [], [], is_initial=False, current_spec=SPEC,
                     spec_version=1, spec_sha256="c" * 64,
                     selected={"counterexamples": [cx]},
                     citable_ids={"t#cex000"})
    assert "oracle_ref (cross-reference only, NOT citable): t#cex000#oracle" in p
    assert "oracle_obs_id:" not in p
    assert "- t#cex000" in p


def test_contract_forbids_non_citable_citation_sources():
    p = analyst_user([], [], [], is_initial=False, current_spec=SPEC,
                     spec_version=1, spec_sha256="c" * 64)
    assert "CITABLE EVIDENCE IDS" in p
    assert "oracle_obs_id" in p and "NOT citable" in p
    assert "recon-delta-v2" in p


# ------------------------------------------ byte-level provenance + append-only
def test_byte_exact_provenance_and_append_only_ledger(tmp_path):
    from reconx.ledger import Ledger
    from reconx.observe import Observation
    lg = Ledger(str(tmp_path / "l.sqlite"))
    lg.start_run(run_id="r", target_id="pktdec", arm="C", rep=0, model_id="m",
                 seed=1, prompt_version=PROMPT_VERSION, config={},
                 experimental=True)
    lg.add_observation(run_id="r", target_id="pktdec", obs_id="r#obs0000",
                       input_bytes=b"\x00\xff\xa5", source="oracle",
                       test_set="initial",
                       obs=Observation(b"\x00", b"", 7))
    oid = lg.add_observation(run_id="r", target_id="pktdec",
                             input_bytes=b"\x00\xff\xa5", source="oracle",
                             test_set="initial", obs=Observation(b"\x00", b"", 7))
    assert oid
    row = lg.get_observation(oid)
    assert row["input_hex"] == "00ffa5"          # byte-exact, NUL preserved
    assert row["stdout_hex"] == "00" and row["exit_code"] == 7
    assert row["stderr_hex"] == "" and row["timed_out"] == 0
    before = len(lg.observation_ids("r", ("initial", "refinement")))
    lg.add_compile_event(run_id="r", event_type="compile_failure", round_no=1,
                         candidate_id="r#round1", spec_version=2, spec_sha256="y",
                         compiler_exit=1, repair_attempt=1,
                         previous_valid_candidate_available=True,
                         diagnostic="error: boom")
    # append-only: the pre-existing observation row is untouched
    assert len(lg.observation_ids("r", ("initial", "refinement"))) == before
    assert lg.get_observation(oid)["input_hex"] == "00ffa5"
    assert lg.counterexamples("r") == []           # diagnostics never become cex
    lg.close()


def test_omission_logging_records_ids_and_reasons():
    obs = [{"obs_id": f"t#obs{i:04d}", "input": b"x" * 4000, "stdout": b"",
            "stderr": b"", "exit": 0} for i in range(12)]
    ctx = _Ctx()
    _guard_analyst_prompt(ctx, 1, observations=obs, cexs=[], claims=[],
                          events=[], current_spec=SPEC, spec_version=1,
                          spec_sha256="c" * 64, spec_state=None)
    assert ctx.omitted_evidence, "bounded selection must log omissions"
    for o in ctx.omitted_evidence:
        assert o["id"] and o["kind"] and o["reason"]
    assert ctx.prompt_budget_checks[-1]["reduction_steps"] >= 1


@pytest.mark.parametrize("bad", ["", "   ", "nope", "{", "[1,2]", '"s"'])
def test_non_object_replies_are_invalid_json(bad):
    ctx = _Ctx()
    assert _apply(ctx, bad) == "invalid_json"
    assert ctx.effective_spec == SPEC


def test_parse_helper_is_strict():
    parsed, err = _parse_delta_strict(' {"a": 1} \n')
    assert parsed == {"a": 1} and err is None
    assert _parse_delta_strict('{"a":1} {"b":2}')[1]
    assert _parse_delta_strict("```json\n{}\n```")[1]


def test_validate_helper_pure_no_mutation():
    _ops, nc, _just, state, err = _validate_delta(
        {"schema_version": DELTA_SCHEMA_VERSION, "spec_delta": [],
         "no_change": True, "justification": "j", "evidence_ids": []},
        SPEC, set())
    assert state == "" and err is None and nc is True