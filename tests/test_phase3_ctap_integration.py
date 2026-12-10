"""Phase 3 CTAP runtime integration tests.

Phase 3 integrates the completed Phase B CTAP core into Arm D runtime. These
tests are deterministic and use the mock backend only; no external API calls
and no new LLM-backed planner role are introduced.
"""

from __future__ import annotations

import json

from reconx.action_pool import (
    ActionPool,
    BudgetContext,
    EvidenceScope,
    GenerationEvent,
)
from reconx.agent_runtime import (
    DEFAULT_AGENT_IDS,
    AgentBudgetPolicy,
    AgentRegistry,
    AgentRunner,
)
from reconx.backend import MockBackend
from reconx.config import ExperimentConfig
from reconx.evaluate import evaluate_experiment
from reconx.ledger import Ledger
from reconx.planner import (
    ACTION_IMPLEMENT_CANDIDATES,
    PlannerState,
    adjudicate_planner_step,
    arbitrate_agent_proposals,
    planner_stop_decision,
)
from reconx.prompts import PLANNER_SCHEMA_VERSION
from reconx.report import build_report
from reconx.runner import generate_splits, run_experiment
from reconx.verify import frozen_token_budget, verify_artifacts


def _planner_state(**overrides) -> PlannerState:
    defaults = {
        "step": 3,
        "round_no": 1,
        "calls_remaining": 8,
        "oracle_execs_remaining": 500,
        "cand_execs_remaining": 500,
        "time_remaining_s": 300.0,
        "static_inspected": True,
        "probe_batches_run": 1,
        "unprobed_pool_remaining": 20,
        "has_spec": True,
        "spec_version": 1,
        "last_spec_state": "valid_delta_applied",
        "spec_updated_since_impl": True,
        "new_evidence_since_spec": True,
        "has_candidate": True,
        "candidate_compiles": False,
        "repair_attempts_this_round": 0,
        "repair_attempts_max": 1,
        "open_cex_count": 4,
        "disclosed_cex_count": 2,
        "refinement_pool_size": 20,
        "dominant_failure_mode": "stdout_divergence",
        "fault_count": 0,
        "citable_evidence_ids": ("r#obs0000", "r#obs0001"),
        "action_history": ("REFINE_SPEC",),
        "stagnant_rounds": 0,
        "max_rounds": 3,
    }
    defaults.update(overrides)
    return PlannerState(**defaults)


def _scope() -> EvidenceScope:
    return EvidenceScope("run-A", frozenset({"r#obs0000", "r#obs0001", "r#obs0002"}))


def _publish(pool: ActionPool, creator: str, action_type: str, definition: dict, *, step: int = 3):
    return pool.publish(
        GenerationEvent(
            creator_agent_id=creator,
            action_type=action_type,
            definition=definition,
            context={"step": step},
            generated_at_step=step,
            state_version="sv-test",
            validity_policy="run_scoped",
            evidence_ids=("r#obs0000",),
            provenance={"run_id": "run-A"},
        ),
        evidence_scope=_scope(),
    )


def test_agent_runner_generates_independent_actions_and_cross_adoptions():
    registry = AgentRegistry(DEFAULT_AGENT_IDS)
    pool = ActionPool("run-A", registry)
    runner = AgentRunner(registry)
    summary = _planner_state().prompt_summary()
    result = runner.run_step(
        pool,
        step=3,
        summary=summary,
        legal_actions=(
            "PROBE_DYNAMIC",
            "REFINE_SPEC",
            "IMPLEMENT_CANDIDATES",
            "REPAIR_COMPILE",
            "TERMINATE",
        ),
        citable_evidence_ids=("r#obs0000", "r#obs0001"),
        budget=BudgetContext(calls_remaining=8, oracle_execs_remaining=100, cand_execs_remaining=100),
        evidence_scope=_scope(),
    )

    generated_types = {inst.action_type for inst in result.new_instances}
    assert {"PROBE_DYNAMIC", "REFINE_SPEC", "IMPLEMENT_CANDIDATES", "REPAIR_COMPILE"} <= generated_types
    assert all(inst.action_type != "TERMINATE" for inst in result.new_instances)
    assert result.proposals
    assert all(p.action_ref for p in result.proposals)
    assert any(p.creator_agent_id != p.agent_id for p in result.proposals)


