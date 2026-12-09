"""Regression tests: bounded Analyst evidence, spec deltas, prompt-budget guard.

Covers Fix A (bounded + omission-accounted Analyst evidence), Fix B (structured
verbatim-anchored specification deltas) and Fix C (pre-call prompt budget), plus
regression guards proving the previous Arm C repairs still hold.

No network, no real model: scripted fakes and the NON-EXPERIMENTAL mock backend.
"""

from __future__ import annotations

import json

import pytest

from reconx.arms import (ANALYST_PROMPT_TOKEN_UPPER_BOUND, PROMPT_BUDGET_ESTIMATE,
                         PromptBudgetExceeded, _apply_spec_delta,
                         _guard_analyst_prompt, _parse_spec_delta)
from reconx.backend import MockBackend
from reconx.config import ExperimentConfig
from reconx.ledger import Ledger
from reconx.prompts import (ANALYST_MAX_CLAIMS, ANALYST_MAX_COMPILE_EVENTS,
                            ANALYST_MAX_COUNTEREXAMPLES,
                            ANALYST_MAX_OBSERVATIONS, PROMPT_VERSION,
                            analyst_user, estimate_token_upper_bound,
                            impl_spec_user, select_analyst_evidence)
from reconx.runner import generate_splits, run_experiment

NUL = b"a\x00b\xff\n"


def _obs(i):
    return {"obs_id": f"r#obs{i:04d}", "input": f"in{i}".encode(),
            "stdout": NUL, "stderr": b"", "exit": 0}


def _cx(i):
    return {"cex_id": f"r#cex{i:03d}", "input": b"x\n", "oracle_stdout": b"y\n",
            "oracle_stderr": b"", "oracle_exit": 0, "cand_stdout": b"z\n",
            "cand_stderr": b"", "cand_exit": 1, "fields": ["stdout"], "obs_id": None}


def _claim(i):
    return {"claim_id": f"r#cl{i}", "status": "Unknown", "scope": "all",
            "supporting_evidence": [], "contradicting_evidence": [],
            "claim_text": f"claim {i}"}


