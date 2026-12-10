"""Experiment configuration: JSON file + environment-variable overrides.

Model endpoint settings come from environment variables (never committed):
    RECON_BASE_URL     OpenAI-compatible base URL (e.g. https://host/v1)
    RECON_MODEL        model id
    RECON_API_KEY      optional; local endpoints often need none
    RECON_API_KEY_FILE optional; path to a file containing the key text
    RECON_EXTRA_HEADERS optional JSON object of extra HTTP headers
    RECON_EXTRA_BODY   optional JSON object merged over the config file's
                       backend.extra_body (env wins per key; a '{}' value
                       never discards config-file settings).  Keys that
                       would override request parameters owned by the
                       client (model, messages, temperature, max_tokens,
                       stream, seed) are rejected.
    RECON_MAX_TOKENS   optional positive integer overriding backend.max_tokens
                       (bounded by a runaway guard, not a provider limit)

No network call is ever made unless a base URL has been configured.
"""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

from . import ALL_ARMS
from .backend import DEFAULT_GEMINI_MODEL, RESERVED_PAYLOAD_KEYS

_ARM_ALIASES: dict[str, str] = {
    "A": "A",
    "B": "B",
    "C": "C",
    "D": "D",
    "armA": "A",
    "armB": "B",
    "armC": "C",
    "armD": "D",
    "coordinated": "D",
}


def normalize_arm(arm: str) -> str:
    """Resolve an arm identifier (or alias like 'armD'/'coordinated') to canonical A/B/C/D."""
    cleaned = str(arm).strip()
    resolved = _ARM_ALIASES.get(cleaned)
    if resolved is None or resolved not in ALL_ARMS:
        raise ValueError(f"unknown arm: {arm}")
    return resolved

# runaway guard only; not a provider-specific limit
MAX_TOKENS_FLOOR = 1
MAX_TOKENS_CEILING = 1_000_000


@dataclasses.dataclass
class BackendConfig:
    kind: str = "openai_compat"  # or "mock"
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    extra_headers: dict[str, str] = dataclasses.field(default_factory=dict)
    temperature: float = 0.0
    seed: int | None = None
    max_tokens: int = 4096
    timeout_s: float = 180.0
    max_http_attempts: int = 4
    extra_body: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Committed config-file value of ``max_tokens``, captured *before* any
    # RECON_MAX_TOKENS override is applied.  It is what the preregistration
    # states, while ``max_tokens`` is what would actually be executed; the
    # two must be identical at launch time.  Never part of describe(),
    # run_result.json, experiment_config.json or the ledger config, so it can
    # never perturb an artifact.
    committed_max_tokens: int | None = None

    @property
    def configured(self) -> bool:
        # The Pi backend uses the locally installed Pi CLI and Gemini resolves
        # GEMINI_API_KEY / .secrets/gemini_api_key.txt at backend instantiation,
        # so both are considered configured without RECON_BASE_URL.
        return bool(
            self.kind in ("mock", "pi", "gemini") or (self.base_url and self.model)
        )

    def describe(self) -> dict[str, Any]:
        """Secret-free description for logs/reports/ledger."""
        return {
            "kind": self.kind,
            "base_url": self.base_url,
            "model": self.model,
            "api_key": "set" if self.api_key else "unset",
            "extra_headers": sorted(self.extra_headers.keys()),
            "extra_body": self.extra_body,
            "temperature": self.temperature,
            "seed": self.seed,
            "max_tokens": self.max_tokens,
            "timeout_s": self.timeout_s,
            "max_http_attempts": self.max_http_attempts,
        }


@dataclasses.dataclass
class Budgets:
    rounds_max: int = 3
    counterexamples_per_round: int = 3
    model_calls_max_per_run: int = 12
    compile_repair_attempts: int = 1
    wall_clock_max_s_per_run: int = 900
    oracle_exec_max_per_run: int = 4000
    candidate_exec_max_per_run: int = 4000


@dataclasses.dataclass
class ProcessLimits:
    timeout_s: float = 2.0
    mem_mb: int = 512
    out_cap_bytes: int = 1_048_576


@dataclasses.dataclass
class ExperimentConfig:
    experiment_id: str = "pilot"
    targets: list[str] = dataclasses.field(
        default_factory=lambda: ["pktdec", "binint", "rld", "cksum", "kvparse"]
    )
    n_initial: int = 20
    n_refinement: int = 100
    n_heldout: int = 200
    repetitions: int = 2
    arms: list[str] = dataclasses.field(default_factory=lambda: ["A", "B", "C"])
    generator_seed: int = 20261015
    model_seed: int = 777
    budgets: Budgets = dataclasses.field(default_factory=Budgets)
    process: ProcessLimits = dataclasses.field(default_factory=ProcessLimits)
    backend: BackendConfig = dataclasses.field(default_factory=BackendConfig)

    def to_dict(self, redact: bool = True) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        if redact:
            d["backend"] = self.backend.describe()
        return d


