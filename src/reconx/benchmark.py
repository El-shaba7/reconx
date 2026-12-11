"""Resumable 5-condition empirical benchmark harness (Phase 6).

Evaluates all targets across five matched experimental conditions under
identical seeds, byte-disjoint splits, process limits, and budgets:

1. ``arm_a`` — Single-agent one-shot baseline (Arm A)
2. ``arm_b`` — Fixed iterative counterexample loop (Arm B)
3. ``arm_c`` — Ledger-mediated Analyst -> Spec -> Implementer (Arm C)
4. ``arm_d_without_ctap`` — Exploratory multi-agent Arm D with ``ctap_enabled=False``
5. ``arm_d_with_ctap`` — Exploratory multi-agent Arm D with ``ctap_enabled=True``

Supports ``--resume`` (skipping already-completed and ``verify_artifacts``-valid
cells so interrupted live-API runs never waste quota) and ``--deep-re``
(Round-0 SHA-256-cached deep RE pre-analysis).  Reports strictly separate
**Engineering Correctness** from **Empirical Observations** and label ``mock``
runs as ``NON-EXPERIMENTAL`` vs real LLM runs as ``EXPERIMENTAL``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import statistics
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .agent_runtime import (
    AGENT_MODE_DETERMINISTIC,
    AGENT_MODE_LLM,
    AgentBudgetPolicy,
    normalize_agent_mode,
)
from .arms import RESULT_BROKEN, RESULT_OK, RunContext, run_arm
from .backend import BackendBase
from .config import ExperimentConfig
from .deep_re_cache import deep_re_environment_identity
from .evaluate import (
    evaluate_run,
    load_heldout_oracle_cache,
    save_heldout_oracle_cache,
)
from .generator import load_splits
from .ledger import Ledger
from .provenance import collect as collect_provenance
from .report import build_report
from .runner import (
    RUNS_ROOT,
    generate_splits,
    make_backend,
    verify_splits,
)
from .targets import DEFAULT_BIN_DIR, build_targets, load_oracle
from .verify import verify_artifacts, verify_benchmark_suite

BENCHMARK_SCHEMA_VERSION = "recon-benchmark-v1"
BENCHMARK_CONFIG_SCHEMA_VERSION = "recon-benchmark-config-v1"
BENCHMARK_MANIFEST_SCHEMA_VERSION = "recon-benchmark-manifest-v1"
BENCHMARK_CELL_META_SCHEMA_VERSION = "recon-benchmark-cell-meta-v1"

BENCHMARK_CONDITIONS: tuple[tuple[str, str, bool], ...] = (
    ("arm_a", "A", True),
    ("arm_b", "B", True),
    ("arm_c", "C", True),
    ("arm_d_without_ctap", "D", False),
    ("arm_d_with_ctap", "D", True),
)


class BenchmarkResumeMismatchError(ValueError):
    """Raised when --resume would combine artifacts from different configs."""


def _clone_condition_config(
    base: ExperimentConfig, cond_name: str, arm_code: str
) -> ExperimentConfig:
    cloned = copy.deepcopy(base)
    cloned.experiment_id = cond_name
    cloned.arms = [arm_code]
    return cloned


def _short_repr(value: Any, limit: int = 240) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def compute_split_hashes(splits_dir: str | Path, targets: list[str] | tuple[str, ...]) -> dict[str, dict[str, str]]:
    """Hash actual split input bytes for every target and split."""
    root = Path(splits_dir)
    out: dict[str, dict[str, str]] = {}
    for tid in targets:
        out[tid] = {}
        for split_name in ("initial", "refinement", "heldout"):
            path = root / f"{tid}.{split_name}.hex"
            if not path.is_file():
                raise BenchmarkResumeMismatchError(f"missing split file for fingerprint: {path}")
            out[tid][split_name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


_REDACTED = "[REDACTED]"
_SECRET_KEY_EXACT = {
    "apikey",
    "authorization",
    "proxyauthorization",
    "xapikey",
    "xgoogapikey",
    "cookie",
    "setcookie",
    "password",
    "passwd",
    "secret",
    "clientsecret",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "authtoken",
    "sessiontoken",
    "token",
    "credential",
    "credentials",
    "privatekey",
    "sessionid",
    "session",
}
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>\]\)]+", re.IGNORECASE)
_BEARER_BASIC_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"([A-Za-z0-9_\-]*(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|client[_-]?secret|password|passwd|secret|credential|session[_-]?id)[A-Za-z0-9_\-]*\s*[:=]\s*)([^\s,;&\]\}]+)",
    re.IGNORECASE,
)


def _normalized_secret_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _is_secret_key(key: Any) -> bool:
    normalized = _normalized_secret_key(key)
    return bool(
        normalized in _SECRET_KEY_EXACT
        or normalized.endswith(("token", "apikey"))
        or "password" in normalized
        or "passwd" in normalized
        or "secret" in normalized
        or "credential" in normalized
    )


def _sanitize_url_text(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if not parts.netloc:
        return value
    hostport = parts.hostname or ""
    if ":" in hostport and not hostport.startswith("["):
        hostport = f"[{hostport}]"
    if parts.port is not None:
        hostport = f"{hostport}:{parts.port}"
    netloc = f"{_REDACTED}:{_REDACTED}@{hostport}" if (parts.username or parts.password) else parts.netloc
    query = urlencode(
        [
            (k, _REDACTED if _is_secret_key(k) else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ],
        doseq=True,
    )
    fragment = parts.fragment
    if fragment:
        frag_pairs = parse_qsl(fragment, keep_blank_values=True)
        if frag_pairs:
            fragment = urlencode(
                [(k, _REDACTED if _is_secret_key(k) else v) for k, v in frag_pairs],
                doseq=True,
            )
        elif _is_secret_key(fragment):
            fragment = _REDACTED
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def _sanitize_secret_string(value: str) -> str:
    cleaned = _URL_IN_TEXT_RE.sub(lambda m: _sanitize_url_text(m.group(0)), value)
    cleaned = _BEARER_BASIC_RE.sub(rf"\1 {_REDACTED}", cleaned)
    cleaned = _SECRET_KV_RE.sub(rf"\1{_REDACTED}", cleaned)
    return cleaned


def _sanitize_metadata_value(value: Any, key: Any = None) -> Any:
    if key is not None and _is_secret_key(key):
        return _REDACTED
    if isinstance(value, Mapping):
        return {
            str(k): _sanitize_metadata_value(v, k)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_metadata_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_sanitize_metadata_value(item) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, default=str))
    if isinstance(value, str):
        return _sanitize_secret_string(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return _sanitize_secret_string(str(value))


def _sanitize_backend_describe(data: Mapping[str, Any] | None) -> dict[str, Any]:
    sanitized = _sanitize_metadata_value(dict(data or {}))
    out = sanitized if isinstance(sanitized, dict) else {}
    for key in ("api_key", "key_source", "warning"):
        out.pop(key, None)
    if "pi_bin" in out:
        value = out.get("pi_bin")
        out["pi_bin"] = "found" if value not in (None, "", "not found") else "not_found"
    return out


def _resolved_backend_parts(
    cfg: ExperimentConfig, backend: Any | None
) -> tuple[dict[str, Any], str]:
    chosen = backend
    if callable(chosen) and not hasattr(chosen, "describe"):
        chosen = chosen(cfg)
    if chosen is not None and hasattr(chosen, "describe"):
        resolved = _sanitize_backend_describe(chosen.describe())
    else:
        resolved = _sanitize_backend_describe(cfg.backend.describe())
    config_part = _sanitize_backend_describe(cfg.backend.describe())
    model = str(
        resolved.get("model")
        or getattr(chosen, "model_id", "")
        or getattr(chosen, "model", "")
        or cfg.backend.model
        or ""
    )
    return {"resolved": resolved, "config": config_part}, model


def _default_analysis_tool_settings(cfg: ExperimentConfig, deep_re: bool) -> dict[str, Any]:
    if not deep_re:
        return deep_re_environment_identity(deep_re=False, limits=cfg.process)
    try:
        from .tool_agents import (
            DEEP_RE_GHIDRA_TIMEOUT_S,
            DEEP_RE_TIMEOUT_S,
            DISASM_OUT_CAP,
            EXTERNAL_MEM_MB,
            GHIDRA_DECOMPILE_MAX_FUNCTIONS,
            GHIDRA_DECOMPILE_MAX_OUTPUT_BYTES,
            GHIDRA_DECOMPILE_PER_FUNCTION_TIMEOUT_S,
            _resolve_re_tool_paths,
        )

        paths = _resolve_re_tool_paths()
        rizin_exe = paths.get("rizin", (None, "missing"))[0]
        ghidra_exe = paths.get("ghidra", (None, "missing"))[0]
        selected: list[str] = []
        if rizin_exe:
            selected.append("rizin")
        if ghidra_exe:
            selected.append("ghidra")
        script_path = Path(__file__).with_name("ghidra_scripts") / "ExportDecompiledFunctions.java"
        post_script_sha = (
            hashlib.sha256(script_path.read_bytes()).hexdigest()
            if script_path.is_file()
            else "unavailable"
        )
        out_cap = min(DISASM_OUT_CAP, cfg.process.out_cap_bytes)
        gh_max_output_bytes = min(GHIDRA_DECOMPILE_MAX_OUTPUT_BYTES, out_cap)
        mem_mb = min(EXTERNAL_MEM_MB, cfg.process.mem_mb)
        effective_mem_mb = mem_mb
        process_timeout_s = float(cfg.process.timeout_s)
        timeout_sec = min(DEEP_RE_TIMEOUT_S, process_timeout_s)
        ghidra_timeout_sec = min(DEEP_RE_GHIDRA_TIMEOUT_S, process_timeout_s)
        per_function_timeout_sec = max(
            1,
            int(min(GHIDRA_DECOMPILE_PER_FUNCTION_TIMEOUT_S, process_timeout_s)),
        )
        env = deep_re_environment_identity(
            deep_re=True,
            limits=cfg.process,
            selected_tools=selected,
            rizin_exe=rizin_exe,
            ghidra_exe=ghidra_exe,
            timeout_sec=timeout_sec,
            ghidra_timeout_sec=ghidra_timeout_sec,
            per_function_timeout_sec=per_function_timeout_sec,
            max_functions=GHIDRA_DECOMPILE_MAX_FUNCTIONS,
            max_output_bytes=gh_max_output_bytes,
            mem_mb=effective_mem_mb,
            post_script_sha256=post_script_sha,
        )
        env = dict(env)
        env["objdump_available"] = bool(paths.get("objdump", (None, "missing"))[0])
        env["post_script"] = "src/reconx/ghidra_scripts/ExportDecompiledFunctions.java"
        return env
    except (OSError, RuntimeError, TypeError, ValueError):
        return deep_re_environment_identity(
            deep_re=True,
            limits=cfg.process,
            selected_tools=[],
        )


def compute_benchmark_config_fingerprint(
    cfg: ExperimentConfig,
    backend: Any | None = None,
    *,
    agent_mode: str = AGENT_MODE_DETERMINISTIC,
    deep_re: bool = False,
    split_hashes: Mapping[str, Any] | None = None,
    splits_dir: str | Path | None = None,
    agent_budget_policy: AgentBudgetPolicy | None = None,
    analysis_tool_settings: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Compute the deterministic benchmark configuration fingerprint.

    The returned components are persisted in manifest/report/cell metadata and
    are the basis for fail-closed `--resume` validation.  No secret values are
    included.
    """
    backend_component, model = _resolved_backend_parts(cfg, backend)
    policy = agent_budget_policy or AgentBudgetPolicy()
    if split_hashes is None:
        if splits_dir is None:
            raise ValueError("split_hashes or splits_dir is required for benchmark fingerprint")
        resolved_split_hashes = compute_split_hashes(splits_dir, list(cfg.targets))
    else:
        resolved_split_hashes = copy.deepcopy(dict(split_hashes))
    if analysis_tool_settings is None:
        analysis_settings = _default_analysis_tool_settings(cfg, bool(deep_re))
    else:
        analysis_settings = copy.deepcopy(dict(analysis_tool_settings))
    effective_agent_mode = normalize_agent_mode(agent_mode)
    budgets_component = {
        "budgets": asdict(cfg.budgets),
        "process": asdict(cfg.process),
        "max_tokens": backend_component.get("resolved", {}).get(
            "max_tokens", cfg.backend.max_tokens
        ),
        "agent_budget_policy": policy.as_dict(),
        "per_condition": [
            {
                "condition": cond_name,
                "arm": arm_code,
                "ctap_enabled": bool(ctap_enabled) if arm_code == "D" else None,
                "agent_mode": effective_agent_mode if arm_code == "D" else AGENT_MODE_DETERMINISTIC,
                "deep_re": bool(deep_re and arm_code == "D"),
                "budgets": asdict(cfg.budgets),
                "process": asdict(cfg.process),
                "agent_budget_policy": policy.as_dict(),
            }
            for cond_name, arm_code, ctap_enabled in BENCHMARK_CONDITIONS
        ],
        "split_sizes": {
            "n_initial": int(cfg.n_initial),
            "n_refinement": int(cfg.n_refinement),
            "n_heldout": int(cfg.n_heldout),
        },
    }
    components: dict[str, Any] = {
        "config_schema_version": BENCHMARK_CONFIG_SCHEMA_VERSION,
        "backend": backend_component,
        "model": model,
        "agent_mode": effective_agent_mode,
        "budgets": budgets_component,
        "base_seed": int(cfg.model_seed),
        "generator_seed": int(cfg.generator_seed),
        "rep_seed_schedule": {
            str(rep): int(cfg.model_seed) + rep * 1000 for rep in range(int(cfg.repetitions))
        },
        "seeds": {
            "base_seed": int(cfg.model_seed),
            "generator_seed": int(cfg.generator_seed),
            "rep_seed_schedule": {
                str(rep): int(cfg.model_seed) + rep * 1000
                for rep in range(int(cfg.repetitions))
            },
        },
        "targets": list(cfg.targets),
        "reps": int(cfg.repetitions),
        "conditions": [
            {"condition": cond_name, "arm": arm_code, "ctap_enabled": bool(ctap_enabled)}
            for cond_name, arm_code, ctap_enabled in BENCHMARK_CONDITIONS
        ],
        "split_hashes": resolved_split_hashes,
        "deep_re": bool(deep_re),
        "analysis_tool_settings": analysis_settings,
    }
    canonical = json.dumps(
        components,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), components


