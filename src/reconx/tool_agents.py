"""Bounded, sandboxed Tool Agents (Phase 2, coordinated Arm D).

Three deterministic, black-box tool agents gather citable evidence about a
compiled target binary. None of them ever reads, resolves or renders the
reference sources under ``targets/``; they operate on the compiled binary in
``build/bin/`` only.

* ``static_inspector`` - pure-stdlib structural facts: format, architecture,
  size, stripped status, SHA-256 (Phase 1 ``inspect_binary``), section names,
  byte entropy and bounded, redacted printable strings. An optional external
  ``objdump -f`` probe runs strictly through ``observe.run_observed`` (Win32
  Job Objects / POSIX process groups, timeout, streaming output cap,
  sanitized ``BASE_ENV``).
* ``dynamic_probe`` - executes selected probe inputs against the binary via
  ``run_observed`` and returns structured ``Observation`` records, each tagged
  with a unique evidence id.
* ``diff_analyzer`` - clusters oracle-vs-candidate counterexamples into
  failure modes (timeout, output-cap breach, crash, exit-code mismatch, stdout
  / stderr byte divergence) with first-divergence offsets.

Outputs never contain filesystem paths or target names, so they are safe to
render into Analyst prompts. Raw tool output never reaches the Implementer.
"""

from __future__ import annotations

import hashlib
import math
import re
import shutil
import struct
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import OUTPUT_LIMIT_EXIT_CODE, TIMEOUT_EXIT_CODE
from .config import ProcessLimits
from .diff import Counterexample
from .observe import BASE_ENV, Observation, run_observed
from .targets import (
    DEFAULT_BIN_DIR,
    REPO_ROOT,
    TARGET_IDS,
    TARGET_SRC_DIR,
    inspect_binary,
)

TOOL_AGENTS_VERSION = "recon-tools-v1"
TOOL_STATIC = "static_inspector"
TOOL_PROBE = "dynamic_probe"
TOOL_DIFF = "diff_analyzer"
TOOL_NAMES = (TOOL_STATIC, TOOL_PROBE, TOOL_DIFF)

# ---- static inspector bounds ----------------------------------------------
STATIC_MAX_STRINGS = 48
STATIC_MAX_STRING_CHARS = 96
STATIC_MAX_SECTIONS = 48
EXTERNAL_TIMEOUT_S = 5.0
EXTERNAL_MEM_MB = 256
EXTERNAL_OUT_CAP = 16384
EXTERNAL_SUMMARY_CHARS = 512

# ---- dynamic probe bounds -------------------------------------------------
PROBE_PREVIEW_BYTES = 64

# ---- diff analyzer --------------------------------------------------------
FAILURE_MODES = (
    "timeout",
    "output_limit",
    "crash",
    "exit_code_mismatch",
    "stdout_divergence",
    "stderr_divergence",
)
FAULT_MODES = frozenset({"timeout", "output_limit", "crash"})
DIFF_MAX_IDS_PER_CLUSTER = 8

_FORBIDDEN_SUFFIXES = frozenset(
    {".c", ".h", ".cc", ".cpp", ".hpp", ".py", ".json", ".md", ".txt", ".sqlite", ".hex"}
)
_FORBIDDEN_DIRS = (
    TARGET_SRC_DIR,
    REPO_ROOT / ".secrets",
    REPO_ROOT / "src",
    REPO_ROOT / "docs",
    REPO_ROOT / "config",
    REPO_ROOT / "runs",
)
_PRINTABLE_RUN = re.compile(rb"[\x20-\x7e]{4,}")
_SOURCE_NAME_RE = re.compile(r"\.(?:c|h|cc|cpp|hpp|o|obj)\b", re.IGNORECASE)


class ToolAccessError(PermissionError):
    """A tool agent was asked to touch a path outside its sandbox."""


# ===========================================================================
# containment helpers
# ===========================================================================


def _is_within(child: Path, root: Path) -> bool:
    return child == root or root in child.parents


def resolve_tool_binary(
    path: str | Path, allowed_roots: Sequence[str | Path] | None = None
) -> Path:
    """Resolve a binary path, refusing anything outside the allowed roots.

    Reference sources (``targets/``) and source-like suffixes are always
    rejected, even if a caller passes an allowed root containing them.
    """
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ToolAccessError(f"binary not accessible: {type(exc).__name__}") from exc
    if not resolved.is_file():
        raise ToolAccessError("binary path is not a regular file")
    if resolved.suffix.lower() in _FORBIDDEN_SUFFIXES:
        raise ToolAccessError("source-like files are never inspected by tool agents")
    for forbidden in _FORBIDDEN_DIRS:
        if _is_within(resolved, forbidden.resolve()):
            raise ToolAccessError("protected repository directory is outside the tool sandbox")
    roots = [Path(r).resolve() for r in (allowed_roots or (DEFAULT_BIN_DIR,))]
    if not any(_is_within(resolved, r) for r in roots):
        raise ToolAccessError("binary is outside the allowed tool roots")
    return resolved


