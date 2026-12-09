"""Target registry, native build (compile + strip), and oracle wrapper.

Reference sources live in targets/*.c and are NEVER exposed to any model role:
they are not read by prompt builders, and tests assert non-leakage.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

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


def build_targets(bin_dir: Path | None = None, strip_symbols: bool = True) -> dict[str, dict]:
    """Compile every target to a native executable and strip it when possible.

    Returns {target_id: {"path":..., "stripped": bool, "sha256": ...}}.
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
            capture_output=True, env=BASE_ENV,
        )
        if proc.returncode != 0:
            raise NativeBuildError(f"compile failed for {tid}: {proc.stderr.decode(errors='replace')}")
        stripped = False
        if strip:
            r = subprocess.run([strip, "--strip-all", str(out)], capture_output=True, env=BASE_ENV)
            stripped = r.returncode == 0
        info[tid] = {
            "path": str(out),
            "stripped": stripped,
            "sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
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
