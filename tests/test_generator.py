"""Deterministic split generation + byte-level disjointness."""

from __future__ import annotations

import pytest

from reconx.generator import (MAX_INPUT_BYTES, SPLIT_ORDER, build_splits,
                              load_splits, save_splits, verify_all_disjoint)

TARGETS = ["pktdec", "binint", "rld", "cksum", "kvparse"]
COUNTS = {"initial": 20, "refinement": 100, "heldout": 200}


@pytest.mark.parametrize("target", TARGETS)
def test_sizes_and_bounds(target):
    splits = build_splits(target, COUNTS["initial"], COUNTS["refinement"],
                          COUNTS["heldout"], base_seed=20261015)
    for split in SPLIT_ORDER:
        assert len(splits[split]) == COUNTS[split], (target, split)
    for split in SPLIT_ORDER:
        for inp in splits[split]:
            assert len(inp) <= MAX_INPUT_BYTES


@pytest.mark.parametrize("target", TARGETS)
def test_disjointness(target):
    splits = build_splits(target, COUNTS["initial"], COUNTS["refinement"],
                          COUNTS["heldout"], base_seed=20261015)
    for a in SPLIT_ORDER:
        for b in SPLIT_ORDER:
            if a < b:
                assert set(splits[a]).isdisjoint(set(splits[b])), (target, a, b)


@pytest.mark.parametrize("target", TARGETS)
def test_determinism(target):
    one = build_splits(target, COUNTS["initial"], COUNTS["refinement"],
                       COUNTS["heldout"], base_seed=20261015)
    two = build_splits(target, COUNTS["initial"], COUNTS["refinement"],
                       COUNTS["heldout"], base_seed=20261015)
    assert one == two
    other = build_splits(target, COUNTS["initial"], COUNTS["refinement"],
                         COUNTS["heldout"], base_seed=999)
    assert other != one


def test_save_load_roundtrip(tmp_path):
    splits = build_splits("rld", 20, 100, 200, base_seed=20261015)
    save_splits(tmp_path, "rld", splits, 20261015, {"initial": 20, "refinement": 100, "heldout": 200})
    for split in SPLIT_ORDER:
        loaded = load_splits(tmp_path, "rld", split)
        assert loaded == splits[split]


def test_verify_all_disjoint_on_disk(tmp_path):
    for t in ("pktdec", "kvparse"):
        splits = build_splits(t, 20, 100, 200, base_seed=20261015)
        save_splits(tmp_path, t, splits, 20261015, {"initial": 20, "refinement": 100, "heldout": 200})
    ok = verify_all_disjoint(tmp_path, ["pktdec", "kvparse"])
    assert ok == {"pktdec": True, "kvparse": True}
