"""Target registry, native build (compile + strip), and oracle wrapper.

Reference sources live in targets/*.c and are NEVER exposed to any model role:
they are not read by prompt builders, and tests assert non-leakage.
"""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

from .config import ProcessLimits
from .observe import (
    BASE_ENV,
    EXE_SUFFIX,
    Observation,
    ensure_win32_binmode_obj,
    run_observed,
    sanitize_infra_diagnostic,
)

TARGET_IDS = ("pktdec", "binint", "rld", "cksum", "kvparse")
REPO_ROOT = Path(__file__).resolve().parents[2]
TARGET_SRC_DIR = REPO_ROOT / "targets"
DEFAULT_BIN_DIR = REPO_ROOT / "build" / "bin"


def find_compiler() -> str | None:
    for name in ("cc", "gcc", "clang"):
        p = shutil.which(name)
        if p:
            return p
    return None


class NativeBuildError(RuntimeError):
    pass


BINARY_FORMATS = ("ELF", "PE/COFF", "unknown")

_ELF_MACHINES: dict[int, str] = {
    0x0003: "x86",
    0x0008: "mips",
    0x0014: "ppc",
    0x0015: "ppc64",
    0x0016: "s390x",
    0x0028: "arm",
    0x003E: "x86_64",
    0x00B7: "arm64",
}

_PE_MACHINES: dict[int, str] = {
    0x014C: "x86",
    0x01C0: "arm",
    0x01C2: "arm",
    0x01C4: "arm",
    0x5032: "riscv32",
    0x5064: "riscv64",
    0x8664: "x86_64",
    0xAA64: "arm64",
}

_ELF_SHT_SYMTAB = 2


def _inspect_elf(data: bytes) -> tuple[str, str, bool, str | None]:
    """Parse ELF32/ELF64 header and section table (pure stdlib, fail-closed)."""
    if len(data) < 16:
        return "unknown", "unknown", False, "truncated ELF identification header (< 16 bytes)"
    ei_class = data[4]
    ei_data = data[5]
    if ei_class not in (1, 2):
        return "unknown", "unknown", False, f"invalid ELF EI_CLASS: {ei_class}"
    if ei_data not in (1, 2):
        return "unknown", "unknown", False, f"invalid ELF EI_DATA: {ei_data}"
    endian = "<" if ei_data == 1 else ">"
    min_hdr = 64 if ei_class == 2 else 52
    if len(data) < min_hdr:
        return "unknown", "unknown", False, f"truncated ELF header ({len(data)} < {min_hdr} bytes)"

    e_machine = struct.unpack_from(f"{endian}H", data, 18)[0]
    if e_machine == 0x00F3:
        arch = "riscv64" if ei_class == 2 else "riscv32"
    else:
        arch = _ELF_MACHINES.get(e_machine, f"0x{e_machine:04x}")

    if ei_class == 2:
        e_shoff = struct.unpack_from(f"{endian}Q", data, 40)[0]
        e_shentsize, e_shnum, _shstr = struct.unpack_from(f"{endian}HHH", data, 58)
        min_shent = 64
    else:
        e_shoff = struct.unpack_from(f"{endian}I", data, 32)[0]
        e_shentsize, e_shnum, _shstr = struct.unpack_from(f"{endian}HHH", data, 46)
        min_shent = 40

    if e_shoff == 0 and e_shnum == 0:
        return "ELF", arch, True, None
    if e_shoff == 0 and e_shnum > 0:
        return "unknown", "unknown", False, "corrupt ELF header (e_shoff=0 with e_shnum>0)"
    if e_shentsize < min_shent:
        return (
            "unknown",
            "unknown",
            False,
            f"invalid ELF section header size ({e_shentsize} < {min_shent})",
        )
    if e_shnum == 0:
        if e_shoff + e_shentsize > len(data):
            return "unknown", "unknown", False, "truncated ELF extended section header 0"
        if ei_class == 2:
            e_shnum = struct.unpack_from(f"{endian}Q", data, e_shoff + 32)[0]
        else:
            e_shnum = struct.unpack_from(f"{endian}I", data, e_shoff + 20)[0]
    if e_shoff + e_shentsize * e_shnum > len(data):
        return "unknown", "unknown", False, "truncated or out-of-bounds ELF section header table"

    has_symtab = False
    for idx in range(e_shnum):
        sh_type = struct.unpack_from(
            f"{endian}I", data, e_shoff + idx * e_shentsize + 4
        )[0]
        if sh_type == _ELF_SHT_SYMTAB:
            has_symtab = True
            break
    return "ELF", arch, not has_symtab, None


