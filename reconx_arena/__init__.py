"""ReconX Arena: backend integration, event journal, API, ACL and replay.

This package never re-implements the reconstruction workflow. It wraps the
real ``reconx.runner.run_experiment`` entry point, fixes the algorithm to
Baseline B, records actual execution events, and projects those events for
the visualization layer.
"""

from .events import (
    JOURNAL_NAME,
    META_NAME,
    SCHEMA_VERSION,
    EventSink,
    Journal,
    JsonlEventSink,
    load_events,
    read_journal,
)

__all__ = [
    "JOURNAL_NAME",
    "META_NAME",
    "SCHEMA_VERSION",
    "EventSink",
    "Journal",
    "JsonlEventSink",
    "load_events",
    "read_journal",
]
