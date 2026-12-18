"""Agent runtime: tick scheduler and autonomous behavior loop.

The runtime drives the headless simulation loop:

    observe -> evaluate goals -> generate candidates -> select action ->
    validate -> execute -> record event -> repeat

It is independent of ReconX Baseline B and owns its own event journal via
the simulation journal module.  The loop is bounded (max ticks) and supports
pause/resume/stop/step.  It never blocks the Phaser rendering thread because
it runs in a separate backend process; Phaser consumes state read-only via
the simulation API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .environment import Environment
from .models import (
    Action,
    AgentState,
    Decision,
    Goal,
    Observation,
    Position,
    ValidationError,
    WorldState,
    validate_agent_id_unique,
    validate_position,
)
from .policy import DecisionPolicy, DeterministicBaselinePolicy


@dataclass
class RuntimeConfig:
    """Configuration for a simulation run."""

    run_id: str
    width: int = 40
    height: int = 30
    blocked: set[tuple[int, int]] = field(default_factory=set)
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    # agents: {agent_id: {"role": ..., "x": ..., "y": ..., "goal": {...} | None}}
    tick_rate_ms: int = 500
    max_ticks: int = 1000
    interaction_range: int = 2
    policy_id: str = "deterministic-baseline-v1"
    seed: int = 0


@dataclass
class RuntimeStatus:
    run_id: str
    status: str  # "idle" | "running" | "paused" | "stopped" | "finished" | "failed"
    tick: int
    elapsed_ms: int
    agent_count: int
    last_error: str | None = None


class AgentRuntime:
    """Controls one autonomous simulation run."""

    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self.world = WorldState(width=config.width, height=config.height, blocked=set(config.blocked))
        self.env = Environment(world=self.world, interaction_range=config.interaction_range)
        self.policy: DecisionPolicy = DeterministicBaselinePolicy(seed=config.seed)
        self.policy.policy_id = config.policy_id

        self.status: str = "idle"
        self.tick: int = 0
        self.elapsed_ms: int = 0
        self.start_time_ms: int | None = None
        self.last_error: str | None = None
        self._paused: bool = False
        self._stop_requested: bool = False
        self._step_requested: bool = False

        # Journal of all simulation events (append-only list of dicts).
        self.journal: list[dict[str, Any]] = []
        self._journal_seq: int = 0

        # Initialize agents from config.
        for aid, spec in config.agents.items():
            pos = Position(x=int(spec["x"]), y=int(spec["y"]))
            role = str(spec.get("role", "sim_agent"))
            self.env.add_agent(aid, role, pos)
            agent = self.world.agents[aid]
            g = spec.get("goal")
            if g is not None:
                agent.current_goal = Goal(
                    goal_id=str(g.get("goal_id", f"{aid}:goal")),
                    kind=str(g.get("kind", "idle")),
                    target=Position(x=int(g["target"]["x"]), y=int(g["target"]["y"]))
                    if g.get("target")
                    else None,
                    target_agent_id=g.get("target_agent_id"),
                )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self.status == "running":
            return
        if self.status == "finished":
            return
        self.status = "running"
        self._stop_requested = False
        self._paused = False
        self._step_requested = False
        self.start_time_ms = self._now_ms()
        self._log_event("run.started", {"run_id": self.config.run_id, "tick": 0})

    def pause(self) -> None:
        if self.status == "running":
            self.status = "paused"
            self._paused = True

    def resume(self) -> None:
        if self.status == "paused":
            self.status = "running"
            self._paused = False
            self._step_requested = False

    def stop(self) -> None:
        self.status = "stopped"
        self._stop_requested = True
        self._paused = False
        self._log_event("run.stopped", {"run_id": self.config.run_id, "tick": self.tick})

    def step(self) -> dict[str, Any] | None:
        """Execute exactly one tick and return the result, or None if not running/paused."""
        if self.status not in ("running", "paused"):
            return None
        self._paused = False
        result = self._tick()
        if self.tick >= self.config.max_ticks:
            self.status = "finished"
            self._log_event("run.finished", {"run_id": self.config.run_id, "tick": self.tick, "reason": "max_ticks"})
        return result

    def run_loop(self) -> None:
        """Blocking loop: ticks until stopped/finished/max_ticks.

        Intended to run in a background thread/process, never in the browser
        main thread.  Each tick sleeps tick_rate_ms.
        """
        if self.status != "running":
            self.start()
        while self.status == "running" and not self._stop_requested and self.tick < self.config.max_ticks:
            self._tick()
            if self.status == "finished":
                break
            self._sleep(self.config.tick_rate_ms)
        if self.status == "running" and self.tick >= self.config.max_ticks:
            self.status = "finished"
            self._log_event("run.finished", {"run_id": self.config.run_id, "tick": self.tick, "reason": "max_ticks"})

    # ------------------------------------------------------------------
    # Inspection
    # ------------------------------------------------------------------
    def status_snapshot(self) -> RuntimeStatus:
        return RuntimeStatus(
            run_id=self.config.run_id,
            status=self.status,
            tick=self.tick,
            elapsed_ms=self.elapsed_ms,
            agent_count=len(self.world.agents),
            last_error=self.last_error,
        )

    def agent_states(self) -> dict[str, dict[str, Any]]:
        return {aid: s.to_dict() for aid, s in self.world.agents.items()}

    def world_state(self) -> dict[str, Any]:
        return self.world.to_dict()

    def journal_events(self) -> list[dict[str, Any]]:
        return list(self.journal)

    # ------------------------------------------------------------------
    # Internal tick
    # ------------------------------------------------------------------
    def _tick(self) -> dict[str, Any]:
        """Execute one simulation tick across all agents.  Returns per-agent results."""
        self.tick += 1
        self.elapsed_ms = self._now_ms() - (self.start_time_ms or self._now_ms())

        tick_events: list[dict[str, Any]] = []
        results: dict[str, dict[str, Any]] = {}

        # Snapshot observations first (all agents observe the same pre-tick world).
        observations: dict[str, Observation] = {}
        for aid in self.world.agents:
            observations[aid] = self.env.observe(aid, self.tick)

        for aid, agent in self.world.agents.items():
            if agent.status == "finished":
                results[aid] = {"agent_id": aid, "status": "finished", "tick": self.tick}
                continue

            obs = observations[aid]
            self.policy.observe(obs, agent)
            decision = self.policy.decide(obs, agent)
            agent.last_decision = decision

            # Environment validates and executes.
            result = self.env.apply_action(aid, decision.selected_action, self.tick)
            result["decision"] = decision.to_dict()
            results[aid] = result
            # Record the outcome in bounded agent memory (used by policies).
            agent.memory.append(
                {
                    "tick": self.tick,
                    "action": decision.selected_action.kind,
                    "status": result.get("status"),
                    "target": decision.selected_action.target_agent_id,
                    "performative": decision.selected_action.performative,
                }
            )
            if len(agent.memory) > 50:
                agent.memory = agent.memory[-50:]

            # For message actions, also add a "received" entry to the target's memory
            # so both participants can track the full conversation.
            if decision.selected_action.kind == "message" and decision.selected_action.target_agent_id:
                target_id = decision.selected_action.target_agent_id
                if target_id in self.world.agents:
                    target_agent = self.world.agents[target_id]
                    target_agent.memory.append(
                        {
                            "tick": self.tick,
                            "action": "message_received",
                            "status": "executed",
                            "target": aid,
                            "performative": decision.selected_action.performative,
                        }
                    )
                    if len(target_agent.memory) > 50:
                        target_agent.memory = target_agent.memory[-50:]

            # Goal completion check (environment-authoritative).
            if self.env.goal_complete(agent):
                agent.status = "finished"
                result["goal_completed"] = True
                agent.current_action = None

            tick_events.append(
                {
                    "tick": self.tick,
                    "agent_id": aid,
                    "decision": decision.to_dict(),
                    "result": result,
                }
            )

        self.world.tick = self.tick
        self.journal.extend(tick_events)
        self._journal_seq += len(tick_events)

        return {
            "tick": self.tick,
            "agents": results,
            "events": tick_events,
            "world_state": self.world.to_dict(),
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _log_event(self, event_type: str, payload: dict[str, Any]) -> None:
        self.journal.append(
            {
                "tick": self.tick,
                "type": event_type,
                "payload": payload,
            }
        )
        self._journal_seq += 1

    @staticmethod
    def _now_ms() -> int:
        import time

        return int(time.time() * 1000)

    @staticmethod
    def _sleep(ms: int) -> None:
        import time

        time.sleep(ms / 1000.0)


def create_runtime_from_config(config_path: str, run_id: str) -> AgentRuntime:
    """Load a JSON config file and build an AgentRuntime.

    Config JSON shape:
      {
        "width": 40, "height": 30,
        "blocked": [[x,y], ...],
        "tick_rate_ms": 500,
        "max_ticks": 1000,
        "agents": {
          "agent-1": {"role": "sim_agent", "x": 5, "y": 5, "goal": {...}}
        }
      }
    """
    import json

    with open(config_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    agents: dict[str, dict[str, Any]] = {}
    for aid, spec in raw.get("agents", {}).items():
        agents[aid] = {
            "role": spec.get("role", "sim_agent"),
            "x": int(spec["x"]),
            "y": int(spec["y"]),
            "goal": spec.get("goal"),
        }

    cfg = RuntimeConfig(
        run_id=run_id,
        width=int(raw.get("width", 40)),
        height=int(raw.get("height", 30)),
        blocked={tuple(b) for b in raw.get("blocked", [])},
        agents=agents,
        tick_rate_ms=int(raw.get("tick_rate_ms", 500)),
        max_ticks=int(raw.get("max_ticks", 1000)),
        interaction_range=int(raw.get("interaction_range", 2)),
        policy_id=str(raw.get("policy_id", "deterministic-baseline-v1")),
        seed=int(raw.get("seed", 0)),
    )
    return AgentRuntime(cfg)
