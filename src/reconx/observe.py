"""Bounded process execution and byte-exact observation.

O(x) = (stdout_bytes, stderr_bytes, exit_code) plus explicit protocol flags
(timed_out, output_limit). Comparison is byte-exact on every field; nothing is
silently normalized. The timeout/exit-code conventions documented in
reconx/__init__.py are applied identically to the oracle and to candidates.
"""

from __future__ import annotations

import os
import resource
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import Sequence

from . import COMPILE_FAILED_EXIT_CODE, OUTPUT_LIMIT_EXIT_CODE, TIMEOUT_EXIT_CODE


@dataclass(frozen=True)
class Observation:
    stdout: bytes
    stderr: bytes
    exit_code: int
    timed_out: bool = False
    output_limit: bool = False
    duration_ms: int = 0

    def key(self) -> tuple:
        return (self.stdout, self.stderr, self.exit_code, self.timed_out, self.output_limit)

    def matches(self, other: "Observation") -> bool:
        return self.key() == other.key()

    def differing_fields(self, other: "Observation") -> list[str]:
        out: list[str] = []
        if self.stdout != other.stdout:
            out.append("stdout")
        if self.stderr != other.stderr:
            out.append("stderr")
        if self.exit_code != other.exit_code:
            out.append("exit")
        if self.timed_out != other.timed_out:
            out.append("timeout_flag")
        if self.output_limit != other.output_limit:
            out.append("output_limit_flag")
        return out


def compile_failed_observation(msg: bytes = b"") -> Observation:
    """Observation recorded when a candidate cannot be executed (no binary)."""
    return Observation(stdout=b"", stderr=msg, exit_code=COMPILE_FAILED_EXIT_CODE)


def _preexec(timeout_s: float, mem_mb: int, out_cap: int) -> None:
    cpu = max(1, int(timeout_s) + 1)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    as_bytes = mem_mb * 1024 * 1024
    try:
        resource.setrlimit(resource.RLIMIT_AS, (as_bytes, as_bytes))
    except (ValueError, OSError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (out_cap * 2, out_cap * 2))
    except (ValueError, OSError):
        pass
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.setsid()


def run_observed(
    cmd: Sequence[str],
    stdin_bytes: bytes,
    *,
    timeout_s: float,
    mem_mb: int,
    out_cap_bytes: int,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> Observation:
    """Run cmd with stdin_bytes on stdin; capture full observables with limits."""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            preexec_fn=lambda: _preexec(timeout_s, mem_mb, out_cap_bytes),
        )
    except OSError as exc:
        return Observation(
            stdout=b"",
            stderr=f"harness: spawn failed: {exc}".encode(),
            exit_code=127,
        )
    timed_out = False
    try:
        out, err = proc.communicate(stdin_bytes, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            out, err = b"", b""
    duration = int((time.monotonic() - start) * 1000)

    if timed_out:
        return Observation(
            stdout=b"", stderr=b"", exit_code=TIMEOUT_EXIT_CODE,
            timed_out=True, duration_ms=duration,
        )
    output_limit = False
    if len(out) > out_cap_bytes:
        out = out[:out_cap_bytes]
        output_limit = True
    if len(err) > out_cap_bytes:
        err = err[:out_cap_bytes]
        output_limit = True
    if output_limit:
        return Observation(
            stdout=out, stderr=err, exit_code=OUTPUT_LIMIT_EXIT_CODE,
            output_limit=True, duration_ms=duration,
        )
    return Observation(stdout=out, stderr=err, exit_code=proc.returncode or 0,
                       duration_ms=duration)


# Minimal environment for spawned processes (no secrets, no experiment config).
BASE_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "LANG": "C",
    "LC_ALL": "C",
    "HOME": "/nonexistent",
}
