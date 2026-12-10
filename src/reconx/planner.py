"""Stateful, budget-aware Non-Linear Multi-Agent Coordinator / Planner (Phase 2).

Replaces rigid linear round-robin loops in Coordinated Arm D with a closed-
vocabulary state machine that negotiates budgets, tool invocations, spec
refinement, multi-candidate tournament synthesis, and targeted compile repair:

Closed action vocabulary (``PLANNER_ACTIONS``):
  * ``INSPECT_STATIC``       - invoke sandboxed Static Binary Inspector (0 LLM calls)
  * ``PROBE_DYNAMIC``        - invoke Dynamic Probe Agent via ``run_observed`` (0 LLM calls)
  * ``REFINE_SPEC``          - invoke Tool-Assisted Spec Refiner (1 LLM call)
  * ``IMPLEMENT_CANDIDATES`` - dispatch $K \\ge 2$ Candidate Tournament ($K$ LLM calls)
  * ``REPAIR_COMPILE``       - targeted compiler-diagnostic repair (1 LLM call)
  * ``TERMINATE``            - stop on zero counterexamples, stagnation, or budget cap

Safety & termination invariants:
  * Hard step ceiling (``max_steps``) and wall-clock / call / execution budget guards.
  * Anti-cycle guard: identical non-terminal actions cannot repeat back-to-back
    without intervening state progress.
  * Stagnation guard: consecutive synthesis rounds without counterexample
    reduction or specification advancement trigger ``TERMINATE``.
  * Model-assisted planner JSON proposals are parsed with Phase 1 hardened fence
    unwrapping + strict schema validation, then adjudicated against
    ``allowed_actions(state)`` so malformed or illegal model proposals fail
    closed to the deterministic rule policy.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .action_pool import AgentProposal
from .prompts import (
    PLANNER_ACTIONS,
    PLANNER_OPTIONAL_KEYS,
    PLANNER_REQUIRED_KEYS,
    PLANNER_SCHEMA_VERSION,
    PLANNER_TOP_LEVEL_KEYS,
)

PLANNER_VERSION = "recon-planner-v1"

ACTION_INSPECT_STATIC = "INSPECT_STATIC"
ACTION_PROBE_DYNAMIC = "PROBE_DYNAMIC"
ACTION_REFINE_SPEC = "REFINE_SPEC"
ACTION_IMPLEMENT_CANDIDATES = "IMPLEMENT_CANDIDATES"
ACTION_REPAIR_COMPILE = "REPAIR_COMPILE"
ACTION_TERMINATE = "TERMINATE"

DEFAULT_TOURNAMENT_K = 2
DEFAULT_PROBE_BATCH_K = 3
DEFAULT_MAX_STEPS = 16
DEFAULT_MAX_STAGNANT_ROUNDS = 2

_FENCE_OPEN_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n", re.IGNORECASE)


def _parse_json_object_hardened(text: str | None) -> tuple[dict[str, Any] | None, str | None]:
    """Unwrap optional single benign markdown JSON fence and parse ONE raw JSON dict."""
    if text is None:
        return None, "empty planner reply"
    s = text.lstrip("\ufeff").strip()
    if not s:
        return None, "empty planner reply"
    if s.startswith("```"):
        m = _FENCE_OPEN_RE.match(s)
        if m is None:
            first_nl = s.find("\n")
            header = s if first_nl < 0 else s[:first_nl]
            tag = header[3:].strip()
            if tag and tag.lower() != "json":
                return None, f"unsupported markdown fence tag {tag!r}"
            return None, "unclosed or malformed markdown fence"
        tail = s[m.end() :]
        if not tail.endswith("```"):
            return None, "unclosed markdown fence"
        s = tail[:-3].strip()
        if not s:
            return None, "empty body inside markdown fence"
        if s.startswith("```"):
            return None, "nested markdown fences are rejected"
    if s[0] not in "{[":
        return None, "planner reply does not start with a JSON object"
    try:
        parsed = json.loads(s)
    except json.JSONDecodeError as exc:
        return None, f"malformed planner JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, "planner reply is not a JSON object"
    return parsed, None


@dataclass(frozen=True)
class PlannerState:
    step: int
    round_no: int
    calls_remaining: int
    oracle_execs_remaining: int
    cand_execs_remaining: int
    time_remaining_s: float
    static_inspected: bool
    probe_batches_run: int
    unprobed_pool_remaining: int
    has_spec: bool
    spec_version: int
    last_spec_state: str | None
    spec_updated_since_impl: bool
    new_evidence_since_spec: bool
    has_candidate: bool
    candidate_compiles: bool
    repair_attempts_this_round: int
    repair_attempts_max: int
    open_cex_count: int
    disclosed_cex_count: int
    refinement_pool_size: int
    dominant_failure_mode: str | None
    fault_count: int
    citable_evidence_ids: tuple[str, ...]
    action_history: tuple[str, ...]
    stagnant_rounds: int
    max_rounds: int
    max_steps: int = DEFAULT_MAX_STEPS
    max_stagnant_rounds: int = DEFAULT_MAX_STAGNANT_ROUNDS
    preferred_tournament_k: int = DEFAULT_TOURNAMENT_K
    preferred_probe_k: int = DEFAULT_PROBE_BATCH_K
    fuzz_probes_enabled: bool = False

    @property
    def last_action(self) -> str | None:
        return self.action_history[-1] if self.action_history else None

    @property
    def spec_confidence(self) -> float:
        """Deterministic confidence score in [0.0, 1.0] over current evidence."""
        if not self.has_spec:
            return 0.0
        base = 0.35
        if self.static_inspected:
            base += 0.05
        if self.probe_batches_run > 0:
            base += 0.05
        if not self.has_candidate:
            return round(min(0.55, base), 3)
        if not self.candidate_compiles:
            return round(max(0.1, base - 0.2), 3)
        denom = max(1, self.refinement_pool_size)
        pass_ratio = max(0.0, 1.0 - (self.open_cex_count / denom))
        fault_penalty = min(0.25, 0.08 * self.fault_count)
        score = 0.35 + 0.65 * pass_ratio - fault_penalty
        return round(max(0.0, min(1.0, score)), 3)

    def prompt_summary(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "round_no": self.round_no,
            "max_rounds": self.max_rounds,
            "calls_remaining": self.calls_remaining,
            "oracle_execs_remaining": self.oracle_execs_remaining,
            "cand_execs_remaining": self.cand_execs_remaining,
            "time_remaining_s": round(self.time_remaining_s, 1),
            "static_inspected": self.static_inspected,
            "probe_batches_run": self.probe_batches_run,
            "unprobed_pool_remaining": self.unprobed_pool_remaining,
            "has_spec": self.has_spec,
            "spec_version": self.spec_version,
            "spec_confidence": self.spec_confidence,
            "last_spec_state": self.last_spec_state,
            "spec_updated_since_impl": self.spec_updated_since_impl,
            "new_evidence_since_spec": self.new_evidence_since_spec,
            "has_candidate": self.has_candidate,
            "candidate_compiles": self.candidate_compiles,
            "repair_attempts_this_round": self.repair_attempts_this_round,
            "open_cex_count": self.open_cex_count,
            "dominant_failure_mode": self.dominant_failure_mode,
            "fault_count": self.fault_count,
            "stagnant_rounds": self.stagnant_rounds,
            "fuzz_probes_enabled": self.fuzz_probes_enabled,
            "recent_actions": list(self.action_history[-4:]),
        }


@dataclass(frozen=True)
class PlannerDecision:
    step: int
    action: str
    tournament_k: int
    probe_k: int
    source: str
    rationale: str
    confidence: float
    evidence_ids: tuple[str, ...]
    overridden_action: str | None = None
    override_reason: str | None = None
    action_ref: str | None = None
    proposal_id: str | None = None
    proposal_disposition: str = "NO_PROPOSAL"
    authorization_adjustments: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": PLANNER_VERSION,
            "step": self.step,
            "action": self.action,
            "tournament_k": self.tournament_k,
            "probe_k": self.probe_k,
            "source": self.source,
            "rationale": self.rationale,
            "confidence": self.confidence,
            "evidence_ids": list(self.evidence_ids),
            "overridden_action": self.overridden_action,
            "override_reason": self.override_reason,
            "action_ref": self.action_ref,
            "proposal_id": self.proposal_id,
            "proposal_disposition": self.proposal_disposition,
            "authorization_adjustments": list(self.authorization_adjustments),
        }


def _terminal_guard_reason(state: PlannerState) -> str | None:
    """Return a non-empty stop reason when hard termination invariants hold."""
    if state.step >= state.max_steps:
        return f"step_limit_reached: step {state.step} >= max_steps {state.max_steps}"
    if state.time_remaining_s <= 0:
        return "wall_clock_exhausted: no remaining wall-clock budget"
    if state.has_candidate and state.candidate_compiles and state.open_cex_count == 0:
        return "verified_zero_counterexamples: candidate matched all verification inputs"
    if state.stagnant_rounds >= state.max_stagnant_rounds:
        return (
            f"stagnation_guard: {state.stagnant_rounds} consecutive cycles without "
            "counterexample reduction or specification progress"
        )
    if (
        state.last_spec_state == "valid_no_change"
        and not state.spec_updated_since_impl
        and not state.new_evidence_since_spec
        and state.has_candidate
        and state.candidate_compiles
        and (state.unprobed_pool_remaining <= 0 or state.oracle_execs_remaining <= 0)
    ):
        return "diminishing_returns: specification unchanged and no unprobed inputs remain"
    return None


@dataclass(frozen=True)
class PlannerStopDecision:
    """Centralized termination decision, kept separate from CTAP proposals."""

    step: int
    reason: str
    valid: bool = True


def planner_stop_decision(state: PlannerState) -> PlannerStopDecision | None:
    """Return a valid stop decision when hard central termination guards hold."""
    reason = _terminal_guard_reason(state)
    if reason is None:
        return None
    return PlannerStopDecision(step=state.step, reason=reason)


def allowed_actions(state: PlannerState) -> tuple[str, ...]:
    """Compute the strict subset of legal actions at ``state`` (anti-cycle guarded)."""
    if _terminal_guard_reason(state) is not None:
        return (ACTION_TERMINATE,)

    last = state.last_action
    allowed: list[str] = []

    if not state.static_inspected and last != ACTION_INSPECT_STATIC:
        allowed.append(ACTION_INSPECT_STATIC)

    can_probe = (
        (state.unprobed_pool_remaining > 0 or state.fuzz_probes_enabled)
        and state.oracle_execs_remaining > 0
        and last != ACTION_PROBE_DYNAMIC
    )
    if can_probe:
        allowed.append(ACTION_PROBE_DYNAMIC)

    can_repair = (
        state.has_candidate
        and not state.candidate_compiles
        and state.repair_attempts_this_round < state.repair_attempts_max
        and state.calls_remaining >= 1
        and last != ACTION_REPAIR_COMPILE
    )
    if can_repair:
        allowed.append(ACTION_REPAIR_COMPILE)

    needs_spec = (
        not state.has_spec
        or state.new_evidence_since_spec
        or (state.has_candidate and not state.candidate_compiles and not can_repair)
    )
    if (
        needs_spec
        and state.calls_remaining >= 2
        and state.round_no < state.max_rounds
        and last != ACTION_REFINE_SPEC
    ):
        allowed.append(ACTION_REFINE_SPEC)

    can_impl = (
        state.has_spec
        and state.calls_remaining >= 1
        and state.cand_execs_remaining > 0
        and last != ACTION_IMPLEMENT_CANDIDATES
        and (
            not state.has_candidate
            or (state.spec_updated_since_impl and state.round_no <= state.max_rounds)
        )
    )
    if can_impl:
        allowed.append(ACTION_IMPLEMENT_CANDIDATES)

    allowed.append(ACTION_TERMINATE)
    return tuple(allowed)


def _negotiate_tournament_k(state: PlannerState, requested_k: int | None = None) -> int:
    want = requested_k if requested_k is not None else state.preferred_tournament_k
    want = max(1, min(4, want))
    # Reserve calls for future refinement when early in the run and call budget is tight,
    # while still running >=2 entrants whenever at least 2 calls and execs are available.
    if state.calls_remaining <= 1 or state.cand_execs_remaining <= 1:
        return 1
    return min(want, state.calls_remaining, state.cand_execs_remaining)


def _negotiate_probe_k(state: PlannerState) -> int:
    avail_pool = (
        state.unprobed_pool_remaining
        if state.unprobed_pool_remaining > 0
        else (state.preferred_probe_k if state.fuzz_probes_enabled else 0)
    )
    return max(
        1,
        min(
            state.preferred_probe_k,
            avail_pool,
            state.oracle_execs_remaining,
        ),
    )


def select_next_action(state: PlannerState) -> PlannerDecision:
    """Deterministic, budget-negotiating non-linear policy."""
    term_reason = _terminal_guard_reason(state)
    cited = tuple(sorted(state.citable_evidence_ids)[:4])
    conf = state.spec_confidence
    if term_reason is not None:
        return PlannerDecision(
            step=state.step,
            action=ACTION_TERMINATE,
            tournament_k=1,
            probe_k=0,
            source="rule",
            rationale=term_reason,
            confidence=conf,
            evidence_ids=cited,
        )

    legal = set(allowed_actions(state))

    # 1. Always inspect binary structure first (0 LLM calls).
    if ACTION_INSPECT_STATIC in legal and not state.static_inspected:
        return PlannerDecision(
            step=state.step,
            action=ACTION_INSPECT_STATIC,
            tournament_k=1,
            probe_k=0,
            source="rule",
            rationale="collect binary format, section, and redacted literal metadata before synthesis",
            confidence=conf,
            evidence_ids=cited,
        )

    # 2. Gather an initial boundary dynamic-probe batch before first spec when budget allows.
    if (
        not state.has_spec
        and state.probe_batches_run == 0
        and ACTION_PROBE_DYNAMIC in legal
    ):
        pk = _negotiate_probe_k(state)
        return PlannerDecision(
            step=state.step,
            action=ACTION_PROBE_DYNAMIC,
            tournament_k=1,
            probe_k=pk,
            source="rule",
            rationale=f"execute {pk} boundary runtime probes to ground initial specification",
            confidence=conf,
            evidence_ids=cited,
        )

    # 3. Synthesize initial specification once structural + initial probe evidence is ready.
    if not state.has_spec:
        if ACTION_REFINE_SPEC in legal:
            return PlannerDecision(
                step=state.step,
                action=ACTION_REFINE_SPEC,
                tournament_k=1,
                probe_k=0,
                source="rule",
                rationale="synthesize initial behavioral specification from oracle and tool evidence",
                confidence=conf,
                evidence_ids=cited,
            )
        return PlannerDecision(
            step=state.step,
            action=ACTION_TERMINATE,
            tournament_k=1,
            probe_k=0,
            source="rule",
            rationale="insufficient call budget remaining to both write specification and implement candidate",
            confidence=conf,
            evidence_ids=cited,
        )

    # 4. Non-linear compile-repair branch: repair a non-compiling candidate directly
    #    before spending an Analyst refinement turn.
    if state.has_candidate and not state.candidate_compiles:
        if ACTION_REPAIR_COMPILE in legal:
            return PlannerDecision(
                step=state.step,
                action=ACTION_REPAIR_COMPILE,
                tournament_k=1,
                probe_k=0,
                source="rule",
                rationale="candidate failed compilation; run targeted compiler-diagnostic repair",
                confidence=conf,
                evidence_ids=cited,
            )
        if ACTION_REFINE_SPEC in legal:
            return PlannerDecision(
                step=state.step,
                action=ACTION_REFINE_SPEC,
                tournament_k=1,
                probe_k=0,
                source="rule",
                rationale="compile repair exhausted; escalate compiler diagnostics to Analyst spec refiner",
                confidence=conf,
                evidence_ids=cited,
            )
        return PlannerDecision(
            step=state.step,
            action=ACTION_TERMINATE,
            tournament_k=1,
            probe_k=0,
            source="rule",
            rationale="candidate uncompilable and insufficient budget remains for repair or re-specification",
            confidence=conf,
            evidence_ids=cited,
        )

    # 5. Materialize any newly written or delta-updated specification via a tournament.
    if (not state.has_candidate or state.spec_updated_since_impl) and (
        ACTION_IMPLEMENT_CANDIDATES in legal
    ):
        tk = _negotiate_tournament_k(state)
        return PlannerDecision(
            step=state.step,
            action=ACTION_IMPLEMENT_CANDIDATES,
            tournament_k=tk,
            probe_k=0,
            source="rule",
            rationale=f"dispatch {tk}-entrant candidate tournament against current specification v{state.spec_version}",
            confidence=conf,
            evidence_ids=cited,
        )

    # 6. Non-linear failure-cluster branch: when open counterexamples remain and
    #    additional targeted probing can disambiguate failure clusters before
    #    refining the spec, probe first; otherwise refine the spec directly.
    if state.open_cex_count > 0:
        if (
            not state.new_evidence_since_spec
            and ACTION_PROBE_DYNAMIC in legal
        ):
            pk = _negotiate_probe_k(state)
            return PlannerDecision(
                step=state.step,
                action=ACTION_PROBE_DYNAMIC,
                tournament_k=1,
                probe_k=pk,
                source="rule",
                rationale=(
                    f"probe {pk} targeted inputs around failure cluster "
                    f"{state.dominant_failure_mode or 'mismatch'} before spec update"
                ),
                confidence=conf,
                evidence_ids=cited,
            )
        if (
            state.probe_batches_run <= state.round_no
            and state.dominant_failure_mode in ("exit_code_mismatch", "stdout_divergence")
            and ACTION_PROBE_DYNAMIC in legal
        ):
            pk = _negotiate_probe_k(state)
            return PlannerDecision(
                step=state.step,
                action=ACTION_PROBE_DYNAMIC,
                tournament_k=1,
                probe_k=pk,
                source="rule",
                rationale=(
                    f"collect {pk} discriminating dynamic probes for "
                    f"{state.dominant_failure_mode} cluster prior to delta refinement"
                ),
                confidence=conf,
                evidence_ids=cited,
            )
        if ACTION_REFINE_SPEC in legal:
            return PlannerDecision(
                step=state.step,
                action=ACTION_REFINE_SPEC,
                tournament_k=1,
                probe_k=0,
                source="rule",
                rationale=(
                    f"refine specification v{state.spec_version} to resolve "
                    f"{state.open_cex_count} open counterexample(s) "
                    f"(dominant={state.dominant_failure_mode})"
                ),
                confidence=conf,
                evidence_ids=cited,
            )
        if ACTION_IMPLEMENT_CANDIDATES in legal:
            tk = _negotiate_tournament_k(state)
            return PlannerDecision(
                step=state.step,
                action=ACTION_IMPLEMENT_CANDIDATES,
                tournament_k=tk,
                probe_k=0,
                source="rule",
                rationale=f"final-call {tk}-candidate synthesis with latest verified evidence",
                confidence=conf,
                evidence_ids=cited,
            )

    return PlannerDecision(
        step=state.step,
        action=ACTION_TERMINATE,
        tournament_k=1,
        probe_k=0,
        source="rule",
        rationale="no further productive action available within remaining budgets",
        confidence=conf,
        evidence_ids=cited,
    )


def parse_planner_reply(
    text: str | None,
    valid_evidence_ids: Iterable[str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Strictly parse and schema-validate a model's ``recon-plan-v1`` JSON reply."""
    parsed, err = _parse_json_object_hardened(text)
    if err is not None or parsed is None:
        return None, err or "unparseable planner reply"

    keys = set(parsed)
    missing = PLANNER_REQUIRED_KEYS - keys
    extra = keys - PLANNER_TOP_LEVEL_KEYS
    if missing or extra:
        return None, (
            f"invalid planner keys (missing={sorted(missing)}, "
            f"unexpected={sorted(extra)})"
        )
    for optional_key in PLANNER_OPTIONAL_KEYS & keys:
        value = parsed[optional_key]
        if optional_key in ("action_ref", "proposal_id"):
            if not isinstance(value, str) or not value:
                return None, f"{optional_key} must be a non-empty string"
        elif optional_key == "probe_k" and (
            isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 4)
        ):
            return None, f"probe_k must be an integer in [1, 4], got {value!r}"
    if parsed["schema_version"] != PLANNER_SCHEMA_VERSION:
        return None, (
            f"planner schema_version {parsed['schema_version']!r} != "
            f"{PLANNER_SCHEMA_VERSION!r}"
        )
    action = parsed["action"]
    if not isinstance(action, str) or action not in PLANNER_ACTIONS:
        return None, f"unknown planner action {action!r}"

    tk = parsed["tournament_k"]
    if not isinstance(tk, int) or isinstance(tk, bool) or not (1 <= tk <= 4):
        return None, f"tournament_k must be an integer in [1, 4], got {tk!r}"

    rationale = parsed["rationale"]
    if not isinstance(rationale, str) or not rationale.strip():
        return None, "planner rationale must be a non-empty string"

    focus_ids = parsed["focus_evidence_ids"]
    if not isinstance(focus_ids, list):
        return None, "focus_evidence_ids must be a list"
    known = set(valid_evidence_ids)
    for eid in focus_ids:
        if not isinstance(eid, str) or eid not in known:
            return None, f"unknown or non-citable focus_evidence_id {eid!r}"

    return parsed, None


