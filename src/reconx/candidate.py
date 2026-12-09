"""Candidate extraction, compilation and execution."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import ProcessLimits
from .observe import (
    BASE_ENV,
    EXE_SUFFIX,
    Observation,
    compile_failed_observation,
    ensure_win32_binmode_obj,
    run_observed,
    sanitize_infra_diagnostic,
)

_FENCE_RE = re.compile(r"```(?:c|C|cpp)?\s*\n(.*?)```", re.DOTALL)
_IS_WIN32 = sys.platform == "win32"


def extract_c_source(text: str) -> str | None:
    """Extract the program from a model reply (last fenced block wins)."""
    if not text:
        return None
    blocks = _FENCE_RE.findall(text)
    for block in reversed(blocks):
        if "#include" in block or "int main" in block:
            return block.strip("\n") + "\n"
    if blocks:
        return blocks[-1].strip("\n") + "\n"
    if "#include" in text and "int main" in text:
        start = text.find("#include")
        return text[start:] + ("" if text.endswith("\n") else "\n")
    return None


@dataclass
class Candidate:
    source: str
    ok: bool
    binary: Path | None
    compile_stderr: str
    compile_attempts: int = 1
    # Actual compiler exit status (Fix B: compile-failure events must carry
    # the real exit code). Additive only; defaults preserve every existing
    # construction site.
    compiler_exit: int | None = None
    # True when compilation failed due to harness/toolchain infrastructure
    # (e.g., Win32 binary-mode shim or missing compiler) rather than candidate C code.
    infra_error: bool = False
    failure_kind: str | None = None

    @property
    def broken(self) -> bool:
        return not self.ok or self.binary is None


def compile_candidate(source: str, workdir: Path, name: str = "cand",
                      cc: str = "gcc", timeout: float = 30.0) -> Candidate:
    """Compile a candidate. Never raises on compile failure."""
    # The compiler runs with cwd=workdir, so the source/output paths it
    # receives must be absolute: with a relative workdir (e.g. a relative
    # --runs-root) gcc would otherwise resolve the source against workdir
    # and die with "No such file or directory" without ever seeing the code.
    workdir = Path(workdir).resolve()
    try:
        workdir.mkdir(parents=True, exist_ok=True)
        src = workdir / f"{name}.c"
        out = workdir / f"{name}{EXE_SUFFIX}"
        src.write_text(source, encoding="utf-8", errors="surrogateescape")
    except OSError as exc:
        detail = sanitize_infra_diagnostic(str(exc))
        return Candidate(
            source,
            False,
            None,
            f"harness infrastructure failure (workdir_io): {detail}",
            infra_error=True,
            failure_kind="infrastructure",
        )

    shim_args: list[str] = []
    if _IS_WIN32:
        try:
            shim_args = [str(ensure_win32_binmode_obj(cc, timeout=timeout))]
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            detail = sanitize_infra_diagnostic(str(exc))
            return Candidate(
                source,
                False,
                None,
                f"harness infrastructure failure (win32_binmode_shim): {detail}",
                infra_error=True,
                failure_kind="infrastructure",
            )

    cmd = [cc, "-O1", "-std=c11", "-o", str(out), str(src), *shim_args]
    try:
        proc = subprocess.run(
            cmd, capture_output=True,
            timeout=timeout, cwd=str(workdir), env=BASE_ENV, check=False,
        )
    except subprocess.TimeoutExpired:
        return Candidate(
            source,
            False,
            None,
            "compile timed out",
            failure_kind="compile_timeout",
        )
    except OSError as exc:
        detail = sanitize_infra_diagnostic(str(exc))
        return Candidate(
            source,
            False,
            None,
            f"compiler unavailable: {detail}",
            infra_error=True,
            failure_kind="infrastructure",
        )
    stderr = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        return Candidate(
            source,
            False,
            None,
            stderr or f"compiler exited {proc.returncode}",
            compiler_exit=proc.returncode,
            infra_error=False,
            failure_kind="compile_error",
        )
    return Candidate(source, True, out, stderr, compiler_exit=0, failure_kind=None)


def candidate_observe(candidate: Candidate, input_bytes: bytes,
                      limits: ProcessLimits, cwd: str | None = None) -> Observation:
    """Execute a candidate under the same bounded-observation protocol as the
    oracle (same timeout/rlimits/output cap conventions)."""
    if candidate.broken or candidate.binary is None:
        # Documented sentinel (exit 125): never produced by any target binary.
        return compile_failed_observation(b"candidate did not compile")
    return run_observed(
        [str(candidate.binary)], input_bytes,
        timeout_s=limits.timeout_s, mem_mb=limits.mem_mb,
        out_cap_bytes=limits.out_cap_bytes, cwd=cwd, env=BASE_ENV,
    )


def cleanup_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