# ===========================================================================
# static inspector
# ===========================================================================


def _elf_section_names(data: bytes) -> list[str]:
    ei_class, ei_data = data[4], data[5]
    if ei_class not in (1, 2) or ei_data not in (1, 2):
        return []
    e = "<" if ei_data == 1 else ">"
    if ei_class == 2:
        if len(data) < 64:
            return []
        shoff = struct.unpack_from(f"{e}Q", data, 40)[0]
        shentsize, shnum, shstrndx = struct.unpack_from(f"{e}HHH", data, 58)
        off_fmt, off_pos, size_pos = f"{e}Q", 24, 32
    else:
        if len(data) < 52:
            return []
        shoff = struct.unpack_from(f"{e}I", data, 32)[0]
        shentsize, shnum, shstrndx = struct.unpack_from(f"{e}HHH", data, 46)
        off_fmt, off_pos, size_pos = f"{e}I", 16, 20
    if shoff == 0 or shnum == 0 or shstrndx >= shnum or shentsize == 0:
        return []
    if shoff + shentsize * shnum > len(data):
        return []
    hdr = shoff + shstrndx * shentsize
    str_off = struct.unpack_from(off_fmt, data, hdr + off_pos)[0]
    str_size = struct.unpack_from(off_fmt, data, hdr + size_pos)[0]
    if str_off + str_size > len(data):
        return []
    table = data[str_off : str_off + str_size]
    names: list[str] = []
    for idx in range(min(shnum, STATIC_MAX_SECTIONS)):
        name_off = struct.unpack_from(f"{e}I", data, shoff + idx * shentsize)[0]
        if name_off >= len(table):
            continue
        end = table.find(b"\x00", name_off)
        name = table[name_off : end if end >= 0 else len(table)]
        if name:
            names.append(name.decode("ascii", "replace"))
    return names


def _pe_section_names(data: bytes) -> list[str]:
    if len(data) < 64:
        return []
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if e_lfanew + 24 > len(data) or data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        return []
    num_sections = struct.unpack_from("<H", data, e_lfanew + 6)[0]
    size_opt = struct.unpack_from("<H", data, e_lfanew + 20)[0]
    sec_off = e_lfanew + 24 + size_opt
    names: list[str] = []
    for idx in range(min(num_sections, STATIC_MAX_SECTIONS)):
        start = sec_off + idx * 40
        if start + 8 > len(data):
            break
        raw = data[start : start + 8].rstrip(b"\x00")
        if raw:
            names.append(raw.decode("ascii", "replace"))
    return names


def section_names(data: bytes) -> list[str]:
    """Bounded section-name listing for ELF / PE images (fail-closed: [])."""
    try:
        if data[:4] == b"\x7fELF":
            return _elf_section_names(data)
        if data[:2] == b"MZ":
            return _pe_section_names(data)
    except (struct.error, IndexError):
        return []
    return []


def _is_sensitive_string(text: str) -> bool:
    low = text.lower()
    if any(tid in low for tid in TARGET_IDS):
        return True
    if "/" in text or "\\" in text:
        return True
    return bool(_SOURCE_NAME_RE.search(text))


def extract_strings(data: bytes) -> tuple[list[str], int, int]:
    """Return (bounded unique strings, total runs found, runs redacted)."""
    seen: dict[str, None] = {}
    total = redacted = 0
    for match in _PRINTABLE_RUN.finditer(data):
        total += 1
        text = match.group(0).decode("ascii")[:STATIC_MAX_STRING_CHARS].strip()
        if not text:
            continue
        if _is_sensitive_string(text):
            redacted += 1
            continue
        if text not in seen and len(seen) < STATIC_MAX_STRINGS:
            seen[text] = None
    return list(seen), total, redacted


def byte_entropy(data: bytes) -> float:
    if not data:
        return 0.0
    counts = Counter(data)
    n = len(data)
    return round(-sum((c / n) * math.log2(c / n) for c in counts.values()), 3)


def _sanitize_external(text: str, binary: Path) -> str:
    text = text.replace(str(binary), "<binary>").replace(binary.name, "<binary>")
    keep = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not _is_sensitive_string(ln.replace("<binary>", ""))
    ]
    return "\n".join(keep)[:EXTERNAL_SUMMARY_CHARS]