def _guard_fallback(
    fallback: PlannerDecision,
    reason: str,
    *,
    overridden_action: str | None = None,
    disposition: str = "REJECTED_INVALID",
) -> PlannerDecision:
    return PlannerDecision(
        step=fallback.step,
        action=fallback.action,
        tournament_k=fallback.tournament_k,
        probe_k=fallback.probe_k,
        source="guard_override",
        rationale=fallback.rationale,
        confidence=fallback.confidence,
        evidence_ids=fallback.evidence_ids,
        overridden_action=overridden_action,
        override_reason=reason,
        action_ref=None,
        proposal_id=None,
        proposal_disposition=disposition,
        authorization_adjustments=(),
    )


def adjudicate_planner_step(
    state: PlannerState,
    model_reply: str | None = None,
    *,
    valid_action_refs: Iterable[str] | None = None,
    valid_proposal_ids: Iterable[str] | None = None,
    proposal_disposition: str = "NO_PROPOSAL",
) -> PlannerDecision:
    """Validate a planner proposal against hard safety/budget guards.

    Phase 3 supplies deterministic agent proposals as ``model_reply`` JSON; no
    additional model call is made. Optional ``action_ref`` / ``proposal_id``
    are accepted only when they resolve in the current-run sets. Invalid refs
    fail closed to the deterministic rule policy with a recorded override.
    """
    fallback = select_next_action(state)
    if model_reply is None:
        return fallback

    legal = set(allowed_actions(state))
    parsed, err = parse_planner_reply(model_reply, state.citable_evidence_ids)
    if err is not None or parsed is None:
        return _guard_fallback(
            fallback,
            err or "unparseable planner reply",
            disposition="REJECTED_INVALID",
        )

    action_ref = parsed.get("action_ref")
    proposal_id = parsed.get("proposal_id")
    if action_ref is not None:
        refs = set(valid_action_refs or ())
        if action_ref not in refs:
            return _guard_fallback(
                fallback,
                f"unknown or cross-run action_ref {action_ref!r}",
                disposition="REJECTED_INVALID",
            )
    if proposal_id is not None:
        ids = set(valid_proposal_ids or ())
        if proposal_id not in ids:
            return _guard_fallback(
                fallback,
                f"unknown proposal_id {proposal_id!r}",
                disposition="REJECTED_INVALID",
            )

    action = parsed["action"]
    if action not in legal:
        return _guard_fallback(
            fallback,
            f"action {action!r} disallowed by state/cycle guard (allowed={sorted(legal)})",
            overridden_action=action,
            disposition="REJECTED_INVALID",
        )

    tk = (
        _negotiate_tournament_k(state, parsed["tournament_k"])
        if action == ACTION_IMPLEMENT_CANDIDATES
        else 1
    )
    pk = 0
    if action == ACTION_PROBE_DYNAMIC:
        negotiated_pk = _negotiate_probe_k(state)
        pk = min(parsed.get("probe_k", negotiated_pk), negotiated_pk)
    cited = tuple(dict.fromkeys(parsed["focus_evidence_ids"])) or fallback.evidence_ids
    return PlannerDecision(
        step=state.step,
        action=action,
        tournament_k=tk,
        probe_k=pk,
        source="agent_validated" if proposal_id else "model_validated",
        rationale=parsed["rationale"].strip(),
        confidence=state.spec_confidence,
        evidence_ids=cited,
        action_ref=action_ref,
        proposal_id=proposal_id,
        proposal_disposition="ACCEPTED" if proposal_id else proposal_disposition,
        authorization_adjustments=(),
    )


