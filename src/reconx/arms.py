"""Experimental arms: A (direct one-shot), B (naive iterative),
C (ledger-mediated with Analyst/Implementer role separation).

Information boundaries (enforced here, asserted in tests):

* Arm A: initial examples -> Implementer -> candidate -> differential test.
  Counterexamples are recorded in the ledger for measurement but NEVER fed
  back.  Its round-0 prompt text is byte-identical to Arm B's.
* Arm B: same initial prompt, then counterexamples + current source handed
  directly to the same Implementer each round. No Analyst, no specification.
* Arm C: observations -> Evidence Ledger -> Analyst -> specification ->
  Implementer.  The Implementer sees only the specification, the current
  candidate and compiler errors - never the raw ledger, raw oracle
  transcripts, or counterexamples.

Budgets (model calls, rounds, wall clock, executions) are enforced in one
place and are identical across arms; differences in consumption are measured,
not equalised.

Terminal state (approved P4-OP policy).  Every run ends in exactly one of two
states, recorded in ``run_result.json`` as ``outcome``:

* ``SCORED``       - a candidate source was saved.  The terminal candidate is
  the last source saved in the highest round that saved any source, which is
  exactly what ``evaluate.py`` resolves from the same filenames.  A later
  model-call failure does not invalidate the run.  If the terminal candidate
  never compiled the held-out agreement is 0.0 by the pre-registered rule.
* ``NO_CANDIDATE`` - no source was ever saved (initial-stage truncation,
  transport failure, or budget exhaustion before any source).  The run takes
  the *predefined* primary agreement 0.0 and stays in the intention-to-treat
  denominator.

A truncated or failed model reply is never saved, so partial output can never
become a candidate or an artifact.  A model-call failure is never reclassified
as a compilation failure, and ``candidate_broken`` is never used to hide one.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from . import ALL_ARMS as ARMS
from . import PROMPT_VERSION
from .action_pool import ActionPool, ActionPoolError, BudgetContext, EvidenceScope
from .agent_runtime import (
    AGENT_MODE_DETERMINISTIC,
    AGENT_MODE_LLM,
    AgentBudgetPolicy,
    AgentLLMCallRecord,
    AgentRegistry,
    AgentRunner,
    normalize_agent_mode,
)
from .backend import BackendBase, ModelResponse
from .candidate import Candidate, compile_candidate, extract_c_source
from .config import ExperimentConfig
from .diff import Counterexample, diff_test, select_new
from .ledger import Ledger, LedgerInvariantError
from .observe import Observation
from .planner import (
    ACTION_IMPLEMENT_CANDIDATES,
    ACTION_INSPECT_STATIC,
    ACTION_PROBE_DYNAMIC,
    ACTION_REFINE_SPEC,
    ACTION_REPAIR_COMPILE,
    ACTION_TERMINATE,
    PlannerDecision,
    PlannerState,
    adjudicate_planner_step,
    allowed_actions,
    arbitrate_agent_proposals,
    planner_stop_decision,
    select_next_action,
)
from .prompts import (
    ANALYST_PROMPT_TOKEN_UPPER_BOUND,
    ANALYST_SYSTEM,
    COMPILE_EVENT_MAX_DIAGNOSTIC,
    IMPL_SYSTEM,
    PROMPT_BUDGET_ESTIMATE,
    analyst_user,
    compile_repair_user,
    estimate_token_upper_bound,
    impl_initial_user,
    impl_patch_user,
    impl_spec_user,
    impl_tournament_user,
    messages,
    select_analyst_evidence,
    tool_assisted_analyst_user,
)
from .provenance import run_block as provenance_run_block
from .targets import DEFAULT_BIN_DIR, TargetOracle
from .tool_agents import (
    TOOL_DIFF,
    TOOL_PROBE,
    TOOL_STATIC,
    analyze_counterexamples,
    inspect_static,
    run_deep_re_preanalysis,
    run_probes,
    select_probe_inputs,
)
from .tournament import (
    EVIDENCE_NONE,
    OUTCOME_ALL_FAILED_COMPILE,
    TournamentInfraError,
    evaluate_tournament,
    strategies_for_k,
)

# result statuses; ledger statuses map: ok/candidate_broken -> completed
RESULT_OK = "ok"
RESULT_BROKEN = "candidate_broken"
RESULT_BUDGET = "budget_exhausted"
RESULT_ERROR = "error"

# Terminal state of a run cell (P4-OP).  Exactly one of these is recorded in
# run_result.json as ``outcome``: SCORED means a candidate source was saved
# (its held-out agreement is measured, 0.0 if it never compiled);
# NO_CANDIDATE means no source was ever saved, so the run takes the
# predefined primary agreement 0.0 while remaining in the ITT denominator.
OUTCOME_SCORED = "SCORED"
OUTCOME_NO_CANDIDATE = "NO_CANDIDATE"

# failure categories recorded in run_result.json (``failure_category`` and
# ``technical_failure.category``).  ``candidate_broken`` is deliberately NOT
# a technical failure: it is a scored outcome (predefined 0.0).
CATEGORY_MODEL_CALL = "model_call"
CATEGORY_BUDGET = "budget_exhausted"
CATEGORY_INFRASTRUCTURE = "infrastructure"
CATEGORY_PROMPT_BUDGET = "prompt_budget"

# Raw provider replies are persisted (bounded) so protocol compliance can be
# audited from artifacts rather than inferred from a summary string.
RESPONSE_STORE_LIMIT = 65536


def _bounded(text: str | None) -> str:
    return (text or "")[:RESPONSE_STORE_LIMIT]


class BudgetExhausted(RuntimeError):
    pass


class ModelCallError(RuntimeError):
    pass


class _RoundAbort(RuntimeError):
    """Internal: abandon the run cleanly (status/failure already recorded)."""


class PromptBudgetExceeded(RuntimeError):
    """Fix C: the serialized prompt still exceeds the configured hard limit
    after deterministic evidence reduction. Distinct from model output
    truncation, which is a MODEL response property."""


@dataclass
class RunContext:
    config: ExperimentConfig
    ledger: Ledger
    backend: BackendBase
    oracle: TargetOracle
    target_id: str
    arm: str
    rep: int
    seed: int
    run_id: str
    out_dir: Path
    initial: list[bytes]
    refinement: list[bytes]
    cc: str = "gcc"
    # per-run oracle result cache (shared across diff rounds; the oracle
    # executes an input at most once per run, in every arm alike)
    oracle_cache: dict = field(default_factory=dict)
    # counters
    model_calls: int = 0
    http_attempts: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    usage_unavailable: int = 0
    cand_execs: int = 0
    compile_attempts: int = 0
    compile_failures: int = 0
    # bounded per-attempt compiler diagnostics (stderr truncated); persisted
    # in run_result.json so a compile failure is always explainable from the
    # run record alone (repair prompts already carry the full text)
    compile_diagnostics: list = field(default_factory=list)
    # structured record of the first failed model call (stage, round, call
    # type, finish_reason, usage); persisted in run_result.json so initial
    # vs. refinement truncation is distinguishable from the run record alone
    model_failure: dict | None = None
    # ordered record of every candidate source saved to disk, as
    # {round, tag, path}: the terminal candidate is the last save of the
    # highest round, which is exactly what evaluate.py resolves from the
    # same filenames (a later round is never saved once a round compiles,
    # so "last saved" == "highest tag rank" == evaluator choice)
    saved_sources: list = field(default_factory=list)
    # provenance of the code/compiler/runtime that produced this run
    # (source fingerprint, git state, preregistration hash)
    provenance: dict = field(default_factory=dict)
    # ---- Arm C architectural repairs ------------------------------------
    # Fix B: structured, non-behavioural compilation-failure events.
    compile_events: list = field(default_factory=list)
    compile_events_delivered: int = 0
    compile_events_recorded: set = field(default_factory=set)
    # Fix C: explicit specification state tracking.
    spec_version: int = 0
    spec_sha256: str | None = None
    last_spec_state: str | None = None
    spec_updates: list = field(default_factory=list)
    effective_spec: str = ""
    stop_reason: str | None = None
    # ---- Fix A/B/C accounting ------------------------------------------
    omitted_evidence: list = field(default_factory=list)
    prompt_budget_checks: list = field(default_factory=list)
    spec_deltas: list = field(default_factory=list)
    # ---- Phase 2 coordinated multi-agent accounting (Arm D) ------------
    tool_invocations: list = field(default_factory=list)
    planner_decisions: list = field(default_factory=list)
    tournaments: list = field(default_factory=list)
    # ---- Phase 3–6 CTAP runtime, ablation, LLM & deep RE controls (Arm D)
    ctap_enabled: bool = True
    fuzz_probes_enabled: bool = False
    deep_re: bool = False
    deep_re_cache_dir: Path | None = None
    deep_re_summary: dict | None = None
    agent_mode: str = AGENT_MODE_DETERMINISTIC
    agent_budget_policy: AgentBudgetPolicy | None = None
    agent_llm_usage: dict | None = None
    agent_llm_calls: list = field(default_factory=list)
    action_instances: list = field(default_factory=list)
    agent_proposals: list = field(default_factory=list)
    authorized_reuses: list = field(default_factory=list)
    executions: list = field(default_factory=list)
    # per-round compilation outcome of the round's terminal source
    round_compiles: dict = field(default_factory=dict)
    obs_seq: int = 0
    wall_start: float = field(default_factory=time.time)
    notes: list[str] = field(default_factory=list)
    # ---- optional ReconX Arena event journal (Phase 2) -------------------
    # A write-only sink. When None (the default, and every existing caller),
    # no event code runs and behavior is byte-for-byte unchanged.
    event_sink: Any = None
    last_candidate_event_id: str | None = None

    def emit_event(self, event_type: str, payload: dict | None = None,
                   *, round: int | None = None,
                   parent_event_id: str | None = None) -> str | None:
        """Emit one structured event; never raises into the experiment."""
        sink = self.event_sink
        if sink is None:
            return None
        try:
            return sink.emit(event_type, payload or {}, round=round,
                             parent_event_id=parent_event_id)
        except Exception:  # noqa: BLE001 - observability must not alter a run
            return None

    @property
    def budgets(self):
        return self.config.budgets

    @property
    def limits(self):
        return self.config.process

    def calls_left(self) -> bool:
        return self.model_calls < self.budgets.model_calls_max_per_run

    def time_left(self) -> bool:
        return (time.time() - self.wall_start) < self.budgets.wall_clock_max_s_per_run

    def oracle_budget_left(self) -> bool:
        return self.oracle.exec_count < self.budgets.oracle_exec_max_per_run

    def cand_budget_left(self) -> bool:
        return self.cand_execs < self.budgets.candidate_exec_max_per_run

    @property
    def prompts_dir(self) -> Path:
        return self.out_dir / "prompts"

    @property
    def candidates_dir(self) -> Path:
        return self.out_dir / "candidates"

    # --------------------------------------------------------------- helpers
    def save_prompt(self, seq: int, role: str, msgs: list[dict[str, str]],
                    response: ModelResponse, extra: dict[str, Any]) -> Path:
        self.prompts_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "prompt_version": PROMPT_VERSION,
            "role": role,
            "target": self.target_id,
            "arm": self.arm,
            "rep": self.rep,
            "seed": self.seed,
            "model": self.backend.model_id,
            "backend": self.backend.describe(),  # never contains secrets
            "messages": msgs,
            "response_error": response.error,
            "response_usage": response.usage_dict(),
            # raw provider reply, bounded; the ONLY ground truth for
            # protocol-compliance auditing (previously never persisted)
            "response_text": _bounded(response.text),
            "response_text_chars": len(response.text or ""),
            "response_text_truncated": len(response.text or "") > RESPONSE_STORE_LIMIT,
            "response_finish_reason": response.finish_reason,
            "response_model": response.response_model,
            "response_diagnostics": {
                "content_chars": response.content_chars,
                "reasoning_field_chars": response.reasoning_field_chars,
            },
            **extra,
        }
        path = self.prompts_dir / f"{seq:03d}_{role}.json"
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
        return path


def _model_call(ctx: RunContext, role: str, msgs: list[dict[str, str]],
                rnd: int, extra: dict[str, Any]) -> ModelResponse:
    if not ctx.calls_left():
        raise BudgetExhausted(
            f"model call budget ({ctx.budgets.model_calls_max_per_run}) exhausted")
    if not ctx.time_left():
        raise BudgetExhausted("wall-clock budget exhausted")
    seq = ctx.model_calls + 1
    seed = ctx.seed + seq
    requested_id = ctx.emit_event(
        "model.call.requested",
        {"role": role, "call_seq": seq, "round": rnd, "model": ctx.backend.model_id,
         "message_count": len(msgs),
         "prompt_chars": sum(len(str(m.get("content", ""))) for m in msgs),
         "extra": extra},
        round=rnd,
    )
    try:
        resp = ctx.backend.chat(msgs, role=role, seed=seed)
    except Exception as exc:  # preserve the original exception path
        ctx.emit_event(
            "model.call.failed",
            {"role": role, "call_seq": seq, "round": rnd,
             "error": f"{type(exc).__name__}: {exc}"},
            round=rnd, parent_event_id=requested_id,
        )
        raise
    ctx.emit_event(
        "model.call.completed",
        {"role": role, "call_seq": seq, "round": rnd, "ok": bool(resp.ok),
         "model": resp.model, "finish_reason": resp.finish_reason,
         "latency_ms": resp.latency_ms, "http_attempts": resp.http_attempts,
         "usage_available": resp.usage_available,
         "prompt_tokens": resp.prompt_tokens,
         "completion_tokens": resp.completion_tokens,
         "response_chars": len(resp.text or ""), "error": resp.error},
        round=rnd, parent_event_id=requested_id,
    )
    ctx.model_calls += 1
    ctx.http_attempts += resp.http_attempts
    if resp.usage_available:
        ctx.prompt_tokens = (ctx.prompt_tokens or 0) + (resp.prompt_tokens or 0)
        ctx.completion_tokens = (ctx.completion_tokens or 0) + (resp.completion_tokens or 0)
    else:
        ctx.usage_unavailable += 1
    path = ctx.save_prompt(seq, role, msgs, resp,
                           {"round": rnd, "call_seed": seed, **extra})
    ctx.ledger.record_model_call(
        run_id=ctx.run_id, role=role, round_no=rnd, prompt_path=str(path),
        model_id=resp.model, seed=seed, usage_available=resp.usage_available,
        prompt_tokens=resp.prompt_tokens, completion_tokens=resp.completion_tokens,
        http_attempts=resp.http_attempts, latency_ms=resp.latency_ms,
        status="ok" if resp.ok else "error", error=resp.error,
    )
    if not resp.ok:
        ctx.model_failure = {
            "stage": (extra or {}).get("phase"),
            "round": rnd,
            "call_type": role,
            "seq": seq,
            "finish_reason": resp.finish_reason,
            "content_chars": resp.content_chars,
            "completion_tokens": resp.completion_tokens,
            "prompt_tokens": resp.prompt_tokens,
            "reasoning_tokens": resp.reasoning_tokens,
            "usage_available": resp.usage_available,
            "error": resp.error,
            "prompt_path": str(path),
        }
        raise ModelCallError(f"model call failed: {resp.error}")
    return resp


def _save_candidate_source(ctx: RunContext, source: str, rnd: int, tag: str) -> None:
    ctx.candidates_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.candidates_dir / f"round{rnd}_{tag}.c"
    path.write_text(source, encoding="utf-8")
    rel = f"candidates/round{rnd}_{tag}.c"
    ctx.saved_sources.append({"round": rnd, "tag": tag, "path": rel})
    ctx.last_candidate_event_id = ctx.emit_event(
        "candidate.saved",
        {"round": rnd, "tag": tag, "path": rel,
         "sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
         "chars": len(source)},
        round=rnd,
    )
    # a freshly saved source is not yet known to compile; _build_candidate
    # promotes this to True only if the round's candidate really compiled
    ctx.round_compiles[rnd] = False


def _evidence_from_counterexample(cx: Counterexample) -> dict[str, Any]:
    """One oracle-verified counterexample, losslessly hex-encoded."""
    return {
        "kind": "counterexample",
        "evidence_id": cx.cex_id,
        "verified": True,          # the oracle was actually executed here
        "round": cx.round,
        "input": cx.input,
        "expected_stdout": cx.oracle_stdout,
        "expected_stderr": cx.oracle_stderr,
        "expected_exit": cx.oracle_exit,
        "actual_stdout": cx.cand_stdout,
        "actual_stderr": cx.cand_stderr,
        "actual_exit": cx.cand_exit,
        "fields": list(cx.fields),
    }


def _evidence_from_observation(obs: Mapping[str, Any]) -> dict[str, Any]:
    """One oracle-verified initial observation, losslessly hex-encoded."""
    return {
        "kind": "observation",
        "evidence_id": obs["obs_id"],
        "verified": True,
        "round": 0,
        "input": obs["input"],
        "expected_stdout": obs["stdout"],
        "expected_stderr": obs["stderr"],
        "expected_exit": obs["exit"],
    }


def _verified_evidence_for_c(initial_rows: list[dict],
                             disclosed_cexps: list[Counterexample]
                             ) -> list[dict[str, Any]]:
    """Deterministic verified-evidence selection for the Arm C Implementer.

    Policy (documented, deterministic, no randomness):
      1. counterexamples in REVERSE disclosure order (newest signal first);
      2. then initial oracle observations in ascending observation order.

    Only oracle-produced records are used.  Analyst claims are deliberately
    excluded, so an unverified claim can never reach the Implementer as an
    observed fact.  Bounding (item count, per-item and total size) is applied
    by ``prompts.verified_evidence_block``, which omits whole items and never
    truncates bytes mid-example.
    """
    items = [_evidence_from_counterexample(cx) for cx in reversed(disclosed_cexps)]
    items += [_evidence_from_observation(obs) for obs in initial_rows]
    return items


def _record_c_compile_events(ctx: RunContext, rnd: int, cand: Candidate | None,
                             previous_valid: bool) -> None:
    """Fix B: record each compile failure of this round as a ledger event.

    Called only from the Arm C path, so Arms A and B are untouched.  A compile
    failure is explicitly NOT behavioural evidence and never produces a
    counterexample.
    """
    diags = [d for d in ctx.compile_diagnostics if d.get("round") == rnd]
    fresh = [d for d in diags
             if (rnd, d.get("attempt")) not in ctx.compile_events_recorded]
    if not fresh and (cand is None or cand.ok):
        return
    for d in fresh:
        ctx.compile_events_recorded.add((rnd, d.get("attempt")))
        diagnostic = (d.get("stderr") or "")[:COMPILE_EVENT_MAX_DIAGNOSTIC]
        event = {
            "event_type": "compile_failure",
            "round": rnd,
            "candidate_id": f"{ctx.run_id}#round{rnd}",
            "spec_version": ctx.spec_version,
            "spec_sha256": ctx.spec_sha256,
            "compiler_exit": (cand.compiler_exit
                              if cand is not None and not cand.ok else None),
            "repair_attempt": d.get("attempt", 1),
            "previous_valid_candidate_available": bool(previous_valid),
            "diagnostic": diagnostic,
            "diagnostic_chars": len(diagnostic),
            "observed_behaviour": False,   # never behavioural evidence
        }
        ctx.compile_events.append(event)
        try:
            ctx.ledger.add_compile_event(
                run_id=ctx.run_id, event_type=event["event_type"],
                round_no=event["round"], candidate_id=event["candidate_id"],
                spec_version=event["spec_version"],
                spec_sha256=event["spec_sha256"],
                compiler_exit=event["compiler_exit"],
                repair_attempt=event["repair_attempt"],
                previous_valid_candidate_available=previous_valid,
                diagnostic=diagnostic)
        except (LedgerInvariantError, sqlite3.DatabaseError) as exc:
            # the ledger must never break a run; the event is also persisted
            # in run_result.json
            ctx.notes.append(f"compile event not persisted: {type(exc).__name__}")


def _apply_spec_update(ctx: RunContext, new_spec: str | None, rnd: int,
                       warn: str | None) -> str:
    """Fix C: classify the Analyst's specification update.

    The last valid specification is preserved as a fallback, but a parse
    failure is recorded instead of silently accepted, and an unchanged
    specification is detected instead of being counted as progress.
    """
    if new_spec:
        digest = hashlib.sha256(new_spec.encode("utf-8")).hexdigest()
        if digest == ctx.spec_sha256:
            state = "spec_unchanged"
        else:
            state = "spec_updated"
            ctx.spec_sha256 = digest
            ctx.spec_version += 1
            ctx.effective_spec = new_spec
    else:
        state = "spec_parse_failed"
        ctx.notes.append(
            f"analyst round {rnd}: no usable ## SPEC; keeping previous "
            f"specification (warning={warn})")
    ctx.spec_updates.append({
        "round": rnd, "state": state, "parse_warning": warn,
        "spec_version": ctx.spec_version, "spec_sha256": ctx.spec_sha256,
    })
    ctx.last_spec_state = state
    return state


def _parse_spec_delta(text: str) -> tuple[list | None, bool | None, str | None, str | None]:
    """Fix B: extract the structured delta from the Analyst's json block.

    Returns ``(ops, no_change, justification, error)``. ``ops`` is None when
    the block is absent or malformed and ``error`` explains why.
    """
    marker = "```json"
    idx = text.rfind(marker)
    if idx < 0:
        return None, None, None, "no ```json block in Analyst reply"
    end = text.find("```", idx + len(marker))
    blob = text[idx + len(marker):end] if end > idx else text[idx + len(marker):]
    try:
        parsed = json.loads(blob)
    except (json.JSONDecodeError, AttributeError) as exc:
        return None, None, None, f"delta JSON parse failed: {exc}"
    if not isinstance(parsed, dict):
        return None, None, None, "delta JSON is not an object"
    if "spec_delta" not in parsed:
        return None, None, None, "delta JSON has no 'spec_delta' field"
    ops = parsed.get("spec_delta")
    if not isinstance(ops, list):
        return None, None, None, "'spec_delta' is not a list"
    for op in ops:
        if not isinstance(op, dict):
            return None, None, None, "spec_delta contains a non-object op"
    no_change = parsed.get("no_change")
    if no_change is not None and not isinstance(no_change, bool):
        no_change = bool(no_change)
    just = parsed.get("justification")
    return ops, no_change, (str(just) if just is not None else None), None


def _record_spec_state(ctx: RunContext, state: str, rnd: int,
                       warning: str | None = None,
                       justification: str | None = None) -> str:
    ctx.spec_updates.append({
        "round": rnd, "state": state, "parse_warning": warning,
        "justification": justification,
        "spec_version": ctx.spec_version, "spec_sha256": ctx.spec_sha256})
    ctx.last_spec_state = state
    return state


def _apply_spec_delta(ctx: RunContext, ops: list | None,
                      no_change: bool | None, justification: str | None,
                      rnd: int, parse_error: str | None) -> str:
    """Fix B: validate then deterministically apply a structured spec delta.

    All ops are validated BEFORE any is applied (all-or-nothing); modify/retire
    anchors must occur EXACTLY ONCE so an unanchored edit cannot silently
    no-op; the last valid specification survives any failure; an empty or
    declared-no-change delta is recorded as ``spec_unchanged`` and never counts
    as refinement progress.
    """
    if parse_error is not None or ops is None:
        detail = parse_error or "no delta"
        ctx.notes.append(f"analyst round {rnd}: {detail}; keeping last valid spec")
        ctx.spec_deltas.append({
            "round": rnd, "applied": False, "ops": [], "errors": [detail],
            "justification": justification, "resulting_sha256": ctx.spec_sha256})
        return _record_spec_state(ctx, "delta_parse_failed", rnd, warning=detail,
                                  justification=justification)
    if not ops or no_change:
        ctx.spec_deltas.append({
            "round": rnd, "applied": False, "ops": ops or [], "no_change": True,
            "justification": justification, "resulting_sha256": ctx.spec_sha256})
        return _record_spec_state(ctx, "spec_unchanged", rnd,
                                  justification=justification)

    spec = ctx.effective_spec
    errors: list[str] = []
    for i, op in enumerate(ops):
        kind = op.get("op")
        if kind not in ("add", "modify", "retire"):
            errors.append(f"op[{i}] unknown op {kind!r}")
            continue
        if kind == "add":
            if not str(op.get("text") or "").strip():
                errors.append(f"op[{i}] add without text")
            continue
        anchor = str(op.get("match") or "")
        if not anchor:
            errors.append(f"op[{i}] {kind} without match anchor")
        elif spec.count(anchor) != 1:
            errors.append(
                f"op[{i}] {kind} anchor occurs {spec.count(anchor)}x "
                "(must be exactly 1)")
        if kind == "modify" and not str(op.get("replacement") or ""):
            errors.append(f"op[{i}] modify without replacement")
        if kind == "retire" and not str(op.get("reason") or "").strip():
            errors.append(f"op[{i}] retire without reason")
    if errors:
        detail = "; ".join(errors)
        ctx.notes.append(f"analyst round {rnd}: delta rejected ({detail}); "
                         "keeping last valid spec")
        ctx.spec_deltas.append({
            "round": rnd, "applied": False, "ops": ops, "errors": errors,
            "justification": justification, "resulting_sha256": ctx.spec_sha256})
        return _record_spec_state(ctx, "delta_invalid", rnd, warning=detail,
                                  justification=justification)

    new_spec = spec
    for op in ops:                      # deterministic, in listed order
        kind = op["op"]
        if kind == "add":
            new_spec = new_spec.rstrip() + "\n" + str(op["text"]).strip() + "\n"
        elif kind == "modify":
            new_spec = new_spec.replace(str(op["match"]),
                                        str(op["replacement"]), 1)
        else:
            new_spec = new_spec.replace(str(op["match"]), "", 1)
    if new_spec == spec:
        ctx.spec_deltas.append({
            "round": rnd, "applied": False, "ops": ops,
            "justification": justification, "resulting_sha256": ctx.spec_sha256})
        return _record_spec_state(ctx, "spec_unchanged", rnd,
                                  justification=justification)
    ctx.effective_spec = new_spec
    ctx.spec_sha256 = hashlib.sha256(new_spec.encode("utf-8")).hexdigest()
    ctx.spec_version += 1
    ctx.spec_deltas.append({
        "round": rnd, "applied": True, "ops": ops,
        "justification": justification, "resulting_sha256": ctx.spec_sha256,
        "resulting_spec": new_spec})
    return _record_spec_state(ctx, "spec_updated", rnd,
                              justification=justification)


_EVIDENCE_ID_KEYS = {"compile_events": ("candidate_id", "round"),
                     "counterexamples": ("cex_id", "obs_id"),
                     "observations": ("obs_id",),
                     "claims": ("claim_id",)}
_EVIDENCE_KINDS = {"compile_events": "compile_event",
                   "counterexamples": "counterexample",
                   "observations": "observation", "claims": "claim"}


def _guard_analyst_prompt(ctx: RunContext, rnd: int, *, observations, cexs,
                          claims, events, current_spec, spec_version,
                          spec_sha256, spec_state, is_initial: bool = False):
    """Fix C: bound the serialized Analyst prompt before every Analyst call.

    Deterministic reduction: the oldest item is dropped from the first
    non-empty evidence list in a fixed order (compile events, counterexamples,
    observations, claims) until the prompt fits. The specification, protocol
    instructions and provenance ids are never removed. An oversized prompt is
    never submitted; the call is stopped with a recorded budget failure.
    """
    sel, omitted = select_analyst_evidence(observations, cexs, claims, events)

    def _shown() -> set:
        return ({o["obs_id"] for o in sel.get("observations", []) if o.get("obs_id")}
                | {c["cex_id"] for c in sel.get("counterexamples", []) if c.get("cex_id")})

    def render() -> str:
        return analyst_user(
            [], [], [], is_initial=is_initial,
            compile_events=sel.get("compile_events") or None,
            spec_state=spec_state, current_spec=current_spec,
            spec_version=spec_version, spec_sha256=spec_sha256,
            selected=sel, omitted=omitted, citable_ids=_shown())

    prompt = render()
    size = estimate_token_upper_bound(prompt)
    steps = 0
    while size > ANALYST_PROMPT_TOKEN_UPPER_BOUND and steps < 12:
        steps += 1
        dropped = False
        for key in ("compile_events", "counterexamples", "observations", "claims"):
            bucket = sel.get(key)
            if bucket:
                item = bucket.pop(0)
                ident = next((str(item[k]) for k in _EVIDENCE_ID_KEYS[key]
                              if item.get(k) is not None), "?")
                omitted.append({"id": ident, "kind": _EVIDENCE_KINDS[key],
                                "reason": "prompt_budget_guard"})
                dropped = True
                break
        if not dropped:
            break
        prompt = render()
        size = estimate_token_upper_bound(prompt)
    shown_ids = _shown()
    ctx.prompt_budget_checks.append({
        "round": rnd, "estimate_method": PROMPT_BUDGET_ESTIMATE,
        "limit_upper_bound": ANALYST_PROMPT_TOKEN_UPPER_BOUND,
        "final_size_upper_bound": size, "reduction_steps": steps,
        "omitted_count": len(omitted), "evidence_ids_shown": sorted(shown_ids)})
    if size > ANALYST_PROMPT_TOKEN_UPPER_BOUND:
        raise PromptBudgetExceeded(
            f"analyst prompt upper-bound {size} exceeds limit "
            f"{ANALYST_PROMPT_TOKEN_UPPER_BOUND} after {steps} "
            "deterministic reduction step(s)")
    ctx.omitted_evidence.extend(omitted)
    return prompt, omitted, shown_ids


class _CAbort:
    """Internal sentinel: end the Arm C refinement round with a status."""

    def __init__(self, status, category, note):
        self.status = status
        self.category = category
        self.note = note


def _b_refinement_exchange(ctx: RunContext, rnd: int, selected, source,
                           candidate, compile_error, has_compile_error):
    """One Arm B refinement round (unchanged behaviour, extracted).

    Returns ``(candidate, compile_error, abort)``; ``abort`` is None to
    continue. Arm B is NOT modified by the Arm C repairs.
    """
    fb = [c.as_prompt_dict() for c in selected]
    user = impl_patch_user(source or "",
                           fb, compile_error if has_compile_error else None)
    try:
        resp = _model_call(ctx, "implementer", messages(IMPL_SYSTEM, user), rnd,
                           {"phase": "refinement", "arm": "B",
                            "cex_count": len(selected)})
    except BudgetExhausted as exc:
        return candidate, compile_error, _CAbort(RESULT_BUDGET, None, str(exc))
    except ModelCallError as exc:
        return candidate, compile_error, _CAbort(
            RESULT_ERROR, CATEGORY_MODEL_CALL, str(exc))
    new_src = extract_c_source(resp.text)
    if new_src is None:
        ctx.notes.append(f"round {rnd}: reply contained no code block")
    else:
        source = new_src
        _save_candidate_source(ctx, source, rnd, "patched")
    candidate, compile_error = _build_candidate(ctx, source, rnd, user)
    ctx.round_compiles[rnd] = bool(candidate is not None and candidate.ok)
    return candidate, compile_error, None


def _c_refinement_exchange(ctx: RunContext, rnd: int, initial_rows,
                           disclosed_cexps, selected, spec, source, candidate,
                           compile_error, has_compile_error):
    """One Arm C refinement round: guarded Analyst call -> delta -> Implementer.

    Returns ``(spec, source, candidate, compile_error, abort)``; ``abort`` is
    None to continue the loop.
    """
    spec = ctx.effective_spec
    pending_events = ctx.compile_events[ctx.compile_events_delivered:]
    # Fix A + C: bound the serialized evidence and enforce a hard pre-call
    # prompt budget before any Analyst request.
    try:
        user, _omitted, shown_ids = _guard_analyst_prompt(
            ctx, rnd, observations=initial_rows,
            cexs=[c.as_prompt_dict() for c in disclosed_cexps],
            claims=_claims_view(ctx), events=pending_events,
            current_spec=ctx.effective_spec, spec_version=ctx.spec_version,
            spec_sha256=ctx.spec_sha256, spec_state=ctx.last_spec_state)
    except PromptBudgetExceeded as exc:
        return spec, source, candidate, None, _CAbort(
            RESULT_ERROR, CATEGORY_PROMPT_BUDGET, str(exc))
    try:
        resp = _model_call(ctx, "analyst", messages(ANALYST_SYSTEM, user), rnd,
                           {"phase": "refinement_analysis", "arm": "C",
                            "new_cex_count": len(selected),
                            "compile_events_delivered": len(pending_events)})
    except BudgetExhausted as exc:
        return spec, source, candidate, None, _CAbort(RESULT_BUDGET, None, str(exc))
    except ModelCallError as exc:
        # Fail-closed: a failed Analyst call is never a spec update.
        ctx.spec_updates.append({
            "round": rnd, "state": "analyst_truncated", "parse_warning": None,
            "spec_version": ctx.spec_version, "spec_sha256": ctx.spec_sha256})
        return spec, source, candidate, None, _CAbort(
            RESULT_ERROR, CATEGORY_MODEL_CALL, str(exc))

    # Fix: these events have now been seen by the Analyst.
    ctx.compile_events_delivered = len(ctx.compile_events)
    # strict structural delta: parse -> validate -> atomic commit
    spec_state = _apply_delta_response(
        ctx, resp.text, rnd, shown_ids, resp.finish_reason)
    # Propagate the latest refined specification (not the stale Round-0 spec)
    # to the Implementer in this round and all subsequent rounds.
    spec = ctx.effective_spec
    # claims are still validated by the ledger (statuses + traceable ids)
    claims = _claims_from_strict_json(resp.text)
    _apply_claims(ctx, claims, rnd)
    # Fix C: no new evidence and no specification change means the round can
    # only repeat; stop instead of burning further calls.
    if spec_state == "valid_no_change" and not selected:
        ctx.stop_reason = ("no_new_information: specification unchanged and "
                           "no new counterexamples")
        ctx.notes.append(ctx.stop_reason)
        return spec, source, candidate, None, _CAbort(None, None, None)

    user = impl_spec_user(
        spec, source, compile_error if has_compile_error else None,
        verified_evidence=_verified_evidence_for_c(initial_rows, disclosed_cexps),
        spec_state=spec_state)
    try:
        resp = _model_call(ctx, "implementer", messages(IMPL_SYSTEM, user), rnd,
                           {"phase": "refinement", "arm": "C"})
    except BudgetExhausted as exc:
        return spec, source, candidate, None, _CAbort(RESULT_BUDGET, None, str(exc))
    except ModelCallError as exc:
        return spec, source, candidate, None, _CAbort(
            RESULT_ERROR, CATEGORY_MODEL_CALL, str(exc))

    new_src = extract_c_source(resp.text)
    if new_src is None:
        ctx.notes.append(f"round {rnd}: reply contained no code block")
    else:
        source = new_src
        _save_candidate_source(ctx, source, rnd, "spec")
    prev_cand_ok = candidate is not None and candidate.ok
    candidate, compile_error = _build_candidate(ctx, source, rnd, user)
    ctx.round_compiles[rnd] = bool(candidate is not None and candidate.ok)
    _record_c_compile_events(ctx, rnd, candidate, previous_valid=prev_cand_ok)
    return spec, source, candidate, compile_error, None


# ---- structural delta protocol: observable states (v5) --------------------
DELTA_STATES = (
    "valid_delta_applied", "valid_no_change", "invalid_json",
    "schema_validation_failed", "anchor_validation_failed",
    "evidence_validation_failed", "output_truncated",
    "prompt_budget_exceeded", "analyst_call_failed", "spec_written",
)


def _delta_state(ctx: RunContext, state: str, rnd: int, **extra) -> None:
    """Record one classified protocol outcome with full audit context."""
    entry = {"round": rnd, "state": state,
             "spec_version": ctx.spec_version,
             "spec_sha256_before": ctx.spec_sha256}
    entry.update(extra)
    ctx.spec_updates.append(entry)
    ctx.last_spec_state = state


_BENIGN_FENCE_OPEN_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n", re.IGNORECASE)


def _unwrap_benign_json_fence(text: str | None) -> tuple[str, str | None]:
    """Strip surrounding whitespace and at most one benign markdown JSON fence.

    Handles accidental `` ```json ... ``` `` or `` ``` ... ``` `` wrappers around
    an otherwise pure JSON reply without accepting leading/trailing prose,
    non-JSON fence language tags, unclosed fences, or multiple fenced blocks.
    """
    if text is None:
        return "", "empty response body"
    s = text.lstrip("\ufeff").strip()
    if not s:
        return "", "empty response body"
    if not s.startswith("```"):
        return s, None
    m = _BENIGN_FENCE_OPEN_RE.match(s)
    if m is None:
        first_nl = s.find("\n")
        header = s if first_nl < 0 else s[:first_nl]
        tag = header[3:].strip()
        if tag and tag.lower() != "json":
            return "", f"unsupported markdown fence tag {tag!r} (expected raw JSON)"
        return "", "unclosed or malformed markdown fence"
    body_and_close = s[m.end():]
    if not body_and_close.endswith("```"):
        return "", "unclosed markdown fence (trailing text or missing closing fence)"
    inner = body_and_close[:-3].strip()
    if not inner:
        return "", "empty response body inside markdown fence"
    return inner, None


def _parse_delta_strict(text: str) -> tuple[dict | None, str | None]:
    """Parse a refinement reply as ONE raw JSON object. Strict by design.

    Rejects: prose, markdown fences, leading/trailing text, multiple objects,
    non-object payloads, and malformed JSON. Never heuristically salvages.
    """
    if text is None or not text.strip():
        return None, "empty response body"
    s = text.strip()
    if s.startswith("```"):
        return None, "response was markdown-fenced (contract requires raw JSON)"
    if s[0] not in "{[":
        return None, "response does not start with a JSON object"
    try:
        parsed = json.loads(s)
    except json.JSONDecodeError as exc:
        return None, f"malformed JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, "response is not a JSON object"
    return parsed, None


def parse_delta_payload(text: str | None) -> tuple[dict | None, str | None]:
    """Parse a delta reply, stripping benign whitespace / single JSON fences.

    Unwraps surrounding whitespace or a single `` ```json ... ``` `` / `` ``` ... ``` ``
    fence, then enforces strict single-object JSON parsing (no prose, no
    nested/multiple fences, no malformed JSON).
    """
    unwrapped, uerr = _unwrap_benign_json_fence(text)
    if uerr is not None:
        return None, uerr
    return _parse_delta_strict(unwrapped)


def _validate_delta(parsed: dict, spec: str,
                    known_evidence_ids: set[str]
                    ) -> tuple[Any, Any, Any, str, Any]:
    """Validate a parsed delta. Returns (ops, no_change, justification, state, error).

    ``state`` is the classified failure state, or "" on success. Nothing is
    applied here: validation is complete before any mutation (atomicity).
    """
    from .prompts import DELTA_OPS, DELTA_SCHEMA_VERSION, DELTA_TOP_LEVEL_KEYS

    keys = set(parsed)
    missing = DELTA_TOP_LEVEL_KEYS - keys
    extra = keys - DELTA_TOP_LEVEL_KEYS
    if missing or extra:
        return None, None, None, "schema_validation_failed", (
            f"top-level keys invalid (missing={sorted(missing)}, "
            f"unexpected={sorted(extra)})")
    if parsed["schema_version"] != DELTA_SCHEMA_VERSION:
        return None, None, None, "schema_validation_failed", (
            f"schema_version {parsed['schema_version']!r} != {DELTA_SCHEMA_VERSION!r}")
    ops = parsed["spec_delta"]
    no_change = parsed["no_change"]
    just = parsed["justification"]
    ev_ids = parsed["evidence_ids"]
    if not isinstance(ops, list):
        return None, None, None, "schema_validation_failed", "spec_delta is not a list"
    if not isinstance(no_change, bool):
        return None, None, None, "schema_validation_failed", "no_change is not a bool"
    if not isinstance(just, str) or not just.strip():
        return None, None, None, "schema_validation_failed", "justification is empty"
    if not isinstance(ev_ids, list):
        return None, None, None, "evidence_validation_failed", (
            "evidence_ids is not a list")
    for e in ev_ids:
        if not isinstance(e, str) or e not in known_evidence_ids:
            return None, None, None, "evidence_validation_failed", (
                f"non-citable or unknown evidence id {e!r} (not in the "
                f"CITABLE EVIDENCE IDS list for this call; oracle "
                f"cross-references, compilation-failure candidate ids and "
                f"ids omitted by bounded selection are all NOT citable)")
    if no_change and ops:
        return None, None, None, "schema_validation_failed", (
            "ambiguous payload: no_change=true with a non-empty spec_delta")
    # v6: an empty citation list is admissible ONLY for a pure no-change reply,
    # which cannot mutate the specification. Any delta operation must cite at
    # least one citable id, so validation is not weakened where it matters.
    if not ev_ids and ops:
        return None, None, None, "evidence_validation_failed", (
            "a spec_delta operation requires at least one citable evidence id")
    if not no_change and not ops:
        return None, None, None, "schema_validation_failed", (
            "empty spec_delta without no_change=true")
    for i, op in enumerate(ops):
        if not isinstance(op, dict):
            return None, None, None, "schema_validation_failed", (
                f"op[{i}] is not an object")
        kind = op.get("op")
        if kind not in DELTA_OPS:
            return None, None, None, "schema_validation_failed", (
                f"op[{i}] unknown operation {kind!r}")
        if kind == "add":
            if set(op) != {"op", "text"}:
                return None, None, None, "schema_validation_failed", (
                    f"op[{i}] add must have exactly op,text")
            if not isinstance(op["text"], str):
                return None, None, None, "schema_validation_failed", (
                    f"op[{i}] add text is not a string")
            if not op["text"].strip():
                return None, None, None, "schema_validation_failed", (
                    f"op[{i}] add text is empty")
            continue
        required = {"op", "match", "replacement"} if kind == "modify" else \
            {"op", "match", "reason"}
        if set(op) != required:
            return None, None, None, "schema_validation_failed", (
                f"op[{i}] {kind} must have exactly {sorted(required)}")
        anchor = op["match"]
        if not isinstance(anchor, str):
            return None, None, None, "schema_validation_failed", (
                f"op[{i}] {kind} match is not a string")
        if not anchor:
            return None, None, None, "anchor_validation_failed", (
                f"op[{i}] {kind} has an empty anchor")
        if spec.count(anchor) != 1:
            return None, None, None, "anchor_validation_failed", (
                f"op[{i}] {kind} anchor occurs {spec.count(anchor)}x (must be 1)")
        if kind == "modify":
            if not isinstance(op["replacement"], str):
                return None, None, None, "schema_validation_failed", (
                    f"op[{i}] modify replacement is not a string")
            if not op["replacement"]:
                return None, None, None, "schema_validation_failed", (
                    f"op[{i}] modify replacement is empty")
        if kind == "retire":
            if not isinstance(op["reason"], str):
                return None, None, None, "schema_validation_failed", (
                    f"op[{i}] retire reason is not a string")
            if not op["reason"].strip():
                return None, None, None, "schema_validation_failed", (
                    f"op[{i}] retire reason is empty")
    return ops, no_change, just, "", None


def _commit_delta(ctx: RunContext, ops: list, rnd: int, justification: str,
                  raw_text: str) -> str:
    """Atomically apply a fully validated delta and record the outcome."""
    spec = ctx.effective_spec
    new_spec = spec
    for op in ops:
        if op["op"] == "add":
            new_spec = new_spec.rstrip() + "\n" + op["text"].strip() + "\n"
        elif op["op"] == "modify":
            new_spec = new_spec.replace(op["match"], op["replacement"], 1)
        else:
            new_spec = new_spec.replace(op["match"], "", 1)
    if new_spec == spec:
        ctx.spec_deltas.append({"round": rnd, "applied": False, "ops": ops,
                                "justification": justification,
                                "raw_response": raw_text[:RESPONSE_STORE_LIMIT],
                                "resulting_sha256": ctx.spec_sha256})
        _delta_state(ctx, "valid_no_change", rnd, justification=justification)
        return "valid_no_change"
    ctx.effective_spec = new_spec
    ctx.spec_sha256 = hashlib.sha256(new_spec.encode("utf-8")).hexdigest()
    ctx.spec_version += 1
    ctx.spec_deltas.append({"round": rnd, "applied": True, "ops": ops,
                            "justification": justification,
                            "raw_response": raw_text[:RESPONSE_STORE_LIMIT],
                            "resulting_sha256": ctx.spec_sha256,
                            "resulting_spec": new_spec})
    _delta_state(ctx, "valid_delta_applied", rnd, justification=justification,
                 spec_sha256_after=ctx.spec_sha256)
    return "valid_delta_applied"


def _apply_delta_response(ctx: RunContext, text: str, rnd: int,
                          known_evidence_ids: set[str],
                          finish_reason: str | None) -> str:
    """Full strict pipeline: parse -> validate -> atomically commit."""
    if finish_reason == "length":
        _delta_state(ctx, "output_truncated", rnd,
                     error="response hit the output-token cap",
                     raw_response=_bounded(text))
        ctx.notes.append(f"analyst round {rnd}: output truncated; spec unchanged")
        return "output_truncated"
    parsed, perr = parse_delta_payload(text)
    if perr is not None or parsed is None:
        _delta_state(ctx, "invalid_json", rnd, error=perr or "unparseable",
                     raw_response=_bounded(text),
                     allowed_evidence_ids=sorted(known_evidence_ids),
                     cited_evidence_ids=[], failure_reason="unparseable_reply")
        ctx.notes.append(f"analyst round {rnd}: invalid JSON ({perr}); "
                         "keeping last valid spec")
        return "invalid_json"
    ops, no_change, just, state, err = _validate_delta(
        parsed, ctx.effective_spec, known_evidence_ids)
    if state:
        _delta_state(ctx, state, rnd, error=err, proposed_delta=parsed,
                     raw_response=_bounded(text),
                     allowed_evidence_ids=sorted(known_evidence_ids),
                     cited_evidence_ids=_cited_ids(parsed),
                     failure_reason=_failure_reason(state))
        ctx.notes.append(f"analyst round {rnd}: delta rejected ({err}); "
                         "keeping last valid spec")
        return state
    if no_change or not ops:
        ctx.spec_deltas.append({"round": rnd, "applied": False, "ops": ops,
                                "justification": just or "",
                                "raw_response": _bounded(text),
                                "resulting_sha256": ctx.spec_sha256})
        _delta_state(ctx, "valid_no_change", rnd, justification=just)
        return "valid_no_change"
    return _commit_delta(ctx, ops, rnd, just, _bounded(text))


def _claims_from_strict_json(text: str) -> list:
    """Extract an optional 'claims' array from the strict delta object.

    The v5 contract fixes the top-level key set, so a compliant reply has no
    claims array; any array present is still validated by the ledger before it
    can influence anything, and an unparseable reply yields no claims at all.
    """
    parsed, err = parse_delta_payload(text)
    if err is not None or not isinstance(parsed, dict):
        return []
    raw = parsed.get("claims")
    if isinstance(raw, list):
        return [c for c in raw if isinstance(c, dict)]
    return []


def _cited_ids(parsed: dict) -> list:
    """Extract the model's cited ids, for audit, without trusting them."""
    ids = parsed.get("evidence_ids") if isinstance(parsed, dict) else None
    return [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []


def _failure_reason(state: str) -> str:
    """Stable machine-readable reason code for a rejected delta."""
    return {
        "schema_validation_failed": "delta_shape_violation",
        "anchor_validation_failed": "anchor_not_unique_verbatim",
        "evidence_validation_failed": "citation_not_in_citable_set",
    }.get(state, "unclassified")


def _terminal_candidate(ctx: RunContext) -> dict[str, Any]:
    """Resolve the run's terminal candidate from what was actually saved.

    The terminal candidate is the last source saved in the highest round for
    which any source was saved.  Truncated/absent model output is never saved,
    so partial output can never become an artifact or a candidate.
    """
    if not ctx.saved_sources:
        return {"present": False, "round": None, "tag": None,
                "compiles": False, "path": None,
                "n_saved_sources": 0, "n_rounds_saved": 0}
    top = max(s["round"] for s in ctx.saved_sources)
    last = [s for s in ctx.saved_sources if s["round"] == top][-1]
    return {"present": True, "round": top, "tag": last["tag"],
            "compiles": bool(ctx.round_compiles.get(top, False)),
            "path": last["path"],
            "n_saved_sources": len(ctx.saved_sources),
            "n_rounds_saved": len({s["round"] for s in ctx.saved_sources})}


def _build_candidate(ctx: RunContext, source: str | None, rnd: int,
                     first_user_msg: str) -> tuple[Candidate | None, str | None]:
    """Compile with the identical repair policy in every arm.

    Repairs receive ONLY the compiler error appended to the arm's own current
    user message (no new oracle information) and are charged to the model-call
    budget.  Returns (candidate, compile_error).
    """
    compile_error: str | None = None
    for attempt in range(_repair_max(ctx) + 1):
        if source is None:
            return None, compile_error or "no source extracted from model reply"
        cand = compile_candidate(source, ctx.candidates_dir / f"round{rnd}",
                                 cc=ctx.cc)
        if cand.infra_error:
            raise RuntimeError(cand.compile_stderr)
        ctx.compile_attempts += 1
        ctx.emit_event(
            "candidate.compiled",
            {"round": rnd, "attempt": attempt + 1, "ok": bool(cand.ok),
             "compiler_exit": cand.compiler_exit,
             "infra_error": bool(cand.infra_error),
             "failure_kind": cand.failure_kind,
             "stderr": (cand.compile_stderr or "")[:1000]},
            round=rnd, parent_event_id=ctx.last_candidate_event_id,
        )
        if cand.ok:
            return cand, None
        ctx.compile_failures += 1
        compile_error = cand.compile_stderr
        ctx.compile_diagnostics.append({
            "round": rnd, "attempt": attempt + 1,
            "stderr": (compile_error or "")[:500],
        })
        if attempt >= _repair_max(ctx):
            return cand, compile_error
        repair_msgs = messages(IMPL_SYSTEM,
                               compile_repair_user(first_user_msg, compile_error))
        # A failed repair call must stay identifiable as a model-call (or
        # budget) failure.  Swallowing it here used to reclassify endpoint
        # truncation as candidate_broken with failure_category=None.
        try:
            resp = _model_call(ctx, "implementer_repair", repair_msgs, rnd,
                               {"repair": attempt + 1,
                                "feedback": "compile-error-only (identical in all arms)"})
        except (BudgetExhausted, ModelCallError) as exc:
            ctx.notes.append(str(exc))
            raise
        new_source = extract_c_source(resp.text)
        if new_source is None:
            ctx.notes.append("repair reply contained no code block")
            return cand, compile_error
        source = new_source
        _save_candidate_source(ctx, source, rnd, f"repair{attempt + 1}")
    return None, compile_error  # pragma: no cover


def _repair_max(ctx: RunContext) -> int:
    return int(ctx.budgets.compile_repair_attempts)


def _record_counterexamples(ctx: RunContext, cexps: list[Counterexample],
                            rnd: int, recorded: dict[str, str]) -> list[Counterexample]:
    """Persist counterexamples (append-only, stable ids, deduped by input)."""
    out: list[Counterexample] = []
    for cx in cexps:
        key = cx.input.hex()
        if key in recorded:
            cx.cex_id = recorded[key]
        else:
            cx.cex_id = f"{ctx.run_id}#cex{len(recorded):03d}"
            recorded[key] = cx.cex_id
            ctx.ledger.add_counterexample(
                run_id=ctx.run_id, target_id=ctx.target_id, round_no=rnd,
                input_bytes=cx.input, oracle_obs=cx.oracle_observation(),
                cand_obs=cx.cand_observation(), fields=cx.fields,
                cex_id=cx.cex_id,
            )
            _save_counterexample(ctx, cx)
            ctx.emit_event(
                "counterexample.recorded",
                {"cex_id": cx.cex_id, "round": rnd,
                 "input_hex": cx.input.hex(), "fields": list(cx.fields),
                 "recurring": bool(cx.recurring)},
                round=rnd,
            )
        cx.round = rnd
        out.append(cx)
    return out


def _save_counterexample(ctx: RunContext, cx: Counterexample) -> None:
    d = ctx.out_dir / "counterexamples"
    d.mkdir(parents=True, exist_ok=True)
    base = cx.cex_id.replace("/", "_").replace("#", "_")
    (d / f"{base}.input").write_bytes(cx.input)
    (d / f"{base}.json").write_text(json.dumps({
        "cex_id": cx.cex_id, "round": cx.round, "fields": list(cx.fields),
        "input_hex": cx.input.hex(),
        "oracle": {"stdout_hex": cx.oracle_stdout.hex(),
                   "stderr_hex": cx.oracle_stderr.hex(),
                   "exit": cx.oracle_exit},
        "candidate": {"stdout_hex": cx.cand_stdout.hex(),
                      "stderr_hex": cx.cand_stderr.hex(),
                      "exit": cx.cand_exit},
        "recurring": cx.recurring,
    }, indent=2), encoding="utf-8")


def _obs_row(obs_id: str, obs: Observation, inp: bytes) -> dict[str, Any]:
    return {"obs_id": obs_id, "input": inp, "stdout": obs.stdout,
            "stderr": obs.stderr, "exit": obs.exit_code}


def _parse_analyst_reply(text: str) -> tuple[str | None, list[dict[str, Any]], str | None]:
    """Return (spec, claims_list, parse_warning)."""
    warning = None
    spec = None
    claims: list[dict[str, Any]] = []
    json_block = None
    marker = "```json"
    idx = text.rfind(marker)
    if idx >= 0:
        end = text.find("```", idx + len(marker))
        json_block = text[idx + len(marker):end] if end > idx else text[idx + len(marker):]
    if json_block is not None:
        try:
            parsed = json.loads(json_block)
            raw = parsed.get("claims", []) if isinstance(parsed, dict) else []
            if isinstance(raw, list):
                claims = [c for c in raw if isinstance(c, dict)]
            else:
                warning = "claims field is not a list"
        except (json.JSONDecodeError, AttributeError) as exc:
            warning = f"claims JSON parse failed: {exc}"
    else:
        warning = "no ```json claims block found"
    spec_idx = text.find("## SPEC")
    if spec_idx >= 0:
        rest = text[spec_idx + len("## SPEC"):]
        cut = rest.find("```json")
        spec = ("## SPEC" + (rest[:cut] if cut >= 0 else rest)).strip()
    elif json_block is not None:
        spec = (text[:idx] or text).strip()
        warning = (warning + "; " if warning else "") + "missing '## SPEC' heading"
    else:
        spec = text.strip()
    if not spec:
        warning = (warning + "; " if warning else "") + "empty specification"
    return spec or None, claims, warning


def _claims_view(ctx: RunContext) -> list[dict[str, Any]]:
    return [
        {
            "claim_id": c.claim_id,
            "claim_text": c.claim_text,
            "scope": c.scope,
            "status": c.status,
            "supporting_evidence": c.sup_evidence,
            "contradicting_evidence": c.con_evidence,
            "revision": c.revision,
        }
        for c in ctx.ledger.list_claims(ctx.run_id)
    ]


def _apply_claims(ctx: RunContext, claims: list[dict[str, Any]], rnd: int) -> None:
    """Validate + write analyst claims; matching (text, scope) revises in place."""
    existing = {(c.claim_text, c.scope): c.claim_id
                for c in ctx.ledger.list_claims(ctx.run_id)}
    for cl in claims:
        text = str(cl.get("text", "")).strip()
        scope = str(cl.get("scope", "")).strip()
        if not text:
            ctx.notes.append(f"claim rejected round {rnd}: empty text")
            continue
        try:
            ctx.ledger.upsert_claim(
                run_id=ctx.run_id, target_id=ctx.target_id,
                claim_id=existing.get((text, scope)),
                claim_text=text, scope=scope,
                status=str(cl.get("status", "Unknown")),
                sup_evidence=list(cl.get("supporting_evidence") or []),
                con_evidence=list(cl.get("contradicting_evidence") or []),
                note=str(cl.get("notes", "")) + f" [round {rnd}]",
            )
        except LedgerInvariantError as exc:
            ctx.notes.append(f"claim rejected round {rnd}: {exc}")


def _disclose(ctx: RunContext, cx: Counterexample, rnd: int,
              obs_recorded: set[str]) -> None:
    """Disclose a counterexample and materialise its oracle observation row
    so Analyst claims can cite traceable evidence ids."""
    ctx.ledger.disclose_counterexample(cx.cex_id, rnd)
    if cx.cex_id not in obs_recorded:
        obs_id = f"{cx.cex_id}#oracle"
        ctx.ledger.add_observation(
            run_id=ctx.run_id, target_id=ctx.target_id,
            input_bytes=cx.input, obs=cx.oracle_observation(),
            source="oracle", test_set="refinement", round_no=rnd,
            seq=ctx.obs_seq, obs_id=obs_id,
        )
        ctx.obs_seq += 1
        cx.obs_id = obs_id
        obs_recorded.add(cx.cex_id)
    else:
        cx.obs_id = f"{cx.cex_id}#oracle"
    ctx.emit_event(
        "counterexample.disclosed",
        {"cex_id": cx.cex_id, "round": rnd, "input_hex": cx.input.hex(),
         "fields": list(cx.fields), "obs_id": cx.obs_id},
        round=rnd,
    )


def _guard_tool_analyst_prompt(
    ctx: RunContext,
    rnd: int,
    *,
    observations,
    cexs,
    claims,
    events,
    current_spec,
    spec_version,
    spec_sha256,
    spec_state,
    static_facts,
    diff_summary,
    runner_up_diff,
    is_initial: bool = False,
):
    """Bound the serialized Arm D tool-assisted Analyst prompt before dispatch."""
    sel, omitted = select_analyst_evidence(observations, cexs, claims, events)

    def _shown() -> set[str]:
        return {
            o["obs_id"] for o in sel.get("observations", []) if o.get("obs_id")
        } | {
            c["cex_id"] for c in sel.get("counterexamples", []) if c.get("cex_id")
        }

    def render(use_tools: bool = True) -> str:
        return tool_assisted_analyst_user(
            [],
            [],
            [],
            is_initial=is_initial,
            compile_events=sel.get("compile_events") or None,
            spec_state=spec_state,
            current_spec=current_spec,
            spec_version=spec_version,
            spec_sha256=spec_sha256,
            selected=sel,
            omitted=omitted,
            citable_ids=_shown(),
            static_facts=static_facts if use_tools else None,
            diff_summary=diff_summary if use_tools else None,
            runner_up_diff=runner_up_diff if use_tools else None,
        )

    prompt = render(use_tools=True)
    size = estimate_token_upper_bound(prompt)
    steps = 0
    while size > ANALYST_PROMPT_TOKEN_UPPER_BOUND and steps < 12:
        steps += 1
        dropped = False
        for key in ("compile_events", "counterexamples", "observations", "claims"):
            bucket = sel.get(key)
            if bucket:
                item = bucket.pop(0)
                ident = next(
                    (
                        str(item[k])
                        for k in _EVIDENCE_ID_KEYS[key]
                        if item.get(k) is not None
                    ),
                    "?",
                )
                omitted.append(
                    {
                        "id": ident,
                        "kind": _EVIDENCE_KINDS[key],
                        "reason": "prompt_budget_guard",
                    }
                )
                dropped = True
                break
        if not dropped:
            prompt = render(use_tools=False)
            size = estimate_token_upper_bound(prompt)
            break
        prompt = render(use_tools=True)
        size = estimate_token_upper_bound(prompt)

    shown_ids = _shown()
    ctx.prompt_budget_checks.append(
        {
            "round": rnd,
            "estimate_method": PROMPT_BUDGET_ESTIMATE,
            "limit_upper_bound": ANALYST_PROMPT_TOKEN_UPPER_BOUND,
            "final_size_upper_bound": size,
            "reduction_steps": steps,
            "omitted_count": len(omitted),
            "evidence_ids_shown": sorted(shown_ids),
        }
    )
    if size > ANALYST_PROMPT_TOKEN_UPPER_BOUND:
        raise PromptBudgetExceeded(
            f"analyst prompt upper-bound {size} exceeds limit "
            f"{ANALYST_PROMPT_TOKEN_UPPER_BOUND} after {steps} "
            "deterministic reduction step(s)"
        )
    ctx.omitted_evidence.extend(omitted)
    return prompt, omitted, shown_ids


def _run_arm_d(
    ctx: RunContext,
    initial_rows: list[dict[str, Any]],
    disclosed: set[bytes],
    recorded: dict[str, str],
    obs_recorded: set[str],
) -> tuple[int, Candidate | None, set[bytes] | None]:
    """Execute Coordinated Arm D (Tool Agents + Non-Linear Planner + Tournament)."""
    step = 0
    synth_round = 0
    rounds_used = 0
    has_synthesized_round0 = False

    static_facts: dict[str, Any] | None = None
    probe_rows: list[dict[str, Any]] = []
    probed_inputs: set[bytes] = set(ctx.initial)
    probe_batches_run = 0

    disclosed_cexps: list[Counterexample] = []
    open_pool: list[Counterexample] = []
    diff_summary: dict[str, Any] | None = None
    runner_up_diff: dict[str, Any] | None = None
    discriminator_inputs: tuple[bytes, ...] = ()

    has_spec = False
    spec_updated_since_impl = False
    new_evidence_since_spec = True

    source: str | None = None
    candidate: Candidate | None = None
    compile_error: str | None = None
    last_impl_user_msg = ""
    repair_attempts_this_round = 0

    best_open_cex: int | None = None
    last_seen_spec_version = 0
    stagnant_rounds = 0
    action_history: list[str] = []
    tool_seq = 0
    final_mismatch_ids: set[bytes] | None = None

    bin_parent = Path(ctx.oracle.binary).resolve().parent
    allowed_roots = (DEFAULT_BIN_DIR, bin_parent)

    effective_agent_mode = normalize_agent_mode(ctx.agent_mode)
    ctx.agent_mode = effective_agent_mode

    def _on_agent_llm_call(rec: AgentLLMCallRecord) -> None:
        safe_agent = re.sub(r"[^A-Za-z0-9_\-]", "_", rec.agent_id)
        prompt_file = (
            ctx.prompts_dir
            / f"agent_{rec.seq:03d}_{safe_agent}_{rec.call_kind}.json"
        )
        ctx.prompts_dir.mkdir(parents=True, exist_ok=True)
        resp = rec.response
        prompt_payload = {
            "prompt_version": PROMPT_VERSION,
            "role": rec.role,
            "agent_id": rec.agent_id,
            "call_kind": rec.call_kind,
            "step": rec.step,
            "round": synth_round,
            "target": ctx.target_id,
            "arm": ctx.arm,
            "rep": ctx.rep,
            "seed": rec.seed,
            "model": ctx.backend.model_id,
            "backend": ctx.backend.describe(),
            "messages": list(rec.messages),
            "status": rec.status,
            "fallback_reason": rec.fallback_reason,
            "accepted_tokens": rec.accepted_tokens,
            "raw_tokens": rec.raw_tokens,
            "response_error": resp.error,
            "response_usage": resp.usage_dict(),
            "response_text": _bounded(resp.text),
            "response_finish_reason": resp.finish_reason,
            "response_model": resp.response_model,
        }
        prompt_file.write_text(
            json.dumps(prompt_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        ctx.http_attempts += int(resp.http_attempts or 0)
        ctx.ledger.record_agent_llm_call(
            run_id=ctx.run_id,
            step=rec.step,
            round_no=synth_round,
            agent_id=rec.agent_id,
            call_kind=rec.call_kind,
            prompt_path=str(prompt_file),
            model_id=resp.model,
            seed=rec.seed,
            usage_available=resp.usage_available,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
            accepted_tokens=rec.accepted_tokens,
            raw_tokens=rec.raw_tokens,
            http_attempts=resp.http_attempts,
            latency_ms=resp.latency_ms,
            status=rec.status,
            fallback_reason=rec.fallback_reason,
            error=resp.error,
        )
        ctx.agent_llm_calls.append(
            {
                "seq": rec.seq,
                "step": rec.step,
                "round": synth_round,
                "agent_id": rec.agent_id,
                "call_kind": rec.call_kind,
                "status": rec.status,
                "fallback_reason": rec.fallback_reason,
                "accepted_tokens": rec.accepted_tokens,
                "raw_tokens": rec.raw_tokens,
                "prompt_tokens": resp.prompt_tokens,
                "completion_tokens": resp.completion_tokens,
                "usage_available": resp.usage_available,
            }
        )

    # Phase 3–5 CTAP runtime state: explicit agents, run-scoped pool, zero planner LLM calls.
    agent_registry = AgentRegistry()
    agent_runner = AgentRunner(
        agent_registry,
        budget_policy=ctx.agent_budget_policy,
        ctap_enabled=ctx.ctap_enabled,
        agent_mode=effective_agent_mode,
        backend=ctx.backend if effective_agent_mode == AGENT_MODE_LLM else None,
        run_seed=ctx.seed,
        on_llm_call=_on_agent_llm_call,
    )
    ctap_pool = ActionPool(ctx.run_id, agent_registry)
    ctap_recent_refs: list[str] = []

    deep_re_facts: dict[str, Any] | None = None
    if ctx.deep_re:
        re_cache = ctx.deep_re_cache_dir or (ctx.out_dir.parents[1] / "re_cache")
        tool_seq += 1
        re_tool_call_id = f"{ctx.run_id}#tool{tool_seq:03d}"
        re_ev_id = f"{ctx.run_id}#deepre{tool_seq:03d}"
        deep_re_facts = run_deep_re_preanalysis(
            ctx.oracle.binary,
            cache_dir=re_cache,
            evidence_id=re_ev_id,
            allowed_roots=allowed_roots,
            limits=ctx.limits,
        )
        ctx.deep_re_summary = deep_re_facts
        re_execs = int(deep_re_facts.get("external_execs") or 0)
        ctx.oracle.exec_count += re_execs
        re_entry = {
            "tool_call_id": re_tool_call_id,
            "step": 0,
            "round": 0,
            "tool": TOOL_STATIC,
            "status": "ok" if deep_re_facts.get("available") else "unavailable",
            "oracle_execs": re_execs,
            "cand_execs": 0,
            "evidence_ids": [re_ev_id],
            "summary": deep_re_facts,
        }
        ctx.tool_invocations.append(re_entry)
        ctx.ledger.record_tool_invocation(
            tool_call_id=re_tool_call_id,
            run_id=ctx.run_id,
            step=0,
            round_no=0,
            tool_name=TOOL_STATIC,
            status=re_entry["status"],
            oracle_execs=re_execs,
            cand_execs=0,
            evidence_ids=[re_ev_id],
            summary=deep_re_facts,
        )

    def _run_diff_and_analyze(cur_rnd: int) -> None:
        nonlocal open_pool, final_mismatch_ids, diff_summary, new_evidence_since_spec
        nonlocal tool_seq, best_open_cex, last_seen_spec_version, stagnant_rounds
        if candidate is None or candidate.broken:
            return
        if not ctx.oracle_budget_left() or not ctx.cand_budget_left():
            ctx.notes.append("execution budget exhausted; diff skipped")
            return
        cexps, _oracle_execs, c_execs = diff_test(
            ctx.oracle,
            candidate,
            ctx.refinement,
            timeout=ctx.limits.timeout_s,
            mem_mb=ctx.limits.mem_mb,
            out_cap=ctx.limits.out_cap_bytes,
            oracle_cache=ctx.oracle_cache,
        )
        ctx.cand_execs += c_execs
        open_pool = cexps
        final_mismatch_ids = {c.input for c in cexps}

        if cur_rnd > 0:
            for cx in cexps:
                if cx.input in disclosed:
                    cid = recorded.get(cx.input.hex())
                    if cid:
                        ctx.ledger.bump_recurrence(cid)

        fresh = _record_counterexamples(ctx, cexps, cur_rnd, recorded)
        selected = select_new(
            fresh, disclosed, ctx.budgets.counterexamples_per_round
        )
        for cx in selected:
            disclosed.add(cx.input)
            _disclose(ctx, cx, max(1, cur_rnd), obs_recorded)
            disclosed_cexps.append(cx)
        if selected:
            new_evidence_since_spec = True

        tool_seq += 1
        tool_call_id = f"{ctx.run_id}#tool{tool_seq:03d}"
        analyzed_target = disclosed_cexps if disclosed_cexps else fresh
        diff_summary = analyze_counterexamples(analyzed_target)
        diff_ev_ids = [c.cex_id for c in disclosed_cexps]
        tool_entry = {
            "tool_call_id": tool_call_id,
            "step": step,
            "round": cur_rnd,
            "tool": TOOL_DIFF,
            "status": "ok",
            "oracle_execs": 0,
            "cand_execs": 0,
            "evidence_ids": diff_ev_ids,
            "summary": diff_summary,
        }
        ctx.tool_invocations.append(tool_entry)
        ctx.ledger.record_tool_invocation(
            tool_call_id=tool_call_id,
            run_id=ctx.run_id,
            step=step,
            round_no=cur_rnd,
            tool_name=TOOL_DIFF,
            status="ok",
            oracle_execs=0,
            cand_execs=0,
            evidence_ids=diff_ev_ids,
            summary=diff_summary,
        )

        if best_open_cex is None or len(open_pool) < best_open_cex:
            best_open_cex = len(open_pool)
            last_seen_spec_version = ctx.spec_version
            stagnant_rounds = 0
        elif ctx.spec_version > last_seen_spec_version:
            last_seen_spec_version = ctx.spec_version
            stagnant_rounds = 0
        else:
            stagnant_rounds += 1

    while True:
        citable_ids = tuple(
            sorted(
                {r["obs_id"] for r in initial_rows}
                | {r["obs_id"] for r in probe_rows}
                | {c.cex_id for c in disclosed_cexps}
            )
        )
        calls_rem = max(0, ctx.budgets.model_calls_max_per_run - ctx.model_calls)
        oracle_rem = max(0, ctx.budgets.oracle_exec_max_per_run - ctx.oracle.exec_count)
        cand_rem = max(0, ctx.budgets.candidate_exec_max_per_run - ctx.cand_execs)
        time_rem = max(
            0.0, ctx.budgets.wall_clock_max_s_per_run - (time.time() - ctx.wall_start)
        )
        unprobed_rem = sum(
            1 for x in ctx.refinement if x not in probed_inputs and x not in disclosed
        )

        pstate = PlannerState(
            step=step,
            round_no=synth_round,
            calls_remaining=calls_rem,
            oracle_execs_remaining=oracle_rem,
            cand_execs_remaining=cand_rem,
            time_remaining_s=time_rem,
            static_inspected=static_facts is not None,
            probe_batches_run=probe_batches_run,
            unprobed_pool_remaining=unprobed_rem,
            has_spec=has_spec,
            spec_version=ctx.spec_version,
            last_spec_state=ctx.last_spec_state,
            spec_updated_since_impl=spec_updated_since_impl,
            new_evidence_since_spec=new_evidence_since_spec,
            has_candidate=has_synthesized_round0,
            candidate_compiles=bool(candidate is not None and candidate.ok),
            repair_attempts_this_round=repair_attempts_this_round,
            repair_attempts_max=int(ctx.budgets.compile_repair_attempts),
            open_cex_count=len(open_pool),
            disclosed_cex_count=len(disclosed_cexps),
            refinement_pool_size=len(ctx.refinement),
            dominant_failure_mode=(diff_summary or {}).get("dominant_mode"),
            fault_count=int((diff_summary or {}).get("fault_count") or 0),
            citable_evidence_ids=citable_ids,
            action_history=tuple(action_history),
            stagnant_rounds=stagnant_rounds,
            max_rounds=int(ctx.budgets.rounds_max),
            fuzz_probes_enabled=bool(ctx.fuzz_probes_enabled),
        )

        legal = allowed_actions(pstate)
        # Phase 3 intentionally does not call the Phase 2 planner LLM role in
        # Arm D. Deterministic agents propose, neutral arbitration selects
        # among valid proposals, and the central Planner authorizes without
        # introducing new LLM calls or silently rewriting proposals.
        evidence_scope = EvidenceScope(
            run_id=ctx.run_id,
            known_evidence_ids=frozenset(citable_ids),
        )
        authorized_reuse = None
        selected_proposal = None
        stop_decision = planner_stop_decision(pstate)
        if stop_decision is not None:
            decision = PlannerDecision(
                step=step,
                action=ACTION_TERMINATE,
                tournament_k=1,
                probe_k=0,
                source="planner_stop",
                rationale=stop_decision.reason,
                confidence=pstate.spec_confidence,
                evidence_ids=tuple(citable_ids[:4]),
                proposal_disposition="STOP_DECISION",
            )
        else:
            budget_context = BudgetContext(
                calls_remaining=calls_rem,
                oracle_execs_remaining=oracle_rem,
                cand_execs_remaining=cand_rem,
            )
            sanitized_ev_ctx: dict[str, Any] | None = None
            if effective_agent_mode == AGENT_MODE_LLM:
                sanitized_ev_ctx = {
                    "sample_observations": [
                        {
                            "obs_id": r["obs_id"],
                            "input_hex": r["input"][:32].hex(),
                            "stdout_hex_preview": r["stdout"][:32].hex(),
                            "exit": r["exit"],
                        }
                        for r in (initial_rows[:4] + probe_rows[-4:])
                    ],
                    "static_overview": (
                        {
                            "format": static_facts.get("format"),
                            "arch": static_facts.get("arch"),
                            "size_bytes": static_facts.get("size_bytes"),
                            "strings": list(static_facts.get("strings") or [])[:8],
                        }
                        if static_facts
                        else None
                    ),
                    "deep_re": (
                        {
                            "evidence_id": deep_re_facts.get("evidence_id"),
                            "tools_used": deep_re_facts.get("tools_used"),
                            "cfg_summary": deep_re_facts.get("cfg_summary"),
                            "functions": list(deep_re_facts.get("functions") or [])[:8],
                            "immediate_constants": list(
                                deep_re_facts.get("immediate_constants") or []
                            )[:8],
                            "pseudoc_hints": list(
                                deep_re_facts.get("pseudoc_hints") or []
                            )[:6],
                        }
                        if deep_re_facts
                        else None
                    ),
                    "failure_clusters": (
                        {
                            "n_counterexamples": diff_summary.get("n_counterexamples"),
                            "dominant_mode": diff_summary.get("dominant_mode"),
                        }
                        if diff_summary
                        else None
                    ),
                    "has_compile_error": bool(compile_error),
                }
            step_result = agent_runner.run_step(
                ctap_pool,
                step=step,
                summary=pstate.prompt_summary(),
                legal_actions=legal,
                citable_evidence_ids=citable_ids,
                budget=budget_context,
                evidence_scope=evidence_scope,
                recent_actions=tuple(action_history),
                recent_refs=tuple(ctap_recent_refs),
                ctap_enabled=ctx.ctap_enabled,
                evidence_context=sanitized_ev_ctx,
            )
            ctx.agent_llm_usage = agent_runner.llm_usage_summary()
            known_instance_refs = {str(row.get("action_ref")) for row in ctx.action_instances}
            for instance in step_result.new_instances:
                ctx.ledger.record_action_instance(instance)
                if instance.action_ref not in known_instance_refs:
                    row = asdict(instance)
                    row["run_id"] = ctx.run_id
                    ctx.action_instances.append(row)
                    known_instance_refs.add(instance.action_ref)
            arbitration = arbitrate_agent_proposals(step_result.proposals, legal)
            proposal_rows: dict[str, dict[str, Any]] = {}
            for proposal in step_result.proposals:
                disposition = arbitration.dispositions.get(
                    proposal.proposal_id, "VALID_NOT_SELECTED"
                )
                ctx.ledger.record_agent_proposal(
                    proposal,
                    run_id=ctx.run_id,
                    disposition=disposition,
                )
                row = asdict(proposal)
                row["run_id"] = ctx.run_id
                row["source"] = (
                    "own" if proposal.creator_agent_id == proposal.agent_id else "cross_agent"
                )
                row["disposition"] = disposition
                row["arbitration_rationale"] = arbitration.rationale
                ctx.agent_proposals.append(row)
                proposal_rows[proposal.proposal_id] = row
            selected_proposal = arbitration.selected
            if selected_proposal is not None:
                payload = dict(selected_proposal.planner_payload)
                payload["rationale"] = f"{payload['rationale']} arbitration: {arbitration.rationale}"
                decision = adjudicate_planner_step(
                    pstate,
                    json.dumps(payload),
                    valid_action_refs={row.get("action_ref") for row in ctx.action_instances},
                    valid_proposal_ids={p.proposal_id for p in step_result.proposals},
                )
                if decision.proposal_disposition == "ACCEPTED" and decision.action_ref:
                    try:
                        authorized_reuse = ctap_pool.record_authorization(
                            selected_proposal,
                            decision.as_dict(),
                            evidence_scope=evidence_scope,
                            authorization_evidence_ids=(),
                        )
                    except ActionPoolError as exc:  # reject without silently rewriting
                        fallback = select_next_action(pstate)
                        decision = replace(
                            fallback,
                            source="guard_override",
                            overridden_action=selected_proposal.action_type,
                            override_reason=f"CTAP authorization rejected: {exc}",
                            proposal_disposition="REJECTED_INVALID",
                        )
                        authorized_reuse = None
                        proposal_rows[selected_proposal.proposal_id]["disposition"] = "REJECTED_INVALID"
                        ctx.ledger.update_agent_proposal_disposition(
                            selected_proposal.proposal_id, "REJECTED_INVALID"
                        )
                elif decision.source == "guard_override":
                    proposal_rows[selected_proposal.proposal_id]["disposition"] = "REJECTED_INVALID"
                    ctx.ledger.update_agent_proposal_disposition(
                        selected_proposal.proposal_id, "REJECTED_INVALID"
                    )
                    ctx.notes.append(
                        f"CTAP proposal {selected_proposal.proposal_id} rejected: {decision.override_reason}"
                    )
            else:
                decision = select_next_action(pstate)

        dec_dict = decision.as_dict()
        ctx.planner_decisions.append(dec_dict)
        planner_decision_id = ctx.ledger.record_planner_decision(
            run_id=ctx.run_id,
            step=step,
            round_no=synth_round,
            action=decision.action,
            source=decision.source,
            tournament_k=decision.tournament_k,
            probe_k=decision.probe_k,
            confidence=decision.confidence,
            calls_remaining=max(
                0, ctx.budgets.model_calls_max_per_run - ctx.model_calls
            ),
            rationale=decision.rationale,
            evidence_ids=decision.evidence_ids,
            state=pstate.prompt_summary(),
            action_ref=decision.action_ref,
            proposal_id=decision.proposal_id,
            proposal_disposition=decision.proposal_disposition,
            authorization_adjustments=decision.authorization_adjustments,
        )
        if authorized_reuse is not None:
            ctx.ledger.record_authorized_reuse(
                authorized_reuse,
                run_id=ctx.run_id,
                planner_decision_id=planner_decision_id,
            )
            row = asdict(authorized_reuse)
            row["run_id"] = ctx.run_id
            row["planner_decision_id"] = planner_decision_id
            ctx.authorized_reuses.append(row)
            if selected_proposal is not None:
                ctx.ledger.update_agent_proposal_disposition(
                    selected_proposal.proposal_id,
                    "ACCEPTED",
                    planner_decision_id=planner_decision_id,
                )
                for existing in ctx.agent_proposals:
                    if existing.get("proposal_id") == selected_proposal.proposal_id:
                        existing["disposition"] = "ACCEPTED"
                        existing["planner_decision_id"] = planner_decision_id
        action_history.append(decision.action)
        if decision.action_ref:
            ctap_recent_refs.append(decision.action_ref)

        if decision.action == ACTION_TERMINATE:
            ctx.stop_reason = decision.rationale
            ctx.notes.append(f"planner terminate: {decision.rationale}")
            break

        if decision.action == ACTION_INSPECT_STATIC:
            tool_seq += 1
            tool_call_id = f"{ctx.run_id}#tool{tool_seq:03d}"
            static_ev_id = f"{ctx.run_id}#static{tool_seq:03d}"
            static_facts = inspect_static(
                ctx.oracle.binary,
                evidence_id=static_ev_id,
                allowed_roots=allowed_roots,
                use_external=False,
                limits=ctx.limits,
            )
            if deep_re_facts is not None:
                static_facts["deep_re"] = {
                    "evidence_id": deep_re_facts.get("evidence_id"),
                    "tools_used": deep_re_facts.get("tools_used"),
                    "cfg_summary": deep_re_facts.get("cfg_summary"),
                    "pseudoc_hints": list(deep_re_facts.get("pseudoc_hints") or [])[:6],
                }
            ext_execs = int(static_facts.get("external_execs") or 0)
            ctx.oracle.exec_count += ext_execs
            tool_entry = {
                "tool_call_id": tool_call_id,
                "step": step,
                "round": synth_round,
                "tool": TOOL_STATIC,
                "status": "ok" if not static_facts.get("error") else "error",
                "oracle_execs": ext_execs,
                "cand_execs": 0,
                "evidence_ids": [static_ev_id],
                "summary": static_facts,
            }
            ctx.tool_invocations.append(tool_entry)
            ctx.ledger.record_tool_invocation(
                tool_call_id=tool_call_id,
                run_id=ctx.run_id,
                step=step,
                round_no=synth_round,
                tool_name=TOOL_STATIC,
                status=tool_entry["status"],
                oracle_execs=ext_execs,
                cand_execs=0,
                evidence_ids=[static_ev_id],
                summary=static_facts,
            )

        elif decision.action == ACTION_PROBE_DYNAMIC:
            tool_seq += 1
            tool_call_id = f"{ctx.run_id}#tool{tool_seq:03d}"
            chosen = select_probe_inputs(
                ctx.refinement,
                exclude=probed_inputs | disclosed,
                k=decision.probe_k,
                focus=discriminator_inputs,
                allow_mutations=bool(ctx.fuzz_probes_enabled),
                mutation_seeds=[c.input for c in open_pool] or list(ctx.initial),
                step_index=step,
                seed=ctx.seed,
            )
            if (
                effective_agent_mode == AGENT_MODE_LLM
                and len(chosen) < decision.probe_k
                and decision.action_ref
            ):
                inst_row = next(
                    (
                        r
                        for r in ctx.action_instances
                        if r.get("action_ref") == decision.action_ref
                    ),
                    None,
                )
                llm_hex = (
                    (inst_row.get("context") or {}).get("llm_probe_inputs_hex")
                    if isinstance(inst_row, dict)
                    else None
                )
                if isinstance(llm_hex, list):
                    already = probed_inputs | disclosed | {b for b, _r in chosen}
                    for hx in llm_hex:
                        if len(chosen) >= decision.probe_k:
                            break
                        if not isinstance(hx, str):
                            continue
                        try:
                            raw_b = bytes.fromhex(hx)
                        except ValueError:
                            continue
                        if raw_b not in already:
                            already.add(raw_b)
                            chosen.append((raw_b, "llm_synthesized_probe"))
            rem_oracle = max(
                0, ctx.budgets.oracle_exec_max_per_run - ctx.oracle.exec_count
            )
            records, fresh_execs = run_probes(
                ctx.oracle.binary,
                chosen,
                limits=ctx.limits,
                id_prefix=f"{ctx.run_id}#obs",
                start_index=ctx.obs_seq,
                cache=ctx.oracle_cache,
                allowed_roots=allowed_roots,
                max_execs=rem_oracle,
            )
            ctx.oracle.exec_count += fresh_execs
            probe_round = max(1, synth_round + (1 if has_synthesized_round0 else 0))
            probe_ids: list[str] = []
            for rec in records:
                probed_inputs.add(rec.input)
                ctx.ledger.add_observation(
                    obs_id=rec.evidence_id,
                    run_id=ctx.run_id,
                    target_id=ctx.target_id,
                    input_bytes=rec.input,
                    obs=rec.observation,
                    source="oracle",
                    test_set="refinement",
                    round_no=probe_round,
                    seq=ctx.obs_seq,
                )
                ctx.obs_seq += 1
                probe_rows.append(rec.as_row())
                probe_ids.append(rec.evidence_id)
            probe_batches_run += 1
            if records:
                new_evidence_since_spec = True
            t_status = "ok" if len(records) == len(chosen) else "budget_capped"
            p_summary = {
                "requested": len(chosen),
                "executed": len(records),
                "fresh_oracle_execs": fresh_execs,
                "probes": [r.summary() for r in records],
            }
            tool_entry = {
                "tool_call_id": tool_call_id,
                "step": step,
                "round": synth_round,
                "tool": TOOL_PROBE,
                "status": t_status,
                "oracle_execs": fresh_execs,
                "cand_execs": 0,
                "evidence_ids": probe_ids,
                "summary": p_summary,
            }
            ctx.tool_invocations.append(tool_entry)
            ctx.ledger.record_tool_invocation(
                tool_call_id=tool_call_id,
                run_id=ctx.run_id,
                step=step,
                round_no=synth_round,
                tool_name=TOOL_PROBE,
                status=t_status,
                oracle_execs=fresh_execs,
                cand_execs=0,
                evidence_ids=probe_ids,
                summary=p_summary,
            )

        elif decision.action == ACTION_REFINE_SPEC:
            all_obs = initial_rows + probe_rows
            if not has_spec:
                user, _omitted, _shown = _guard_tool_analyst_prompt(
                    ctx,
                    0,
                    observations=all_obs,
                    cexs=[],
                    claims=[],
                    events=[],
                    current_spec=None,
                    spec_version=0,
                    spec_sha256=None,
                    spec_state=None,
                    static_facts=static_facts,
                    diff_summary=None,
                    runner_up_diff=None,
                    is_initial=True,
                )
                resp = _model_call(
                    ctx,
                    "analyst",
                    messages(ANALYST_SYSTEM, user),
                    0,
                    {"phase": "initial_analysis", "arm": "D", "step": step},
                )
                parsed_spec, claims, warn = _parse_analyst_reply(resp.text)
                if warn:
                    ctx.notes.append(f"analyst round0: {warn}")
                _apply_claims(ctx, claims, rnd=0)
                if parsed_spec is None:
                    ctx.notes.append("analyst produced no specification")
                _apply_spec_update(ctx, parsed_spec, 0, warn)
                has_spec = True
                spec_updated_since_impl = True
                new_evidence_since_spec = False
                last_seen_spec_version = ctx.spec_version
            else:
                target_rnd = synth_round + 1
                pending_events = ctx.compile_events[ctx.compile_events_delivered :]
                user, _omitted, shown_ids = _guard_tool_analyst_prompt(
                    ctx,
                    target_rnd,
                    observations=all_obs,
                    cexs=[c.as_prompt_dict() for c in disclosed_cexps],
                    claims=_claims_view(ctx),
                    events=pending_events,
                    current_spec=ctx.effective_spec,
                    spec_version=ctx.spec_version,
                    spec_sha256=ctx.spec_sha256,
                    spec_state=ctx.last_spec_state,
                    static_facts=static_facts,
                    diff_summary=diff_summary,
                    runner_up_diff=runner_up_diff,
                    is_initial=False,
                )
                try:
                    resp = _model_call(
                        ctx,
                        "analyst",
                        messages(ANALYST_SYSTEM, user),
                        target_rnd,
                        {
                            "phase": "refinement_analysis",
                            "arm": "D",
                            "step": step,
                            "compile_events_delivered": len(pending_events),
                        },
                    )
                except ModelCallError:
                    ctx.spec_updates.append(
                        {
                            "round": target_rnd,
                            "state": "analyst_truncated",
                            "parse_warning": None,
                            "spec_version": ctx.spec_version,
                            "spec_sha256": ctx.spec_sha256,
                        }
                    )
                    raise
                ctx.compile_events_delivered = len(ctx.compile_events)
                spec_state = _apply_delta_response(
                    ctx, resp.text, target_rnd, shown_ids, resp.finish_reason
                )
                claims = _claims_from_strict_json(resp.text)
                _apply_claims(ctx, claims, target_rnd)
                spec_updated_since_impl = spec_state == "valid_delta_applied"
                new_evidence_since_spec = False

        elif decision.action == ACTION_IMPLEMENT_CANDIDATES:
            if not has_synthesized_round0:
                cur_rnd = 0
            else:
                synth_round += 1
                cur_rnd = synth_round
                rounds_used = cur_rnd

            avail_calls = max(
                0, ctx.budgets.model_calls_max_per_run - ctx.model_calls
            )
            k = max(1, min(decision.tournament_k, avail_calls))
            strategies = strategies_for_k(k)
            ver_ev = _verified_evidence_for_c(
                initial_rows + probe_rows, disclosed_cexps
            )
            entrants_spec: list[tuple[str, str | None]] = []
            entrant_prompts: list[str] = []
            tourn_src_dir = ctx.candidates_dir / "tournaments"
            tourn_src_dir.mkdir(parents=True, exist_ok=True)

            for e_idx, strat in enumerate(strategies):
                if e_idx > 0 and (not ctx.calls_left() or not ctx.time_left()):
                    break
                u_msg = impl_tournament_user(
                    ctx.effective_spec,
                    source,
                    strategy=strat,
                    entrant_index=e_idx,
                    tournament_k=k,
                    compile_error=(
                        compile_error
                        if (candidate is not None and candidate.broken)
                        else None
                    ),
                    verified_evidence=ver_ev,
                    spec_state=ctx.last_spec_state,
                )
                resp = _model_call(
                    ctx,
                    "implementer",
                    messages(IMPL_SYSTEM, u_msg),
                    cur_rnd,
                    {
                        "phase": "tournament_synthesis",
                        "arm": "D",
                        "step": step,
                        "entrant": e_idx,
                        "strategy": strat,
                        "tournament_k": k,
                    },
                )
                c_src = extract_c_source(resp.text)
                if c_src is not None:
                    (
                        tourn_src_dir
                        / f"step{step:02d}_round{cur_rnd}_cand{e_idx}_{strat}.c"
                    ).write_text(c_src, encoding="utf-8")
                entrants_spec.append((strat, c_src))
                entrant_prompts.append(u_msg)

            eval_bank: list[tuple[str, bytes]] = (
                [(c.cex_id, c.input) for c in disclosed_cexps]
                + [(r["obs_id"], r["input"]) for r in probe_rows]
                + [(r["obs_id"], r["input"]) for r in initial_rows]
            )
            tourn_id = f"{ctx.run_id}#tourn{len(ctx.tournaments):02d}"
            rem_oracle = max(
                0, ctx.budgets.oracle_exec_max_per_run - ctx.oracle.exec_count
            )
            rem_cand = max(
                0, ctx.budgets.candidate_exec_max_per_run - ctx.cand_execs
            )
            try:
                outcome = evaluate_tournament(
                    entrants_spec,
                    eval_bank,
                    oracle=ctx.oracle,
                    limits=ctx.limits,
                    workdir=ctx.candidates_dir / f"tourn_build_s{step}_r{cur_rnd}",
                    tournament_id=tourn_id,
                    step=step,
                    round_no=cur_rnd,
                    cc=ctx.cc,
                    oracle_cache=ctx.oracle_cache,
                    max_oracle_execs=rem_oracle,
                    max_cand_execs=rem_cand,
                    selection_seed=ctx.seed,
                )
            except TournamentInfraError as exc:
                raise RuntimeError(str(exc)) from exc

            ctx.cand_execs += outcome.candidate_execs
            ctx.compile_attempts += outcome.compile_attempts
            ctx.compile_failures += outcome.compile_failures
            for ent in outcome.entrants:
                if ent.compile_attempted and not ent.compiles:
                    ctx.compile_diagnostics.append(
                        {
                            "round": cur_rnd,
                            "attempt": ent.index + 1,
                            "strategy": ent.strategy,
                            "stderr": (ent.compile_stderr or "")[:500],
                        }
                    )

            tourn_dict = outcome.as_dict()
            ctx.tournaments.append(tourn_dict)
            win = outcome.winner
            ctx.ledger.record_tournament(
                tournament_id=tourn_id,
                run_id=ctx.run_id,
                step=step,
                round_no=cur_rnd,
                k_candidates=len(outcome.entrants),
                winner_index=outcome.winner_index,
                winner_strategy=win.strategy if win is not None else None,
                winner_compiles=bool(win.compiles) if win is not None else False,
                winner_passes=win.pass_count if win is not None else 0,
                eval_inputs=outcome.eval_inputs_count,
                oracle_execs=outcome.oracle_execs,
                cand_execs=outcome.candidate_execs,
                evidence_ids=outcome.evidence_ids,
                rankings=outcome.rankings,
                summary=tourn_dict,
            )

            prev_cand_ok = candidate is not None and candidate.ok
            has_synthesized_round0 = True
            repair_attempts_this_round = 0
            spec_updated_since_impl = False
            runner_up_diff = outcome.runner_up_diff_summary
            discriminator_inputs = outcome.discriminator_inputs

            can_promote = (
                outcome.winner_promoted
                and not outcome.inconclusive
                and win is not None
                and win.source is not None
                and outcome.winner_evidence_strength != EVIDENCE_NONE
            )
            if can_promote and win is not None and win.source is not None:
                source = win.source
                tag = "initial" if cur_rnd == 0 else "spec"
                _save_candidate_source(ctx, source, cur_rnd, tag)
                candidate = win.candidate
                compile_error = (
                    None
                    if (candidate is not None and candidate.ok)
                    else (win.compile_stderr or "compile failed")
                )
                ctx.round_compiles[cur_rnd] = bool(
                    candidate is not None and candidate.ok
                )
                last_impl_user_msg = entrant_prompts[win.index]
                _record_c_compile_events(
                    ctx, cur_rnd, candidate, previous_valid=prev_cand_ok
                )
                if candidate is not None and candidate.ok:
                    _run_diff_and_analyze(cur_rnd)
            elif candidate is not None:
                # An existing candidate already exists (e.g. from an earlier
                # verified round) and this tournament was inconclusive or
                # produced no promotable winner.  Preserve the existing active
                # candidate and saved terminal artifact intact.
                ctx.notes.append(
                    f"round {cur_rnd}: tournament {outcome.outcome_status}; "
                    "preserved existing candidate"
                )
                if outcome.outcome_status == OUTCOME_ALL_FAILED_COMPILE:
                    broken_ent = next(
                        (
                            outcome.entrants[i]
                            for i in outcome.rankings
                            if outcome.entrants[i].candidate is not None
                        ),
                        None,
                    )
                    if broken_ent is not None:
                        _record_c_compile_events(
                            ctx, cur_rnd, broken_ent.candidate, previous_valid=prev_cand_ok
                        )
            elif outcome.outcome_status == OUTCOME_ALL_FAILED_COMPILE:
                # Round 0 with no pre-existing candidate and all entrants failing
                # compilation: record the broken draft for REPAIR_COMPILE without
                # treating it as a tournament winner.
                broken_ent = next(
                    (
                        outcome.entrants[i]
                        for i in outcome.rankings
                        if outcome.entrants[i].source is not None
                    ),
                    None,
                )
                if broken_ent is not None and broken_ent.source is not None:
                    source = broken_ent.source
                    tag = "initial" if cur_rnd == 0 else "spec"
                    _save_candidate_source(ctx, source, cur_rnd, tag)
                    candidate = broken_ent.candidate
                    compile_error = broken_ent.compile_stderr or "compile failed"
                    ctx.round_compiles[cur_rnd] = False
                    last_impl_user_msg = entrant_prompts[broken_ent.index]
                    _record_c_compile_events(
                        ctx, cur_rnd, candidate, previous_valid=False
                    )
                else:
                    ctx.notes.append(
                        f"round {cur_rnd}: no tournament entrant produced a C code block"
                    )
                    ctx.round_compiles[cur_rnd] = False
            else:
                # Inconclusive tournament with no pre-existing candidate: refuse
                # to promote any unevaluated entrant (evidence_strength == "none").
                ctx.notes.append(
                    f"round {cur_rnd}: tournament inconclusive "
                    f"({outcome.outcome_status}); no unevaluated candidate promoted"
                )

        elif decision.action == ACTION_REPAIR_COMPILE:
            repair_attempts_this_round += 1
            repair_msgs = messages(
                IMPL_SYSTEM,
                compile_repair_user(
                    last_impl_user_msg, compile_error or "compile failed"
                ),
            )
            resp = _model_call(
                ctx,
                "implementer_repair",
                repair_msgs,
                synth_round,
                {
                    "phase": "targeted_repair",
                    "arm": "D",
                    "step": step,
                    "repair": repair_attempts_this_round,
                    "feedback": "compile-error-only (identical in all arms)",
                },
            )
            new_src = extract_c_source(resp.text)
            if new_src is None:
                ctx.notes.append("repair reply contained no code block")
            else:
                source = new_src
                _save_candidate_source(
                    ctx, source, synth_round, f"repair{repair_attempts_this_round}"
                )
                cand = compile_candidate(
                    source,
                    ctx.candidates_dir / f"round{synth_round}_repair_build",
                    name=f"repair{repair_attempts_this_round}",
                    cc=ctx.cc,
                )
                if cand.infra_error:
                    raise RuntimeError(cand.compile_stderr)
                ctx.compile_attempts += 1
                if cand.ok:
                    candidate = cand
                    compile_error = None
                    ctx.round_compiles[synth_round] = True
                    _run_diff_and_analyze(synth_round)
                else:
                    ctx.compile_failures += 1
                    candidate = cand
                    compile_error = cand.compile_stderr
                    ctx.compile_diagnostics.append(
                        {
                            "round": synth_round,
                            "attempt": repair_attempts_this_round,
                            "stderr": (compile_error or "")[:500],
                        }
                    )
                    _record_c_compile_events(
                        ctx, synth_round, candidate, previous_valid=False
                    )

        if authorized_reuse is not None:
            try:
                execution_event = ctap_pool.record_execution(
                    authorized_reuse,
                    outcome={"action": decision.action, "status": "executed"},
                    evidence_scope=evidence_scope,
                    execution_evidence_ids=tuple(decision.evidence_ids[:1]),
                )
                ctx.ledger.record_execution(execution_event)
                row = asdict(execution_event)
                row["run_id"] = ctx.run_id
                ctx.executions.append(row)
            except (ActionPoolError, LedgerInvariantError) as exc:
                ctx.notes.append(f"CTAP execution record failed: {exc}")

        step += 1

    ctx.agent_llm_usage = agent_runner.llm_usage_summary()
    return rounds_used, candidate, final_mismatch_ids


# --------------------------------------------------------------------------
# main entry
# --------------------------------------------------------------------------

def run_arm(ctx: RunContext) -> dict[str, Any]:
    if ctx.arm not in ARMS:
        raise ValueError(f"unknown arm {ctx.arm!r}")
    ctx.prompts_dir.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    status = RESULT_OK
    rounds_used = 0
    disclosed: set[bytes] = set()
    recorded: dict[str, str] = {}
    obs_recorded: set[str] = set()
    spec: str | None = None
    source: str | None = None
    candidate: Candidate | None = None
    compile_error: str | None = None
    first_user_msg = ""
    final_mismatch_ids: set[bytes] | None = None
    failure_category: str | None = None

    ctx.ledger.start_run(
        run_id=ctx.run_id, target_id=ctx.target_id, arm=ctx.arm, rep=ctx.rep,
        model_id=ctx.backend.model_id, seed=ctx.seed,
        prompt_version=PROMPT_VERSION, config=ctx.config.to_dict(),
        experimental=ctx.backend.experimental,
    )
    ctx.emit_event(
        "run.started",
        {"target": ctx.target_id, "arm": ctx.arm, "rep": ctx.rep,
         "model": ctx.backend.model_id,
         "experimental": bool(ctx.backend.experimental),
         "seed": ctx.seed, "rounds_max": ctx.budgets.rounds_max,
         "model_calls_max": ctx.budgets.model_calls_max_per_run,
         "oracle_exec_max": ctx.budgets.oracle_exec_max_per_run,
         "candidate_exec_max": ctx.budgets.candidate_exec_max_per_run,
         "n_initial": len(ctx.initial),
         "n_refinement": len(ctx.refinement)},
    )

    try:
        # ---- 1. initial oracle observations (shared corpus) -------------
        initial_rows: list[dict[str, Any]] = []
        ctx.obs_seq = len(ctx.initial)
        for i, inp in enumerate(ctx.initial):
            obs = ctx.oracle.observe(inp)
            obs_id = f"{ctx.run_id}#obs{i:04d}"
            ctx.ledger.add_observation(
                obs_id=obs_id, run_id=ctx.run_id, target_id=ctx.target_id,
                input_bytes=inp, obs=obs, source="oracle",
                test_set="initial", round_no=0, seq=i,
            )
            initial_rows.append(_obs_row(obs_id, obs, inp))
        ctx.emit_event(
            "oracle.initial_observations",
            {"count": len(initial_rows),
             "obs_ids": [row["obs_id"] for row in initial_rows]},
            round=0,
        )

        if ctx.arm == "D":
            rounds_used, candidate, final_mismatch_ids = _run_arm_d(
                ctx, initial_rows, disclosed, recorded, obs_recorded
            )
        else:
            # ---- 2. round-0 candidate ---------------------------------------
            if ctx.arm in ("A", "B"):
                # byte-identical initial prompt in Arms A and B (control fairness)
                first_user_msg = impl_initial_user(initial_rows)
                resp = _model_call(ctx, "implementer",
                                   messages(IMPL_SYSTEM, first_user_msg), 0,
                                   {"phase": "initial", "arm": ctx.arm})
            else:  # Arm C: ledger -> analyst -> spec -> implementer
                # Fix C: the initial Analyst call is budget-guarded too.
                try:
                    user, _omitted, _ids = _guard_analyst_prompt(
                        ctx, 0, observations=initial_rows, cexs=[], claims=[],
                        events=[], current_spec=None, spec_version=0,
                        spec_sha256=None, spec_state=None, is_initial=True)
                except PromptBudgetExceeded as exc:
                    ctx.notes.append(str(exc))
                    status = RESULT_ERROR
                    failure_category = CATEGORY_PROMPT_BUDGET
                    raise _RoundAbort()
                resp = _model_call(ctx, "analyst", messages(ANALYST_SYSTEM, user), 0,
                                   {"phase": "initial_analysis", "arm": "C"})
                spec, claims, warn = _parse_analyst_reply(resp.text)
                if warn:
                    ctx.notes.append(f"analyst round0: {warn}")
                _apply_claims(ctx, claims, rnd=0)
                if spec is None:
                    ctx.notes.append("analyst produced no specification")
                _apply_spec_update(ctx, spec, 0, warn)
                spec = ctx.effective_spec
                first_user_msg = impl_spec_user(
                    spec, None,
                    verified_evidence=_verified_evidence_for_c(initial_rows, []),
                    spec_state=ctx.last_spec_state)
                resp = _model_call(ctx, "implementer",
                                   messages(IMPL_SYSTEM, first_user_msg), 0,
                                   {"phase": "initial", "arm": "C"})
            source = extract_c_source(resp.text)
            if source is None:
                ctx.notes.append("round-0 reply contained no code block")
            else:
                _save_candidate_source(ctx, source, 0, "initial")
            candidate, compile_error = _build_candidate(ctx, source, 0, first_user_msg)
            ctx.round_compiles[0] = bool(candidate is not None and candidate.ok)
            if ctx.arm == "C":
                _record_c_compile_events(ctx, 0, candidate, previous_valid=False)

            # ---- 3. differential test on the refinement pool ----------------
            disclosed_cexps: list[Counterexample] = []

            def run_diff(round_no: int = 0,
                         phase: str = "initial") -> list[Counterexample]:
                if candidate is None or candidate.broken:
                    ctx.emit_event(
                        "differential_test.completed",
                        {"round": round_no, "phase": phase, "executed": False,
                         "reason": "candidate_broken_or_absent",
                         "inputs": 0, "counterexamples": 0,
                         "oracle_execs": 0, "candidate_execs": 0},
                        round=round_no,
                    )
                    return []
                if not ctx.oracle_budget_left() or not ctx.cand_budget_left():
                    ctx.notes.append("execution budget exhausted; diff skipped")
                    ctx.emit_event(
                        "differential_test.completed",
                        {"round": round_no, "phase": phase, "executed": False,
                         "reason": "execution_budget_exhausted",
                         "inputs": 0, "counterexamples": 0,
                         "oracle_execs": 0, "candidate_execs": 0},
                        round=round_no,
                    )
                    return []
                cexps, _oracle_execs, c_execs = diff_test(
                    ctx.oracle, candidate, ctx.refinement,
                    timeout=ctx.limits.timeout_s, mem_mb=ctx.limits.mem_mb,
                    out_cap=ctx.limits.out_cap_bytes,
                    oracle_cache=ctx.oracle_cache)
                ctx.cand_execs += c_execs
                ctx.emit_event(
                    "differential_test.completed",
                    {"round": round_no, "phase": phase, "executed": True,
                     "inputs": len(ctx.refinement),
                     "counterexamples": len(cexps),
                     "oracle_execs": _oracle_execs,
                     "candidate_execs": c_execs},
                    round=round_no,
                )
                return cexps

            pool = run_diff(0, "initial")
            if candidate is not None and not candidate.broken:
                final_mismatch_ids = {c.input for c in pool}
            else:
                final_mismatch_ids = None
            # Round-0 counterexamples are RECORDED only.  They reach any model
            # role solely through the per-round disclosure cap (select_new).
            _record_counterexamples(ctx, pool, 0, recorded)
            if candidate is None or candidate.broken:
                ctx.notes.append("round-0 candidate does not compile")

            # ---- 4. refinement rounds (Arms B and C only) -------------------
            if ctx.arm == "A":
                rounds_used = 0
            else:
                for rnd in range(1, ctx.budgets.rounds_max + 1):
                    if not ctx.time_left():
                        ctx.notes.append("wall-clock budget exhausted before round")
                        break
                    if not ctx.cand_budget_left():
                        ctx.notes.append("candidate-execution budget exhausted")
                        break
                    # re-evaluate the current candidate over the refinement pool
                    if candidate is not None and not candidate.broken:
                        pool = run_diff(rnd, "refinement")
                        final_mismatch_ids = {c.input for c in pool}
                        # recurrence tracking for already-disclosed mismatches
                        for cx in pool:
                            if cx.input in disclosed:
                                cid = recorded.get(cx.input.hex())
                                if cid:
                                    ctx.ledger.bump_recurrence(cid)
                        fresh = _record_counterexamples(ctx, pool, rnd, recorded)
                    else:
                        fresh = []  # broken candidate: feedback = compile error

                    selected = select_new(fresh, disclosed,
                                          ctx.budgets.counterexamples_per_round)
                    has_compile_error = candidate is None or candidate.broken
                    if not selected and not has_compile_error:
                        ctx.emit_event(
                            "refinement.round.completed",
                            {"round": rnd, "reason": "converged",
                             "selected_counterexamples": 0,
                             "candidate_compiles": bool(candidate and candidate.ok),
                             "aborted": False},
                            round=rnd,
                        )
                        break  # converged: no new counterexamples
                    rounds_used = rnd
                    if selected:
                        for cx in selected:
                            disclosed.add(cx.input)
                            _disclose(ctx, cx, rnd, obs_recorded)
                            disclosed_cexps.append(cx)
                    if not ctx.calls_left() or not ctx.time_left():
                        ctx.notes.append("budget exhausted before refinement call")
                        status = RESULT_BUDGET
                        ctx.emit_event(
                            "refinement.round.completed",
                            {"round": rnd, "reason": "budget_exhausted_before_call",
                             "selected_counterexamples": len(selected),
                             "candidate_compiles": bool(candidate and candidate.ok),
                             "aborted": True},
                            round=rnd,
                        )
                        break

                    ctx.emit_event(
                        "refinement.round.started",
                        {"round": rnd,
                         "selected_counterexamples": len(selected),
                         "has_compile_error": has_compile_error,
                         "candidate_compiles": bool(candidate and candidate.ok)},
                        round=rnd,
                    )

                    # ---- feedback to the model, per arm ----------------------
                    if ctx.arm == "B":
                        candidate, compile_error, abort = _b_refinement_exchange(
                            ctx, rnd, selected, source, candidate, compile_error,
                            has_compile_error)
                        ctx.emit_event(
                            "refinement.round.completed",
                            {"round": rnd, "reason": "exchange",
                             "selected_counterexamples": len(selected),
                             "candidate_compiles": bool(candidate and candidate.ok),
                             "aborted": abort is not None},
                            round=rnd,
                        )
                        if abort is not None:
                            if abort.note:
                                ctx.notes.append(abort.note)
                            if abort.status is not None:
                                status = abort.status
                                failure_category = abort.category or failure_category
                            break
                    else:  # Arm C: analyst mediates through the ledger + spec
                        spec, source, candidate, compile_error, abort = \
                            _c_refinement_exchange(
                                ctx, rnd, initial_rows, disclosed_cexps, selected,
                                spec, source, candidate, compile_error,
                                has_compile_error)
                        ctx.emit_event(
                            "refinement.round.completed",
                            {"round": rnd, "reason": "exchange",
                             "selected_counterexamples": len(selected),
                             "candidate_compiles": bool(candidate and candidate.ok),
                             "aborted": abort is not None},
                            round=rnd,
                        )
                        if abort is not None:
                            if abort.note:
                                ctx.notes.append(abort.note)
                            if abort.status is not None:
                                status = abort.status
                                failure_category = abort.category or failure_category
                            break

        # ---- 5. counterexample resolution status -------------------------
        if final_mismatch_ids is not None:
            for row in ctx.ledger.counterexamples(ctx.run_id):
                if not row["disclosed"]:
                    continue
                inp = bytes.fromhex(row["input_hex"])
                ok_final = (candidate is not None and candidate.ok
                            and inp not in final_mismatch_ids)
                ctx.ledger.resolve_counterexample(
                    row["cex_id"], "resolved" if ok_final else "open")

        if (candidate is None or candidate.broken) and status == RESULT_OK:
            status = RESULT_BROKEN
    except BudgetExhausted as exc:
        ctx.notes.append(str(exc))
        status = RESULT_BUDGET
    except _RoundAbort:
        pass
    except PromptBudgetExceeded as exc:
        ctx.notes.append(str(exc))
        status = RESULT_ERROR
        failure_category = CATEGORY_PROMPT_BUDGET
    except ModelCallError as exc:
        # a failed model call is a classified backend failure, not an
        # "unexpected" crash; the run record survives with diagnostics
        ctx.notes.append(str(exc))
        status = RESULT_ERROR
        failure_category = CATEGORY_MODEL_CALL
    except Exception as exc:  # noqa: BLE001 - keep run record on unexpected failure
        ctx.notes.append(f"unexpected error: {type(exc).__name__}: {exc}")
        status = RESULT_ERROR
        failure_category = CATEGORY_INFRASTRUCTURE

    # ---- terminal state (P4-OP): SCORED or NO_CANDIDATE ----------------
    terminal = _terminal_candidate(ctx)
    if status == RESULT_BUDGET:
        # budget exhaustion is its own category; it may follow a model-call
        # record, which is preserved verbatim above
        failure_category = CATEGORY_BUDGET
    technically_failed = status in (RESULT_ERROR, RESULT_BUDGET)
    mf = ctx.model_failure or {}
    technical_failure = {
        "present": technically_failed,
        "category": failure_category if technically_failed else None,
        "stage": mf.get("stage"),
        "round": mf.get("round"),
        "call_type": mf.get("call_type"),
        "finish_reason": mf.get("finish_reason"),
        # the failure left no candidate at all (predefined 0.0 in ITT)
        "initial_generation": bool(technically_failed and not terminal["present"]),
        # the failure happened while a candidate already existed, so the run
        # stays SCORED on that terminal candidate (refinement-stage failure)
        "refinement": bool(technically_failed and terminal["present"]),
        "candidate_available": terminal["present"],
        "model_calls_used": ctx.model_calls,
        "http_attempts": ctx.http_attempts,
    }
    outcome = OUTCOME_SCORED if terminal["present"] else OUTCOME_NO_CANDIDATE

    ended = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    result = {
        "run_id": ctx.run_id,
        "target_id": ctx.target_id,
        "arm": ctx.arm,
        "rep": ctx.rep,
        "seed": ctx.seed,
        "model": ctx.backend.model_id,
        "backend": ctx.backend.describe(),
        "experimental": bool(ctx.backend.experimental),
        "prompt_version": PROMPT_VERSION,
        "status": status,
        "started_at": started,
        "ended_at": ended,
        "wall_clock_s": round(time.time() - ctx.wall_start, 3),
        "rounds_used": rounds_used,
        "model_calls": ctx.model_calls,
        "http_attempts": ctx.http_attempts,
        "usage": {
            "available": ctx.usage_unavailable < ctx.model_calls,
            "prompt_tokens": ctx.prompt_tokens,
            "completion_tokens": ctx.completion_tokens,
            "calls_without_usage": ctx.usage_unavailable,
        },
        "oracle_execs": ctx.oracle.exec_count,
        "candidate_execs": ctx.cand_execs,
        "compile_attempts": ctx.compile_attempts,
        "compile_failures": ctx.compile_failures,
        "compile_diagnostics": ctx.compile_diagnostics,
        "counterexamples_disclosed": len(disclosed),
        "counterexamples_recorded": len(recorded),
        "final_candidate_compiles": bool(candidate is not None and candidate.ok),
        # ---- terminal-candidate metadata (P4-OP) ------------------------
        # present=false  -> NO_CANDIDATE: predefined primary agreement 0.0,
        #                   still counted in the ITT denominator
        # present=true   -> SCORED: measured held-out agreement of the
        #                   terminal candidate (0.0 if compiles=false)
        "outcome": outcome,
        "final_candidate": terminal,
        "technical_failure": technical_failure,
        # ---- Arm C architectural repairs (Fix B / Fix C) ----------------
        "spec_version": ctx.spec_version,
        "spec_sha256": ctx.spec_sha256,
        "last_spec_state": ctx.last_spec_state,
        "spec_updates": ctx.spec_updates,
        "spec_deltas": ctx.spec_deltas,
        "omitted_evidence": ctx.omitted_evidence,
        "prompt_budget_checks": ctx.prompt_budget_checks,
        "compile_events": ctx.compile_events,
        "compile_events_delivered": ctx.compile_events_delivered,
        "tool_invocations": ctx.tool_invocations,
        "planner_decisions": ctx.planner_decisions,
        "tournaments": ctx.tournaments,
        "ctap_enabled": bool(ctx.ctap_enabled) if ctx.arm == "D" else None,
        "deep_re": bool(ctx.deep_re) if ctx.arm == "D" else False,
        "deep_re_summary": ctx.deep_re_summary if ctx.arm == "D" else None,
        "agent_mode": ctx.agent_mode if ctx.arm == "D" else None,
        "agent_llm_usage": ctx.agent_llm_usage if ctx.arm == "D" else None,
        "action_instances": ctx.action_instances,
        "agent_proposals": ctx.agent_proposals,
        "authorized_reuses": ctx.authorized_reuses,
        "executions": ctx.executions,
        "stop_reason": ctx.stop_reason,
        "provenance": provenance_run_block(ctx.provenance),
        "failure_category": failure_category,
        "model_failure": ctx.model_failure,
        "notes": ctx.notes,
    }
    ctx.emit_event(
        "run.finished",
        {"status": status, "outcome": outcome,
         "terminal_candidate": terminal,
         "rounds_used": rounds_used,
         "model_calls": ctx.model_calls,
         "http_attempts": ctx.http_attempts,
         "oracle_execs": ctx.oracle.exec_count,
         "candidate_execs": ctx.cand_execs,
         "compile_attempts": ctx.compile_attempts,
         "compile_failures": ctx.compile_failures,
         "counterexamples_recorded": len(recorded),
         "counterexamples_disclosed": len(disclosed),
         "failure_category": failure_category,
         "final_candidate_compiles": bool(candidate is not None and candidate.ok),
         "wall_clock_s": round(time.time() - ctx.wall_start, 3)},
        round=rounds_used,
    )
    ledger_status = ("completed" if status in (RESULT_OK, RESULT_BROKEN)
                     else status)
    if status == RESULT_BUDGET:
        ledger_status = "budget_exhausted"
    elif status == RESULT_ERROR:
        ledger_status = "error"
    ctx.ledger.finish_run(ctx.run_id, ledger_status)
    ctx.out_dir.mkdir(parents=True, exist_ok=True)
    (ctx.out_dir / "run_result.json").write_text(json.dumps(result, indent=2),
                                                 encoding="utf-8")
    return result
