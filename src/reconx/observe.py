"""Bounded process execution and byte-exact observation.

O(x) = (stdout_bytes, stderr_bytes, exit_code) plus explicit protocol flags
(timed_out, output_limit). Comparison is byte-exact on every field; nothing is
silently normalized. The timeout/exit-code conventions documented in
reconx/__init__.py are applied identically to the oracle and to candidates.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from . import COMPILE_FAILED_EXIT_CODE, OUTPUT_LIMIT_EXIT_CODE, TIMEOUT_EXIT_CODE

_IS_WIN32 = sys.platform == "win32"
EXE_SUFFIX = ".exe" if _IS_WIN32 else ""

if not _IS_WIN32:
    import resource
else:
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # Suppress Windows Error Reporting / crash popup dialogs for child binaries.
    _SEM_FAILCRITICALERRORS = 0x0001
    _SEM_NOGPFAULTERRORBOX = 0x0002
    _SEM_NOOPENFILEERRORBOX = 0x8000
    _kernel32.SetErrorMode.argtypes = [wintypes.UINT]
    _kernel32.SetErrorMode.restype = wintypes.UINT
    _kernel32.SetErrorMode(
        _SEM_FAILCRITICALERRORS | _SEM_NOGPFAULTERRORBOX | _SEM_NOOPENFILEERRORBOX
    )

    _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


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

    def matches(self, other: Observation) -> bool:
        return self.key() == other.key()

    def differing_fields(self, other: Observation) -> list[str]:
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


def _attach_win32_job(proc: subprocess.Popen, mem_mb: int) -> int | None:
    """Attach a Win32 Job Object enforcing memory cap and tree-kill semantics."""
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
    if mem_mb > 0:
        flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = mem_mb * 1024 * 1024
    info.BasicLimitInformation.LimitFlags = flags
    if not _kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        _kernel32.CloseHandle(job)
        return None
    proc_handle = wintypes.HANDLE(int(proc._handle))  # type: ignore[attr-defined]
    if not _kernel32.AssignProcessToJobObject(job, proc_handle):
        _kernel32.CloseHandle(job)
        return None
    return int(job)


def _kill_win32_tree(proc: subprocess.Popen, job: int | None) -> None:
    """Terminate a timed-out Windows process and any descendants."""
    if job is not None:
        _kernel32.TerminateJobObject(wintypes.HANDLE(job), 1)
        try:
            proc.kill()
        except OSError:
            pass
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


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
    popen_kwargs: dict = {}
    if _IS_WIN32:
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["preexec_fn"] = lambda: _preexec(timeout_s, mem_mb, out_cap_bytes)

    try:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            **popen_kwargs,
        )
    except OSError as exc:
        return Observation(
            stdout=b"",
            stderr=f"harness: spawn failed: {exc}".encode(),
            exit_code=127,
        )

    win_job = _attach_win32_job(proc, mem_mb) if _IS_WIN32 else None
    timed_out = False
    try:
        try:
            out, err = proc.communicate(stdin_bytes, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            if _IS_WIN32:
                _kill_win32_tree(proc, win_job)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                out, err = proc.communicate(timeout=5)
            except (OSError, subprocess.SubprocessError, ValueError):
                out, err = b"", b""
    finally:
        if _IS_WIN32 and win_job is not None:
            _kernel32.CloseHandle(wintypes.HANDLE(win_job))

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
if _IS_WIN32:
    _TMP_DIR = tempfile.gettempdir()
    BASE_ENV = {
        "PATH": os.environ.get("PATH", ""),
        "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
        "SYSTEMDRIVE": os.environ.get("SYSTEMDRIVE", "C:"),
        "TEMP": _TMP_DIR,
        "TMP": _TMP_DIR,
        "LANG": "C",
        "LC_ALL": "C",
    }
else:
    BASE_ENV = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C",
        "LC_ALL": "C",
        "HOME": "/nonexistent",
    }


_WIN32_BINMODE_C = """\
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#include <stdio.h>

static void __attribute__((constructor)) _reconx_win32_binmode_init(void) {
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    _setmode(_fileno(stderr), _O_BINARY);
}
#endif
"""


def ensure_win32_binmode_obj(cc: str, timeout: float = 30.0) -> Path:
    """Compile (once per compiler) a Win32 CRT constructor object setting
    stdin/stdout/stderr to _O_BINARY before main(), avoiding CRLF translation
    and 0x1A (Ctrl-Z) EOF truncation without modifying target/candidate C code.
    """
    resolved = shutil.which(cc) or cc
    key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
    shim_dir = Path(tempfile.gettempdir()) / "reconx_win32_shim_v1"
    obj_path = shim_dir / f"win32_binmode_{key}.o"
    if obj_path.is_file() and obj_path.stat().st_size > 0:
        return obj_path

    shim_dir.mkdir(parents=True, exist_ok=True)
    nonce = f"{os.getpid()}_{time.monotonic_ns()}"
    tmp_c = shim_dir / f"win32_binmode_{nonce}.c"
    tmp_o = shim_dir / f"win32_binmode_{nonce}.o"
    tmp_c.write_text(_WIN32_BINMODE_C, encoding="utf-8")
    try:
        proc = subprocess.run(
            [cc, "-O2", "-c", "-o", str(tmp_o), str(tmp_c)],
            capture_output=True,
            timeout=timeout,
            env=BASE_ENV,
            check=False,
        )
        if proc.returncode != 0 or not tmp_o.is_file():
            err = proc.stderr.decode("utf-8", errors="replace")
            raise RuntimeError(f"failed to compile Win32 binary-mode shim: {err}")
        os.replace(tmp_o, obj_path)
    finally:
        tmp_c.unlink(missing_ok=True)
        tmp_o.unlink(missing_ok=True)
    return obj_path
