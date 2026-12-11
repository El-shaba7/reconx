"""Read-only artifact verification for a completed experiment.

Purpose: make the end-to-end workflow's last stage checkable.  The
``pilot-real-20261016-020531`` pilot produced 30 ``run_result.json`` files
but no ``eval.json`` / ``eval_summary.json`` / report, because evaluation is
a separate CLI stage and nothing verified that it had been run.

Under the approved P4-OP policy every planned cell
``(target, arm, replication)`` must terminate in exactly one of two states,
and both must produce an ``eval.json``:

* ``SCORED``       - a terminal candidate exists; the held-out agreement is
  measured (0.0 if that candidate never compiled);
* ``NO_CANDIDATE`` - no candidate was ever saved; the agreement is the
  *predefined* 0.0 and the run stays in the intention-to-treat denominator.

``verify_artifacts`` answers, without writing anything and without making any
model call:

  1. Is the observed cell set exactly the planned set (no missing, no
     unexpected, no duplicated cell)?
  2. Does every cell have a ``run_result.json`` that resolves to ``SCORED``
     or ``NO_CANDIDATE`` with internally consistent terminal-candidate and
     technical-failure metadata?
  3. Does every cell have a schema-valid ``eval.json``?  A missing or corrupt
     evaluation artifact is a **pipeline defect**, never a zero outcome - and
     a legitimate ``NO_CANDIDATE`` cell is never reported as a defect.
  4. Was the primary metric computed from the held-out split only
     (``heldout_n``), and is it the documented exact-observable agreement
     (stdout/stderr/exit code, timeout/output-limit flags included)?
  5. Does a run with no compilable candidate carry the predefined failure
     score (agreement 0.0) rather than a manufactured value?
  6. Is every technical/model/budget/infrastructure failure explicitly
     classified, and does the report name every failed or missing run?

``status == "ok"`` is an execution record only; it is never treated as
behavioral correctness.  Only the held-out agreement value is the primary
metric, and ``run_result.json`` deliberately contains no evaluation field.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .config import ExperimentConfig
from .prompts import PLANNER_ACTIONS
from .provenance import REQUIRED_EXPERIMENT_KEYS, REQUIRED_FINGERPRINT_KEYS
from .targets import REPO_ROOT
from .tool_agents import TOOL_NAMES

OK_STATUSES = ("ok", "candidate_broken")
TERMINAL_STATUSES = ("ok", "candidate_broken", "error", "budget_exhausted")
OUTCOMES = ("SCORED", "NO_CANDIDATE")
FAILURE_CATEGORIES = ("model_call", "budget_exhausted", "infrastructure",
                      "prompt_budget")
SCORINGS = ("measured", "measured_zero_uncompilable",
            "predefined_zero_no_candidate")

_CELL_RE = re.compile(r"^arm([A-Za-z0-9]+)_rep(\d+)$")

REPRO_ERROR = "REPRODUCIBILITY METADATA"

# Frozen, machine-readable source of truth for the pre-registered output-token
# budget.  It is deliberately INDEPENDENT of both experiment_config.json and
# report.json, so a report generated from an incorrect runtime configuration
# cannot become the authority for what was preregistered.
PREREG_PATH = REPO_ROOT / "docs" / "PREREGISTERED_PROTOCOL.json"
TOKEN_DRIFT = "TOKEN BUDGET DRIFT"

NOTE = ("status=ok is an execution record only; the primary metric is "
        "held-out exact agreement in eval.json (stdout bytes, stderr bytes, "
        "exit code; timeout and output-limit flags included)")


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def expected_cells(cfg: ExperimentConfig) -> list[tuple[str, str, int]]:
    return [(tid, arm, rep)
            for tid in cfg.targets
            for arm in cfg.arms
            for rep in range(cfg.repetitions)]


def cell_id(cell: tuple[str, str, int]) -> str:
    tid, arm, rep = cell
    return f"{tid}_arm{arm}_rep{rep}"


def _empty(runs_root: Path, errors: list[str], n_expected: int) -> dict[str, Any]:
    return {
        "runs_root": str(runs_root), "ok": False, "errors": errors,
        "warnings": [], "n_expected": n_expected, "n_present": 0,
        "n_evaluated": 0, "n_technical_failures": 0, "n_scored": 0,
        "n_no_candidate": 0, "n_candidate_broken": 0,
        "n_model_call_failures": 0, "n_budget_exhausted": 0,
        "n_infrastructure_failures": 0, "n_truncations": 0,
        "n_pipeline_defects": len(errors), "n_duplicate_cells": 0,
        "pipeline_defects": list(errors), "duplicate_cells": [],
        "target_binaries": None,
        "cells": [], "runs": [], "note": NOTE,
    }


def _check_candidate_metadata(cell: str, res: dict, run_dir: Path,
                              errors: list[str]) -> dict[str, Any]:
    """Validate final_candidate + technical_failure; return a summary."""
    out: dict[str, Any] = {"outcome": None, "present": None, "round": None,
                           "compiles": None, "category": None,
                           "initial_generation": None, "refinement": None}
    fc = res.get("final_candidate")
    tf = res.get("technical_failure")
    status = res.get("status")
    if not isinstance(fc, dict):
        errors.append(f"MISSING/INVALID final_candidate metadata: {cell}")
        return out
    for key in ("present", "round", "tag", "compiles", "path"):
        if key not in fc:
            errors.append(f"MISSING final_candidate.{key}: {cell}")
    present = fc.get("present")
    compiles = fc.get("compiles")
    if not isinstance(present, bool):
        errors.append(f"INVALID final_candidate.present (not a bool): {cell}")
    if not isinstance(compiles, bool):
        errors.append(f"INVALID final_candidate.compiles (not a bool): {cell}")
    if present:
        rnd_val = fc.get("round")
        if not isinstance(rnd_val, int) or rnd_val < 0:
            errors.append(
                f"BAD final_candidate.round for present candidate: {cell} "
                f"({rnd_val!r})")
        if not isinstance(fc.get("tag"), str) or not fc.get("tag"):
            errors.append(f"BAD final_candidate.tag for present candidate: {cell}")
        rel = fc.get("path")
        if not isinstance(rel, str) or not rel:
            errors.append(f"BAD final_candidate.path for present candidate: {cell}")
        elif not (run_dir / rel).is_file():
            errors.append(f"MISSING candidate file {rel}: {cell}")
    else:
        for key in ("round", "tag", "path"):
            if fc.get(key) is not None:
                errors.append(
                    f"INCONSISTENT final_candidate.{key} for absent candidate: "
                    f"{cell} ({fc.get(key)!r} with present=false)")
        if compiles is not False:
            errors.append(
                f"INCONSISTENT final_candidate.compiles for absent candidate: "
                f"{cell} (must be false)")
    outcome = res.get("outcome")
    if outcome not in OUTCOMES:
        errors.append(f"MISSING/INVALID outcome (SCORED|NO_CANDIDATE): {cell}")
    elif present is True and outcome != "SCORED":
        errors.append(f"INCONSISTENT outcome {outcome!r} with present candidate: {cell}")
    elif present is False and outcome != "NO_CANDIDATE":
        errors.append(f"INCONSISTENT outcome {outcome!r} without candidate: {cell}")
    if status == "ok" and not (present is True and compiles is True):
        errors.append(f"INCONSISTENT status=ok without a compiling candidate: {cell}")
    if not isinstance(tf, dict):
        errors.append(f"MISSING/INVALID technical_failure metadata: {cell}")
    else:
        failed = status not in OK_STATUSES
        if tf.get("present") is not failed:
            errors.append(
                f"INCONSISTENT technical_failure.present ({tf.get('present')!r}) "
                f"with status {status!r}: {cell}")
        cat = tf.get("category")
        if failed and cat not in FAILURE_CATEGORIES:
            errors.append(
                f"UNCLASSIFIED technical failure (category={cat!r}): {cell}")
        if not failed and cat is not None:
            errors.append(f"technical_failure.category set without failure: {cell}")
        ig, rf = tf.get("initial_generation"), tf.get("refinement")
        if not isinstance(ig, bool) or not isinstance(rf, bool):
            errors.append(f"INVALID technical_failure stage flags: {cell}")
        elif int(ig) + int(rf) != int(bool(failed)):
            errors.append(
                f"INCONSISTENT technical_failure stage flags "
                f"(initial_generation={ig}, refinement={rf}, failed={failed}): {cell}")
        elif failed and ig and present is True:
            errors.append(
                f"INCONSISTENT initial_generation=true with an available "
                f"candidate: {cell}")
        out.update({"category": cat, "initial_generation": ig, "refinement": rf})
    if status not in TERMINAL_STATUSES:
        errors.append(f"UNKNOWN run status {status!r}: {cell}")
    out.update({"outcome": outcome, "present": present, "round": fc.get("round"),
                "compiles": compiles})
    return out


def _check_eval(cell: str, ev: Any, res: dict, cand: dict,
                cfg: ExperimentConfig, errors: list[str],
                warnings: list[str], entry: dict[str, Any]) -> bool:
    """Validate one eval.json. Returns True when it is schema-valid."""
    if not isinstance(ev, dict):
        errors.append(f"MALFORMED eval.json (not an object): {cell}")
        return False
    ok = True
    for key in ("heldout_n", "result", "scoring", "terminal_candidate",
                "final", "rounds"):
        if key not in ev:
            errors.append(f"MALFORMED eval.json (missing {key}): {cell}")
            ok = False
    if ev.get("heldout_n") != cfg.n_heldout:
        errors.append(
            f"BAD heldout_n in {cell}/eval.json: {ev.get('heldout_n')} "
            f"!= {cfg.n_heldout}"
            " (primary metric must be computed on the held-out split)")
        ok = False
    result = ev.get("result")
    scoring = ev.get("scoring")
    if result not in OUTCOMES:
        errors.append(f"MALFORMED eval.json result {result!r}: {cell}")
        ok = False
    if scoring not in SCORINGS:
        errors.append(f"MALFORMED eval.json scoring {scoring!r}: {cell}")
        ok = False
    if cand.get("outcome") is not None and result != cand["outcome"]:
        errors.append(
            f"INCONSISTENT outcome in {cell}: run_result={cand['outcome']!r} "
            f"eval={result!r}")
        ok = False
    tc = ev.get("terminal_candidate")
    if not isinstance(tc, dict) or tc.get("present") is not cand.get("present"):
        errors.append(
            f"INCONSISTENT terminal_candidate.present in {cell}/eval.json: "
            f"{None if not isinstance(tc, dict) else tc.get('present')!r} "
            f"!= {cand.get('present')!r}")
        ok = False
    for key in ("initial", "final"):
        block = ev.get(key)
        if block is None:
            if key == "initial" and result == "SCORED":
                errors.append(
                    f"MALFORMED eval.json (missing initial block for a SCORED "
                    f"run): {cell}")
                ok = False
            continue
        if not isinstance(block, dict):
            errors.append(f"MALFORMED eval.json {key} block: {cell}")
            ok = False
            continue
        if block.get("n") != cfg.n_heldout:
            errors.append(
                f"BAD {key}.n in {cell}/eval.json: {block.get('n')} "
                f"!= {cfg.n_heldout}")
            ok = False
        compiles, agree = block.get("compiles"), block.get("agreement")
        if not isinstance(agree, (int, float)) or not (0.0 <= float(agree) <= 100.0):
            errors.append(f"BAD {key}.agreement in {cell}/eval.json: {agree!r}")
            ok = False
        # documented convention: uncompilable candidate scores 0.0
        if compiles is False and agree != 0.0:
            errors.append(
                f"INCONSISTENT SCORE in {cell}/eval.json: "
                f"{key}.compiles=False but agreement={agree} "
                "(uncompilable candidate must score 0.0)")
            ok = False
        if key == "final":
            entry["final_agreement"] = agree
            entry["final_compiles"] = compiles
            if compiles is not cand.get("compiles"):
                errors.append(
                    f"INCONSISTENT final.compiles in {cell}: eval.json="
                    f"{compiles!r} run_result.final_candidate="
                    f"{cand.get('compiles')!r}")
                ok = False
            if cand.get("present") and block.get("round") != cand.get("round"):
                errors.append(
                    f"INCONSISTENT final.round in {cell}: eval.json="
                    f"{block.get('round')!r} run_result.final_candidate="
                    f"{cand.get('round')!r}")
                ok = False
        else:
            entry["initial_agreement"] = agree
            entry["initial_compiles"] = compiles
    if result == "NO_CANDIDATE":
        fin = ev.get("final") or {}
        expected = {"round": None, "compiles": False, "agreement": 0.0,
                    "n": cfg.n_heldout}
        if {k: fin.get(k) for k in expected} != expected:
            errors.append(
                f"INCONSISTENT NO_CANDIDATE final block in {cell}/eval.json: "
                f"{fin!r} (must be the predefined "
                "{round:null, compiles:false, agreement:0.0, n:heldout})")
            ok = False
        if scoring != "predefined_zero_no_candidate":
            errors.append(
                f"INCONSISTENT scoring for NO_CANDIDATE cell {cell}: {scoring!r}")
            ok = False
    elif result == "SCORED" and scoring == "predefined_zero_no_candidate":
        errors.append(f"INCONSISTENT scoring for SCORED cell {cell}: {scoring!r}")
        ok = False
    if ev.get("rounds") == [] and result == "SCORED":
        warnings.append(f"{cell}: SCORED with an empty rounds list in eval.json")
    return ok


def _is_int(value: Any) -> bool:
    """True for a genuine integer (bools are rejected despite int subclassing)."""
    return isinstance(value, int) and not isinstance(value, bool)


def frozen_token_budget() -> tuple[Any, str | None]:
    """Read the frozen output-token budget from the preregistration file.

    Returns ``(value, error)``.  ``value`` is None whenever the preregistration
    file is missing, malformed, or does not carry an integer ``max_tokens``;
    there is deliberately no default, so a missing preregistration can never be
    silently satisfied by a runtime value.
    """
    if not PREREG_PATH.is_file():
        return None, f"{TOKEN_DRIFT}: preregistration file {PREREG_PATH} is missing"
    data = _load(PREREG_PATH)
    if not isinstance(data, dict):
        return None, f"{TOKEN_DRIFT}: preregistration file {PREREG_PATH} is not a JSON object"
    if "max_tokens" not in data:
        return None, (f"{TOKEN_DRIFT}: preregistration file {PREREG_PATH} has no "
                      "'max_tokens' field")
    value = data["max_tokens"]
    if not _is_int(value):
        return None, (f"{TOKEN_DRIFT}: preregistered max_tokens is not an "
                      f"integer: {value!r}")
    return value, None


def _check_token_budget(cell: str, res: dict, frozen: Any,
                        errors: list[str]) -> bool:
    """Compare one run's recorded cap against the frozen preregistered value."""
    backend = res.get("backend")
    if not isinstance(backend, dict) or "max_tokens" not in backend:
        errors.append(
            f"{TOKEN_DRIFT}: {cell}/run_result.json has no "
            "backend.max_tokens metadata")
        return False
    value = backend.get("max_tokens")
    if not _is_int(value):
        errors.append(
            f"{TOKEN_DRIFT}: {cell}/run_result.json backend.max_tokens is not "
            f"an integer: {value!r}")
        return False
    if value != frozen:
        errors.append(
            f"{TOKEN_DRIFT}: {cell} ran with max_tokens={value} but "
            f"{frozen} was preregistered")
        return False
    return True