def test_agent_runner_pool_growth_is_bounded():
    registry = AgentRegistry(DEFAULT_AGENT_IDS)
    pool = ActionPool("run-A", registry)
    runner = AgentRunner(
        registry,
        budget_policy=AgentBudgetPolicy(max_instances_per_run=2, max_proposals_per_step=2),
    )
    result = runner.run_step(
        pool,
        step=3,
        summary=_planner_state().prompt_summary(),
        legal_actions=(
            "PROBE_DYNAMIC",
            "REFINE_SPEC",
            "IMPLEMENT_CANDIDATES",
            "REPAIR_COMPILE",
            "TERMINATE",
        ),
        citable_evidence_ids=("r#obs0000", "r#obs0001"),
        budget=BudgetContext(calls_remaining=8, oracle_execs_remaining=100, cand_execs_remaining=100),
        evidence_scope=_scope(),
    )
    assert len(result.new_instances) <= 2
    assert len(pool.instances()) <= 2
    assert len(result.proposals) <= 2


def test_neutral_arbitration_uses_declared_criteria_not_agent_identity():
    registry = AgentRegistry(DEFAULT_AGENT_IDS)
    pool = ActionPool("run-A", registry)
    low = _publish(pool, "agt-probe", "PROBE_DYNAMIC", {"probe_k": 1, "focus_evidence_ids": ["r#obs0000"], "selection_reason": "probe"})
    high = _publish(pool, "agt-analyst", "REFINE_SPEC", {"focus_evidence_ids": ["r#obs0000"]})

    from reconx.action_pool import SelectionContext

    ctx = SelectionContext(
        run_id="run-A",
        step=3,
        state_version="sv-test",
        legal_actions=("PROBE_DYNAMIC", "REFINE_SPEC"),
        state_summary={},
        budget=BudgetContext(calls_remaining=8, oracle_execs_remaining=100, cand_execs_remaining=100),
    )

    def make_proposal(creator_ref, actor, score):
        intent = pool.request_adoption(actor, creator_ref, context=ctx, rationale="test")
        return pool.make_proposal(
            intent,
            evidence_scope=_scope(),
            proposal_evidence_ids=("r#obs0001",),
            rationale="test proposal",
            criteria={"score": score, "cost": 1},
        )

    low_proposal = make_proposal(low.action_ref, "agt-probe", score=1.0)
    high_proposal = make_proposal(high.action_ref, "agt-analyst", score=99.0)
    outcome = arbitrate_agent_proposals(
        [low_proposal, high_proposal],
        ("PROBE_DYNAMIC", "REFINE_SPEC"),
    )
    assert outcome.selected.proposal_id == high_proposal.proposal_id
    assert outcome.dispositions[high_proposal.proposal_id] == "ACCEPTED"
    assert outcome.dispositions[low_proposal.proposal_id] == "VALID_NOT_SELECTED"
    assert "neutral arbitration" in outcome.rationale
    assert "agt-analyst" not in outcome.rationale


def test_planner_stop_decision_is_separate_from_ctap_proposals():
    stop = planner_stop_decision(
        _planner_state(candidate_compiles=True, open_cex_count=0, has_candidate=True)
    )
    assert stop is not None
    assert stop.valid is True
    assert "zero" in stop.reason or "verified" in stop.reason

    no_stop = planner_stop_decision(_planner_state())
    assert no_stop is None


def test_adjudicate_requires_current_run_action_ref_and_proposal_id():
    state = _planner_state()
    valid = {
        "schema_version": PLANNER_SCHEMA_VERSION,
        "action": ACTION_IMPLEMENT_CANDIDATES,
        "tournament_k": 2,
        "rationale": "test ctap proposal",
        "focus_evidence_ids": ["r#obs0000"],
        "action_ref": "act-0007-0123456789abcdef",
        "proposal_id": "prop-0123456789abcdef",
    }
    accepted = adjudicate_planner_step(
        state,
        json.dumps(valid),
        valid_action_refs={valid["action_ref"]},
        valid_proposal_ids={valid["proposal_id"]},
    )
    assert accepted.source == "agent_validated"
    assert accepted.proposal_disposition == "ACCEPTED"
    assert accepted.action_ref == valid["action_ref"]
    assert accepted.proposal_id == valid["proposal_id"]

    rejected = adjudicate_planner_step(
        state,
        json.dumps({**valid, "action_ref": "act-0007-unknown"}),
        valid_action_refs={valid["action_ref"]},
        valid_proposal_ids={valid["proposal_id"]},
    )
    assert rejected.source == "guard_override"
    assert rejected.proposal_disposition == "REJECTED_INVALID"