def _apply_env(backend: BackendConfig) -> None:
    # capture the committed (config-file) value before any override, so a
    # silent divergence between preregistration and execution is detectable
    backend.committed_max_tokens = backend.max_tokens
    base = os.environ.get("RECON_BASE_URL", "").strip()
    if base:
        backend.base_url = base.rstrip("/")
    model = os.environ.get("RECON_MODEL", "").strip()
    if model:
        backend.model = model
    key = os.environ.get("RECON_API_KEY", "").strip()
    if not key:
        kf = os.environ.get("RECON_API_KEY_FILE", "").strip()
        if kf:
            key = Path(kf).read_text().strip()
    backend.api_key = key
    hdrs = os.environ.get("RECON_EXTRA_HEADERS", "").strip()
    if hdrs:
        try:
            parsed = json.loads(hdrs)
            if isinstance(parsed, dict):
                backend.extra_headers = {str(k): str(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            pass  # ignore malformed headers rather than crash before configuration is needed
    extra = os.environ.get("RECON_EXTRA_BODY", "").strip()
    if extra:
        try:
            parsed = json.loads(extra)
        except json.JSONDecodeError:
            raise ValueError(
                "RECON_EXTRA_BODY is not valid JSON; refusing to guess"
            ) from None
        if not isinstance(parsed, dict):
            raise ValueError("RECON_EXTRA_BODY must be a JSON object")
        # Merge over the config-file value (env wins per key).  An empty
        # env object ('{}') must never discard config-file settings — that
        # silent replacement re-enabled the provider's reasoning channel.
        merged = dict(backend.extra_body)
        merged.update(parsed)
        backend.extra_body = merged
    mt = os.environ.get("RECON_MAX_TOKENS", "").strip()
    if mt:
        try:
            backend.max_tokens = int(mt)
        except ValueError:
            raise ValueError(
                "RECON_MAX_TOKENS must be a positive integer") from None
    # Only an unconfigured OpenAI-compatible backend degrades to mock.  The Pi
    # and Gemini backends resolve their own local CLI / secret sources and must
    # not be silently replaced.
    if backend.kind == "gemini" and not backend.model:
        backend.model = (
            os.environ.get("RECONX_GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
        )
    if backend.kind == "openai_compat" and not backend.base_url:
        backend.kind = "mock"  # never configured -> only mock backend is available


def _validate_backend(backend: BackendConfig) -> None:
    """Validate effective backend settings after file + env resolution."""
    valid_kinds = ("mock", "openai_compat", "pi", "gemini")
    if backend.kind not in valid_kinds:
        raise ValueError(
            f"unknown backend.kind {backend.kind!r}; expected one of {valid_kinds}")
    if not isinstance(backend.max_tokens, int) or not (
            MAX_TOKENS_FLOOR <= backend.max_tokens <= MAX_TOKENS_CEILING):
        raise ValueError(
            "backend.max_tokens must be an integer in "
            f"[{MAX_TOKENS_FLOOR}, {MAX_TOKENS_CEILING}]")
    if not isinstance(backend.extra_body, dict):
        # config convention: ValueError for malformed configuration values
        raise ValueError("backend.extra_body must be a JSON object")  # noqa: TRY004
    clash = sorted(set(backend.extra_body) & RESERVED_PAYLOAD_KEYS)
    if clash:
        raise ValueError(
            "backend.extra_body may not override request parameters: "
            + ", ".join(clash))


def load_config(path: str | Path | None = None) -> ExperimentConfig:
    cfg = ExperimentConfig()
    if path is not None:
        raw = json.loads(Path(path).read_text())
        known = {f.name for f in dataclasses.fields(ExperimentConfig)}
        for k, v in raw.items():
            if k not in known:
                raise ValueError(f"unknown config key: {k}")
            if k == "budgets":
                cfg.budgets = Budgets(**v)
            elif k == "process":
                cfg.process = ProcessLimits(**v)
            elif k == "backend":
                bk = {kk: vv for kk, vv in v.items()
                      if kk in {f.name for f in dataclasses.fields(BackendConfig)}}
                cfg.backend = BackendConfig(**bk)
            else:
                setattr(cfg, k, v)
    _apply_env(cfg.backend)
    _validate_backend(cfg.backend)
    if cfg.n_heldout <= cfg.n_initial:
        raise ValueError("held-out set must be larger than the initial example set")
    cfg.arms = [normalize_arm(arm) for arm in cfg.arms]
    return cfg