def _check_experiment_provenance(exp_cfg: Any, errors: list[str],
                                warnings: list[str]) -> str | None:
    """Validate the experiment-level provenance block; return its fingerprint.

    A missing or malformed block is an error (metadata must never be silently
    fabricated or defaulted).  An *unavailable* fact - e.g. no Git repository -
    is reported as a warning, with the deterministic source fingerprint taking
    over as the binding.
    """
    if not isinstance(exp_cfg, dict):
        return None
    prov = exp_cfg.get("provenance")
    if not isinstance(prov, dict):
        errors.append(
            f"{REPRO_ERROR}: experiment_config.json has no provenance block; "
            "the experiment is not bound to a code/compiler/runtime state")
        return None
    missing = [k for k in REQUIRED_EXPERIMENT_KEYS if k not in prov]
    if missing:
        errors.append(
            f"{REPRO_ERROR}: experiment_config.json provenance is missing "
            f"{', '.join(missing)}")
    sf = prov.get("source_fingerprint")
    fingerprint = None
    if not isinstance(sf, dict):
        errors.append(
            f"{REPRO_ERROR}: provenance.source_fingerprint is missing or "
            "malformed")
    else:
        absent = [k for k in REQUIRED_FINGERPRINT_KEYS if k not in sf]
        if absent:
            errors.append(
                f"{REPRO_ERROR}: provenance.source_fingerprint is missing "
                f"{', '.join(absent)}")
        elif not isinstance(sf.get("fingerprint"), str) or not sf.get("fingerprint"):
            errors.append(
                f"{REPRO_ERROR}: provenance.source_fingerprint.fingerprint is "
                f"not a non-empty string: {sf.get('fingerprint')!r}")
        else:
            fingerprint = sf["fingerprint"]
    compiler = prov.get("compiler")
    if isinstance(compiler, dict):
        if compiler.get("available") and not compiler.get("version"):
            errors.append(
                f"{REPRO_ERROR}: provenance.compiler claims availability but "
                "records no version")
        elif not compiler.get("available"):
            warnings.append(
                f"{REPRO_ERROR}: no local C compiler identity was recorded")
    runtime = prov.get("runtime")
    if isinstance(runtime, dict) and not runtime.get("python"):
        errors.append(f"{REPRO_ERROR}: provenance.runtime.python is missing")
    git = prov.get("git")
    if isinstance(git, dict) and not git.get("available"):
        warnings.append(
            f"{REPRO_ERROR}: no Git revision available ({git.get('error')}); "
            "the deterministic source fingerprint is the binding")
    prereg = prov.get("preregistration")
    if isinstance(prereg, dict) and not prereg.get("sha256"):
        errors.append(
            f"{REPRO_ERROR}: provenance.preregistration.sha256 is missing; "
            "the run is not bound to a frozen protocol file")
    targets = prov.get("targets")
    if isinstance(targets, dict):
        if not targets.get("available"):
            errors.append(
                f"{REPRO_ERROR}: provenance.targets reports no available oracle "
                f"binary (missing: {', '.join(targets.get('missing') or []) or '?'})")
        tmap = targets.get("targets")
        if not isinstance(tmap, dict):
            errors.append(
                f"{REPRO_ERROR}: provenance.targets.targets is not an object")
        else:
            for tid, tmeta in sorted(tmap.items()):
                if not isinstance(tmeta, dict):
                    errors.append(
                        f"{REPRO_ERROR}: provenance.targets.{tid} is not an object")
                    continue
                sha = tmeta.get("sha256")
                if not isinstance(sha, str) or len(sha) != 64 or any(
                    ch not in "0123456789abcdef" for ch in sha
                ):
                    errors.append(
                        f"{REPRO_ERROR}: provenance.targets.{tid}.sha256 is "
                        f"missing or invalid: {sha!r}")
                stripped = tmeta.get("stripped")
                if stripped is not None and not isinstance(stripped, bool):
                    errors.append(
                        f"{REPRO_ERROR}: provenance.targets.{tid}.stripped is "
                        f"not a boolean: {stripped!r}")
                if tmeta.get("error"):
                    errors.append(
                        f"{REPRO_ERROR}: provenance.targets.{tid} binary "
                        f"inspection failed: {tmeta['error']}")
                if "format" in tmeta and tmeta["format"] not in ("ELF", "PE/COFF"):
                    errors.append(
                        f"{REPRO_ERROR}: provenance.targets.{tid}.format is "
                        f"not a valid executable format: {tmeta['format']!r}")
                if "arch" in tmeta and (
                    not isinstance(tmeta["arch"], str)
                    or not tmeta["arch"]
                    or tmeta["arch"] == "unknown"
                ):
                    errors.append(
                        f"{REPRO_ERROR}: provenance.targets.{tid}.arch is "
                        f"missing or unknown: {tmeta['arch']!r}")
                if "size_bytes" in tmeta and (
                    not _is_int(tmeta["size_bytes"]) or tmeta["size_bytes"] <= 0
                ):
                    errors.append(
                        f"{REPRO_ERROR}: provenance.targets.{tid}.size_bytes "
                        f"is not a positive integer: {tmeta['size_bytes']!r}")
    if "prompt_version" in prov and (
        not isinstance(prov.get("prompt_version"), str)
        or not prov["prompt_version"]
    ):
        errors.append(
            f"{REPRO_ERROR}: provenance.prompt_version is not a non-empty string")
    if "multi_agent_versions" in prov:
        mav = prov.get("multi_agent_versions")
        if not isinstance(mav, dict):
            errors.append(
                f"{REPRO_ERROR}: provenance.multi_agent_versions is not an object"
            )
        else:
            for mkey in ("tool_agents", "planner", "tournament"):
                mval = mav.get(mkey)
                if not isinstance(mval, str) or not mval:
                    errors.append(
                        f"{REPRO_ERROR}: provenance.multi_agent_versions.{mkey} "
                        f"is missing or invalid: {mval!r}"
                    )
    return fingerprint


