"""Model backends.

Two implementations:

* ``OpenAICompatBackend`` — a plain HTTP client for any OpenAI-compatible
  ``/chat/completions`` endpoint.  Used only when RECON_BASE_URL/RECON_MODEL
  are configured.  Records provider token usage when the endpoint returns it;
  otherwise usage is reported as unavailable (never invented).
* ``MockBackend`` — NON-EXPERIMENTAL.  Deterministic canned replies used by
  ``python -m reconx smoke`` to check the pipeline end to end.  Runs produced
  with it are never evidence: every record carries ``experimental=false`` and
  reports label the decision NON-EXPERIMENTAL.

Secrets: the API key is never printed, never written to prompt logs (see
``describe()``), and is scrubbed from error messages.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

Messages = Sequence[Mapping[str, str]]

# Request parameters owned by ``chat()``; ``extra_body`` may never set them
# (it would silently override the recorded configuration).  Enforced at
# config load (ValueError) and in the backend (BackendError).
RESERVED_PAYLOAD_KEYS = frozenset(
    {"model", "messages", "temperature", "max_tokens", "stream", "seed"})

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_SECRETS_PATH = (
    Path(__file__).resolve().parents[2] / ".secrets" / "gemini_api_key.txt"
)


class BackendError(RuntimeError):
    """Configuration-level backend failure (raised before any request)."""


@dataclass
class ModelResponse:
    text: str
    ok: bool
    model: str
    error: str | None = None
    usage_available: bool = False
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    http_attempts: int = 0
    latency_ms: int | None = None
    finish_reason: str | None = None
    response_model: str | None = None
    content_chars: int = 0
    reasoning_field_chars: int | None = None

    def usage_dict(self) -> dict[str, Any]:
        if not self.usage_available:
            return {"available": False, "reason": "provider returned no usage"}
        return {
            "available": True,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
        }

    def diagnostics_dict(self) -> dict[str, Any]:
        """Bounded, secret-free response diagnostics for prompts/ledger."""
        return {
            "finish_reason": self.finish_reason,
            "response_model": self.response_model,
            "content_chars": self.content_chars,
            "reasoning_field_chars": self.reasoning_field_chars,
            "usage": self.usage_dict(),
        }


class BackendBase:
    """Common interface used by the arm orchestrator."""

    model_id: str = "unknown"
    experimental: bool = True

    def describe(self) -> dict[str, Any]:
        raise NotImplementedError

    def chat(self, messages: Messages, *, role: str | None = None,
             seed: int | None = None) -> ModelResponse:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# NON-EXPERIMENTAL mock backend (pipeline checks only, never evidence)
# ---------------------------------------------------------------------------

_MOCK_C_SOURCE = """\
#include <stdio.h>

int main(void) {
    int ch;
    while ((ch = getchar()) != EOF) {
        putchar(ch);
    }
    if (fflush(stdout) != 0) {
        return 2;
    }
    return 0;
}
"""

_MOCK_C_SOURCE_BUFFERED = """\
#include <stdio.h>

int main(void) {
    unsigned char buf[256];
    size_t n;
    while ((n = fread(buf, 1, sizeof(buf), stdin)) > 0) {
        if (fwrite(buf, 1, n, stdout) != n) {
            return 2;
        }
    }
    if (fflush(stdout) != 0) {
        return 2;
    }
    return 0;
}
"""

_MOCK_ANALYST_REPLY = """\
## SPEC
The program reads all bytes from standard input and writes them unchanged
to standard output, then exits 0. (mock specification)

