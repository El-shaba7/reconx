"""Multi-candidate compilation, differential evaluation, and deterministic tournament ranking.

When the coordinated Planner dispatches ``IMPLEMENT_CANDIDATES``, $K \\ge 2$
strategy-diverse candidate implementations compete on an equal footing:

1. Each entrant is compiled independently via ``candidate.compile_candidate``.
   Infrastructure failures (``cand.infra_error``) fail closed via
   ``TournamentInfraError`` and are never masked as candidate syntax losses.
2. Each compiling entrant is evaluated against the verification bank (accumulated
   counterexamples and dynamic probe observations) strictly via
   ``candidate.candidate_observe`` -> ``observe.run_observed``.
3. Entrants are ranked deterministically by:
     (a) compilation success,
     (b) pass count / counterexample pass rate,
     (c) zero timeouts / crashes / output-limit breaches (then fewer total faults),
     (d) code simplicity / byte-size tie-breaker (smaller C source wins, then
         lower entrant index for byte-identical ties).
4. The winning candidate is promoted, while the runner-up's distinct failure
   cases and inter-candidate discriminator inputs are analyzed via
   ``tool_agents.analyze_counterexamples`` for the next Planner cycle.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .candidate import Candidate, candidate_observe, compile_candidate
from .config import ProcessLimits
from .diff import Counterexample
from .observe import Observation
from .targets import TargetOracle
from .tool_agents import (
    analyze_counterexamples,
    classify_counterexample,
    is_crash_exit,
)

TOURNAMENT_VERSION = "recon-tournament-v1"

ALLOC_EQUAL_PREFIX = "equal_prefix_quota"
ALLOC_HASH_SUBSET = "order_independent_hash_subset"
ALLOC_ZERO_BUDGET = "zero_budget_unverified"

EVIDENCE_FULL = "full"
EVIDENCE_PARTIAL = "partial"
EVIDENCE_NONE = "none"

OUTCOME_VERIFIED_WINNER = "verified_winner"
OUTCOME_INCONCLUSIVE_BUDGET = "inconclusive_insufficient_budget"
OUTCOME_ALL_FAILED_COMPILE = "all_failed_compile"
OUTCOME_ALL_EVALUATED_FALSIFIED = "all_evaluated_falsified"

CANDIDATE_STRATEGIES = (
    "spec_strict",
    "defensive_boundary",
    "minimal_state_machine",
)


class TournamentInfraError(RuntimeError):
    """Raised when candidate compilation fails due to toolchain/harness infrastructure."""


def strategies_for_k(k: int) -> tuple[str, ...]:
    """Return ``k`` deterministic diversity strategy labels (k >= 1)."""
    if k <= 0:
        return ()
    out: list[str] = []
    for idx in range(k):
        base = CANDIDATE_STRATEGIES[idx % len(CANDIDATE_STRATEGIES)]
        suffix = "" if idx < len(CANDIDATE_STRATEGIES) else f"_v{idx // len(CANDIDATE_STRATEGIES) + 1}"
        out.append(f"{base}{suffix}")
    return tuple(out)


def _code_hashes(source: str | None) -> tuple[str, str]:
    """Return ``(code_sha256, normalized_code_sha256)`` for order-independent keys."""
    if source is None:
        return "", ""
    code_sha = hashlib.sha256(source.encode("utf-8")).hexdigest()
    norm = "\n".join(ln.strip() for ln in source.splitlines() if ln.strip())
    norm_sha = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    return code_sha, norm_sha


def _subset_priority_hash(
    selection_seed: int | str,
    tournament_id: str,
    code_sha256: str,
    normalized_code_sha256: str,
) -> str:
    """Order-independent priority digest salted by ``(selection_seed, tournament_id)``."""
    payload = (
        f"{selection_seed}:{tournament_id}:{code_sha256}:{normalized_code_sha256}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _evidence_strength(compiles: bool, evaluated_count: int, bank_size: int) -> str:
    if not compiles or evaluated_count <= 0:
        return EVIDENCE_NONE
    if bank_size > 0 and evaluated_count >= bank_size:
        return EVIDENCE_FULL
    return EVIDENCE_PARTIAL


@dataclass(frozen=True)
class TournamentEntrant:
    index: int
    strategy: str
    source: str | None
    candidate: Candidate | None
    compile_attempted: bool
    compiles: bool
    compile_stderr: str
    compiler_exit: int | None
    pass_count: int
    total_inputs: int
    pass_rate: float
    timeouts: int
    crashes: int
    output_limits: int
    source_bytes: int
    counterexamples: tuple[Counterexample, ...]
    code_sha256: str = ""
    evidence_strength: str = EVIDENCE_NONE

    @property
    def fault_count(self) -> int:
        return self.timeouts + self.crashes + self.output_limits

    @property
    def evaluated_count(self) -> int:
        return self.total_inputs

    def rank_key(self) -> tuple[int, int, float, int, int, int, int, int, int, int]:
        """Higher tuple value wins deterministically among evaluated candidates.

        Entrants with ``evidence_strength == "none"`` (``total_inputs == 0``)
        receive ``eval_tier = 0`` and are never eligible for promotion as a
        verified tournament winner.  Distinct sources of equal size tie-break
        order-independently by ``code_sha256`` before falling back to ``-index``
        for byte-identical duplicates.
        """
        effective_size = self.source_bytes if self.source is not None else 10**9
        hash_tie = int(self.code_sha256[:15], 16) if self.code_sha256 else 10**18
        if not self.compiles or self.total_inputs <= 0:
            eval_tier = 0
        elif self.pass_count > 0:
            eval_tier = 2
        else:
            eval_tier = 1
        return (
            1 if self.compiles else 0,
            eval_tier,
            self.pass_rate,
            self.total_inputs,
            self.pass_count,
            1 if self.fault_count == 0 else 0,
            -self.fault_count,
            -effective_size,
            -hash_tie,
            -self.index,
        )

    def summary_dict(self, rank: int) -> dict[str, Any]:
        return {
            "index": self.index,
            "rank": rank,
            "strategy": self.strategy,
            "has_source": self.source is not None,
            "code_sha256": self.code_sha256 or None,
            "compiles": self.compiles,
            "compiler_exit": self.compiler_exit,
            "pass_count": self.pass_count,
            "total_inputs": self.total_inputs,
            "evaluated_count": self.total_inputs,
            "pass_rate": self.pass_rate,
            "evidence_strength": self.evidence_strength,
            "timeouts": self.timeouts,
            "crashes": self.crashes,
            "output_limits": self.output_limits,
            "fault_count": self.fault_count,
            "source_bytes": self.source_bytes,
            "open_failures": len(self.counterexamples),
        }


@dataclass(frozen=True)
class TournamentOutcome:
    tournament_id: str
    step: int
    round_no: int
    entrants: tuple[TournamentEntrant, ...]
    rankings: tuple[int, ...]
    winner_index: int | None
    runner_up_index: int | None
    eval_inputs_count: int
    oracle_execs: int
    candidate_execs: int
    compile_attempts: int
    compile_failures: int
    evidence_ids: tuple[str, ...]
    winner_diff_summary: dict[str, Any]
    runner_up_distinct_failures: tuple[Counterexample, ...]
    runner_up_diff_summary: dict[str, Any]
    discriminator_inputs: tuple[bytes, ...]
    allocation_policy: str = ALLOC_EQUAL_PREFIX
    evaluation_complete: bool = True
    unevaluated_indices: tuple[int, ...] = ()
    inconclusive: bool = False
    outcome_status: str = OUTCOME_VERIFIED_WINNER
    winner_promoted: bool = True
    selection_seed: int | str = 0

    @property
    def winner(self) -> TournamentEntrant | None:
        if self.winner_index is None:
            return None
        return self.entrants[self.winner_index]

    @property
    def winner_evidence_strength(self) -> str:
        win = self.winner
        if win is None:
            return EVIDENCE_NONE
        return win.evidence_strength

    @property
    def runner_up(self) -> TournamentEntrant | None:
        if self.runner_up_index is None:
            return None
        return self.entrants[self.runner_up_index]

    def as_dict(self) -> dict[str, Any]:
        rank_of = {entrant_idx: pos + 1 for pos, entrant_idx in enumerate(self.rankings)}
        win = self.winner
        return {
            "version": TOURNAMENT_VERSION,
            "tournament_id": self.tournament_id,
            "step": self.step,
            "round": self.round_no,
            "k_candidates": len(self.entrants),
            "allocation_policy": self.allocation_policy,
            "evaluation_complete": self.evaluation_complete,
            "unevaluated_indices": list(self.unevaluated_indices),
            "inconclusive": self.inconclusive,
            "outcome_status": self.outcome_status,
            "winner_promoted": self.winner_promoted,
            "selection_seed": self.selection_seed,
            "rankings": list(self.rankings),
            "winner_index": self.winner_index,
            "winner_strategy": win.strategy if win is not None else None,
            "winner_compiles": bool(win.compiles) if win is not None else False,
            "winner_pass_count": win.pass_count if win is not None else 0,
            "winner_pass_rate": win.pass_rate if win is not None else 0.0,
            "winner_evaluated_count": win.evaluated_count if win is not None else 0,
            "winner_evidence_strength": self.winner_evidence_strength,
            "runner_up_index": self.runner_up_index,
            "eval_inputs": self.eval_inputs_count,
            "oracle_execs": self.oracle_execs,
            "candidate_execs": self.candidate_execs,
            "compile_attempts": self.compile_attempts,
            "compile_failures": self.compile_failures,
            "evidence_ids": list(self.evidence_ids),
            "entrants": [
                e.summary_dict(rank=rank_of[e.index]) for e in self.entrants
            ],
            "winner_diff_summary": self.winner_diff_summary,
            "runner_up_distinct_failure_count": len(self.runner_up_distinct_failures),
            "runner_up_diff_summary": self.runner_up_diff_summary,
            "discriminator_count": len(self.discriminator_inputs),
        }


def _dedupe_eval_bank(
    eval_inputs: Sequence[tuple[str, bytes]],
) -> list[tuple[str, bytes]]:
    seen: set[bytes] = set()
    bank: list[tuple[str, bytes]] = []
    for ev_id, inp in eval_inputs:
        if inp in seen:
            continue
        seen.add(inp)
        bank.append((ev_id, inp))
    return bank


def evaluate_tournament(
    entrants_spec: Sequence[tuple[str, str | None]],
    eval_inputs: Sequence[tuple[str, bytes]],
    *,
    oracle: TargetOracle,
    limits: ProcessLimits,
    workdir: Path,
    tournament_id: str = "",
    step: int,
    round_no: int,
    cc: str = "gcc",
    oracle_cache: dict[bytes, Observation] | None = None,
    max_oracle_execs: int | None = None,
    max_cand_execs: int | None = None,
    selection_seed: int | str = 0,
) -> TournamentOutcome:
    """Compile, evaluate via ``run_observed``, and rank $K$ candidate sources."""
    if not entrants_spec:
        raise ValueError("evaluate_tournament requires at least one entrant")

    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    cache = oracle_cache if oracle_cache is not None else {}
    bank = _dedupe_eval_bank(eval_inputs)

    compiled: list[tuple[int, str, str | None, Candidate | None, bool]] = []
    compile_attempts = 0
    compile_failures = 0

    for idx, (strategy, source) in enumerate(entrants_spec):
        if source is None:
            compiled.append((idx, strategy, None, None, False))
            continue
        cand_dir = workdir / f"cand{idx}_{strategy}"
        cand = compile_candidate(source, cand_dir, name=f"cand{idx}", cc=cc)
        if cand.infra_error:
            raise TournamentInfraError(cand.compile_stderr)
        compile_attempts += 1
        if not cand.ok:
            compile_failures += 1
        compiled.append((idx, strategy, source, cand, True))

    oracle_execs = 0
    cand_execs = 0

    # Resolve oracle observations once for the shared evaluation bank when at
    # least one entrant compiled, respecting max_oracle_execs.
    any_compiling = any(cand is not None and cand.ok for *_, cand, _ in compiled)
    active_bank: list[tuple[str, bytes, Observation]] = []
    if any_compiling:
        for ev_id, inp in bank:
            if inp in cache:
                o_obs = cache[inp]
            else:
                if max_oracle_execs is not None and oracle_execs >= max_oracle_execs:
                    break
                o_obs = oracle.observe(
                    inp,
                    use_cache=False,
                    timeout=limits.timeout_s,
                    mem_mb=limits.mem_mb,
                    out_cap=limits.out_cap_bytes,
                )
                cache[inp] = o_obs
                oracle_execs += 1
            active_bank.append((ev_id, inp, o_obs))

    # Allocate candidate execution budget fairly across all compiling entrants
    # so Entrant 0 can never starve subsequent entrants on a tight shared cap.
    # Under sub-quota caps (0 < max_cand_execs < num_compiling), select which
    # compiling entrants receive 1 evaluation using an order-independent hash
    # key (code_sha256, normalized_code_sha256, index_fallback) so permuting
    # distinct candidate inputs never changes who gets evaluated.
    hashes_by_idx: dict[int, tuple[str, str]] = {
        idx: _code_hashes(src) for idx, _s, src, _cand, _a in compiled
    }
    compiling_indices = [
        idx for idx, _s, _src, cand, _a in compiled if cand is not None and cand.ok
    ]
    num_compiling = len(compiling_indices)
    quota_by_idx: dict[int, int] = {}
    allocation_policy = ALLOC_EQUAL_PREFIX
    if num_compiling > 0 and active_bank:
        if max_cand_execs is None:
            allocation_policy = ALLOC_EQUAL_PREFIX
            for c_idx in compiling_indices:
                quota_by_idx[c_idx] = len(active_bank)
        elif max_cand_execs <= 0:
            allocation_policy = ALLOC_ZERO_BUDGET
            for c_idx in compiling_indices:
                quota_by_idx[c_idx] = 0
        else:
            equal_quota = max_cand_execs // num_compiling
            if equal_quota >= 1:
                allocation_policy = ALLOC_EQUAL_PREFIX
                per_entrant_cap = min(len(active_bank), equal_quota)
                for c_idx in compiling_indices:
                    quota_by_idx[c_idx] = per_entrant_cap
            else:
                allocation_policy = ALLOC_HASH_SUBSET
                ordered_compiling = sorted(
                    compiling_indices,
                    key=lambda c_idx: (
                        _subset_priority_hash(
                            selection_seed,
                            tournament_id,
                            hashes_by_idx[c_idx][0],
                            hashes_by_idx[c_idx][1],
                        ),
                        hashes_by_idx[c_idx][0],
                        hashes_by_idx[c_idx][1],
                        c_idx,
                    ),
                )
                selected_subset = set(ordered_compiling[:max_cand_execs])
                for c_idx in compiling_indices:
                    quota_by_idx[c_idx] = 1 if c_idx in selected_subset else 0
    else:
        if max_cand_execs is not None and max_cand_execs <= 0 and num_compiling > 0:
            allocation_policy = ALLOC_ZERO_BUDGET
        for c_idx in compiling_indices:
            quota_by_idx[c_idx] = 0

    bank_size = len(active_bank)
    # Track per-input Observation keys across compiling entrants to detect
    # inter-candidate discriminator inputs.
    obs_keys_by_input: dict[bytes, set[tuple[Any, ...]]] = {}
    entrants: list[TournamentEntrant] = []

    for idx, strategy, source, cand, attempted in compiled:
        src_bytes = len(source.encode("utf-8")) if source is not None else 0
        code_sha = hashes_by_idx[idx][0]
        if cand is None or cand.broken:
            stderr = (
                cand.compile_stderr
                if cand is not None
                else "no source extracted from model reply"
            )
            entrants.append(
                TournamentEntrant(
                    index=idx,
                    strategy=strategy,
                    source=source,
                    candidate=cand,
                    compile_attempted=attempted,
                    compiles=False,
                    compile_stderr=stderr,
                    compiler_exit=cand.compiler_exit if cand is not None else None,
                    pass_count=0,
                    total_inputs=0,
                    pass_rate=0.0,
                    timeouts=0,
                    crashes=0,
                    output_limits=0,
                    source_bytes=src_bytes,
                    counterexamples=(),
                    code_sha256=code_sha,
                    evidence_strength=EVIDENCE_NONE,
                )
            )
            continue

        passes = 0
        timeouts = 0
        crashes = 0
        output_limits = 0
        tested = 0
        mismatches: list[Counterexample] = []
        entrant_cap = quota_by_idx.get(idx, 0)

        for ev_id, inp, o_obs in active_bank[:entrant_cap]:
            c_obs = candidate_observe(cand, inp, limits)
            cand_execs += 1
            tested += 1
            obs_keys_by_input.setdefault(inp, set()).add(c_obs.key())

            if c_obs.timed_out:
                timeouts += 1
            elif c_obs.output_limit:
                output_limits += 1
            elif is_crash_exit(c_obs.exit_code):
                crashes += 1

            diff_fields = tuple(o_obs.differing_fields(c_obs))
            if not diff_fields:
                passes += 1
            else:
                mismatches.append(
                    Counterexample(
                        cex_id=ev_id,
                        input=inp,
                        oracle_stdout=o_obs.stdout,
                        oracle_stderr=o_obs.stderr,
                        oracle_exit=o_obs.exit_code,
                        cand_stdout=c_obs.stdout,
                        cand_stderr=c_obs.stderr,
                        cand_exit=c_obs.exit_code,
                        fields=diff_fields,
                        round=round_no,
                    )
                )

        rate = round(100.0 * passes / tested, 3) if tested > 0 else 0.0
        strength = _evidence_strength(True, tested, bank_size)
        entrants.append(
            TournamentEntrant(
                index=idx,
                strategy=strategy,
                source=source,
                candidate=cand,
                compile_attempted=attempted,
                compiles=True,
                compile_stderr=cand.compile_stderr,
                compiler_exit=cand.compiler_exit,
                pass_count=passes,
                total_inputs=tested,
                pass_rate=rate,
                timeouts=timeouts,
                crashes=crashes,
                output_limits=output_limits,
                source_bytes=src_bytes,
                counterexamples=tuple(mismatches),
                code_sha256=code_sha,
                evidence_strength=strength,
            )
        )

    unevaluated_indices = tuple(
        sorted(e.index for e in entrants if e.compiles and e.evaluated_count == 0)
    )
    evaluation_complete = bool(
        num_compiling > 0
        and bank_size == len(bank)
        and all(
            e.evaluated_count == bank_size for e in entrants if e.compiles
        )
    )

    ranked_entrants = sorted(entrants, key=lambda e: e.rank_key(), reverse=True)
    ranked_indices = tuple(e.index for e in ranked_entrants)

    # Strict promotion policy: an entrant with evidence_strength == "none"
    # (evaluated_count == 0) is NEVER selected or promoted as a winner.
    evaluated_compiling = [
        e
        for e in ranked_entrants
        if e.compiles and e.source is not None and e.evidence_strength != EVIDENCE_NONE
    ]
    if num_compiling == 0:
        inconclusive = False
        outcome_status = OUTCOME_ALL_FAILED_COMPILE
        winner_promoted = False
        winner_index = None
    elif not evaluated_compiling:
        inconclusive = True
        outcome_status = OUTCOME_INCONCLUSIVE_BUDGET
        winner_promoted = False
        winner_index = None
    elif any(e.pass_count > 0 for e in evaluated_compiling):
        best = evaluated_compiling[0]
        inconclusive = False
        outcome_status = OUTCOME_VERIFIED_WINNER
        winner_promoted = True
        winner_index = best.index
    elif unevaluated_indices:
        # All evaluated entrants were falsified (0 passes), while at least one
        # compiling competitor could not be evaluated due to budget exhaustion.
        # Refuse to promote either the falsified entrant or the unevaluated one.
        inconclusive = True
        outcome_status = OUTCOME_INCONCLUSIVE_BUDGET
        winner_promoted = False
        winner_index = None
    else:
        # Every compiling entrant was evaluated (evidence_strength != "none")
        # and all achieved 0 passes.
        best = evaluated_compiling[0]
        inconclusive = False
        outcome_status = OUTCOME_ALL_EVALUATED_FALSIFIED
        winner_promoted = True
        winner_index = best.index

    runner_up_index: int | None = None
    if winner_index is not None:
        for e in evaluated_compiling:
            if e.index != winner_index:
                runner_up_index = e.index
                break

    winner_cexs = (
        entrants[winner_index].counterexamples if winner_index is not None else ()
    )
    winner_diff = analyze_counterexamples(winner_cexs)

    distinct_runner_up: list[Counterexample] = []
    if winner_index is not None and runner_up_index is not None:
        win_by_inp = {cx.input: classify_counterexample(cx) for cx in winner_cexs}
        for cx in entrants[runner_up_index].counterexamples:
            mode = classify_counterexample(cx)
            if cx.input not in win_by_inp or win_by_inp[cx.input] != mode:
                distinct_runner_up.append(cx)
    runner_up_diff = analyze_counterexamples(distinct_runner_up)

    discriminators = tuple(
        inp
        for _ev_id, inp, _o in active_bank
        if len(obs_keys_by_input.get(inp, ())) > 1
    )
    used_ev_ids = tuple(ev_id for ev_id, _inp, _o in active_bank)

    return TournamentOutcome(
        tournament_id=tournament_id,
        step=step,
        round_no=round_no,
        entrants=tuple(entrants),
        rankings=ranked_indices,
        winner_index=winner_index,
        runner_up_index=runner_up_index,
        eval_inputs_count=len(active_bank),
        oracle_execs=oracle_execs,
        candidate_execs=cand_execs,
        compile_attempts=compile_attempts,
        compile_failures=compile_failures,
        evidence_ids=used_ev_ids,
        winner_diff_summary=winner_diff,
        runner_up_distinct_failures=tuple(distinct_runner_up),
        runner_up_diff_summary=runner_up_diff,
        discriminator_inputs=discriminators,
        allocation_policy=allocation_policy,
        evaluation_complete=evaluation_complete,
        unevaluated_indices=unevaluated_indices,
        inconclusive=inconclusive,
        outcome_status=outcome_status,
        winner_promoted=winner_promoted,
        selection_seed=selection_seed,
    )
