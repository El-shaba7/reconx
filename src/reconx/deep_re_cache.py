"""Composite identity helpers for deep RE cache entries.

This module is intentionally limited to cache identity and tool-version
detection.  It does not run deep RE itself and does not persist cache files;
``tool_agents`` owns execution and cache read/write discipline.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .observe import BASE_ENV, ContainmentError, run_observed

DEEP_RE_CACHE_SCHEMA_VERSION = "deep-re-cache-v2"
TOOL_UNAVAILABLE = "unavailable"
TOOL_NOT_APPLICABLE = "not_applicable"

_VERSION_RE = re.compile(r"\b\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9][A-Za-z0-9.-]*)?\b")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_version_token(text: str | None) -> str:
    if text is None:
        return TOOL_UNAVAILABLE
    cleaned = _CONTROL_RE.sub(" ", str(text)).strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned:
        return TOOL_UNAVAILABLE
    match = _VERSION_RE.search(cleaned)
    if match:
        return match.group(0)
    return TOOL_UNAVAILABLE


def _decode_output(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def _effective_limits(
    limits: Any | None,
    *,
    timeout_s: float,
    mem_mb: int,
    out_cap_bytes: int,
) -> tuple[float, int, int]:
    timeout = float(timeout_s)
    mem = int(mem_mb)
    out_cap = int(out_cap_bytes)
    if limits is not None:
        timeout = min(timeout, _as_float(getattr(limits, "timeout_s", timeout), timeout))
        mem = min(mem, _as_int(getattr(limits, "mem_mb", mem), mem))
        out_cap = min(out_cap, _as_int(getattr(limits, "out_cap_bytes", out_cap), out_cap))
    return max(timeout, 0.0), max(mem, 1), max(out_cap, 1)


def detect_rizin_version(
    exe: str | Path | None,
    limits: Any | None = None,
    *,
    timeout_s: float | None = None,
    mem_mb: int | None = None,
    out_cap_bytes: int | None = None,
) -> str:
    """Return the sanitized Rizin version token, or ``unavailable``.

    This helper never raises for a missing or failing optional tool.
    Explicit probes are capped by both built-in maxima and caller limits.
    """
    if exe is None or str(exe).strip() == "":
        return TOOL_UNAVAILABLE
    eff_timeout, eff_mem, eff_out = _effective_limits(
        limits,
        timeout_s=5.0 if timeout_s is None else float(timeout_s),
        mem_mb=256 if mem_mb is None else int(mem_mb),
        out_cap_bytes=4096 if out_cap_bytes is None else int(out_cap_bytes),
    )
    try:
        obs = run_observed(
            [str(exe), "-v"],
            b"",
            timeout_s=eff_timeout,
            mem_mb=eff_mem,
            out_cap_bytes=eff_out,
            env=BASE_ENV,
        )
    except (ContainmentError, OSError, RuntimeError, TypeError, ValueError):
        return TOOL_UNAVAILABLE
    if getattr(obs, "exit_code", 1) != 0 or getattr(obs, "timed_out", True) or getattr(obs, "output_limit", True):
        return TOOL_UNAVAILABLE
    text = f"{_decode_output(getattr(obs, 'stdout', b''))}\n{_decode_output(getattr(obs, 'stderr', b''))}"
    return _sanitize_version_token(text)


def _detect_rizin_version(rizin_path: str | Path | None, limits: Any | None = None) -> str:
    """Compatibility name for the required lightweight Rizin version probe."""
    return detect_rizin_version(rizin_path, limits=limits)


def _parse_properties_version(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        sep = line.find("=")
        if sep < 0:
            sep = line.find(":")
        if sep < 0:
            continue
        key = line[:sep].strip()
        value = line[sep + 1 :].strip()
        if key:
            values[key] = value
    for key in ("application.version", "application.release.name", "version"):
        if key in values:
            token = _sanitize_version_token(values[key])
            if token != TOOL_UNAVAILABLE:
                return token
    return None


def detect_ghidra_version(
    exe: str | Path | None,
    limits: Any | None = None,
    *,
    timeout_s: float | None = None,
    mem_mb: int | None = None,
    out_cap_bytes: int | None = None,
) -> str:
    """Return the sanitized Ghidra version token, or ``unavailable``.

    Preference is given to ``application.properties``; a bounded headless
    invocation is used only as fallback.  This helper never raises for a
    missing/failing optional tool. Command probes are capped by both the
    built-in maxima and any caller-provided limits.
    """
    if exe is None or str(exe).strip() == "":
        return TOOL_UNAVAILABLE

    exe_path = Path(str(exe))
    candidates: list[Path] = []
    try:
        exe_dir = exe_path.parent
        candidates.extend(
            [
                exe_dir / "Ghidra" / "application.properties",
                exe_dir.parent / "Ghidra" / "application.properties",
                exe_dir.parent.parent / "Ghidra" / "application.properties",
                exe_path / "Ghidra" / "application.properties",
            ]
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        candidates = []
    ghidra_home = os.environ.get("GHIDRA_HOME", "").strip()
    if ghidra_home:
        candidates.append(Path(ghidra_home) / "Ghidra" / "application.properties")

    seen: set[str] = set()
    for candidate in candidates:
        try:
            key = str(candidate.resolve())
        except (OSError, RuntimeError, TypeError, ValueError):
            key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            token = _parse_properties_version(candidate)
            if token:
                return token

    eff_timeout, eff_mem, eff_out = _effective_limits(
        limits,
        timeout_s=10.0 if timeout_s is None else float(timeout_s),
        mem_mb=256 if mem_mb is None else int(mem_mb),
        out_cap_bytes=8192 if out_cap_bytes is None else int(out_cap_bytes),
    )
    try:
        obs = run_observed(
            [str(exe)],
            b"",
            timeout_s=eff_timeout,
            mem_mb=eff_mem,
            out_cap_bytes=eff_out,
            env=BASE_ENV,
        )
    except (ContainmentError, OSError, RuntimeError, TypeError, ValueError):
        return TOOL_UNAVAILABLE
    if getattr(obs, "exit_code", 1) != 0 or getattr(obs, "timed_out", True) or getattr(obs, "output_limit", True):
        return TOOL_UNAVAILABLE
    text = f"{_decode_output(getattr(obs, 'stdout', b''))}\n{_decode_output(getattr(obs, 'stderr', b''))}"
    return _sanitize_version_token(text)


def _detect_ghidra_version(ghidra_path: str | Path | None, limits: Any | None = None) -> str:
    """Compatibility name for the required lightweight Ghidra version probe."""
    return detect_ghidra_version(ghidra_path, limits=limits)


def _normalize_extra_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _normalize_extra_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_normalize_extra_value(v) for v in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True)) if isinstance(value, (set, frozenset)) else items
    return str(value)


def _as_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def normalize_analysis_settings(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return canonical deep RE analysis settings.

    Known keys are always present with deterministic coercions.  Additional
    primitive JSON-like keys are preserved (without paths or secrets added by
    this helper).
    """
    source: Mapping[str, Any] = settings or {}
    normalized: dict[str, Any] = {
        "deep_re": bool(source.get("deep_re", True)),
        "timeout_sec": _as_float(source.get("timeout_sec"), 15.0),
        "ghidra_timeout_sec": _as_float(source.get("ghidra_timeout_sec"), 60.0),
        "per_function_timeout_sec": _as_int(source.get("per_function_timeout_sec"), 15),
        "max_functions": _as_int(source.get("max_functions"), 32),
        "max_output_bytes": _as_int(source.get("max_output_bytes"), 65536),
        "mem_mb": _as_int(source.get("mem_mb"), 256),
        "post_script_sha256": str(source.get("post_script_sha256") or TOOL_UNAVAILABLE),
    }
    known = set(normalized)
    for key in sorted(source):
        if key in known:
            continue
        value = source[key]
        # Keep only JSON-like extras; paths are coerced to strings by the
        # normalizer, but callers must not put secrets into settings.
        normalized[str(key)] = _normalize_extra_value(value)
    return normalized


