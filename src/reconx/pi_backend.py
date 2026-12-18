"""Pi CLI model backend.

Obtains model responses through the installed Pi stack (the ``pi`` CLI) and its
configured provider, rather than through a direct HTTP endpoint.  ReconX
remains the orchestrator; Pi is strictly the model-invocation layer.

The adapter invokes Pi noninteractively, one turn per call::

    pi --print --no-session --model <model> --thinking <level>
       [--system-prompt <system>] --mode text -- <user prompt>

It captures stdout, stderr, exit status and elapsed time separately.  It never
falls back to Kilo or any other model, never reinterprets an unsuccessful call
as a successful reconstruction, and never logs secrets or credentials.

Usage of Pi's own thinking level (e.g. ``xhigh``) is requested through the
``--thinking`` flag; the adapter does not inject reasoning text into the
response and treats whatever Pi returns on stdout as the model's answer.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from typing import Any

from .backend import BackendBase, BackendError, ModelResponse

Messages = Sequence[Mapping[str, str]]

_PI_BIN = "pi"
_DEFAULT_THINKING = "xhigh"
_STDERR_TRIM = 500


class PiBackend(BackendBase):
    """Model backend that talks to the local Pi stack via its CLI."""

    experimental = True

    def __init__(self, model: str, thinking: str | None = None,
                 timeout_s: float = 180.0, max_tokens: int = 16384):
        if not model or not model.strip():
            raise BackendError("Pi backend requires a model id (backend.model)")
        self.model = model.strip()
        self.model_id = self.model
        self.thinking = (thinking or _DEFAULT_THINKING).strip()
        self.timeout = float(timeout_s)
        self.max_tokens = int(max_tokens)
        self.pi_bin = shutil.which(_PI_BIN)

    def describe(self) -> dict[str, Any]:
        """Secret-free description safe for logs, prompts and the ledger."""
        return {
            "kind": "pi",
            "pi_bin": self.pi_bin or "not found",
            "model": self.model,
            "thinking": self.thinking,
            "timeout_s": self.timeout,
            "max_tokens": self.max_tokens,
            "experimental": True,
        }

    def chat(self, messages: Messages, *, role: str | None = None,
             seed: int | None = None) -> ModelResponse:
        """Send one turn to Pi and return a normalized :class:`ModelResponse`.

        Pi's CLI does not expose a seed parameter, so ``seed`` is accepted for
        interface compatibility but not forwarded; Pi's own sampling is used.
        """
        del role, seed  # Pi CLI is single-turn; role is encoded via --system-prompt.
        start = time.monotonic()
        system, user = self._split_messages(messages)

        if self.pi_bin is None:
            return self._failure(
                start, "pi CLI not found on PATH; install Pi or use the kilo backend",
                attempts=1,
            )

        args = [self.pi_bin, "--print", "--no-session",
                "--model", self.model, "--thinking", self.thinking,
                "--mode", "text"]
        if system:
            args += ["--system-prompt", system]
        args += ["--", user]

        attempts = 1
        try:
            proc = subprocess.run(
                args, capture_output=True, text=True, timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stderr = exc.stderr if isinstance(exc.stderr, str) else ""
            return self._failure(
                start, f"pi CLI timeout after {self.timeout}s: {self._trim(stderr)}",
                attempts=1,
            )
        except OSError as exc:
            return self._failure(
                start, f"pi CLI invocation failed: {type(exc).__name__}",
                attempts=1,
            )

        latency_ms = int((time.monotonic() - start) * 1000)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""

        if proc.returncode != 0:
            # Provider failure / CLI failure / auth error: never a success.
            return ModelResponse(
                text="", ok=False, model=self.model,
                error=self._error_text(proc.returncode, stderr, stdout),
                usage_available=False, http_attempts=attempts,
                latency_ms=latency_ms, finish_reason=None,
            )

        if not stdout.strip():
            return ModelResponse(
                text="", ok=False, model=self.model,
                error="empty response: pi CLI exited 0 with no stdout",
                usage_available=False, http_attempts=attempts,
                latency_ms=latency_ms, finish_reason=None,
            )

        return ModelResponse(
            text=stdout, ok=True, model=self.model, error=None,
            usage_available=False, http_attempts=attempts,
            latency_ms=latency_ms, finish_reason="stop",
            content_chars=len(stdout),
        )

    # ------------------------------------------------------------------ internals

    @staticmethod
    def _split_messages(messages: Messages) -> tuple[str, str]:
        """Separate system instruction(s) from user content(s).

        Pi's CLI is single-turn: the system text is delivered via
        ``--system-prompt`` and the user text as the trailing positional
        message, preserving the Analyst/Implementer role distinction.
        """
        system_parts: list[str] = []
        user_parts: list[str] = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if not isinstance(content, str):
                continue
            if str(m.get("role", "user")) == "system":
                system_parts.append(content)
            else:
                user_parts.append(content)
        return "\n".join(system_parts), "\n".join(user_parts)

    @staticmethod
    def _trim(text: str, n: int = _STDERR_TRIM) -> str:
        text = " ".join(text.split())
        return text if len(text) <= n else text[:n] + " ..."

    def _failure(self, start: float, error: str, *, attempts: int) -> ModelResponse:
        latency_ms = int((time.monotonic() - start) * 1000)
        return ModelResponse(
            text="", ok=False, model=self.model, error=error,
            usage_available=False, http_attempts=attempts,
            latency_ms=latency_ms, finish_reason=None,
        )

    @staticmethod
    def _error_text(returncode: int, stderr: str, stdout: str) -> str:
        detail = stderr or stdout or "(no output)"
        return f"pi CLI exited {returncode}: {PiBackend._trim(detail)}"