def _diff_component_values(path: str, stored: Any, current: Any, out: list[str]) -> None:
    if isinstance(stored, dict) and isinstance(current, dict):
        for key in sorted(set(stored) | set(current), key=lambda x: str(x)):
            child = f"{path}.{key}" if path else str(key)
            if key not in stored:
                out.append(f"{child}: <missing> != {_short_repr(current.get(key))}")
            elif key not in current:
                out.append(f"{child}: {_short_repr(stored.get(key))} != <missing>")
            else:
                _diff_component_values(child, stored.get(key), current.get(key), out)
        return
    if isinstance(stored, list) and isinstance(current, list) and len(stored) == len(current):
        for idx, (left, right) in enumerate(zip(stored, current, strict=False)):
            _diff_component_values(f"{path}[{idx}]", left, right, out)
        return
    if stored != current:
        out.append(f"{path}: {_short_repr(stored)} != {_short_repr(current)}")


def _load_json_object(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _benchmark_completed_artifacts_exist(benchmark_root: Path) -> bool:
    root = Path(benchmark_root)
    if (root / "benchmark_manifest.json").is_file():
        return True
    if (root / "benchmark_report.json").is_file():
        return True
    patterns = (
        "*/experiment_config.json",
        "*/*/*/run_result.json",
        "*/*/*/eval.json",
        "*/*/*/cell_meta.json",
        "*/*/arm*_rep*/run_result.json",
        "*/*/arm*_rep*/eval.json",
        "*/*/arm*_rep*/cell_meta.json",
    )
    return any(any(root.glob(pattern)) for pattern in patterns)


def _scan_cell_meta(benchmark_root: Path) -> list[tuple[Path, dict[str, Any] | None]]:
    root = Path(benchmark_root)
    return [(path, _load_json_object(path)) for path in sorted(root.glob("*/*/arm*_rep*/cell_meta.json"))]


def _validate_resume_configuration(
    benchmark_root: Path,
    current_fingerprint: str,
    current_components: Mapping[str, Any],
    *,
    require_manifest: bool = False,
) -> dict[str, Any]:
    """Validate stored benchmark metadata before any resume skip/execute."""
    root = Path(benchmark_root)
    diffs: list[str] = []
    checked: list[str] = []

    def compare_components(label: str, stored: Mapping[str, Any] | None) -> None:
        if not isinstance(stored, Mapping) or not stored:
            diffs.append(f"{label}.config_components: <missing> != {_short_repr(dict(current_components))}")
            return
        _diff_component_values(label + ".config_components", dict(stored), dict(current_components), diffs)

    manifest_path = root / "benchmark_manifest.json"
    if manifest_path.is_file():
        checked.append(str(manifest_path))
        manifest = _load_json_object(manifest_path)
        if manifest is None:
            diffs.append("benchmark_manifest.json: invalid JSON object")
        else:
            if manifest.get("config_fingerprint") != current_fingerprint:
                diffs.append(
                    f"config_fingerprint: {_short_repr(manifest.get('config_fingerprint'))} != {_short_repr(current_fingerprint)}"
                )
            compare_components("benchmark_manifest.json", manifest.get("config_components"))
    elif require_manifest:
        diffs.append("benchmark_manifest.json: <missing> != present")

    report_path = root / "benchmark_report.json"
    if report_path.is_file():
        checked.append(str(report_path))
        report = _load_json_object(report_path)
        if report is None:
            diffs.append("benchmark_report.json: invalid JSON object")
        else:
            stored_fp = report.get("config_fingerprint")
            if stored_fp is None:
                controlled = report.get("controlled_constants") or {}
                if isinstance(controlled, Mapping):
                    stored_fp = controlled.get("config_fingerprint")
            if stored_fp != current_fingerprint:
                diffs.append(
                    f"config_fingerprint: {_short_repr(stored_fp)} != {_short_repr(current_fingerprint)}"
                )
            stored_components = report.get("config_components")
            if stored_components is None:
                controlled = report.get("controlled_constants") or {}
                if isinstance(controlled, Mapping):
                    stored_components = controlled.get("config_components")
            compare_components("benchmark_report.json", stored_components)

    for cond_name, _arm, _ctap in BENCHMARK_CONDITIONS:
        exp_cfg_path = root / cond_name / "experiment_config.json"
        if not exp_cfg_path.is_file():
            diffs.append(
                f"{cond_name}/experiment_config.json: <missing> != present; "
                "required condition metadata must not be silently recreated on resume"
            )
            continue
        checked.append(str(exp_cfg_path))
        exp_cfg = _load_json_object(exp_cfg_path)
        if exp_cfg is None:
            diffs.append(f"{cond_name}/experiment_config.json: invalid JSON object")
            continue
        if exp_cfg.get("config_fingerprint") != current_fingerprint:
            diffs.append(
                f"{cond_name}/experiment_config.json.config_fingerprint: "
                f"{_short_repr(exp_cfg.get('config_fingerprint'))} != {_short_repr(current_fingerprint)}"
            )
        compare_components(
            f"{cond_name}/experiment_config.json",
            exp_cfg.get("config_components") if isinstance(exp_cfg.get("config_components"), Mapping) else None,
        )

    cell_metas = _scan_cell_meta(root)
    for path, meta in cell_metas:
        checked.append(str(path))
        rel = path.relative_to(root) if root in path.parents else path
        if meta is None:
            diffs.append(f"{rel}: invalid JSON object")
            continue
        if meta.get("config_fingerprint") != current_fingerprint:
            diffs.append(
                f"{rel}.config_fingerprint: {_short_repr(meta.get('config_fingerprint'))} != {_short_repr(current_fingerprint)}"
            )
        compare_components(str(rel), meta.get("config_components"))
        parts = path.parts
        if len(parts) >= 4:
            cond_from_path, tid_from_path, cell_from_path = parts[-4], parts[-3], parts[-2]
            expected_run_id = f"{tid_from_path}_{cell_from_path}"
            if meta.get("condition") not in (None, cond_from_path):
                diffs.append(f"{rel}.condition: {_short_repr(meta.get('condition'))} != {_short_repr(cond_from_path)}")
            if meta.get("target") not in (None, tid_from_path):
                diffs.append(f"{rel}.target: {_short_repr(meta.get('target'))} != {_short_repr(tid_from_path)}")
            if meta.get("run_id") not in (None, expected_run_id):
                diffs.append(f"{rel}.run_id: {_short_repr(meta.get('run_id'))} != {_short_repr(expected_run_id)}")
            if isinstance(meta.get("rep"), int):
                suffix = cell_from_path.rsplit("_rep", 1)[-1]
                if suffix.isdigit() and meta.get("rep") != int(suffix):
                    diffs.append(f"{rel}.rep: {_short_repr(meta.get('rep'))} != {_short_repr(int(suffix))}")

    if diffs:
        raise BenchmarkResumeMismatchError(
            "Cannot resume benchmark due to configuration mismatch:\n" + "\n".join(diffs)
        )
    return {
        "config_fingerprint": current_fingerprint,
        "checked_files": checked,
        "cell_meta_count": len(cell_metas),
    }


def _summary_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "min": 0.0, "max": 0.0, "std": 0.0}
    mean_v = round(sum(values) / len(values), 3)
    std_v = round(statistics.pstdev(values), 3) if len(values) >= 2 else 0.0
    return {
        "mean": mean_v,
        "min": round(min(values), 3),
        "max": round(max(values), 3),
        "std": std_v,
    }


