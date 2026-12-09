"""Phase 0 cross-platform containment, binary I/O, and streaming cap tests.

Covers:
1. Pre-resume Win32 Job Object containment (CREATE_SUSPENDED -> Job -> Resume)
   and fail-closed termination if Job Object setup/assignment fails.
2. Descendant process-tree termination on timeout (Windows & POSIX).
3. Scoped Win32 SetErrorMode() (importing reconx.observe does not mutate host
   GetErrorMode(), and child creation restores prior mode in finally).
4. Clean, non-raising infrastructure classification in compile_candidate() when
   ensure_win32_binmode_obj() fails, plus end-to-end pipeline handling.
5. Real-time streaming out_cap_bytes enforcement (stdout-only, stderr-only, and
   simultaneous stdout+stderr floods) terminating early with exit code 126.
6. Raw binary byte round-trip (NUL 0x00, LF 0x0A, CR 0x0D, CRLF, Ctrl-Z 0x1A,
   0xFF) across stdin, stdout, and stderr for both candidates and targets.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import reconx.observe as observe_mod
from reconx import OUTPUT_LIMIT_EXIT_CODE, TIMEOUT_EXIT_CODE
from reconx.backend import BackendBase, ModelResponse
from reconx.candidate import candidate_observe, compile_candidate
from reconx.config import ExperimentConfig, ProcessLimits
from reconx.evaluate import evaluate_experiment
from reconx.observe import ContainmentError, run_observed
from reconx.report import build_report
from reconx.runner import generate_splits, run_experiment
from reconx.verify import frozen_token_budget, verify_artifacts

IS_WIN32 = sys.platform == "win32"

GOOD_ECHO_C = """\
#include <stdio.h>

