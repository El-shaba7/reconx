"""Agent, goal, action, observation, and world-state models for the autonomous simulation.

All models are validated dataclasses.  Validation is explicit (no pydantic
dependency) so the simulation has a minimal, auditable dependency footprint.

Serialization is round-trippable: ``to_dict()`` / ``from_dict()`` preserve
every field, which is what makes deterministic replay from the journal possible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Position:
    """A tile coordinate in the world grid."""

    x: int
    y: int

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Position":
        return Position(x=int(d["x"]), y=int(d["y"]))


@dataclass(frozen=True)
class Goal:
    """An explicit goal an agent may pursue."""

    goal_id: str
    kind: str  # "move_to" | "interact" | "wander" | "idle"
    target: Position | None = None
    target_agent_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "kind": self.kind,
            "target": self.target.to_dict() if self.target else None,
            "target_agent_id": self.target_agent_id,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Goal":
        target = d.get("target")
        return Goal(
            goal_id=str(d["goal_id"]),
            kind=str(d["kind"]),
            target=Position.from_dict(target) if target else None,
            target_agent_id=d.get("target_agent_id"),
        )


@dataclass(frozen=True)
class Action:
    """A single action proposed by a decision policy.

    The environment validates and executes actions; a policy selecting an
    action does not guarantee execution.
    """

    action_id: str
    kind: str  # "move" | "interact" | "observe" | "message" | "wait" | "idle"
    target_position: Position | None = None
    target_agent_id: str | None = None
    content: dict[str, Any] | None = None
    performative: str | None = None  # FIPA-ACL performative for message actions

    VALID_KINDS = frozenset({"move", "interact", "observe", "message", "wait", "idle"})
    VALID_PERFORMATIVES = frozenset(
        {
            "inform",
            "request",
            "propose",
            "accept",
            "reject",
            "query",
            "confirm",
            "disconfirm",
        }
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "kind": self.kind,
            "target_position": (
                self.target_position.to_dict() if self.target_position else None
            ),
            "target_agent_id": self.target_agent_id,
            "content": self.content,
            "performative": self.performative,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Action":
        tp = d.get("target_position")
        return Action(
            action_id=str(d["action_id"]),
            kind=str(d["kind"]),
            target_position=Position.from_dict(tp) if tp else None,
            target_agent_id=d.get("target_agent_id"),
            content=d.get("content"),
            performative=d.get("performative"),
        )


@dataclass(frozen=True)
class Decision:
    """An explicit decision record produced by a policy.

    The decision is distinct from its execution: the environment may reject
    the selected action, in which case the rejection is recorded separately.
    """

    decision_id: str
    tick: int
    agent_id: str
    selected_action: Action
    rationale: str
    policy_id: str
    validation: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "tick": self.tick,
            "agent_id": self.agent_id,
            "selected_action": self.selected_action.to_dict(),
            "rationale": self.rationale,
            "policy_id": self.policy_id,
            "validation": self.validation,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Decision":
        return Decision(
            decision_id=str(d["decision_id"]),
            tick=int(d["tick"]),
            agent_id=str(d["agent_id"]),
            selected_action=Action.from_dict(d["selected_action"]),
            rationale=str(d["rationale"]),
            policy_id=str(d["policy_id"]),
            validation=d.get("validation"),
        )


@dataclass(frozen=True)
class Observation:
    """A read-only local observation handed to a policy for one agent."""

    tick: int
    agent_id: str
    position: Position
    visible_agents: list[dict[str, Any]] = field(default_factory=list)
    nearby_tiles: dict[str, Any] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tick": self.tick,
            "agent_id": self.agent_id,
            "position": self.position.to_dict(),
            "visible_agents": self.visible_agents,
            "nearby_tiles": self.nearby_tiles,
            "messages": self.messages,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Observation":
        return Observation(
            tick=int(d["tick"]),
            agent_id=str(d["agent_id"]),
            position=Position.from_dict(d["position"]),
            visible_agents=list(d.get("visible_agents", [])),
            nearby_tiles=dict(d.get("nearby_tiles", {})),
            messages=list(d.get("messages", [])),
        )


VALID_STATUSES = frozenset({"idle", "moving", "acting", "waiting", "blocked", "finished"})
VALID_ROLES = frozenset(
    {"implementer", "oracle", "differential_tester", "compiler_runtime", "sim_agent"}
)
VALID_ORIENTATIONS = frozenset({"north", "south", "east", "west"})


@dataclass
class AgentState:
    """Independent, mutable state for one simulation agent."""

    agent_id: str
    role: str
    position: Position
    orientation: str = "south"
    current_goal: Goal | None = None
    beliefs: dict[str, Any] = field(default_factory=dict)
    memory: list[dict[str, Any]] = field(default_factory=list)
    status: str = "idle"
    current_action: Action | None = None
    last_decision: Decision | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "role": self.role,
            "position": self.position.to_dict(),
            "orientation": self.orientation,
            "current_goal": (
                self.current_goal.to_dict() if self.current_goal else None
            ),
            "beliefs": self.beliefs,
            "memory": self.memory,
            "status": self.status,
            "current_action": (
                self.current_action.to_dict() if self.current_action else None
            ),
            "last_decision": (
                self.last_decision.to_dict() if self.last_decision else None
            ),
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "AgentState":
        return AgentState(
            agent_id=str(d["agent_id"]),
            role=str(d["role"]),
            position=Position.from_dict(d["position"]),
            orientation=str(d.get("orientation", "south")),
            current_goal=Goal.from_dict(d["current_goal"])
            if d.get("current_goal")
            else None,
            beliefs=dict(d.get("beliefs", {})),
            memory=list(d.get("memory", [])),
            status=str(d.get("status", "idle")),
            current_action=Action.from_dict(d["current_action"])
            if d.get("current_action")
            else None,
            last_decision=Decision.from_dict(d["last_decision"])
            if d.get("last_decision")
            else None,
        )


@dataclass
class WorldState:
    """Authoritative simulation world state.

    The environment owns this.  Agents never mutate it directly; they propose
    actions which the environment validates and applies.
    """

    width: int
    height: int
    blocked: set[tuple[int, int]] = field(default_factory=set)
    agents: dict[str, AgentState] = field(default_factory=dict)
    tick: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "blocked": sorted([list(b) for b in self.blocked]),
            "agents": {aid: s.to_dict() for aid, s in self.agents.items()},
            "tick": self.tick,
            "events": list(self.events),
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "WorldState":
        blocked = {tuple(b) for b in d.get("blocked", [])}
        agents = {aid: AgentState.from_dict(s) for aid, s in d.get("agents", {}).items()}
        return WorldState(
            width=int(d["width"]),
            height=int(d["height"]),
            blocked=blocked,
            agents=agents,
            tick=int(d.get("tick", 0)),
            events=list(d.get("events", [])),
        )

    def agent_positions(self) -> dict[str, Position]:
        return {aid: s.position for aid, s in self.agents.items()}

    def occupied_tiles(self) -> set[tuple[int, int]]:
        return {(s.position.x, s.position.y) for s in self.agents.values()}

    def is_within_bounds(self, pos: Position) -> bool:
        return 0 <= pos.x < self.width and 0 <= pos.y < self.height

    def is_blocked(self, pos: Position) -> bool:
        return (pos.x, pos.y) in self.blocked

    def is_walkable(self, pos: Position) -> bool:
        return self.is_within_bounds(pos) and not self.is_blocked(pos)

    def tile_occupied_by(self, pos: Position) -> str | None:
        for aid, s in self.agents.items():
            if s.position.x == pos.x and s.position.y == pos.y:
                return aid
        return None


class ValidationError(ValueError):
    """Raised when a position, agent id, or action is invalid."""


def validate_position(pos: Position, world: WorldState) -> None:
    """Raise ValidationError if pos is outside bounds or on a blocked tile."""
    if not world.is_within_bounds(pos):
        raise ValidationError(
            f"position ({pos.x},{pos.y}) outside world bounds {world.width}x{world.height}"
        )
    if world.is_blocked(pos):
        raise ValidationError(f"position ({pos.x},{pos.y}) is blocked")


def validate_agent_id_unique(agent_id: str, world: WorldState) -> None:
    """Raise ValidationError if agent_id already exists in the world."""
    if agent_id in world.agents:
        raise ValidationError(f"duplicate agent id: {agent_id}")


def validate_action(action: Action, world: WorldState) -> None:
    """Validate that an action is well-formed and executable in the world.

    Returns None on success; raises ValidationError on failure.  The caller
    decides whether to record a rejection.
    """
    if action.kind not in Action.VALID_KINDS:
        raise ValidationError(f"unknown action kind: {action.kind}")

    if action.kind == "move":
        if action.target_position is None:
            raise ValidationError("move action requires target_position")
        validate_position(action.target_position, world)

    if action.kind == "interact":
        if action.target_agent_id is None:
            raise ValidationError("interact action requires target_agent_id")
        if action.target_agent_id not in world.agents:
            raise ValidationError(f"interact target not found: {action.target_agent_id}")

    if action.kind == "message":
        if action.target_agent_id is None:
            raise ValidationError("message action requires target_agent_id")
        if action.target_agent_id not in world.agents:
            raise ValidationError(f"message target not found: {action.target_agent_id}")