@dataclass(frozen=True)
class ArbitrationOutcome:
    """Result of neutral deterministic CTAP proposal arbitration."""

    selected: AgentProposal | None
    dispositions: dict[str, str]
    rationale: str


def _criteria_float(criteria: dict[str, Any], key: str, default: float = 0.0) -> float:
    value = criteria.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def arbitrate_agent_proposals(
    proposals: Iterable[AgentProposal],
    legal_actions: Iterable[str],
) -> ArbitrationOutcome:
    """Neutral deterministic arbitration over declared proposal criteria.

    Ordering is score (higher), cost (lower), evidence count (higher),
    then proposal_id. Agent identity is never used as a priority signal.
    """
    legal = set(legal_actions)
    dispositions: dict[str, str] = {}
    eligible: list[AgentProposal] = []
    for proposal in proposals:
        if proposal.action_type == ACTION_TERMINATE or proposal.action_type not in legal:
            dispositions[proposal.proposal_id] = "REJECTED_INVALID"
        else:
            eligible.append(proposal)
    if not eligible:
        return ArbitrationOutcome(
            selected=None,
            dispositions=dispositions,
            rationale="no valid CTAP proposals under declared neutral criteria",
        )

    def key(proposal: AgentProposal) -> tuple[float, int, int, str]:
        criteria = proposal.criteria if isinstance(proposal.criteria, dict) else {}
        score = _criteria_float(criteria, "score", 0.0)
        cost_value = criteria.get("cost")
        cost = int(cost_value) if isinstance(cost_value, int) and not isinstance(cost_value, bool) else 10**9
        return (-score, cost, -len(proposal.evidence_ids), proposal.proposal_id)

    ordered = tuple(sorted(eligible, key=key))
    selected = ordered[0]
    criteria = selected.criteria if isinstance(selected.criteria, dict) else {}
    for proposal in eligible:
        dispositions[proposal.proposal_id] = (
            "ACCEPTED" if proposal.proposal_id == selected.proposal_id else "VALID_NOT_SELECTED"
        )
    rationale = (
        "neutral arbitration by declared criteria: "
        f"score={_criteria_float(criteria, 'score', 0.0)}, "
        f"cost={criteria.get('cost')}, evidence_count={len(selected.evidence_ids)}, "
        "tie_break=proposal_id; "
        f"valid_proposals={len(eligible)}, input_proposals={len(dispositions)}"
    )
    return ArbitrationOutcome(selected=selected, dispositions=dispositions, rationale=rationale)
