"""Versioned structured execution events and append-only JSONL journals.

Design constraints (Phase 2):

* Emission is optional. When no sink is attached, ReconX executes exactly as
  before.
* A sink never raises into the experiment. A write failure is recorded and
  makes the journal ``incomplete``; it can never be represented as a complete
  recording.
* Every event is a real observation at an actual execution boundary. The
  instrumented code does not execute models, oracles or candidates to produce
  an event.
* Event IDs are deterministic: ``<run_id>:<seq>``; sequence numbers start at 1
  and are contiguous within a complete journal.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "reconx-event-v1"
JOURNAL_NAME = "events.jsonl"
META_NAME = "events.meta.json"
ERROR_NAME = "events.errors.log"

# Participant identity used by the ACL projection. The event actor is the
# operation's real owner; it is not inferred from a display theme.
ACTOR_BY_TYPE: dict[str, str] = {
    "run.started": "orchestrator",
    "oracle.initial_observations": "oracle",
    "model.call.requested": "orchestrator",
    "model.call.completed": "implementer",
    "model.call.failed": "implementer",
    "candidate.saved": "implementer",
    "candidate.compiled": "compiler_runtime",
    "differential_test.completed": "differential_tester",
    "counterexample.recorded": "differential_tester",
    "counterexample.disclosed": "orchestrator",
    "refinement.round.started": "orchestrator",
    "refinement.round.completed": "orchestrator",
    "run.finished": "orchestrator",
}

EVENT_TYPES = frozenset(ACTOR_BY_TYPE)
TERMINAL_EVENT = "run.finished"
START_EVENT = "run.started"


def utc_now() -> str:
    return (
        datetime.now(UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"event payload is not JSON serializable: {type(value).__name__}")


class EventSink:
    """Minimal duck-typed sink interface used by ``RunContext.emit_event``."""

    run_id: str = ""

    def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        round: int | None = None,
        parent_event_id: str | None = None,
        actor: str | None = None,
    ) -> str | None:
        raise NotImplementedError

    def close(self, *, status: str = "complete", reason: str | None = None) -> dict:
        raise NotImplementedError


class JsonlEventSink(EventSink):
    """Append-only JSONL sink with a completeness sidecar.

    The journal is written line by line and flushed after each event so a live
    SSE reader can follow it. ``close()`` writes an atomic meta file containing
    the status, counts and SHA-256 of the journal.
    """

    def __init__(self, path: str | Path, run_id: str) -> None:
        self.path = Path(path)
        self.run_id = str(run_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size > 0:
            raise FileExistsError(f"event journal already exists: {self.path}")
        self._fh = self.path.open("a", encoding="utf-8", newline="\n")
        self._lock = threading.Lock()
        self.seq = 0
        self.written = 0
        self.last_written_seq = 0
        self.failed = False
        self.error: str | None = None
        self.last_event_type: str | None = None
        self.started_at = utc_now()
        self.closed_at: str | None = None
        self._closed = False
        self._meta: dict[str, Any] | None = None

    # ------------------------------------------------------------------ emit
    def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        round: int | None = None,
        parent_event_id: str | None = None,
        actor: str | None = None,
    ) -> str | None:
        if event_type not in EVENT_TYPES:
            raise ValueError(f"unknown event type: {event_type!r}")
        with self._lock:
            if self._closed or self.failed:
                return None
            self.seq += 1
            event_id = f"{self.run_id}:{self.seq:06d}"
            event = {
                "schema_version": SCHEMA_VERSION,
                "event_id": event_id,
                "seq": self.seq,
                "run_id": self.run_id,
                "timestamp": utc_now(),
                "type": event_type,
                "round": round,
                "actor": actor or ACTOR_BY_TYPE[event_type],
                "correlation_id": self.run_id,
                "parent_event_id": parent_event_id,
                "payload": payload or {},
            }
            line = json.dumps(
                event, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), default=_json_default,
            )
            try:
                self._fh.write(line + "\n")
                self._fh.flush()
            except (OSError, ValueError) as exc:  # never propagate into the experiment
                self.failed = True
                self.error = f"{type(exc).__name__}: {exc}"
                self._record_error(event_id, self.error)
                return None
            self.last_event_type = event_type
            self.written += 1
            self.last_written_seq = self.seq
            return event_id

    def _record_error(self, event_id: str, message: str) -> None:
        try:
            with (self.path.parent / ERROR_NAME).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "timestamp": utc_now(), "run_id": self.run_id,
                    "event_id": event_id, "error": message,
                }, sort_keys=True) + "\n")
        except OSError:
            pass

    # ----------------------------------------------------------------- close
    def close(self, *, status: str = "complete", reason: str | None = None) -> dict:
        with self._lock:
            if self._closed and self._meta is not None:
                return self._meta
            self._closed = True
            self.closed_at = utc_now()
            try:
                self._fh.flush()
                self._fh.close()
            except (OSError, ValueError) as exc:
                self.failed = True
                self.error = f"{type(exc).__name__}: {exc}"
            final_status = status
            if self.failed or status != "complete":
                final_status = "incomplete"
            meta = {
                "schema_version": SCHEMA_VERSION,
                "run_id": self.run_id,
                "journal": self.path.name,
                "status": final_status,
                "reason": reason if final_status != "complete" else None,
                "error": self.error,
                "event_count": self.written,
                "first_seq": 1 if self.written else None,
                "last_seq": self.last_written_seq or None,
                "last_event_type": self.last_event_type,
                "started_at": self.started_at,
                "closed_at": self.closed_at,
                "journal_sha256": _sha256_file(self.path),
            }
            _atomic_write_json(self.path.parent / META_NAME, meta)
            self._meta = meta
            return meta


class NullEventSink(EventSink):
    """Explicit no-op sink for tests and for callers that want a uniform API."""

    def __init__(self, run_id: str = "null") -> None:
        self.run_id = run_id

    def emit(self, event_type, payload=None, **kwargs) -> None:
        return None

    def close(self, *, status: str = "complete", reason: str | None = None) -> dict:
        return {"status": status, "event_count": 0, "reason": reason}


def _sha256_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Reading / validation
# ---------------------------------------------------------------------------


@dataclass
class Journal:
    path: Path
    events: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    run_id: str | None = None
    complete: bool = False

    @property
    def last_seq(self) -> int:
        return int(self.events[-1]["seq"]) if self.events else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "run_id": self.run_id,
            "complete": self.complete,
            "event_count": len(self.events),
            "last_seq": self.last_seq,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "meta": self.meta,
        }


def load_events(path: str | Path, *, tolerate_partial: bool = False) -> list[dict[str, Any]]:
    """Parse a JSONL journal. A malformed final line is tolerated only when
    ``tolerate_partial`` is set (a live writer may be mid-flush)."""
    path = Path(path)
    events: list[dict[str, Any]] = []
    if not path.exists():
        return events
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
    for index, line in enumerate(lines, start=1):
        text = line.strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            if tolerate_partial and index == len(lines):
                break
            raise
        if not isinstance(event, dict):
            raise TypeError(f"journal line {index} is not a JSON object")
        events.append(event)
    return events


def read_journal(path: str | Path, *, validate_meta: bool = True) -> Journal:
    """Load and validate a journal. Validation never invents missing events."""
    path = Path(path)
    journal = Journal(path=path)
    if not path.exists():
        journal.errors.append("journal does not exist")
        return journal
    try:
        journal.events = load_events(path, tolerate_partial=True)
    except (OSError, ValueError) as exc:
        journal.errors.append(f"journal parse failed: {exc}")
        return journal

    meta_path = path.parent / META_NAME
    if meta_path.exists():
        try:
            journal.meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            journal.errors.append(f"meta parse failed: {exc}")
    else:
        journal.errors.append("meta sidecar is missing; completeness unverified")

    run_ids = {e.get("run_id") for e in journal.events if e.get("run_id")}
    if len(run_ids) > 1:
        journal.errors.append(f"multiple run ids in journal: {sorted(run_ids)}")
    elif run_ids:
        journal.run_id = next(iter(run_ids))
    elif journal.meta and journal.meta.get("run_id"):
        journal.run_id = str(journal.meta["run_id"])

    expected = 1
    for index, event in enumerate(journal.events):
        seq = event.get("seq")
        if seq != expected:
            journal.errors.append(
                f"non-contiguous sequence at index {index}: expected {expected}, got {seq!r}")
        expected = (seq if isinstance(seq, int) else expected) + 1
        if event.get("schema_version") != SCHEMA_VERSION:
            journal.errors.append(
                f"event {seq}: unsupported schema_version {event.get('schema_version')!r}")
        if event.get("type") not in EVENT_TYPES:
            journal.errors.append(f"event {seq}: unknown type {event.get('type')!r}")
        if journal.run_id and event.get("run_id") != journal.run_id:
            journal.errors.append(f"event {seq}: run_id mismatch")
        expected_id = f"{event.get('run_id')}:{seq:06d}" if isinstance(seq, int) else None
        if expected_id and event.get("event_id") != expected_id:
            journal.errors.append(
                f"event {seq}: event_id {event.get('event_id')!r} != {expected_id!r}")
        parent = event.get("parent_event_id")
        if parent is not None and not any(
            e.get("event_id") == parent for e in journal.events[:index]
        ):
            journal.errors.append(
                f"event {seq}: parent_event_id {parent!r} does not refer to an earlier event")

    if journal.events:
        if journal.events[0].get("type") != START_EVENT:
            journal.errors.append("first event is not run.started")
        if journal.events[-1].get("type") != TERMINAL_EVENT:
            journal.errors.append("last event is not run.finished (journal is incomplete)")
    else:
        journal.errors.append("journal contains no events")

    if validate_meta and journal.meta is not None:
        meta = journal.meta
        if meta.get("status") != "complete":
            journal.errors.append(
                f"meta status is {meta.get('status')!r}, not 'complete'"
                + (f": {meta.get('reason')}" if meta.get("reason") else ""))
        if meta.get("event_count") != len(journal.events):
            journal.errors.append(
                f"meta event_count {meta.get('event_count')!r} != {len(journal.events)}")
        if meta.get("last_seq") != (journal.last_seq or None):
            journal.errors.append(
                f"meta last_seq {meta.get('last_seq')!r} != {journal.last_seq}")
        digest = _sha256_file(path)
        if meta.get("journal_sha256") and digest and meta["journal_sha256"] != digest:
            journal.errors.append("journal sha256 does not match meta")

    journal.complete = not journal.errors
    return journal


def events_after(events: Iterable[dict[str, Any]], after: int = 0) -> list[dict[str, Any]]:
    return [e for e in events if int(e.get("seq", 0)) > after]