def _ctx():
    cfg = ExperimentConfig()
    cfg.experiment_id = "delta-test"
    cfg.targets = ["pktdec"]
    cfg.arms = ["C"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 12
    cfg.n_heldout = 5
    cfg.backend.kind = "mock"
    return cfg


class _SpecCtx:
    def __init__(self, spec="## SPEC\nRequirement A: echo.\nRequirement B: exit 0.\n"):
        self.spec_version = 1
        self.spec_sha256 = None
        self.effective_spec = spec
        self.spec_updates = []
        self.spec_deltas = []
        self.last_spec_state = None
        self.notes = []
        self.omitted_evidence = []
        self.prompt_budget_checks = []
        self.compile_events = []
        self.compile_events_delivered = 0


# ======================= Fix A: bounded, accounted evidence ================
def test_selection_is_deterministic_and_prioritises_newest():
    obs = [_obs(i) for i in range(20)]
    cxs = [_cx(i) for i in range(12)]
    events = [{"candidate_id": f"c{r}", "round": r, "event_type": "compile_failure",
               "spec_version": 1, "spec_sha256": "a", "compiler_exit": 1,
               "repair_attempt": 1, "previous_valid_candidate_available": False,
               "diagnostic": "e", "diagnostic_chars": 1} for r in range(6)]
    sel1, om1 = select_analyst_evidence(obs, cxs, [_claim(i) for i in range(10)], events)
    sel2, om2 = select_analyst_evidence(obs, cxs, [_claim(i) for i in range(10)], events)
    assert sel1 == sel2 and om1 == om2                     # deterministic
    assert len(sel1["compile_events"]) == ANALYST_MAX_COMPILE_EVENTS
    assert len(sel1["counterexamples"]) == ANALYST_MAX_COUNTEREXAMPLES
    assert len(sel1["observations"]) == ANALYST_MAX_OBSERVATIONS
    assert len(sel1["claims"]) == ANALYST_MAX_CLAIMS
    # newest counterexamples kept (input order is oldest-first)
    assert sel1["counterexamples"][-1]["cex_id"] == "r#cex011"
    # newest compile events kept
    assert sel1["compile_events"][-1]["round"] == 5


def test_every_omission_is_accounted_with_id_and_reason():
    obs = [_obs(i) for i in range(20)]
    cxs = [_cx(i) for i in range(12)]
    _sel, omitted = select_analyst_evidence(obs, cxs, [], None)
    assert omitted, "omissions must be recorded"
    kinds = {o["kind"] for o in omitted}
    assert "observation" in kinds and "counterexample" in kinds
    for o in omitted:
        assert o["id"] and o["reason"]
    # nothing is invented: omitted ids are real ledger ids
    known = {o["obs_id"] for o in obs} | {c["cex_id"] for c in cxs}
    assert all(o["id"] in known for o in omitted)
    assert len(omitted) == (len(obs) - ANALYST_MAX_OBSERVATIONS) + \
        (len(cxs) - ANALYST_MAX_COUNTEREXAMPLES)


def test_ledger_keeps_everything_even_when_the_prompt_selects_a_subset(tmp_path):
    """The Evidence Ledger is intact; only serialization is bounded."""
    ledger = Ledger(str(tmp_path / "l.sqlite"))
    ledger.start_run(run_id="r", target_id="pktdec", arm="C", rep=0,
                     model_id="m", seed=1, prompt_version=PROMPT_VERSION,
                     config={}, experimental=True)
    from reconx.observe import Observation
    for i in range(6):
        ledger.add_counterexample(
            run_id="r", target_id="pktdec", round_no=0,
            input_bytes=f"in{i}".encode(),
            oracle_obs=Observation(b"y", b"", 0),
            cand_obs=Observation(b"z", b"", 1),
            fields=["stdout"], cex_id=f"r#cex{i:03d}")
    stored = ledger.counterexamples("r")
    assert len(stored) == 6                      # all retained
    sel, omitted = select_analyst_evidence(
        [_obs(0)], [c.as_prompt_dict() if hasattr(c, "as_prompt_dict") else c
                    for c in stored], [], None)
    assert len(sel["counterexamples"]) == ANALYST_MAX_COUNTEREXAMPLES
    assert len(omitted) == 3                     # 3 omitted from the PROMPT only
    assert len(ledger.counterexamples("r")) == 6  # ... ledger unchanged
    ledger.close()


def test_binary_observations_survive_the_bounded_serialization():
    obs = [_obs(0)]
    obs[0]["input"] = NUL
    sel, _ = select_analyst_evidence(obs, [], [], None)
    prompt = analyst_user(sel["observations"], [], [], is_initial=True,
                          selected=sel)
    assert NUL.hex() in prompt                    # lossless
    assert analyst_user(sel["observations"], [], [], is_initial=True,
                        selected=sel) == prompt    # deterministic


def test_evidence_ids_and_verification_survive_for_the_implementer():
    items = [{"kind": "counterexample", "evidence_id": "r#cex000", "verified": True,
              "round": 1, "input": b"x\n", "expected_stdout": b"y\n",
              "expected_stderr": b"", "expected_exit": 0,
              "actual_stdout": b"z\n", "actual_stderr": b"", "actual_exit": 1,
              "fields": ["stdout"]}]
    prompt = impl_spec_user("## SPEC\ns", None, verified_evidence=items)
    assert "r#cex000" in prompt and "verified=True" in prompt
    assert "expected_stdout_hex" in prompt and "actual_candidate_stdout_hex" in prompt


# =============================== Fix B: spec deltas =======================
def test_delta_parser_extracts_structured_ops():
    reply = '```json\n{"spec_delta": [{"op": "add", "text": "R"}], ' \
            '"no_change": false, "justification": "j"}\n```'
    ops, no_change, just, err = _parse_spec_delta(reply)
    assert err is None and no_change is False and just == "j"
    assert ops[0]["op"] == "add"


@pytest.mark.parametrize("bad,fragment", [
    ("no block here", "no ```json block"),
    ("```json\n{not json}\n```", "parse failed"),
    ('```json\n{"x": 1}\n```', "no 'spec_delta'"),
    ('```json\n{"spec_delta": {}}\n```', "not a list"),
    ('```json\n{"spec_delta": ["x"]}\n```', "non-object op"),
])
def test_malformed_delta_is_reported_not_applied(bad, fragment):
    ops, _nc, _j, err = _parse_spec_delta(bad)
    assert ops is None and fragment in err
    ctx = _SpecCtx()
    assert _apply_spec_delta(ctx, ops, None, None, 1, err) == "delta_parse_failed"
    assert "Requirement A" in ctx.effective_spec      # last valid spec preserved


def test_add_modify_retire_ops_apply_deterministically():
    ctx = _SpecCtx()
    ops = [{"op": "modify", "match": "Requirement A: echo.",
            "replacement": "Requirement A: echo every byte."},
           {"op": "retire", "match": "Requirement B: exit 0.",
            "reason": "superseded by C"},
           {"op": "add", "text": "Requirement C: exit 1 on bad input."}]
    state = _apply_spec_delta(ctx, ops, False, "because cex000", 1, None)
    assert state == "spec_updated"
    assert "echo every byte." in ctx.effective_spec
    assert "Requirement B" not in ctx.effective_spec
    assert "Requirement C: exit 1" in ctx.effective_spec
    assert ctx.spec_version == 2
    assert ctx.spec_deltas[-1]["applied"] is True
    assert ctx.spec_deltas[-1]["resulting_spec"] == ctx.effective_spec


def test_unanchored_or_ambiguous_edit_is_rejected_all_or_nothing():
    ctx = _SpecCtx()
    ops = [{"op": "modify", "match": "absent text", "replacement": "x"},
           {"op": "add", "text": "never applied"}]
    assert _apply_spec_delta(ctx, ops, False, None, 1, None) == "delta_invalid"
    assert "never applied" not in ctx.effective_spec   # atomic
    assert ctx.spec_version == 1
    # ambiguous anchor (occurs twice) is rejected too
    ctx2 = _SpecCtx(spec="## SPEC\nX\nY\nX\n")
    assert _apply_spec_delta(ctx2, [{"op": "modify", "match": "X",
                                     "replacement": "Z"}], False, None, 1,
                             None) == "delta_invalid"
    assert ctx2.effective_spec == "## SPEC\nX\nY\nX\n"


def test_no_change_delta_is_not_refinement_progress():
    ctx = _SpecCtx()
    assert _apply_spec_delta(ctx, [], True, "nothing warrants change", 2,
                             None) == "spec_unchanged"
    assert ctx.spec_version == 1                        # unchanged
    assert ctx.spec_deltas[-1]["applied"] is False
    ctx2 = _SpecCtx()
    # ops that cancel out to the identical spec are also "unchanged"
    assert _apply_spec_delta(ctx2, [{"op": "modify", "match": "Requirement A: echo.",
                                     "replacement": "Requirement A: echo."}],
                             False, None, 1, None) == "spec_unchanged"
    assert ctx2.spec_version == 1


# ============================= Fix C: prompt budget guard =================
def test_token_estimate_is_a_labelled_upper_bound_not_an_exact_count():
    s = "hello world " * 100
    est = estimate_token_upper_bound(s)
    assert est == len(s.encode("utf-8"))
    assert "upper-bound" in PROMPT_BUDGET_ESTIMATE
    assert "tokenizer" in PROMPT_BUDGET_ESTIMATE


def test_guard_keeps_prompt_within_limit_and_records_omissions():
    ctx = _SpecCtx()
    big = [{"cex_id": f"r#cex{i:03d}", "input": b"x\n" * 4000,
            "oracle_stdout": b"y\n" * 4000, "oracle_stderr": b"", "oracle_exit": 0,
            "cand_stdout": b"z\n" * 4000, "cand_stderr": b"", "cand_exit": 1,
            "fields": ["stdout"], "obs_id": None} for i in range(12)]
    obs = [_obs(i) for i in range(20)]
    prompt, omitted, shown_ids = _guard_analyst_prompt(
        ctx, 1, observations=obs, cexs=big, claims=[], events=[],
        current_spec="## SPEC\n" + ("long text. " * 500),
        spec_version=1, spec_sha256="a" * 64, spec_state=None)
    size = estimate_token_upper_bound(prompt)
    assert size <= ANALYST_PROMPT_TOKEN_UPPER_BOUND
    check = ctx.prompt_budget_checks[-1]
    assert check["final_size_upper_bound"] == size
    assert check["limit_upper_bound"] == ANALYST_PROMPT_TOKEN_UPPER_BOUND
    assert omitted and any(o["reason"] == "prompt_budget_guard" for o in omitted)
    assert ctx.omitted_evidence                    # recorded in run artifacts
    # the specification is NEVER dropped by the guard
    assert "long text." in prompt
    assert shown_ids, "guard must report which evidence ids it showed"


def test_guard_raises_rather_than_submitting_an_oversized_prompt():
    ctx = _SpecCtx()
    huge = "## SPEC\n" + ("x" * 400000)          # irreducible oversized spec
    with pytest.raises(PromptBudgetExceeded):
        _guard_analyst_prompt(
            ctx, 1, observations=[], cexs=[], claims=[], events=[],
            current_spec=huge, spec_version=1, spec_sha256="a" * 64,
            spec_state=None)
    check = ctx.prompt_budget_checks[-1]
    assert check["final_size_upper_bound"] > check["limit_upper_bound"]
    assert ctx.omitted_evidence == []             # nothing was dropped to fit


# ============== previous Arm C repairs must still hold (regression) =======
GOOD_C = "#include <stdio.h>\n\nint main(void) {\n    int ch;\n" \
         "    while ((ch = getchar()) != EOF) { putchar(ch); }\n    return 0;\n}\n"


class _DeltaAnalyst(BackendBase := __import__("reconx.backend", fromlist=["x"]).BackendBase):
    """Round 0 emits a spec; later rounds emit a verbatim-anchored delta."""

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
            if "## SPEC" in (messages[-1]["content"] or "") and "<<<SPEC_BEGIN>>>" not in messages[-1]["content"]:
                return _ok("## SPEC\nRequirement A: echo every byte.\n\n"
                           '```json\n{"claims": [{"text": "echo", "scope": "all", '
                           '"status": "Unknown", "supporting_evidence": [], '
                           '"contradicting_evidence": [], "notes": "n"}]}\n```')
            return _ok('```json\n{"spec_delta": [{"op": "modify", '
                       '"match": "Requirement A: echo every byte.", '
                       '"replacement": "Requirement A: echo every byte exactly."}], '
                       '"no_change": false, "justification": "per cex000"}\n```')
        return _ok(f"```c\n{GOOD_C}```")


def _ok(text):
    from reconx.backend import ModelResponse
    return ModelResponse(text=text, ok=True, model="mock-nonexperimental",
                         usage_available=True, prompt_tokens=10,
                         completion_tokens=10, http_attempts=1, latency_ms=1,
                         finish_reason="stop")


def test_implementer_still_receives_verified_evidence(tmp_path):
    cfg = _ctx()
    cfg.experiment_id = "delta-evidence"
    root = tmp_path / "runs"
    generate_splits(cfg, root / cfg.experiment_id / "splits")
    run_experiment(cfg, root, backend=_DeltaAnalyst(), ensure_built=False,
                   progress=False)
    run_dir = root / cfg.experiment_id / "pktdec" / "armC_rep0"
    prompts = list((run_dir / "prompts").glob("*_implementer.json"))
    assert prompts
    for p in prompts:
        text = json.loads(p.read_text())["messages"][-1]["content"]
        assert "VERIFIED BEHAVIORAL EVIDENCE" in text
        assert "input_hex" in text and "expected_stdout_hex" in text
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["prompt_version"] == PROMPT_VERSION
    for key in ("spec_deltas", "omitted_evidence", "prompt_budget_checks"):
        assert key in res


def test_analyst_prompts_are_bounded_and_budget_checked(tmp_path):
    cfg = _ctx()
    cfg.experiment_id = "delta-bounded"
    root = tmp_path / "runs2"
    generate_splits(cfg, root / cfg.experiment_id / "splits")
    run_experiment(cfg, root, backend=_DeltaAnalyst(), ensure_built=False,
                   progress=False)
    run_dir = root / cfg.experiment_id / "pktdec" / "armC_rep0"
    for p in (run_dir / "prompts").glob("*_analyst.json"):
        size = estimate_token_upper_bound(
            json.loads(p.read_text())["messages"][-1]["content"])
        assert size <= ANALYST_PROMPT_TOKEN_UPPER_BOUND, p.name
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["prompt_budget_checks"], "every Analyst call is budget-checked"
    for c in res["prompt_budget_checks"]:
        assert c["final_size_upper_bound"] <= c["limit_upper_bound"]


def test_compile_events_still_reach_the_analyst_and_fabricate_nothing(tmp_path):
    BAD_C = "#include <stdio.h>\nint main(void) { not c }\n"

    class _BadImplementer(_DeltaAnalyst):
        def __init__(self):
            super().__init__()
            self.implementer_calls = 0

        def chat(self, messages, *, role=None, seed=None):
            if role == "implementer":
                self.implementer_calls += 1
                return _ok(f"```c\n{BAD_C}```")
            return super().chat(messages, role=role, seed=seed)

    cfg = _ctx()
    cfg.experiment_id = "delta-compile-events"
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "m"
    root = tmp_path / "runs3"
    generate_splits(cfg, root / cfg.experiment_id / "splits")
    backend = _BadImplementer()
    backend.experimental = False
    run_experiment(cfg, root, backend=backend, ensure_built=False, progress=False)
    run_dir = root / cfg.experiment_id / "pktdec" / "armC_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["compile_events"], "compile failures must be recorded"
    for e in res["compile_events"]:
        assert e["observed_behaviour"] is False
    # and the events are visible in the ledger too
    import sqlite3
    db = sqlite3.connect(str(run_dir.parent.parent / "ledger.sqlite"))
    n = db.execute("SELECT COUNT(*) FROM compile_events").fetchone()[0]
    db.close()
    assert n == len(res["compile_events"]) >= 1
    # no counterexample may be fabricated from a compile failure
    for p in (run_dir / "prompts").glob("*_analyst.json"):
        text = json.loads(p.read_text())["messages"][-1]["content"]
        if "COMPILATION FAILURE EVENTS" in text:
            assert "NOT behavioral evidence" in text


def test_arm_a_and_b_unchanged(tmp_path):
    """Arm A/B must not gain evidence blocks or budget checks."""
    for arm in ("A", "B"):
        cfg = _ctx()
        cfg.experiment_id = f"unchanged-{arm}"
        cfg.arms = [arm]
        root = tmp_path / f"runs_{arm}"
        generate_splits(cfg, root / cfg.experiment_id / "splits")
        run_experiment(cfg, root, backend=MockBackend(), ensure_built=False,
                       progress=False)
        run_dir = root / cfg.experiment_id / "pktdec" / f"arm{arm}_rep0"
        res = json.loads((run_dir / "run_result.json").read_text())
        assert res["spec_deltas"] == []
        assert res["compile_events"] == []
        assert res["prompt_budget_checks"] == []      # no Analyst in A/B
        for p in (run_dir / "prompts").glob("*_implementer.json"):
            text = json.loads(p.read_text())["messages"][-1]["content"]
            assert "VERIFIED BEHAVIORAL EVIDENCE" not in text


def test_fail_closed_truncation_and_terminal_candidate_unchanged(tmp_path):
    """A truncated Analyst reply is still fail-closed, and the earlier
    candidate still becomes the terminal one."""
    from reconx.backend import ModelResponse

    class _TruncatingAnalyst(_DeltaAnalyst):
        def __init__(self):
            super().__init__()
            self.seen_spec = False

        def chat(self, messages, *, role=None, seed=None):
            if role == "analyst":
                txt = (messages[-1]["content"] or "")
                if "<<<SPEC_BEGIN>>>" not in txt:
                    self.seen_spec = True
                    return super().chat(messages, role=role, seed=seed)
                return ModelResponse(
                    text="", ok=False, model="mock-nonexperimental",
                    error="incomplete generation: finish_reason='length'",
                    usage_available=True, prompt_tokens=1,
                    completion_tokens=16383, http_attempts=1, latency_ms=1,
                    finish_reason="length", response_model="m")
            return super().chat(messages, role=role, seed=seed)

    cfg = _ctx()
    cfg.experiment_id = "delta-truncation"
    cfg.n_refinement = 12
    cfg.budgets.rounds_max = 2
    root = tmp_path / "runs4"
    generate_splits(cfg, root / cfg.experiment_id / "splits")
    backend = _TruncatingAnalyst()
    backend.experimental = False
    run_experiment(cfg, root, backend=backend, ensure_built=False, progress=False)
    run_dir = root / cfg.experiment_id / "pktdec" / "armC_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["status"] == "error"
    assert res["failure_category"] == "model_call"
    states = [u["state"] for u in res["spec_updates"]]
    assert "analyst_truncated" in states            # explicit, fail-closed
    # the earlier valid candidate survives as the terminal candidate
    assert res["outcome"] == "SCORED"
    assert res["final_candidate"]["round"] == 0
    assert res["spec_version"] >= 1