def _inspect_pe(data: bytes) -> tuple[str, str, bool, str | None]:
    """Parse PE/COFF DOS stub, PE signature, and COFF header (pure stdlib, fail-closed)."""
    if len(data) < 64:
        return "unknown", "unknown", False, "truncated MZ header (< 64 bytes)"
    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if e_lfanew < 4 or e_lfanew + 24 > len(data):
        return "unknown", "unknown", False, "MZ header e_lfanew out of bounds"
    if data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        return "unknown", "unknown", False, "missing PE\\0\\0 signature"

    (
        machine,
        num_sections,
        _timestamp,
        ptr_symtab,
        num_symbols,
        size_opt_hdr,
        _characteristics,
    ) = struct.unpack_from("<HHIIIHH", data, e_lfanew + 4)

    sec_off = e_lfanew + 24 + size_opt_hdr
    if sec_off + num_sections * 40 > len(data):
        return "unknown", "unknown", False, "truncated PE optional header or section table"

    arch = _PE_MACHINES.get(machine, f"0x{machine:04x}")
    has_debug_section = False
    for idx in range(num_sections):
        raw_name = data[sec_off + idx * 40 : sec_off + idx * 40 + 8].rstrip(b"\x00")
        if raw_name.startswith(b".debug"):
            has_debug_section = True
            break

    has_symbols = (ptr_symtab != 0) or (num_symbols != 0) or has_debug_section
    return "PE/COFF", arch, not has_symbols, None


def inspect_binary(
    path: str | Path, *, stripped_hint: bool | None = None
) -> dict[str, Any]:
    """Deterministic, pure-stdlib binary metadata extractor (no external tools).

    Returns ``{"path", "format", "arch", "size_bytes", "stripped", "sha256", "error"}``.
    Never raises on missing, unreadable, truncated, or corrupt payloads.
    """
    p = Path(path)
    try:
        if not p.exists():
            return {
                "path": str(p),
                "format": "unknown",
                "arch": "unknown",
                "size_bytes": 0,
                "stripped": False,
                "sha256": None,
                "error": "binary file does not exist",
            }
        if not p.is_file():
            return {
                "path": str(p),
                "format": "unknown",
                "arch": "unknown",
                "size_bytes": 0,
                "stripped": False,
                "sha256": None,
                "error": "path is not a regular file",
            }
        size_bytes = p.stat().st_size
        data = p.read_bytes()
    except OSError as exc:
        return {
            "path": str(p),
            "format": "unknown",
            "arch": "unknown",
            "size_bytes": 0,
            "stripped": False,
            "sha256": None,
            "error": f"unreadable binary: {type(exc).__name__}",
        }

    sha256 = hashlib.sha256(data).hexdigest()
    if not data:
        return {
            "path": str(p),
            "format": "unknown",
            "arch": "unknown",
            "size_bytes": size_bytes,
            "stripped": False,
            "sha256": sha256,
            "error": "empty binary file",
        }

    try:
        if data[:4] == b"\x7fELF":
            fmt, arch, header_stripped, err = _inspect_elf(data)
        elif data[:2] == b"MZ":
            fmt, arch, header_stripped, err = _inspect_pe(data)
        else:
            fmt, arch, header_stripped, err = (
                "unknown",
                "unknown",
                False,
                "unrecognized binary magic",
            )
    except struct.error as exc:
        fmt, arch, header_stripped, err = (
            "unknown",
            "unknown",
            False,
            f"corrupt binary header: {exc}",
        )

    if err is not None or fmt == "unknown":
        stripped = False
    elif stripped_hint is not None:
        stripped = bool(stripped_hint) and header_stripped
    else:
        stripped = header_stripped

    return {
        "path": str(p),
        "format": fmt,
        "arch": arch,
        "size_bytes": size_bytes,
        "stripped": stripped,
        "sha256": sha256,
        "error": err,
    }


