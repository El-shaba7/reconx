"""Bounded process execution and byte-exact observation.

O(x) = (stdout_bytes, stderr_bytes, exit_code) plus explicit protocol flags
(timed_out, output_limit). Comparison is byte-exact on every field; nothing is
silently normalized. The timeout/exit-code conventions documented in
reconx/__init__.py are applied identically to the oracle and to candidates.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import COMPILE_FAILED_EXIT_CODE, OUTPUT_LIMIT_EXIT_CODE, TIMEOUT_EXIT_CODE

_IS_WIN32 = sys.platform == "win32"
EXE_SUFFIX = ".exe" if _IS_WIN32 else ""
_STREAM_CHUNK_BYTES = 8192
_STDIN_CHUNK_BYTES = 32768


class ContainmentError(RuntimeError):
    """Raised when mandatory OS process containment cannot be established."""


if not _IS_WIN32:
    import resource
else:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _WIN32_SPAWN_LOCK = threading.Lock()

    # Error-mode flags inherited by child processes across CreateProcessW.
    # Scoped strictly around CreateProcessW (never set at module import time).
    _SEM_FAILCRITICALERRORS = 0x0001
    _SEM_NOGPFAULTERRORBOX = 0x0002
    _SEM_NOOPENFILEERRORBOX = 0x8000
    _CHILD_ERROR_MODE = (
        _SEM_FAILCRITICALERRORS | _SEM_NOGPFAULTERRORBOX | _SEM_NOOPENFILEERRORBOX
    )

    _HANDLE_FLAG_INHERIT = 0x00000001
    _STARTF_USESTDHANDLES = 0x00000100
    _CREATE_SUSPENDED = 0x00000004
    _CREATE_NEW_PROCESS_GROUP = 0x00000200
    _CREATE_UNICODE_ENVIRONMENT = 0x00000400
    _CREATE_NO_WINDOW = 0x08000000
    _EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    _PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_TIMEOUT = 0x00000102
    _INVALID_DWORD = 0xFFFFFFFF

    _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS = 9
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("StartupInfo", _STARTUPINFOW),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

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

    _kernel32.GetErrorMode.argtypes = []
    _kernel32.GetErrorMode.restype = wintypes.UINT
    _kernel32.SetErrorMode.argtypes = [wintypes.UINT]
    _kernel32.SetErrorMode.restype = wintypes.UINT

    _kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    _kernel32.CreatePipe.restype = wintypes.BOOL
    _kernel32.SetHandleInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _kernel32.SetHandleInformation.restype = wintypes.BOOL
    _kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    _kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    _kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    _kernel32.DeleteProcThreadAttributeList.restype = None

    _kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    _kernel32.CreateProcessW.restype = wintypes.BOOL
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL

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
        return (
            self.stdout,
            self.stderr,
            self.exit_code,
            self.timed_out,
            self.output_limit,
        )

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


if _IS_WIN32:

    def _close_win32_handle(handle: int | wintypes.HANDLE | None) -> None:
        val = getattr(handle, "value", handle) if handle is not None else None
        if val:
            _kernel32.CloseHandle(wintypes.HANDLE(int(val)))

    def _make_inheritable_pipe() -> tuple[int, int]:
        sa = _SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(sa)
        sa.lpSecurityDescriptor = None
        sa.bInheritHandle = True
        r_h = wintypes.HANDLE()
        w_h = wintypes.HANDLE()
        if not _kernel32.CreatePipe(ctypes.byref(r_h), ctypes.byref(w_h), ctypes.byref(sa), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(r_h.value or 0), int(w_h.value or 0)

    def _disable_handle_inherit(handle: int) -> None:
        if not _kernel32.SetHandleInformation(
            wintypes.HANDLE(handle), _HANDLE_FLAG_INHERIT, 0
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def _wrap_win32_pipe_handle(handle: int, os_flags: int, mode: str) -> BinaryIO:
        """Transfer ownership of a raw Win32 pipe HANDLE into a Python binary file."""
        fd = msvcrt.open_osfhandle(handle, os_flags)
        try:
            return os.fdopen(fd, mode, buffering=0)  # type: ignore[return-value]
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _create_configured_win32_job(mem_mb: int) -> int:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            err = ctypes.get_last_error()
            raise ContainmentError(f"Win32 CreateJobObjectW failed (winerr={err})")
        job_int = int(job)
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        )
        if mem_mb > 0:
            flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            info.ProcessMemoryLimit = mem_mb * 1024 * 1024
        info.BasicLimitInformation.LimitFlags = flags
        if not _kernel32.SetInformationJobObject(
            wintypes.HANDLE(job_int),
            _JOB_OBJECT_EXTENDED_LIMIT_INFO_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            err = ctypes.get_last_error()
            _close_win32_handle(job_int)
            raise ContainmentError(f"Win32 SetInformationJobObject failed (winerr={err})")
        return job_int

    class _Win32ContainedProcess:
        """Win32 child process guaranteed to be inside a Job Object prior to
        executing its first user-mode instruction (CREATE_SUSPENDED -> Job -> Resume).
        """

        def __init__(
            self,
            *,
            pid: int,
            h_proc: int,
            h_job: int,
            stdin: BinaryIO,
            stdout: BinaryIO,
            stderr: BinaryIO,
        ) -> None:
            self.pid = pid
            self._h_proc: int | None = h_proc
            self._h_job: int | None = h_job
            self.stdin = stdin
            self.stdout = stdout
            self.stderr = stderr
            self.returncode: int | None = None
            self._lock = threading.Lock()

        def terminate_tree(self) -> None:
            """Atomically terminate every process in the Job Object."""
            with self._lock:
                if self._h_job is not None:
                    _kernel32.TerminateJobObject(wintypes.HANDLE(self._h_job), 1)
                if self._h_proc is not None:
                    _kernel32.TerminateProcess(wintypes.HANDLE(self._h_proc), 1)

        def wait(self, timeout_s: float | None = None) -> int:
            with self._lock:
                h_proc = self._h_proc
                cached = self.returncode
            if h_proc is None:
                return cached or 0
            if timeout_s is None:
                wait_ms = 0xFFFFFFFF
            else:
                wait_ms = max(0, int(round(timeout_s * 1000.0)))
            res = _kernel32.WaitForSingleObject(wintypes.HANDLE(h_proc), wait_ms)
            if res == _WAIT_TIMEOUT:
                raise subprocess.TimeoutExpired(cmd=f"pid={self.pid}", timeout=timeout_s or 0.0)
            if res != _WAIT_OBJECT_0:
                raise OSError(f"WaitForSingleObject failed (res={res}, winerr={ctypes.get_last_error()})")
            code = wintypes.DWORD(0)
            if _kernel32.GetExitCodeProcess(wintypes.HANDLE(h_proc), ctypes.byref(code)):
                rc = int(code.value)
            else:
                rc = 0
            with self._lock:
                self.returncode = rc
            return rc

        def close(self) -> None:
            for stream in (self.stdin, self.stdout, self.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
            with self._lock:
                h_proc, self._h_proc = self._h_proc, None
                h_job, self._h_job = self._h_job, None
            _close_win32_handle(h_proc)
            _close_win32_handle(h_job)

    def _spawn_win32_contained(
        cmd: Sequence[str],
        *,
        mem_mb: int,
        cwd: str | None,
        env: dict[str, str] | None,
    ) -> _Win32ContainedProcess:
        cmd_list = [os.fspath(c) if isinstance(c, os.PathLike) else str(c) for c in cmd]
        if not cmd_list:
            raise FileNotFoundError("empty command")
        cmdline_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd_list))
        cwd_str = os.fspath(cwd) if cwd is not None else None

        creation_flags = (
            _CREATE_SUSPENDED
            | _CREATE_NEW_PROCESS_GROUP
            | _CREATE_NO_WINDOW
            | _EXTENDED_STARTUPINFO_PRESENT
        )
        env_buf = None
        if env is not None:
            items = [
                f"{k}={v}"
                for k, v in sorted(env.items(), key=lambda kv: str(kv[0]).upper())
            ]
            env_block = ("\0".join(items) + "\0\0") if items else "\0\0"
            env_buf = ctypes.create_unicode_buffer(env_block)
            creation_flags |= _CREATE_UNICODE_ENVIRONMENT

        stdin_r = stdin_w = stdout_r = stdout_w = stderr_r = stderr_w = None
        h_proc = h_thread = h_job = None
        stdin_stream = stdout_stream = stderr_stream = None
        attr_buf = None
        attr_initialized = False

        # Phase 1: Spawn child in CREATE_SUSPENDED state under _WIN32_SPAWN_LOCK so
        # inheritable pipe handles (restricted via PROC_THREAD_ATTRIBUTE_HANDLE_LIST)
        # and temporary SetErrorMode state cannot race or leak.
        try:
            with _WIN32_SPAWN_LOCK:
                stdin_r, stdin_w = _make_inheritable_pipe()
                _disable_handle_inherit(stdin_w)
                stdout_r, stdout_w = _make_inheritable_pipe()
                _disable_handle_inherit(stdout_r)
                stderr_r, stderr_w = _make_inheritable_pipe()
                _disable_handle_inherit(stderr_r)

                child_handles = list(dict.fromkeys([stdin_r, stdout_w, stderr_w]))
                handle_array = (wintypes.HANDLE * len(child_handles))(
                    *(wintypes.HANDLE(h) for h in child_handles)
                )

                attr_size = ctypes.c_size_t(0)
                _kernel32.InitializeProcThreadAttributeList(
                    None, 1, 0, ctypes.byref(attr_size)
                )
                if attr_size.value == 0:
                    raise ctypes.WinError(ctypes.get_last_error())
                attr_buf = ctypes.create_string_buffer(attr_size.value)
                if not _kernel32.InitializeProcThreadAttributeList(
                    attr_buf, 1, 0, ctypes.byref(attr_size)
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                attr_initialized = True
                if not _kernel32.UpdateProcThreadAttribute(
                    attr_buf,
                    0,
                    _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                    handle_array,
                    ctypes.sizeof(handle_array),
                    None,
                    None,
                ):
                    raise ctypes.WinError(ctypes.get_last_error())

                si_ex = _STARTUPINFOEXW()
                si_ex.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
                si_ex.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
                si_ex.StartupInfo.hStdInput = wintypes.HANDLE(stdin_r)
                si_ex.StartupInfo.hStdOutput = wintypes.HANDLE(stdout_w)
                si_ex.StartupInfo.hStdError = wintypes.HANDLE(stderr_w)
                si_ex.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)
                pi = _PROCESS_INFORMATION()

                # Win32 child processes inherit the parent's process error mode across
                # CreateProcessW (unless CREATE_DEFAULT_ERROR_MODE is passed). Scope
                # crash-dialog suppression strictly around CreateProcessW and restore
                # the host Python process's prior mode immediately in finally.
                prev_mode = _kernel32.GetErrorMode()
                _kernel32.SetErrorMode(prev_mode | _CHILD_ERROR_MODE)
                try:
                    ok = _kernel32.CreateProcessW(
                        None,
                        cmdline_buf,
                        None,
                        None,
                        True,
                        creation_flags,
                        ctypes.cast(env_buf, ctypes.c_void_p) if env_buf is not None else None,
                        cwd_str,
                        ctypes.byref(si_ex),
                        ctypes.byref(pi),
                    )
                    if not ok:
                        raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    _kernel32.SetErrorMode(prev_mode)

                h_proc = int(pi.hProcess or 0)
                h_thread = int(pi.hThread or 0)
                pid = int(pi.dwProcessId)

                # Close child-owned pipe ends in the parent immediately so EOF is delivered.
                _close_win32_handle(stdin_r)
                stdin_r = None
                _close_win32_handle(stdout_w)
                stdout_w = None
                _close_win32_handle(stderr_w)
                stderr_w = None
        except BaseException:
            for h in (stdin_r, stdin_w, stdout_r, stdout_w, stderr_r, stderr_w, h_thread, h_proc):
                _close_win32_handle(h)
            raise
        finally:
            if attr_initialized and attr_buf is not None:
                _kernel32.DeleteProcThreadAttributeList(attr_buf)

        # Phase 2: Child exists in kernel with primary thread suspended at instruction 0.
        # Configure and attach the Job Object BEFORE calling ResumeThread. On any setup
        # failure, kill the suspended child immediately and raise ContainmentError.
        try:
            h_job = _create_configured_win32_job(mem_mb)
            if not _kernel32.AssignProcessToJobObject(
                wintypes.HANDLE(h_job), wintypes.HANDLE(h_proc)
            ):
                err = ctypes.get_last_error()
                raise ContainmentError(
                    f"Win32 AssignProcessToJobObject failed (winerr={err})"
                )

            stdin_stream = _wrap_win32_pipe_handle(stdin_w, os.O_WRONLY, "wb")
            stdin_w = None
            stdout_stream = _wrap_win32_pipe_handle(stdout_r, os.O_RDONLY, "rb")
            stdout_r = None
            stderr_stream = _wrap_win32_pipe_handle(stderr_r, os.O_RDONLY, "rb")
            stderr_r = None

            res = _kernel32.ResumeThread(wintypes.HANDLE(h_thread))
            if res == _INVALID_DWORD:
                err = ctypes.get_last_error()
                raise ContainmentError(f"Win32 ResumeThread failed (winerr={err})")
            _close_win32_handle(h_thread)
            h_thread = None
        except BaseException as exc:
            if h_proc:
                _kernel32.TerminateProcess(wintypes.HANDLE(h_proc), 1)
                _kernel32.WaitForSingleObject(wintypes.HANDLE(h_proc), 1000)
            if h_job:
                _kernel32.TerminateJobObject(wintypes.HANDLE(h_job), 1)
            for stream in (stdin_stream, stdout_stream, stderr_stream):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            for h in (stdin_r, stdin_w, stdout_r, stdout_w, stderr_r, stderr_w, h_thread, h_proc, h_job):
                _close_win32_handle(h)
            if isinstance(exc, ContainmentError):
                raise
            raise ContainmentError(f"Win32 post-spawn containment setup failed: {exc}") from exc

        return _Win32ContainedProcess(
            pid=pid,
            h_proc=h_proc,
            h_job=h_job,
            stdin=stdin_stream,
            stdout=stdout_stream,
            stderr=stderr_stream,
        )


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
    """Run cmd with stdin_bytes on stdin; stream and bound observables in real time."""
    start = time.monotonic()

    win_proc = None
    posix_proc = None

    if _IS_WIN32:
        try:
            win_proc = _spawn_win32_contained(cmd, mem_mb=mem_mb, cwd=cwd, env=env)
        except ContainmentError:
            raise
        except OSError as exc:
            return Observation(
                stdout=b"",
                stderr=f"harness: spawn failed: {exc}".encode(),
                exit_code=127,
            )
        stdin_pipe: BinaryIO = win_proc.stdin
        stdout_pipe: BinaryIO = win_proc.stdout
        stderr_pipe: BinaryIO = win_proc.stderr
    else:
        try:
            posix_proc = subprocess.Popen(
                list(cmd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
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
        assert posix_proc.stdin is not None
        assert posix_proc.stdout is not None
        assert posix_proc.stderr is not None
        stdin_pipe = posix_proc.stdin
        stdout_pipe = posix_proc.stdout
        stderr_pipe = posix_proc.stderr

    state_lock = threading.Lock()
    stop_event = threading.Event()
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    total_captured = 0
    output_limit = False
    timed_out = False

    def _terminate_tree() -> None:
        if _IS_WIN32:
            assert win_proc is not None
            win_proc.terminate_tree()
        else:
            assert posix_proc is not None
            try:
                os.killpg(posix_proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def _write_stdin() -> None:
        try:
            if stdin_bytes:
                view = memoryview(stdin_bytes)
                offset = 0
                total_in = len(view)
                while offset < total_in and not stop_event.is_set():
                    written = stdin_pipe.write(view[offset : offset + _STDIN_CHUNK_BYTES])
                    if not written:
                        break
                    offset += written
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stdin_pipe.close()
            except OSError:
                pass

    def _read_stream(pipe: BinaryIO, sink: list[bytes]) -> None:
        nonlocal total_captured, output_limit
        try:
            while True:
                chunk = pipe.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                kill_on_cap = False
                with state_lock:
                    if timed_out or output_limit:
                        break
                    remaining = out_cap_bytes - total_captured
                    if len(chunk) <= remaining:
                        sink.append(chunk)
                        total_captured += len(chunk)
                    else:
                        if remaining > 0:
                            sink.append(chunk[:remaining])
                            total_captured += remaining
                        output_limit = True
                        kill_on_cap = True
                if kill_on_cap:
                    stop_event.set()
                    _terminate_tree()
                    break
                if stop_event.is_set():
                    break
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    writer_thread = threading.Thread(target=_write_stdin, name="reconx-stdin", daemon=True)
    stdout_thread = threading.Thread(
        target=_read_stream, args=(stdout_pipe, out_chunks), name="reconx-stdout", daemon=True
    )
    stderr_thread = threading.Thread(
        target=_read_stream, args=(stderr_pipe, err_chunks), name="reconx-stderr", daemon=True
    )

    exit_code = 0
    try:
        stdout_thread.start()
        stderr_thread.start()
        writer_thread.start()

        deadline = start + max(0.0, float(timeout_s))
        wait_budget = max(0.0, deadline - time.monotonic())
        try:
            if _IS_WIN32:
                assert win_proc is not None
                exit_code = win_proc.wait(timeout_s=wait_budget)
            else:
                assert posix_proc is not None
                exit_code = posix_proc.wait(timeout=wait_budget)
        except subprocess.TimeoutExpired:
            with state_lock:
                if not output_limit:
                    timed_out = True
            stop_event.set()
            _terminate_tree()
            try:
                if _IS_WIN32:
                    assert win_proc is not None
                    win_proc.wait(timeout_s=5.0)
                else:
                    assert posix_proc is not None
                    posix_proc.wait(timeout=5.0)
            except (OSError, subprocess.SubprocessError):
                pass

        # Drain reader threads up to the remaining deadline (or a short teardown window
        # if already terminated). If a background descendant kept stdout/stderr open
        # after its parent exited, enforce the same deadline and kill the tree.
        if not stop_event.is_set():
            rem = max(0.05, deadline - time.monotonic())
            stdout_thread.join(timeout=rem)
            rem2 = max(0.05, deadline - time.monotonic())
            stderr_thread.join(timeout=rem2)
            if stdout_thread.is_alive() or stderr_thread.is_alive():
                with state_lock:
                    if not output_limit:
                        timed_out = True
                stop_event.set()
                _terminate_tree()

        for t in (writer_thread, stdout_thread, stderr_thread):
            t.join(timeout=2.0)
    finally:
        stop_event.set()
        if _IS_WIN32:
            if win_proc is not None:
                win_proc.close()
        elif posix_proc is not None:
            for stream in (posix_proc.stdin, posix_proc.stdout, posix_proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if posix_proc.returncode is None:
                try:
                    posix_proc.kill()
                    posix_proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError):
                    pass

    duration = int((time.monotonic() - start) * 1000)

    with state_lock:
        is_timed_out = timed_out
        is_output_limit = output_limit
        out_bytes = b"".join(out_chunks)
        err_bytes = b"".join(err_chunks)

    if is_timed_out:
        return Observation(
            stdout=b"",
            stderr=b"",
            exit_code=TIMEOUT_EXIT_CODE,
            timed_out=True,
            duration_ms=duration,
        )
    if is_output_limit:
        return Observation(
            stdout=out_bytes,
            stderr=err_bytes,
            exit_code=OUTPUT_LIMIT_EXIT_CODE,
            output_limit=True,
            duration_ms=duration,
        )
    return Observation(
        stdout=out_bytes,
        stderr=err_bytes,
        exit_code=exit_code or 0,
        duration_ms=duration,
    )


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


def sanitize_infra_diagnostic(text: str, max_chars: int = 400) -> str:
    """Scrub host temp/home paths and usernames from toolchain error messages."""
    cleaned = str(text or "")
    sensitive_values: list[tuple[str, str]] = []
    tmp_dir = tempfile.gettempdir()
    if tmp_dir:
        sensitive_values.append((tmp_dir, "<temp>"))
        sensitive_values.append((tmp_dir.replace("\\", "/"), "<temp>"))
    for env_key, placeholder in (
        ("USERPROFILE", "<user_home>"),
        ("HOME", "<user_home>"),
        ("APPDATA", "<appdata>"),
        ("LOCALAPPDATA", "<localappdata>"),
    ):
        val = os.environ.get(env_key, "").strip()
        if len(val) >= 3:
            sensitive_values.append((val, placeholder))
            sensitive_values.append((val.replace("\\", "/"), placeholder))
    for raw_val, placeholder in sorted(sensitive_values, key=lambda kv: -len(kv[0])):
        cleaned = re.sub(re.escape(raw_val), placeholder, cleaned, flags=re.IGNORECASE)
    for user_key in ("USERNAME", "USER"):
        uval = os.environ.get(user_key, "").strip()
        if len(uval) >= 3:
            cleaned = re.sub(re.escape(uval), "<user>", cleaned, flags=re.IGNORECASE)
    # Also redact generic Windows/POSIX user home prefixes embedded in literal strings.
    cleaned = re.sub(r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/:\s\"']+", "<user_home>", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"/home/[^/:\s\"']+", "<user_home>", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_chars]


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
            err = sanitize_infra_diagnostic(proc.stderr.decode("utf-8", errors="replace"))
            raise RuntimeError(f"failed to compile Win32 binary-mode shim: {err}")
        os.replace(tmp_o, obj_path)
    finally:
        tmp_c.unlink(missing_ok=True)
        tmp_o.unlink(missing_ok=True)
    return obj_path
