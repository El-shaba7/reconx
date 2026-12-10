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
import math
import re
from collections.abc import Callable, Mapping, Sequence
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
from .backend import BackendBase, ModelResponse
from .planner import (
    ACTION_IMPLEMENT_CANDIDATES,
    ACTION_INSPECT_STATIC,
    ACTION_PROBE_DYNAMIC,
    ACTION_REFINE_SPEC,
    ACTION_REPAIR_COMPILE,
)
from .tool_agents import _is_sensitive_string

AGENT_RUNTIME_VERSION = "recon-agent-runtime-v1"

AGENT_MODE_DETERMINISTIC = "deterministic"
AGENT_MODE_LLM = "llm"
AGENT_MODES: tuple[str, ...] = (AGENT_MODE_DETERMINISTIC, AGENT_MODE_LLM)


def normalize_agent_mode(mode: str | None) -> str:
    cleaned = (mode or AGENT_MODE_DETERMINISTIC).strip().lower()
    if cleaned not in AGENT_MODES:
        raise ValueError(
            f"unknown agent_mode {mode!r}; expected one of {AGENT_MODES}"
        )
    return cleaned


@dataclass(frozen=True)
class AgentBudgetPolicy:
    """Explicit bounded limits for Phase 3–5 agent participation and opt-in LLM caps."""

    max_generated_per_agent_per_step: int = 1
    max_published_per_agent_per_step: int = 1
    max_published_per_agent_per_run: int = 16
    max_evaluations_per_agent_per_step: int = 1
    max_selected_per_agent_per_step: int = 1
    max_adoptions_per_agent_per_run: int = 16
    max_instances_per_run: int = 80
    max_proposals_per_step: int = 5
    max_llm_calls_per_agent_per_step: int = 2
    max_llm_calls_per_agent_per_run: int = 2
    max_llm_tokens_per_agent_per_run: int = 24576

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
            "max_llm_calls_per_agent_per_step",
            "max_llm_calls_per_agent_per_run",
            "max_llm_tokens_per_agent_per_run",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")

    def as_dict(self) -> dict[str, int]:
        return {
            "max_generated_per_agent_per_step": self.max_generated_per_agent_per_step,
            "max_published_per_agent_per_step": self.max_published_per_agent_per_step,
            "max_published_per_agent_per_run": self.max_published_per_agent_per_run,
            "max_evaluations_per_agent_per_step": self.max_evaluations_per_agent_per_step,
            "max_selected_per_agent_per_step": self.max_selected_per_agent_per_step,
            "max_adoptions_per_agent_per_run": self.max_adoptions_per_agent_per_run,
            "max_instances_per_run": self.max_instances_per_run,
            "max_proposals_per_step": self.max_proposals_per_step,
            "max_llm_calls_per_agent_per_step": self.max_llm_calls_per_agent_per_step,
            "max_llm_calls_per_agent_per_run": self.max_llm_calls_per_agent_per_run,
            "max_llm_tokens_per_agent_per_run": self.max_llm_tokens_per_agent_per_run,
        }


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
class AgentLLMCallRecord:
    """Structured audit record for one per-agent LLM invocation."""

    seq: int
    step: int
    agent_id: AgentId
    call_kind: str  # "generate" | "evaluate"
    role: str
    messages: tuple[dict[str, str], ...]
    response: ModelResponse
    seed: int
    accepted_tokens: int
    raw_tokens: int
    status: str
    fallback_reason: str | None = None


_AGENT_FENCE_RE = re.compile(
    r"^```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE
)


def _parse_agent_json(raw: str | None) -> tuple[dict[str, Any] | None, str | None]:
    text = (raw or "").strip()
    if not text:
        return None, "empty_reply"
    fenced = _AGENT_FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        return None, "malformed_json"
    if not isinstance(parsed, dict):
        return None, "non_object_json"
    return parsed, None


def _sanitize_agent_text(value: Any, *, max_chars: int = 240, default: str = "") -> str:
    if not isinstance(value, str):
        return default
    cleaned = " ".join(value.strip().split())[:max_chars]
    if not cleaned or _is_sensitive_string(cleaned):
        return default
    return cleaned


