"""Unit tests for the Pi backend adapter (``src/reconx/pi_backend.py``).

All Pi subprocess invocations are mocked: no live model calls are made, no
credentials are touched, and the Kilo backend is never exercised by these
tests.
"""

from __future__ import annotations

from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

import pytest

from reconx.backend import BackendError
from reconx.config import (
    BackendConfig,
    ExperimentConfig,
    _validate_backend,
    load_config,
)
from reconx.pi_backend import PiBackend
from reconx.runner import make_backend

# --------------------------------------------------------------------------- helpers

def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> CompletedProcess:
    return CompletedProcess(args=["pi"], returncode=returncode,
                            stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _mock_pi_on_path(monkeypatch):
    monkeypatch.setattr(
        "reconx.pi_backend.shutil.which",
        lambda name: "/usr/bin/pi" if name == "pi" else None,
    )


# ------------------------------------------------------------------ construction

def test_pi_backend_defaults_to_xhigh_thinking():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    assert backend.model == "opencode-acp/opencode/space-bunny-free"
    assert backend.model_id == backend.model
    assert backend.thinking == "xhigh"
    assert backend.experimental is True
    assert backend.pi_bin is not None


def test_pi_backend_thinking_is_configurable():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free",
                        thinking="high", timeout_s=60.0)
    assert backend.thinking == "high"
    assert backend.timeout == 60.0


def test_pi_backend_empty_model_raises():
    with pytest.raises(BackendError):
        PiBackend(model="")
    with pytest.raises(BackendError):
        PiBackend(model="   ")


# ------------------------------------------------- configuration / selection

def test_config_pi_kind_is_configured():
    cfg = BackendConfig(kind="pi", model="opencode-acp/opencode/space-bunny-free")
    assert cfg.configured is True


def test_config_unknown_kind_rejected():
    cfg = BackendConfig(kind="bogus", model="x")
    with pytest.raises(ValueError, match="unknown backend.kind"):
        _validate_backend(cfg)


def test_load_config_pi_roundtrip(tmp_path):
    p = tmp_path / "cfg.json"
    p.write_text('{"backend": {"kind": "pi", "model": "opencode-acp/opencode/space-bunny-free"}}')
    cfg = load_config(p)
    assert cfg.backend.kind == "pi"
    assert cfg.backend.model == "opencode-acp/opencode/space-bunny-free"


def test_make_backend_returns_pi_backend():
    cfg = ExperimentConfig()
    cfg.backend.kind = "pi"
    cfg.backend.model = "opencode-acp/opencode/space-bunny-free"
    be = make_backend(cfg)
    assert isinstance(be, PiBackend)
    assert be.thinking == "xhigh"


# --------------------------------------------------------- response normalization

def test_successful_response_normalized():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    with patch("reconx.pi_backend.subprocess.run",
               return_value=_cp(0, "the candidate source\n", "")):
        resp = backend.chat([{"role": "user", "content": "write code"}])
    assert resp.ok is True
    assert resp.text == "the candidate source\n"
    assert resp.error is None
    assert resp.model == "opencode-acp/opencode/space-bunny-free"
    assert resp.finish_reason == "stop"
    assert resp.content_chars == len("the candidate source\n")
    assert resp.usage_available is False


def test_system_prompt_is_delivered_separately():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        return _cp(0, "ok\n", "")

    with patch("reconx.pi_backend.subprocess.run", side_effect=fake_run):
        backend.chat([
            {"role": "system", "content": "You are the Analyst."},
            {"role": "user", "content": "review the evidence."},
        ])
    args = captured["args"]
    assert "--system-prompt" in args
    si = args.index("--system-prompt")
    assert args[si + 1] == "You are the Analyst."
    assert "--" in args
    assert args[-1] == "review the evidence."
    assert "--thinking" in args and args[args.index("--thinking") + 1] == "xhigh"
    # No shell: every argument is a separate list element (safe handling).
    assert all(isinstance(a, str) for a in args)


def test_no_silent_fallback_to_kilo():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    # PiBackend is a distinct class with no reference to the Kilo/OpenAI
    # backend and no fallback path.
    from reconx.backend import OpenAICompatBackend
    assert not isinstance(backend, OpenAICompatBackend)
    assert "openai_compat" not in backend.describe()["kind"]


# ------------------------------------------------------------ failure categories

def test_nonzero_exit_is_cli_failure_not_success():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    with patch("reconx.pi_backend.subprocess.run",
               return_value=_cp(1, "", "503: {\"code\":\"server_error\"}")):
        resp = backend.chat([{"role": "user", "content": "hi"}])
    assert resp.ok is False
    assert resp.text == ""
    assert "pi CLI exited 1" in resp.error
    assert resp.finish_reason is None


def test_timeout_is_recorded_separately():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free", timeout_s=5.0)
    with patch("reconx.pi_backend.subprocess.run",
               side_effect=TimeoutExpired(cmd="pi", timeout=5.0,
                                          stderr="timed out")):
        resp = backend.chat([{"role": "user", "content": "hi"}])
    assert resp.ok is False
    assert "timeout" in resp.error.lower()


def test_empty_response_is_rejected():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    with patch("reconx.pi_backend.subprocess.run",
               return_value=_cp(0, "", "")):
        resp = backend.chat([{"role": "user", "content": "hi"}])
    assert resp.ok is False
    assert "empty response" in resp.error


def test_pi_not_found_is_recorded_not_invented():
    with patch("reconx.pi_backend.shutil.which", return_value=None):
        backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
        assert backend.pi_bin is None
        resp = backend.chat([{"role": "user", "content": "hi"}])
    assert resp.ok is False
    assert "pi CLI not found" in resp.error


# ----------------------------------------------------- usage / metadata

def test_usage_is_unavailable_not_invented():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    with patch("reconx.pi_backend.subprocess.run",
               return_value=_cp(0, "answer\n", "")):
        resp = backend.chat([{"role": "user", "content": "hi"}])
    assert resp.usage_available is False
    assert resp.usage_dict()["available"] is False


def test_describe_contains_no_secrets():
    backend = PiBackend(model="opencode-acp/opencode/space-bunny-free")
    d = backend.describe()
    redacted = {k: v for k, v in d.items() if k != "max_tokens"}
    for key in ("api_key", "key", "token", "secret", "password"):
        assert key not in str(redacted).lower(), f"secret key leaked: {key}"
    assert d["kind"] == "pi"
    assert d["model"] == "opencode-acp/opencode/space-bunny-free"
    assert d["thinking"] == "xhigh"
    assert d["experimental"] is True


# ----------------------------------------------------- kilo unchanged

def test_kilo_openai_compat_backend_still_works():
    # Existing configurations and commands must continue to work unmodified.
    cfg = BackendConfig(kind="openai_compat", base_url="https://example.test/v1",
                        model="cohere/north-mini-code:free")
    assert cfg.configured is True
    be = make_backend(type("C", (), {"backend": cfg})())
    from reconx.backend import OpenAICompatBackend
    assert isinstance(be, OpenAICompatBackend)
