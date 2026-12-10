"""Cross-Agent Transferable Action Pool (CTAP) core.

This module implements only the CTAP-local, in-memory part of the approved
Arm D architecture.  It never executes actions, invokes models, writes to
SQLite, or authorizes work.  Agents publish immutable action instances here,
independently evaluate visible instances, and create adoption intents.  The
central Planner remains the only authorization point; the existing Arm D
executor remains the only execution point.

The pool is scoped to one Arm D execution.  Cross-run transfer is explicitly
unsupported.  ``TERMINATE`` is deliberately not transferable.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .prompts import PLANNER_ACTIONS, PLANNER_SCHEMA_VERSION

POOL_VERSION = "recon-action-pool-v1"

ACTION_TERMINATE = "TERMINATE"
TRANSFERABLE_ACTIONS: tuple[str, ...] = tuple(
    action for action in PLANNER_ACTIONS if action != ACTION_TERMINATE
)

VALIDITY_STATE_EXACT = "state_exact"
VALIDITY_STEP_WINDOW = "step_window"
VALIDITY_RUN_SCOPED = "run_scoped"
VALIDITY_POLICIES = (
    VALIDITY_STATE_EXACT,
    VALIDITY_STEP_WINDOW,
    VALIDITY_RUN_SCOPED,
)

PERFORMANCE_DISABLED = "disabled"

# Semantic state fields whose change invalidates a step-window action.
# Budget/time/step counters are intentionally excluded: they always advance
# and are freshness-neutral unless a semantic field also changes.
MATERIAL_STATE_KEYS = (
    "has_spec",
    "spec_version",
    "last_spec_state",
    "spec_updated_since_impl",
    "new_evidence_since_spec",
    "has_candidate",
    "candidate_compiles",
    "repair_attempts_this_round",
    "open_cex_count",
    "dominant_failure_mode",
    "fault_count",
    "static_inspected",
    "probe_batches_run",
    "unprobed_pool_remaining",
)

_DEFINITION_KEYS: dict[str, frozenset[str]] = {
    "INSPECT_STATIC": frozenset(),
    "PROBE_DYNAMIC": frozenset({"probe_k", "focus_evidence_ids", "selection_reason"}),
    "REFINE_SPEC": frozenset({"focus_evidence_ids"}),
    "IMPLEMENT_CANDIDATES": frozenset({"tournament_k"}),
    "REPAIR_COMPILE": frozenset(),
}

AgentId = str


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------


class ActionPoolError(ValueError):
    """Base class for deterministic CTAP validation errors."""


class PublicationError(ActionPoolError):
    """Raised when an action cannot be published."""


class ResolutionError(ActionPoolError):
    """Raised when a reference cannot be resolved safely."""


class EligibilityError(ActionPoolError):
    """Raised when an action is not eligible for a current selection context."""


class AdoptionError(ActionPoolError):
    """Raised when an adoption intent cannot be created."""


class ProposalError(ActionPoolError):
    """Raised when an agent proposal cannot be created."""


class AuthorizationError(ActionPoolError):
    """Raised when a Planner decision is inconsistent with a proposal."""


class PlannerStopError(AuthorizationError):
    """Raised when a valid PlannerStopDecision blocks the current step."""


class ExecutionError(ActionPoolError):
    """Raised when an execution event cannot be recorded."""


class EvidenceScopeError(ActionPoolError):
    """Raised when evidence ids are unknown or from another run."""


# ---------------------------------------------------------------------------
# canonical helpers
# ---------------------------------------------------------------------------


def _normalize(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    if isinstance(value, (set, frozenset)):
        items = [_normalize(v) for v in value]
        return sorted(items, key=_canonical_json)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return {"__bytes_hex__": value.hex()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _canonical_mapping(value: Mapping[str, Any] | None) -> dict[str, Any]:
    if value is None:
        return {}
    normalized = _normalize(dict(value))
    if not isinstance(normalized, dict):
        raise ActionPoolError("metadata must normalize to a mapping")
    return normalized


def _hash16(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()[:16]


def material_state_fingerprint(state: Mapping[str, Any] | None) -> str:
    """Fingerprint only semantic fields that invalidate step-window actions."""
    source = state or {}
    payload = {key: _normalize(source.get(key)) for key in MATERIAL_STATE_KEYS}
    return "mat-" + _hash16({"material_state": payload})


def _tuple_of_str(values: Iterable[Any] | None, label: str) -> tuple[str, ...]:
    if values is None:
        return ()
    out: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item:
            raise ActionPoolError(f"{label} must contain non-empty strings")
        out.append(item)
    return tuple(out)


def _nonneg_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ActionPoolError(f"{label} must be a non-negative integer")
    return value


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ActionPoolError(f"{label} must be a positive integer")
    return value


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActionPoolError(f"{label} must be a non-empty string")
    return value.strip()


# ---------------------------------------------------------------------------
# external contracts (implemented by Main Agent / Ledger owner)
# ---------------------------------------------------------------------------


class AgentRegistry(Protocol):
    """Opaque Active-agent contract owned by the Main Agent."""

    def is_active(self, agent_id: AgentId) -> bool:  # pragma: no cover - protocol
        """Return True when ``agent_id`` is active in the current run."""
        ...


@dataclass(frozen=True)
class EvidenceScope:
    """Current-run evidence references supplied by the Ledger owner."""

    run_id: str
    known_evidence_ids: frozenset[str] = frozenset()

    def validate(self, label: str, evidence_ids: Sequence[str]) -> tuple[str, ...]:
        ids = _tuple_of_str(evidence_ids, label)
        unknown = [eid for eid in ids if eid not in self.known_evidence_ids]
        if unknown:
            raise EvidenceScopeError(
                f"{label} contains unknown/cross-run evidence ids: {sorted(unknown)}"
            )
        return ids


@dataclass(frozen=True)
class FreshnessContext:
    current_run_id: str
    current_step: int
    current_state_version: str
    step_window: int = 2
    current_state_fingerprint: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "current_run_id", _require_text(self.current_run_id, "current_run_id"))
        object.__setattr__(self, "current_step", _nonneg_int(self.current_step, "current_step"))
        object.__setattr__(
            self,
            "current_state_version",
            _require_text(self.current_state_version, "current_state_version"),
        )
        object.__setattr__(self, "step_window", _nonneg_int(self.step_window, "step_window"))
        if self.current_state_fingerprint is not None:
            object.__setattr__(
                self,
                "current_state_fingerprint",
                _require_text(self.current_state_fingerprint, "current_state_fingerprint"),
            )


@dataclass(frozen=True)
class BudgetContext:
    calls_remaining: int = 0
    oracle_execs_remaining: int = 0
    cand_execs_remaining: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "calls_remaining", _nonneg_int(self.calls_remaining, "calls_remaining"))
        object.__setattr__(
            self,
            "oracle_execs_remaining",
            _nonneg_int(self.oracle_execs_remaining, "oracle_execs_remaining"),
        )
        object.__setattr__(
            self,
            "cand_execs_remaining",
            _nonneg_int(self.cand_execs_remaining, "cand_execs_remaining"),
        )


@dataclass(frozen=True)
class SelectionContext:
    run_id: str
    step: int
    state_version: str
    legal_actions: tuple[str, ...]
    state_summary: dict[str, Any]
    budget: BudgetContext
    recent_actions: tuple[str, ...] = ()
    recent_refs: tuple[str, ...] = ()
    step_window: int = 2

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _require_text(self.run_id, "run_id"))
        object.__setattr__(self, "step", _nonneg_int(self.step, "step"))
        object.__setattr__(self, "state_version", _require_text(self.state_version, "state_version"))
        object.__setattr__(
            self,
            "legal_actions",
            tuple(_tuple_of_str(self.legal_actions, "legal_actions")),
        )
        object.__setattr__(self, "state_summary", _canonical_mapping(self.state_summary))
        object.__setattr__(
            self,
            "recent_actions",
            tuple(_tuple_of_str(self.recent_actions, "recent_actions")),
        )
        object.__setattr__(self, "recent_refs", tuple(_tuple_of_str(self.recent_refs, "recent_refs")))
        object.__setattr__(self, "step_window", _nonneg_int(self.step_window, "step_window"))

    def freshness(self) -> FreshnessContext:
        return FreshnessContext(
            current_run_id=self.run_id,
            current_step=self.step,
            current_state_version=self.state_version,
            step_window=self.step_window,
            current_state_fingerprint=material_state_fingerprint(self.state_summary),
        )


# ---------------------------------------------------------------------------
# CTAP DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GenerationEvent:
    creator_agent_id: AgentId
    action_type: str
    definition: dict[str, Any]
    context: dict[str, Any]
    generated_at_step: int
    state_version: str
    state_fingerprint: str | None = None
    validity_policy: str = VALIDITY_STATE_EXACT
    parent_action_ref: str | None = None
    evidence_ids: tuple[str, ...] = ()
    provenance: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "creator_agent_id",
            _require_text(self.creator_agent_id, "creator_agent_id"),
        )
        object.__setattr__(self, "action_type", _require_text(self.action_type, "action_type"))
        object.__setattr__(self, "definition", _canonical_mapping(self.definition))
        object.__setattr__(self, "context", _canonical_mapping(self.context))
        object.__setattr__(
            self,
            "generated_at_step",
            _nonneg_int(self.generated_at_step, "generated_at_step"),
        )
        object.__setattr__(
            self,
            "state_version",
            _require_text(self.state_version, "state_version"),
        )
        object.__setattr__(
            self,
            "state_fingerprint",
            _require_text(self.state_fingerprint, "state_fingerprint")
            if self.state_fingerprint is not None
            else material_state_fingerprint(self.context),
        )
        object.__setattr__(self, "validity_policy", _require_text(self.validity_policy, "validity_policy"))
        if self.parent_action_ref is not None:
            object.__setattr__(
                self,
                "parent_action_ref",
                _require_text(self.parent_action_ref, "parent_action_ref"),
            )
        object.__setattr__(self, "evidence_ids", _tuple_of_str(self.evidence_ids, "evidence_ids"))
        object.__setattr__(self, "provenance", _canonical_mapping(self.provenance))


@dataclass(frozen=True)
class ActionInstance:
    run_id: str
    action_ref: str
    creator_agent_id: AgentId
    action_type: str
    definition: dict[str, Any]
    context: dict[str, Any]
    generated_at_step: int
    state_version: str
    validity_policy: str
    parent_action_ref: str | None
    evidence_ids: tuple[str, ...]
    provenance: dict[str, Any]
    state_fingerprint: str | None = None
    creator_active_at_publish: bool = True


@dataclass(frozen=True)
class RankedCandidate:
    instance: ActionInstance
    score: float
    relevance: int
    cost: int
    redundant: bool
    performance_status: str = PERFORMANCE_DISABLED


@dataclass(frozen=True)
class AdoptionIntent:
    intent_id: str
    step: int
    adopter_agent_id: AgentId
    creator_agent_id: AgentId
    action_ref: str
    action_type: str
    definition: dict[str, Any]
    source: str
    rationale: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "definition", _canonical_mapping(self.definition))


@dataclass(frozen=True)
class AgentProposal:
    proposal_id: str
    step: int
    agent_id: AgentId
    intent_id: str
    action_ref: str
    creator_agent_id: AgentId
    action_type: str
    definition: dict[str, Any]
    planner_payload: dict[str, Any]
    evidence_ids: tuple[str, ...]
    criteria: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "definition", _canonical_mapping(self.definition))
        object.__setattr__(self, "planner_payload", _canonical_mapping(self.planner_payload))
        object.__setattr__(self, "criteria", _canonical_mapping(self.criteria))


@dataclass(frozen=True)
class PlannerStopDecision:
    step: int
    reason: str
    valid: bool = True


@dataclass(frozen=True)
class AuthorizedReuse:
    reuse_id: str
    proposal_id: str
    step: int
    action_ref: str
    creator_agent_id: AgentId
    adopter_agent_id: AgentId
    action_type: str
    planner_decision_ref: str
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class Execution:
    execution_id: str
    reuse_id: str
    action_ref: str
    step: int
    status: str
    outcome: dict[str, Any]
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "outcome", _canonical_mapping(self.outcome))


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------


def validate_definition(action_type: str, definition: Mapping[str, Any]) -> dict[str, Any]:
    if action_type not in TRANSFERABLE_ACTIONS:
        raise PublicationError(f"action_type {action_type!r} is not transferable")
    normalized = _canonical_mapping(definition)
    expected = _DEFINITION_KEYS[action_type]
    if frozenset(normalized) != expected:
        raise PublicationError(
            f"invalid definition keys for {action_type}: "
            f"got={sorted(normalized)} expected={sorted(expected)}"
        )
    if action_type == "PROBE_DYNAMIC":
        _positive_int(normalized["probe_k"], "probe_k")
        _tuple_of_str(normalized["focus_evidence_ids"], "focus_evidence_ids")
        _require_text(normalized["selection_reason"], "selection_reason")
    elif action_type == "REFINE_SPEC":
        _tuple_of_str(normalized["focus_evidence_ids"], "focus_evidence_ids")
    elif action_type == "IMPLEMENT_CANDIDATES":
        _positive_int(normalized["tournament_k"], "tournament_k")
    return normalized


def _budget_allows(action_type: str, definition: Mapping[str, Any], budget: BudgetContext) -> bool:
    if action_type == "IMPLEMENT_CANDIDATES":
        k = int(definition["tournament_k"])
        return k <= budget.calls_remaining and budget.cand_execs_remaining >= k
    if action_type == "PROBE_DYNAMIC":
        return definition["probe_k"] <= budget.oracle_execs_remaining
    if action_type == "REFINE_SPEC":
        return budget.calls_remaining >= 2
    if action_type == "REPAIR_COMPILE":
        return budget.calls_remaining >= 1
    return True


def _relevance(instance: ActionInstance, state_summary: Mapping[str, Any]) -> int:
    score = 0
    if instance.context.get("dominant_failure_mode") == state_summary.get("dominant_failure_mode"):
        score += 3
    if (
        instance.context.get("candidate_compiles") is False
        and state_summary.get("candidate_compiles") is False
    ):
        score += 2
    if (
        instance.context.get("spec_updated_since_impl") is True
        and state_summary.get("spec_updated_since_impl") is True
    ):
        score += 2
    if (
        isinstance(instance.context.get("unprobed_pool_remaining"), int)
        and instance.context["unprobed_pool_remaining"] > 0
        and isinstance(state_summary.get("unprobed_pool_remaining"), int)
        and state_summary["unprobed_pool_remaining"] > 0
    ):
        score += 1
    return score


def _cost(instance: ActionInstance) -> int:
    if instance.action_type == "INSPECT_STATIC":
        return 0
    if instance.action_type == "PROBE_DYNAMIC":
        return int(instance.definition["probe_k"])
    if instance.action_type == "IMPLEMENT_CANDIDATES":
        return int(instance.definition["tournament_k"])
    return 1


def _exploration_score(step: int, agent_id: AgentId, action_ref: str) -> float:
    digest = hashlib.sha256(f"{step}:{agent_id}:{action_ref}".encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


# ---------------------------------------------------------------------------
# pool
# ---------------------------------------------------------------------------


class ActionPool:
    """Run-scoped, in-memory CTAP pool.

    The pool is intentionally ephemeral.  Ledger persistence is owned by a
    different subagent; this class only emits DTOs that describe durable
    events.
    """

    def __init__(self, run_id: str, registry: AgentRegistry) -> None:
        self.run_id = _require_text(run_id, "run_id")
        self.registry = registry
        self._instances: dict[str, ActionInstance] = {}
        self._publication_order: list[str] = []
        self._intents: dict[str, AdoptionIntent] = {}
        self._intent_order: list[str] = []
        self._proposals: dict[str, AgentProposal] = {}
        self._proposal_order: list[str] = []
        self._authorized: dict[str, AuthorizedReuse] = {}
        self._authorized_order: list[str] = []
        self._executions: dict[str, Execution] = {}
        self._execution_order: list[str] = []

    # ---- references and freshness -----------------------------------------

    def resolve(self, action_ref: str, *, run_id: str | None = None) -> ActionInstance | None:
        """Resolve a ref only inside the current run."""
        if run_id is not None and run_id != self.run_id:
            return None
        return self._instances.get(action_ref)

    def is_fresh(self, instance: ActionInstance, freshness: FreshnessContext) -> bool:
        if instance.run_id != self.run_id or freshness.current_run_id != self.run_id:
            return False
        if freshness.current_step < instance.generated_at_step:
            return False
        if instance.validity_policy == VALIDITY_STATE_EXACT:
            return instance.state_version == freshness.current_state_version
        if instance.validity_policy == VALIDITY_STEP_WINDOW:
            if freshness.current_step - instance.generated_at_step > freshness.step_window:
                return False
            if instance.state_fingerprint and freshness.current_state_fingerprint:
                return instance.state_fingerprint == freshness.current_state_fingerprint
            return True
        return instance.validity_policy == VALIDITY_RUN_SCOPED

    # ---- publication ------------------------------------------------------

    def publish(
        self,
        event: GenerationEvent,
        *,
        evidence_scope: EvidenceScope,
    ) -> ActionInstance:
        """Publish a generated action as an immutable transferable instance."""
        if evidence_scope.run_id != self.run_id:
            raise PublicationError("evidence scope belongs to another run")
        if not self.registry.is_active(event.creator_agent_id):
            raise PublicationError(f"creator {event.creator_agent_id!r} is not active at publish")
        if event.validity_policy not in VALIDITY_POLICIES:
            raise PublicationError(f"unknown validity_policy {event.validity_policy!r}")
        try:
            definition = validate_definition(event.action_type, event.definition)
        except ActionPoolError as exc:
            raise PublicationError(str(exc)) from exc

        if event.parent_action_ref is not None:
            parent = self.resolve(event.parent_action_ref, run_id=self.run_id)
            if parent is None:
                raise PublicationError("parent_action_ref does not resolve in the current run")

        try:
            evidence_ids = evidence_scope.validate("instance_evidence_ids", event.evidence_ids)
        except EvidenceScopeError as exc:
            raise PublicationError(str(exc)) from exc
        provenance = _canonical_mapping(event.provenance)
        provenance_run = provenance.get("run_id")
        if provenance_run is not None and provenance_run != self.run_id:
            raise PublicationError("instance provenance belongs to another run")

        ref_digest = _hash16(
            {
                "version": POOL_VERSION,
                "run_id": self.run_id,
                "creator_agent_id": event.creator_agent_id,
                "action_type": event.action_type,
                "definition": definition,
                "context": event.context,
                "generated_at_step": event.generated_at_step,
                "state_version": event.state_version,
                "state_fingerprint": event.state_fingerprint,
                "validity_policy": event.validity_policy,
                "parent_action_ref": event.parent_action_ref,
                "evidence_ids": evidence_ids,
                "provenance": provenance,
            }
        )
        action_ref = f"act-{event.generated_at_step:04d}-{ref_digest}"
        existing = self._instances.get(action_ref)
        if existing is not None:
            return existing

        instance = ActionInstance(
            run_id=self.run_id,
            action_ref=action_ref,
            creator_agent_id=event.creator_agent_id,
            action_type=event.action_type,
            definition=definition,
            context=dict(event.context),
            generated_at_step=event.generated_at_step,
            state_version=event.state_version,
            state_fingerprint=event.state_fingerprint,
            validity_policy=event.validity_policy,
            parent_action_ref=event.parent_action_ref,
            evidence_ids=evidence_ids,
            provenance=provenance,
            creator_active_at_publish=True,
        )
        self._instances[action_ref] = instance
        self._publication_order.append(action_ref)
        return instance

    def publish_derived(
        self,
        *,
        adapter_agent_id: AgentId,
        parent_action_ref: str,
        definition: Mapping[str, Any],
        context: Mapping[str, Any],
        generated_at_step: int,
        state_version: str,
        evidence_scope: EvidenceScope,
        validity_policy: str = VALIDITY_STATE_EXACT,
        provenance: Mapping[str, Any] | None = None,
    ) -> ActionInstance:
        """Publish an adapted action with explicit parent lineage."""
        parent = self.resolve(parent_action_ref, run_id=self.run_id)
        if parent is None:
            raise PublicationError("parent_action_ref does not resolve in the current run")
        prov = _canonical_mapping(provenance)
        prov["derived_from"] = parent.action_ref
        prov["original_creator_agent_id"] = parent.creator_agent_id
        return self.publish(
            GenerationEvent(
                creator_agent_id=adapter_agent_id,
                action_type=parent.action_type,
                definition=dict(definition),
                context=dict(context),
                generated_at_step=generated_at_step,
                state_version=state_version,
                validity_policy=validity_policy,
                parent_action_ref=parent.action_ref,
                evidence_ids=(),
                provenance=prov,
            ),
            evidence_scope=evidence_scope,
        )

    # ---- discovery and ranking -------------------------------------------

    def available_to(self, actor_agent_id: AgentId, context: SelectionContext) -> tuple[ActionInstance, ...]:
        """Return eligible CTAP instances for one identified agent.

        CTAP filters and ranks; it does not choose for the agent.
        """
        if not self.registry.is_active(actor_agent_id):
            return ()
        if context.run_id != self.run_id:
            return ()
        legal = set(context.legal_actions)
        freshness = context.freshness()
        out: list[ActionInstance] = []
        for ref in self._publication_order:
            instance = self._instances[ref]
            if instance.action_type == ACTION_TERMINATE:
                continue
            if instance.action_type not in legal:
                continue
            if not self.is_fresh(instance, freshness):
                continue
            if not _budget_allows(instance.action_type, instance.definition, context.budget):
                continue
            out.append(instance)
        return tuple(out)

    def rank(self, actor_agent_id: AgentId, context: SelectionContext) -> tuple[RankedCandidate, ...]:
        """Deterministically rank eligible instances without selecting one."""
        recent_actions = set(context.recent_actions)
        recent_refs = set(context.recent_refs)
        candidates: list[RankedCandidate] = []
        for instance in self.available_to(actor_agent_id, context):
            relevance = _relevance(instance, context.state_summary)
            cost = _cost(instance)
            redundant = instance.action_ref in recent_refs or instance.action_type in recent_actions
            exploration = _exploration_score(context.step, actor_agent_id, instance.action_ref)
            score = round(
                10.0 * relevance
                - 2.0 * cost
                - 4.0 * (1 if redundant else 0)
                + 0.01 * exploration,
                6,
            )
            candidates.append(
                RankedCandidate(
                    instance=instance,
                    score=score,
                    relevance=relevance,
                    cost=cost,
                    redundant=redundant,
                    performance_status=PERFORMANCE_DISABLED,
                )
            )
        candidates.sort(key=lambda c: (-c.score, c.cost, c.instance.action_ref))
        return tuple(candidates)

    # ---- adoption / proposals --------------------------------------------

    def request_adoption(
        self,
        actor_agent_id: AgentId,
        action_ref: str,
        *,
        context: SelectionContext,
        rationale: str = "",
    ) -> AdoptionIntent:
        """Create an AdoptionIntent only; no authorization or execution occurs."""
        if not self.registry.is_active(actor_agent_id):
            raise AdoptionError(f"adopter {actor_agent_id!r} is not active")
        instance = self.resolve(action_ref, run_id=context.run_id)
        if instance is None:
            raise AdoptionError(f"action_ref {action_ref!r} does not resolve in the current run")
        eligible = {i.action_ref for i in self.available_to(actor_agent_id, context)}
        if action_ref not in eligible:
            raise EligibilityError(f"action_ref {action_ref!r} is not eligible for this agent/state")
        source = "own" if instance.creator_agent_id == actor_agent_id else "cross_agent"
        reason = rationale.strip() or f"{actor_agent_id} requests {action_ref}"
        intent_digest = _hash16(
            {
                "version": POOL_VERSION,
                "run_id": self.run_id,
                "step": context.step,
                "actor": actor_agent_id,
                "action_ref": action_ref,
                "rationale": reason,
            }
        )
        intent_id = f"intent-{intent_digest}"
        existing = self._intents.get(intent_id)
        if existing is not None:
            return existing
        intent = AdoptionIntent(
            intent_id=intent_id,
            step=context.step,
            adopter_agent_id=actor_agent_id,
            creator_agent_id=instance.creator_agent_id,
            action_ref=action_ref,
            action_type=instance.action_type,
            definition=dict(instance.definition),
            source=source,
            rationale=reason,
        )
        self._intents[intent_id] = intent
        self._intent_order.append(intent_id)
        return intent

    def make_proposal(
        self,
        intent: AdoptionIntent,
        *,
        evidence_scope: EvidenceScope,
        proposal_evidence_ids: Sequence[str],
        rationale: str,
        criteria: Mapping[str, Any] | None = None,
    ) -> AgentProposal:
        """Create one agent proposal draft for central Planner arbitration."""
        registered = self._intents.get(intent.intent_id)
        if registered != intent:
            raise ProposalError("adoption intent was not created by this pool")
        if not self.registry.is_active(intent.adopter_agent_id):
            raise ProposalError("proposal agent is not active")
        try:
            evidence_ids = evidence_scope.validate("proposal_evidence_ids", proposal_evidence_ids)
        except EvidenceScopeError as exc:
            raise ProposalError(str(exc)) from exc
        reason = _require_text(rationale, "rationale")
        payload: dict[str, Any] = {
            "schema_version": PLANNER_SCHEMA_VERSION,
            "action": intent.action_type,
            "tournament_k": 1,
            "action_ref": intent.action_ref,
            "rationale": reason,
            "focus_evidence_ids": list(evidence_ids),
        }
        if intent.action_type == "IMPLEMENT_CANDIDATES":
            payload["tournament_k"] = intent.definition["tournament_k"]
        elif intent.action_type == "PROBE_DYNAMIC":
            payload["probe_k"] = intent.definition["probe_k"]

        proposal_digest = _hash16(
            {
                "version": POOL_VERSION,
                "run_id": self.run_id,
                "step": intent.step,
                "agent_id": intent.adopter_agent_id,
                "intent_id": intent.intent_id,
                "rationale": reason,
                "proposal_evidence_ids": evidence_ids,
                "criteria": criteria or {},
            }
        )
        proposal_id = f"prop-{proposal_digest}"
        payload["proposal_id"] = proposal_id
        existing = self._proposals.get(proposal_id)
        if existing is not None:
            return existing
        proposal = AgentProposal(
            proposal_id=proposal_id,
            step=intent.step,
            agent_id=intent.adopter_agent_id,
            intent_id=intent.intent_id,
            action_ref=intent.action_ref,
            creator_agent_id=intent.creator_agent_id,
            action_type=intent.action_type,
            definition=dict(intent.definition),
            planner_payload=payload,
            evidence_ids=evidence_ids,
            criteria=dict(criteria or {}),
        )
        self._proposals[proposal_id] = proposal
        self._proposal_order.append(proposal_id)
        return proposal

    # ---- authorization and execution events ------------------------------

    def record_authorization(
        self,
        proposal: AgentProposal,
        planner_decision: Mapping[str, Any],
        *,
        evidence_scope: EvidenceScope,
        stop_decision: PlannerStopDecision | None = None,
        authorization_evidence_ids: Sequence[str] = (),
    ) -> AuthorizedReuse:
        """Record an AuthorizedReuse after a strictly consistent Planner decision.

        CTAP does not authorize execution here.  It records the Planner's
        already-made authorization as a distinct durable-event DTO.
        """
        if stop_decision is not None and stop_decision.valid and stop_decision.step == proposal.step:
            raise PlannerStopError(
                f"PlannerStopDecision blocks step {proposal.step}: {stop_decision.reason}"
            )
        registered = self._proposals.get(proposal.proposal_id)
        if registered != proposal:
            raise AuthorizationError("proposal was not created by this pool")
        try:
            evidence_ids = evidence_scope.validate(
                "authorization_evidence_ids", authorization_evidence_ids
            )
        except EvidenceScopeError as exc:
            raise AuthorizationError(str(exc)) from exc
        decision = _canonical_mapping(planner_decision)

        if decision.get("action_ref") != proposal.action_ref:
            raise AuthorizationError("decision action_ref mismatch")
        if decision.get("proposal_id") != proposal.proposal_id:
            raise AuthorizationError("decision proposal_id mismatch")
        if decision.get("action") != proposal.action_type:
            raise AuthorizationError("decision action mismatch")
        if decision.get("authorization_adjustments"):
            raise AuthorizationError("authorization adjustments are not allowed in initial CTAP")

        try:
            focus = _tuple_of_str(
                decision.get("focus_evidence_ids", decision.get("evidence_ids", ())),
                "focus_evidence_ids",
            )
        except ActionPoolError as exc:
            raise AuthorizationError(str(exc)) from exc
        if sorted(focus) != sorted(proposal.evidence_ids):
            raise AuthorizationError("decision focus evidence differs from proposal evidence")

        if proposal.action_type == "IMPLEMENT_CANDIDATES":
            if decision.get("tournament_k") != proposal.definition["tournament_k"]:
                raise AuthorizationError("tournament_k mismatch")
        elif (
            proposal.action_type == "PROBE_DYNAMIC"
            and decision.get("probe_k") != proposal.definition["probe_k"]
        ):
            raise AuthorizationError("probe_k mismatch")

        instance = self.resolve(proposal.action_ref, run_id=self.run_id)
        if instance is None:
            raise AuthorizationError("authorized ref does not resolve in the current run")

        decision_ref = _require_text(
            decision.get("decision_ref")
            or decision.get("planner_decision_ref")
            or proposal.proposal_id,
            "decision_ref",
        )
        reuse_digest = _hash16(
            {
                "version": POOL_VERSION,
                "run_id": self.run_id,
                "proposal_id": proposal.proposal_id,
                "action_ref": proposal.action_ref,
                "decision_ref": decision_ref,
            }
        )
        reuse_id = f"reuse-{reuse_digest}"
        existing = self._authorized.get(reuse_id)
        if existing is not None:
            return existing
        reuse = AuthorizedReuse(
            reuse_id=reuse_id,
            proposal_id=proposal.proposal_id,
            step=proposal.step,
            action_ref=proposal.action_ref,
            creator_agent_id=instance.creator_agent_id,
            adopter_agent_id=proposal.agent_id,
            action_type=proposal.action_type,
            planner_decision_ref=decision_ref,
            evidence_ids=evidence_ids,
        )
        self._authorized[reuse_id] = reuse
        self._authorized_order.append(reuse_id)
        return reuse

    def record_execution(
        self,
        reuse: AuthorizedReuse,
        *,
        outcome: Mapping[str, Any],
        evidence_scope: EvidenceScope,
        execution_evidence_ids: Sequence[str],
        status: str = "ok",
    ) -> Execution:
        """Record an executor-reported Execution event; CTAP never executes."""
        registered = self._authorized.get(reuse.reuse_id)
        if registered != reuse:
            raise ExecutionError("AuthorizedReuse was not recorded by this pool")
        try:
            evidence_ids = evidence_scope.validate("execution_evidence_ids", execution_evidence_ids)
        except EvidenceScopeError as exc:
            raise ExecutionError(str(exc)) from exc
        status = _require_text(status, "status")
        execution_digest = _hash16(
            {
                "version": POOL_VERSION,
                "run_id": self.run_id,
                "reuse_id": reuse.reuse_id,
                "outcome": outcome,
                "status": status,
                "execution_evidence_ids": evidence_ids,
            }
        )
        execution_id = f"exec-{execution_digest}"
        existing = self._executions.get(execution_id)
        if existing is not None:
            return existing
        execution = Execution(
            execution_id=execution_id,
            reuse_id=reuse.reuse_id,
            action_ref=reuse.action_ref,
            step=reuse.step,
            status=status,
            outcome=_canonical_mapping(outcome),
            evidence_ids=evidence_ids,
        )
        self._executions[execution_id] = execution
        self._execution_order.append(execution_id)
        return execution

    # ---- read-only views --------------------------------------------------

    def instances(self) -> tuple[ActionInstance, ...]:
        return tuple(self._instances[ref] for ref in self._publication_order)

    def adoption_intents(self) -> tuple[AdoptionIntent, ...]:
        return tuple(self._intents[iid] for iid in self._intent_order)

    def proposals(self) -> tuple[AgentProposal, ...]:
        return tuple(self._proposals[pid] for pid in self._proposal_order)

    def authorized_reuses(self) -> tuple[AuthorizedReuse, ...]:
        return tuple(self._authorized[rid] for rid in self._authorized_order)

    def executions(self) -> tuple[Execution, ...]:
        return tuple(self._executions[eid] for eid in self._execution_order)