def _cell_tokens(res: dict[str, Any]) -> int:
    usage = res.get("usage") or {}
    core_pt = int(usage.get("prompt_tokens") or 0)
    core_ct = int(usage.get("completion_tokens") or 0)
    agent_usage = res.get("agent_llm_usage") or {}
    agent_tok = int(agent_usage.get("total_accepted_tokens") or 0)
    return core_pt + core_ct + agent_tok


def _is_cell_completed_and_valid(
    cfg_cond: ExperimentConfig,
    cond_dir: Path,
    tid: str,
    arm_code: str,
    rep: int,
    *,
    expected_fingerprint: str | None = None,
) -> bool:
    cell_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
    res_path = cell_dir / "run_result.json"
    eval_path = cell_dir / "eval.json"
    meta_path = cell_dir / "cell_meta.json"

    # Core files + resume fingerprint metadata must exist
    if not res_path.is_file() or not eval_path.is_file() or not meta_path.is_file():
        return False

    try:
        res = json.loads(res_path.read_text(encoding="utf-8"))
        ev = json.loads(eval_path.read_text(encoding="utf-8"))
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False

    expected_run_id = f"{tid}_arm{arm_code}_rep{rep}"
    if expected_fingerprint is not None and (
        not meta or meta.get("config_fingerprint") != expected_fingerprint
    ):
        # If fingerprint expected, meta must exist and match
        return False

    if meta.get("run_id") not in (None, expected_run_id):
        return False
    if meta.get("condition") not in (None, cond_dir.name):
        return False
    if meta.get("target") not in (None, tid):
        return False
    if meta.get("rep") not in (None, rep):
        return False
    if res.get("run_id") != expected_run_id:
        return False
    if res.get("status") not in (RESULT_OK, RESULT_BROKEN):
        return False
    fin = ev.get("final") or {}
    if fin.get("n") != cfg_cond.n_heldout:
        return False
    return isinstance(fin.get("agreement"), (int, float))


