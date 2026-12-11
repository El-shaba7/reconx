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
import json
import math
import os
import random
import re
import shutil
import struct
import subprocess
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import OUTPUT_LIMIT_EXIT_CODE, TIMEOUT_EXIT_CODE
from .config import ProcessLimits
from .deep_re_cache import (
    DEEP_RE_CACHE_SCHEMA_VERSION,
    TOOL_NOT_APPLICABLE,
    TOOL_UNAVAILABLE,
    build_deep_re_cache_identity,
    deep_re_environment_identity,
    is_cache_hit,
)
from .diff import Counterexample
from .observe import BASE_ENV, ContainmentError, Observation, run_observed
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
STATIC_MAX_READ_BYTES = 4 * 1024 * 1024  # 4 MiB bounded binary inspection cap
STATIC_MAX_STRINGS = 48
STATIC_MAX_STRING_CHARS = 96
STATIC_MAX_SECTIONS = 48
EXTERNAL_TIMEOUT_S = 5.0
EXTERNAL_MEM_MB = 256
EXTERNAL_OUT_CAP = 16384
EXTERNAL_SUMMARY_CHARS = 512
DISASM_OUT_CAP = 65536
DISASM_MAX_CONSTANTS = 24
DISASM_MAX_SNIPPET_LINES = 16
DISASM_MAX_LINE_CHARS = 96
DEEP_RE_TIMEOUT_S = 15.0
DEEP_RE_GHIDRA_TIMEOUT_S = 60.0
DEEP_RE_MAX_FUNCTIONS = 32
DEEP_RE_MAX_TEXT_CHARS = 1024
DEEP_RE_MAX_HINTS = 16
GHIDRA_DECOMPILE_MAX_FUNCTIONS = 16
GHIDRA_DECOMPILE_MAX_OUTPUT_BYTES = 16384
GHIDRA_DECOMPILE_PER_FUNCTION_TIMEOUT_S = 15.0
GHIDRA_DECOMPILATION_PROVENANCE = "ghidra_decomp_interface"

# ---- dynamic probe & mutation fuzz bounds ---------------------------------
PROBE_PREVIEW_BYTES = 64
FUZZ_MAX_INPUT_BYTES = 4096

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
_SOURCE_NAME_RE = re.compile(
    r"\.(?:c|h|cc|cpp|hpp|o|obj|pdb|py|sqlite)\b", re.IGNORECASE
)
_WIN_DRIVE_OR_UNC_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\")
_WIN_BACKSLASH_PATH_RE = re.compile(
    r"(?:^|[\s\"'=])\\(?:Users|Windows|Program Files|Temp|tmp|targets|build|runs|\.secrets)\b"
    r"|[A-Za-z0-9_.\-]{2,}\\[A-Za-z0-9_.\-]{2,}",
    re.IGNORECASE,
)
_POSIX_FS_PATH_RE = re.compile(
    r"(?:^|[\s\"'=])/(?:home|Users|root|tmp|var|usr|etc|opt|mnt|srv|proc|sys|dev|lib|lib64|"
    r"nix|snap|private|Library|Volumes|workspace|app|work|build|targets|runs)(?:/|$|\b)"
    r"|(?:^|[\s\"'=])/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+",
    re.IGNORECASE,
)
_REPO_SENSITIVE_DIR_RE = re.compile(
    r"(?:^|[\\/\s\"'=])(?:\.secrets|\.git|\.venv|targets|build[\\/]bin|runs)(?:[\\/]|$)",
    re.IGNORECASE,
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{10,}|AIza[0-9A-Za-z_\-]{12,})\b"
    r"|\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|recon_api_key|openai_api_key)\b"
    r"|authorization\s*:\s*bearer\b"
    r"|\bbearer\s+[A-Za-z0-9._\-]{8,}",
    re.IGNORECASE,
)
_OBJDUMP_FUNC_RE = re.compile(r"^[0-9a-fA-F]+\s+<([^>]+)>:\s*$")
_OBJDUMP_INSN_RE = re.compile(
    r"^\s*([0-9a-fA-F]+):\s+([a-zA-Z][a-zA-Z0-9_.]*)(?:\s+(.*?))?\s*$"
)
_HEX_IMM_RE = re.compile(r"(?:\$|#|\b)0x([0-9a-fA-F]{2,16})\b")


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
    """Return True when ``text`` looks like a target name, source/filesystem path, or secret.

    Benign protocol/format tokens containing ``/`` (such as ``HTTP/1.1``,
    ``a/b``, or ``key/val``) are preserved.
    """
    low = text.lower()
    if any(tid in low for tid in TARGET_IDS):
        return True
    if "../" in text or "..\\" in text:
        return True
    if _SOURCE_NAME_RE.search(text):
        return True
    if _WIN_DRIVE_OR_UNC_RE.search(text) or _WIN_BACKSLASH_PATH_RE.search(text):
        return True
    if _POSIX_FS_PATH_RE.search(text) or _REPO_SENSITIVE_DIR_RE.search(text):
        return True
    return bool(_SECRET_TOKEN_RE.search(text))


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