def _external_probe(
    binary: Path, limits: ProcessLimits | None = None
) -> dict[str, Any] | None:
    objdump = shutil.which("objdump")
    if objdump is None:
        return None
    timeout_s = (
        min(EXTERNAL_TIMEOUT_S, limits.timeout_s)
        if limits is not None
        else EXTERNAL_TIMEOUT_S
    )
    mem_mb = min(EXTERNAL_MEM_MB, limits.mem_mb) if limits is not None else EXTERNAL_MEM_MB
    out_cap = (
        min(EXTERNAL_OUT_CAP, limits.out_cap_bytes)
        if limits is not None
        else EXTERNAL_OUT_CAP
    )
    obs = run_observed(
        [objdump, "-f", str(binary)],
        b"",
        timeout_s=timeout_s,
        mem_mb=mem_mb,
        out_cap_bytes=out_cap,
        env=BASE_ENV,
    )
    return {
        "tool": "objdump -f",
        "exit_code": obs.exit_code,
        "timed_out": obs.timed_out,
        "output_limit": obs.output_limit,
        "execs": 1,
        "summary": _sanitize_external(obs.stdout.decode("utf-8", "replace"), binary),
    }


def inspect_static(
    binary: str | Path,
    *,
    evidence_id: str,
    allowed_roots: Sequence[str | Path] | None = None,
    use_external: bool = False,
    limits: ProcessLimits | None = None,
) -> dict[str, Any]:
    """Structural, path-free facts about one compiled binary."""
    resolved = resolve_tool_binary(binary, allowed_roots)
    meta = inspect_binary(resolved)
    try:
        data = resolved.read_bytes()
    except OSError as exc:
        data = b""
        meta = {**meta, "error": meta.get("error") or f"unreadable: {type(exc).__name__}"}
    strings, total, redacted = extract_strings(data)
    ext = _external_probe(resolved, limits=limits) if use_external else None
    facts: dict[str, Any] = {
        "tool": TOOL_STATIC,
        "version": TOOL_AGENTS_VERSION,
        "evidence_id": evidence_id,
        "binary_sha256": meta.get("sha256"),
        "format": meta.get("format"),
        "arch": meta.get("arch"),
        "size_bytes": meta.get("size_bytes"),
        "stripped": meta.get("stripped"),
        "error": meta.get("error"),
        "sections": section_names(data),
        "entropy_bits_per_byte": byte_entropy(data),
        "strings": strings,
        "strings_total": total,
        "strings_redacted": redacted,
        "external": ext,
        "external_execs": int(ext["execs"]) if ext is not None else 0,
    }
    return facts


# ===========================================================================
# dynamic probe
# ===========================================================================


@dataclass(frozen=True)
class ProbeRecord:
    evidence_id: str
    input: bytes
    observation: Observation
    cached: bool
    selection_reason: str

    def as_row(self) -> dict[str, Any]:
        """Observation row in the shape consumed by Analyst prompt builders."""
        return {
            "obs_id": self.evidence_id,
            "input": self.input,
            "stdout": self.observation.stdout,
            "stderr": self.observation.stderr,
            "exit": self.observation.exit_code,
        }

    def summary(self) -> dict[str, Any]:
        obs = self.observation
        return {
            "evidence_id": self.evidence_id,
            "input_len": len(self.input),
            "input_sha256": hashlib.sha256(self.input).hexdigest(),
            "exit_code": obs.exit_code,
            "timed_out": obs.timed_out,
            "output_limit": obs.output_limit,
            "stdout_len": len(obs.stdout),
            "stdout_hex_preview": obs.stdout[:PROBE_PREVIEW_BYTES].hex(),
            "stderr_len": len(obs.stderr),
            "stderr_preview": obs.stderr[:PROBE_PREVIEW_BYTES].decode("utf-8", "replace"),
            "cached": self.cached,
            "selection_reason": self.selection_reason,
        }


def select_probe_inputs(
    pool: Sequence[bytes],
    *,
    exclude: Iterable[bytes] = (),
    k: int,
    focus: Sequence[bytes] = (),
) -> list[tuple[bytes, str]]:
    """Deterministic targeted probe selection from a runner-visible pool.

    Priority: focus inputs (e.g. tournament discriminators), shortest input,
    longest input, first input per distinct leading byte, then pool order.
    Only inputs present in ``pool`` are ever returned, so callers that pass
    the refinement split keep held-out isolation by construction.
    """
    if k <= 0:
        return []
    excluded = set(exclude)
    candidates = [x for x in dict.fromkeys(pool) if x not in excluded]
    pool_set = set(candidates)
    chosen: dict[bytes, str] = {}

    def take(item: bytes, reason: str) -> None:
        if len(chosen) < k and item in pool_set and item not in chosen:
            chosen[item] = reason

    for item in focus:
        take(item, "tournament_discriminator")
    if candidates:
        take(min(candidates, key=lambda b: (len(b), b)), "boundary_min_length")
        take(max(candidates, key=lambda b: (len(b), b)), "boundary_max_length")
    leads: set[int] = set()
    for item in candidates:
        lead = item[0] if item else -1
        if lead not in leads:
            leads.add(lead)
            take(item, "distinct_leading_byte")
    for item in candidates:
        take(item, "pool_order")
    return list(chosen.items())


