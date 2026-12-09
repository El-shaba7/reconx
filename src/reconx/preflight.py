"""Read-only preflight for a planned experimental run.

Answers "is this launch safe and complete?" without any model call, network
request, or filesystem write:

  * intended configuration + run matrix (targets x arms x reps);
  * backend configuration presence, secrets shown only as set/unset;
  * the configured output-token limit (the launch-time truncation lever) with
    an explicit statement of the evidence still needed to justify a value;
  * expected run count and split sizes (on disk when a runs root is given);
  * the exact eval/report/verify commands and artifact expectations;
  * output-directory uniqueness, so a previous run can never be overwritten.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .config import ExperimentConfig
from .provenance import collect as collect_provenance
from .verify import PREREG_PATH, expected_cells, frozen_token_budget

# Truncation was observed on every failing run of
# runs/pilot-real-20261016-020531/pilot-v1 at max_tokens=16384, while the
# same prompts completed at other times with 1275-6000 completion tokens.
# The headroom needed therefore cannot be derived from local artifacts alone.
TRUNCATION_EVIDENCE_NEEDED = (
    "To choose a defensible max_tokens locally we would need the per-prompt "
    "completion-token distribution of the intended model on the real prompts, "
    "including the p99.9 tail for Analyst calls (spec + claims JSON). The "
    "preserved pilot only shows censored values (failures pinned at the cap), "
    "so it cannot bound the tail; that requires model calls and is therefore "
    "NOT determined here."
)


def preflight(cfg: ExperimentConfig, runs_root: Path | None = None,
              *, bin_dir: Path | None = None) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    info: dict[str, Any] = {}

    cells = expected_cells(cfg)
    info["experiment_id"] = cfg.experiment_id
    info["targets"] = list(cfg.targets)
    info["arms"] = list(cfg.arms)
    info["repetitions"] = cfg.repetitions
    info["expected_runs"] = len(cells)
    info["splits"] = {"initial": cfg.n_initial, "refinement": cfg.n_refinement,
                      "heldout": cfg.n_heldout}

    # --- backend: presence only, never secret material ---------------------
    backend = cfg.backend.describe()
    info["backend"] = {
        "kind": backend["kind"],
        "base_url": backend["base_url"] or "(unset)",
        "model": backend["model"] or "(unset)",
        "api_key": backend["api_key"],          # "set" / "unset" only
        "temperature": backend["temperature"],
        "seed": backend["seed"],
        "max_tokens": backend["max_tokens"],
        "timeout_s": backend["timeout_s"],
        "max_http_attempts": backend["max_http_attempts"],
        "extra_headers": backend["extra_headers"],
        "extra_body": backend["extra_body"],
    }
    if backend["kind"] == "mock":
        warnings.append("backend kind is 'mock': the run would be "
                        "NON-EXPERIMENTAL and inadmissible as evidence")
    elif not cfg.backend.configured:
        errors.append("no model endpoint configured (base_url/model missing); "
                      "`reconx run` would refuse to start")
    if not cfg.backend.api_key:
        warnings.append("backend.api_key is unset (may be required by the "
                        "endpoint)")

    # --- output directory uniqueness ---------------------------------------
    if runs_root is not None:
        exp_root = Path(runs_root) / cfg.experiment_id
        info["runs_root"] = str(exp_root)
        if exp_root.exists():
            existing = sorted(p.name for p in exp_root.iterdir())
            if existing:
                detail = (f"OUTPUT DIR NOT EMPTY: {exp_root} already contains "
                          f"{len(existing)} entries "
                          f"({', '.join(existing[:6])}); runs are never "
                          "overwritten - choose a fresh --runs-root or "
                          "experiment_id")
                errors.append(detail)
            else:
                warnings.append(f"output dir exists but is empty: {exp_root}")
        splits_dir = exp_root / "splits"
        if splits_dir.is_dir():
            manifests = sorted(p.name for p in splits_dir.glob("*.manifest.json"))
            info["splits_on_disk"] = len(manifests)
            if len(manifests) != len(cfg.targets):
                warnings.append(
                    f"splits on disk cover {len(manifests)} target(s), "
                    f"configured {len(cfg.targets)}")
        else:
            info["splits_on_disk"] = 0
            warnings.append("no frozen splits on disk yet; `reconx splits` or "
                            "`reconx run` will generate them")
    else:
        runs_root = Path("runs") / cfg.experiment_id
        info["runs_root"] = f"{runs_root} (default; not inspected)"

    info["truncation_policy"] = {
        "max_tokens": cfg.backend.max_tokens,
        "handling": "finish_reason='length' fails the call closed; partial "
                    "source/spec never reaches later stages",
        "retries": "none (not permitted by the pre-registered protocol)",
        "evidence_needed_to_raise_limit": TRUNCATION_EVIDENCE_NEEDED,
    }

    # --- token-budget consistency (preregistration == execution) ---------
    override = os.environ.get("RECON_MAX_TOKENS", "").strip()
    override_value = int(override) if override.isdigit() else None
    committed = cfg.backend.committed_max_tokens
    effective = cfg.backend.max_tokens
    consistent = committed is None or committed == effective
    info["token_budget"] = {
        "committed_config_value": committed,
        "effective_value": effective,
        "committed_source": "config/<name>.json backend.max_tokens",
        "env_override_present": override_value is not None,
        "env_override_value": override_value,
        "consistent_with_config": consistent,
        "decision_status": ("HUMAN_DECISION_REQUIRED: the output-token budget "
                            "must be fixed by a human before launch and must "
                            "not be chosen from a previous run's results"),
    }
    if not consistent:
        errors.append(
            f"TOKEN BUDGET MISMATCH: the committed backend.max_tokens="
            f"{committed} would be executed as {effective} "
            f"(RECON_MAX_TOKENS={override_value}); the preregistration and the "
            "executed configuration must use exactly one value. Fix "
            "config/<name>.json or drop the override (status: "
            "BLOCKED_ON_HUMAN_TOKEN_BUDGET_DECISION)")

    # --- committed config vs the FROZEN preregistered value ----------------
    # independent of any runtime override: a configuration whose committed cap
    # does not match docs/PREREGISTERED_PROTOCOL.json must not launch (this
    # also stops a diagnostic-only config being used for the primary run)
    frozen, frozen_err = frozen_token_budget()
    if frozen_err:
        errors.append(frozen_err)
    elif committed is None:
        warnings.append(
            "no committed config-file max_tokens captured (the configuration "
            "was not loaded via load_config); the token budget cannot be "
            "checked against the preregistration")
    elif committed != frozen:
        errors.append(
            f"TOKEN BUDGET MISMATCH: the committed configuration records "
            f"backend.max_tokens={committed} but {frozen} is frozen in "
            f"{PREREG_PATH}; this configuration must not be used to launch the "
            "preregistered experiment (status: "
            "BLOCKED_ON_CONFIGURATION_SYNCHRONIZATION)")
    info["token_budget"]["preregistered_value"] = frozen
    info["token_budget"]["matches_preregistration"] = (
        committed == frozen if frozen is not None else None)

    # --- provenance (what the confirmatory run would be bound to) ---------
    prov = collect_provenance(bin_dir=bin_dir)
    sf = prov.get("source_fingerprint") or {}
    git = prov.get("git") or {}
    compiler = prov.get("compiler") or {}
    targets_prov = prov.get("targets") or {}
    recorded_targets = targets_prov.get("targets") or {}
    info["provenance"] = {
        "prompt_version": prov.get("prompt_version"),
        "source_fingerprint": sf.get("fingerprint"),
        "fingerprint_algorithm": sf.get("algorithm"),
        "n_source_files": sf.get("n_files"),
        "git_available": bool(git.get("available")),
        "git_commit": git.get("commit"),
        "git_dirty": git.get("dirty"),
        "git_error": git.get("error"),
        "compiler_available": bool(compiler.get("available")),
        "compiler_version": compiler.get("version"),
        "python": (prov.get("runtime") or {}).get("python"),
        "preregistration_sha256": (prov.get("preregistration") or {}).get("sha256"),
    }
    info["target_binaries"] = {
        "available": bool(targets_prov.get("available")),
        "bin_dir": targets_prov.get("bin_dir"),
        "missing": list(targets_prov.get("missing") or []),
        "targets": {
            tid: dict(recorded_targets[tid])
            for tid in cfg.targets
            if tid in recorded_targets and isinstance(recorded_targets[tid], dict)
        },
    }
    for tid in cfg.targets:
        tmeta = recorded_targets.get(tid)
        if isinstance(tmeta, dict) and (
            tmeta.get("error") or tmeta.get("format") == "unknown"
        ):
            errors.append(
                f"TARGET BINARY METADATA INVALID ({tid}): "
                f"{tmeta.get('error') or 'unrecognized binary format'}"
            )
    if not info["provenance"]["source_fingerprint"]:
        errors.append(
            "PROVENANCE: the deterministic source fingerprint could not be "
            "computed; the run would not be reproducible")
    if not git.get("available"):
        warnings.append(
            "no Git revision available (uncommitted or non-git tree): the "
            "deterministic source fingerprint is the binding recorded in "
            "experiment_config.json - a revision is never fabricated")
    elif git.get("dirty"):
        warnings.append(
            f"working tree is dirty (commit {git.get('commit')}); the recorded "
            "source fingerprint, not the commit, is the authoritative binding")
    if not compiler.get("available"):
        warnings.append(
            "no local C compiler identity recorded; target binaries cannot be "
            "built or hashed for provenance")

    info["required_stages"] = [
        f"python -m reconx run       --config <config> --runs-root {runs_root}",
        f"python -m reconx eval      --config <config> --runs-root {runs_root}",
        f"python -m reconx report    --config <config> --runs-root {runs_root}",
        f"python -m reconx verify    --config <config> --runs-root {runs_root}",
    ]
    info["artifact_expectations"] = {
        "per_run": [f"{tid}/arm{arm}_rep{rep}/run_result.json" for tid, arm, rep in
                    cells[:1]] + ["... (one per expected cell)"],
        "per_run_required_after_eval": ["eval.json"],
        "experiment_level": ["experiment_config.json", "eval_summary.json",
                             "report.md", "report.json", "ledger.sqlite"],
        "heldout_rule": "eval.json is the only artifact computed from the "
                        "held-out split; prompts/ledger must never contain "
                        "held-out inputs",
    }

    return {"ok": not errors, "errors": errors, "warnings": warnings, "info": info}


def render_preflight(result: dict[str, Any]) -> str:
    i = result["info"]
    lines = [
        "=== RECONX PREFLIGHT (read-only; no model calls, no writes) ===",
        f"experiment_id      : {i['experiment_id']}",
        f"targets            : {', '.join(i['targets'])}",
        f"arms               : {', '.join(i['arms'])}",
        f"repetitions        : {i['repetitions']}",
        f"expected runs      : {i['expected_runs']}",
        f"splits             : {i['splits']}",
        f"runs root          : {i['runs_root']}",
        "backend            : "
        + ", ".join(f"{k}={v}" for k, v in i["backend"].items()),
        (f"max_tokens         : {i['truncation_policy']['max_tokens']} "
         "(launch-time override: RECON_MAX_TOKENS)"),
        (f"token budget       : committed={i['token_budget']['committed_config_value']} "
         f"effective={i['token_budget']['effective_value']} "
         f"consistent={i['token_budget']['consistent_with_config']}"),
        f"splits on disk     : {i.get('splits_on_disk', 'n/a')}",
        "provenance         : "
        + ", ".join(f"{k}={v}" for k, v in i["provenance"].items()),
        "target binaries    :",
    ]
    tb_info = (i.get("target_binaries") or {}).get("targets") or {}
    if tb_info:
        for tid, tmeta in tb_info.items():
            sha_short = (tmeta.get("sha256") or "?")[:12]
            lines.append(
                f"  {tid}: format={tmeta.get('format')} arch={tmeta.get('arch')} "
                f"size={tmeta.get('size_bytes')}B stripped={tmeta.get('stripped')} "
                f"sha256={sha_short}..."
            )
    else:
        lines.append("  (none built on disk yet)")
    lines.append("required stages    :")
    lines += [f"  {s}" for s in i["required_stages"]]
    lines.append("artifact expectations:")
    for k, v in i["artifact_expectations"].items():
        lines.append(f"  {k}: {v}")
    lines.append("truncation evidence needed:")
    lines.append(f"  {i['truncation_policy']['evidence_needed_to_raise_limit']}")
    for w in result["warnings"]:
        lines.append(f"WARN  {w}")
    for e in result["errors"]:
        lines.append(f"ERROR {e}")
    lines.append(f"PREFLIGHT {'OK' if result['ok'] else 'BLOCKED'}")
    return "\n".join(lines)