def _check_multi_agent_metadata(
    cell: str,
    arm: str,
    res: dict[str, Any],
    runs_root: Path,
    errors: list[str],
) -> None:
    """Validate Phase 2 Planner, Tool Agent, and Tournament records & ledger parity."""
    tools = res.get("tool_invocations")
    plans = res.get("planner_decisions")
    tourns = res.get("tournaments")
    action_instances = res.get("action_instances")
    agent_proposals = res.get("agent_proposals")
    authorized_reuses = res.get("authorized_reuses")
    executions = res.get("executions")

    if tools is not None and not isinstance(tools, list):
        errors.append(f"MALFORMED tool_invocations (not a list): {cell}")
        return
    if plans is not None and not isinstance(plans, list):
        errors.append(f"MALFORMED planner_decisions (not a list): {cell}")
        return
    if tourns is not None and not isinstance(tourns, list):
        errors.append(f"MALFORMED tournaments (not a list): {cell}")
        return
    for _name, _value in (
        ("action_instances", action_instances),
        ("agent_proposals", agent_proposals),
        ("authorized_reuses", authorized_reuses),
        ("executions", executions),
    ):
        if _value is not None and not isinstance(_value, list):
            errors.append(f"MALFORMED {_name} (not a list): {cell}")
            return

    if arm == "D" and not plans:
        errors.append(f"MISSING planner_decisions for coordinated Arm D run: {cell}")

    for idx, t_item in enumerate(tools or []):
        if not isinstance(t_item, dict):
            errors.append(f"MALFORMED tool_invocations[{idx}] in {cell}")
            continue
        if t_item.get("tool") not in TOOL_NAMES:
            errors.append(
                f"UNKNOWN tool_invocations[{idx}].tool {t_item.get('tool')!r}: {cell}"
            )
        ev_ids = t_item.get("evidence_ids")
        if not isinstance(ev_ids, list) or any(
            not isinstance(e, str) or not e for e in ev_ids
        ):
            errors.append(
                f"INVALID tool_invocations[{idx}].evidence_ids in {cell}"
            )
        if not _is_int(t_item.get("oracle_execs")) or t_item["oracle_execs"] < 0:
            errors.append(
                f"INVALID tool_invocations[{idx}].oracle_execs in {cell}"
            )

    behavioral_refs: list[str] = []
    for idx, p_item in enumerate(plans or []):
        if not isinstance(p_item, dict):
            errors.append(f"MALFORMED planner_decisions[{idx}] in {cell}")
            continue
        if p_item.get("action") not in PLANNER_ACTIONS:
            errors.append(
                f"UNKNOWN planner_decisions[{idx}].action "
                f"{p_item.get('action')!r}: {cell}"
            )
        if not _is_int(p_item.get("step")) or p_item["step"] < 0:
            errors.append(f"INVALID planner_decisions[{idx}].step in {cell}")
        if not isinstance(p_item.get("rationale"), str) or not p_item["rationale"].strip():
            errors.append(f"EMPTY planner_decisions[{idx}].rationale in {cell}")
        ev_ids = p_item.get("evidence_ids")
        if not isinstance(ev_ids, list) or any(
            not isinstance(e, str) or not e for e in ev_ids
        ):
            errors.append(
                f"INVALID planner_decisions[{idx}].evidence_ids in {cell}"
            )
        else:
            behavioral_refs.extend(ev_ids)
        if p_item.get("action_ref") not in (None, ""):
            if p_item.get("proposal_disposition") != "ACCEPTED":
                errors.append(
                    f"CTAP decision with action_ref must be ACCEPTED in {cell}: {p_item.get('proposal_disposition')!r}"
                )
            if not p_item.get("proposal_id"):
                errors.append(f"CTAP decision missing proposal_id in {cell}")

    for idx, tr_item in enumerate(tourns or []):
        if not isinstance(tr_item, dict):
            errors.append(f"MALFORMED tournaments[{idx}] in {cell}")
            continue
        k = tr_item.get("k_candidates")
        rankings = tr_item.get("rankings")
        entrants = tr_item.get("entrants")
        if not _is_int(k) or k < 1:
            errors.append(f"INVALID tournaments[{idx}].k_candidates in {cell}")
            continue
        if not isinstance(rankings, list) or sorted(rankings) != list(range(k)):
            errors.append(
                f"INVALID tournaments[{idx}].rankings {rankings!r} for k={k}: {cell}"
            )
        if not isinstance(entrants, list) or len(entrants) != k:
            errors.append(
                f"INCONSISTENT tournaments[{idx}].entrants count for k={k}: {cell}"
            )
        ev_ids = tr_item.get("evidence_ids")
        if not isinstance(ev_ids, list) or any(
            not isinstance(e, str) or not e for e in ev_ids
        ):
            errors.append(f"INVALID tournaments[{idx}].evidence_ids in {cell}")
        else:
            behavioral_refs.extend(ev_ids)

    if arm == "D" and res.get("ctap_enabled") is False:
        for idx, prop in enumerate(agent_proposals or []):
            if isinstance(prop, dict) and (
                prop.get("source") == "cross_agent"
                or prop.get("creator_agent_id") != prop.get("agent_id")
            ):
                errors.append(
                    f"{REPRO_ERROR}: cross-agent proposal recorded while ctap_enabled=False in {cell}[{idx}]"
                )
        for idx, reuse in enumerate(authorized_reuses or []):
            if isinstance(reuse, dict) and (
                reuse.get("source") == "cross_agent"
                or reuse.get("creator_agent_id") != reuse.get("adopter_agent_id")
            ):
                errors.append(
                    f"{REPRO_ERROR}: cross-agent authorized_reuse recorded while ctap_enabled=False in {cell}[{idx}]"
                )

    agent_mode = res.get("agent_mode")
    agent_llm_usage = res.get("agent_llm_usage")
    if arm == "D" and agent_mode is not None and agent_mode not in (
        "deterministic",
        "llm",
    ):
        errors.append(f"{REPRO_ERROR}: invalid agent_mode {agent_mode!r} in {cell}")
    if arm == "D" and isinstance(agent_llm_usage, dict):
        bpol = agent_llm_usage.get("budget_policy")
        per_agent = agent_llm_usage.get("per_agent")
        if isinstance(bpol, dict) and isinstance(per_agent, dict):
            max_calls_run = bpol.get("max_llm_calls_per_agent_per_run")
            max_tok_run = bpol.get("max_llm_tokens_per_agent_per_run")
            for aid, astats in sorted(per_agent.items()):
                if not isinstance(astats, dict):
                    continue
                c_used = astats.get("calls_used")
                a_tok = astats.get("accepted_tokens")
                if (
                    _is_int(max_calls_run)
                    and _is_int(c_used)
                    and c_used > max_calls_run
                ):
                    errors.append(
                        f"{REPRO_ERROR}: agent {aid} exceeded max_llm_calls_per_agent_per_run "
                        f"({c_used} > {max_calls_run}) in {cell}"
                    )
                if (
                    _is_int(max_tok_run)
                    and _is_int(a_tok)
                    and a_tok > max_tok_run
                ):
                    errors.append(
                        f"{REPRO_ERROR}: agent {aid} exceeded max_llm_tokens_per_agent_per_run "
                        f"({a_tok} > {max_tok_run}) in {cell}"
                    )
                if agent_mode == "deterministic" and _is_int(c_used) and c_used > 0:
                    errors.append(
                        f"{REPRO_ERROR}: deterministic agent {aid} recorded {c_used} LLM calls in {cell}"
                    )

    ledger_path = runs_root / "ledger.sqlite"
    if arm == "D" and ledger_path.is_file():
        try:
            conn = sqlite3.connect(str(ledger_path))
            try:
                known_ev = {
                    r[0]
                    for r in conn.execute(
                        "SELECT obs_id FROM observations WHERE run_id=?", (cell,)
                    )
                } | {
                    r[0]
                    for r in conn.execute(
                        "SELECT cex_id FROM counterexamples WHERE run_id=?", (cell,)
                    )
                }
                for eid in behavioral_refs:
                    if eid not in known_ev:
                        errors.append(
                            f"{REPRO_ERROR}: untraceable behavioral evidence_id "
                            f"{eid!r} in {cell}"
                        )
                        break
                n_tools_db = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM tool_invocations WHERE run_id=?",
                        (cell,),
                    ).fetchone()[0]
                )
                n_plans_db = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM planner_decisions WHERE run_id=?",
                        (cell,),
                    ).fetchone()[0]
                )
                n_tourns_db = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM tournament_evaluations WHERE run_id=?",
                        (cell,),
                    ).fetchone()[0]
                )
                if tools is not None and n_tools_db != len(tools):
                    errors.append(
                        f"LEDGER MISMATCH in {cell}: tool_invocations "
                        f"ledger={n_tools_db} != run_result={len(tools)}"
                    )
                if plans is not None and n_plans_db != len(plans):
                    errors.append(
                        f"LEDGER MISMATCH in {cell}: planner_decisions "
                        f"ledger={n_plans_db} != run_result={len(plans)}"
                    )
                if tourns is not None and n_tourns_db != len(tourns):
                    errors.append(
                        f"LEDGER MISMATCH in {cell}: tournament_evaluations "
                        f"ledger={n_tourns_db} != run_result={len(tourns)}"
                    )
                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if "action_instances" in tables:
                    db_instances = {
                        str(r[0]): str(r[1])
                        for r in conn.execute(
                            "SELECT action_ref, action_type FROM action_instances WHERE run_id=?",
                            (cell,),
                        )
                    }
                    if "TERMINATE" in db_instances.values():
                        errors.append(f"{REPRO_ERROR}: TERMINATE is not transferable in {cell}")
                    for p_item in plans or []:
                        if not isinstance(p_item, dict):
                            continue
                        ref = p_item.get("action_ref")
                        if ref:
                            if ref not in db_instances:
                                errors.append(
                                    f"{REPRO_ERROR}: untraceable CTAP action_ref {ref!r} in {cell}"
                                )
                            elif db_instances[ref] != p_item.get("action"):
                                errors.append(
                                    f"{REPRO_ERROR}: CTAP action_ref/action mismatch for {ref!r} in {cell}"
                                )
                    if action_instances is not None:
                        n_inst_db = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM action_instances WHERE run_id=?", (cell,)
                            ).fetchone()[0]
                        )
                        if n_inst_db != len(action_instances):
                            errors.append(
                                f"LEDGER MISMATCH in {cell}: action_instances ledger={n_inst_db} != run_result={len(action_instances)}"
                            )
                if "agent_action_proposals" in tables and agent_proposals is not None:
                    n_prop_db = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM agent_action_proposals WHERE run_id=?", (cell,)
                        ).fetchone()[0]
                    )
                    if n_prop_db != len(agent_proposals):
                        errors.append(
                            f"LEDGER MISMATCH in {cell}: agent_action_proposals ledger={n_prop_db} != run_result={len(agent_proposals)}"
                        )
                if "action_reuse" in tables and authorized_reuses is not None:
                    n_reuse_db = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM action_reuse WHERE run_id=?", (cell,)
                        ).fetchone()[0]
                    )
                    if n_reuse_db != len(authorized_reuses):
                        errors.append(
                            f"LEDGER MISMATCH in {cell}: action_reuse ledger={n_reuse_db} != run_result={len(authorized_reuses)}"
                        )
                planner_llm_db = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM model_calls WHERE run_id=? AND role='planner'",
                        (cell,),
                    ).fetchone()[0]
                )
                if planner_llm_db > 0:
                    errors.append(
                        f"{REPRO_ERROR}: Arm D planner role made {planner_llm_db} LLM call(s) in {cell}"
                    )
                if "agent_llm_calls" in tables and isinstance(agent_llm_usage, dict):
                    n_agent_db = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM agent_llm_calls WHERE run_id=?",
                            (cell,),
                        ).fetchone()[0]
                    )
                    total_usage_calls = agent_llm_usage.get("total_calls")
                    if _is_int(total_usage_calls) and n_agent_db != total_usage_calls:
                        errors.append(
                            f"LEDGER MISMATCH in {cell}: agent_llm_calls ledger={n_agent_db} "
                            f"!= run_result={total_usage_calls}"
                        )
                    if agent_mode == "deterministic" and n_agent_db > 0:
                        errors.append(
                            f"{REPRO_ERROR}: deterministic mode recorded {n_agent_db} agent_llm_calls in {cell}"
                        )
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            errors.append(f"LEDGER READ FAILURE during verify of {cell}: {exc}")


