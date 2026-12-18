"""ReconX Arena autonomous simulation package.

This package implements a deterministic, headless multi-agent simulation that
runs independently of ReconX Baseline B.  It owns its own agent states, world
model, decision policies, and event journal.  ReconX is never invoked from
here, and Baseline B semantics are never altered.

Presentation layer (Phaser) consumes simulation state read-only via the
simulation API; it never mutates simulation truth.
"""

from .environment import Environment
from .journal import SimJournal, SimJournalSink, events_after, load_sim_journal
from .models import (
    Action,
    AgentState,
    Decision,
    Goal,
    Observation,
    Position,
    WorldState,
    ValidationError,
    validate_action,
    validate_agent_id_unique,
    validate_position,
)
from .policy import DecisionPolicy, DeterministicBaselinePolicy
from .runtime import AgentRuntime, RuntimeConfig, create_runtime_from_config

__all__ = [
    "Action",
    "AgentRuntime",
    "AgentState",
    "Decision",
    "DecisionPolicy",
    "DeterministicBaselinePolicy",
    "Environment",
    "Goal",
    "Observation",
    "Position",
    "RuntimeConfig",
    "SimJournal",
    "SimJournalSink",
    "ValidationError",
    "WorldState",
    "create_runtime_from_config",
    "events_after",
    "load_sim_journal",
    "validate_action",
    "validate_agent_id_unique",
    "validate_position",
]