def _resolve_re_tool_paths() -> dict[str, tuple[str | None, str]]:
    """Internal helper returning (executable_path_or_None, discovery_source)."""
    out: dict[str, tuple[str | None, str]] = {}

    objdump = shutil.which("objdump")
    out["objdump"] = (objdump, "PATH" if objdump else "missing")

    rizin_env = os.environ.get("RIZIN_BIN", "").strip()
    rizin_path: str | None = None
    rizin_src = "missing"
    if rizin_env:
        cand_path = Path(rizin_env)
        if cand_path.is_file():
            rizin_path = str(cand_path)
            rizin_src = "RIZIN_BIN"
        else:
            via_which = shutil.which(rizin_env)
            if via_which:
                rizin_path = via_which
                rizin_src = "RIZIN_BIN"
    if rizin_path is None:
        for alias in ("rizin", "r2"):
            found = shutil.which(alias)
            if found:
                rizin_path = found
                rizin_src = "PATH"
                break
    out["rizin"] = (rizin_path, rizin_src)

    ghidra_home = os.environ.get("GHIDRA_HOME", "").strip()
    ghidra_path: str | None = None
    ghidra_src = "missing"
    if ghidra_home:
        home_dir = Path(ghidra_home)
        script_names = (
            ("analyzeHeadless.bat", "analyzeHeadless")
            if os.name == "nt"
            else ("analyzeHeadless", "analyzeHeadless.bat")
        )
        for sname in script_names:
            for candidate in (home_dir / "support" / sname, home_dir / sname):
                if candidate.is_file():
                    ghidra_path = str(candidate)
                    ghidra_src = "GHIDRA_HOME"
                    break
            if ghidra_path is not None:
                break
    if ghidra_path is None:
        for sname in (
            ("analyzeHeadless.bat", "analyzeHeadless")
            if os.name == "nt"
            else ("analyzeHeadless",)
        ):
            found = shutil.which(sname)
            if found:
                ghidra_path = found
                ghidra_src = "PATH"
                break
    out["ghidra"] = (ghidra_path, ghidra_src)
    return out


def discover_re_tools() -> dict[str, dict[str, Any]]:
    """Discover available local reverse-engineering tools without exposing host paths."""
    resolved = _resolve_re_tool_paths()
    return {
        name: {
            "tool": "ghidra_headless" if name == "ghidra" else name,
            "available": path is not None,
            "source": source,
        }
        for name, (path, source) in resolved.items()
    }


def _is_branch_mnemonic(mnem: str) -> bool:
    m = mnem.lower()
    if m.startswith(("call", "bl")):
        return False
    if m.startswith("j"):
        return True
    if m in ("cbz", "cbnz", "tbz", "tbnz", " b", "b"):
        return True
    return m.startswith("b.")


def _is_call_mnemonic(mnem: str) -> bool:
    m = mnem.lower()
    return m.startswith("call") or m in ("bl", "blr")


def _is_compare_mnemonic(mnem: str) -> bool:
    m = mnem.lower()
    return m.startswith(("cmp", "test", "tst", "ucmp", "scmp"))


def _sanitize_disasm_operands(operands: str, binary: Path) -> str:
    cleaned = operands.replace(str(binary), "<binary>").replace(binary.name, "<binary>")
    # Strip angle-bracket symbol annotations that might mention sensitive names
    cleaned = re.sub(
        r"<([^>]+)>",
        lambda m: "<sym>" if _is_sensitive_string(m.group(1)) else f"<{m.group(1)}>",
        cleaned,
    )
    if _is_sensitive_string(cleaned.replace("<binary>", "").replace("<sym>", "")):
        return "<redacted>"
    return cleaned


def _parse_objdump_disassembly(text: str, binary: Path) -> dict[str, Any]:
    func_count = 0
    branch_count = 0
    call_count = 0
    compare_count = 0
    insn_count = 0
    constants: dict[str, None] = {}
    functions: list[dict[str, Any]] = []
    snippet: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line:
            continue
        fm = _OBJDUMP_FUNC_RE.match(line)
        if fm:
            func_count += 1
            if len(functions) < DEEP_RE_MAX_FUNCTIONS:
                raw_fn = fm.group(1)
                safe_fn = "<redacted>" if _is_sensitive_string(raw_fn) else raw_fn[:48]
                functions.append({"name": safe_fn, "offset": line.split()[0]})
            continue
        m = _OBJDUMP_INSN_RE.match(line)
        if not m:
            continue
        insn_count += 1
        addr, mnem, operands_raw = m.group(1), m.group(2), (m.group(3) or "").strip()
        is_call = _is_call_mnemonic(mnem)
        is_branch = _is_branch_mnemonic(mnem)
        is_cmp = _is_compare_mnemonic(mnem)
        if is_call:
            call_count += 1
        elif is_branch:
            branch_count += 1
        if is_cmp:
            compare_count += 1

        # Extract immediate hex constants from non-branch/non-call instructions
        # (avoids collecting PC-relative branch target addresses as data constants).
        if not is_call and not is_branch and operands_raw and len(constants) < DISASM_MAX_CONSTANTS:
            operand_no_sym = re.sub(r"<[^>]*>", "", operands_raw)
            for hm in _HEX_IMM_RE.finditer(operand_no_sym):
                val = int(hm.group(1), 16)
                norm = f"0x{val:x}"
                if norm not in constants and len(constants) < DISASM_MAX_CONSTANTS:
                    constants[norm] = None

        if len(snippet) < DISASM_MAX_SNIPPET_LINES:
            safe_ops = _sanitize_disasm_operands(operands_raw, binary) if operands_raw else ""
            rendered = f"{addr}: {mnem}" + (f" {safe_ops}" if safe_ops else "")
            snippet.append(rendered[:DISASM_MAX_LINE_CHARS])

    return {
        "function_count": func_count,
        "instruction_count": insn_count,
        "branch_count": branch_count,
        "call_count": call_count,
        "compare_count": compare_count,
        "immediate_constants": list(constants),
        "functions": functions,
        "snippet": snippet,
    }


def _parse_rizin_aflj(text: str, binary: Path | None = None) -> dict[str, Any]:
    try:
        parsed = json.loads(text.strip() or "[]")
    except ValueError:
        parsed = []
    if not isinstance(parsed, list):
        parsed = []
    func_count = 0
    call_count = 0
    branch_count = 0
    insn_count = 0
    functions: list[dict[str, Any]] = []
    snippet: list[str] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        func_count += 1
        outdeg = int(item.get("outdegree") or 0)
        nbbs = int(item.get("nbbs") or 0)
        ninstrs = int(item.get("ninstrs") or 0)
        edges = int(item.get("edges") or 0)
        call_count += outdeg
        branch_count += max(0, nbbs - 1)
        insn_count += ninstrs
        off = int(item.get("offset") or 0)
        size = int(item.get("size") or 0)
        raw_name = str(item.get("name") or f"fcn.{off:x}")
        if binary is not None:
            raw_name = raw_name.replace(str(binary), "<binary>").replace(binary.name, "<binary>")
        safe_name = "<redacted>" if _is_sensitive_string(raw_name) else raw_name[:48]
        if len(functions) < DEEP_RE_MAX_FUNCTIONS:
            functions.append(
                {
                    "name": safe_name,
                    "offset": f"0x{off:x}",
                    "size": size,
                    "nbbs": nbbs,
                    "ninstrs": ninstrs,
                    "edges": edges,
                }
            )
        if len(snippet) < DISASM_MAX_SNIPPET_LINES:
            snippet.append(
                f"0x{off:x}: {safe_name} size={size} bbs={nbbs} insns={ninstrs}"[
                    :DISASM_MAX_LINE_CHARS
                ]
            )
    return {
        "function_count": func_count,
        "instruction_count": insn_count,
        "branch_count": branch_count,
        "call_count": call_count,
        "compare_count": 0,
        "immediate_constants": [],
        "functions": functions,
        "snippet": snippet,
    }


