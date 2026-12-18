"""Environment engine for the autonomous simulation.

The environment is authoritative: it owns the world state, validates movement
and interaction, performs collision detection, and applies actions.  Agents
never mutate world state directly.

Walkability is derived from the AgentVerse tilemap tile layers (ground/wall/
flower/tree/house).  Blocked tiles come from the wall/tree/house layers plus
any simulation-declared obstacles.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import (
    Action,
    AgentState,
    Observation,
    Position,
    ValidationError,
    WorldState,
    validate_action,
    validate_agent_id_unique,
    validate_position,
)


@dataclass
class Environment:
    """Authoritative simulation environment.

    Responsibilities:
      - world boundaries
      - walkable vs blocked tiles
      - agent positions
      - collision detection
      - movement validation
      - local observations
      - interaction range
      - goal completion conditions
      - environment events
    """

    world: WorldState
    interaction_range: int = 2  # tiles

    @classmethod
    def empty(cls, width: int, height: int, blocked: set[tuple[int, int]]) -> "Environment":
        return cls(world=WorldState(width=width, height=height, blocked=set(blocked)))

    def add_agent(self, agent_id: str, role: str, position: Position) -> None:
        """Add an agent to the world.  Validates uniqueness and walkability."""
        validate_agent_id_unique(agent_id, self.world)
        validate_position(position, self.world)
        if self.world.tile_occupied_by(position) is not None:
            raise ValidationError(f"tile {position.x},{position.y} already occupied")
        self.world.agents[agent_id] = AgentState(
            agent_id=agent_id, role=role, position=position
        )

    def observe(self, agent_id: str, tick: int) -> Observation:
        """Produce a read-only local observation for one agent."""
        agent = self.world.agents.get(agent_id)
        if agent is None:
            raise ValidationError(f"unknown agent: {agent_id}")

        visible = []
        for other_id, other in self.world.agents.items():
            if other_id == agent_id:
                continue
            dx = abs(other.position.x - agent.position.x)
            dy = abs(other.position.y - agent.position.y)
            if dx <= self.interaction_range and dy <= self.interaction_range:
                visible.append(
                    {
                        "agent_id": other_id,
                        "role": other.role,
                        "position": other.position.to_dict(),
                        "status": other.status,
                        "distance": dx + dy,
                    }
                )

        return Observation(
            tick=tick,
            agent_id=agent_id,
            position=agent.position,
            visible_agents=visible,
            nearby_tiles={
                "walkable": self._walkable_summary(agent.position),
            },
            messages=[],
        )

    def _walkable_summary(self, center: Position) -> dict[str, bool]:
        """Walkability of the 4 orthogonal neighbors (visual/advisory only)."""
        dirs = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
        out: dict[str, bool] = {}
        for name, (dx, dy) in dirs.items():
            pos = Position(center.x + dx, center.y + dy)
            out[name] = self.world.is_walkable(pos)
        return out

    def apply_action(
        self,
        agent_id: str,
        action: Action,
        tick: int,
    ) -> dict[str, Any]:
        """Validate and execute one action.  Returns a result record.

        The result record is authoritative for what actually happened; it is
        what gets journaled.  Failed actions produce explicit rejection
        records, not silent no-ops.
        """
        agent = self.world.agents.get(agent_id)
        if agent is None:
            return {
                "tick": tick,
                "agent_id": agent_id,
                "action": action.to_dict(),
                "status": "rejected",
                "reason": f"unknown agent: {agent_id}",
                "world_state": self.world.to_dict(),
            }

        try:
            validate_action(action, self.world)
        except ValidationError as exc:
            agent.status = "blocked"
            agent.current_action = action
            return {
                "tick": tick,
                "agent_id": agent_id,
                "action": action.to_dict(),
                "status": "rejected",
                "reason": str(exc),
                "world_state": self.world.to_dict(),
            }

        if action.kind == "move":
            return self._execute_move(agent, action, tick)
        if action.kind == "interact":
            return self._execute_interact(agent, action, tick)
        if action.kind == "message":
            return self._execute_message(agent, action, tick)
        if action.kind == "observe":
            return self._execute_observe(agent, tick)
        if action.kind == "wait":
            return self._execute_wait(agent, tick)
        if action.kind == "idle":
            return self._execute_idle(agent, tick)

        agent.status = "blocked"
        return {
            "tick": tick,
            "agent_id": agent_id,
            "action": action.to_dict(),
            "status": "rejected",
            "reason": f"unsupported action kind: {action.kind}",
            "world_state": self.world.to_dict(),
        }

    def _execute_move(self, agent: AgentState, action: Action, tick: int) -> dict[str, Any]:
        target = action.target_position
        assert target is not None

        occupant = self.world.tile_occupied_by(target)
        if occupant is not None and occupant != agent.agent_id:
            agent.status = "blocked"
            agent.current_action = action
            return {
                "tick": tick,
                "agent_id": agent.agent_id,
                "action": action.to_dict(),
                "status": "rejected",
                "reason": f"tile occupied by {occupant}",
                "world_state": self.world.to_dict(),
            }

        agent.position = target
        agent.orientation = self._orientation_toward(agent.position, target)
        agent.status = "moving"
        agent.current_action = action
        self.world.tick = tick
        self.world.events.append(
            {
                "tick": tick,
                "agent_id": agent.agent_id,
                "type": "agent.moved",
                "to": target.to_dict(),
            }
        )
        return {
            "tick": tick,
            "agent_id": agent.agent_id,
            "action": action.to_dict(),
            "status": "executed",
            "new_position": target.to_dict(),
            "world_state": self.world.to_dict(),
        }

    def _execute_interact(self, agent: AgentState, action: Action, tick: int) -> dict[str, Any]:
        target_id = action.target_agent_id
        assert target_id is not None
        target = self.world.agents[target_id]

        dx = abs(target.position.x - agent.position.x)
        dy = abs(target.position.y - agent.position.y)
        if dx > self.interaction_range or dy > self.interaction_range:
            agent.status = "blocked"
            agent.current_action = action
            return {
                "tick": tick,
                "agent_id": agent.agent_id,
                "action": action.to_dict(),
                "status": "rejected",
                "reason": f"target {target_id} out of interaction range ({dx + dy} tiles)",
                "world_state": self.world.to_dict(),
            }

        agent.status = "acting"
        agent.current_action = action
        self.world.tick = tick
        self.world.events.append(
            {
                "tick": tick,
                "agent_id": agent.agent_id,
                "type": "agent.interacted",
                "target": target_id,
            }
        )
        return {
            "tick": tick,
            "agent_id": agent.agent_id,
            "action": action.to_dict(),
            "status": "executed",
            "target": target_id,
            "target_position": target.position.to_dict(),
            "world_state": self.world.to_dict(),
        }

    def _execute_message(self, agent: AgentState, action: Action, tick: int) -> dict[str, Any]:
        target_id = action.target_agent_id
        assert target_id is not None
        target = self.world.agents[target_id]

        agent.status = "acting"
        agent.current_action = action
        self.world.tick = tick
        self.world.events.append(
            {
                "tick": tick,
                "agent_id": agent.agent_id,
                "type": "agent.messaged",
                "target": target_id,
                "content": action.content,
                "performative": action.performative,
            }
        )
        return {
            "tick": tick,
            "agent_id": agent.agent_id,
            "action": action.to_dict(),
            "status": "executed",
            "target": target_id,
            "content": action.content,
            "performative": action.performative,
            "world_state": self.world.to_dict(),
        }

    def _execute_observe(self, agent: AgentState, tick: int) -> dict[str, Any]:
        agent.status = "acting"
        agent.current_action = None
        self.world.tick = tick
        return {
            "tick": tick,
            "agent_id": agent.agent_id,
            "action": {"action_id": "observe", "kind": "observe"},
            "status": "executed",
            "observation": self.observe(agent.agent_id, tick).to_dict(),
        }

    def _execute_wait(self, agent: AgentState, tick: int) -> dict[str, Any]:
        agent.status = "waiting"
        agent.current_action = None
        self.world.tick = tick
        return {
            "tick": tick,
            "agent_id": agent.agent_id,
            "action": {"action_id": "wait", "kind": "wait"},
            "status": "executed",
        }

    def _execute_idle(self, agent: AgentState, tick: int) -> dict[str, Any]:
        agent.status = "idle"
        agent.current_action = None
        self.world.tick = tick
        return {
            "tick": tick,
            "agent_id": agent.agent_id,
            "action": {"action_id": "idle", "kind": "idle"},
            "status": "executed",
        }

    def goal_complete(self, agent: AgentState) -> bool:
        """Environment-authoritative goal completion."""
        goal = agent.current_goal
        if goal is None:
            return False
        if goal.kind == "move_to" and goal.target is not None:
            return agent.position == goal.target
        if goal.kind == "interact" and goal.target_agent_id is not None:
            target = self.world.agents.get(goal.target_agent_id)
            if target is None:
                return False
            dx = abs(target.position.x - agent.position.x)
            dy = abs(target.position.y - agent.position.y)
            return dx <= self.interaction_range and dy <= self.interaction_range
        if goal.kind == "idle":
            return agent.status == "idle"
        return False

    def _orientation_toward(self, pos: Position, to: Position) -> str:
        dx = to.x - pos.x
        dy = to.y - pos.y
        if abs(dx) >= abs(dy):
            return "east" if dx > 0 else "west"
        return "south" if dy > 0 else "north"