def build_targets(bin_dir: Path | None = None, strip_symbols: bool = True) -> dict[str, dict]:
    """Compile every target to a native executable and strip it when possible.

    Returns {target_id: {"path": ..., "format": ..., "arch": ...,
    "size_bytes": int, "stripped": bool, "sha256": ...}}.
    Raises NativeBuildError if no compiler exists (never substitutes a mock).
    """
    compiler = find_compiler()
    if compiler is None:
        raise NativeBuildError(
            "no C compiler (cc/gcc/clang) found; the native-binary experiment "
            "cannot be completed on this machine"
        )
    bin_dir = Path(bin_dir or DEFAULT_BIN_DIR)
    bin_dir.mkdir(parents=True, exist_ok=True)
    strip = shutil.which("strip") if strip_symbols else None
    shim_args: list[str] = []
    if sys.platform == "win32":
        try:
            shim_args = [str(ensure_win32_binmode_obj(compiler))]
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            detail = sanitize_infra_diagnostic(str(exc))
            raise NativeBuildError(
                f"Win32 binary-mode shim build failed: {detail}"
            ) from exc
    info: dict[str, dict] = {}
    for tid in TARGET_IDS:
        src = TARGET_SRC_DIR / f"{tid}.c"
        if not src.exists():
            raise NativeBuildError(f"missing target source: {src}")
        if sys.platform == "win32":
            stale_elf = bin_dir / tid
            if stale_elf.is_file():
                stale_elf.unlink()
        out = bin_dir / f"{tid}{EXE_SUFFIX}"
        proc = subprocess.run(
            [compiler, "-O2", "-o", str(out), str(src), *shim_args],
            capture_output=True,
            env=BASE_ENV,
            check=False,
        )
        if proc.returncode != 0:
            raise NativeBuildError(f"compile failed for {tid}: {proc.stderr.decode(errors='replace')}")
        stripped = False
        if strip:
            r = subprocess.run(
                [strip, "--strip-all", str(out)],
                capture_output=True,
                env=BASE_ENV,
                check=False,
            )
            stripped = r.returncode == 0
        meta = inspect_binary(out, stripped_hint=stripped)
        if meta["error"] is not None or meta["format"] == "unknown":
            raise NativeBuildError(
                f"built binary for {tid} failed metadata inspection: {meta['error']}"
            )
        info[tid] = {
            "path": str(out),
            "format": meta["format"],
            "arch": meta["arch"],
            "size_bytes": meta["size_bytes"],
            "stripped": meta["stripped"],
            "sha256": meta["sha256"],
        }
    return info


class TargetOracle:
    """Wraps the original binary B. The only source of oracle observations."""

    def __init__(self, target_id: str, binary: str | Path, limits: ProcessLimits):
        self.target_id = target_id
        self.binary = str(binary)
        self.limits = limits
        self.exec_count = 0
        self._cache: dict[bytes, Observation] = {}

    def observe(self, stdin_bytes: bytes, *, use_cache: bool = True,
                timeout: float | None = None, mem_mb: int | None = None,
                out_cap: int | None = None) -> Observation:
        if use_cache and stdin_bytes in self._cache:
            return self._cache[stdin_bytes]
        obs = run_observed(
            [self.binary],
            stdin_bytes,
            timeout_s=timeout if timeout is not None else self.limits.timeout_s,
            mem_mb=mem_mb if mem_mb is not None else self.limits.mem_mb,
            out_cap_bytes=out_cap if out_cap is not None else self.limits.out_cap_bytes,
            env=BASE_ENV,
        )
        self.exec_count += 1
        if use_cache:
            self._cache[stdin_bytes] = obs
        return obs


def load_oracle(target_id: str, limits: ProcessLimits, bin_dir: Path | None = None) -> TargetOracle:
    bin_dir = Path(bin_dir or DEFAULT_BIN_DIR)
    path = bin_dir / f"{target_id}{EXE_SUFFIX}"
    if not path.exists():
        raise NativeBuildError(f"target binary not built: {path} (run `python -m reconx build`)")
    return TargetOracle(target_id, path, limits)