def _check_run_provenance(cell: str, res: dict, fingerprint: str | None,
                          errors: list[str]) -> None:
    """Every run must carry the experiment's source fingerprint."""
    prov = res.get("provenance")
    if not isinstance(prov, dict):
        errors.append(
            f"{REPRO_ERROR}: {cell}/run_result.json has no provenance block")
        return
    value = prov.get("source_fingerprint")
    if not isinstance(value, str) or not value:
        errors.append(
            f"{REPRO_ERROR}: {cell}/run_result.json provenance has no "
            "source_fingerprint")
        return
    if fingerprint and value != fingerprint:
        errors.append(
            f"{REPRO_ERROR}: {cell} was produced by source fingerprint "
            f"{value[:16]}... but the experiment recorded {fingerprint[:16]}...")


def verify_artifacts(cfg: ExperimentConfig, runs_root: Path) -> dict[str, Any]:
    """Return a structured, read-only verification result.

    ``errors`` non-empty means the artifact set is not admissible for
    analysis.  ``warnings`` are informational and never flip the verdict.
    """
    runs_root = Path(runs_root)
    cells = expected_cells(cfg)
    if not runs_root.is_dir():
        return _empty(runs_root, [f"runs root does not exist: {runs_root}"],
                      len(cells))

    errors: list[str] = []
    warnings: list[str] = []
    pipeline_defects: list[str] = []
    duplicate_cells: list[str] = []
    checked: list[dict[str, Any]] = []
    present = evaluated = 0
    n_scored = n_no_candidate = 0
    n_broken = n_model_call = n_budget = n_infra = n_trunc = 0
    n_token_ok = 0
    technical: list[str] = []

    planned = set(cells)

    # --- frozen output-token budget (preregistration is the authority) -----
    frozen, frozen_err = frozen_token_budget()
    if frozen_err:
        errors.append(frozen_err)
    experiment_fingerprint = None
    target_binaries_meta: dict[str, Any] | None = None
    if frozen is not None:
        # experiment-level record of what was actually configured
        exp_cfg = _load(runs_root / "experiment_config.json")
        if not isinstance(exp_cfg, dict) or not isinstance(exp_cfg.get("backend"), dict):
            errors.append(
                f"{TOKEN_DRIFT}: experiment_config.json is missing or has no "
                "backend block")
        elif not _is_int((exp_cfg["backend"]).get("max_tokens")):
            errors.append(
                f"{TOKEN_DRIFT}: experiment_config.json backend.max_tokens is "
                f"not an integer: {exp_cfg['backend'].get('max_tokens')!r}")
        elif exp_cfg["backend"]["max_tokens"] != frozen:
            errors.append(
                f"{TOKEN_DRIFT}: experiment_config.json backend.max_tokens="
                f"{exp_cfg['backend']['max_tokens']} but {frozen} was "
                "preregistered")
        if exp_cfg is not None:
            experiment_fingerprint = _check_experiment_provenance(
                exp_cfg, errors, warnings)
            if isinstance(exp_cfg, dict) and isinstance(exp_cfg.get("provenance"), dict):
                tb = exp_cfg["provenance"].get("targets")
                if isinstance(tb, dict):
                    target_binaries_meta = tb

    # --- no unexpected run directories (a stray cell is an integrity defect)
    for tid in cfg.targets:
        target_root = runs_root / tid
        if not target_root.is_dir():
            continue
        for p in sorted(target_root.iterdir()):
            m = _CELL_RE.match(p.name)
            if not m or not p.is_dir():
                continue
            cell = (tid, m.group(1), int(m.group(2)))
            if cell not in planned:
                msg = f"UNEXPECTED CELL DIR: {tid}/{p.name} (not in the planned matrix)"
                errors.append(msg)
                pipeline_defects.append(msg)

    for tid, arm, rep in cells:
        run_id = cell_id((tid, arm, rep))
        run_dir = runs_root / tid / f"arm{arm}_rep{rep}"
        if not run_dir.is_dir():
            msg = f"MISSING RUN DIR: {tid}/arm{arm}_rep{rep}"
            errors.append(msg)
            pipeline_defects.append(msg)
            continue
        res = _load(run_dir / "run_result.json")
        if res is None:
            msg = f"MISSING/INVALID run_result.json: {run_id}"
            errors.append(msg)
            pipeline_defects.append(msg)
            continue
        present += 1
        if res.get("run_id") != run_id:
            errors.append(f"run_id mismatch in {run_id}/run_result.json: "
                          f"{res.get('run_id')!r} != {run_id!r}")
        if res.get("arm") not in (None, arm) or res.get("rep") not in (None, rep):
            errors.append(
                f"CELL IDENTITY MISMATCH in {run_id}/run_result.json: "
                f"arm={res.get('arm')!r} rep={res.get('rep')!r} in "
                f"arm{arm}_rep{rep}")
        if res.get("experimental") is False:
            warnings.append(f"NON-EXPERIMENTAL (mock backend) run: {run_id}")

        # token-budget drift is checked for EVERY run, before any eval.json
        # consideration, so a run is never skipped for missing artifacts
        if frozen is not None and _check_token_budget(run_id, res, frozen,
                                                      errors):
            n_token_ok += 1
        _check_run_provenance(run_id, res, experiment_fingerprint, errors)
        _check_multi_agent_metadata(run_id, arm, res, runs_root, errors)

        status = res.get("status")
        category = res.get("failure_category")
        if status not in OK_STATUSES:
            technical.append(run_id)
            if status == "budget_exhausted":
                n_budget += 1
            elif category == "model_call":
                n_model_call += 1
                # finish_reason is guaranteed by the technical_failure schema
                # block; model_failure is the older detailed record
                fr = (res.get("technical_failure") or {}).get("finish_reason")
                if fr is None:
                    fr = (res.get("model_failure") or {}).get("finish_reason")
                if fr == "length":
                    n_trunc += 1
            elif category == "infrastructure":
                n_infra += 1
        elif status == "candidate_broken":
            n_broken += 1

        entry: dict[str, Any] = {"run_id": run_id, "status": status,
                                 "failure_category": category,
                                 "evaluated": True}
        cand = _check_candidate_metadata(run_id, res, run_dir, errors)
        if cand.get("outcome") == "SCORED":
            n_scored += 1
        elif cand.get("outcome") == "NO_CANDIDATE":
            n_no_candidate += 1

        ev = _load(run_dir / "eval.json")
        if ev is None:
            detail = f"MISSING EVAL ARTIFACT: {run_id} (status={status}"
            detail += f", {category})" if category else ")"
            errors.append(detail)
            pipeline_defects.append(
                f"MISSING/INVALID eval.json (pipeline defect): {run_id}")
            entry["evaluated"] = False
            checked.append(entry)
            continue
        evaluated += 1
        _check_eval(run_id, ev, res, cand, cfg, errors, warnings, entry)
        checked.append(entry)

    # --- experiment-level artifacts -------------------------------------
    summary = _load(runs_root / "eval_summary.json")
    if summary is None:
        errors.append("MISSING eval_summary.json (run `reconx eval`)")
        pipeline_defects.append("MISSING/INVALID eval_summary.json")
    else:
        file_defects = summary.get("_pipeline_defects") or []
        pipeline_defects += [f"eval stage: {d}" for d in file_defects]
        if file_defects:
            errors.append(
                f"eval_summary.json records {len(file_defects)} pipeline "
                "defect(s) (run directories missing at evaluation time)")
        summary_cells = sorted(k for k in summary if not k.startswith("_"))
        expected_keys = sorted(f"{tid}/arm{arm}_rep{rep}" for tid, arm, rep in cells)
        missing_keys = [k for k in expected_keys if k not in summary_cells]
        extra_keys = [k for k in summary_cells if k not in expected_keys]
        for k in missing_keys:
            errors.append(f"eval_summary.json is missing cell {k}")
        for k in extra_keys:
            errors.append(f"eval_summary.json has an unexpected cell {k}")
        dupes = [k for k in set(summary_cells) if summary_cells.count(k) > 1]
        if dupes:
            duplicate_cells += dupes
            errors.append(f"DUPLICATE CELL in eval_summary.json: {', '.join(dupes)}")

    report = _load(runs_root / "report.json")
    if report is None:
        errors.append("MISSING/INVALID report.json (run `reconx report`)")
    else:
        md = runs_root / "report.md"
        if not md.is_file():
            errors.append("MISSING report.md (run `reconx report`)")
        named = " ".join(report.get("technical_failures") or [])
        # accept either the full run id (current report format) or the bare
        # arm<N>_rep<K> directory name
        missing = [r for r in technical
                   if r not in named and r.split("_", 1)[-1] not in named]
        if missing:
            errors.append("report does not name technical failures: "
                          + ", ".join(sorted(missing)))
        rows = report.get("runs") or []
        if isinstance(rows, list):
            seen: dict[str, int] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key = f"{row.get('target')}/{row.get('arm')}/{row.get('rep')}"
                seen[key] = seen.get(key, 0) + 1
            dupes = sorted(k for k, n in seen.items() if n > 1)
            if dupes:
                duplicate_cells += dupes
                errors.append(f"DUPLICATE CELL in report rows: {', '.join(dupes)}")
            reported_cells = {f"{r.get('target')}_arm{r.get('arm')}_rep{r.get('rep')}"
                              for r in rows if isinstance(r, dict)}
            for cell in cells:
                if cell_id(cell) not in reported_cells:
                    errors.append(
                        f"report rows do not cover cell {cell_id(cell)}")
        rdef = report.get("pipeline_defects")
        if rdef is None:
            warnings.append("report.json has no pipeline_defects field")
        elif [d for d in pipeline_defects if d not in " ".join(rdef)]:
            errors.append("report does not name pipeline defects: "
                          + "; ".join(d for d in pipeline_defects
                                      if d not in " ".join(rdef)))
        if frozen is not None:
            protocol = report.get("protocol")
            if not isinstance(protocol, dict) or "max_tokens" not in protocol:
                errors.append(
                    f"{TOKEN_DRIFT}: report.json protocol block has no "
                    "max_tokens metadata")
            elif not _is_int(protocol.get("max_tokens")):
                errors.append(
                    f"{TOKEN_DRIFT}: report.json protocol.max_tokens is not an "
                    f"integer: {protocol.get('max_tokens')!r}")
            elif protocol["max_tokens"] != frozen:
                errors.append(
                    f"{TOKEN_DRIFT}: report.json protocol.max_tokens="
                    f"{protocol['max_tokens']} but {frozen} was preregistered")

    if duplicate_cells:
        errors.append("duplicate cell identities present: "
                      + ", ".join(sorted(set(duplicate_cells))))

    n_defects = len(pipeline_defects) + len(set(duplicate_cells))
    return {
        "runs_root": str(runs_root),
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "n_expected": len(cells),
        "n_present": present,
        "n_evaluated": evaluated,
        "n_technical_failures": len(technical),
        "n_scored": n_scored,
        "n_no_candidate": n_no_candidate,
        "n_candidate_broken": n_broken,
        "n_model_call_failures": n_model_call,
        "n_budget_exhausted": n_budget,
        "n_infrastructure_failures": n_infra,
        "n_truncations": n_trunc,
        "token_budget_preregistered": frozen,
        "n_runs_token_budget_ok": n_token_ok,
        "experiment_source_fingerprint": experiment_fingerprint,
        "target_binaries": target_binaries_meta,
        "n_pipeline_defects": n_defects,
        "n_duplicate_cells": len(set(duplicate_cells)),
        "pipeline_defects": pipeline_defects,
        "duplicate_cells": sorted(set(duplicate_cells)),
        "cells": [cell_id(c) for c in cells],
        "runs": checked,
        "note": NOTE,
    }