def inspect_disassembly(
    binary: str | Path,
    *,
    evidence_id: str,
    allowed_roots: Sequence[str | Path] | None = None,
    limits: ProcessLimits | None = None,
    prefer_rizin: bool = False,
) -> dict[str, Any]:
    """Bounded, path-free static disassembly feature extraction via ``run_observed``.

    When ``rizin`` is installed, extracts structured JSON function lists (``aflj``)
    alongside ``objdump`` instruction/branch/constant summaries.
    """
    resolved = resolve_tool_binary(binary, allowed_roots)
    tool_paths = _resolve_re_tool_paths()
    rizin_exe = tool_paths["rizin"][0]
    objdump_exe = tool_paths["objdump"][0]

    if rizin_exe is None and objdump_exe is None:
        return {
            "evidence_id": evidence_id,
            "available": False,
            "tool": None,
            "exit_code": None,
            "timed_out": False,
            "output_limit": False,
            "execs": 0,
            "function_count": 0,
            "instruction_count": 0,
            "branch_count": 0,
            "call_count": 0,
            "compare_count": 0,
            "immediate_constants": [],
            "functions": [],
            "snippet": [],
        }

    timeout_s = (
        min(EXTERNAL_TIMEOUT_S, limits.timeout_s)
        if limits is not None
        else EXTERNAL_TIMEOUT_S
    )
    mem_mb = min(EXTERNAL_MEM_MB, limits.mem_mb) if limits is not None else EXTERNAL_MEM_MB
    out_cap = (
        min(DISASM_OUT_CAP, limits.out_cap_bytes)
        if limits is not None
        else DISASM_OUT_CAP
    )

    obj_features: dict[str, Any] | None = None
    rz_features: dict[str, Any] | None = None
    execs = 0
    exit_code: int | None = None
    timed_out = False
    output_limit = False

    if objdump_exe is not None and not prefer_rizin:
        obs_obj = run_observed(
            [objdump_exe, "-d", "--no-show-raw-insn", str(resolved)],
            b"",
            timeout_s=timeout_s,
            mem_mb=mem_mb,
            out_cap_bytes=out_cap,
            env=BASE_ENV,
        )
        execs += 1
        exit_code = obs_obj.exit_code
        timed_out = obs_obj.timed_out
        output_limit = obs_obj.output_limit
        obj_features = _parse_objdump_disassembly(
            obs_obj.stdout.decode("utf-8", "replace"), resolved
        )

    if rizin_exe is not None:
        obs_rz = run_observed(
            [rizin_exe, "-2", "-q", "-c", "aaa; aflj", str(resolved)],
            b"",
            timeout_s=min(DEEP_RE_TIMEOUT_S, timeout_s),
            mem_mb=mem_mb,
            out_cap_bytes=out_cap,
            env=BASE_ENV,
        )
        execs += 1
        if exit_code is None:
            exit_code = obs_rz.exit_code
        timed_out = timed_out or obs_rz.timed_out
        output_limit = output_limit or obs_rz.output_limit
        rz_features = _parse_rizin_aflj(
            obs_rz.stdout.decode("utf-8", "replace"), resolved
        )

    if obj_features is not None and rz_features is not None:
        chosen_tool = "objdump+rizin"
        merged = {
            "function_count": max(
                obj_features["function_count"], rz_features["function_count"]
            ),
            "instruction_count": max(
                obj_features["instruction_count"], rz_features["instruction_count"]
            ),
            "branch_count": obj_features["branch_count"] or rz_features["branch_count"],
            "call_count": obj_features["call_count"] or rz_features["call_count"],
            "compare_count": obj_features["compare_count"],
            "immediate_constants": obj_features["immediate_constants"],
            "functions": rz_features["functions"] or obj_features["functions"],
            "snippet": obj_features["snippet"] or rz_features["snippet"],
        }
    elif rz_features is not None:
        chosen_tool = "rizin"
        merged = rz_features
    else:
        chosen_tool = "objdump"
        assert obj_features is not None
        merged = obj_features

    return {
        "evidence_id": evidence_id,
        "available": True,
        "tool": chosen_tool,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "output_limit": output_limit,
        "execs": execs,
        **merged,
    }


def _scrub_re_text(text: str, extra_paths: Sequence[str | Path] = ()) -> str:
    cleaned = text
    for p in extra_paths:
        sp = str(p)
        if sp:
            cleaned = cleaned.replace(sp, "<path>")
        try:
            name = Path(sp).name
            if name and len(name) >= 3:
                cleaned = cleaned.replace(name, "<bin>")
        except OSError:
            pass
    cleaned = cleaned.replace(str(REPO_ROOT), "<repo>")
    safe_lines = [
        ln.strip()
        for ln in cleaned.splitlines()
        if ln.strip() and not _is_sensitive_string(ln.replace("<path>", "").replace("<bin>", "").replace("<repo>", ""))
    ]
    return "\n".join(safe_lines)[:DEEP_RE_MAX_TEXT_CHARS]


def _extract_pseudoc_hints(text: str, extra_paths: Sequence[str | Path] = ()) -> list[str]:
    scrubbed = _scrub_re_text(text, extra_paths=extra_paths)
    hints: list[str] = []
    for ln in scrubbed.splitlines():
        if len(hints) >= DEEP_RE_MAX_HINTS:
            break
        hints.append(ln[:DISASM_MAX_LINE_CHARS])
    return hints


