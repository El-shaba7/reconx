"""Run management for autonomous simulation runs.

Each run owns one AgentRuntime.  Continuous execution happens on a background
thread with a stop flag; all state access is guarded by a lock.  This keeps
the browser main thread free (the simulation lives in the Python backend).

The manager never invokes ReconX and never touches ReconX run state.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .journal import JOURNAL_NAME, META_NAME, SimJournalSink
from .replay import SimReplayController
from .runtime import AgentRuntime, RuntimeConfig


def new_sim_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"sim-{stamp}-{uuid.uuid4().hex[:6]}"


@dataclass
class SimRun:
    run_id: str
    runtime: AgentRuntime
    thread: threading.Thread | None = None
    stop_flag: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    journal_sink: SimJournalSink | None = None
    error: str | None = None


class SimManager:
    """In-memory registry of simulation runs with background execution."""

    def __init__(self, runs_root: str | None = None) -> None:
        self._runs: dict[str, SimRun] = {}
        self._lock = threading.Lock()
        self.runs_root = runs_root

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def create_run(self, config: RuntimeConfig) -> SimRun:
        run_id = config.run_id or new_sim_run_id()
        config.run_id = run_id
        runtime = AgentRuntime(config)
        run = SimRun(run_id=run_id, runtime=runtime)
        with self._lock:
            if run_id in self._runs:
                raise ValueError(f"duplicate simulation run id: {run_id}")
            self._runs[run_id] = run
        return run

    def get(self, run_id: str) -> SimRun:
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            runs = list(self._runs.values())
        out = []
        for run in runs:
            snap = run.runtime.status_snapshot()
            out.append(
                {
                    "run_id": run.run_id,
                    "status": snap.status,
                    "tick": snap.tick,
                    "agent_count": snap.agent_count,
                    "elapsed_ms": snap.elapsed_ms,
                }
            )
        return out

    # ------------------------------------------------------------------
    # Control
    # ------------------------------------------------------------------
    def start(self, run_id: str, *, background: bool = True) -> dict[str, Any]:
        run = self.get(run_id)
        with run.lock:
            if background and run.thread is None:
                run.stop_flag.clear()
                run.runtime.start()
                run.thread = threading.Thread(
                    target=self._run_loop, args=(run,), name=f"sim-{run_id}", daemon=True
                )
                run.thread.start()
            else:
                run.runtime.start()
            return run.runtime.status_snapshot().__dict__

    def pause(self, run_id: str) -> dict[str, Any]:
        run = self.get(run_id)
        with run.lock:
            run.runtime.pause()
            return run.runtime.status_snapshot().__dict__

    def resume(self, run_id: str) -> dict[str, Any]:
        run = self.get(run_id)
        with run.lock:
            run.runtime.resume()
            # A pause may have ended the worker; restart it on resume.
            if run.thread is None and run.runtime.status == "running":
                run.stop_flag.clear()
                run.thread = threading.Thread(
                    target=self._run_loop, args=(run,), name=f"sim-{run_id}", daemon=True
                )
                run.thread.start()
            return run.runtime.status_snapshot().__dict__

    def stop(self, run_id: str) -> dict[str, Any]:
        run = self.get(run_id)
        with run.lock:
            run.stop_flag.set()
            run.runtime.stop()
            return run.runtime.status_snapshot().__dict__

    def step(self, run_id: str) -> dict[str, Any] | None:
        run = self.get(run_id)
        with run.lock:
            if run.runtime.status == "idle":
                run.runtime.start()
            return run.runtime.step()

    # ------------------------------------------------------------------
    # Inspection
    # ------------------------------------------------------------------
    def snapshot(self, run_id: str) -> dict[str, Any]:
        run = self.get(run_id)
        with run.lock:
            snap = run.runtime.status_snapshot()
            return {
                "run_id": run_id,
                "status": snap.status,
                "tick": snap.tick,
                "elapsed_ms": snap.elapsed_ms,
                "agent_count": snap.agent_count,
                "last_error": snap.last_error,
                "config": {
                    "width": run.runtime.config.width,
                    "height": run.runtime.config.height,
                    "max_ticks": run.runtime.config.max_ticks,
                    "tick_rate_ms": run.runtime.config.tick_rate_ms,
                    "policy_id": run.runtime.config.policy_id,
                    "seed": run.runtime.config.seed,
                    "interaction_range": run.runtime.config.interaction_range,
                },
            }

    def world(self, run_id: str) -> dict[str, Any]:
        run = self.get(run_id)
        with run.lock:
            return run.runtime.world_state()

    def agents(self, run_id: str) -> dict[str, Any]:
        run = self.get(run_id)
        with run.lock:
            return {"run_id": run_id, "agents": run.runtime.agent_states()}

    def events(self, run_id: str, after: int = 0) -> list[dict[str, Any]]:
        run = self.get(run_id)
        with run.lock:
            events = run.runtime.journal_events()
        # Journal events are tick records; expose with a stable seq.
        out = []
        for i, ev in enumerate(events, start=1):
            if i <= after:
                continue
            item = dict(ev)
            item["seq"] = i
            item["provenance"] = "simulation"
            out.append(item)
        return out

    def decisions(self, run_id: str) -> list[dict[str, Any]]:
        run = self.get(run_id)
        with run.lock:
            events = run.runtime.journal_events()
        out = []
        for ev in events:
            decision = ev.get("decision")
            if decision:
                out.append(
                    {
                        "tick": ev.get("tick"),
                        "agent_id": ev.get("agent_id"),
                        "decision": decision,
                        "result": ev.get("result", {}).get("status"),
                    }
                )
        return out

    def messages(self, run_id: str) -> list[dict[str, Any]]:
        run = self.get(run_id)
        with run.lock:
            events = run.runtime.journal_events()
        out = []
        for ev in events:
            result = ev.get("result", {})
            if result.get("action", {}).get("kind") == "message" and result.get("status") == "executed":
                action_performative = result.get("performative") or "inform"
                out.append(
                    {
                        "tick": ev.get("tick"),
                        "sender": ev.get("agent_id"),
                        "receiver": result.get("target"),
                        "content": result.get("content"),
                        "performative": action_performative,
                        "conversation_id": f"conv-{run_id}-{ev.get('tick')}",
                    }
                )
        return out

    def replay(self, run_id: str, index: int | None = None) -> dict[str, Any]:
        """Replay from the in-memory journal without re-execution."""
        run = self.get(run_id)
        from .journal import SimJournal

        with run.lock:
            events = run.runtime.journal_events()
        journal = SimJournal(path=None, run_id=run_id, events=[])  # type: ignore[arg-type]
        for i, ev in enumerate(events, start=1):
            result = ev.get("result") or {}
            action = (result.get("action") or {}).get("kind")
            if result.get("status") == "rejected":
                etype = "agent.action_rejected"
            elif action == "move" and result.get("status") == "executed":
                etype = "agent.moved"
            elif action == "interact" and result.get("status") == "executed":
                etype = "agent.interacted"
            elif action == "message" and result.get("status") == "executed":
                etype = "agent.messaged"
            elif action == "observe":
                etype = "agent.observed"
            else:
                etype = ev.get("type") or "tick.record"
            payload = dict(ev)
            if result.get("world_state"):
                payload["world_state"] = result["world_state"]
            journal.events.append(
                {
                    "seq": i,
                    "type": etype,
                    "tick": ev.get("tick", 0),
                    "provenance": "simulation",
                    "payload": payload,
                }
            )
        ctrl = SimReplayController(journal)
        if index is not None:
            while ctrl.index < min(index, len(ctrl.events)):
                ctrl.step()
        else:
            while ctrl.index < len(ctrl.events):
                ctrl.step()
        return ctrl.state()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------
    def _run_loop(self, run: SimRun) -> None:
        runtime = run.runtime
        try:
            while not run.stop_flag.is_set():
                with run.lock:
                    status = runtime.status
                    if status == "paused":
                        pass
                    elif status == "running":
                        runtime.step()
                    else:
                        break
                if runtime.config.tick_rate_ms > 0:
                    run.stop_flag.wait(runtime.config.tick_rate_ms / 1000.0)
                elif runtime.status == "paused":
                    run.stop_flag.wait(0.1)
        except Exception as exc:  # noqa: BLE001 - recorded, never swallowed silently
            run.error = f"{type(exc).__name__}: {exc}"
            runtime.last_error = run.error
            runtime.status = "failed"
        finally:
            run.thread = None
