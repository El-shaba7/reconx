"""Shared fixtures. Targets are built natively once per session."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from reconx.config import ProcessLimits  # noqa: E402
from reconx.targets import DEFAULT_BIN_DIR, build_targets, load_oracle  # noqa: E402


@pytest.fixture(scope="session")
def built_targets() -> dict:
    return build_targets(DEFAULT_BIN_DIR, strip_symbols=False)


@pytest.fixture(scope="session")
def limits() -> ProcessLimits:
    return ProcessLimits(timeout_s=2.0, mem_mb=256, out_cap_bytes=1_048_576)


@pytest.fixture(scope="session")
def oracle_factory(built_targets, limits):
    cache = {}

    def _get(target_id: str):
        if target_id not in cache:
            cache[target_id] = load_oracle(target_id, limits, DEFAULT_BIN_DIR)
        return cache[target_id]

    return _get
