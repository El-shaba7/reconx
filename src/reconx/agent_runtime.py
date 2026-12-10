"""Phase 3 deterministic AgentRegistry and AgentRunner for Arm D CTAP.

This module owns the runtime-side agent lifecycle for CTAP integration. Agents
are explicitly identified, opaque, stable within one Arm D run, and are not
model roles. They are deterministic, non-LLM policy objects.

The runner executes this lifecycle per step:

    observe → generate → publish → evaluate → select → adopt → submit proposal

CTAP still owns publication/resolution/ranking and never selects for an agent.
The central Planner still owns validation, arbitration, and authorization.

Phase 3 budget policy (default): at most 1 generated/published action per
agent per step, 1 evaluation and 1 selected proposal per agent per step, at
most 16 published actions and 16 adoptions per agent per run, at most 80 CTAP
instances per run, and at most 5 proposals per step.  With the default five
agents and Planner's 16-step ceiling this bounds pool growth to 80 instances.
Collective Arm D model/oracle/candidate/time budgets remain authoritative;
agent budgets can only restrict participation.

Planner model-role decision: removing the Phase 2 planner LLM role from the
Arm D runtime path is intentional for Phase 3. Agents are deterministic and
non-LLM; the central Planner validates/arbitrates deterministically and
retains final authorization. This avoids new LLM calls, improves replay
stability, and makes arbitration auditable. The existing planner-adjudication
utilities remain available for validation tests and future explicitly budgeted
model-assisted proposals.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .action_pool import (
    ActionInstance,
    ActionPool,
    AgentId,
    AgentProposal,
    BudgetContext,
    EvidenceScope,
    GenerationEvent,
    RankedCandidate,
    SelectionContext,
    material_state_fingerprint,
)
from .planner import (
    ACTION_IMPLEMENT_CANDIDATES,
    ACTION_INSPECT_STATIC,
    ACTION_PROBE_DYNAMIC,
    ACTION_REFINE_SPEC,
    ACTION_REPAIR_COMPILE,
)

AGENT_RUNTIME_VERSION = "recon-agent-runtime-v1"


@dataclass(frozen=True)
class AgentBudgetPolicy:
    """Explicit bounded limits for deterministic Phase 3 agent participation."""

    max_generated_per_agent_per_step: int = 1
    max_published_per_agent_per_step: int = 1
    max_published_per_agent_per_run: int = 16
    max_evaluations_per_agent_per_step: int = 1
    max_selected_per_agent_per_step: int = 1
    max_adoptions_per_agent_per_run: int = 16
    max_instances_per_run: int = 80
    max_proposals_per_step: int = 5

    def __post_init__(self) -> None:
        for name in (
            "max_generated_per_agent_per_step",
            "max_published_per_agent_per_step",
            "max_published_per_agent_per_run",
            "max_evaluations_per_agent_per_step",
            "max_selected_per_agent_per_step",
            "max_adoptions_per_agent_per_run",
            "max_instances_per_run",
            "max_proposals_per_step",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")


DEFAULT_AGENT_BUDGET_POLICY = AgentBudgetPolicy()

DEFAULT_AGENT_IDS: tuple[str, ...] = (
    "agt-static",
    "agt-probe",
    "agt-analyst",
    "agt-implement",
    "agt-repair",
)

_STATE_VERSION_KEYS = (
    "step",
    "round_no",
    "calls_remaining",
    "oracle_execs_remaining",
    "cand_execs_remaining",
    "has_spec",
    "spec_version",
    "spec_updated_since_impl",
    "new_evidence_since_spec",
    "has_candidate",
    "candidate_compiles",
    "open_cex_count",
    "dominant_failure_mode",
    "unprobed_pool_remaining",
    "repair_attempts_this_round",
)


def state_version_for(state_summary: Mapping[str, Any]) -> str:
    """Deterministic opaque state version derived from authoritative fields."""
    payload = {k: state_summary.get(k) for k in _STATE_VERSION_KEYS}
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"sv-{digest[:12]}"


class AgentRegistry:
    """Explicit, opaque, run-scoped agent identity registry."""

    def __init__(self, agent_ids: Sequence[str] | None = None) -> None:
        ids = tuple(dict.fromkeys(agent_ids or DEFAULT_AGENT_IDS))
        if not ids:
            raise ValueError("AgentRegistry requires at least one agent id")
        for agent_id in ids:
            if not isinstance(agent_id, str) or not agent_id.strip():
                raise ValueError("agent ids must be non-empty strings")
        self._ids = ids
        self._active = set(ids)

    @property
    def ids(self) -> tuple[str, ...]:
        return self._ids

    def is_active(self, agent_id: AgentId) -> bool:
        return agent_id in self._active

    def active_ids(self) -> tuple[str, ...]:
        return tuple(aid for aid in self._ids if aid in self._active)

    def deactivate(self, agent_id: AgentId) -> None:
        if agent_id not in self._ids:
            raise ValueError(f"unknown agent id: {agent_id}")
        self._active.discard(agent_id)

    def activate(self, agent_id: AgentId) -> None:
        if agent_id not in self._ids:
            raise ValueError(f"unknown agent id: {agent_id}")
        self._active.add(agent_id)


@dataclass(frozen=True)
class AgentObservation:
    agent_id: AgentId
    step: int
    state_version: str
    state_summary: dict[str, Any]
    legal_actions: tuple[str, ...]
    citable_evidence_ids: tuple[str, ...]
    budget: BudgetContext
    recent_actions: tuple[str, ...] = ()
    recent_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Phase3StepResult:
    new_instances: tuple[ActionInstance, ...]
    proposals: tuple[AgentProposal, ...]
    state_version: str


@dataclass(frozen=True)
class _DeterministicAgentPolicy:
    agent_id: AgentId
    action_priority: tuple[str, ...]

    def observe(self, observation: AgentObservation) -> AgentObservation:
        return AgentObservation(
            agent_id=self.agent_id,
            step=observation.step,
            state_version=observation.state_version,
            state_summary=dict(observation.state_summary),
            legal_actions=tuple(observation.legal_actions),
            citable_evidence_ids=tuple(observation.citable_evidence_ids),
            budget=observation.budget,
            recent_actions=tuple(observation.recent_actions),
            recent_refs=tuple(observation.recent_refs),
        )

    def generate(self, obs: AgentObservation) -> tuple[GenerationEvent, ...]:
        if obs.agent_id != self.agent_id:
            return ()
        legal = set(obs.legal_actions)
        events: list[GenerationEvent] = []
        drafts = _draft_definitions(self.agent_id, obs.state_summary)
        for action_type, definition, context, note in drafts:
            if action_type not in legal:
                continue
            events.append(
                GenerationEvent(
                    creator_agent_id=self.agent_id,
                    action_type=action_type,
                    definition=dict(definition),
                    context={
                        **context,
                        "agent_id": self.agent_id,
                        "generation_note": note,
                    },
                    generated_at_step=obs.step,
                    state_version=obs.state_version,
                    state_fingerprint=material_state_fingerprint(obs.state_summary),
                    validity_policy="step_window",
                    evidence_ids=tuple(obs.citable_evidence_ids[:2]),
                    provenance={"version": AGENT_RUNTIME_VERSION, "step": obs.step},
                )
            )
        return tuple(events)

    def evaluate(
        self,
        obs: AgentObservation,
        ranked: Sequence[RankedCandidate],
    ) -> tuple[RankedCandidate, dict[str, Any]] | None:
        priority = {action_type: idx for idx, action_type in enumerate(self.action_priority)}
        eligible = [c for c in ranked if c.instance.action_type in priority]
        if not eligible:
            return None
        chosen = min(
            eligible,
            key=lambda c: (
                priority[c.instance.action_type],
                -c.score,
                c.cost,
                c.instance.action_ref,
            ),
        )
        criteria = {
            "score": chosen.score,
            "cost": chosen.cost,
            "relevance": chosen.relevance,
            "redundant": chosen.redundant,
            "type_priority": priority[chosen.instance.action_type],
            "performance_status": chosen.performance_status,
            "rationale": (
                f"{self.agent_id} selected {chosen.instance.action_ref} "
                f"({chosen.instance.action_type}) by declared local policy"
            ),
        }
        return chosen, criteria


def _draft_definitions(agent_id: AgentId, summary: Mapping[str, Any]) -> tuple[tuple[str, dict[str, Any], dict[str, Any], str], ...]:
    citable = tuple(summary.get("citable_evidence_ids", ()))
    calls = int(summary.get("calls_remaining", 0))
    oracle = int(summary.get("oracle_execs_remaining", 0))
    unprobed = int(summary.get("unprobed_pool_remaining", 0))

    focus = list(citable[:2])
    if agent_id == "agt-static":
        if summary.get("static_inspected") is True:
            return ()
        return (("INSPECT_STATIC", {}, {"static_inspected": False}, "collect structural facts"),)
    if agent_id == "agt-probe":
        fuzz_ok = bool(summary.get("fuzz_probes_enabled"))
        avail_probes = unprobed if unprobed > 0 else (2 if fuzz_ok else 0)
        probe_k = min(2, oracle, avail_probes)
        if probe_k < 1:
            return ()
        default_reason = "mutation_fuzz" if (unprobed <= 0 and fuzz_ok) else "boundary"
        return (
            (
                "PROBE_DYNAMIC",
                {
                    "probe_k": probe_k,
                    "focus_evidence_ids": focus,
                    "selection_reason": str(
                        summary.get("dominant_failure_mode") or default_reason
                    ),
                },
                {
                    "dominant_failure_mode": summary.get("dominant_failure_mode"),
                    "unprobed_pool_remaining": unprobed,
                },
                "gather targeted boundary evidence",
            ),
        )
    if agent_id == "agt-analyst":
        needs_spec = not summary.get("has_spec")
        needs_update = bool(
            summary.get("new_evidence_since_spec") or summary.get("open_cex_count", 0) > 0
        )
        if not (needs_spec or needs_update):
            return ()
        return (
            (
                "REFINE_SPEC",
                {"focus_evidence_ids": focus},
                {
                    "spec_version": summary.get("spec_version"),
                    "open_cex_count": summary.get("open_cex_count"),
                },
                "refine behavioral specification",
            ),
        )
    if agent_id == "agt-implement":
        cand_execs = int(summary.get("cand_execs_remaining", calls))
        needs_impl = not summary.get("has_candidate") or bool(
            summary.get("spec_updated_since_impl")
        )
        if not needs_impl or calls < 1 or cand_execs < 1:
            return ()
        return (
            (
                "IMPLEMENT_CANDIDATES",
                {"tournament_k": min(2, calls, cand_execs, 4)},
                {
                    "spec_version": summary.get("spec_version"),
                    "spec_updated_since_impl": summary.get("spec_updated_since_impl"),
                },
                "synthesize strategy-diverse candidates",
            ),
        )
    if agent_id == "agt-repair":
        if not summary.get("has_candidate") or summary.get("candidate_compiles") is True:
            return ()
        if summary.get("repair_attempts_this_round", 0) > 0 or calls < 1:
            return ()
        return (
            (
                "REPAIR_COMPILE",
                {},
                {
                    "candidate_compiles": False,
                    "repair_attempts_this_round": summary.get("repair_attempts_this_round"),
                },
                "repair compile diagnostics",
            ),
        )
    return ()


def default_policies() -> tuple[_DeterministicAgentPolicy, ...]:
    return (
        _DeterministicAgentPolicy(
            "agt-static",
            (
                ACTION_INSPECT_STATIC,
                ACTION_PROBE_DYNAMIC,
                ACTION_REPAIR_COMPILE,
                ACTION_REFINE_SPEC,
                ACTION_IMPLEMENT_CANDIDATES,
            ),
        ),
        _DeterministicAgentPolicy(
            "agt-probe",
            (
                ACTION_PROBE_DYNAMIC,
                ACTION_INSPECT_STATIC,
                ACTION_REFINE_SPEC,
                ACTION_IMPLEMENT_CANDIDATES,
                ACTION_REPAIR_COMPILE,
            ),
        ),
        _DeterministicAgentPolicy(
            "agt-analyst",
            (
                ACTION_REFINE_SPEC,
                ACTION_PROBE_DYNAMIC,
                ACTION_IMPLEMENT_CANDIDATES,
                ACTION_REPAIR_COMPILE,
                ACTION_INSPECT_STATIC,
            ),
        ),
        _DeterministicAgentPolicy(
            "agt-implement",
            (
                ACTION_IMPLEMENT_CANDIDATES,
                ACTION_REPAIR_COMPILE,
                ACTION_REFINE_SPEC,
                ACTION_PROBE_DYNAMIC,
                ACTION_INSPECT_STATIC,
            ),
        ),
        _DeterministicAgentPolicy(
            "agt-repair",
            (
                ACTION_REPAIR_COMPILE,
                ACTION_IMPLEMENT_CANDIDATES,
                ACTION_REFINE_SPEC,
                ACTION_PROBE_DYNAMIC,
                ACTION_INSPECT_STATIC,
            ),
        ),
    )


class AgentRunner:
    """Runs deterministic agent policies against a CTAP pool for one step."""

    def __init__(
        self,
        registry: AgentRegistry,
        policies: Sequence[_DeterministicAgentPolicy] | None = None,
        budget_policy: AgentBudgetPolicy | None = None,
        *,
        ctap_enabled: bool = True,
    ) -> None:
        self.registry = registry
        self.policies = tuple(policies or default_policies())
        self.budget_policy = budget_policy or DEFAULT_AGENT_BUDGET_POLICY
        self.ctap_enabled = bool(ctap_enabled)
        known = {policy.agent_id for policy in self.policies}
        unknown = [aid for aid in known if aid not in registry.ids]
        if unknown:
            raise ValueError(f"policies reference unknown agent ids: {sorted(unknown)}")
        self._published_per_agent: dict[str, int] = {}
        self._adoptions_per_agent: dict[str, int] = {}

    def run_step(
        self,
        pool: ActionPool,
        *,
        step: int,
        summary: Mapping[str, Any],
        legal_actions: Sequence[str],
        citable_evidence_ids: Sequence[str],
        budget: BudgetContext,
        evidence_scope: EvidenceScope,
        recent_actions: Sequence[str] = (),
        recent_refs: Sequence[str] = (),
        step_window: int = 2,
        ctap_enabled: bool | None = None,
    ) -> Phase3StepResult:
        effective_ctap = self.ctap_enabled if ctap_enabled is None else bool(ctap_enabled)
        canonical_summary = dict(summary)
        canonical_summary["citable_evidence_ids"] = tuple(citable_evidence_ids)
        state_version = state_version_for(canonical_summary)
        new_instances: list[ActionInstance] = []
        proposals: list[AgentProposal] = []

        # Generation order is stable registry order. It is not arbitration
        # priority; arbitration is handled deterministically by the Planner.
        for agent_id in self.registry.active_ids():
            policy = next((p for p in self.policies if p.agent_id == agent_id), None)
            if policy is None:
                continue
            observation = AgentObservation(
                agent_id=agent_id,
                step=step,
                state_version=state_version,
                state_summary=canonical_summary,
                legal_actions=tuple(legal_actions),
                citable_evidence_ids=tuple(citable_evidence_ids),
                budget=budget,
                recent_actions=tuple(recent_actions),
                recent_refs=tuple(recent_refs),
            )
            observed = policy.observe(observation)
            drafts = policy.generate(observed)
            generated_this_step = 0
            published_this_step = 0
            for draft in drafts:
                if generated_this_step >= self.budget_policy.max_generated_per_agent_per_step:
                    break
                if self._published_per_agent.get(agent_id, 0) >= self.budget_policy.max_published_per_agent_per_run:
                    break
                if len(pool.instances()) >= self.budget_policy.max_instances_per_run:
                    break
                generated_this_step += 1
                if published_this_step >= self.budget_policy.max_published_per_agent_per_step:
                    continue
                instance = pool.publish(draft, evidence_scope=evidence_scope)
                published_this_step += 1
                self._published_per_agent[agent_id] = self._published_per_agent.get(agent_id, 0) + 1
                new_instances.append(instance)

        selection_context = SelectionContext(
            run_id=pool.run_id,
            step=step,
            state_version=state_version,
            legal_actions=tuple(legal_actions),
            state_summary=canonical_summary,
            budget=budget,
            recent_actions=tuple(recent_actions),
            recent_refs=tuple(recent_refs),
            step_window=step_window,
        )

        for agent_id in self.registry.active_ids():
            policy = next((p for p in self.policies if p.agent_id == agent_id), None)
            if policy is None:
                continue
            observation = AgentObservation(
                agent_id=agent_id,
                step=step,
                state_version=state_version,
                state_summary=canonical_summary,
                legal_actions=tuple(legal_actions),
                citable_evidence_ids=tuple(citable_evidence_ids),
                budget=budget,
                recent_actions=tuple(recent_actions),
                recent_refs=tuple(recent_refs),
            )
            if len(proposals) >= self.budget_policy.max_proposals_per_step:
                break
            evaluated = 0
            if evaluated >= self.budget_policy.max_evaluations_per_agent_per_step:
                continue
            evaluated += 1
            ranked = pool.rank(agent_id, selection_context)
            if not effective_ctap:
                ranked = tuple(
                    c for c in ranked if c.instance.creator_agent_id == agent_id
                )
            selected = policy.evaluate(policy.observe(observation), ranked)
            if selected is None:
                continue
            if self._adoptions_per_agent.get(agent_id, 0) >= self.budget_policy.max_adoptions_per_agent_per_run:
                continue
            candidate, criteria = selected
            intent = pool.request_adoption(
                agent_id,
                candidate.instance.action_ref,
                context=selection_context,
                rationale=str(criteria["rationale"]),
            )
            self._adoptions_per_agent[agent_id] = self._adoptions_per_agent.get(agent_id, 0) + 1
            proposal = pool.make_proposal(
                intent,
                evidence_scope=evidence_scope,
                proposal_evidence_ids=tuple(citable_evidence_ids[:1]),
                rationale=str(criteria["rationale"]),
                criteria=criteria,
            )
            proposals.append(proposal)

        return Phase3StepResult(
            new_instances=tuple(new_instances),
            proposals=tuple(proposals),
            state_version=state_version,
        )