def _ghidra_post_script_path() -> Path:
    return Path(__file__).parent / "ghidra_scripts" / "ExportDecompiledFunctions.java"


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return TOOL_UNAVAILABLE


def _truncate_utf8_text(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    out: list[str] = []
    used = 0
    for char in text:
        size = len(char.encode("utf-8", errors="ignore"))
        if used + size > max_bytes:
            break
        out.append(char)
        used += size
    return "".join(out)


def _code_line_is_sensitive(line: str) -> bool:
    lowered = line.lower()
    if any(target_id in lowered for target_id in TARGET_IDS):
        return True
    if _SOURCE_NAME_RE.search(line):
        return True
    return bool(
        _POSIX_FS_PATH_RE.search(line)
        or _WIN_DRIVE_OR_UNC_RE.search(line)
        or _WIN_BACKSLASH_PATH_RE.search(line)
    )


def _sanitize_code_text(
    text: str,
    *,
    extra_paths: Sequence[str | Path] = (),
) -> str:
    cleaned = str(text).replace("\r\n", "\n").replace("\r", "\n")
    for item in extra_paths:
        raw_path = str(item)
        if raw_path:
            cleaned = cleaned.replace(raw_path, "<path>")
        try:
            name = Path(raw_path).name
        except OSError:
            name = ""
        if name and len(name) >= 3:
            cleaned = cleaned.replace(name, "<bin>")
    cleaned = cleaned.replace(str(REPO_ROOT), "<repo>")
    lines: list[str] = []
    for raw_line in cleaned.splitlines():
        line = "".join(
            char if char == "\t" or (ord(char) >= 32 and ord(char) != 127) else " "
            for char in raw_line
        ).rstrip()
        if _code_line_is_sensitive(line):
            line = "/* redacted */"
        lines.append(line)
    return "\n".join(lines).strip()


def _sanitize_code_single_line(text: Any, *, extra_paths: Sequence[str | Path] = ()) -> str:
    cleaned = _sanitize_code_text(str(text or ""), extra_paths=extra_paths)
    return cleaned.splitlines()[0].strip() if cleaned.splitlines() else ""


def _diagnostic_lines(
    text: str,
    *,
    extra_paths: Sequence[str | Path] = (),
) -> list[str]:
    scrubbed = _scrub_re_text(text, extra_paths=extra_paths)
    out: list[str] = []
    for line in scrubbed.splitlines():
        if line.startswith("DECOMPILE_HINT"):
            continue
        out.append(line[:160])
        if len(out) >= 8:
            break
    return out


def _validate_ghidra_decompiler_output(
    data: Any,
    *,
    extra_paths: Sequence[str | Path] = (),
    max_output_bytes: int = GHIDRA_DECOMPILE_MAX_OUTPUT_BYTES,
) -> tuple[list[dict[str, Any]], int, bool, int] | None:
    if not isinstance(data, dict):
        return None
    if data.get("provenance") != GHIDRA_DECOMPILATION_PROVENANCE:
        return None
    raw_entries = data.get("functions_decompiled")
    if not isinstance(raw_entries, list) or not raw_entries:
        return None

    valid: list[dict[str, Any]] = []
    failed = 0
    truncated = bool(data.get("truncated"))
    output_limit = max(1, int(max_output_bytes))
    cumulative_bytes = 0
    for item in raw_entries:
        if not isinstance(item, dict):
            failed += 1
            continue
        raw_code = item.get("c_code")
        if not isinstance(raw_code, str):
            failed += 1
            continue
        remaining_bytes = output_limit - cumulative_bytes
        if remaining_bytes <= 0:
            truncated = True
            failed += 1
            break
        sanitized_code = _sanitize_code_text(raw_code, extra_paths=extra_paths)
        bounded_code = _truncate_utf8_text(sanitized_code, remaining_bytes).strip()
        if len(bounded_code.encode("utf-8")) < len(sanitized_code.encode("utf-8")):
            truncated = True
        if not bounded_code:
            failed += 1
            continue
        cumulative_bytes += len(bounded_code.encode("utf-8"))
        c_code = bounded_code
        valid.append(
            {
                "name": _sanitize_code_single_line(item.get("name") or "<function>", extra_paths=extra_paths)
                or "<function>",
                "entry": _sanitize_code_single_line(item.get("entry") or "", extra_paths=extra_paths),
                "signature": _sanitize_code_single_line(
                    item.get("signature") or item.get("name") or "<function>",
                    extra_paths=extra_paths,
                )
                or "<function>",
                "c_code": c_code,
            }
        )
    if not valid:
        return None
    total_seen_raw = data.get("total_functions_seen")
    total_seen = int(total_seen_raw) if isinstance(total_seen_raw, int) and not isinstance(total_seen_raw, bool) else len(raw_entries)
    return valid, failed, truncated, max(total_seen, len(raw_entries))


def run_deep_re_preanalysis(
    binary: str | Path,
    *,
    cache_dir: str | Path,
    evidence_id: str,
    allowed_roots: Sequence[str | Path] | None = None,
    limits: ProcessLimits | None = None,
    rizin_bin: str | None = None,
    ghidra_bin: str | None = None,
) -> dict[str, Any]:
    """Run Round-0 deep RE pre-analysis with cache-safe, provenance-strict tools.

    Rizin may contribute structured function/CFG features. Ghidra pseudocode is
    accepted only from the bundled ``ExportDecompiledFunctions`` post-script,
    whose JSON output must carry ``ghidra_decomp_interface`` provenance and at
    least one valid decompiled function. Ghidra stdout is diagnostics only and
    is never treated as pseudocode.
    """
    resolved = resolve_tool_binary(binary, allowed_roots)
    meta = inspect_binary(resolved)
    sha256 = str(meta.get("sha256") or "")
    cache_root = Path(cache_dir)

    tool_paths = _resolve_re_tool_paths()
    rz_exe = rizin_bin if rizin_bin is not None else tool_paths["rizin"][0]
    gh_exe = ghidra_bin if ghidra_bin is not None else tool_paths["ghidra"][0]
    mem_mb = min(EXTERNAL_MEM_MB, limits.mem_mb) if limits is not None else EXTERNAL_MEM_MB
    out_cap = (
        min(DISASM_OUT_CAP, limits.out_cap_bytes)
        if limits is not None
        else DISASM_OUT_CAP
    )
    gh_max_output_bytes = min(GHIDRA_DECOMPILE_MAX_OUTPUT_BYTES, out_cap)
    effective_mem_mb = mem_mb
    process_timeout_s = float(limits.timeout_s) if limits is not None else None
    rizin_timeout_s = (
        min(DEEP_RE_TIMEOUT_S, process_timeout_s)
        if process_timeout_s is not None
        else DEEP_RE_TIMEOUT_S
    )
    ghidra_timeout_s = (
        min(DEEP_RE_GHIDRA_TIMEOUT_S, process_timeout_s)
        if process_timeout_s is not None
        else DEEP_RE_GHIDRA_TIMEOUT_S
    )
    per_function_timeout_s = max(
        1,
        int(
            min(GHIDRA_DECOMPILE_PER_FUNCTION_TIMEOUT_S, process_timeout_s)
            if process_timeout_s is not None
            else GHIDRA_DECOMPILE_PER_FUNCTION_TIMEOUT_S
        ),
    )

    script_path = _ghidra_post_script_path()
    script_exists = script_path.is_file()
    post_script_sha256 = (
        _sha256_file(script_path)
        if script_exists
        else (TOOL_UNAVAILABLE if gh_exe else TOOL_NOT_APPLICABLE)
    )
    selected_tools = sorted(
        tool
        for tool, exe in (("rizin", rz_exe), ("ghidra", gh_exe))
        if exe
    )
    env_identity = deep_re_environment_identity(
        deep_re=True,
        limits=limits,
        selected_tools=selected_tools,
        rizin_exe=rz_exe,
        ghidra_exe=gh_exe,
        timeout_sec=rizin_timeout_s,
        ghidra_timeout_sec=ghidra_timeout_s,
        per_function_timeout_sec=per_function_timeout_s,
        max_functions=GHIDRA_DECOMPILE_MAX_FUNCTIONS,
        max_output_bytes=gh_max_output_bytes,
        mem_mb=effective_mem_mb,
        post_script_sha256=post_script_sha256,
    )
    identity_sha, identity = build_deep_re_cache_identity(
        binary_sha256=sha256,
        rizin_version=str(env_identity.get("rizin_version") or TOOL_UNAVAILABLE),
        ghidra_version=str(env_identity.get("ghidra_version") or TOOL_UNAVAILABLE),
        selected_tools=selected_tools,
        analysis_settings=env_identity.get("analysis_settings") or {},
    )
    cache_file = (
        cache_root / f"deep_re_{sha256[:12]}_{identity_sha[:16]}.json"
        if sha256
        else cache_root / f"deep_re_{identity_sha[:16]}.json"
    )

    if cache_file.is_file():
        try:
            cached_payload = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached_payload = None
        if is_cache_hit(cached_payload, expected_identity=identity, expected_sha=identity_sha):
            assert isinstance(cached_payload, dict)
            return {
                **cached_payload,
                "evidence_id": evidence_id,
                "cached": True,
                "execs": 0,
                "external_execs": 0,
            }

    tools_used: list[str] = []
    total_execs = 0
    functions: list[dict[str, Any]] = []
    immediate_constants: list[str] = []
    disasm_snippet_hints: list[str] = []
    cfg_summary: dict[str, int] = {
        "function_count": 0,
        "instruction_count": 0,
        "branch_count": 0,
        "call_count": 0,
        "compare_count": 0,
    }

    rizin_success = False
    rizin_status = "not_selected"
    if rz_exe:
        rizin_status = "error"
        try:
            obs_rz = run_observed(
                [str(rz_exe), "-2", "-q", "-c", "aaa; aflj", str(resolved)],
                b"",
                timeout_s=rizin_timeout_s,
                mem_mb=mem_mb,
                out_cap_bytes=out_cap,
                env=BASE_ENV,
            )
        except subprocess.TimeoutExpired:
            total_execs += 1
            rizin_status = "timeout"
            obs_rz = None
        except (ContainmentError, OSError):
            total_execs += 1
            rizin_status = "error"
            obs_rz = None
        if obs_rz is not None:
            total_execs += 1
            if obs_rz.timed_out:
                rizin_status = "timeout"
            elif obs_rz.output_limit:
                rizin_status = "output_limit"
            elif obs_rz.exit_code != 0:
                rizin_status = "error"
            else:
                rz_text = obs_rz.stdout.decode("utf-8", "replace")
                try:
                    parsed_rz = json.loads(rz_text.strip() or "")
                except ValueError:
                    parsed_rz = None
                if not isinstance(parsed_rz, list):
                    rizin_status = "error"
                else:
                    rizin_success = True
                    rizin_status = "ok"
                    tools_used.append("rizin")
                    rz_parsed = _parse_rizin_aflj(rz_text, resolved)
                    functions = list(rz_parsed.get("functions") or [])
                    cfg_summary["function_count"] = int(rz_parsed.get("function_count") or 0)
                    cfg_summary["instruction_count"] = int(rz_parsed.get("instruction_count") or 0)
                    cfg_summary["branch_count"] = int(rz_parsed.get("branch_count") or 0)
                    cfg_summary["call_count"] = int(rz_parsed.get("call_count") or 0)
                    disasm_snippet_hints.extend(list(rz_parsed.get("snippet") or [])[:8])

    ghidra_metadata: dict[str, Any] = {
        "status": "not_selected" if not gh_exe else "pending",
        "exit_code": None,
        "timed_out": False,
        "output_limit": False,
        "script_sha256": post_script_sha256,
        "functions_total": 0,
        "functions_emitted": 0,
        "functions_failed": 0,
        "truncated": False,
        "diagnostics": [],
    }
    decompiled_functions: list[dict[str, Any]] = []
    pseudocode_extracted = False
    pseudocode_provenance: str | None = None
    ghidra_success = False
    ghidra_cache_success = False

    if gh_exe:
        if not script_exists:
            ghidra_metadata["status"] = "script_missing"
        else:
            cache_root.mkdir(parents=True, exist_ok=True)
            tmp_root = cache_root / "ghidra_tmp"
            proj_dir = tmp_root / f"proj_{sha256[:12] or identity_sha[:12]}"
            out_json = tmp_root / f"decompile_{sha256[:12] or identity_sha[:12]}.json"
            proj_dir.mkdir(parents=True, exist_ok=True)
            extra_paths = (resolved, proj_dir, cache_root, tmp_root)
            argv = [
                str(gh_exe),
                str(proj_dir),
                f"rx_{sha256[:12] or identity_sha[:12]}",
                "-import",
                str(resolved),
                "-postScript",
                "ExportDecompiledFunctions.java",
                str(out_json),
                str(GHIDRA_DECOMPILE_MAX_FUNCTIONS),
                str(gh_max_output_bytes),
                str(per_function_timeout_s),
                "-scriptPath",
                str(script_path.parent),
                "-deleteProject",
            ]
            obs_gh: Observation | None = None
            try:
                try:
                    obs_gh = run_observed(
                        argv,
                        b"",
                        timeout_s=ghidra_timeout_s,
                        mem_mb=mem_mb,
                        out_cap_bytes=out_cap,
                        env=BASE_ENV,
                    )
                    total_execs += 1
                except subprocess.TimeoutExpired:
                    total_execs += 1
                    ghidra_metadata.update(
                        {
                            "status": "timeout",
                            "timed_out": True,
                            "diagnostics": ["subprocess timeout"],
                        }
                    )
                except (ContainmentError, OSError) as exc:
                    total_execs += 1
                    ghidra_metadata.update(
                        {
                            "status": "error",
                            "diagnostics": [f"{type(exc).__name__}: ghidra invocation failed"],
                        }
                    )

                if obs_gh is not None:
                    ghidra_metadata["exit_code"] = obs_gh.exit_code
                    ghidra_metadata["timed_out"] = bool(obs_gh.timed_out)
                    ghidra_metadata["output_limit"] = bool(obs_gh.output_limit)
                    stdout_text = obs_gh.stdout.decode("utf-8", "replace")
                    stderr_text = obs_gh.stderr.decode("utf-8", "replace")
                    ghidra_metadata["diagnostics"] = _diagnostic_lines(
                        f"{stderr_text}\n{stdout_text}",
                        extra_paths=extra_paths,
                    )
                    if obs_gh.timed_out:
                        ghidra_metadata["status"] = "timeout"
                    elif obs_gh.output_limit:
                        ghidra_metadata["status"] = "output_limit"
                    elif obs_gh.exit_code != 0:
                        ghidra_metadata["status"] = "error"
                    elif not out_json.is_file():
                        ghidra_metadata["status"] = "empty_decompiler_output"
                    else:
                        try:
                            decompile_data = json.loads(out_json.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            decompile_data = None
                        validated = _validate_ghidra_decompiler_output(
                            decompile_data,
                            extra_paths=extra_paths,
                            max_output_bytes=gh_max_output_bytes,
                        )
                        if validated is None:
                            ghidra_metadata["status"] = "empty_decompiler_output"
                        else:
                            valid_entries, failed_count, output_truncated, total_seen = validated
                            decompiled_functions = valid_entries
                            pseudocode_extracted = True
                            pseudocode_provenance = GHIDRA_DECOMPILATION_PROVENANCE
                            ghidra_success = True
                            ghidra_cache_success = failed_count == 0 and not output_truncated
                            ghidra_metadata.update(
                                {
                                    "status": "ok" if ghidra_cache_success else "partial",
                                    "functions_total": total_seen,
                                    "functions_emitted": len(valid_entries),
                                    "functions_failed": failed_count,
                                    "truncated": bool(output_truncated),
                                }
                            )
                            if "ghidra" not in tools_used:
                                tools_used.append("ghidra")
            finally:
                shutil.rmtree(proj_dir, ignore_errors=True)
                try:
                    out_json.unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    tmp_root.rmdir()
                except OSError:
                    pass

    fallback_available = False
    if not tools_used and tool_paths["objdump"][0] is not None:
        dis = inspect_disassembly(
            resolved,
            evidence_id=f"{evidence_id}:objdump",
            allowed_roots=allowed_roots,
            limits=limits,
            prefer_rizin=False,
        )
        if dis.get("available"):
            fallback_available = True
            tools_used.append(str(dis.get("tool") or "objdump"))
            total_execs += int(dis.get("execs") or 0)
            if not functions:
                functions = list(dis.get("functions") or [])
            immediate_constants = list(dis.get("immediate_constants") or [])
            cfg_summary = {
                "function_count": int(dis.get("function_count") or 0),
                "instruction_count": int(dis.get("instruction_count") or 0),
                "branch_count": int(dis.get("branch_count") or 0),
                "call_count": int(dis.get("call_count") or 0),
                "compare_count": int(dis.get("compare_count") or 0),
            }
            disasm_snippet_hints = list(dis.get("snippet") or [])[:8]

    pseudoc_hints: list[str] = []
    if pseudocode_extracted:
        for entry in decompiled_functions:
            for raw_line in str(entry.get("c_code") or "").splitlines():
                line = raw_line.strip()
                if not line or _code_line_is_sensitive(line):
                    continue
                pseudoc_hints.append(line[:DISASM_MAX_LINE_CHARS])
                if len(pseudoc_hints) >= DEEP_RE_MAX_HINTS:
                    break
            if len(pseudoc_hints) >= DEEP_RE_MAX_HINTS:
                break

    selected_successes: list[bool] = []
    if "rizin" in selected_tools:
        selected_successes.append(rizin_success)
    if "ghidra" in selected_tools:
        selected_successes.append(ghidra_success)
    ok = bool(selected_tools) and all(selected_successes)
    cache_ok = bool(
        selected_tools
        and all(selected_successes)
        and ("ghidra" not in selected_tools or (pseudocode_extracted and ghidra_cache_success))
        and ghidra_metadata.get("status") not in ("timeout", "output_limit", "error")
        and not bool(ghidra_metadata.get("truncated"))
    )
    available = bool(tools_used or fallback_available)

    if cache_ok:
        overall_status = "ok"
    elif gh_exe and str(ghidra_metadata.get("status")) == "partial":
        overall_status = "partial"
    elif gh_exe and not ghidra_success:
        overall_status = str(ghidra_metadata.get("status") or "empty_decompiler_output")
    elif selected_tools and not rizin_success and "rizin" in selected_tools:
        overall_status = rizin_status
    elif fallback_available:
        overall_status = "fallback_only"
    elif selected_tools:
        overall_status = "error"
    else:
        overall_status = "unavailable"

    payload: dict[str, Any] = {
        "version": TOOL_AGENTS_VERSION,
        "evidence_id": evidence_id,
        "binary_sha256": sha256,
        "format": meta.get("format"),
        "arch": meta.get("arch"),
        "cached": False,
        "tools_used": tools_used,
        "available": available,
        "ok": ok,
        "status": overall_status,
        "execs": total_execs,
        "external_execs": total_execs,
        "cfg_summary": cfg_summary,
        "functions": functions[:DEEP_RE_MAX_FUNCTIONS],
        "immediate_constants": immediate_constants[:DISASM_MAX_CONSTANTS],
        "pseudoc_hints": pseudoc_hints[:DEEP_RE_MAX_HINTS],
        "disasm_snippet_hints": disasm_snippet_hints[:DISASM_MAX_SNIPPET_LINES],
        "cache_schema_version": DEEP_RE_CACHE_SCHEMA_VERSION,
        "cache_identity": identity,
        "cache_sha256": identity_sha,
        "cache_ok": cache_ok,
        "tool_versions": {
            "rizin": env_identity.get("rizin_version", TOOL_UNAVAILABLE),
            "ghidra": env_identity.get("ghidra_version", TOOL_UNAVAILABLE),
        },
        "selected_tools": list(env_identity.get("selected_tools") or selected_tools),
        "analysis_settings": env_identity.get("analysis_settings") or {},
        "post_script_sha256": post_script_sha256,
        "ghidra_analysis_metadata": ghidra_metadata,
        "decompiled_functions": decompiled_functions,
        "pseudocode_extracted": pseudocode_extracted,
        "provenance": pseudocode_provenance,
        "pseudocode_provenance": pseudocode_provenance,
    }

    if cache_ok and sha256:
        try:
            cache_root.mkdir(parents=True, exist_ok=True)
            tmp_file = cache_file.with_name(f".{cache_file.name}.tmp")
            tmp_file.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            tmp_file.replace(cache_file)
        except OSError as exc:
            payload["cache_write_error"] = type(exc).__name__
    return payload

def inspect_static(
    binary: str | Path,
    *,
    evidence_id: str,
    allowed_roots: Sequence[str | Path] | None = None,
    use_external: bool = False,
    include_disassembly: bool = True,
    limits: ProcessLimits | None = None,
    max_read_bytes: int = STATIC_MAX_READ_BYTES,
) -> dict[str, Any]:
    """Structural, path-free facts about one compiled binary."""
    if max_read_bytes <= 0:
        raise ValueError("max_read_bytes must be positive")
    resolved = resolve_tool_binary(binary, allowed_roots)
    meta = inspect_binary(resolved)
    try:
        with resolved.open("rb") as fh:
            data = fh.read(max_read_bytes)
    except OSError as exc:
        data = b""
        meta = {**meta, "error": meta.get("error") or f"unreadable: {type(exc).__name__}"}
    size_bytes = meta.get("size_bytes")
    read_truncated = bool(isinstance(size_bytes, int) and size_bytes > len(data))
    strings, total, redacted = extract_strings(data)
    re_caps = discover_re_tools()
    ext = _external_probe(resolved, limits=limits) if use_external else None
    disasm = (
        inspect_disassembly(
            resolved,
            evidence_id=f"{evidence_id}:disasm",
            allowed_roots=allowed_roots,
            limits=limits,
        )
        if (use_external and include_disassembly)
        else None
    )
    ext_execs = (int(ext["execs"]) if ext is not None else 0) + (
        int(disasm["execs"]) if disasm is not None else 0
    )
    facts: dict[str, Any] = {
        "tool": TOOL_STATIC,
        "version": TOOL_AGENTS_VERSION,
        "evidence_id": evidence_id,
        "binary_sha256": meta.get("sha256"),
        "format": meta.get("format"),
        "arch": meta.get("arch"),
        "size_bytes": size_bytes,
        "bytes_inspected": len(data),
        "max_read_bytes": max_read_bytes,
        "read_truncated": read_truncated,
        "stripped": meta.get("stripped"),
        "error": meta.get("error"),
        "sections": section_names(data),
        "entropy_bits_per_byte": byte_entropy(data),
        "strings": strings,
        "strings_total": total,
        "strings_redacted": redacted,
        "re_capabilities": re_caps,
        "external": ext,
        "disassembly": disasm,
        "external_execs": ext_execs,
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


def generate_fuzz_probes(
    seeds: Sequence[bytes] = (),
    *,
    target_hint: str = "",
    step_index: int = 0,
    seed: int = 0,
    k: int = 8,
    exclude: Iterable[bytes] = (),
    max_input_bytes: int = FUZZ_MAX_INPUT_BYTES,
) -> list[tuple[bytes, str]]:
    """Deterministic seeded black-box mutation fuzzer.

    Produces up to ``k`` deduplicated ``(input_bytes, selection_reason)`` pairs
    seeded solely from ``(target_hint, step_index, seed)`` and existing runtime
    seeds/counterexamples, ready to execute strictly via ``run_probes()`` ->
    ``observe.run_observed()``.
    """
    if k <= 0:
        return []
    cap = max(1, min(FUZZ_MAX_INPUT_BYTES, int(max_input_bytes)))
    digest = hashlib.sha256(
        f"reconx-fuzz-v1:{target_hint}:{step_index}:{seed}".encode()
    ).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))

    excluded = set(exclude)
    base_seeds = [s[:cap] for s in dict.fromkeys(seeds) if s]
    if not base_seeds:
        base_seeds = [b"A", b"\x01\x02\x03\x04", b"key=val\n"]

    boundary_bucket: list[tuple[bytes, str]] = [
        (b"", "fuzz_boundary_empty"),
        (b"\x00", "fuzz_boundary_int"),
        (b"\xff", "fuzz_boundary_int"),
        (b"\x7f", "fuzz_boundary_int"),
        (b"\x80", "fuzz_boundary_int"),
        (b"\x00\x00\x00\x00", "fuzz_boundary_int"),
        (b"\xff\xff\xff\xff", "fuzz_boundary_int"),
        (b"\x7f\xff\xff\xff", "fuzz_boundary_int"),
        (b"\x80\x00\x00\x00", "fuzz_boundary_int"),
        (b"\x00\x10A", "fuzz_length_mismatch"),
        (b"\xff\x00AB", "fuzz_length_mismatch"),
        (b"\x00\x00PAYLOAD", "fuzz_length_mismatch"),
    ]
    rng.shuffle(boundary_bucket)

    length_bucket: list[tuple[bytes, str]] = []
    for s in base_seeds[:8]:
        if len(s) >= 2:
            # Truncated frame & oversized length-header mutations
            length_bucket.append((s[: max(1, len(s) // 2)], "fuzz_truncation"))
            length_bucket.append((b"\xff" + s[1:], "fuzz_length_mismatch"))
            length_bucket.append((b"\x7f\xff" + s[2:], "fuzz_length_mismatch"))
            length_bucket.append((b"\x80\x00" + s[2:], "fuzz_length_mismatch"))
            claimed = min(255, len(s) + 19)
            length_bucket.append((bytes([claimed]) + s[1:], "fuzz_length_mismatch"))
        length_bucket.append(((s * 4)[:cap], "fuzz_oversized_repeat"))
    rng.shuffle(length_bucket)

    delim_bucket: list[tuple[bytes, str]] = [
        (b"=\n", "fuzz_delimiter_kv"),
        (b"k=\n", "fuzz_delimiter_kv"),
        (b"=v\n", "fuzz_delimiter_kv"),
        (b"k=v\r\nk2=v2\n", "fuzz_delimiter_kv"),
        (b"  \t k \t = \t v \t \n", "fuzz_delimiter_kv"),
        (b"k=v\\n\\\\\\t\n", "fuzz_delimiter_kv"),
        (b"k=v\x00trailing\n", "fuzz_delimiter_kv"),
        (b"dup=1\ndup=2\n", "fuzz_delimiter_kv"),
    ]
    for s in base_seeds[:6]:
        mid = len(s) // 2
        for token in (b"=", b"\n", b"\r\n", b"\\", b"\x00", b"\t"):
            delim_bucket.append(((s[:mid] + token + s[mid:])[:cap], "fuzz_delimiter_kv"))
    rng.shuffle(delim_bucket)

    bitflip_bucket: list[tuple[bytes, str]] = []
    boundary_bytes = (0x00, 0x0A, 0x0D, 0x1A, 0x7F, 0x80, 0xFF)
    for s in base_seeds[:8]:
        buf = bytearray(s)
        if not buf:
            continue
        for _ in range(4):
            pos = rng.randrange(len(buf))
            bit = 1 << rng.randrange(8)
            mutated = bytearray(buf)
            mutated[pos] ^= bit
            bitflip_bucket.append((bytes(mutated), "fuzz_bit_flip"))

            pos2 = rng.randrange(len(buf))
            bval = boundary_bytes[rng.randrange(len(boundary_bytes))]
            mutated2 = bytearray(buf)
            mutated2[pos2] = bval
            bitflip_bucket.append((bytes(mutated2), "fuzz_byte_boundary"))
    rng.shuffle(bitflip_bucket)

    # Interleave across all four mutation families so small k always covers
    # bit/byte flips, boundary/length mismatches, and delimiter/KV edge cases.
    buckets = [bitflip_bucket, length_bucket, boundary_bucket, delim_bucket]
    chosen: list[tuple[bytes, str]] = []
    seen = set(excluded)
    max_len = max((len(b) for b in buckets), default=0)
    for idx in range(max_len):
        for bucket in buckets:
            if idx >= len(bucket):
                continue
            cand, reason = bucket[idx]
            cand = cand[:cap]
            if cand in seen:
                continue
            seen.add(cand)
            chosen.append((cand, reason))
            if len(chosen) >= k:
                return chosen
    return chosen


def select_probe_inputs(
    pool: Sequence[bytes],
    *,
    exclude: Iterable[bytes] = (),
    k: int,
    focus: Sequence[bytes] = (),
    allow_mutations: bool = False,
    mutation_seeds: Sequence[bytes] = (),
    target_hint: str = "",
    step_index: int = 0,
    seed: int = 0,
) -> list[tuple[bytes, str]]:
    """Deterministic targeted probe selection from a runner-visible pool.

    Priority: focus inputs (e.g. tournament discriminators), shortest input,
    longest input, first input per distinct leading byte, then pool order.
    By default (``allow_mutations=False``), only inputs present in ``pool`` are
    ever returned, keeping held-out split isolation by construction.  When
    ``allow_mutations=True`` and ``pool`` has fewer than ``k`` remaining
    unprobed inputs, deterministic seeded mutation probes fill the remainder.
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

    result = list(chosen.items())
    if allow_mutations and len(result) < k:
        seed_basis = list(mutation_seeds) if mutation_seeds else list(dict.fromkeys(pool))
        fuzzed = generate_fuzz_probes(
            seed_basis,
            target_hint=target_hint,
            step_index=step_index,
            seed=seed,
            k=k - len(result),
            exclude=excluded | set(chosen),
        )
        result.extend(fuzzed)
    return result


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