def run_probes(
    binary: str | Path,
    probes: Sequence[tuple[bytes, str]],
    *,
    limits: ProcessLimits,
    id_prefix: str,
    start_index: int = 0,
    cache: dict[bytes, Observation] | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
    max_execs: int | None = None,
) -> tuple[list[ProbeRecord], int]:
    """Execute probes through ``run_observed``. Returns (records, fresh_execs)."""
    resolved = resolve_tool_binary(binary, allowed_roots)
    records: list[ProbeRecord] = []
    fresh = 0
    for offset, (inp, reason) in enumerate(probes):
        cached = cache is not None and inp in cache
        if cached:
            obs = cache[inp]
        else:
            if max_execs is not None and fresh >= max_execs:
                break
            obs = run_observed(
                [str(resolved)],
                inp,
                timeout_s=limits.timeout_s,
                mem_mb=limits.mem_mb,
                out_cap_bytes=limits.out_cap_bytes,
                env=BASE_ENV,
            )
            fresh += 1
            if cache is not None:
                cache[inp] = obs
        records.append(
            ProbeRecord(
                evidence_id=f"{id_prefix}{start_index + offset:04d}",
                input=inp,
                observation=obs,
                cached=cached,
                selection_reason=reason,
            )
        )
    return records, fresh


# ===========================================================================
# diff analyzer
# ===========================================================================


def is_crash_exit(code: int) -> bool:
    """POSIX signal deaths are negative; Win32 NTSTATUS crashes exceed 255."""
    return code < 0 or code > 255


def first_divergence(expected: bytes, actual: bytes) -> int | None:
    if expected == actual:
        return None
    for idx, (a, b) in enumerate(zip(expected, actual, strict=False)):
        if a != b:
            return idx
    return min(len(expected), len(actual))


def classify_counterexample(cx: Counterexample) -> str:
    fields = set(cx.fields)
    if "timeout_flag" in fields or (
        cx.cand_exit == TIMEOUT_EXIT_CODE and cx.oracle_exit != TIMEOUT_EXIT_CODE
    ):
        return "timeout"
    if "output_limit_flag" in fields or (
        cx.cand_exit == OUTPUT_LIMIT_EXIT_CODE
        and cx.oracle_exit != OUTPUT_LIMIT_EXIT_CODE
    ):
        return "output_limit"
    if is_crash_exit(cx.cand_exit):
        return "crash"
    if "exit" in fields:
        return "exit_code_mismatch"
    if "stdout" in fields:
        return "stdout_divergence"
    return "stderr_divergence"


def analyze_counterexamples(
    cexs: Sequence[Counterexample], *, max_ids: int = DIFF_MAX_IDS_PER_CLUSTER
) -> dict[str, Any]:
    """Cluster counterexamples into deterministic failure-mode summaries."""
    groups: dict[str, list[Counterexample]] = {m: [] for m in FAILURE_MODES}
    for cx in cexs:
        groups[classify_counterexample(cx)].append(cx)
    clusters: list[dict[str, Any]] = []
    for mode in FAILURE_MODES:
        members = groups[mode]
        if not members:
            continue
        offsets = [
            off
            for off in (first_divergence(c.oracle_stdout, c.cand_stdout) for c in members)
            if off is not None
        ]
        stderr_offsets = [
            off
            for off in (first_divergence(c.oracle_stderr, c.cand_stderr) for c in members)
            if off is not None
        ]
        exit_pairs = Counter((c.oracle_exit, c.cand_exit) for c in members)
        clusters.append(
            {
                "mode": mode,
                "count": len(members),
                "evidence_ids": [c.cex_id for c in members[:max_ids]],
                "fields": sorted({f for c in members for f in c.fields}),
                "stdout_first_divergence": (
                    {"min": min(offsets), "max": max(offsets)} if offsets else None
                ),
                "stderr_first_divergence": (
                    {"min": min(stderr_offsets), "max": max(stderr_offsets)}
                    if stderr_offsets
                    else None
                ),
                "exit_pairs": [
                    [o, c]
                    for (o, c), _n in sorted(
                        exit_pairs.items(), key=lambda kv: (-kv[1], kv[0])
                    )[:4]
                ],
            }
        )
    signature = [[c["mode"], c["count"]] for c in clusters]
    return {
        "tool": TOOL_DIFF,
        "version": TOOL_AGENTS_VERSION,
        "n_counterexamples": len(cexs),
        "clusters": clusters,
        "signature": signature,
        "dominant_mode": (
            max(clusters, key=lambda c: (c["count"], -FAILURE_MODES.index(c["mode"])))["mode"]
            if clusters
            else None
        ),
        "fault_count": sum(c["count"] for c in clusters if c["mode"] in FAULT_MODES),
    }