def render_verification(result: dict[str, Any]) -> str:
    """Human-readable verification summary (stdout only; writes nothing)."""
    lines = [
        f"runs root: {result['runs_root']}",
        f"expected run cells: {result['n_expected']}",
        f"run_result.json present: {result['n_present']}",
        f"held-out evaluated: {result['n_evaluated']}",
        (f"terminal state: scored={result.get('n_scored', 0)} "
         f"no_candidate={result.get('n_no_candidate', 0)}"),
        (f"technical failures: {result['n_technical_failures']} "
         f"(model_call={result.get('n_model_call_failures', 0)}, "
         f"truncations={result.get('n_truncations', 0)}, "
         f"budget={result.get('n_budget_exhausted', 0)}, "
         f"infrastructure={result.get('n_infrastructure_failures', 0)})"),
        f"candidate_broken (scored 0.0): {result.get('n_candidate_broken', 0)}",
        f"pipeline defects: {result.get('n_pipeline_defects', 0)}",
        f"duplicate cells: {result.get('n_duplicate_cells', 0)}",
        (f"token budget      : preregistered="
         f"{result.get('token_budget_preregistered')} runs consistent="
         f"{result.get('n_runs_token_budget_ok', 0)}"),
    ]
    tb = result.get("target_binaries")
    if isinstance(tb, dict) and isinstance(tb.get("targets"), dict) and tb["targets"]:
        parts = []
        for tid, tmeta in sorted(tb["targets"].items()):
            if not isinstance(tmeta, dict):
                continue
            fmt = tmeta.get("format") or "sha256-only"
            arch = tmeta.get("arch")
            size = tmeta.get("size_bytes")
            detail = f"{tid}({fmt}"
            if arch:
                detail += f"/{arch}"
            if _is_int(size):
                detail += f"/{size}B"
            detail += f"/stripped={tmeta.get('stripped')})"
            parts.append(detail)
        if parts:
            lines.append("target binaries   : " + ", ".join(parts))
    for w in result["warnings"]:
        lines.append(f"WARN  {w}")
    for e in result["errors"]:
        lines.append(f"ERROR {e}")
    lines.append(f"VERIFY {'OK' if result['ok'] else 'FAILED'}")
    if result["ok"]:
        lines.append("  " + result["note"])
    return "\n".join(lines)


