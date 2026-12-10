"""Focused deterministic tests for the CTAP core.

These tests exercise only ``reconx.action_pool``.  They use synthetic agent
ids and in-memory fixtures; no model, network, Ledger, or Planner integration
is involved.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from reconx.action_pool import (
    ACTION_TERMINATE,
    PERFORMANCE_DISABLED,
    TRANSFERABLE_ACTIONS,
    ActionPool,
    AdoptionError,
    AuthorizationError,
    BudgetContext,
    EligibilityError,
    EvidenceScope,
    ExecutionError,
    GenerationEvent,
    PlannerStopDecision,
    PlannerStopError,
    ProposalError,
    PublicationError,
    SelectionContext,
)


class FakeRegistry:
    """Deterministic stand-in for the Main Agent's AgentRegistry contract."""

    def __init__(self, *agent_ids: str):
        self.active = set(agent_ids)

    def is_active(self, agent_id: str) -> bool:
        return agent_id in self.active

    def deactivate(self, agent_id: str) -> None:
        self.active.discard(agent_id)

    def activate(self, agent_id: str) -> None:
        self.active.add(agent_id)


@pytest.fixture
def env():
    registry = FakeRegistry("agt-alpha", "agt-beta", "agt-gamma")
    scope = EvidenceScope(
        "run-A",
        frozenset({"r#obs0001", "r#obs0002", "r#obs0003"}),
    )
    return SimpleNamespace(
        registry=registry,
        scope=scope,
        pool=ActionPool("run-A", registry),
    )


def event(
    *,
    creator: str,
    action_type: str,
    definition: dict,
    step: int = 7,
    state_version: str = "v1",
    context: dict | None = None,
    validity: str = "state_exact",
    parent: str | None = None,
    evidence: tuple[str, ...] = ("r#obs0001",),
    provenance: dict | None = None,
) -> GenerationEvent:
    return GenerationEvent(
        creator_agent_id=creator,
        action_type=action_type,
        definition=definition,
        context=context or {},
        generated_at_step=step,
        state_version=state_version,
        validity_policy=validity,
        parent_action_ref=parent,
        evidence_ids=evidence,
        provenance=provenance or {},
    )


def context(
    *,
    step: int = 7,
    state_version: str = "v1",
    run_id: str = "run-A",
    legal: tuple[str, ...] | None = None,
    budget: BudgetContext | None = None,
    state_summary: dict | None = None,
    recent_actions: tuple[str, ...] = (),
    recent_refs: tuple[str, ...] = (),
    step_window: int = 2,
) -> SelectionContext:
    return SelectionContext(
        run_id=run_id,
        step=step,
        state_version=state_version,
        legal_actions=legal if legal is not None else TRANSFERABLE_ACTIONS,
        state_summary=state_summary or {},
        budget=budget or BudgetContext(calls_remaining=8, oracle_execs_remaining=20, cand_execs_remaining=20),
        recent_actions=recent_actions,
        recent_refs=recent_refs,
        step_window=step_window,
    )


def proposal_flow(env, *, action_ref: str, actor: str = "agt-alpha", evidence=("r#obs0002",)):
    intent = env.pool.request_adoption(
        actor,
        action_ref,
        context=context(),
        rationale="test adoption",
    )
    proposal = env.pool.make_proposal(
        intent,
        evidence_scope=env.scope,
        proposal_evidence_ids=evidence,
        rationale="test proposal",
    )
    return intent, proposal


# ---------------------------------------------------------------------------
# publication and reference validation
# ---------------------------------------------------------------------------


def test_valid_publication_creates_immutable_instance(env):
    instance = env.pool.publish(
        event(creator="agt-beta", action_type="IMPLEMENT_CANDIDATES", definition={"tournament_k": 2}),
        evidence_scope=env.scope,
    )
    assert instance.run_id == "run-A"
    assert instance.creator_agent_id == "agt-beta"
    assert instance.action_type == "IMPLEMENT_CANDIDATES"
    assert instance.definition["tournament_k"] == 2
    assert instance.creator_active_at_publish is True
    assert env.pool.resolve(instance.action_ref) is instance


