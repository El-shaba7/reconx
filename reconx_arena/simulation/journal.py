"""Append-only simulation event journal.

This journal is separate from the ReconX execution journal
(``reconx_arena.events``).  Simulation events carry ``provenance: "simulation"``;
ReconX events carry ``provenance: "reconx"``.  The two streams are never merged
without preserving provenance.

The journal supports deterministic replay: given the same initial state and
the same recorded event sequence, replay reconstructs identical world states
without re-executing policies or running ReconX.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

JOURNAL_NAME = "simulation_events.jsonl"
META_NAME = "simulation.meta.json"


@dataclass
class SimJournal:
    path: Path
    run_id: str
    events: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    closed: bool = False
    _seq: int = 0

    def event_count(self) -> int:
        return len(self.events)

    def last_seq(self) -> int:
        return self.events[-1]["seq"] if self.events else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "event_count": self.event_count(),
            "last_seq": self.last_seq(),
            "closed": self.closed,
            "meta": dict(self.meta),
        }


class SimJournalSink:
    """Append-only JSONL journal writer with a completeness meta sidecar.

    Every event gets a monotonically increasing ``seq``.  A malformed final
    line (torn write) is detectable on read.  Closing writes the meta
    sidecar; events written after close are rejected.
    """

    def __init__(self, path: Path, run_id: str) -> None:
        self.path = path
        self.run_id = run_id
        self._seq = 0
        self._closed = False
        self.events: list[dict[str, Any]] = []
        self.meta: dict[str, Any] = {
            "schema": "simulation-event-v1",
            "run_id": run_id,
        }
        path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event_type: str, payload: dict[str, Any], provenance: str = "simulation") -> int:
        """Append one event.  Returns the assigned seq.  Raises if closed."""
        if self._closed:
            raise ValueError("journal is closed; cannot emit after close")
        self._seq += 1
        event: dict[str, Any] = {
            "seq": self._seq,
            "event_id": f"{self.run_id}:{self._seq:06d}",
            "type": event_type,
            "tick": int(payload.get("tick", 0)),
            "provenance": provenance,
            "payload": payload,
        }
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        self.events.append(event)
        return self._seq

    def close(self, status: str = "complete") -> None:
        """Write the meta sidecar and mark closed."""
        self.meta.update(
            {
                "status": status,
                "event_count": len(self.events),
                "last_seq": self.events[-1]["seq"] if self.events else 0,
            }
        )
        meta_path = self.path.with_name(META_NAME)
        _atomic_write_json(meta_path, self.meta)
        self._closed = True

    def __enter__(self) -> "SimJournalSink":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(status="complete" if exc_type is None else "interrupted")


def load_sim_journal(path: Path | str, *, validate_meta: bool = True) -> SimJournal:
    """Load and validate a simulation journal.

    Validation never invents missing events.  A torn final line is dropped
    (not silently repaired).  Missing or mismatched meta is reported via
    journal.meta["errors"].
    """
    path = Path(path)
    run_id = path.parent.name
    journal = SimJournal(path=path, run_id=run_id)
    errors: list[str] = []

    if path.is_file():
        with open(path, "r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    errors.append(f"torn or malformed line {lineno}")
                    continue
                if not isinstance(event, dict) or "seq" not in event:
                    errors.append(f"invalid event structure at line {lineno}")
                    continue
                journal.events.append(event)
        if journal.events:
            journal._seq = max(int(e["seq"]) for e in journal.events)
    else:
        errors.append(f"journal file not found: {path}")

    meta_path = path.with_name(META_NAME)
    if meta_path.is_file():
        try:
            journal.meta = _read_json(meta_path) or {}
        except Exception:  # noqa: BLE001
            errors.append("meta unreadable")
    elif validate_meta:
        errors.append("meta sidecar missing")

    journal.meta["errors"] = errors
    journal.closed = journal.meta.get("status") in ("complete", "interrupted", "failed")
    return journal


def events_after(events: list[dict[str, Any]], after: int = 0) -> list[dict[str, Any]]:
    """Return events with seq strictly greater than ``after``."""
    return [e for e in events if int(e.get("seq", 0)) > after]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None