def verify_benchmark_suite(
    benchmark_dir: str | Path,
    *,
    expected_cfg: ExperimentConfig | None = None,
    expected_agent_mode: str | None = None,
    expected_deep_re: bool | None = None,
    expected_backend: Any | None = None,
    backend_factory: Callable[[ExperimentConfig], Any] | None = None,
    agent_budget_policy: Any | None = None,
    analysis_tool_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify every condition directory inside a 5-condition benchmark output root."""
    root = Path(benchmark_dir)
    if not root.is_dir():
        return {
            "ok": False,
            "benchmark_root": str(root),
            "errors": [f"benchmark directory does not exist: {root}"],
            "all_conditions_verify_ok": False,
            "budgets_and_splits_matched": False,
            "zero_cross_agent_when_disabled": False,
            "no_terminate_in_pool": False,
            "no_planner_llm_calls": False,
            "config_fingerprint_ok": False,
            "config_fingerprints": {},
            "conditions": {},
        }

    expected_conds: tuple[tuple[str, str, bool], ...] = (
        ("arm_a", "A", True),
        ("arm_b", "B", True),
        ("arm_c", "C", True),
        ("arm_d_without_ctap", "D", False),
        ("arm_d_with_ctap", "D", True),
    )
    errors: list[str] = []
    cond_results: dict[str, dict[str, Any]] = {}
    ref_budgets: dict[str, Any] | None = None
    ref_splits: dict[str, str] | None = None
    budgets_and_splits_matched = True
    zero_cross_when_disabled = True
    no_terminate_in_pool = True
    no_planner_llm_calls = True

    config_fingerprint_ok = True
    config_fingerprints: dict[str, str] = {}

    def add_fp_error(message: str) -> None:
        nonlocal config_fingerprint_ok
        config_fingerprint_ok = False
        errors.append(message)

    root_fingerprint: str | None = None
    root_components: dict[str, Any] | None = None
    manifest_path = root / "benchmark_manifest.json"
    if not manifest_path.is_file():
        add_fp_error(f"MISSING CONFIG FINGERPRINT METADATA: {manifest_path}")
    else:
        manifest = _load(manifest_path)
        if not isinstance(manifest, dict):
            add_fp_error(f"INVALID benchmark_manifest.json: {manifest_path}")
        else:
            fp_value = manifest.get("config_fingerprint")
            components_value = manifest.get("config_components")
            if not isinstance(fp_value, str) or not fp_value:
                add_fp_error("MISSING config_fingerprint in benchmark_manifest.json")
            else:
                root_fingerprint = fp_value
                config_fingerprints["benchmark_manifest.json"] = fp_value
            if not isinstance(components_value, dict) or not components_value:
                add_fp_error("MISSING config_components in benchmark_manifest.json")
            else:
                root_components = components_value

    report_path = root / "benchmark_report.json"
    if report_path.is_file():
        report = _load(report_path)
        if not isinstance(report, dict):
            add_fp_error(f"INVALID benchmark_report.json: {report_path}")
        else:
            report_fp = report.get("config_fingerprint")
            controlled = report.get("controlled_constants") or {}
            if report_fp is None and isinstance(controlled, dict):
                report_fp = controlled.get("config_fingerprint")
            if not isinstance(report_fp, str) or not report_fp:
                add_fp_error("MISSING config_fingerprint in benchmark_report.json")
            else:
                config_fingerprints["benchmark_report.json"] = report_fp
                if root_fingerprint is not None and report_fp != root_fingerprint:
                    add_fp_error("CONFIG FINGERPRINT MISMATCH in benchmark_report.json")
            report_components = report.get("config_components")
            if report_components is None and isinstance(controlled, dict):
                report_components = controlled.get("config_components")
            if not isinstance(report_components, dict) or not report_components:
                add_fp_error("MISSING config_components in benchmark_report.json")
            elif root_components is not None and report_components != root_components:
                add_fp_error("CONFIG COMPONENTS MISMATCH in benchmark_report.json")

    # Independent recomputation: stored metadata agreeing with itself is not
    # proof. When an expected config is supplied, rebuild the canonical
    # components from that config plus actual split bytes in every condition.
    independent_fingerprint: str | None = None
    independent_components: dict[str, Any] | None = None
    if expected_cfg is None:
        add_fp_error("MISSING expected_cfg for independent benchmark fingerprint verification")
    else:
        backend_obj = expected_backend
        if backend_obj is None and backend_factory is not None:
            try:
                backend_obj = backend_factory(expected_cfg)
            except Exception as exc:  # noqa: BLE001 - verification must report, not crash
                add_fp_error(f"INDEPENDENT FINGERPRINT BACKEND RESOLUTION FAILED: {type(exc).__name__}: {exc}")
        if backend_obj is None:
            try:
                from .runner import make_backend

                backend_obj = make_backend(expected_cfg)
            except Exception as exc:  # noqa: BLE001 - verification must report, not crash
                add_fp_error(f"INDEPENDENT FINGERPRINT BACKEND RESOLUTION FAILED: {type(exc).__name__}: {exc}")

        recomputed_splits: dict[str, dict[str, str]] | None = None
        splits_ok = True
        for _cond_name, _arm_code, _ctap in expected_conds:
            cond_hashes: dict[str, dict[str, str]] = {}
            for _tid in expected_cfg.targets:
                cond_hashes[_tid] = {}
                for _split_name in ("initial", "refinement", "heldout"):
                    _sp = root / _cond_name / "splits" / f"{_tid}.{_split_name}.hex"
                    if not _sp.is_file():
                        add_fp_error(f"MISSING SPLIT FILE for independent fingerprint in {_cond_name}: {_sp.name}")
                        splits_ok = False
                        continue
                    cond_hashes[_tid][_split_name] = hashlib.sha256(_sp.read_bytes()).hexdigest()
            if splits_ok:
                if recomputed_splits is None:
                    recomputed_splits = cond_hashes
                elif cond_hashes != recomputed_splits:
                    add_fp_error(f"SPLIT HASH MISMATCH across conditions (independent recomputation) in {_cond_name}")
                    splits_ok = False

        if splits_ok and recomputed_splits is not None and backend_obj is not None:
            try:
                from .benchmark import compute_benchmark_config_fingerprint

                _mode = expected_agent_mode
                _deep = expected_deep_re
                if _mode is None or _deep is None:
                    _report_for_mode = _load(report_path) if report_path.is_file() else None
                    _controlled = (
                        _report_for_mode.get("controlled_constants")
                        if isinstance(_report_for_mode, dict)
                        else None
                    )
                    if not isinstance(_controlled, dict):
                        _controlled = {}
                    if _mode is None:
                        _mode = str(_controlled.get("agent_mode") or "deterministic")
                    if _deep is None:
                        _deep = bool(_controlled.get("deep_re", False))
                independent_fingerprint, independent_components = (
                    compute_benchmark_config_fingerprint(
                        expected_cfg,
                        backend=backend_obj,
                        agent_mode=_mode,
                        deep_re=bool(_deep),
                        split_hashes=recomputed_splits,
                        agent_budget_policy=agent_budget_policy,
                        analysis_tool_settings=analysis_tool_settings,
                    )
                )
                config_fingerprints["independent_recomputation"] = independent_fingerprint
            except Exception as exc:  # noqa: BLE001 - verification must report, not crash
                add_fp_error(f"INDEPENDENT FINGERPRINT RECOMPUTATION FAILED: {type(exc).__name__}: {exc}")
        if independent_fingerprint is not None:
            if root_fingerprint is not None and independent_fingerprint != root_fingerprint:
                add_fp_error("CONFIG FINGERPRINT MISMATCH (independent recomputation vs benchmark_manifest.json)")
            if root_components is not None and independent_components != root_components:
                _differing = sorted(
                    str(key)
                    for key in set(root_components) | set(independent_components or {})
                    if root_components.get(key) != (independent_components or {}).get(key)
                )
                add_fp_error(
                    "CONFIG COMPONENTS MISMATCH (independent recomputation vs benchmark_manifest.json): "
                    + ",".join(_differing)
                )

    for cond_name, arm_code, ctap_expected in expected_conds:
        cond_dir = root / cond_name
        if not cond_dir.is_dir():
            errors.append(f"MISSING CONDITION DIR: {cond_dir}")
            budgets_and_splits_matched = False
            continue
        exp_cfg_raw = _load(cond_dir / "experiment_config.json")
        if not isinstance(exp_cfg_raw, dict):
            errors.append(f"MISSING/INVALID experiment_config.json in {cond_dir}")
            budgets_and_splits_matched = False
            add_fp_error(f"MISSING/INVALID config fingerprint metadata in {cond_dir}")
            continue

        exp_fp = exp_cfg_raw.get("config_fingerprint")
        exp_components = exp_cfg_raw.get("config_components")
        if not isinstance(exp_fp, str) or not exp_fp:
            add_fp_error(f"MISSING config_fingerprint in {cond_name}/experiment_config.json")
        else:
            config_fingerprints[f"{cond_name}/experiment_config.json"] = exp_fp
            if root_fingerprint is not None and exp_fp != root_fingerprint:
                add_fp_error(f"CONFIG FINGERPRINT MISMATCH in {cond_name}/experiment_config.json")
        if not isinstance(exp_components, dict) or not exp_components:
            add_fp_error(f"MISSING config_components in {cond_name}/experiment_config.json")
        elif root_components is not None and exp_components != root_components:
            add_fp_error(f"CONFIG COMPONENTS MISMATCH in {cond_name}/experiment_config.json")

        # Reconstruct ExperimentConfig from saved experiment_config.json (or expected_cfg)
        if expected_cfg is not None:
            import copy

            cfg_cond = copy.deepcopy(expected_cfg)
            cfg_cond.experiment_id = cond_name
            cfg_cond.arms = [arm_code]
        else:
            from .config import BackendConfig, Budgets, ProcessLimits

            raw_b = exp_cfg_raw.get("backend") or {}
            cfg_cond = ExperimentConfig(
                experiment_id=str(exp_cfg_raw.get("experiment_id") or cond_name),
                targets=list(exp_cfg_raw.get("targets") or []),
                n_initial=int(exp_cfg_raw.get("n_initial") or 20),
                n_refinement=int(exp_cfg_raw.get("n_refinement") or 100),
                n_heldout=int(exp_cfg_raw.get("n_heldout") or 200),
                repetitions=int(exp_cfg_raw.get("repetitions") or 1),
                arms=[arm_code],
                generator_seed=int(exp_cfg_raw.get("generator_seed") or 20261015),
                model_seed=int(exp_cfg_raw.get("model_seed") or 777),
                budgets=Budgets(**(exp_cfg_raw.get("budgets") or {})),
                process=ProcessLimits(**(exp_cfg_raw.get("process") or {})),
                backend=BackendConfig(
                    **{
                        k: v
                        for k, v in raw_b.items()
                        if k
                        in {
                            "kind",
                            "base_url",
                            "model",
                            "temperature",
                            "seed",
                            "max_tokens",
                            "timeout_s",
                            "max_http_attempts",
                            "extra_body",
                        }
                    }
                ),
            )

        vres = verify_artifacts(cfg_cond, cond_dir)
        cond_results[cond_name] = {
            "ok": bool(vres["ok"]),
            "errors": list(vres["errors"]),
            "n_expected": vres["n_expected"],
            "n_evaluated": vres["n_evaluated"],
        }
        if not vres["ok"]:
            for err in vres["errors"]:
                errors.append(f"[{cond_name}] {err}")

        # Verify identical budgets & split manifests across all 5 conditions
        cond_budget_sig = {
            "budgets": exp_cfg_raw.get("budgets"),
            "targets": exp_cfg_raw.get("targets"),
            "repetitions": exp_cfg_raw.get("repetitions"),
            "n_initial": exp_cfg_raw.get("n_initial"),
            "n_refinement": exp_cfg_raw.get("n_refinement"),
            "n_heldout": exp_cfg_raw.get("n_heldout"),
            "generator_seed": exp_cfg_raw.get("generator_seed"),
            "model_seed": exp_cfg_raw.get("model_seed"),
        }
        if ref_budgets is None:
            ref_budgets = cond_budget_sig
        elif cond_budget_sig != ref_budgets:
            budgets_and_splits_matched = False
            errors.append(f"BUDGET/CONFIG MISMATCH in {cond_name}")

        split_hashes: dict[str, str] = {}
        splits_dir = cond_dir / "splits"
        for tid in cfg_cond.targets:
            for split_name in ("initial", "refinement", "heldout"):
                sp = splits_dir / f"{tid}.{split_name}.hex"
                if not sp.is_file():
                    budgets_and_splits_matched = False
                    errors.append(f"MISSING SPLIT FILE in {cond_name}: {sp.name}")
                else:
                    split_hashes[f"{tid}.{split_name}"] = hashlib.sha256(
                        sp.read_bytes()
                    ).hexdigest()
        if ref_splits is None:
            ref_splits = split_hashes
        elif split_hashes != ref_splits:
            budgets_and_splits_matched = False
            errors.append(f"SPLIT HASH MISMATCH across conditions in {cond_name}")

        # Every completed cell must carry matching CTAP-safe resume fingerprint metadata.
        targets_for_cells = list(cfg_cond.targets or exp_cfg_raw.get("targets") or [])
        for tid in targets_for_cells:
            for rep in range(int(cfg_cond.repetitions)):
                run_id = f"{tid}_arm{arm_code}_rep{rep}"
                cell_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
                meta_path = cell_dir / "cell_meta.json"
                if not meta_path.is_file():
                    add_fp_error(f"MISSING cell_meta.json for {cond_name}/{run_id}")
                    continue
                cell_meta = _load(meta_path)
                if not isinstance(cell_meta, dict):
                    add_fp_error(f"INVALID cell_meta.json for {cond_name}/{run_id}")
                    continue
                cell_fp = cell_meta.get("config_fingerprint")
                if not isinstance(cell_fp, str) or not cell_fp:
                    add_fp_error(f"MISSING config_fingerprint in {cond_name}/{run_id}/cell_meta.json")
                    continue
                config_fingerprints[f"{cond_name}/{run_id}/cell_meta.json"] = cell_fp
                if root_fingerprint is not None and cell_fp != root_fingerprint:
                    add_fp_error(f"CONFIG FINGERPRINT MISMATCH in {cond_name}/{run_id}/cell_meta.json")
                cell_components = cell_meta.get("config_components")
                if not isinstance(cell_components, dict) or not cell_components:
                    add_fp_error(f"MISSING config_components in {cond_name}/{run_id}/cell_meta.json")
                elif root_components is not None and cell_components != root_components:
                    add_fp_error(f"CONFIG COMPONENTS MISMATCH in {cond_name}/{run_id}/cell_meta.json")
                if cell_meta.get("condition") not in (None, cond_name):
                    add_fp_error(f"CONDITION MISMATCH in {cond_name}/{run_id}/cell_meta.json")
                if cell_meta.get("target") not in (None, tid):
                    add_fp_error(f"TARGET MISMATCH in {cond_name}/{run_id}/cell_meta.json")
                if cell_meta.get("rep") not in (None, rep):
                    add_fp_error(f"REP MISMATCH in {cond_name}/{run_id}/cell_meta.json")
                if cell_meta.get("run_id") not in (None, run_id):
                    add_fp_error(f"RUN_ID MISMATCH in {cond_name}/{run_id}/cell_meta.json")

        # Arm D ledger checks (ctap_enabled=False isolation, 0 TERMINATE, 0 planner LLM calls)
        if arm_code == "D":
            ledger_path = cond_dir / "ledger.sqlite"
            if not ledger_path.is_file():
                errors.append(f"MISSING ledger.sqlite in {cond_name}")
                no_terminate_in_pool = False
                no_planner_llm_calls = False
            else:
                conn = sqlite3.connect(str(ledger_path))
                try:
                    p_calls = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM model_calls WHERE role='planner'"
                        ).fetchone()[0]
                    )
                    if p_calls > 0:
                        no_planner_llm_calls = False
                        errors.append(
                            f"{REPRO_ERROR}: {cond_name} recorded {p_calls} planner LLM call(s)"
                        )
                    term_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM action_instances WHERE action_type='TERMINATE'"
                        ).fetchone()[0]
                    )
                    if term_cnt > 0:
                        no_terminate_in_pool = False
                        errors.append(
                            f"{REPRO_ERROR}: {cond_name} published {term_cnt} TERMINATE instance(s)"
                        )
                    if not ctap_expected:
                        cross_p = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM agent_action_proposals "
                                "WHERE source='cross_agent' OR creator_agent_id != agent_id"
                            ).fetchone()[0]
                        )
                        cross_r = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM action_reuse "
                                "WHERE creator_agent_id != adopter_agent_id"
                            ).fetchone()[0]
                        )
                        if cross_p > 0 or cross_r > 0:
                            zero_cross_when_disabled = False
                            errors.append(
                                f"{REPRO_ERROR}: {cond_name} recorded cross-agent activity "
                                f"(proposals={cross_p}, reuses={cross_r}) with ctap_enabled=False"
                            )
                finally:
                    conn.close()

    all_conds_ok = (
        len(cond_results) == len(expected_conds)
        and all(v["ok"] for v in cond_results.values())
    )
    ok = bool(
        not errors
        and all_conds_ok
        and budgets_and_splits_matched
        and zero_cross_when_disabled
        and no_terminate_in_pool
        and no_planner_llm_calls
        and config_fingerprint_ok
    )
    return {
        "ok": ok,
        "benchmark_root": str(root),
        "errors": errors,
        "all_conditions_verify_ok": all_conds_ok,
        "budgets_and_splits_matched": budgets_and_splits_matched,
        "zero_cross_agent_when_disabled": zero_cross_when_disabled,
        "no_terminate_in_pool": no_terminate_in_pool,
        "no_planner_llm_calls": no_planner_llm_calls,
        "config_fingerprint_ok": config_fingerprint_ok,
        "config_fingerprints": config_fingerprints,
        "conditions": cond_results,
    }