def test_ledger_ctap_persistence_and_execution_parity(tmp_path):
    led = Ledger(str(tmp_path / "ledger.sqlite"))
    try:
        led.start_run(
            run_id="run-A",
            target_id="pktdec",
            arm="D",
            rep=0,
            model_id="mock",
            seed=1,
            prompt_version="v1",
            config={},
            experimental=False,
        )
        pool = ActionPool("run-A", AgentRegistry(("agt-alpha", "agt-gamma")))
        inst = pool.publish(
            GenerationEvent(
                creator_agent_id="agt-gamma",
                action_type="IMPLEMENT_CANDIDATES",
                definition={"tournament_k": 2},
                context={},
                generated_at_step=3,
                state_version="sv-test",
                validity_policy="run_scoped",
                evidence_ids=("r#obs0000",),
            ),
            evidence_scope=_scope(),
        )
        led.record_action_instance(inst)
        from reconx.action_pool import SelectionContext

        ctx = SelectionContext(
            run_id="run-A",
            step=3,
            state_version="sv-test",
            legal_actions=("IMPLEMENT_CANDIDATES",),
            state_summary={},
            budget=BudgetContext(calls_remaining=8, cand_execs_remaining=100),
        )
        intent = pool.request_adoption("agt-alpha", inst.action_ref, context=ctx, rationale="adopt")
        proposal = pool.make_proposal(
            intent,
            evidence_scope=_scope(),
            proposal_evidence_ids=("r#obs0001",),
            rationale="adopt gamma tournament",
            criteria={"score": 12.0, "cost": 2},
        )
        decision_id = led.record_planner_decision(
            run_id="run-A",
            step=3,
            round_no=1,
            action="IMPLEMENT_CANDIDATES",
            source="agent_validated",
            tournament_k=2,
            probe_k=0,
            confidence=0.5,
            calls_remaining=6,
            rationale="adopt gamma tournament",
            evidence_ids=["r#obs0001"],
            state={},
            action_ref=inst.action_ref,
            proposal_id=proposal.proposal_id,
            proposal_disposition="ACCEPTED",
            authorization_adjustments=(),
        )
        led.record_agent_proposal(
            proposal,
            run_id="run-A",
            disposition="ACCEPTED",
            planner_decision_id=decision_id,
        )
        # Intent was not written as reuse until authorization exists.
        assert led.list_action_reuses("run-A") == []
        reuse = pool.record_authorization(
            proposal,
            {
                "action": "IMPLEMENT_CANDIDATES",
                "action_ref": inst.action_ref,
                "proposal_id": proposal.proposal_id,
                "decision_ref": f"plan#{decision_id}",
                "tournament_k": 2,
                "focus_evidence_ids": list(proposal.evidence_ids),
                "authorization_adjustments": [],
            },
            evidence_scope=_scope(),
        )
        led.record_authorized_reuse(reuse, run_id="run-A", planner_decision_id=decision_id)
        execution = pool.record_execution(
            reuse,
            outcome={"action": "IMPLEMENT_CANDIDATES"},
            evidence_scope=_scope(),
            execution_evidence_ids=("r#obs0002",),
        )
        led.record_execution(execution)

        assert len(led.list_action_instances("run-A")) == 1
        proposals = led.list_agent_proposals("run-A")
        assert proposals[0]["disposition"] == "ACCEPTED"
        reuses = led.list_action_reuses("run-A")
        assert reuses[0]["executed"] == 1
        assert reuses[0]["creator_agent_id"] == "agt-gamma"
        assert reuses[0]["adopter_agent_id"] == "agt-alpha"
    finally:
        led.close()


def test_arm_d_runtime_has_no_planner_llm_role(tmp_path):
    cfg = ExperimentConfig()
    cfg.experiment_id = "phase3-ctap-smoke"
    cfg.targets = ["pktdec"]
    cfg.arms = ["D"]
    cfg.repetitions = 1
    cfg.n_initial = 5
    cfg.n_refinement = 12
    cfg.n_heldout = 20
    cfg.budgets.rounds_max = 2
    cfg.budgets.model_calls_max_per_run = 8
    cfg.backend.kind = "mock"
    frozen_max_tokens = frozen_token_budget()[0]
    cfg.backend.max_tokens = frozen_max_tokens
    cfg.backend.committed_max_tokens = frozen_max_tokens

    runs_root = tmp_path / "runs"
    exp_dir = runs_root / cfg.experiment_id
    generate_splits(cfg, exp_dir / "splits")
    run_experiment(cfg, runs_root, backend=MockBackend(max_tokens=frozen_max_tokens), ensure_built=False, progress=False)
    evaluate_experiment(cfg, exp_dir)
    build_report(cfg, exp_dir)
    vres = verify_artifacts(cfg, exp_dir)
    assert vres["ok"], vres["errors"]

    led = Ledger(str(exp_dir / "ledger.sqlite"))
    try:
        roles = {
            row["role"]
            for row in led.conn.execute(
                "SELECT DISTINCT role FROM model_calls WHERE run_id=?", ("pktdec_armD_rep0",)
            )
        }
        assert "planner" not in roles
        assert led.list_action_instances("pktdec_armD_rep0")
        assert led.list_agent_proposals("pktdec_armD_rep0")
    finally:
        led.close()
