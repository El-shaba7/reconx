"""Adapter around the real ReconX Baseline B runner.

The adapter deliberately contains no reconstruction logic. It loads the
existing configuration, validates the target against ReconX's registry, fixes
the matrix to one target / Arm B / one repetition, and calls
``reconx.runner.run_experiment`` with an optional event sink.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reconx.backend import MockBackend
from reconx.config import load_config
from reconx.runner import run_experiment
from reconx.targets import REPO_ROOT, TARGET_IDS

from .artifacts import build_artifacts, cell_dir
from .events import JOURNAL_NAME, JsonlEventSink

DEFAULT_CONFIG = REPO_ROOT / "config" / "pilot.json"
DEFAULT_RUNS_ROOT = REPO_ROOT / "runs"


class AdapterError(RuntimeError):
    pass


class UnknownTargetError(AdapterError):
    pass


class RunExistsError(AdapterError):
    pass


class BackendNotConfiguredError(AdapterError):
    pass


@dataclass(frozen=True)
class LaunchSpec:
    run_id: str
    target: str
    runs_root: Path
    config_path: Path | None = None
    backend_mode: str = "mock"  # "mock" | "config"


def sanitize_error(text: str) -> str:
    """Remove credential-like values from an error string before exposing it."""
    text = str(text)
    text = re.sub(r"(?i)(api[_-]?key|token|secret|password)\s*[=:]\s*\S+", r"\1=<redacted>", text)
    text = re.sub(r"(?i)bearer\s+\S+", "Bearer <redacted>", text)
    text = re.sub(r"(?i)https?://[^\s/@]+:[^\s/@]+@", "https://<redacted>@", text)
    return text[:4000]


class ReconXAdapter:
    def __init__(
        self,
        runs_root: str | Path = DEFAULT_RUNS_ROOT,
        config_path: str | Path | None = None,
    ) -> None:
        self.runs_root = Path(runs_root)
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG

    # ---------------------------------------------------------------- targets
    @staticmethod
    def targets() -> list[dict[str, str]]:
        return [{"id": tid, "label": tid} for tid in TARGET_IDS]

    @staticmethod
    def validate_target(target: str) -> str:
        target = str(target or "").strip()
        if target not in TARGET_IDS:
            raise UnknownTargetError(
                f"unknown target {target!r}; ReconX registry has {list(TARGET_IDS)}")
        return target

    # ------------------------------------------------------------------- run
    def run(self, spec: LaunchSpec) -> dict[str, Any]:
        target = self.validate_target(spec.target)
        runs_root = Path(spec.runs_root)
        run_dir = runs_root / spec.run_id
        if run_dir.exists() and any(run_dir.iterdir()):
            raise RunExistsError(f"run directory already contains artifacts: {run_dir}")

        cfg_path = Path(spec.config_path) if spec.config_path else self.config_path
        if not cfg_path.is_file():
            raise AdapterError(f"ReconX config not found: {cfg_path}")
        cfg = load_config(cfg_path)

        if spec.backend_mode == "mock":
            cfg.backend.kind = "mock"
            cfg.backend.model = cfg.backend.model or "mock-backend-v1"
            backend = MockBackend(seed=cfg.backend.seed,
                                  max_tokens=cfg.backend.max_tokens)
        elif spec.backend_mode == "config":
            # ``load_config`` degrades an unconfigured OpenAI-compatible
            # backend to mock. The Arena must never present that as a real
            # experiment, so reject the ambiguity explicitly.
            if cfg.backend.kind == "mock":
                raise BackendNotConfiguredError(
                    "configured backend resolved to the non-experimental mock "
                    "backend; set RECON_BASE_URL/RECON_MODEL or choose Mock explicitly")
            backend = None
        else:
            raise AdapterError(f"unknown backend mode: {spec.backend_mode!r}")

        # Fix the matrix: exactly Baseline B, one target, one repetition.
        cfg.experiment_id = spec.run_id
        cfg.targets = [target]
        cfg.arms = ["B"]
        cfg.repetitions = 1

        if backend is not None and not backend.experimental:
            pass  # explicit mock is allowed and recorded as non-experimental

        run_dir.mkdir(parents=True, exist_ok=True)
        sink = JsonlEventSink(run_dir / JOURNAL_NAME, spec.run_id)
        status = "incomplete"
        reason = "run did not reach run.finished"
        try:
            summary = run_experiment(
                cfg,
                runs_root=runs_root,
                targets=[target],
                arms=["B"],
                reps=1,
                backend=backend,
                event_sink_factory=lambda ctx: sink,
                progress=False,
            )
            status = "complete" if sink.last_event_type == "run.finished" else "incomplete"
            reason = None if status == "complete" else "terminal event was not emitted"
        except Exception as exc:
            reason = sanitize_error(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            meta = sink.close(status=status, reason=reason)

        run_result = _read_json(cell_dir(run_dir, target) / "run_result.json")
        return {
            "run_id": spec.run_id,
            "target": target,
            "arm": "B",
            "rep": 0,
            "runs_root": str(runs_root),
            "run_dir": str(run_dir),
            "cell_dir": str(cell_dir(run_dir, target)),
            "journal": str(run_dir / JOURNAL_NAME),
            "meta": meta,
            "summary": summary,
            "run_result": run_result,
        }

    # ------------------------------------------------------------- artifacts
    def artifacts(self, run_id: str, target: str) -> dict[str, Any]:
        return build_artifacts(self.runs_root / run_id, target)


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
