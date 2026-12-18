"""Decision-policy interface and deterministic baseline policy for the
autonomous simulation.

A policy observes the world and proposes an explicit Decision record.  The
decision is distinct from execution: the environment may still reject the
selected action.  Policies never mutate simulation state.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Action, AgentState, Decision, Observation, Position


class DecisionPolicy:
    """Interface for simulation decision policies.

    Implementations must be deterministic given the same observation and
    agent state.  They must not perform I/O, LLM calls, or randomness unless
    explicitly configured and labeled.
    """

    policy_id: str

    def __init__(self, policy_id: str) -> None:
        self.policy_id = policy_id

    def observe(self, observation: Observation, agent_state: AgentState) -> None:
        """Optional hook called before decide() to let the policy absorb context."""
        del observation, agent_state  # unused

    def decide(self, observation: Observation, agent_state: AgentState) -> Decision:
        """Select an action for the agent.  Must return a Decision record."""
        raise NotImplementedError


@dataclass
class DeterministicBaselinePolicy(DecisionPolicy):
    """Deterministic baseline policy for local testing.

    Behavior (explicit, labeled synthetic — NOT ReconX results):
      - If another agent is adjacent and has an interact goal, interact.
      - If a move_to goal exists and we are not there, move one tile toward it.
      - Otherwise observe.

    All choices are derived from observation and agent state with no
    randomness.  Same seed/configuration produces the same trace.
    """

    seed: int = 0
    _rng_state: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        super().__init__(policy_id="deterministic-baseline-v1")
        self._rng_state = self.seed & 0xFFFFFFFF

    def decide(self, observation: Observation, agent_state: AgentState) -> Decision:
        tick = observation.tick
        agent_id = observation.agent_id
        pos = observation.position
        visible = observation.visible_agents

        # Prefer sustained interaction with an adjacent agent.
        for other in visible:
            if other["distance"] <= 1:
                oid = other["agent_id"]
                prior = [m for m in agent_state.memory if m.get("target") == oid]
                kinds = {m.get("action") for m in prior}
                message_kinds = [
                    m for m in prior
                    if m.get("action") == "message" and m.get("performative")
                ]
                msg_count = len(message_kinds)

                # 0 prior → first interact
                if not prior:
                    action = Action(
                        action_id=f"{agent_id}:{tick}:interact",
                        kind="interact",
                        target_agent_id=oid,
                    )
                    rationale = f"interact with nearby agent {oid}"
                    return Decision(
                        decision_id=f"{agent_id}:{tick}:decision",
                        tick=tick,
                        agent_id=agent_id,
                        selected_action=action,
                        rationale=rationale,
                        policy_id=self.policy_id,
                    )

                # After interact, carry a multi-turn conversation (3-4 turns max).
                # Alternate performatives: request → inform → propose → accept.
                if msg_count < 4:
                    # Pick next performative in the protocol.
                    seq = ["request", "inform", "propose", "accept"]
                    next_perf = seq[msg_count]
                    action = Action(
                        action_id=f"{agent_id}:{tick}:message",
                        kind="message",
                        target_agent_id=oid,
                        performative=next_perf,
                        content={
                            "intent": "coordinate",
                            "text": f"{agent_id} {next_perf}s {oid} (turn {msg_count + 1}/4)",
                        },
                    )
                    rationale = f"continue dialogue with {oid}: {next_perf}"
                    return Decision(
                        decision_id=f"{agent_id}:{tick}:decision",
                        tick=tick,
                        agent_id=agent_id,
                        selected_action=action,
                        rationale=rationale,
                        policy_id=self.policy_id,
                    )

                # Conversation complete (4 turns each) → proceed to goal.
                # fall through to movement logic

        # If we have a move_to goal and are not there, move one tile toward it.
        goal = agent_state.current_goal
        if goal is not None and goal.kind == "move_to" and goal.target is not None:
            if pos != goal.target:
                dx = goal.target.x - pos.x
                dy = goal.target.y - pos.y
                candidates: list[tuple[str, Position]] = []
                if abs(dx) >= abs(dy):
                    step = 1 if dx > 0 else -1
                    candidates.append(
                        ("east" if step > 0 else "west", Position(pos.x + step, pos.y))
                    )
                    if dy != 0:
                        stepy = 1 if dy > 0 else -1
                        candidates.append(
                            (
                                "south" if stepy > 0 else "north",
                                Position(pos.x, pos.y + stepy),
                            )
                        )
                else:
                    stepy = 1 if dy > 0 else -1
                    candidates.append(
                        ("south" if stepy > 0 else "north", Position(pos.x, pos.y + stepy))
                    )
                    if dx != 0:
                        step = 1 if dx > 0 else -1
                        candidates.append(
                            ("east" if step > 0 else "west", Position(pos.x + step, pos.y))
                        )

                walkable = [
                    (name, tp)
                    for name, tp in candidates
                    if observation.nearby_tiles.get("walkable", {}).get(name, False)
                ]
                if walkable:
                    name, tp = walkable[0]
                    rationale = f"move {name} toward goal {goal.goal_id}"
                    action = Action(
                        action_id=f"{agent_id}:{tick}:move",
                        kind="move",
                        target_position=tp,
                    )
                    return Decision(
                        decision_id=f"{agent_id}:{tick}:decision",
                        tick=tick,
                        agent_id=agent_id,
                        selected_action=action,
                        rationale=rationale,
                        policy_id=self.policy_id,
                    )

        # Otherwise observe.
        rationale = "observe surroundings"
        action = Action(action_id=f"{agent_id}:{tick}:observe", kind="observe")
        return Decision(
            decision_id=f"{agent_id}:{tick}:decision",
            tick=tick,
            agent_id=agent_id,
            selected_action=action,
            rationale=rationale,
            policy_id=self.policy_id,
        )

