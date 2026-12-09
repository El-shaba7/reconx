"""Held-out evaluation: the ONLY stage that opens held-out inputs.

For every run we evaluate two candidate snapshots:
  * initial = the round-0 candidate (one-shot result),
  * final   = the last candidate the arm ended with (refined result),
plus every intermediate round for the learning curve.

Agreement is byte-exact over (stdout, stderr, exit_code) on all held-out
inputs. A candidate that does not compile counts as agreement 0.

Every planned run cell gets an ``eval.json``.  The terminal state is recorded
explicitly so a zero can never be ambiguous:

* ``result="SCORED"`` / ``scoring="measured"``  - a compiling terminal
  candidate was really executed over the held-out split;
* ``result="SCORED"`` / ``scoring="measured_zero_uncompilable"`` - the
  terminal candidate exists but never compiled (pre-registered 0.0);
* ``result="NO_CANDIDATE"`` / ``scoring="predefined_zero_no_candidate"`` -
  no candidate was ever saved; ``final`` keeps the documented shape
  ``{round: null, compiles: false, agreement: 0.0, n: heldout_n}``.

A missing or corrupt ``eval.json`` is a *pipeline defect*, never a zero
outcome; ``reconx verify`` enforces that.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .candidate import Candidate, compile_candidate, extract_c_source  # noqa: F401
from .candidate import candidate_observe
from .config import ExperimentConfig
from .generator import load_splits
from .observe import Observation
from .targets import DEFAULT_BIN_DIR, TargetOracle, load_oracle

_ROUND_RE = re.compile(r"^round(\d+)_(.+)\.c$")
_TAG_ORDER = {"initial": 0, "spec": 1, "patched": 2}


def _tag_rank(tag: str) -> int:
    return _TAG_ORDER.get(tag, 5)  # repair<N> and unknown tags last


def collect_round_sources(run_dir: Path) -> dict[int, list[tuple[int, str, Path]]]:
    """{round: [(tag_rank, tag, path), ...]} sorted by preference."""
    out: dict[int, list[tuple[int, str, Path]]] = {}
    cand_dir = run_dir / "candidates"
    if not cand_dir.is_dir():
        return out
    for p in sorted(cand_dir.glob("round*_*.c")):
        m = _ROUND_RE.match(p.name)
        if not m:
            continue
        rnd, tag = int(m.group(1)), m.group(2)
        out.setdefault(rnd, []).append((_tag_rank(tag), tag, p))
    for rnd in out:
        out[rnd].sort(key=lambda t: (t[0], t[1]))
    return out


def compile_round_candidate(run_dir: Path, rnd: int, cc: str = "gcc",
                            workroot: Path | None = None) -> Candidate | None:
    """First successfully compiling source for this round (repair-aware)."""
    rounds = collect_round_sources(run_dir)
    if rnd not in rounds:
        return None
    work = (workroot or (run_dir / "eval_build")) / f"round{rnd}"
    last: Candidate | None = None
    for _, tag, path in rounds[rnd]:
        source = path.read_text(encoding="utf-8", errors="surrogateescape")
        cand = compile_candidate(source, work, name=f"round{rnd}_{tag}", cc=cc)
        last = cand
        if cand.ok:
            return cand
    return last  # broken (for reporting)


def _compare(candidate: Candidate | None, heldout: list[bytes],
             oracle: TargetOracle, limits, exec_counter: dict[str, int]) -> dict[str, Any]:
    n = len(heldout)
    if candidate is None or candidate.broken:
        return {"compiles": False, "n": n, "matches": 0, "agreement": 0.0,
                "mismatch_examples": []}
    matches = 0
    examples: list[dict[str, Any]] = []
    for inp in heldout:
        o = oracle.observe(inp)
        c = candidate_observe(candidate, inp, limits)
        exec_counter["candidate"] += 1
        if o.matches(c):
            matches += 1
        elif len(examples) < 5:
            examples.append({
                "input_hex": inp.hex(),
                "differing_fields": o.differing_fields(c),
            })
    return {"compiles": True, "n": n, "matches": matches,
            "agreement": round(100.0 * matches / n, 3) if n else 0.0,
            "mismatch_examples": examples}


def _oracle_cache_path(cache_dir: Path, target: str) -> Path:
    return cache_dir / f"heldout_oracle_{target}.json"


def load_heldout_oracle_cache(cache_dir: Path, target: str,
                              heldout: list[bytes]) -> dict[bytes, Observation] | None:
    p = _oracle_cache_path(cache_dir, target)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text())
    except (ValueError, OSError):
        return None
    if raw.get("inputs") != [i.hex() for i in heldout]:
        return None  # stale cache (different split); recompute
    return {bytes.fromhex(k): Observation(bytes.fromhex(v["stdout"]),
                                          bytes.fromhex(v["stderr"]),
                                          v["exit"], v["timed_out"], v["output_limit"])
            for k, v in raw["obs"].items()}


def save_heldout_oracle_cache(cache_dir: Path, target: str,
                              cache: dict[bytes, Observation]) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "target": target,
        "inputs": [k.hex() for k in cache],
        "obs": {k.hex(): {"stdout": v.stdout.hex(), "stderr": v.stderr.hex(),
                          "exit": v.exit_code, "timed_out": v.timed_out,
                          "output_limit": v.output_limit}
                for k, v in cache.items()},
    }
    _oracle_cache_path(cache_dir, target).write_text(
        json.dumps(payload, sort_keys=True), encoding="utf-8")


def evaluate_run(run_dir: Path, oracle: TargetOracle, heldout: list[bytes],
                 limits, cc: str = "gcc",
                 cache: dict[bytes, Observation] | None = None,
                 exec_counter: dict[str, int] | None = None) -> dict[str, Any]:
    """Evaluate one run's candidate snapshots on the held-out inputs."""
    run_dir = Path(run_dir)
    exec_counter = exec_counter if exec_counter is not None else {"oracle": 0, "candidate": 0}
    if cache is None:
        cache = {}

    def obs(inp: bytes) -> Observation:
        if inp in cache:
            return cache[inp]
        o = oracle.observe(inp, use_cache=False)
        cache[inp] = o
        exec_counter["oracle"] += 1
        return o

    # wrap oracle so _compare uses the cache
    class _CachedOracle:
        exec_count = 0

        def observe(self, inp: bytes, **kw) -> Observation:
            return obs(inp)

    rounds = collect_round_sources(run_dir)
    per_round: list[dict[str, Any]] = []
    for rnd in sorted(rounds):
        cand = compile_round_candidate(run_dir, rnd, cc=cc,
                                       workroot=run_dir / "eval_build")
        res = _compare(cand, heldout, _CachedOracle(), limits, exec_counter)
        res["round"] = rnd
        tags = [t for _, t, _ in rounds[rnd]]
        res["source_tags"] = tags
        per_round.append(res)

    initial = next((r for r in per_round if r["round"] == 0), None)
    final = per_round[-1] if per_round else {
        "round": None, "agreement": 0.0, "compiles": False, "n": len(heldout)}
    if per_round:
        terminal_candidate = {
            "present": True,
            "round": final["round"],
            "compiles": final["compiles"],
            "agreement": final["agreement"],
            "n": final["n"],
            "source_tags": final.get("source_tags", []),
            "rounds_saved": sorted(rounds),
        }
        outcome = "SCORED"
        scoring = "measured" if final["compiles"] else "measured_zero_uncompilable"
    else:
        terminal_candidate = {
            "present": False,
            "round": None,
            "compiles": False,
            "agreement": 0.0,
            "n": len(heldout),
            "source_tags": [],
            "rounds_saved": [],
        }
        outcome = "NO_CANDIDATE"
        scoring = "predefined_zero_no_candidate"
    result = {
        "run_dir": str(run_dir),
        "heldout_n": len(heldout),
        "result": outcome,
        "scoring": scoring,
        "terminal_candidate": terminal_candidate,
        "initial": initial,
        "final": {"round": final["round"], "agreement": final["agreement"],
                  "compiles": final["compiles"], "n": final["n"]},
        "rounds": per_round,
        "oracle_execs": exec_counter["oracle"],
        "candidate_execs": exec_counter["candidate"],
    }
    (run_dir / "eval.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def evaluate_experiment(cfg: ExperimentConfig, runs_root: Path,
                        cc: str = "gcc") -> dict[str, Any]:
    """Evaluate every *planned* run cell under runs_root.

    Every existing run cell gets an ``eval.json`` (a cell with no candidate
    still gets one: NO_CANDIDATE / predefined 0.0).  A planned cell whose run
    directory is missing is recorded as a pipeline defect in
    ``eval_summary.json`` under the reserved ``_pipeline_defects`` key and is
    never silently skipped.
    """
    runs_root = Path(runs_root)
    cache_dir = runs_root / "eval_cache"
    out: dict[str, Any] = {}
    defects: list[str] = []
    for tid in cfg.targets:
        target_root = runs_root / tid
        plan = [(arm, rep) for arm in cfg.arms for rep in range(cfg.repetitions)]
        if not target_root.is_dir():
            defects += [f"MISSING RUN DIR: {tid}/arm{arm}_rep{rep}"
                        for arm, rep in plan]
            continue
        oracle = load_oracle(tid, cfg.process, DEFAULT_BIN_DIR)
        heldout = load_splits(runs_root / "splits", tid, "heldout")
        cache = load_heldout_oracle_cache(cache_dir, tid, heldout) or {}
        exec_counter = {"oracle": 0, "candidate": 0}
        for arm, rep in plan:
            run_dir = target_root / f"arm{arm}_rep{rep}"
            if not run_dir.is_dir():
                defects.append(f"MISSING RUN DIR: {tid}/arm{arm}_rep{rep}")
                continue
            res = evaluate_run(run_dir, oracle, heldout, cfg.process, cc=cc,
                               cache=cache, exec_counter=exec_counter)
            out[f"{tid}/arm{arm}_rep{rep}"] = {"target": tid, **res}
        save_heldout_oracle_cache(cache_dir, tid, cache)
    if defects:
        out["_pipeline_defects"] = defects
    (runs_root / "eval_summary.json").write_text(
        json.dumps(out, indent=2, sort_keys=True), encoding="utf-8")
    return out