int main(void) {
    unsigned char buf[1024];
    size_t n = fread(buf, 1, sizeof buf, stdin);
    if (n > 0) {
        fwrite(buf, 1, n, stdout);
    }
    fwrite("E\\r\\n\\x00\\x1a\\n", 1, 6, stderr);
    return 0;
}
"""


def _is_pid_alive(pid: int) -> bool:
    """Return True if process ``pid`` is still running."""
    if IS_WIN32:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        synchronize = 0x00100000
        process_query_limited = 0x1000
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(synchronize | process_query_limited, False, pid)
        if not handle:
            return False
        try:
            # WAIT_OBJECT_0 == 0 means the process has already terminated.
            return kernel32.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True


def _force_kill_pid(pid: int) -> None:
    """Best-effort fallback cleanup so a failed test never leaks a sleep child."""
    if IS_WIN32:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 1 & 4. Win32 SetErrorMode scoping & pre-resume Job Object containment
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not IS_WIN32, reason="Win32 SetErrorMode API is Windows-only")
def test_import_observe_does_not_mutate_win32_error_mode():
    # Verify in a fresh Python interpreter that importing reconx.observe leaves
    # the host process's Win32 GetErrorMode() untouched, while run_observed
    # passes crash-dialog suppression to children and restores the host mode.
    check_code = (
        "import ctypes; from ctypes import wintypes; "
        "k = ctypes.WinDLL('kernel32'); "
        "k.GetErrorMode.restype = wintypes.UINT; "
        "k.SetErrorMode.argtypes = [wintypes.UINT]; "
        "k.SetErrorMode.restype = wintypes.UINT; "
        "k.SetErrorMode(0); "
        "assert k.GetErrorMode() == 0; "
        "import reconx.observe as obs_mod; "
        "assert k.GetErrorMode() == 0, 'import mutated host error mode'; "
        "import sys; "
        "res = obs_mod.run_observed("
        "[sys.executable, '-c', \"import ctypes; print(ctypes.WinDLL('kernel32').GetErrorMode())\"], "
        "b'', timeout_s=5.0, mem_mb=256, out_cap_bytes=4096); "
        "assert k.GetErrorMode() == 0, 'run_observed mutated host error mode'; "
        "assert res.exit_code == 0; "
        "assert (int(res.stdout.strip()) & 0x0003) == 0x0003"
    )
    proc = subprocess.run(
        [sys.executable, "-c", check_code],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(not IS_WIN32, reason="Win32 Job Object lifecycle is Windows-only")
def test_win32_suspended_job_attach_before_resume(monkeypatch):
    events: list[str] = []
    captured_flags: list[int] = []

    real_create = observe_mod._kernel32.CreateProcessW
    real_assign = observe_mod._kernel32.AssignProcessToJobObject
    real_resume = observe_mod._kernel32.ResumeThread

    def spy_create(app, cmdline, pa, ta, inherit, flags, env, cwd, si, pi):
        captured_flags.append(int(flags))
        events.append("CreateProcessW")
        return real_create(app, cmdline, pa, ta, inherit, flags, env, cwd, si, pi)

    def spy_assign(job, proc):
        events.append("AssignProcessToJobObject")
        return real_assign(job, proc)

    def spy_resume(thread):
        events.append("ResumeThread")
        return real_resume(thread)

    monkeypatch.setattr(observe_mod._kernel32, "CreateProcessW", spy_create)
    monkeypatch.setattr(observe_mod._kernel32, "AssignProcessToJobObject", spy_assign)
    monkeypatch.setattr(observe_mod._kernel32, "ResumeThread", spy_resume)

    probe_code = (
        "import ctypes; from ctypes import wintypes; "
        "k = ctypes.WinDLL('kernel32'); "
        "k.GetCurrentProcess.restype = wintypes.HANDLE; "
        "k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]; "
        "k.IsProcessInJob.restype = wintypes.BOOL; "
        "flag = wintypes.BOOL(); "
        "ok = k.IsProcessInJob(k.GetCurrentProcess(), None, ctypes.byref(flag)); "
        "print(int(bool(ok and flag.value)))"
    )
    obs = observe_mod.run_observed(
        [sys.executable, "-c", probe_code],
        b"",
        timeout_s=5.0,
        mem_mb=256,
        out_cap_bytes=4096,
    )
    assert obs.exit_code == 0
    assert obs.stdout.strip() == b"1"
    assert events == ["CreateProcessW", "AssignProcessToJobObject", "ResumeThread"]
    assert captured_flags, "CreateProcessW was not called"
    flags = captured_flags[0]
    assert flags & 0x00000004, "CREATE_SUSPENDED missing"
    assert flags & 0x00000200, "CREATE_NEW_PROCESS_GROUP missing"
    assert flags & 0x08000000, "CREATE_NO_WINDOW missing"


@pytest.mark.skipif(not IS_WIN32, reason="Win32 Job Object failure containment is Windows-only")
@pytest.mark.parametrize(
    "failing_api",
    ["CreateJobObjectW", "SetInformationJobObject", "AssignProcessToJobObject"],
)
def test_win32_job_setup_failure_kills_suspended_child_before_execution(
    tmp_path, monkeypatch, failing_api
):
    marker = tmp_path / f"escaped_{failing_api}.txt"
    spawned_pids: list[int] = []
    real_create = observe_mod._kernel32.CreateProcessW

    def spy_create(app, cmdline, pa, ta, inherit, flags, env, cwd, si, pi):
        ok = real_create(app, cmdline, pa, ta, inherit, flags, env, cwd, si, pi)
        if ok:
            spawned_pids.append(int(pi._obj.dwProcessId))
        return ok

    monkeypatch.setattr(observe_mod._kernel32, "CreateProcessW", spy_create)
    monkeypatch.setattr(observe_mod._kernel32, failing_api, lambda *a: 0)

    before_mode = observe_mod._kernel32.GetErrorMode()
    with pytest.raises(ContainmentError, match=failing_api):
        observe_mod.run_observed(
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).write_bytes(b'ran')",
            ],
            b"",
            timeout_s=5.0,
            mem_mb=256,
            out_cap_bytes=4096,
        )

    assert observe_mod._kernel32.GetErrorMode() == before_mode
    assert not marker.exists(), "suspended child executed user code despite Job failure"
    assert len(spawned_pids) == 1
    assert not _is_pid_alive(spawned_pids[0]), "suspended child survived containment abort"


@pytest.mark.skipif(not IS_WIN32, reason="Win32 PROC_THREAD_ATTRIBUTE_HANDLE_LIST is Windows-only")
def test_win32_handle_list_blocks_unrelated_inheritable_handle(tmp_path):
    """Unrelated inheritable handles in parent must NOT be inherited by child."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _SA(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    kernel32.CreateEventW.argtypes = [
        ctypes.POINTER(_SA),
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    sa = _SA()
    sa.nLength = ctypes.sizeof(sa)
    sa.lpSecurityDescriptor = None
    sa.bInheritHandle = True
    event_name = f"Local\\ReconXTestInherit_{os.getpid()}_{time.monotonic_ns()}"
    ev_handle = kernel32.CreateEventW(ctypes.byref(sa), True, False, event_name)
    assert ev_handle, "CreateEventW failed"
    try:
        handle_val = int(ev_handle)
        probe = (
            "import ctypes, sys; from ctypes import wintypes; "
            "k = ctypes.WinDLL('kernel32', use_last_error=True); "
            "k.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]; "
            "k.GetHandleInformation.restype = wintypes.BOOL; "
            "flags = wintypes.DWORD(); "
            f"ok = k.GetHandleInformation(wintypes.HANDLE({handle_val}), ctypes.byref(flags)); "
            "stdin_data = sys.stdin.buffer.read(); "
            "sys.stdout.buffer.write(b'INHERITED' if ok else b'ISOLATED:' + stdin_data); "
            "sys.stderr.buffer.write(b'ERR_OK')"
        )
        obs = run_observed(
            [sys.executable, "-c", probe],
            b"ping",
            timeout_s=5.0,
            mem_mb=256,
            out_cap_bytes=4096,
        )
        assert obs.exit_code == 0
        assert obs.stdout == b"ISOLATED:ping"
        assert obs.stderr == b"ERR_OK"
    finally:
        kernel32.CloseHandle(ev_handle)