def test_invalid_publication_is_rejected(env):
    with pytest.raises(PublicationError):
        env.pool.publish(
            event(creator="agt-alpha", action_type=ACTION_TERMINATE, definition={}),
            evidence_scope=env.scope,
        )
    with pytest.raises(PublicationError):
        env.pool.publish(
            event(creator="agt-alpha", action_type="UNKNOWN_ACTION", definition={}),
            evidence_scope=env.scope,
        )
    with pytest.raises(PublicationError):
        env.pool.publish(
            event(
                creator="agt-alpha",
                action_type="IMPLEMENT_CANDIDATES",
                definition={"tournament_k": 0},
            ),
            evidence_scope=env.scope,
        )


def test_duplicate_publication_is_idempotent(env):
    gen = event(creator="agt-alpha", action_type="REPAIR_COMPILE", definition={})
    first = env.pool.publish(gen, evidence_scope=env.scope)
    second = env.pool.publish(gen, evidence_scope=env.scope)
    assert first.action_ref == second.action_ref
    assert len(env.pool.instances()) == 1


def test_unknown_and_cross_run_references_do_not_resolve(env):
    assert env.pool.resolve("act-0007-doesnotexist") is None
    instance = env.pool.publish(
        event(creator="agt-alpha", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    assert env.pool.resolve(instance.action_ref, run_id="run-B") is None

    other_registry = FakeRegistry("agt-alpha")
    other_pool = ActionPool("run-B", other_registry)
    assert other_pool.resolve(instance.action_ref) is None


def test_instance_evidence_must_be_current_run(env):
    bad_scope = EvidenceScope("run-A", frozenset({"r#obs0001"}))
    with pytest.raises(PublicationError):
        env.pool.publish(
            event(
                creator="agt-alpha",
                action_type="REPAIR_COMPILE",
                definition={},
                evidence=("run-B#obs0001",),
            ),
            evidence_scope=bad_scope,
        )


# ---------------------------------------------------------------------------
# ownership and creator lifecycle
# ---------------------------------------------------------------------------


def test_creator_identity_is_immutable_and_adoption_does_not_transfer_it(env):
    owned = env.pool.publish(
        event(creator="agt-beta", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    intent = env.pool.request_adoption(
        "agt-alpha",
        owned.action_ref,
        context=context(),
        rationale="alpha reuses beta repair",
    )
    assert intent.source == "cross_agent"
    assert intent.creator_agent_id == "agt-beta"
    assert intent.adopter_agent_id == "agt-alpha"
    assert env.pool.resolve(owned.action_ref).creator_agent_id == "agt-beta"


def test_inactive_creator_does_not_invalidate_previously_published_action(env):
    owned = env.pool.publish(
        event(creator="agt-beta", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    env.registry.deactivate("agt-beta")
    visible = env.pool.available_to("agt-alpha", context())
    assert [i.action_ref for i in visible] == [owned.action_ref]
    intent = env.pool.request_adoption(
        "agt-alpha",
        owned.action_ref,
        context=context(),
        rationale="creator inactive but instance remains valid",
    )
    assert intent.creator_agent_id == "agt-beta"


def test_inactive_adopter_is_rejected(env):
    owned = env.pool.publish(
        event(creator="agt-beta", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    env.registry.deactivate("agt-alpha")
    assert env.pool.available_to("agt-alpha", context()) == ()
    with pytest.raises(AdoptionError):
        env.pool.request_adoption("agt-alpha", owned.action_ref, context=context())


def test_derived_action_preserves_parent_and_original_creator(env):
    parent = env.pool.publish(
        event(creator="agt-beta", action_type="IMPLEMENT_CANDIDATES", definition={"tournament_k": 2}),
        evidence_scope=env.scope,
    )
    derived = env.pool.publish_derived(
        adapter_agent_id="agt-alpha",
        parent_action_ref=parent.action_ref,
        definition={"tournament_k": 2},
        context={"spec_updated_since_impl": True},
        generated_at_step=8,
        state_version="v2",
        evidence_scope=env.scope,
        provenance={"note": "adapted k unchanged"},
    )
    assert derived.creator_agent_id == "agt-alpha"
    assert derived.parent_action_ref == parent.action_ref
    assert derived.provenance["original_creator_agent_id"] == "agt-beta"
    assert parent.creator_agent_id == "agt-beta"
    assert derived.action_ref != parent.action_ref


# ---------------------------------------------------------------------------
# freshness, legality, budgets, ranking
# ---------------------------------------------------------------------------


def test_stale_actions_are_rejected(env):
    stale = env.pool.publish(
        event(
            creator="agt-alpha",
            action_type="REPAIR_COMPILE",
            definition={},
            state_version="v1",
        ),
        evidence_scope=env.scope,
    )
    later = context(step=8, state_version="v2")
    assert stale.action_ref not in {i.action_ref for i in env.pool.available_to("agt-beta", later)}
    with pytest.raises(EligibilityError):
        env.pool.request_adoption("agt-beta", stale.action_ref, context=later)


def test_step_window_freshness(env):
    windowed = env.pool.publish(
        event(
            creator="agt-alpha",
            action_type="REPAIR_COMPILE",
            definition={},
            step=3,
            validity="step_window",
        ),
        evidence_scope=env.scope,
    )
    assert windowed.action_ref in {
        i.action_ref for i in env.pool.available_to("agt-beta", context(step=5, state_version="v2"))
    }
    assert windowed.action_ref not in {
        i.action_ref for i in env.pool.available_to("agt-beta", context(step=6, state_version="v2"))
    }


def test_step_window_rejects_material_state_change_inside_window(env):
    windowed = env.pool.publish(
        event(
            creator="agt-alpha",
            action_type="REPAIR_COMPILE",
            definition={},
            step=3,
            validity="step_window",
            context={"candidate_compiles": False, "open_cex_count": 4},
        ),
        evidence_scope=env.scope,
    )
    same_material = context(
        step=4,
        state_version="v2-budget-only-change",
        state_summary={"candidate_compiles": False, "open_cex_count": 4},
    )
    assert windowed.action_ref in {
        i.action_ref for i in env.pool.available_to("agt-beta", same_material)
    }
    changed_material = context(
        step=4,
        state_version="v2-budget-only-change",
        state_summary={"candidate_compiles": True, "open_cex_count": 4},
    )
    assert windowed.action_ref not in {
        i.action_ref for i in env.pool.available_to("agt-beta", changed_material)
    }


def test_terminate_is_never_transferable_even_when_legal(env):
    legal = TRANSFERABLE_ACTIONS + (ACTION_TERMINATE,)
    instance = env.pool.publish(
        event(creator="agt-alpha", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    visible = env.pool.available_to("agt-beta", context(legal=legal))
    assert instance.action_ref in {i.action_ref for i in visible}
    assert all(i.action_type != ACTION_TERMINATE for i in visible)


def test_budget_enforcement_filters_unaffordable_instances(env):
    expensive = env.pool.publish(
        event(creator="agt-gamma", action_type="IMPLEMENT_CANDIDATES", definition={"tournament_k": 3}),
        evidence_scope=env.scope,
    )
    tight = context(budget=BudgetContext(calls_remaining=2, cand_execs_remaining=1))
    assert expensive.action_ref not in {i.action_ref for i in env.pool.available_to("agt-alpha", tight)}

    roomy = context(budget=BudgetContext(calls_remaining=4, cand_execs_remaining=4))
    assert expensive.action_ref in {i.action_ref for i in env.pool.available_to("agt-alpha", roomy)}


def test_tournament_candidate_budget_must_cover_k(env):
    inst = env.pool.publish(
        event(creator="agt-gamma", action_type="IMPLEMENT_CANDIDATES", definition={"tournament_k": 2}),
        evidence_scope=env.scope,
    )
    insufficient = context(budget=BudgetContext(calls_remaining=8, cand_execs_remaining=1))
    assert inst.action_ref not in {i.action_ref for i in env.pool.available_to("agt-alpha", insufficient)}
    sufficient = context(budget=BudgetContext(calls_remaining=8, cand_execs_remaining=2))
    assert inst.action_ref in {i.action_ref for i in env.pool.available_to("agt-alpha", sufficient)}

    relevant = env.pool.publish(
        event(
            creator="agt-alpha",
            action_type="IMPLEMENT_CANDIDATES",
            definition={"tournament_k": 2},
            context={"spec_updated_since_impl": True},
        ),
        evidence_scope=env.scope,
    )
    less_relevant = env.pool.publish(
        event(
            creator="agt-gamma",
            action_type="IMPLEMENT_CANDIDATES",
            definition={"tournament_k": 2},
            context={"dominant_failure_mode": "crash"},
        ),
        evidence_scope=env.scope,
    )
    ctx = context(state_summary={"spec_updated_since_impl": True, "dominant_failure_mode": "stdout_divergence"})
    ranked = env.pool.rank("agt-beta", ctx)
    ranked_again = env.pool.rank("agt-beta", ctx)

    assert [c.instance.action_ref for c in ranked] == [c.instance.action_ref for c in ranked_again]
    assert ranked[0].instance.action_ref == relevant.action_ref
    assert ranked[1].instance.action_ref == less_relevant.action_ref
    assert all(c.performance_status == PERFORMANCE_DISABLED for c in ranked)


def test_redundant_recent_refs_are_penalized(env):
    first = env.pool.publish(
        event(creator="agt-alpha", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    second = env.pool.publish(
        event(
            creator="agt-beta",
            action_type="REPAIR_COMPILE",
            definition={},
            context={"generated_variant": "second"},
        ),
        evidence_scope=env.scope,
    )
    ctx = context(recent_refs=(first.action_ref,))
    ranked = env.pool.rank("agt-gamma", ctx)
    by_ref = {c.instance.action_ref: c for c in ranked}
    assert by_ref[second.action_ref].score > by_ref[first.action_ref].score
    assert by_ref[first.action_ref].redundant is True


# ---------------------------------------------------------------------------
# event separation, strict consistency, stop decision, evidence
# ---------------------------------------------------------------------------


def test_adoption_is_not_authorization_or_execution(env):
    instance = env.pool.publish(
        event(creator="agt-beta", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    intent, proposal = proposal_flow(env, action_ref=instance.action_ref)
    assert len(env.pool.adoption_intents()) == 1
    assert len(env.pool.authorized_reuses()) == 0
    assert len(env.pool.executions()) == 0

    decision = {
        "action": proposal.action_type,
        "action_ref": proposal.action_ref,
        "proposal_id": proposal.proposal_id,
        "decision_ref": "plan#d0001",
        "focus_evidence_ids": list(proposal.evidence_ids),
        "authorization_adjustments": [],
    }
    reuse = env.pool.record_authorization(
        proposal,
        decision,
        evidence_scope=env.scope,
        authorization_evidence_ids=(),
    )
    assert len(env.pool.authorized_reuses()) == 1
    assert len(env.pool.executions()) == 0

    execution = env.pool.record_execution(
        reuse,
        outcome={"compile_ok": True},
        evidence_scope=env.scope,
        execution_evidence_ids=("r#obs0003",),
    )
    assert len(env.pool.executions()) == 1
    assert execution.reuse_id == reuse.reuse_id
    assert intent.intent_id in {i.intent_id for i in env.pool.adoption_intents()}


def test_strict_authorization_consistency_is_enforced(env):
    instance = env.pool.publish(
        event(creator="agt-gamma", action_type="IMPLEMENT_CANDIDATES", definition={"tournament_k": 2}),
        evidence_scope=env.scope,
    )
    _intent, proposal = proposal_flow(env, action_ref=instance.action_ref)
    base = {
        "action": proposal.action_type,
        "action_ref": proposal.action_ref,
        "proposal_id": proposal.proposal_id,
        "decision_ref": "plan#d0002",
        "focus_evidence_ids": list(proposal.evidence_ids),
        "tournament_k": 2,
        "authorization_adjustments": [],
    }
    with pytest.raises(AuthorizationError):
        env.pool.record_authorization(
            proposal,
            {**base, "tournament_k": 1},
            evidence_scope=env.scope,
        )
    with pytest.raises(AuthorizationError):
        env.pool.record_authorization(
            proposal,
            {**base, "action_ref": "act-0000-deadbeef"},
            evidence_scope=env.scope,
        )
    with pytest.raises(AuthorizationError):
        env.pool.record_authorization(
            proposal,
            {**base, "authorization_adjustments": ["clamped_k"]},
            evidence_scope=env.scope,
        )


def test_planner_stop_decision_blocks_authorization_for_step(env):
    instance = env.pool.publish(
        event(creator="agt-alpha", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    _intent, proposal = proposal_flow(env, action_ref=instance.action_ref, actor="agt-beta")
    decision = {
        "action": proposal.action_type,
        "action_ref": proposal.action_ref,
        "proposal_id": proposal.proposal_id,
        "decision_ref": "plan#d0003",
        "focus_evidence_ids": list(proposal.evidence_ids),
        "authorization_adjustments": [],
    }
    with pytest.raises(PlannerStopError):
        env.pool.record_authorization(
            proposal,
            decision,
            evidence_scope=env.scope,
            stop_decision=PlannerStopDecision(step=proposal.step, reason="budget exhausted"),
        )


def test_proposal_and_execution_evidence_are_validated_separately(env):
    instance = env.pool.publish(
        event(creator="agt-alpha", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    intent = env.pool.request_adoption(
        "agt-beta",
        instance.action_ref,
        context=context(),
        rationale="beta adopts alpha repair",
    )
    with pytest.raises(ProposalError):
        env.pool.make_proposal(
            intent,
            evidence_scope=env.scope,
            proposal_evidence_ids=("run-B#obs0001",),
            rationale="bad proposal evidence",
        )
    proposal = env.pool.make_proposal(
        intent,
        evidence_scope=env.scope,
        proposal_evidence_ids=("r#obs0002",),
        rationale="valid proposal evidence",
    )
    reuse = env.pool.record_authorization(
        proposal,
        {
            "action": proposal.action_type,
            "action_ref": proposal.action_ref,
            "proposal_id": proposal.proposal_id,
            "decision_ref": "plan#d0004",
            "focus_evidence_ids": list(proposal.evidence_ids),
            "authorization_adjustments": [],
        },
        evidence_scope=env.scope,
    )
    with pytest.raises(ExecutionError):
        env.pool.record_execution(
            reuse,
            outcome={"ok": True},
            evidence_scope=env.scope,
            execution_evidence_ids=("run-B#obs0001",),
        )


def test_cross_agent_cycle_keeps_all_original_owners(env):
    probe = env.pool.publish(
        event(creator="agt-alpha", action_type="PROBE_DYNAMIC", definition={"probe_k": 2, "focus_evidence_ids": ["r#obs0001"], "selection_reason": "cycle"}),
        evidence_scope=env.scope,
    )
    repair = env.pool.publish(
        event(creator="agt-beta", action_type="REPAIR_COMPILE", definition={}),
        evidence_scope=env.scope,
    )
    tournament = env.pool.publish(
        event(creator="agt-gamma", action_type="IMPLEMENT_CANDIDATES", definition={"tournament_k": 2}),
        evidence_scope=env.scope,
    )

    a_to_g = env.pool.request_adoption("agt-alpha", tournament.action_ref, context=context())
    b_to_a = env.pool.request_adoption("agt-beta", probe.action_ref, context=context())
    g_to_b = env.pool.request_adoption("agt-gamma", repair.action_ref, context=context())

    assert a_to_g.source == "cross_agent"
    assert b_to_a.source == "cross_agent"
    assert g_to_b.source == "cross_agent"
    assert tournament.creator_agent_id == "agt-gamma"
    assert probe.creator_agent_id == "agt-alpha"
    assert repair.creator_agent_id == "agt-beta"
