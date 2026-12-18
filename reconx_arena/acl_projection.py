"""FIPA-ACL projection of real ReconX execution events.

Every message is a projection of exactly one source event. There are no
fabricated replies, no AGREE/REFUSE performatives, and no inferred social
content. A reply reference is emitted only when the source event carries a
real ``parent_event_id`` recorded by the instrumentation.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

ACL_SCHEMA_VERSION = "reconx-acl-v1"

PARTICIPANTS: dict[str, dict[str, Any]] = {
    "orchestrator": {
        "id": "orchestrator", "name": "Orchestrator",
        "kind": "coordinator", "llm": False,
        "description": "Runs the fixed ReconX Baseline B schedule and discloses selected evidence.",
    },
    "implementer": {
        "id": "implementer", "name": "Implementer",
        "kind": "model", "llm": True,
        "description": "The only LLM role: proposes C source from examples and disclosed feedback.",
    },
    "oracle": {
        "id": "oracle", "name": "Oracle",
        "kind": "process", "llm": False,
        "description": "Executes the reference binary on inputs and returns observations.",
    },
    "differential_tester": {
        "id": "differential_tester", "name": "Differential Tester",
        "kind": "process", "llm": False,
        "description": "Compares oracle and candidate observations and records counterexamples.",
    },
    "compiler_runtime": {
        "id": "compiler_runtime", "name": "Compiler / Runtime",
        "kind": "toolchain", "llm": False,
        "description": "Compiles candidate C and reports compiler exit status and diagnostics.",
    },
}

# (sender, receiver, performative) for each actual event type.
_MAPPING: dict[str, tuple[str, str, str]] = {
    "run.started": ("orchestrator", "all", "inform"),
    "oracle.initial_observations": ("oracle", "orchestrator", "inform"),
    "model.call.requested": ("orchestrator", "implementer", "request"),
    "model.call.completed": ("implementer", "orchestrator", "inform"),
    "model.call.failed": ("implementer", "orchestrator", "failure"),
    "candidate.saved": ("implementer", "orchestrator", "inform"),
    "candidate.compiled": ("compiler_runtime", "orchestrator", "inform"),
    "differential_test.completed": ("differential_tester", "orchestrator", "inform"),
    "counterexample.recorded": ("differential_tester", "orchestrator", "inform"),
    "counterexample.disclosed": ("orchestrator", "implementer", "inform"),
    "refinement.round.started": ("orchestrator", "implementer", "inform"),
    "refinement.round.completed": ("orchestrator", "all", "inform"),
    "run.finished": ("orchestrator", "all", "inform"),
}


def _summary(event_type: str, payload: dict[str, Any]) -> str:
    if event_type == "run.started":
        return (f"Baseline B run started for target {payload.get('target')} "
                f"(model {payload.get('model')}, round limit {payload.get('rounds_max')}).")
    if event_type == "oracle.initial_observations":
        return f"Oracle recorded {payload.get('count')} initial observations."
    if event_type == "model.call.requested":
        return (f"Implementer call {payload.get('call_seq')} requested in round "
                f"{payload.get('round')} ({payload.get('prompt_chars')} prompt chars).")
    if event_type == "model.call.completed":
        return (f"Implementer call {payload.get('call_seq')} completed: "
                f"ok={payload.get('ok')}, response_chars={payload.get('response_chars')}.")
    if event_type == "model.call.failed":
        return f"Implementer call {payload.get('call_seq')} failed: {payload.get('error')}."
    if event_type == "candidate.saved":
        return (f"Candidate {payload.get('path')} saved for round {payload.get('round')} "
                f"(sha256 {str(payload.get('sha256'))[:12]}...).")
    if event_type == "candidate.compiled":
        return (f"Compilation attempt {payload.get('attempt')} in round "
                f"{payload.get('round')}: ok={payload.get('ok')} "
                f"(compiler exit {payload.get('compiler_exit')}).")
    if event_type == "differential_test.completed":
        if not payload.get("executed"):
            return (f"Differential test in round {payload.get('round')} skipped: "
                    f"{payload.get('reason')}.")
        return (f"Differential test in round {payload.get('round')} executed on "
                f"{payload.get('inputs')} inputs and found "
                f"{payload.get('counterexamples')} counterexamples.")
    if event_type == "counterexample.recorded":
        return (f"Counterexample {payload.get('cex_id')} recorded in round "
                f"{payload.get('round')} on fields {payload.get('fields')}.")
    if event_type == "counterexample.disclosed":
        return (f"Counterexample {payload.get('cex_id')} disclosed to the Implementer "
                f"in round {payload.get('round')}.")
    if event_type == "refinement.round.started":
        return (f"Refinement round {payload.get('round')} started with "
                f"{payload.get('selected_counterexamples')} selected counterexample(s).")
    if event_type == "refinement.round.completed":
        return (f"Refinement round {payload.get('round')} completed "
                f"({payload.get('reason')}).")
    if event_type == "run.finished":
        return (f"Run finished with status {payload.get('status')} and outcome "
                f"{payload.get('outcome')} after {payload.get('rounds_used')} refinement round(s).")
    return event_type


def _message_for(event: dict[str, Any], reply_to: str | None) -> dict[str, Any] | None:
    event_type = str(event.get("type") or "")
    mapping = _MAPPING.get(event_type)
    if mapping is None:
        return None
    sender, receiver, performative = mapping
    payload = event.get("payload") or {}
    if event_type == "model.call.completed" and not payload.get("ok", False):
        performative = "failure"
    seq = int(event.get("seq", 0))
    event_id = str(event.get("event_id") or f"{event.get('run_id')}:{seq:06d}")
    return {
        "schema_version": ACL_SCHEMA_VERSION,
        "message_id": f"acl:{event_id}",
        "conversation_id": str(event.get("run_id") or ""),
        "source_event_id": event_id,
        "source_seq": seq,
        "source_event_type": event_type,
        "timestamp": event.get("timestamp"),
        "round": event.get("round"),
        "performative": performative,
        "sender": sender,
        "receiver": receiver,
        "reply_to": reply_to,
        "content": {
            "summary": _summary(event_type, payload),
            "payload": payload,
        },
        "provenance": {
            "run_id": event.get("run_id"),
            "event_id": event_id,
            "event_seq": seq,
            "event_type": event_type,
            "event_actor": event.get("actor"),
            "correlation_id": event.get("correlation_id"),
            "parent_event_id": event.get("parent_event_id"),
            "recorded_at": event.get("timestamp"),
        },
    }


def project_events(events: Iterable[dict[str, Any]], *, after: int = 0) -> list[dict[str, Any]]:
    """Project events (sorted by seq) into ACL messages.

    ``after`` filters by source sequence, matching the SSE resume contract.
    """
    ordered = sorted(
        (e for e in events if int(e.get("seq", 0)) > after),
        key=lambda e: int(e.get("seq", 0)),
    )
    message_id_by_event: dict[str, str] = {}
    messages: list[dict[str, Any]] = []
    for event in ordered:
        event_id = str(event.get("event_id") or "")
        parent = event.get("parent_event_id")
        reply_to = message_id_by_event.get(str(parent)) if parent else None
        message = _message_for(event, reply_to)
        if message is None:
            continue
        messages.append(message)
        message_id_by_event[event_id] = message["message_id"]
    return messages


def filter_messages(
    messages: Iterable[dict[str, Any]],
    *,
    participant: str | None = None,
    performative: str | None = None,
    round: int | None = None,
    query: str | None = None,
    after_seq: int = 0,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    needle = (query or "").strip().lower()
    for message in messages:
        if int(message.get("source_seq", 0)) <= after_seq:
            continue
        if participant and participant not in (
            message.get("sender"), message.get("receiver")
        ):
            continue
        if performative and message.get("performative") != performative:
            continue
        if round is not None and message.get("round") != round:
            continue
        if needle:
            haystack = json.dumps(message, sort_keys=True).lower()
            if needle not in haystack:
                continue
        out.append(message)
    return out