# ---------------------------------------------------------------------------
# 1 (cont.). Descendant process-tree termination on timeout (Windows & POSIX)
# ---------------------------------------------------------------------------


def test_timeout_terminates_descendant_process_tree(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    parent_code = (
        "import subprocess, sys, time; "
        "from pathlib import Path; "
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"Path({str(pid_file)!r}).write_text(str(gc.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    obs = run_observed(
        [sys.executable, "-c", parent_code],
        b"",
        timeout_s=0.8,
        mem_mb=256,
        out_cap_bytes=4096,
    )
    assert obs.timed_out is True
    assert obs.exit_code == TIMEOUT_EXIT_CODE
    assert obs.stdout == b""
    assert pid_file.is_file(), "parent did not spawn grandchild before timeout"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        deadline = time.monotonic() + 1.5
        while _is_pid_alive(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _is_pid_alive(grandchild_pid), (
            f"descendant process {grandchild_pid} survived timeout tree termination"
        )
    finally:
        if _is_pid_alive(grandchild_pid):
            _force_kill_pid(grandchild_pid)


@pytest.mark.skipif(
    os.name == "nt",
    reason="POSIX process-group kill after parent exit is POSIX-only",
)
def test_posix_timeout_kills_surviving_group_after_parent_exits(tmp_path):
    """When a POSIX parent exits early leaving a descendant holding stdout/stderr
    open, run_observed must still enforce timeout_s and SIGKILL the process group.
    """
    pid_file = tmp_path / "orphan_descendant.pid"
    parent_code = (
        "import subprocess, sys; "
        "from pathlib import Path; "
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"Path({str(pid_file)!r}).write_text(str(gc.pid), encoding='utf-8'); "
        "sys.exit(0)"
    )
    obs = run_observed(
        [sys.executable, "-c", parent_code],
        b"",
        timeout_s=0.8,
        mem_mb=256,
        out_cap_bytes=4096,
    )
    assert obs.timed_out is True
    assert obs.exit_code == TIMEOUT_EXIT_CODE
    assert obs.stdout == b""
    assert pid_file.is_file(), "parent did not spawn background descendant"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        deadline = time.monotonic() + 1.5
        while _is_pid_alive(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _is_pid_alive(grandchild_pid), (
            f"surviving POSIX descendant {grandchild_pid} was not killed after parent exit"
        )
    finally:
        if _is_pid_alive(grandchild_pid):
            _force_kill_pid(grandchild_pid)


# ---------------------------------------------------------------------------
# 2. Windows shim compilation failure classification & pipeline safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exc_cls", [RuntimeError, OSError])
def test_compile_candidate_handles_win32_shim_failures_without_raising(
    tmp_path, monkeypatch, exc_cls
):
    monkeypatch.setattr("reconx.candidate._IS_WIN32", True)

    def broken_shim(cc: str, timeout: float = 30.0) -> Path:
        raise exc_cls(
            r"shim failure at C:\Users\secret_alice_99\AppData\Local\Temp\shim.c"
        )

    monkeypatch.setattr("reconx.candidate.ensure_win32_binmode_obj", broken_shim)

    cand = compile_candidate(GOOD_ECHO_C, tmp_path / "shim_err")
    assert cand.ok is False
    assert cand.broken is True
    assert cand.binary is None
    assert cand.infra_error is True
    assert cand.failure_kind == "infrastructure"
    assert "win32_binmode_shim" in cand.compile_stderr
    assert "secret_alice_99" not in cand.compile_stderr

    # Contrast with a genuine candidate C syntax error (real toolchain path).
    monkeypatch.undo()
    bad_cand = compile_candidate("int main( {", tmp_path / "syntax_err")
    assert bad_cand.ok is False
    assert bad_cand.infra_error is False
    assert bad_cand.failure_kind == "compile_error"
    assert bad_cand.compiler_exit not in (None, 0)


class _SingleCodeBackend(BackendBase):
    experimental = True
    model_id = "fake-shim-test-model"

    def __init__(self, max_tokens: int) -> None:
        self.max_tokens = max_tokens
        self.calls = 0

    def describe(self) -> dict:
        return {
            "kind": "fake",
            "model": self.model_id,
            "max_tokens": self.max_tokens,
            "experimental": True,
        }

    def chat(self, messages, *, role=None, seed=None) -> ModelResponse:
        self.calls += 1
        return ModelResponse(
            text=f"```c\n{GOOD_ECHO_C}```\n",
            ok=True,
            model=self.model_id,
            usage_available=True,
            prompt_tokens=20,
            completion_tokens=20,
            http_attempts=1,
            latency_ms=2,
            finish_reason="stop",
            response_model=self.model_id,
        )


def test_pipeline_classifies_shim_failure_as_infrastructure_without_crashing(
    built_targets, tmp_path, monkeypatch
):
    frozen_cap = frozen_token_budget()[0]
    cfg = ExperimentConfig()
    cfg.experiment_id = "shim-infra-test"
    cfg.targets = ["pktdec"]
    cfg.arms = ["B"]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 8
    cfg.n_heldout = 6
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "fake-shim-test-model"
    cfg.backend.max_tokens = frozen_cap
    cfg.backend.committed_max_tokens = frozen_cap

    runs_root = tmp_path / "runs"
    exp_root = runs_root / cfg.experiment_id
    generate_splits(cfg, exp_root / "splits")

    monkeypatch.setattr("reconx.candidate._IS_WIN32", True)

    def broken_shim(cc: str, timeout: float = 30.0) -> Path:
        raise RuntimeError(r"C:\Users\secret_host_user\Temp\shim.c: fatal toolchain error")

    monkeypatch.setattr("reconx.candidate.ensure_win32_binmode_obj", broken_shim)

    backend = _SingleCodeBackend(frozen_cap)
    run_experiment(cfg, runs_root, backend=backend, ensure_built=False, progress=False)
    evaluate_experiment(cfg, exp_root)
    build_report(cfg, exp_root)
    ver = verify_artifacts(cfg, exp_root)

    run_res = json.loads((exp_root / "pktdec" / "armB_rep0" / "run_result.json").read_text())
    assert run_res["status"] == "error"
    assert run_res["failure_category"] == "infrastructure"
    assert run_res["technical_failure"]["present"] is True
    assert run_res["technical_failure"]["category"] == "infrastructure"
    # Must NOT blame candidate C source or burn an LLM compile-repair call.
    assert run_res["compile_failures"] == 0
    assert backend.calls == 1
    assert "secret_host_user" not in json.dumps(run_res)
    assert ver["ok"], ver["errors"]
    assert ver["n_infrastructure_failures"] == 1


# ---------------------------------------------------------------------------
# 3. Streaming output-cap enforcement (stdout, stderr, simultaneous)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["stdout", "stderr", "both"])
def test_streaming_output_cap_terminates_flood_early(tmp_path, mode):
    done_marker = tmp_path / f"completed_flood_{mode}.txt"
    flood_script = (
        "import sys; "
        "from pathlib import Path; "
        "chunk = b'X' * 4096; "
        f"mode = {mode!r}; "
        "out = sys.stdout.buffer; err = sys.stderr.buffer\n"
        "for _ in range(8192):\n"
        "    if mode in ('stdout', 'both'):\n"
        "        out.write(chunk); out.flush()\n"
        "    if mode in ('stderr', 'both'):\n"
        "        err.write(chunk); err.flush()\n"
        f"Path({str(done_marker)!r}).write_text('done', encoding='utf-8')\n"
    )
    cap = 4096
    obs = run_observed(
        [sys.executable, "-c", flood_script],
        b"",
        timeout_s=10.0,
        mem_mb=256,
        out_cap_bytes=cap,
    )
    assert obs.output_limit is True
    assert obs.timed_out is False
    assert obs.exit_code == OUTPUT_LIMIT_EXIT_CODE
    assert len(obs.stdout) <= cap
    assert len(obs.stderr) <= cap
    assert len(obs.stdout) + len(obs.stderr) == cap
    if mode == "stdout":
        assert len(obs.stdout) == cap and len(obs.stderr) == 0
    elif mode == "stderr":
        assert len(obs.stderr) == cap and len(obs.stdout) == 0
    assert not done_marker.exists(), (
        "child completed 32 MiB flood instead of being terminated mid-stream at out_cap_bytes"
    )


def test_streaming_simultaneous_subcap_streams_exceeding_combined_cap(tmp_path):
    """Two streams each writing 3000 bytes (6000 total > 4096 cap) trigger 126."""
    script = (
        "import sys, threading\n"
        "def w(s, b):\n"
        "    for _ in range(30):\n"
        "        s.write(b * 100); s.flush()\n"
        "t1 = threading.Thread(target=w, args=(sys.stdout.buffer, b'O'))\n"
        "t2 = threading.Thread(target=w, args=(sys.stderr.buffer, b'E'))\n"
        "t1.start(); t2.start(); t1.join(); t2.join()\n"
    )
    obs = run_observed(
        [sys.executable, "-c", script],
        b"",
        timeout_s=10.0,
        mem_mb=256,
        out_cap_bytes=4096,
    )
    assert obs.output_limit is True
    assert obs.timed_out is False
    assert obs.exit_code == OUTPUT_LIMIT_EXIT_CODE
    assert len(obs.stdout) > 0
    assert len(obs.stderr) > 0
    assert len(obs.stdout) + len(obs.stderr) == 4096


# ---------------------------------------------------------------------------
# 6. Binary stdin/stdout/stderr round-trip (NUL, LF, CR, CRLF, Ctrl-Z 0x1A)
# ---------------------------------------------------------------------------


def test_binary_crlf_ctrlz_nul_roundtrip_oracle_and_candidate(
    tmp_path, oracle_factory
):
    lim = ProcessLimits(timeout_s=2.0, mem_mb=256, out_cap_bytes=1_048_576)
    payload = b"\x00\x0a\x0d\x1a\x0d\x0a\x1a\x00\xffhello\nworld\r\n\x1atail\x00"

    cand = compile_candidate(GOOD_ECHO_C, tmp_path / "bin_echo")
    assert cand.ok is True, cand.compile_stderr
    assert cand.infra_error is False
    c_obs = candidate_observe(cand, payload, lim)
    assert c_obs.exit_code == 0
    assert c_obs.stdout == payload
    assert c_obs.stderr == b"E\r\n\x00\x1a\n"

    rld = oracle_factory("rld")
    r_obs = rld.observe(payload, use_cache=False)
    assert r_obs.exit_code == 0
    assert r_obs.stdout == payload

    pkt_header_and_body = bytes([0xA5, 0x23, 0x00, 0x05, 0x00, 0x0A, 0x0D, 0x1A, 0xFF])
    csum = (0x5A + 0x23 + 0x00 + 0x05 + 0x00 + 0x0A + 0x0D + 0x1A + 0xFF) & 0xFF
    pkt = oracle_factory("pktdec")
    p_obs = pkt.observe(pkt_header_and_body + bytes([csum]), use_cache=False)
    assert p_obs.exit_code == 0
    assert p_obs.stdout == b"t3 000a0d1aff\n"
