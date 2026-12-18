"""Deterministic replay of a persisted ReconX event journal.

Replay reads only the journal. It imports no adapter and calls no model,
oracle, compiler or differential tester. Identical journals produce identical
state sequences.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .acl_projection import PARTICIPANTS, project_events
from .events import Journal, read_journal

# Fixed courtyard anchors (the frontend uses the same logical layout).
ANCHORS: dict[str, tuple[float, float]] = {
    "orchestrator": (480.0, 270.0),
    "implementer": (230.0, 330.0),
    "oracle": (480.0, 100.0),
    "differential_tester": (730.0, 330.0),
    "compiler_runtime": (480.0, 440.0),
}

# Small deterministic offsets when a participant acts. They depend only on
# the event sequence and round, never on wall-clock time or randomness.
_ACTIVE_OFFSETS: dict[str, tuple[float, float]] = {
    "implementer": (-24.0, 0.0),
    "oracle": (0.0, -18.0),
    "differential_tester": (24.0, 0.0),
    "compiler_runtime": (0.0, 18.0),
    "orchestrator": (0.0, 0.0),
}


def load_journal(path: str | Path) -> Journal:
    return read_journal(path)


def _event_state(event: dict[str, Any]) -> dict[str, str]:
    """Participant state transitions caused by one real event."""
    event_type = event.get("type")
    if event_type == "run.started":
        return {"orchestrator": "coordinating", "implementer": "idle",
                "oracle": "idle", "differential_tester": "idle",
                "compiler_runtime": "idle"}
    if event_type == "oracle.initial_observations":
        return {"oracle": "observing"}
    if event_type == "model.call.requested":
        return {"orchestrator": "coordinating", "implementer": "thinking"}
    if event_type == "model.call.completed":
        return {"implementer": "idle"}
    if event_type == "model.call.failed":
        return {"implementer": "error", "orchestrator": "coordinating"}
    if event_type == "candidate.saved":
        return {"implementer": "produced", "orchestrator": "coordinating"}
    if event_type == "candidate.compiled":
        ok = bool((event.get("payload") or {}).get("ok"))
        return {"compiler_runtime": "success" if ok else "error"}
    if event_type == "differential_test.completed":
        return {"differential_tester": "testing"}
    if event_type == "counterexample.recorded":
        return {"differential_tester": "found"}
    if event_type == "counterexample.disclosed":
        return {"orchestrator": "disclosing", "implementer": "refining"}
    if event_type == "refinement.round.started":
        return {"implementer": "refining", "orchestrator": "coordinating"}
    if event_type == "refinement.round.completed":
        return {"orchestrator": "coordinating"}
    if event_type == "run.finished":
        return {"orchestrator": "done", "implementer": "done",
                "oracle": "done", "differential_tester": "done",
                "compiler_runtime": "done"}
    return {}


def _position(participant: str, state: str, seq: int, round_no: int | None) -> tuple[float, float]:
    x, y = ANCHORS[participant]
    if state in ("idle", "done"):
        return x, y
    dx, dy = _ACTIVE_OFFSETS[participant]
    # Deterministic micro-movement: alternates by round and seq parity.
    parity = 1.0 if seq % 2 else -1.0
    rnd = 1.0 if (round_no or 0) % 2 else -1.0
    return x + dx * rnd, y + dy * parity


def _counter_snapshot(counters: dict[str, int]) -> dict[str, int]:
    return dict(counters)


@dataclass
class ReplayState:
    index: int
    last_seq: int
    complete: bool
    current_round: int | None
    participants: dict[str, dict[str, Any]]
    counters: dict[str, int]
    timeline: list[dict[str, Any]]
    acl: list[dict[str, Any]]
    candidate_lifecycle: list[dict[str, Any]]
    terminal: dict[str, Any] | None


class ReplayController:
    """State machine over a validated journal. No execution is performed."""

    def __init__(self, journal: Journal, *, allow_incomplete: bool = False) -> None:
        self.journal = journal
        self.events = list(journal.events)
        self.allow_incomplete = allow_incomplete
        self.index = 0
        self.playing = False
        self.speed = 1.0
        self._participants: dict[str, dict[str, Any]] = {
            pid: {
                "id": pid,
                "name": meta["name"],
                "kind": meta["kind"],
                "llm": meta["llm"],
                "state": "idle",
                "x": ANCHORS[pid][0],
                "y": ANCHORS[pid][1],
                "last_event_seq": 0,
                "last_event_type": None,
            }
            for pid, meta in PARTICIPANTS.items()
        }
        self._counters: dict[str, int] = {
            "model_calls_requested": 0,
            "model_calls_completed": 0,
            "model_call_failures": 0,
            "candidates_saved": 0,
            "compilations": 0,
            "compile_failures": 0,
            "differential_tests": 0,
            "counterexamples_recorded": 0,
            "counterexamples_disclosed": 0,
            "refinement_rounds_started": 0,
            "refinement_rounds_completed": 0,
        }
        self._timeline: list[dict[str, Any]] = []
        self._candidates: list[dict[str, Any]] = []
        self._terminal: dict[str, Any] | None = None
        self._current_round: int | None = None
        self._last_seq = 0
        self._apply_until(0)

    # ------------------------------------------------------------- controls
    def reset(self) -> dict[str, Any]:
        self.index = 0
        self.playing = False
        self._participants = {
            pid: {
                **self._participants[pid],
                "state": "idle",
                "x": ANCHORS[pid][0],
                "y": ANCHORS[pid][1],
                "last_event_seq": 0,
                "last_event_type": None,
            }
            for pid in PARTICIPANTS
        }
        self._counters = {key: 0 for key in self._counters}
        self._timeline = []
        self._candidates = []
        self._terminal = None
        self._current_round = None
        self._last_seq = 0
        return self.state()

    def play(self) -> dict[str, Any]:
        if not self.journal.complete and not self.allow_incomplete:
            raise ValueError(
                "journal is incomplete; replay may be inspected step-by-step but "
                "cannot be presented as a complete playback")
        self.playing = True
        return self.state()

    def pause(self) -> dict[str, Any]:
        self.playing = False
        return self.state()

    def set_speed(self, speed: float) -> dict[str, Any]:
        self.speed = max(0.25, min(8.0, float(speed)))
        return self.state()

    def step(self, count: int = 1) -> dict[str, Any]:
        target = min(len(self.events), self.index + max(0, int(count)))
        self._apply_until(target)
        return self.state()

    def seek(self, index: int) -> dict[str, Any]:
        index = max(0, min(len(self.events), int(index)))
        if index < self.index:
            self.reset()
        self._apply_until(index)
        return self.state()

    def seek_seq(self, seq: int) -> dict[str, Any]:
        index = 0
        for i, event in enumerate(self.events):
            if int(event.get("seq", 0)) <= seq:
                index = i + 1
            else:
                break
        return self.seek(index)

    # ----------------------------------------------------------- navigation
    def _find_next(self, predicate) -> int | None:
        for i in range(self.index, len(self.events)):
            if predicate(self.events[i]):
                return i + 1
        return None

    def next_round(self) -> dict[str, Any]:
        found = self._find_next(
            lambda e: e.get("type") == "refinement.round.started"
            and e.get("round") != self._current_round)
        return self.seek(found) if found is not None else self.state()

    def next_counterexample(self) -> dict[str, Any]:
        found = self._find_next(
            lambda e: e.get("type") in ("counterexample.recorded", "counterexample.disclosed"))
        return self.seek(found) if found is not None else self.state()

    def next_compilation(self) -> dict[str, Any]:
        found = self._find_next(lambda e: e.get("type") == "candidate.compiled")
        return self.seek(found) if found is not None else self.state()

    # --------------------------------------------------------------- state
    def _apply_until(self, target: int) -> None:
        target = max(0, min(len(self.events), int(target)))
        while self.index < target:
            self._apply(self.events[self.index])
            self.index += 1
        self._last_seq = (
            int(self.events[self.index - 1].get("seq", 0)) if self.index else 0
        )

    def _apply(self, event: dict[str, Any]) -> None:
        event_type = str(event.get("type") or "")
        payload = event.get("payload") or {}
        seq = int(event.get("seq", 0))
        round_no = event.get("round")
        if isinstance(round_no, int):
            self._current_round = round_no
        for pid, state in _event_state(event).items():
            participant = self._participants[pid]
            participant["state"] = state
            participant["last_event_seq"] = seq
            participant["last_event_type"] = event_type
            x, y = _position(pid, state, seq, round_no)
            participant["x"], participant["y"] = round(x, 2), round(y, 2)

        if event_type == "model.call.requested":
            self._counters["model_calls_requested"] += 1
        elif event_type == "model.call.completed":
            self._counters["model_calls_completed"] += 1
        elif event_type == "model.call.failed":
            self._counters["model_call_failures"] += 1
        elif event_type == "candidate.saved":
            self._counters["candidates_saved"] += 1
            self._candidates.append({
                "seq": seq, "round": round_no, "tag": payload.get("tag"),
                "path": payload.get("path"), "sha256": payload.get("sha256"),
                "state": "saved",
            })
        elif event_type == "candidate.compiled":
            self._counters["compilations"] += 1
            if not payload.get("ok"):
                self._counters["compile_failures"] += 1
            if self._candidates:
                self._candidates[-1]["compiled"] = bool(payload.get("ok"))
                self._candidates[-1]["compiler_exit"] = payload.get("compiler_exit")
        elif event_type == "differential_test.completed":
            if payload.get("executed"):
                self._counters["differential_tests"] += 1
        elif event_type == "counterexample.recorded":
            self._counters["counterexamples_recorded"] += 1
        elif event_type == "counterexample.disclosed":
            self._counters["counterexamples_disclosed"] += 1
        elif event_type == "refinement.round.started":
            self._counters["refinement_rounds_started"] += 1
        elif event_type == "refinement.round.completed":
            self._counters["refinement_rounds_completed"] += 1
        elif event_type == "run.finished":
            self._terminal = {
                "seq": seq, "status": payload.get("status"),
                "outcome": payload.get("outcome"),
                "terminal_candidate": payload.get("terminal_candidate"),
                "rounds_used": payload.get("rounds_used"),
                "counters": payload,
            }

        self._timeline.append({
            "seq": seq,
            "event_id": event.get("event_id"),
            "type": event_type,
            "round": round_no,
            "timestamp": event.get("timestamp"),
            "actor": event.get("actor"),
            "summary": _timeline_summary(event_type, payload),
        })

    def state(self) -> dict[str, Any]:
        return {
            "run_id": self.journal.run_id,
            "journal": str(self.journal.path),
            "complete": self.journal.complete,
            "errors": list(self.journal.errors),
            "warnings": list(self.journal.warnings),
            "index": self.index,
            "total_events": len(self.events),
            "last_seq": self._last_seq,
            "playing": self.playing,
            "speed": self.speed,
            "current_round": self._current_round,
            "participants": [self._participants[pid] for pid in PARTICIPANTS],
            "counters": _counter_snapshot(self._counters),
            "timeline": list(self._timeline),
            "acl": project_events(self.events[: self.index]),
            "candidate_lifecycle": list(self._candidates),
            "terminal": self._terminal,
        }

    def snapshot(self) -> dict[str, Any]:
        return self.state()


def _timeline_summary(event_type: str, payload: dict[str, Any]) -> str:
    if event_type == "run.started":
        return f"run started: target={payload.get('target')} model={payload.get('model')}"
    if event_type == "oracle.initial_observations":
        return f"oracle observations: {payload.get('count')}"
    if event_type == "model.call.requested":
        return f"model call requested: role={payload.get('role')} round={payload.get('round')}"
    if event_type == "model.call.completed":
        return f"model call completed: ok={payload.get('ok')}"
    if event_type == "model.call.failed":
        return f"model call failed: {payload.get('error')}"
    if event_type == "candidate.saved":
        return f"candidate saved: {payload.get('path')}"
    if event_type == "candidate.compiled":
        return f"compilation: ok={payload.get('ok')} exit={payload.get('compiler_exit')}"
    if event_type == "differential_test.completed":
        return (f"differential test: executed={payload.get('executed')} "
                f"counterexamples={payload.get('counterexamples')}")
    if event_type == "counterexample.recorded":
        return f"counterexample recorded: {payload.get('cex_id')}"
    if event_type == "counterexample.disclosed":
        return f"counterexample disclosed: {payload.get('cex_id')}"
    if event_type == "refinement.round.started":
        return f"refinement round {payload.get('round')} started"
    if event_type == "refinement.round.completed":
        return f"refinement round {payload.get('round')} completed: {payload.get('reason')}"
    if event_type == "run.finished":
        return (f"run finished: status={payload.get('status')} "
                f"outcome={payload.get('outcome')}")
    return event_type


def replay_journal(path: str | Path, *, allow_incomplete: bool = False) -> dict[str, Any]:
    controller = ReplayController(load_journal(path), allow_incomplete=allow_incomplete)
    return controller.state()