def _purge_incomplete_cell_artifacts(
    ledger: Ledger,
    cond_dir: Path,
    out_dir: Path,
    run_id: str,
) -> None:
    """Remove stale cell files and partial ledger rows before re-running a cell."""
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    for summary_name in ("eval_summary.json", "report.json", "report.md"):
        summary_path = cond_dir / summary_name
        if summary_path.is_file():
            summary_path.unlink()

    existing_tables = {
        row[0]
        for row in ledger.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    with ledger.conn:
        if "claim_revisions" in existing_tables and "claims" in existing_tables:
            ledger.conn.execute(
                "DELETE FROM claim_revisions WHERE claim_id IN "
                "(SELECT claim_id FROM claims WHERE run_id = ?)",
                (run_id,),
            )
        for table in (
            "agent_llm_calls",
            "action_reuse",
            "agent_action_proposals",
            "action_instances",
            "tournament_evaluations",
            "planner_decisions",
            "tool_invocations",
            "compile_events",
            "model_calls",
            "counterexamples",
            "claims",
            "observations",
            "runs",
        ):
            if table in existing_tables:
                ledger.conn.execute(
                    f"DELETE FROM {table} WHERE run_id = ?",
                    (run_id,),
                )


def _collect_condition_metrics(
    cfg_cond: ExperimentConfig,
    cond_dir: Path,
    cond_name: str,
    arm_code: str,
    ctap_enabled: bool,
    verify_res: dict[str, Any],
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    by_target: dict[str, list[dict[str, Any]]] = {tid: [] for tid in cfg_cond.targets}

    for tid in cfg_cond.targets:
        for rep in range(cfg_cond.repetitions):
            cell_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
            res = json.loads((cell_dir / "run_result.json").read_text(encoding="utf-8"))
            ev = json.loads((cell_dir / "eval.json").read_text(encoding="utf-8"))
            fin_ag = float((ev.get("final") or {}).get("agreement") or 0.0)
            core_calls = int(res.get("model_calls") or 0)
            agent_usage = res.get("agent_llm_usage") or {}
            agent_calls = int(agent_usage.get("total_calls") or 0)
            tokens = _cell_tokens(res)
            props = res.get("agent_proposals") or []
            reuses = res.get("authorized_reuses") or []
            cross_props = sum(
                1
                for p in props
                if p.get("source") == "cross_agent"
                or p.get("creator_agent_id") != p.get("agent_id")
            )
            cross_reuses = sum(
                1
                for r in reuses
                if r.get("source") == "cross_agent"
                or r.get("creator_agent_id") != r.get("adopter_agent_id")
            )
            row = {
                "run_id": res.get("run_id"),
                "target_id": tid,
                "rep": rep,
                "status": res.get("status"),
                "outcome": res.get("outcome"),
                "final_compiles": bool(res.get("final_candidate_compiles")),
                "final_agreement_pp": round(fin_ag, 3),
                "core_model_calls": core_calls,
                "agent_llm_calls": agent_calls,
                "total_llm_calls": core_calls + agent_calls,
                "total_tokens": tokens,
                "cross_agent_proposals": cross_props,
                "cross_agent_authorized_reuses": cross_reuses,
                "deep_re_available": bool((res.get("deep_re_summary") or {}).get("available")),
                "deep_re_cached": bool((res.get("deep_re_summary") or {}).get("cached")),
            }
            rows.append(row)
            by_target[tid].append(row)

    per_target_agg: dict[str, dict[str, Any]] = {}
    for tid, trows in by_target.items():
        stats = _summary_stats([r["final_agreement_pp"] for r in trows])
        per_target_agg[tid] = {
            **stats,
            "n_cells": len(trows),
            "total_llm_calls": sum(r["total_llm_calls"] for r in trows),
            "total_tokens": sum(r["total_tokens"] for r in trows),
            "cross_agent_proposals": sum(r["cross_agent_proposals"] for r in trows),
            "cross_agent_authorized_reuses": sum(
                r["cross_agent_authorized_reuses"] for r in trows
            ),
        }

    overall_stats = _summary_stats([r["final_agreement_pp"] for r in rows])
    return {
        "condition": cond_name,
        "arm": arm_code,
        "ctap_enabled": ctap_enabled if arm_code == "D" else None,
        "verify_ok": bool(verify_res["ok"]),
        "verify_errors": list(verify_res["errors"]),
        "n_cells": len(rows),
        "agreement_pp": overall_stats,
        "core_model_calls": sum(r["core_model_calls"] for r in rows),
        "agent_llm_calls": sum(r["agent_llm_calls"] for r in rows),
        "total_llm_calls": sum(r["total_llm_calls"] for r in rows),
        "total_tokens": sum(r["total_tokens"] for r in rows),
        "cross_agent_proposals": sum(r["cross_agent_proposals"] for r in rows),
        "cross_agent_authorized_reuses": sum(
            r["cross_agent_authorized_reuses"] for r in rows
        ),
        "per_target": per_target_agg,
        "cells": rows,
    }


def render_benchmark_markdown(report: dict[str, Any]) -> str:
    """Render 5-condition benchmark JSON into structured Markdown."""
    eng = report["engineering_correctness"]
    emp = report["empirical_observations"]
    ctrl = report["controlled_constants"]
    conds = emp["conditions"]
    deltas = emp["paired_deltas"]

    lines = [
        f"# 5-Condition Empirical Benchmark Report (`{report['benchmark_id']}`)",
        "",
        f"- **Schema:** `{report['schema_version']}`",
        f"- **Config Fingerprint:** `{report.get('config_fingerprint', '')}`",
        f"- **Evidence Tier:** `{report['evidence_tier']}`",
        f"- **Experimental Backend:** `{report['experimental']}`",
        f"- **Agent Policy Mode (Arm D):** `{ctrl['agent_mode']}`",
        f"- **Deep RE Pre-Analysis (`--deep-re`):** `{ctrl['deep_re']}`",
        f"- **Targets ({len(ctrl['targets'])}):** `{', '.join(ctrl['targets'])}` (`repetitions={ctrl['repetitions']}`)",
        "",
        "## 1. Engineering Correctness & Suite Verification",
        "",
        f"- **`verify_benchmark_suite`:** `{'PASS' if eng['ok'] else 'FAIL'}`",
        f"- **All 5 Conditions Verified (`verify_artifacts`):** `{eng['all_conditions_verify_ok']}`",
        f"- **Identical Budgets & Disjoint Splits:** `{eng['budgets_and_splits_matched']}`",
        f"- **Zero Cross-Agent Adoptions (`arm_d_without_ctap`):** `{eng['zero_cross_agent_when_disabled']}`",
        f"- **Zero `TERMINATE` in CTAP Pool:** `{eng['no_terminate_in_pool']}`",
        f"- **Zero `planner` LLM Calls (Arm D):** `{eng['no_planner_llm_calls']}`",
        "",
        "## 2. Empirical Observations (5 Conditions)",
        "",
        f"> **Notice:** {emp['interpretation_notice']}",
        "",
        "| Condition | Mean pp | Min pp | Max pp | Std pp | Total LLM Calls | Total Tokens | Cross-Agent Proposals | Cross-Agent Reuses | Verify |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    for cond_name, _arm, _ctap in BENCHMARK_CONDITIONS:
        c = conds[cond_name]
        ag = c["agreement_pp"]
        vlabel = "OK" if c["verify_ok"] else "FAIL"
        lines.append(
            f"| `{cond_name}` | {ag['mean']:.3f} | {ag['min']:.3f} | {ag['max']:.3f} | "
            f"{ag['std']:.3f} | {c['total_llm_calls']} | {c['total_tokens']} | "
            f"{c['cross_agent_proposals']} | {c['cross_agent_authorized_reuses']} | {vlabel} |"
        )

    lines.extend(
        [
            "",
            "### Paired Deltas (Overall Mean pp)",
            "",
            f"- **`arm_d_with_ctap - arm_d_without_ctap`:** `{deltas['arm_d_with_ctap_minus_without_ctap_pp']:+.3f} pp`",
            f"- **`arm_d_with_ctap - arm_c`:** `{deltas['arm_d_with_ctap_minus_arm_c_pp']:+.3f} pp`",
            "",
            "### Per-Target Breakdown (Mean Held-Out pp)",
            "",
            "| Target | `arm_a` | `arm_b` | `arm_c` | `arm_d_without_ctap` | `arm_d_with_ctap` | `D+CTAP - D-noCTAP` | `D+CTAP - C` |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for tid in ctrl["targets"]:
        a_pp = conds["arm_a"]["per_target"][tid]["mean"]
        b_pp = conds["arm_b"]["per_target"][tid]["mean"]
        c_pp = conds["arm_c"]["per_target"][tid]["mean"]
        d0_pp = conds["arm_d_without_ctap"]["per_target"][tid]["mean"]
        d1_pp = conds["arm_d_with_ctap"]["per_target"][tid]["mean"]
        td = emp["per_target_deltas"][tid]
        lines.append(
            f"| `{tid}` | {a_pp:.3f} | {b_pp:.3f} | {c_pp:.3f} | "
            f"{d0_pp:.3f} | {d1_pp:.3f} | "
            f"{td['arm_d_with_ctap_minus_without_ctap_pp']:+.3f} | "
            f"{td['arm_d_with_ctap_minus_arm_c_pp']:+.3f} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_full_benchmark(
    cfg: ExperimentConfig,
    runs_root: Path | None = None,
    *,
    backend_factory: Callable[[ExperimentConfig], BackendBase] | None = None,
    ensure_built: bool = True,
    progress: bool = True,
    agent_mode: str = AGENT_MODE_DETERMINISTIC,
    deep_re: bool = False,
    resume: bool = False,
) -> dict[str, Any]:
    """Execute or resume the 5-condition benchmark across all configured targets/reps."""
    effective_agent_mode = normalize_agent_mode(agent_mode)
    benchmark_root = (
        Path(runs_root)
        if runs_root is not None
        else (RUNS_ROOT / f"{cfg.experiment_id}_benchmark")
    )
    benchmark_root.mkdir(parents=True, exist_ok=True)
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    target_info = build_targets(DEFAULT_BIN_DIR) if ensure_built else None
    provenance = collect_provenance(target_info)

    shared_splits = benchmark_root / "shared_splits"
    manifest_path = benchmark_root / "benchmark_manifest.json"
    existing_artifacts = _benchmark_completed_artifacts_exist(benchmark_root) if resume else False
    if resume and existing_artifacts and not manifest_path.is_file():
        raise BenchmarkResumeMismatchError(
            "Cannot resume benchmark due to configuration mismatch:\n"
            "benchmark_manifest.json: <missing> != present; "
            "legacy/unfingerprinted benchmark directories must not be resumed"
        )
    if resume and any(shared_splits.glob("*")) and not manifest_path.is_file():
        raise BenchmarkResumeMismatchError(
            "Cannot resume benchmark due to configuration mismatch:\n"
            "benchmark_manifest.json: <missing> != present; "
            "existing shared splits lack benchmark configuration fingerprint"
        )

    need_splits = (
        not resume
        or (
            not existing_artifacts
            and any(
                not (shared_splits / f"{tid}.manifest.json").is_file()
                for tid in cfg.targets
            )
        )
    )
    if need_splits:
        generate_splits(cfg, shared_splits, cfg.targets)
    disjoint_map = verify_splits(cfg, shared_splits)
    if not all(disjoint_map.values()):
        raise RuntimeError(
            f"shared benchmark splits failed disjointness check: {disjoint_map}"
        )

    # Create backend sample first for fingerprint computation
    factory = backend_factory or make_backend
    backend_sample = factory(cfg)

    # Compute benchmark configuration fingerprint for resume validation
    split_hashes = compute_split_hashes(shared_splits, list(cfg.targets))
    current_fingerprint, components = compute_benchmark_config_fingerprint(
        cfg,
        backend=backend_sample,
        agent_mode=effective_agent_mode,
        deep_re=deep_re,
        split_hashes=split_hashes,
        agent_budget_policy=AgentBudgetPolicy(),
    )

    # Write benchmark manifest on first run (not on resume)
    if not manifest_path.is_file():
        manifest = {
            "schema_version": BENCHMARK_MANIFEST_SCHEMA_VERSION,
            "benchmark_schema_version": BENCHMARK_SCHEMA_VERSION,
            "benchmark_id": benchmark_root.name,
            "config_fingerprint": current_fingerprint,
            "config_components": components,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "kind": "benchmark_manifest",
        }
        _write_json_atomic(manifest_path, manifest)

    # Validate resume configuration before any cell execution
    if resume and existing_artifacts:
        _validate_resume_configuration(
            benchmark_root,
            current_fingerprint,
            components,
            require_manifest=True,
        )

    re_cache_dir = benchmark_root / "re_cache"
    factory = backend_factory or make_backend
    backend_sample = factory(cfg)
    is_experimental = bool(backend_sample.experimental)

    condition_summaries: dict[str, dict[str, Any]] = {}
    verify_results: dict[str, dict[str, Any]] = {}
    skipped_cells = 0
    executed_cells = 0

    for cond_name, arm_code, ctap_enabled in BENCHMARK_CONDITIONS:
        cfg_cond = _clone_condition_config(cfg, cond_name, arm_code)
        cond_dir = benchmark_root / cond_name
        cond_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(shared_splits, cond_dir / "splits", dirs_exist_ok=True)

        exp_cfg_path = cond_dir / "experiment_config.json"
        if not (resume and exp_cfg_path.is_file()):
            cfg_payload = cfg_cond.to_dict(redact=True)
            cfg_payload["backend"] = _sanitize_backend_describe(cfg_payload.get("backend") or {})
            exp_cfg_path.write_text(
                json.dumps(
                    {**cfg_payload, "provenance": provenance, "config_fingerprint": current_fingerprint, "config_components": components},
                    indent=2,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            cond_prov = provenance
        else:
            try:
                existing_exp_cfg = json.loads(exp_cfg_path.read_text(encoding="utf-8"))
                cond_prov = existing_exp_cfg.get("provenance") or provenance
            except (OSError, ValueError):
                cond_prov = provenance

        backend = factory(cfg_cond)
        ledger = Ledger(str(cond_dir / "ledger.sqlite"))
        cond_started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        run_ids: list[str] = []
        try:
            for tid in cfg_cond.targets:
                oracle = load_oracle(tid, cfg_cond.process, DEFAULT_BIN_DIR)
                initial = load_splits(cond_dir / "splits", tid, "initial")
                refinement = load_splits(cond_dir / "splits", tid, "refinement")
                for rep in range(cfg_cond.repetitions):
                    run_id = f"{tid}_arm{arm_code}_rep{rep}"
                    run_ids.append(run_id)
                    out_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
                    if resume and _is_cell_completed_and_valid(
                        cfg_cond,
                        cond_dir,
                        tid,
                        arm_code,
                        rep,
                        expected_fingerprint=current_fingerprint,
                    ):
                        skipped_cells += 1
                        if progress:
                            print(f"[resume] {cond_name}/{run_id} (skipped)", flush=True)
                        continue
                    _purge_incomplete_cell_artifacts(ledger, cond_dir, out_dir, run_id)
                    out_dir.mkdir(parents=True, exist_ok=True)
                    ctx = RunContext(
                        config=cfg_cond,
                        ledger=ledger,
                        backend=backend,
                        oracle=oracle,
                        target_id=tid,
                        arm=arm_code,
                        rep=rep,
                        seed=cfg_cond.model_seed + rep * 1000,
                        run_id=run_id,
                        out_dir=out_dir,
                        initial=initial,
                        refinement=refinement,
                        provenance=cond_prov,
                        ctap_enabled=ctap_enabled,
                        agent_mode=effective_agent_mode if arm_code == "D" else AGENT_MODE_DETERMINISTIC,
                        deep_re=bool(deep_re and arm_code == "D"),
                        deep_re_cache_dir=re_cache_dir,
                    )
                    if progress:
                        print(f"[bench] {cond_name}/{run_id} ...", flush=True)
                    res = run_arm(ctx)
                    # Write cell metadata for resume fingerprint validation
                    cell_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
                    meta = {
                        "config_fingerprint": current_fingerprint,
                        "config_components": components,
                        "condition": cond_name,
                        "target": tid,
                        "rep": rep,
                        "run_id": run_id,
                        "agent_mode": ctx.agent_mode,
                        "deep_re": ctx.deep_re,
                        "ctap_enabled": ctx.ctap_enabled,
                    }
                    _write_json_atomic(cell_dir / "cell_meta.json", meta)
                    executed_cells += 1
                    if progress:
                        print(
                            f"[bench] {cond_name}/{run_id} -> {res['status']} "
                            f"(calls={res['model_calls']}, cex={res['counterexamples_recorded']})",
                            flush=True,
                        )
        finally:
            ledger.close()

        cond_summary = {
            "experiment_id": cfg_cond.experiment_id,
            "started_at": cond_started,
            "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "backend": _sanitize_backend_describe(backend.describe()),
            "experimental": bool(backend.experimental),
            "n_runs": len(run_ids),
            "runs": run_ids,
            "runs_root": str(cond_dir),
        }
        (cond_dir / "experiment_summary.json").write_text(
            json.dumps(cond_summary, indent=2, sort_keys=True), encoding="utf-8"
        )

        # Held-out evaluation: evaluate only un-evaluated cells on --resume
        cache_dir = cond_dir / "eval_cache"
        eval_summary: dict[str, Any] = {}
        for tid in cfg_cond.targets:
            oracle = load_oracle(tid, cfg_cond.process, DEFAULT_BIN_DIR)
            heldout = load_splits(cond_dir / "splits", tid, "heldout")
            cache = load_heldout_oracle_cache(cache_dir, tid, heldout) or {}
            exec_counter = {"oracle": 0, "candidate": 0}
            for rep in range(cfg_cond.repetitions):
                run_dir = cond_dir / tid / f"arm{arm_code}_rep{rep}"
                eval_file = run_dir / "eval.json"
                if resume and eval_file.is_file() and _is_cell_completed_and_valid(
                    cfg_cond,
                    cond_dir,
                    tid,
                    arm_code,
                    rep,
                    expected_fingerprint=current_fingerprint,
                ):
                    ev_res = json.loads(eval_file.read_text(encoding="utf-8"))
                else:
                    ev_res = evaluate_run(
                        run_dir,
                        oracle,
                        heldout,
                        cfg_cond.process,
                        cache=cache,
                        exec_counter=exec_counter,
                    )
                eval_summary[f"{tid}/arm{arm_code}_rep{rep}"] = {
                    "target": tid,
                    **ev_res,
                }
            if cache:
                save_heldout_oracle_cache(cache_dir, tid, cache)
        (cond_dir / "eval_summary.json").write_text(
            json.dumps(eval_summary, indent=2, sort_keys=True), encoding="utf-8"
        )

        build_report(cfg_cond, cond_dir)
        vres = verify_artifacts(cfg_cond, cond_dir)
        verify_results[cond_name] = vres
        condition_summaries[cond_name] = _collect_condition_metrics(
            cfg_cond, cond_dir, cond_name, arm_code, ctap_enabled, vres
        )

    # Suite-level verification (independent audit across all 5 conditions)
    suite_check = verify_benchmark_suite(
        benchmark_root,
        expected_cfg=cfg,
        expected_agent_mode=effective_agent_mode,
        expected_deep_re=bool(deep_re),
        expected_backend=backend_sample,
        agent_budget_policy=AgentBudgetPolicy(),
    )

    d1 = condition_summaries["arm_d_with_ctap"]
    d0 = condition_summaries["arm_d_without_ctap"]
    c_cond = condition_summaries["arm_c"]

    overall_deltas = {
        "arm_d_with_ctap_minus_without_ctap_pp": round(
            d1["agreement_pp"]["mean"] - d0["agreement_pp"]["mean"], 3
        ),
        "arm_d_with_ctap_minus_arm_c_pp": round(
            d1["agreement_pp"]["mean"] - c_cond["agreement_pp"]["mean"], 3
        ),
    }
    per_target_deltas: dict[str, dict[str, float]] = {}
    for tid in cfg.targets:
        per_target_deltas[tid] = {
            "arm_d_with_ctap_minus_without_ctap_pp": round(
                d1["per_target"][tid]["mean"] - d0["per_target"][tid]["mean"], 3
            ),
            "arm_d_with_ctap_minus_arm_c_pp": round(
                d1["per_target"][tid]["mean"] - c_cond["per_target"][tid]["mean"], 3
            ),
        }

    small_sample = len(cfg.targets) < 3 or cfg.repetitions < 3
    if not is_experimental:
        evidence_tier = (
            "NON-EXPERIMENTAL (mock backend - pipeline/invariant verification only)"
        )
        notice = (
            "NON-EXPERIMENTAL mock-backend execution. Results validate pipeline "
            "correctness, resumability, and CTAP invariants only — NOT empirical LLM performance."
        )
    elif effective_agent_mode == AGENT_MODE_LLM:
        evidence_tier = "EXPERIMENTAL (real LLM backend)"
        caveat = (
            f" Sample-size caveat: targets={len(cfg.targets)}, reps={cfg.repetitions} "
            "(<3); treat as small-sample exploratory observation only."
            if small_sample
            else ""
        )
        notice = (
            "Experimental live-model 5-condition benchmark (agent_mode=llm). "
            "Interpret deltas solely over the evaluated targets and repetitions."
            + caveat
        )
    else:
        evidence_tier = "EXPERIMENTAL (real LLM backend - deterministic agent policies)"
        caveat = (
            f" Sample-size caveat: targets={len(cfg.targets)}, reps={cfg.repetitions} "
            "(<3); treat as small-sample exploratory observation only."
            if small_sample
            else ""
        )
        notice = (
            "Experimental live-model 5-condition benchmark (agent_mode=deterministic). "
            "Interpret deltas solely over the evaluated targets and repetitions."
            + caveat
        )

    report: dict[str, Any] = {
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "config_fingerprint": current_fingerprint,
        "config_components": components,
        "benchmark_id": benchmark_root.name,
        "started_at": started,
        "ended_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "benchmark_root": str(benchmark_root),
        "exploratory": True,
        "experimental": is_experimental,
        "evidence_tier": evidence_tier,
        "backend": _sanitize_backend_describe(backend_sample.describe()),
        "resume_stats": {
            "resume_enabled": bool(resume),
            "executed_cells": executed_cells,
            "skipped_cells": skipped_cells,
        },
        "controlled_constants": {
            "conditions": [c[0] for c in BENCHMARK_CONDITIONS],
            "config_fingerprint": current_fingerprint,
            "config_components": components,
            "targets": list(cfg.targets),
            "repetitions": int(cfg.repetitions),
            "agent_mode": effective_agent_mode,
            "deep_re": bool(deep_re),
            "generator_seed": int(cfg.generator_seed),
            "model_seed": int(cfg.model_seed),
            "splits": {
                "n_initial": int(cfg.n_initial),
                "n_refinement": int(cfg.n_refinement),
                "n_heldout": int(cfg.n_heldout),
                "disjoint_by_target": disjoint_map,
            },
            "budgets": {
                "rounds_max": int(cfg.budgets.rounds_max),
                "counterexamples_per_round": int(cfg.budgets.counterexamples_per_round),
                "model_calls_max_per_run": int(cfg.budgets.model_calls_max_per_run),
                "wall_clock_max_s_per_run": float(cfg.budgets.wall_clock_max_s_per_run),
                "oracle_exec_max_per_run": int(cfg.budgets.oracle_exec_max_per_run),
                "candidate_exec_max_per_run": int(cfg.budgets.candidate_exec_max_per_run),
            },
        },
        "engineering_correctness": suite_check,
        "empirical_observations": {
            "experimental": is_experimental,
            "interpretation_notice": notice,
            "conditions": condition_summaries,
            "paired_deltas": overall_deltas,
            "per_target_deltas": per_target_deltas,
        },
    }

    (benchmark_root / "benchmark_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
    )
    (benchmark_root / "benchmark_report.md").write_text(
        render_benchmark_markdown(report), encoding="utf-8"
    )
    return report