def _validate_probe_hex_list(raw: Any, *, max_items: int = 4, max_bytes: int = 256) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip().lower().removeprefix("0x")
        if len(cleaned) % 2 != 0 or len(cleaned) > max_bytes * 2:
            continue
        try:
            decoded = bytes.fromhex(cleaned)
        except ValueError:
            continue
        norm = decoded.hex()
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
        if len(out) >= max_items:
            break
    return out


def _build_agent_generate_messages(
    obs: AgentObservation,
    action_type: str,
    base_definition: Mapping[str, Any],
    evidence_context: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    sys_msg = (
        "You are a specialist black-box binary analysis CTAP agent. "
        "Respond with ONE raw JSON object only (no markdown fences, no prose). "
        "Never invent evidence IDs or mention file paths."
    )
    ev_ctx = dict(evidence_context or {})
    user_payload = {
        "agent_id": obs.agent_id,
        "step": obs.step,
        "action_type": action_type,
        "base_definition": dict(base_definition),
        "state_summary": obs.state_summary,
        "citable_evidence_ids": list(obs.citable_evidence_ids[:12]),
        "sanitized_evidence": ev_ctx,
        "required_json_keys": {
            "hypothesis": "concise grounded behavioral/structural hypothesis string",
            "focus_evidence_ids": "subset of citable_evidence_ids",
            "probe_k": "optional positive integer (PROBE_DYNAMIC only)",
            "selection_reason": "optional short reason tag (PROBE_DYNAMIC only)",
            "probe_inputs_hex": "optional list of <=4 hex byte strings (PROBE_DYNAMIC only)",
            "tournament_k": "optional positive integer (IMPLEMENT_CANDIDATES only)",
        },
    }
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": json.dumps(user_payload, sort_keys=True)},
    ]


def _build_agent_evaluate_messages(
    obs: AgentObservation,
    eligible: Sequence[RankedCandidate],
) -> list[dict[str, str]]:
    sys_msg = (
        "You are a specialist CTAP agent evaluating visible pool actions. "
        "Respond with ONE raw JSON object only: "
        '{"preferred_action_ref": "<action_ref>", "utility_bonus": <float -5..15>, '
        '"rationale": "<short grounded reason>"}.'
    )
    visible = [
        {
            "action_ref": c.instance.action_ref,
            "action_type": c.instance.action_type,
            "creator_agent_id": c.instance.creator_agent_id,
            "deterministic_score": c.score,
            "cost": c.cost,
            "relevance": c.relevance,
            "definition": dict(c.instance.definition),
            "hypothesis": c.instance.context.get("llm_hypothesis")
            or c.instance.context.get("generation_note"),
        }
        for c in eligible[:8]
    ]
    user_payload = {
        "agent_id": obs.agent_id,
        "step": obs.step,
        "state_summary": obs.state_summary,
        "visible_pool_instances": visible,
    }
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": json.dumps(user_payload, sort_keys=True)},
    ]