def build_deep_re_cache_identity(
    *,
    binary_sha256: str,
    rizin_version: str,
    ghidra_version: str,
    selected_tools: Sequence[str],
    analysis_settings: Mapping[str, Any] | None,
) -> tuple[str, dict[str, Any]]:
    """Build the six-factor deep RE cache identity and its SHA-256 key."""
    factors: dict[str, Any] = {
        "binary_sha256": str(binary_sha256),
        "rizin_version": str(rizin_version),
        "ghidra_version": str(ghidra_version),
        "selected_tools": sorted({str(tool) for tool in selected_tools if str(tool)}),
        "analysis_settings": normalize_analysis_settings(analysis_settings),
        "cache_schema_version": DEEP_RE_CACHE_SCHEMA_VERSION,
    }
    canonical = json.dumps(
        factors,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), factors


def deep_re_environment_identity(
    *,
    deep_re: bool = True,
    limits: Any | None = None,
    selected_tools: Sequence[str] | None = None,
    rizin_exe: str | Path | None = None,
    ghidra_exe: str | Path | None = None,
    timeout_sec: float = 15.0,
    ghidra_timeout_sec: float = 60.0,
    per_function_timeout_sec: int = 15,
    max_functions: int = 32,
    max_output_bytes: int = 65536,
    mem_mb: int = 256,
    post_script_sha256: str | None = None,
    analysis_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return environment/tool identity factors without any executable paths.

    This is suitable for embedding under a benchmark fingerprint's
    ``analysis_tool_settings`` component.  It intentionally does not perform
    PATH discovery: callers that resolved tool paths pass them explicitly.
    """
    if limits is not None:
        # Effective limits are strictly caller-capped: explicit defaults or
        # analysis_settings may lower them, but never raise them above limits.
        timeout_sec = min(timeout_sec, _as_float(getattr(limits, "timeout_s", timeout_sec), timeout_sec))
        ghidra_timeout_sec = min(ghidra_timeout_sec, _as_float(getattr(limits, "timeout_s", ghidra_timeout_sec), ghidra_timeout_sec))
        mem_mb = min(mem_mb, _as_int(getattr(limits, "mem_mb", mem_mb), mem_mb))
        max_output_bytes = min(max_output_bytes, _as_int(getattr(limits, "out_cap_bytes", max_output_bytes), max_output_bytes))
    if analysis_settings:
        timeout_sec = _as_float(analysis_settings.get("timeout_sec"), timeout_sec)
        ghidra_timeout_sec = _as_float(analysis_settings.get("ghidra_timeout_sec"), ghidra_timeout_sec)
        per_function_timeout_sec = _as_int(analysis_settings.get("per_function_timeout_sec"), per_function_timeout_sec)
        max_functions = _as_int(analysis_settings.get("max_functions"), max_functions)
        max_output_bytes = _as_int(analysis_settings.get("max_output_bytes"), max_output_bytes)
        mem_mb = _as_int(analysis_settings.get("mem_mb"), mem_mb)
        if post_script_sha256 is None:
            post_script_sha256 = analysis_settings.get("post_script_sha256")
    if limits is not None:
        # Re-apply caller caps after analysis_settings overrides.
        timeout_sec = min(timeout_sec, _as_float(getattr(limits, "timeout_s", timeout_sec), timeout_sec))
        ghidra_timeout_sec = min(ghidra_timeout_sec, _as_float(getattr(limits, "timeout_s", ghidra_timeout_sec), ghidra_timeout_sec))
        mem_mb = min(mem_mb, _as_int(getattr(limits, "mem_mb", mem_mb), mem_mb))
        max_output_bytes = min(max_output_bytes, _as_int(getattr(limits, "out_cap_bytes", max_output_bytes), max_output_bytes))
        # Java per-function timeout is integer seconds; sub-second caller
        # timeouts must not collapse to 0. Overall process timeouts remain
        # caller-capped above; this only prevents a zero Java argument.
        per_function_timeout_sec = max(1, int(min(per_function_timeout_sec, _as_float(getattr(limits, "timeout_s", per_function_timeout_sec), per_function_timeout_sec))))
    per_function_timeout_sec = max(1, int(per_function_timeout_sec))

    if not deep_re:
        settings = normalize_analysis_settings(
            {
                "deep_re": False,
                "timeout_sec": timeout_sec,
                "ghidra_timeout_sec": ghidra_timeout_sec,
                "per_function_timeout_sec": per_function_timeout_sec,
                "max_functions": max_functions,
                "max_output_bytes": max_output_bytes,
                "mem_mb": mem_mb,
                "post_script_sha256": TOOL_NOT_APPLICABLE,
            }
        )
        return {
            "cache_schema_version": DEEP_RE_CACHE_SCHEMA_VERSION,
            "selected_tools": [],
            "rizin_version": TOOL_NOT_APPLICABLE,
            "ghidra_version": TOOL_NOT_APPLICABLE,
            "analysis_settings": settings,
        }

    if selected_tools is None:
        inferred: list[str] = []
        if rizin_exe is not None:
            inferred.append("rizin")
        if ghidra_exe is not None:
            inferred.append("ghidra")
        selected = sorted(set(inferred))
    else:
        selected = sorted({str(tool) for tool in selected_tools if str(tool)})

    rizin_version = detect_rizin_version(rizin_exe, limits=limits) if "rizin" in selected else TOOL_NOT_APPLICABLE
    ghidra_version = detect_ghidra_version(ghidra_exe, limits=limits) if "ghidra" in selected else TOOL_NOT_APPLICABLE
    effective_post_script = str(post_script_sha256) if post_script_sha256 else TOOL_UNAVAILABLE
    if "ghidra" not in selected:
        effective_post_script = TOOL_NOT_APPLICABLE

    settings = normalize_analysis_settings(
        {
            "deep_re": True,
            "timeout_sec": timeout_sec,
            "ghidra_timeout_sec": ghidra_timeout_sec,
            "per_function_timeout_sec": per_function_timeout_sec,
            "max_functions": max_functions,
            "max_output_bytes": max_output_bytes,
            "mem_mb": mem_mb,
            "post_script_sha256": effective_post_script,
        }
    )
    return {
        "cache_schema_version": DEEP_RE_CACHE_SCHEMA_VERSION,
        "selected_tools": selected,
        "rizin_version": rizin_version,
        "ghidra_version": ghidra_version,
        "analysis_settings": settings,
    }


def is_cache_hit(
    payload: Mapping[str, Any] | None,
    *,
    expected_identity: Mapping[str, Any],
    expected_sha: str,
) -> bool:
    """Return True only for an exact successful deep RE cache entry."""
    try:
        if not isinstance(payload, Mapping):
            return False
        return (
            payload.get("cache_ok") is True
            and payload.get("cache_identity") == dict(expected_identity)
            and payload.get("cache_sha256") == expected_sha
            and payload.get("cache_schema_version") == DEEP_RE_CACHE_SCHEMA_VERSION
        )
    except (AttributeError, TypeError, ValueError):
        return False
