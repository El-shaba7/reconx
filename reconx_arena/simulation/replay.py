"""Deterministic replay of a persisted simulation journal.

Replay reads the journal only.  It never re-executes decision policies and
never invokes ReconX.  Each replayed event reconstructs the world state by
applying the recorded payloads in seq order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .journal import SimJournal, load_sim_journal


@dataclass
class ReplayState:
    index: int
    tick: int
    world: dict[str, Any]
    counters: dict[str, int]
    events: list[dict[str, Any]]
    terminal: dict[str, Any] | None


class SimReplayController:
    """State machine over a validated simulation journal.  No execution."""

    def __init__(self, journal: SimJournal) -> None:
        self.journal = journal
        self.events: list[dict[str, Any]] = list(journal.events)
        self.index = 0
        self.world: dict[str, Any] = {}
        self.counters: dict[str, int] = {
            "moves": 0,
            "interactions": 0,
            "messages": 0,
            "rejections": 0,
            "observations": 0,
        }
        self.terminal: dict[str, Any] | None = None
        self._apply_initial()

    def _apply_initial(self) -> None:
        """Find the first run.started event for initial state."""
        for ev in self.events:
            if ev.get("type") == "run.started":
                payload = ev.get("payload", {})
                if "world_state" in payload:
                    self.world = payload["world_state"]
                break

    def _apply_event(self, ev: dict[str, Any]) -> None:
        etype = ev.get("type", "")
        payload = ev.get("payload", {})
        if etype == "agent.moved":
            self.counters["moves"] += 1
        elif etype == "agent.interacted":
            self.counters["interactions"] += 1
        elif etype == "agent.messaged":
            self.counters["messages"] += 1
        elif etype == "agent.action_rejected":
            self.counters["rejections"] += 1
        elif etype == "agent.observed":
            self.counters["observations"] += 1
        elif etype == "run.finished":
            self.terminal = payload
        if "world_state" in payload:
            self.world = payload["world_state"]

    def state(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "tick": self.events[self.index - 1]["tick"] if self.index > 0 else 0,
            "world": self.world,
            "counters": dict(self.counters),
            "terminal": self.terminal,
            "total_events": len(self.events),
        }

    def step(self) -> dict[str, Any]:
        if self.index >= len(self.events):
            return self.state()
        self._apply_event(self.events[self.index])
        self.index += 1
        return self.state()

    def next(self) -> dict[str, Any]:
        return self.step()

    def reset(self) -> dict[str, Any]:
        self.index = 0
        self.world = {}
        self.counters = {
            "moves": 0,
            "interactions": 0,
            "messages": 0,
            "rejections": 0,
            "observations": 0,
        }
        self.terminal = None
        self._apply_initial()
        return self.state()


def replay_journal(path: str | Path, *, allow_incomplete: bool = False) -> dict[str, Any]:
    journal = load_sim_journal(path)
    if journal.meta.get("errors") and not allow_incomplete:
        return {
            "error": "journal has errors",
            "errors": journal.meta["errors"],
            "index": 0,
            "terminal": None,
        }
    controller = SimReplayController(journal)
    while controller.index < len(controller.events):
        controller.step()
    return controller.state()
