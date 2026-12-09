"""Differential testing engine.

A mismatch on ANY observable field (stdout bytes, stderr bytes, exit code,
timeout/output-limit flags) is a counterexample.  Comparison is byte-exact;
nothing is normalised.  The documented protocol conventions for timeout,
output-limit and un-compilable candidates (exit codes 124/126/125) are applied
identically in every arm because both sides go through the same
``run_observed`` path and ``Observation`` key comparison.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

from .candidate import Candidate, candidate_observe
from .config import ProcessLimits
from .observe import Observation
from .targets import TargetOracle


@dataclass
class Counterexample:
    cex_id: str
    input: bytes
    oracle_stdout: bytes
    oracle_stderr: bytes
    oracle_exit: int
    cand_stdout: bytes
    cand_stderr: bytes
    cand_exit: int
    fields: tuple[str, ...]
    round: int
    recurring: bool = False
    obs_id: str | None = None  # ledger id of the matching oracle observation

    def oracle_observation(self) -> Observation:
        return Observation(self.oracle_stdout, self.oracle_stderr, self.oracle_exit)

    def cand_observation(self) -> Observation:
        return Observation(self.cand_stdout, self.cand_stderr, self.cand_exit)

    def as_prompt_dict(self) -> dict:
        d = {
            "input": self.input,
            "oracle_stdout": self.oracle_stdout,
            "oracle_stderr": self.oracle_stderr,
            "oracle_exit": self.oracle_exit,
            "cand_stdout": self.cand_stdout,
            "cand_stderr": self.cand_stderr,
            "cand_exit": self.cand_exit,
            "fields": list(self.fields),
            "cex_id": self.cex_id,
        }
        if self.obs_id is not None:
            d["obs_id"] = self.obs_id
        return d


def diff_test(oracle: TargetOracle, candidate: Candidate,
              inputs: Sequence[bytes], *, timeout: float, mem_mb: int,
              out_cap: int, oracle_cache: dict | None = None,
              start_index: int = 0) -> tuple[list[Counterexample], int, int]:
    """Run every input against oracle and candidate.

    Returns (counterexamples, oracle_executions, candidate_executions).
    ``oracle_cache`` is a per-run dict; both sides go through the same
    ``run_observed`` protocol, so the comparison conventions are identical in
    every arm.  Oracle executions are counted only on cache misses.
    """
    counterexamples: list[Counterexample] = []
    cand_execs = 0
    oracle_execs = 0
    if oracle_cache is None:
        oracle_cache = {}
    limits = ProcessLimits(timeout_s=timeout, mem_mb=mem_mb,
                           out_cap_bytes=out_cap)
    for i, inp in enumerate(inputs):
        if inp in oracle_cache:
            o = oracle_cache[inp]
        else:
            o = oracle.observe(inp, use_cache=False, timeout=timeout,
                               mem_mb=mem_mb, out_cap=out_cap)
            oracle_cache[inp] = o
            oracle_execs += 1
        c = candidate_observe(candidate, inp, limits)
        cand_execs += 1
        fields = tuple(o.differing_fields(c))
        if fields:
            counterexamples.append(Counterexample(
                cex_id=f"cex-{start_index + i:05d}",
                input=inp,
                oracle_stdout=o.stdout, oracle_stderr=o.stderr, oracle_exit=o.exit_code,
                cand_stdout=c.stdout, cand_stderr=c.stderr, cand_exit=c.exit_code,
                fields=fields, round=0,
            ))
    return counterexamples, oracle_execs, cand_execs


def select_new(counterexamples: Iterable[Counterexample],
               disclosed: set[bytes], limit: int) -> list[Counterexample]:
    """Pick up to ``limit`` counterexamples on inputs not yet disclosed.

    Prevents repeated mismatches on the same inputs from consuming every
    refinement round; already-disclosed inputs are flagged recurring instead
    (the caller bumps their ledger recurrence counter).
    """
    selected: list[Counterexample] = []
    for cx in counterexamples:
        if cx.input in disclosed:
            cx.recurring = True
            continue
        if len(selected) >= limit:
            continue  # keep scanning so recurring flags are still set
        selected.append(cx)
    return selected