```json
{"claims": [{"text": "stdin is copied verbatim to stdout", "scope": "all inputs", "status": "Unknown", "supporting_evidence": [], "contradicting_evidence": [], "notes": "mock backend"}]}
```
"""


def _extract_mock_citable_ids(user_text: str) -> list[str]:
    if "CITABLE EVIDENCE IDS" not in user_text:
        return []
    after = user_text.split("CITABLE EVIDENCE IDS", 1)[1]
    for marker in ("\nLEDGER -", "\n====="):
        if marker in after:
            after = after.split(marker, 1)[0]
    ids: list[str] = []
    for ln in after.splitlines():
        s = ln.strip()
        if s.startswith("- ") and not s.startswith("- (none"):
            ids.append(s[2:].strip())
    return ids


def _mock_planner_reply(user_text: str) -> str:
    import json

    allowed: list[str] = []
    if "ALLOWED_ACTIONS" in user_text:
        block = user_text.split("ALLOWED_ACTIONS", 1)[1].split("CITABLE EVIDENCE IDS", 1)[0]
        for ln in block.splitlines():
            s = ln.strip()
            if s.startswith("- "):
                allowed.append(s[2:].strip())
    priority = (
        "INSPECT_STATIC",
        "PROBE_DYNAMIC",
        "REPAIR_COMPILE",
        "IMPLEMENT_CANDIDATES",
        "REFINE_SPEC",
        "TERMINATE",
    )
    chosen = next((a for a in priority if a in allowed), "TERMINATE")
    citable = _extract_mock_citable_ids(user_text)
    tk = 2 if chosen == "IMPLEMENT_CANDIDATES" else 1
    return json.dumps(
        {
            "schema_version": "recon-plan-v1",
            "action": chosen,
            "tournament_k": tk,
            "rationale": f"mock coordinator selected {chosen}",
            "focus_evidence_ids": citable[:2],
        }
    )


def _mock_tool_analyst_delta(user_text: str) -> str:
    import json

    citable = _extract_mock_citable_ids(user_text)
    if not citable or "Mock boundary note:" in user_text:
        return json.dumps(
            {
                "schema_version": "recon-delta-v2",
                "spec_delta": [],
                "no_change": True,
                "justification": "mock specification already incorporates tool observations",
                "evidence_ids": citable[:1],
            }
        )
    return json.dumps(
        {
            "schema_version": "recon-delta-v2",
            "spec_delta": [
                {
                    "op": "add",
                    "text": f"Mock boundary note: verified against {citable[0]}.",
                }
            ],
            "no_change": False,
            "justification": f"incorporated dynamic/counterexample observation {citable[0]}",
            "evidence_ids": [citable[0]],
        }
    )


def _mock_agent_policy_reply(role: str, user_text: str) -> str:
    citable = _extract_mock_citable_ids(user_text)
    if not citable:
        citable = re.findall(r"\b[A-Za-z0-9_]+#(?:obs|cex)\d+\b(?!#oracle)", user_text)
    if role.endswith(":evaluate"):
        refs = re.findall(r"\bact-\d{4}-[0-9a-f]{16}\b", user_text)
        return json.dumps(
            {
                "preferred_action_ref": refs[0] if refs else None,
                "utility_bonus": 1.25,
                "rationale": "mock LLM semantic utility evaluation over visible CTAP pool",
            }
        )
    return json.dumps(
        {
            "hypothesis": "mock LLM protocol hypothesis grounded in cited observations",
            "focus_evidence_ids": citable[:2],
            "probe_k": 2,
            "tournament_k": 2,
            "selection_reason": "llm_targeted_boundary",
            "probe_inputs_hex": ["00", "ff00"],
        }
    )


class MockBackend(BackendBase):
    """Deterministic canned replies. NON-EXPERIMENTAL — never evidence."""

    experimental = False

    def __init__(self, seed: int | None = None, max_tokens: int = 4096):
        self.seed = seed
        self.max_tokens = int(max_tokens)
        self.model_id = "mock-nonexperimental"

    def describe(self) -> dict[str, Any]:
        return {
            "kind": "mock",
            "model": self.model_id,
            "seed": self.seed,
            # recorded for schema uniformity only: the mock backend issues no
            # request, so the cap has no effect on its output
            "max_tokens": self.max_tokens,
            "experimental": False,
            "warning": "NON-EXPERIMENTAL: pipeline checks only, never evidence",
        }

    def chat(self, messages: Messages, *, role: str | None = None,
             seed: int | None = None) -> ModelResponse:
        start = time.monotonic()
        user_text = str(messages[-1].get("content", "")) if messages else ""
        if role == "planner":
            text = _mock_planner_reply(user_text)
        elif role and role.startswith("ctap_agent:"):
            text = _mock_agent_policy_reply(role, user_text)
        elif role == "analyst":
            if (
                "recon-delta-v2" in user_text
                and "TOOL AGENT EVIDENCE SUMMARY:" in user_text
            ):
                text = _mock_tool_analyst_delta(user_text)
            else:
                text = _MOCK_ANALYST_REPLY
        else:
            c_src = (
                _MOCK_C_SOURCE_BUFFERED
                if (
                    "TOURNAMENT CANDIDATE SYNTHESIS" in user_text
                    and "strategy=defensive_boundary" in user_text
                )
                else _MOCK_C_SOURCE
            )
            text = f"Mock candidate implementation.\n\n```c\n{c_src}```\n"
        return ModelResponse(
            text=text,
            ok=True,
            model=self.model_id,
            error=None,
            usage_available=False,  # no provider => usage genuinely unavailable
            http_attempts=1,
            latency_ms=int((time.monotonic() - start) * 1000),
            finish_reason="stop",
        )


# ---------------------------------------------------------------------------
# OpenAI-compatible HTTP backend
# ---------------------------------------------------------------------------

_RETRYABLE = {429}


def _extract_content(content: object) -> tuple[str | None, str | None]:
    """Extract answer text from ``message.content``.

    Returns ``(text, error)``.  Only unambiguous OpenAI-compatible formats
    are accepted: a non-empty string, or a list of text parts
    (``{"type": "text", "text": "..."}``, type may be omitted when a
    string ``text`` field is present).  Anything else is rejected with an
    explicit error rather than coerced, so no arbitrary object can ever
    silently become candidate source code or a specification.
    """
    if content is None or content == "":
        return None, None
    if isinstance(content, str):
        return content, None
    if isinstance(content, list):
        if not content:
            return None, None
        texts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                return None, ("unsupported structured content format "
                              f"(part of type {type(part).__name__})")
            ptype = part.get("type", "text")
            ptext = part.get("text")
            if ptype != "text" or not isinstance(ptext, str):
                kinds = sorted({
                    str(p.get("type", "?")) if isinstance(p, dict)
                    else type(p).__name__ for p in content})
                return None, ("unsupported structured content format "
                              f"(part types: {', '.join(kinds[:8])})")
            texts.append(ptext)
        return "".join(texts), None
    return None, f"unsupported message content type: {type(content).__name__}"


class OpenAICompatBackend(BackendBase):
    """Minimal OpenAI-compatible chat-completions client with bounded retries."""

    experimental = True

    def __init__(self, base_url: str, model: str, api_key: str | None = None,
                 extra_headers: dict[str, str] | None = None,
                 timeout: float = 180.0, retries: int = 3,
                 temperature: float = 0.0, seed: int | None = None,
                 max_tokens: int = 4096,
                 extra_body: dict[str, Any] | None = None):
        base_url = (base_url or "").strip().rstrip("/")
        model = (model or "").strip()
        if not base_url or not model:
            raise BackendError(
                "OpenAI-compatible backend requires base_url and model "
                "(set RECON_BASE_URL and RECON_MODEL)")
        self.base_url = base_url
        self.model = model
        self.model_id = model
        self.api_key = (api_key or "").strip() or None
        self.extra_headers = dict(extra_headers or {})
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.temperature = float(temperature)
        self.seed = seed
        self.max_tokens = int(max_tokens)
        self.extra_body = dict(extra_body or {})
        clash = sorted(set(self.extra_body) & RESERVED_PAYLOAD_KEYS)
        if clash:
            raise BackendError(
                "extra_body may not override request parameters: "
                + ", ".join(clash))

    def describe(self) -> dict[str, Any]:
        """Secret-free description (safe for logs, prompts and the ledger)."""
        return {
            "kind": "openai_compat",
            "base_url": self.base_url,
            "model": self.model,
            "api_key": "set" if self.api_key else "unset",
            "extra_headers": sorted(self.extra_headers.keys()),
            "temperature": self.temperature,
            "seed": self.seed,
            "max_tokens": self.max_tokens,
            "timeout_s": self.timeout,
            "max_http_attempts": self.retries + 1,
            "extra_body": self.extra_body,
            "experimental": True,
        }

    def _scrub(self, text: str) -> str:
        if self.api_key:
            text = text.replace(self.api_key, "***")
        return text

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        for k, v in self.extra_headers.items():
            headers[str(k)] = str(v)
        return headers

    def chat(self, messages: Messages, *, role: str | None = None,
             seed: int | None = None) -> ModelResponse:
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(m) for m in messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        effective_seed = seed if seed is not None else self.seed
        if effective_seed is not None:
            payload["seed"] = effective_seed
        # provider-specific knobs (e.g. reasoning_effort: none to disable
        # invisible reasoning channels that would otherwise consume the
        # completion budget before any content is emitted)
        payload.update(self.extra_body)

        attempts = 0
        start = time.monotonic()
        last_error = "request not attempted"
        for attempt in range(self.retries + 1):
            attempts += 1
            try:
                resp = requests.post(url, json=payload, headers=self._headers(),
                                     timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = f"network error: {type(exc).__name__}"
                if attempt < self.retries:
                    time.sleep(min(2 ** attempt, 8))
                continue
            if resp.status_code == 200:
                return self._parse(resp, attempts, start)
            last_error = f"HTTP {resp.status_code}: {self._provider_error(resp)}"
            retryable = resp.status_code in _RETRYABLE or resp.status_code >= 500
            if retryable and attempt < self.retries:
                time.sleep(min(2 ** attempt, 8))
                continue
            break  # non-retryable (e.g. auth/config errors): fail fast
        return ModelResponse(
            text="", ok=False, model=self.model, error=last_error,
            usage_available=False, http_attempts=attempts,
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    def _provider_error(self, resp: requests.Response) -> str:
        """Bounded, scrubbed provider error text from a non-200 body."""
        try:
            data = resp.json()
        except ValueError:
            return self._scrub(resp.text[:300])
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                parts = [str(err[k])[:200] for k in ("type", "message")
                         if isinstance(err.get(k), str)]
                if parts:
                    return self._scrub("; ".join(parts))
            if isinstance(err, str) and err:
                return self._scrub(err[:200])
        return self._scrub(resp.text[:300])

    def _parse(self, resp: requests.Response, attempts: int,
               start: float) -> ModelResponse:
        latency = int((time.monotonic() - start) * 1000)
        try:
            data = resp.json()
        except ValueError:
            return ModelResponse(
                text="", ok=False, model=self.model,
                error=self._scrub("response was not valid JSON"),
                usage_available=False, http_attempts=attempts, latency_ms=latency,
            )
        if not isinstance(data, dict):
            return ModelResponse(
                text="", ok=False, model=self.model,
                error=f"response JSON was not an object "
                      f"(got {type(data).__name__})",
                usage_available=False, http_attempts=attempts, latency_ms=latency,
            )
        # Usage is parsed BEFORE any early return so error responses keep it.
        raw_usage = data.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        pt = usage.get("prompt_tokens") \
            if isinstance(usage.get("prompt_tokens"), int) else None
        ct = usage.get("completion_tokens") \
            if isinstance(usage.get("completion_tokens"), int) else None
        rt = None
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict) and \
                isinstance(details.get("reasoning_tokens"), int):
            rt = details["reasoning_tokens"]
        response_model = str(data.get("model", self.model))
        base: dict[str, Any] = {
            "model": response_model, "response_model": response_model,
            "http_attempts": attempts, "latency_ms": latency,
            "usage_available": bool(usage), "prompt_tokens": pt,
            "completion_tokens": ct, "reasoning_tokens": rt,
        }
        raw_choices = data.get("choices")
        choices: list[Any] = raw_choices if isinstance(raw_choices, list) else []
        first = choices[0] if choices and isinstance(choices[0], dict) else {}
        finish = first.get("finish_reason") \
            if isinstance(first.get("finish_reason"), str) else None
        raw_msg = first.get("message")
        msg: dict[str, Any] = raw_msg if isinstance(raw_msg, dict) else {}
        # Bounded diagnostics for reasoning-style channels.  Per the
        # OpenAI-compatible contract the answer lives in message.content;
        # reasoning text is recorded (length only) and NEVER substituted.
        reasoning_chars: int | None = None
        for key in ("reasoning", "reasoning_content"):
            val = msg.get(key)
            if isinstance(val, str) and val:
                reasoning_chars = len(val)
                break
        text, content_error = _extract_content(msg.get("content"))
        common = dict(base, finish_reason=finish,
                      reasoning_field_chars=reasoning_chars,
                      content_chars=len(text) if text else 0)
        if not choices:
            # some gateways return HTTP 200 with an error object
            perr = data.get("error")
            if isinstance(perr, dict):
                info = "; ".join(str(perr[k])[:200] for k in ("type", "message")
                                 if isinstance(perr.get(k), str))
            elif isinstance(perr, str):
                info = perr[:200]
            else:
                info = ""
            detail = f"; provider error: {info}" if info else ""
            return ModelResponse(text="", ok=False,
                                 error=self._scrub(
                                     "empty or missing message content "
                                     f"(no choices; finish_reason={finish!r})"
                                     + detail),
                                 **common)
        if content_error is not None:
            return ModelResponse(text="", ok=False,
                                 error=self._scrub(content_error), **common)
        if finish == "length":
            # Output budget hit: the generation is incomplete even when some
            # content was emitted.  Never pass partial C/C++ source or a
            # partial specification on to later experiment stages.
            return ModelResponse(
                text="", ok=False,
                error=self._scrub(
                    "incomplete generation: finish_reason='length' "
                    f"(content_chars={common['content_chars']}, "
                    f"reasoning_field_chars={reasoning_chars}, "
                    f"completion_tokens={ct})"),
                **common)
        if text is None or not text:
            err = ("empty or missing message content "
                   f"(finish_reason={finish!r}"
                   + (f", reasoning_field_chars={reasoning_chars}"
                      if reasoning_chars is not None else "")
                   + (f", completion_tokens={ct}" if ct is not None else "")
                   + ")")
            return ModelResponse(text="", ok=False, error=self._scrub(err),
                                 **common)
        return ModelResponse(text=text, ok=True, error=None, **common)


# ---------------------------------------------------------------------------
# Google Gemini REST backend (GEMINI_API_KEY or .secrets/gemini_api_key.txt)
# ---------------------------------------------------------------------------


def resolve_gemini_api_key(
    api_key: str | None = None,
    *,
    secrets_path: str | Path | None = None,
) -> tuple[str, str]:
    """Resolve Gemini API key from explicit arg, env var, or ``.secrets/gemini_api_key.txt``.

    Returns ``(stripped_key, source_label)``.  Raises a sanitized ``BackendError``
    (never echoing any secret or absolute host path) if no key is configured.
    """
    if api_key is not None and api_key.strip():
        return api_key.strip(), "explicit"
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key, "env:GEMINI_API_KEY"
    candidate_path = (
        Path(secrets_path)
        if secrets_path is not None
        else DEFAULT_GEMINI_SECRETS_PATH
    )
    try:
        if candidate_path.is_file():
            file_key = candidate_path.read_text(encoding="utf-8").strip()
            if file_key:
                return file_key, "file:.secrets/gemini_api_key.txt"
    except OSError as exc:
        raise BackendError(
            f"Gemini API key file unreadable ({type(exc).__name__})"
        ) from None
    raise BackendError(
        "Gemini API key missing: set GEMINI_API_KEY or create .secrets/gemini_api_key.txt"
    )


class GeminiBackend(BackendBase):
    """Minimal Google Gemini ``generateContent`` HTTP backend with strict secret hygiene."""

    experimental = True

    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | None = None,
        secrets_path: str | Path | None = None,
        api_base: str = DEFAULT_GEMINI_API_BASE,
        timeout: float = 180.0,
        retries: int = 3,
        temperature: float = 0.0,
        seed: int | None = None,
        max_tokens: int = 16384,
    ) -> None:
        resolved_key, key_source = resolve_gemini_api_key(
            api_key, secrets_path=secrets_path
        )
        env_model = os.environ.get("RECONX_GEMINI_MODEL", "").strip()
        chosen_model = (
            ((model or "").strip() or env_model or DEFAULT_GEMINI_MODEL)
            .removeprefix("models/")
        )
        self._api_key = resolved_key
        self.key_source = key_source
        self.api_base = (api_base or DEFAULT_GEMINI_API_BASE).strip().rstrip("/")
        self.model = chosen_model
        self.model_id = chosen_model
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.temperature = float(temperature)
        self.seed = seed
        self.max_tokens = int(max_tokens)

    def __repr__(self) -> str:
        return (
            f"GeminiBackend(model={self.model!r}, key_source={self.key_source!r}, "
            f"max_tokens={self.max_tokens})"
        )

    def describe(self) -> dict[str, Any]:
        """Secret-free description for logs, prompts, reports, and ``verify.py``."""
        return {
            "kind": "gemini",
            "api_base": self.api_base,
            "model": self.model,
            "api_key": "set",
            "key_source": self.key_source,
            "temperature": self.temperature,
            "seed": self.seed,
            "max_tokens": self.max_tokens,
            "timeout_s": self.timeout,
            "max_http_attempts": self.retries + 1,
            "experimental": True,
        }

    def _scrub(self, text: str) -> str:
        if self._api_key:
            text = text.replace(self._api_key, "***")
        return text

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

    def _build_payload(
        self, messages: Messages, *, role: str | None, seed: int | None
    ) -> dict[str, Any]:
        sys_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            m_role = str(msg.get("role", "user"))
            m_text = str(msg.get("content", ""))
            if m_role == "system":
                if m_text:
                    sys_parts.append(m_text)
            else:
                g_role = "model" if m_role == "assistant" else "user"
                contents.append({"role": g_role, "parts": [{"text": m_text}]})
        if not contents:
            contents.append({"role": "user", "parts": [{"text": ""}]})

        is_agent_call = bool(role and role.startswith("ctap_agent:"))
        call_max_tokens = min(self.max_tokens, 1024) if is_agent_call else self.max_tokens
        gen_cfg: dict[str, Any] = {
            "temperature": self.temperature,
            "maxOutputTokens": call_max_tokens,
        }
        effective_seed = seed if seed is not None else self.seed
        if effective_seed is not None:
            gen_cfg["seed"] = int(effective_seed)
        if is_agent_call:
            gen_cfg["responseMimeType"] = "application/json"
        if "2.5" in self.model:
            gen_cfg["thinkingConfig"] = {
                "thinkingBudget": 0 if is_agent_call else 1024
            }

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if sys_parts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(sys_parts)}]
            }
        return payload

    def chat(
        self,
        messages: Messages,
        *,
        role: str | None = None,
        seed: int | None = None,
    ) -> ModelResponse:
        url = f"{self.api_base}/models/{self.model}:generateContent"
        payload = self._build_payload(messages, role=role, seed=seed)

        attempts = 0
        start = time.monotonic()
        last_error = "request not attempted"
        for attempt in range(self.retries + 1):
            attempts += 1
            try:
                resp = requests.post(
                    url,
                    json=payload,
                    headers=self._headers(),
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_error = f"network error: {type(exc).__name__}"
                if attempt < self.retries:
                    time.sleep(min(2**attempt, 8))
                continue
            if resp.status_code == 200:
                return self._parse(resp, attempts, start)
            last_error = f"HTTP {resp.status_code}: {self._provider_error(resp)}"
            retryable = resp.status_code in _RETRYABLE or resp.status_code >= 500
            if retryable and attempt < self.retries:
                time.sleep(min(2 ** (attempt + 1), 12))
                continue
            break
        return ModelResponse(
            text="",
            ok=False,
            model=self.model,
            error=self._scrub(last_error),
            usage_available=False,
            http_attempts=attempts,
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    def _provider_error(self, resp: requests.Response) -> str:
        try:
            data = resp.json()
        except ValueError:
            return self._scrub(resp.text[:300])
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                parts = [
                    str(err[k])[:200]
                    for k in ("status", "message")
                    if isinstance(err.get(k), str)
                ]
                if parts:
                    return self._scrub("; ".join(parts))
            if isinstance(err, str) and err:
                return self._scrub(err[:200])
        return self._scrub(resp.text[:300])

    def _parse(
        self, resp: requests.Response, attempts: int, start: float
    ) -> ModelResponse:
        latency = int((time.monotonic() - start) * 1000)
        try:
            data = resp.json()
        except ValueError:
            return ModelResponse(
                text="",
                ok=False,
                model=self.model,
                error="response was not valid JSON",
                usage_available=False,
                http_attempts=attempts,
                latency_ms=latency,
            )
        if not isinstance(data, dict):
            return ModelResponse(
                text="",
                ok=False,
                model=self.model,
                error=f"response JSON was not an object (got {type(data).__name__})",
                usage_available=False,
                http_attempts=attempts,
                latency_ms=latency,
            )

        raw_usage = data.get("usageMetadata")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        pt = (
            usage["promptTokenCount"]
            if isinstance(usage.get("promptTokenCount"), int)
            else None
        )
        ct = (
            usage["candidatesTokenCount"]
            if isinstance(usage.get("candidatesTokenCount"), int)
            else None
        )
        rt = (
            usage["thoughtsTokenCount"]
            if isinstance(usage.get("thoughtsTokenCount"), int)
            else None
        )
        if (
            ct is None
            and pt is not None
            and isinstance(usage.get("totalTokenCount"), int)
        ):
            ct = max(0, int(usage["totalTokenCount"]) - pt - (rt or 0))
        usage_avail = bool(usage and (pt is not None or ct is not None))
        response_model = str(data.get("modelVersion") or self.model)

        raw_cands = data.get("candidates")
        cands = raw_cands if isinstance(raw_cands, list) else []
        first = cands[0] if cands and isinstance(cands[0], dict) else {}
        raw_finish = first.get("finishReason")
        if raw_finish == "STOP":
            finish = "stop"
        elif raw_finish == "MAX_TOKENS":
            finish = "length"
        elif isinstance(raw_finish, str) and raw_finish:
            finish = raw_finish.lower()
        else:
            finish = None

        content_obj = first.get("content")
        parts_raw = (
            content_obj.get("parts")
            if isinstance(content_obj, dict)
            and isinstance(content_obj.get("parts"), list)
            else []
        )
        text_chunks: list[str] = []
        thought_chars = 0
        for part in parts_raw:
            if not isinstance(part, dict):
                continue
            p_text = part.get("text")
            if part.get("thought") is True:
                if isinstance(p_text, str):
                    thought_chars += len(p_text)
                continue
            if isinstance(p_text, str):
                text_chunks.append(p_text)
        text = "".join(text_chunks)
        reasoning_chars = thought_chars if thought_chars > 0 else None

        common: dict[str, Any] = {
            "model": response_model,
            "response_model": response_model,
            "http_attempts": attempts,
            "latency_ms": latency,
            "usage_available": usage_avail,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "reasoning_tokens": rt,
            "finish_reason": finish,
            "content_chars": len(text),
            "reasoning_field_chars": reasoning_chars,
        }
        if not cands:
            fb = data.get("promptFeedback")
            block = (
                fb.get("blockReason")
                if isinstance(fb, dict) and isinstance(fb.get("blockReason"), str)
                else None
            )
            detail = f"; blockReason={block}" if block else ""
            return ModelResponse(
                text="",
                ok=False,
                error=self._scrub(f"empty Gemini candidates{detail}"),
                **common,
            )
        if finish == "length":
            return ModelResponse(
                text="",
                ok=False,
                error=self._scrub(
                    "incomplete generation: finish_reason='length' "
                    f"(content_chars={len(text)}, completion_tokens={ct})"
                ),
                **common,
            )
        if not text:
            return ModelResponse(
                text="",
                ok=False,
                error=self._scrub(
                    f"empty or missing Gemini message content (finish_reason={finish!r})"
                ),
                **common,
            )
        return ModelResponse(text=text, ok=True, error=None, **common)