def evaluate_pool_instance(
    policy: _DeterministicAgentPolicy,
    obs: AgentObservation,
    ranked: Sequence[RankedCandidate],
    *,
    llm_reply: Mapping[str, Any] | None = None,
    fallback_reason: str | None = None,
) -> tuple[RankedCandidate, dict[str, Any]] | None:
    """Evaluate visible CTAP pool instances with optional LLM semantic utility scoring.

    Deterministic freshness, legality, and ``ctap_enabled`` visibility filtering
    from ``pool.rank()`` remain authoritative; ``llm_reply`` can only select and
    score among already-eligible ``ranked`` instances, falling back cleanly to
    ``policy.evaluate`` on any schema mismatch or fallback condition.
    """
    priority = {
        action_type: idx for idx, action_type in enumerate(policy.action_priority)
    }
    eligible = [c for c in ranked if c.instance.action_type in priority]
    if not eligible:
        return None
    if llm_reply is None:
        det = policy.evaluate(obs, ranked)
        if det is None:
            return None
        cand, criteria = det
        enriched = {
            **criteria,
            "deterministic_score": cand.score,
            "llm_utility_bonus": 0.0,
            "evaluation_mode": (
                "deterministic_fallback" if fallback_reason else "deterministic"
            ),
        }
        if fallback_reason:
            enriched["fallback_reason"] = fallback_reason
        return cand, enriched

    by_ref = {c.instance.action_ref: c for c in eligible}
    pref_ref = llm_reply.get("preferred_action_ref")
    raw_bonus = llm_reply.get("utility_bonus", 0.0)
    if (
        not isinstance(pref_ref, str)
        or pref_ref not in by_ref
        or isinstance(raw_bonus, bool)
        or not isinstance(raw_bonus, (int, float))
        or not math.isfinite(float(raw_bonus))
    ):
        return evaluate_pool_instance(
            policy,
            obs,
            ranked,
            llm_reply=None,
            fallback_reason="invalid_evaluation_schema",
        )

    chosen = by_ref[pref_ref]
    bonus = round(max(-5.0, min(15.0, float(raw_bonus))), 6)
    combined_score = round(float(chosen.score) + bonus, 6)
    llm_rationale = _sanitize_agent_text(
        llm_reply.get("rationale"),
        max_chars=180,
        default="LLM semantic utility evaluation",
    )
    criteria = {
        "score": combined_score,
        "deterministic_score": chosen.score,
        "llm_utility_bonus": bonus,
        "cost": chosen.cost,
        "relevance": chosen.relevance,
        "redundant": chosen.redundant,
        "type_priority": priority[chosen.instance.action_type],
        "performance_status": chosen.performance_status,
        "evaluation_mode": "llm",
        "rationale": (
            f"{policy.agent_id} selected {chosen.instance.action_ref} "
            f"({chosen.instance.action_type}) via LLM pool evaluation: {llm_rationale}"
        ),
    }
    return chosen, criteria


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
    """Runs deterministic or opt-in LLM-backed agent policies against a CTAP pool."""

    def __init__(
        self,
        registry: AgentRegistry,
        policies: Sequence[_DeterministicAgentPolicy] | None = None,
        budget_policy: AgentBudgetPolicy | None = None,
        *,
        ctap_enabled: bool = True,
        agent_mode: str = AGENT_MODE_DETERMINISTIC,
        backend: BackendBase | None = None,
        run_seed: int = 0,
        on_llm_call: Callable[[AgentLLMCallRecord], None] | None = None,
    ) -> None:
        self.registry = registry
        self.policies = tuple(policies or default_policies())
        self.budget_policy = budget_policy or DEFAULT_AGENT_BUDGET_POLICY
        self.ctap_enabled = bool(ctap_enabled)
        self.agent_mode = normalize_agent_mode(agent_mode)
        self.backend = backend
        self.run_seed = int(run_seed)
        self.on_llm_call = on_llm_call
        known = {policy.agent_id for policy in self.policies}
        unknown = [aid for aid in known if aid not in registry.ids]
        if unknown:
            raise ValueError(f"policies reference unknown agent ids: {sorted(unknown)}")
        self._published_per_agent: dict[str, int] = {}
        self._adoptions_per_agent: dict[str, int] = {}
        self._llm_call_seq: int = 0
        self._llm_calls_per_agent: dict[str, int] = {aid: 0 for aid in registry.ids}
        self._llm_calls_per_agent_step: dict[tuple[int, str], int] = {}
        self._llm_prompt_tokens: dict[str, int] = {aid: 0 for aid in registry.ids}
        self._llm_completion_tokens: dict[str, int] = {aid: 0 for aid in registry.ids}
        self._llm_accepted_tokens: dict[str, int] = {aid: 0 for aid in registry.ids}
        self._llm_raw_tokens: dict[str, int] = {aid: 0 for aid in registry.ids}
        self._llm_fallbacks: dict[str, int] = {aid: 0 for aid in registry.ids}
        self._llm_token_exhausted: dict[str, bool] = {
            aid: False for aid in registry.ids
        }

    def llm_usage_summary(self) -> dict[str, Any]:
        per_agent: dict[str, dict[str, Any]] = {}
        for aid in self.registry.ids:
            per_agent[aid] = {
                "calls_used": self._llm_calls_per_agent.get(aid, 0),
                "prompt_tokens": self._llm_prompt_tokens.get(aid, 0),
                "completion_tokens": self._llm_completion_tokens.get(aid, 0),
                "accepted_tokens": self._llm_accepted_tokens.get(aid, 0),
                "raw_tokens_observed": self._llm_raw_tokens.get(aid, 0),
                "fallbacks": self._llm_fallbacks.get(aid, 0),
                "token_budget_exhausted": self._llm_token_exhausted.get(aid, False),
            }
        return {
            "agent_mode": self.agent_mode,
            "budget_policy": self.budget_policy.as_dict(),
            "total_calls": sum(v["calls_used"] for v in per_agent.values()),
            "total_prompt_tokens": sum(v["prompt_tokens"] for v in per_agent.values()),
            "total_completion_tokens": sum(
                v["completion_tokens"] for v in per_agent.values()
            ),
            "total_accepted_tokens": sum(
                v["accepted_tokens"] for v in per_agent.values()
            ),
            "total_raw_tokens_observed": sum(
                v["raw_tokens_observed"] for v in per_agent.values()
            ),
            "total_fallbacks": sum(v["fallbacks"] for v in per_agent.values()),
            "per_agent": per_agent,
        }

    def _invoke_agent_llm(
        self,
        *,
        step: int,
        agent_id: AgentId,
        call_kind: str,
        messages: Sequence[dict[str, str]],
    ) -> tuple[dict[str, Any] | None, str | None]:
        if self.agent_mode != AGENT_MODE_LLM:
            return None, None
        if self.backend is None:
            self._llm_fallbacks[agent_id] = self._llm_fallbacks.get(agent_id, 0) + 1
            return None, "no_backend_configured"

        step_calls = self._llm_calls_per_agent_step.get((step, agent_id), 0)
        run_calls = self._llm_calls_per_agent.get(agent_id, 0)
        used_tokens = self._llm_accepted_tokens.get(agent_id, 0)
        if (
            step_calls >= self.budget_policy.max_llm_calls_per_agent_per_step
            or run_calls >= self.budget_policy.max_llm_calls_per_agent_per_run
            or self._llm_token_exhausted.get(agent_id, False)
            or used_tokens >= self.budget_policy.max_llm_tokens_per_agent_per_run
        ):
            self._llm_fallbacks[agent_id] = self._llm_fallbacks.get(agent_id, 0) + 1
            return None, "agent_budget_exhausted"

        self._llm_call_seq += 1
        seq = self._llm_call_seq
        call_seed = self.run_seed + 10_000 + seq
        role = f"ctap_agent:{agent_id}:{call_kind}"
        msg_tuple = tuple({"role": str(m["role"]), "content": str(m["content"])} for m in messages)

        self._llm_calls_per_agent[agent_id] = run_calls + 1
        self._llm_calls_per_agent_step[(step, agent_id)] = step_calls + 1

        try:
            resp = self.backend.chat(msg_tuple, role=role, seed=call_seed)
        except Exception as exc:  # noqa: BLE001 - fail-safe agent fallback
            resp = ModelResponse(
                text="",
                ok=False,
                model=getattr(self.backend, "model_id", "unknown"),
                error=f"exception: {type(exc).__name__}",
                usage_available=False,
                http_attempts=1,
            )

        pt = int(resp.prompt_tokens or 0) if resp.usage_available else 0
        ct = int(resp.completion_tokens or 0) if resp.usage_available else 0
        raw_tok = pt + ct
        self._llm_raw_tokens[agent_id] = self._llm_raw_tokens.get(agent_id, 0) + raw_tok

        # Reject response fail-closed if accepting it would breach the per-agent
        # token cap, keeping accepted_tokens <= max_llm_tokens_per_agent_per_run.
        if used_tokens + raw_tok > self.budget_policy.max_llm_tokens_per_agent_per_run:
            self._llm_token_exhausted[agent_id] = True
            self._llm_fallbacks[agent_id] = self._llm_fallbacks.get(agent_id, 0) + 1
            rec = AgentLLMCallRecord(
                seq=seq,
                step=step,
                agent_id=agent_id,
                call_kind=call_kind,
                role=role,
                messages=msg_tuple,
                response=resp,
                seed=call_seed,
                accepted_tokens=0,
                raw_tokens=raw_tok,
                status="token_cap_fallback",
                fallback_reason="agent_token_budget_exceeded",
            )
            if self.on_llm_call is not None:
                self.on_llm_call(rec)
            return None, "agent_token_budget_exceeded"

        self._llm_prompt_tokens[agent_id] = self._llm_prompt_tokens.get(agent_id, 0) + pt
        self._llm_completion_tokens[agent_id] = (
            self._llm_completion_tokens.get(agent_id, 0) + ct
        )
        self._llm_accepted_tokens[agent_id] = used_tokens + raw_tok

        if not resp.ok:
            self._llm_fallbacks[agent_id] = self._llm_fallbacks.get(agent_id, 0) + 1
            rec = AgentLLMCallRecord(
                seq=seq,
                step=step,
                agent_id=agent_id,
                call_kind=call_kind,
                role=role,
                messages=msg_tuple,
                response=resp,
                seed=call_seed,
                accepted_tokens=raw_tok,
                raw_tokens=raw_tok,
                status="backend_error_fallback",
                fallback_reason="backend_error",
            )
            if self.on_llm_call is not None:
                self.on_llm_call(rec)
            return None, "backend_error"

        parsed, parse_err = _parse_agent_json(resp.text)
        if parsed is None:
            self._llm_fallbacks[agent_id] = self._llm_fallbacks.get(agent_id, 0) + 1
            rec = AgentLLMCallRecord(
                seq=seq,
                step=step,
                agent_id=agent_id,
                call_kind=call_kind,
                role=role,
                messages=msg_tuple,
                response=resp,
                seed=call_seed,
                accepted_tokens=raw_tok,
                raw_tokens=raw_tok,
                status="invalid_json_fallback",
                fallback_reason=parse_err or "malformed_json",
            )
            if self.on_llm_call is not None:
                self.on_llm_call(rec)
            return None, parse_err or "malformed_json"

        rec = AgentLLMCallRecord(
            seq=seq,
            step=step,
            agent_id=agent_id,
            call_kind=call_kind,
            role=role,
            messages=msg_tuple,
            response=resp,
            seed=call_seed,
            accepted_tokens=raw_tok,
            raw_tokens=raw_tok,
            status="ok",
            fallback_reason=None,
        )
        if self.on_llm_call is not None:
            self.on_llm_call(rec)
        return parsed, None

    def _generate_for_agent(
        self,
        policy: _DeterministicAgentPolicy,
        observed: AgentObservation,
        evidence_context: Mapping[str, Any] | None,
    ) -> tuple[GenerationEvent, ...]:
        if self.agent_mode != AGENT_MODE_LLM:
            return policy.generate(observed)

        legal = set(observed.legal_actions)
        base_drafts = [
            d
            for d in _draft_definitions(policy.agent_id, observed.state_summary)
            if d[0] in legal
        ]
        if not base_drafts:
            return ()

        citable_set = set(observed.citable_evidence_ids)
        events: list[GenerationEvent] = []
        for action_type, base_def, base_ctx, base_note in base_drafts:
            msgs = _build_agent_generate_messages(
                observed, action_type, base_def, evidence_context
            )
            parsed, fb_reason = self._invoke_agent_llm(
                step=observed.step,
                agent_id=policy.agent_id,
                call_kind="generate",
                messages=msgs,
            )
            if parsed is None:
                events.append(
                    GenerationEvent(
                        creator_agent_id=policy.agent_id,
                        action_type=action_type,
                        definition=dict(base_def),
                        context={
                            **base_ctx,
                            "agent_id": policy.agent_id,
                            "generation_note": base_note,
                            "generation_mode": "deterministic_fallback",
                            "fallback_reason": fb_reason or "fallback",
                        },
                        generated_at_step=observed.step,
                        state_version=observed.state_version,
                        state_fingerprint=material_state_fingerprint(
                            observed.state_summary
                        ),
                        validity_policy="step_window",
                        evidence_ids=tuple(observed.citable_evidence_ids[:2]),
                        provenance={
                            "version": AGENT_RUNTIME_VERSION,
                            "step": observed.step,
                            "mode": "deterministic_fallback",
                        },
                    )
                )
                continue

            raw_focus = parsed.get("focus_evidence_ids")
            valid_focus = (
                [
                    eid
                    for eid in dict.fromkeys(raw_focus)
                    if isinstance(eid, str) and eid in citable_set
                ][:4]
                if isinstance(raw_focus, list)
                else []
            )
            if not valid_focus:
                valid_focus = list(observed.citable_evidence_ids[:2])

            definition = dict(base_def)
            rich_ctx: dict[str, Any] = {
                **base_ctx,
                "agent_id": policy.agent_id,
                "generation_note": base_note,
                "generation_mode": "llm",
            }
            hyp = _sanitize_agent_text(
                parsed.get("hypothesis"), max_chars=240, default=base_note
            )
            rich_ctx["llm_hypothesis"] = hyp

            if action_type == ACTION_PROBE_DYNAMIC:
                max_pk = int(base_def["probe_k"])
                req_pk = parsed.get("probe_k")
                if (
                    isinstance(req_pk, int)
                    and not isinstance(req_pk, bool)
                    and req_pk >= 1
                ):
                    definition["probe_k"] = min(req_pk, max_pk)
                definition["focus_evidence_ids"] = list(valid_focus[:2])
                definition["selection_reason"] = _sanitize_agent_text(
                    parsed.get("selection_reason"),
                    max_chars=64,
                    default=str(base_def["selection_reason"]),
                )
                probe_hex = _validate_probe_hex_list(parsed.get("probe_inputs_hex"))
                if probe_hex:
                    rich_ctx["llm_probe_inputs_hex"] = probe_hex
            elif action_type == ACTION_REFINE_SPEC:
                definition["focus_evidence_ids"] = list(valid_focus[:2])
            elif action_type == ACTION_IMPLEMENT_CANDIDATES:
                max_tk = int(base_def["tournament_k"])
                req_tk = parsed.get("tournament_k")
                if (
                    isinstance(req_tk, int)
                    and not isinstance(req_tk, bool)
                    and req_tk >= 1
                ):
                    definition["tournament_k"] = min(req_tk, max_tk)

            events.append(
                GenerationEvent(
                    creator_agent_id=policy.agent_id,
                    action_type=action_type,
                    definition=definition,
                    context=rich_ctx,
                    generated_at_step=observed.step,
                    state_version=observed.state_version,
                    state_fingerprint=material_state_fingerprint(
                        observed.state_summary
                    ),
                    validity_policy="step_window",
                    evidence_ids=tuple(valid_focus[:2]),
                    provenance={
                        "version": AGENT_RUNTIME_VERSION,
                        "step": observed.step,
                        "mode": "llm",
                    },
                )
            )
        return tuple(events)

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
        evidence_context: Mapping[str, Any] | None = None,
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
            drafts = self._generate_for_agent(policy, observed, evidence_context)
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
            obs_eval = policy.observe(observation)
            if self.agent_mode == AGENT_MODE_LLM:
                priority_set = set(policy.action_priority)
                eligible_for_eval = [
                    c for c in ranked if c.instance.action_type in priority_set
                ]
                if eligible_for_eval:
                    eval_msgs = _build_agent_evaluate_messages(
                        obs_eval, eligible_for_eval
                    )
                    llm_eval, fb_reason = self._invoke_agent_llm(
                        step=step,
                        agent_id=agent_id,
                        call_kind="evaluate",
                        messages=eval_msgs,
                    )
                    selected = evaluate_pool_instance(
                        policy,
                        obs_eval,
                        ranked,
                        llm_reply=llm_eval,
                        fallback_reason=fb_reason,
                    )
                else:
                    selected = None
            else:
                selected = policy.evaluate(obs_eval, ranked)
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
