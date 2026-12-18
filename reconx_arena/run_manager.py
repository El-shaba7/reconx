"""Run lifecycle management for Arena launches.

One launch = one target, Baseline B, one repetition. The manager prevents
uncontrolled duplicates (same idempotency key or a second active run for the
same target), persists a registry record per run, and never fabricates a
terminal state after a backend restart.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reconx.config import load_config
from reconx.evaluate import evaluate_experiment
from reconx.targets import REPO_ROOT

from .acl_projection import project_events
from .adapter import (
    DEFAULT_CONFIG,
    DEFAULT_RUNS_ROOT,
    AdapterError,
    LaunchSpec,
    ReconXAdapter,
    sanitize_error,
)
from .artifacts import build_artifacts
from .events import JOURNAL_NAME, load_events, read_journal
from .replay import ReplayController, load_journal

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_INTERRUPTED = "interrupted"
ACTIVE_STATUSES = frozenset({STATUS_QUEUED, STATUS_RUNNING})
TERMINAL_STATUSES = frozenset({STATUS_COMPLETED, STATUS_FAILED, STATUS_INTERRUPTED})


class RunNotFoundError(KeyError):
    pass


class DuplicateRunError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_run_id(target: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"arena-{stamp}-{target}-{uuid.uuid4().hex[:6]}"


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class RunRecord:
    run_id: str
    target: str
    status: str = STATUS_QUEUED
    backend_mode: str = "mock"
    config_path: str = ""
    created_at: str = field(default_factory=utc_now)
    started_at: str | None = None
    ended_at: str | None = None
    runs_root: str = ""
    run_dir: str = ""
    journal: str = ""
    client_request_id: str | None = None
    error: str | None = None
    run_result_status: str | None = None
    outcome: str | None = None
    result: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "target": self.target,
            "status": self.status,
            "backend_mode": self.backend_mode,
            "config_path": self.config_path,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "runs_root": self.runs_root,
            "run_dir": self.run_dir,
            "journal": self.journal,
            "client_request_id": self.client_request_id,
            "error": self.error,
            "run_result_status": self.run_result_status,
            "outcome": self.outcome,
            "result": self.result,
            "meta": self.meta,
            "active": self.status in ACTIVE_STATUSES,
            "terminal": self.status in TERMINAL_STATUSES,
        }


class RunManager:
    def __init__(
        self,
        adapter: Any = None,
        *,
        registry_dir: str | Path | None = None,
        runs_root: str | Path | None = None,
        config_path: str | Path | None = None,
        max_workers: int = 2,
        recover: bool = True,
    ) -> None:
        self.runs_root = Path(runs_root or DEFAULT_RUNS_ROOT)
        self.registry_dir = Path(registry_dir or (REPO_ROOT / "arena_runs"))
        self.adapter = adapter or ReconXAdapter(
            runs_root=self.runs_root,
            config_path=config_path or DEFAULT_CONFIG,
        )
        self._lock = threading.RLock()
        self._records: dict[str, RunRecord] = {}
        self._by_client: dict[str, str] = {}
        self._active_targets: dict[str, str] = {}
        self._executor = ThreadPoolExecutor(max_workers=max(1, int(max_workers)),
                                            thread_name_prefix="arena-run")
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        self._load()
        if recover:
            self._recover_interrupted()

    # ------------------------------------------------------------- persistence
    def _record_path(self, run_id: str) -> Path:
        return self.registry_dir / f"{run_id}.json"

    def _load(self) -> None:
        for path in sorted(self.registry_dir.glob("arena-*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("run_id"):
                continue
            known = {f.name for f in RunRecord.__dataclass_fields__.values()}
            record = RunRecord(**{k: v for k, v in data.items() if k in known})
            self._records[record.run_id] = record
            if record.client_request_id:
                self._by_client[record.client_request_id] = record.run_id

    def _persist(self, record: RunRecord) -> None:
        _atomic_json(self._record_path(record.run_id), record.to_dict())

    def _recover_interrupted(self) -> None:
        for record in self._records.values():
            if record.status in ACTIVE_STATUSES:
                record.status = STATUS_INTERRUPTED
                record.ended_at = utc_now()
                record.error = (
                    "backend restarted before the run reached a terminal state; "
                    "the event journal is marked incomplete and no completion is inferred"
                )
                self._persist(record)

    # --------------------------------------------------------------- lifecycle
    def create_run(
        self,
        target: str,
        *,
        backend_mode: str = "mock",
        config_path: str | Path | None = None,
        client_request_id: str | None = None,
    ) -> RunRecord:
        target = self.adapter.validate_target(target)
        if backend_mode not in ("mock", "config"):
            raise AdapterError(f"unknown backend mode: {backend_mode!r}")
        if client_request_id:
            client_request_id = str(client_request_id).strip()[:200] or None

        with self._lock:
            if client_request_id and client_request_id in self._by_client:
                return self._records[self._by_client[client_request_id]]
            if target in self._active_targets:
                active = self._active_targets[target]
                raise DuplicateRunError(
                    f"target {target!r} already has an active run ({active}); "
                    "wait for it to finish or inspect it instead of launching another")
            run_id = new_run_id(target)
            run_dir = self.runs_root / run_id
            record = RunRecord(
                run_id=run_id,
                target=target,
                status=STATUS_QUEUED,
                backend_mode=backend_mode,
                config_path=str(config_path or self.adapter.config_path),
                runs_root=str(self.runs_root),
                run_dir=str(run_dir),
                journal=str(run_dir / JOURNAL_NAME),
                client_request_id=client_request_id,
            )
            self._records[run_id] = record
            if client_request_id:
                self._by_client[client_request_id] = run_id
            self._active_targets[target] = run_id
            self._persist(record)
            self._executor.submit(self._execute, record)
            return record

    def _execute(self, record: RunRecord) -> None:
        with self._lock:
            record.status = STATUS_RUNNING
            record.started_at = utc_now()
            self._persist(record)
        try:
            result = self.adapter.run(LaunchSpec(
                run_id=record.run_id,
                target=record.target,
                runs_root=self.runs_root,
                config_path=Path(record.config_path) if record.config_path else None,
                backend_mode=record.backend_mode,
            ))
            run_result = result.get("run_result") or {}
            record.meta = result.get("meta")
            record.run_result_status = run_result.get("status")
            record.outcome = run_result.get("outcome")
            record.result = {
                key: run_result.get(key) for key in (
                    "run_id", "target_id", "arm", "rep", "status", "outcome",
                    "rounds_used", "model_calls", "http_attempts",
                    "oracle_execs", "candidate_execs", "compile_attempts",
                    "compile_failures", "counterexamples_recorded",
                    "counterexamples_disclosed", "final_candidate_compiles",
                    "failure_category", "model_failure", "notes",
                    "final_candidate", "experimental", "model", "backend",
                )
            }
            record.status = STATUS_COMPLETED
            record.ended_at = utc_now()
        except Exception as exc:  # noqa: BLE001 - launch failure is recorded, not hidden
            record.status = STATUS_FAILED
            record.ended_at = utc_now()
            record.error = sanitize_error(f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._active_targets.pop(record.target, None)
                self._persist(record)

    # ------------------------------------------------------------------ reads
    def get(self, run_id: str) -> RunRecord:
        with self._lock:
            record = self._records.get(run_id)
        if record is None:
            path = self._record_path(run_id)
            if path.is_file():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    known = {f.name for f in RunRecord.__dataclass_fields__.values()}
                    record = RunRecord(**{k: v for k, v in data.items() if k in known})
                    with self._lock:
                        self._records[run_id] = record
                except (OSError, ValueError, TypeError):
                    record = None
        if record is None:
            raise RunNotFoundError(run_id)
        return record

    def list_runs(self, *, target: str | None = None,
                  status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            records = list(self._records.values())
        if target:
            records = [r for r in records if r.target == target]
        if status:
            records = [r for r in records if r.status == status]
        records.sort(key=lambda r: r.created_at, reverse=True)
        return [r.to_dict() for r in records]

    def events(self, run_id: str, after: int = 0) -> list[dict[str, Any]]:
        record = self.get(run_id)
        path = Path(record.journal)
        try:
            events = load_events(path, tolerate_partial=True)
        except (OSError, ValueError):
            return []
        return [e for e in events if int(e.get("seq", 0)) > after]

    def journal_state(self, run_id: str) -> dict[str, Any]:
        record = self.get(run_id)
        journal = read_journal(record.journal)
        return journal.to_dict()

    def acl(self, run_id: str, after: int = 0) -> list[dict[str, Any]]:
        return project_events(self.events(run_id, after=after), after=after)

    def artifacts(self, run_id: str) -> dict[str, Any]:
        record = self.get(run_id)
        return build_artifacts(record.run_dir, record.target)

    def replay(self, run_id: str, *, allow_incomplete: bool = False) -> ReplayController:
        record = self.get(run_id)
        journal = load_journal(record.journal)
        return ReplayController(journal, allow_incomplete=allow_incomplete)

    def evaluate(self, run_id: str) -> dict[str, Any]:
        """Explicitly run ReconX's held-out evaluator for this run.

        No model is called. This is the only Arena action that opens held-out
        inputs, and it reuses the existing ReconX evaluator unchanged.
        """
        record = self.get(run_id)
        cfg = load_config(record.config_path)
        cfg.experiment_id = record.run_id
        cfg.targets = [record.target]
        cfg.arms = ["B"]
        cfg.repetitions = 1
        out = evaluate_experiment(cfg, Path(record.run_dir))
        return out

    def wait(self, run_id: str, timeout: float | None = None) -> RunRecord:
        """Test helper: block until a run leaves the active state."""
        import time

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            record = self.get(run_id)
            if record.status not in ACTIVE_STATUSES:
                return record
            if deadline is not None and time.monotonic() >= deadline:
                return record
            time.sleep(0.05)

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=False)
