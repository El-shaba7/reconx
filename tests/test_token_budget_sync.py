"""Token-budget synchronization tests (frozen preregistered value 16384).

Covers the configuration/protocol synchronization contract:

* the committed ``config/pilot.json`` explicitly carries the frozen cap, and
  loading it yields committed == effective == the preregistered value;
* a conflicting ``RECON_MAX_TOKENS`` override fails preflight closed, a
  malformed override is rejected, and a missing committed key never silently
  inherits a default;
* the constructed backend and the outgoing request payload carry the frozen
  cap (mocked transport only - the network is never contacted);
* truncation stays a fail-closed model-call failure: no candidate artifact,
  exactly one model call consumed, no application-level retry or refund, and
  no second model call for an initial-generation truncation;
* post-hoc verification detects token-budget drift between the frozen
  preregistration, ``experiment_config.json``, ``report.json`` and every
  ``run_result.json``.

Offline only: no network access, no model calls, no experiment runner against
a real backend, and nothing under ``runs/`` is read for scores or written.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reconx.backend import BackendBase, MockBackend, ModelResponse, OpenAICompatBackend
from reconx.config import load_config
from reconx.evaluate import evaluate_run
from reconx.preflight import preflight
from reconx.provenance import run_block
from reconx.report import build_report
from reconx.runner import generate_splits, make_backend, run_experiment
from reconx.targets import DEFAULT_BIN_DIR, REPO_ROOT, build_targets, load_oracle
from reconx.verify import PREREG_PATH, expected_cells, verify_artifacts
from tests.test_failure_policy import _synth_provenance

PILOT_CONFIG = REPO_ROOT / "config" / "pilot.json"
FROZEN = json.loads(PREREG_PATH.read_text())["max_tokens"]

TRUNCATION_SENTINEL = "incomplete generation: finish_reason='length'"


# --------------------------------------------------------------- 1. configuration
def test_committed_pilot_config_explicitly_records_the_frozen_cap():
    raw = json.loads(PILOT_CONFIG.read_text())
    assert "max_tokens" in raw["backend"], "key must be explicit, not inherited"
    assert raw["backend"]["max_tokens"] == FROZEN == 16384


def test_loading_pilot_config_yields_committed_and_effective_frozen_value(
        monkeypatch):
    monkeypatch.delenv("RECON_MAX_TOKENS", raising=False)
    cfg = load_config(PILOT_CONFIG)
    assert cfg.backend.committed_max_tokens == 16384
    assert cfg.backend.max_tokens == 16384


def test_matching_override_is_not_a_mismatch(tmp_path, monkeypatch):
    """An override equal to the committed value is not a failure."""
    monkeypatch.setenv("RECON_MAX_TOKENS", str(FROZEN))
    cfg = load_config(PILOT_CONFIG)          # _apply_env applies the override
    res = preflight(cfg, tmp_path / "r")
    assert res["ok"], res["errors"]
    tb = res["info"]["token_budget"]
    assert tb["committed_config_value"] == FROZEN
    assert tb["effective_value"] == FROZEN
    assert tb["env_override_present"] is True
    assert tb["consistent_with_config"] is True


def test_conflicting_override_fails_closed(tmp_path, monkeypatch):
    cfg = load_config(PILOT_CONFIG)
    monkeypatch.setenv("RECON_MAX_TOKENS", "4096")
    cfg.backend.max_tokens = 4096        # what _apply_env would have produced
    res = preflight(cfg, tmp_path / "r")
    assert not res["ok"]
    assert any("TOKEN BUDGET MISMATCH" in e for e in res["errors"])
    assert any("BLOCKED_ON_HUMAN_TOKEN_BUDGET_DECISION" in e
               for e in res["errors"])


@pytest.mark.parametrize("bad", ["", "abc", "0", "1.5"])
def test_malformed_override_is_rejected(tmp_path, monkeypatch, bad):
    if bad == "":
        monkeypatch.delenv("RECON_MAX_TOKENS", raising=False)
        cfg = load_config(PILOT_CONFIG)
        assert cfg.backend.max_tokens == FROZEN
        return
    monkeypatch.setenv("RECON_MAX_TOKENS", bad)
    with pytest.raises(ValueError):
        load_config(PILOT_CONFIG)


def test_missing_committed_key_never_silently_inherits_a_default(tmp_path):
    """A config without the key must be diagnosable, not silently defaulted."""
    path = tmp_path / "cfg.json"
    raw = json.loads(PILOT_CONFIG.read_text())
    raw["backend"].pop("max_tokens")
    raw["backend"]["kind"] = "mock"
    path.write_text(json.dumps(raw))
    cfg = load_config(path)
    # the dataclass default is what it would silently become
    assert cfg.backend.committed_max_tokens == 4096 != FROZEN
    # preflight refuses to launch it for the preregistered experiment
    res = preflight(cfg, tmp_path / "r")
    assert not res["ok"]
    assert any("TOKEN BUDGET MISMATCH" in e for e in res["errors"])
    assert res["info"]["token_budget"]["matches_preregistration"] is False


def test_diagnostic_slice_config_cannot_launch_the_primary_experiment(tmp_path):
    """Slice cap 8192 must not be usable for the preregistered experiment."""
    cfg = load_config(REPO_ROOT / "config" / "pilot-slice.json")
    assert cfg.backend.max_tokens == 8192
    res = preflight(cfg, tmp_path / "r")
    assert not res["ok"]
    assert any("TOKEN BUDGET MISMATCH" in e for e in res["errors"])
    assert any("BLOCKED_ON_CONFIGURATION_SYNCHRONIZATION" in e
               for e in res["errors"])


# --------------------------------------------------------------- 2. backend payload
class _FakeResponse:
    """Minimal stand-in for requests.Response (200 + one content-bearing choice)."""

    status_code = 200

    def __init__(self):
        self._payload = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        }

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload)


def test_backend_and_request_payload_use_the_frozen_cap(monkeypatch):
    """No network: the HTTP transport is replaced by an in-process stub."""
    import reconx.backend as backend_mod
    monkeypatch.setenv("RECON_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("RECON_MODEL", "scripted-model")
    monkeypatch.delenv("RECON_MAX_TOKENS", raising=False)
    cfg = load_config(PILOT_CONFIG)
    backend = make_backend(cfg)
    assert isinstance(backend, OpenAICompatBackend)
    assert backend.max_tokens == FROZEN == 16384

    captured: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.append(dict(json or {}))
        return _FakeResponse()

    monkeypatch.setattr(backend_mod.requests, "post", fake_post)
    resp = backend.chat([{"role": "user", "content": "x"}], role="implementer",
                        seed=1)
    assert resp.ok
    assert captured[0]["max_tokens"] == 16384


def test_mock_backend_records_the_configured_cap():
    """Uniform schema: every run records its budget, even the mock backend."""
    cfg = load_config(PILOT_CONFIG)
    mock = MockBackend(max_tokens=cfg.backend.max_tokens)
    assert mock.describe()["max_tokens"] == 16384


# --------------------------------------------------------------- 3. failure semantics
class _ScriptedBackend(BackendBase):
    experimental = True
    model_id = "scripted-model"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def describe(self):
        return {"kind": "scripted", "model": self.model_id, "experimental": True,
                "max_tokens": FROZEN}

    def chat(self, messages, *, role=None, seed=None):
        i = self.calls
        self.calls += 1
        return self.script[min(i, len(self.script) - 1)]


def _truncated() -> ModelResponse:
    return ModelResponse(
        text="", ok=False, model="scripted-model",
        error=f"{TRUNCATION_SENTINEL} (content_chars=70000, "
              "reasoning_field_chars=None, completion_tokens=16383)",
        usage_available=True, prompt_tokens=100, completion_tokens=16383,
        http_attempts=1, latency_ms=90000, finish_reason="length",
        response_model="scripted-model", content_chars=70000)


def _code(source: str) -> ModelResponse:
    return ModelResponse(
        text=f"```c\n{source}```\n", ok=True, model="scripted-model",
        usage_available=True, prompt_tokens=100, completion_tokens=50,
        http_attempts=1, latency_ms=5, finish_reason="stop",
        response_model="scripted-model")


GOOD_C = "#include <stdio.h>\n\nint main(void) {\n    int ch;\n" \
         "    while ((ch = getchar()) != EOF) { putchar(ch); }\n    return 0;\n}\n"


def _tiny(arm: str, exp_id: str):
    from reconx.config import ExperimentConfig
    cfg = ExperimentConfig()
    cfg.experiment_id = exp_id
    cfg.targets = ["pktdec"]
    cfg.arms = [arm]
    cfg.repetitions = 1
    cfg.n_initial = 4
    cfg.n_refinement = 12
    cfg.n_heldout = 6
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = "https://example.invalid/v1"
    cfg.backend.model = "scripted-model"
    cfg.backend.max_tokens = FROZEN
    cfg.backend.committed_max_tokens = FROZEN
    return cfg


def _execute(cfg, tmp_path, script):
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=_ScriptedBackend(script),
                   ensure_built=False)
    exp = runs_root / cfg.experiment_id
    return exp, exp / cfg.targets[0] / f"arm{cfg.arms[0]}_rep0"


def test_initial_truncation_is_a_model_call_failure_with_no_retry(
        built_targets, tmp_path):
    cfg = _tiny("A", "tb-initial")
    backend_script = [_truncated()]
    _exp, run_dir = _execute(cfg, tmp_path, backend_script)
    res = json.loads((run_dir / "run_result.json").read_text())

    # (8) model-call failure, not candidate_broken
    assert res["status"] == "error"
    assert res["status"] != "candidate_broken"
    assert res["failure_category"] == "model_call"
    # (10) exactly one model call consumed
    assert res["model_calls"] == 1
    # (9) partial output never accepted or written as a candidate
    assert list((run_dir / "candidates").glob("round*_*.c")) == []
    assert res["compile_attempts"] == 0
    assert res["outcome"] == "NO_CANDIDATE"
    assert res["final_candidate"]["present"] is False
    # (11) no application-level retry: one HTTP attempt, one prompt artifact
    assert res["http_attempts"] == 1
    assert len(list((run_dir / "prompts").glob("*.json"))) == 1
    # (12) an initial truncation produces no refinement prompt / second call
    assert res["rounds_used"] == 0
    assert not list((run_dir / "candidates").glob("round1_*"))


def test_refinement_truncation_keeps_the_earlier_candidate(built_targets, tmp_path):
    """(13) preserved behaviour: an earlier valid candidate survives."""
    cfg = _tiny("B", "tb-refine")
    exp, run_dir = _execute(cfg, tmp_path, [_code(GOOD_C), _truncated()])
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["status"] == "error" and res["failure_category"] == "model_call"
    assert res["outcome"] == "SCORED"
    assert res["final_candidate"]["round"] == 0
    assert res["technical_failure"]["refinement"] is True
    assert (run_dir / "candidates" / "round0_initial.c").exists()
    assert res["model_calls"] == 2      # round-0 + the failed refinement call
    assert res["http_attempts"] == 2    # one per dispatched call, no retry

    build_targets(DEFAULT_BIN_DIR, strip_symbols=False)
    oracle = load_oracle("pktdec", cfg.process, DEFAULT_BIN_DIR)
    heldout = [bytes.fromhex(h) for h in
               (exp / "splits" / "pktdec.heldout.hex").read_text().split()]
    ev = evaluate_run(run_dir, oracle, heldout, cfg.process)
    assert ev["result"] == "SCORED" and ev["final"]["round"] == 0


# --------------------------------------------------------------- 4. drift verification
def _cells(root: Path, cap) -> None:
    for tid, arm, rep in expected_cells(_matrix_cfg()):
        d = root / tid / f"arm{arm}_rep{rep}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "candidates").mkdir(exist_ok=True)
        (d / "candidates" / "round0_initial.c").write_text(GOOD_C)
        (d / "run_result.json").write_text(json.dumps({
            "run_id": f"{tid}_arm{arm}_rep{rep}", "arm": arm, "rep": rep,
            "status": "ok", "outcome": "SCORED",
            "backend": {"max_tokens": cap},
            "provenance": run_block(_synth_provenance()),
            "final_candidate": {"present": True, "round": 0, "tag": "initial",
                                "compiles": True,
                                "path": "candidates/round0_initial.c"},
            "technical_failure": {"present": False, "category": None,
                                  "initial_generation": False,
                                  "refinement": False},
            "experimental": True, "notes": [],
        }))
        (d / "eval.json").write_text(json.dumps({
            "heldout_n": 10, "result": "SCORED", "scoring": "measured",
            "terminal_candidate": {"present": True, "round": 0,
                                   "compiles": True, "agreement": 50.0,
                                   "n": 10, "source_tags": ["initial"],
                                   "rounds_saved": [0]},
            "initial": {"round": 0, "compiles": True, "agreement": 50.0, "n": 10},
            "final": {"round": 0, "compiles": True, "agreement": 50.0, "n": 10},
            "rounds": [{"round": 0, "compiles": True, "agreement": 50.0,
                        "n": 10}], "oracle_execs": 1, "candidate_execs": 1,
        }))


def _matrix_cfg():
    from reconx.config import ExperimentConfig
    cfg = ExperimentConfig()
    cfg.experiment_id = "tb-matrix"
    cfg.targets = ["pktdec", "binint", "rld", "cksum", "kvparse"]
    cfg.arms = ["A", "B", "C"]
    cfg.repetitions = 2
    cfg.n_heldout = 10
    cfg.backend.max_tokens = FROZEN
    cfg.backend.committed_max_tokens = FROZEN
    return cfg


def _experiment(tmp_path, run_cap, exp_cap, report_cap):
    cfg = _matrix_cfg()
    root = tmp_path / "exp"
    _cells(root, run_cap)
    (root / "experiment_config.json").write_text(
        json.dumps({"experiment_id": cfg.experiment_id,
                    "backend": {"max_tokens": exp_cap},
                    "provenance": _synth_provenance()}))
    (root / "eval_summary.json").write_text(json.dumps(
        {f"{t}/arm{a}_rep{r}": {"target": t}
         for t, a, r in expected_cells(cfg)}))
    if report_cap is not None:
        cfg.backend.max_tokens = report_cap
    build_report(cfg, root)
    return cfg, root


def test_consistent_layers_pass_the_token_budget_check(tmp_path):
    """(14) preregistration == experiment == report == every run."""
    cfg, root = _experiment(tmp_path, FROZEN, FROZEN, FROZEN)
    res = verify_artifacts(cfg, root)
    assert res["ok"], res["errors"]
    assert res["token_budget_preregistered"] == 16384
    assert res["n_runs_token_budget_ok"] == 30


@pytest.mark.parametrize("layer", ["run", "experiment", "report"])
def test_drift_in_any_layer_fails_verification(tmp_path, layer):
    """(15) mismatch in any single layer is detected."""
    caps = {"run": (4096, FROZEN, FROZEN),
            "experiment": (FROZEN, 4096, FROZEN),
            "report": (FROZEN, FROZEN, 4096)}[layer]
    cfg, root = _experiment(tmp_path, *caps)
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("TOKEN BUDGET DRIFT" in e for e in res["errors"]), res["errors"]


def test_missing_run_token_metadata_fails_verification(tmp_path):
    """(16) a run is never skipped for lacking the metadata."""
    cfg, root = _experiment(tmp_path, FROZEN, FROZEN, FROZEN)
    p = root / "pktdec" / "armA_rep0" / "run_result.json"
    res_json = json.loads(p.read_text())
    res_json.pop("backend")
    p.write_text(json.dumps(res_json))
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("TOKEN BUDGET DRIFT" in e and "pktdec_armA_rep0" in e
               for e in res["errors"])


def test_non_integer_run_token_metadata_fails_verification(tmp_path):
    cfg, root = _experiment(tmp_path, FROZEN, FROZEN, FROZEN)
    p = root / "rld" / "armB_rep0" / "run_result.json"
    res_json = json.loads(p.read_text())
    res_json["backend"]["max_tokens"] = "16384"      # string, not int
    p.write_text(json.dumps(res_json))
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("TOKEN BUDGET DRIFT" in e and "not an" in e for e in res["errors"])


def test_report_agreeing_with_run_but_not_preregistration_fails(tmp_path):
    """(17) the report is never the authority for the preregistered value."""
    cfg, root = _experiment(tmp_path, 8192, 8192, 8192)   # internally consistent
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    drift = [e for e in res["errors"] if "TOKEN BUDGET DRIFT" in e]
    assert drift and any("16384" in e and "8192" in e for e in drift)
    assert res["n_runs_token_budget_ok"] == 0


def test_report_without_token_metadata_fails_verification(tmp_path):
    cfg, root = _experiment(tmp_path, FROZEN, FROZEN, FROZEN)
    rp = root / "report.json"
    report = json.loads(rp.read_text())
    report["protocol"].pop("max_tokens")
    rp.write_text(json.dumps(report))
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("TOKEN BUDGET DRIFT" in e and "report.json" in e
               for e in res["errors"])


def test_missing_experiment_config_fails_verification(tmp_path):
    cfg, root = _experiment(tmp_path, FROZEN, FROZEN, FROZEN)
    (root / "experiment_config.json").unlink()
    res = verify_artifacts(cfg, root)
    assert not res["ok"]
    assert any("TOKEN BUDGET DRIFT" in e and "experiment_config.json" in e
               for e in res["errors"])


def test_diagnostic_slice_cap_is_not_the_frozen_value():
    """The slice config keeps 8192 and is documented as diagnostic-only."""
    frozen = json.loads(PREREG_PATH.read_text())
    slice_cfg = json.loads((REPO_ROOT / "config" / "pilot-slice.json").read_text())
    primary = json.loads(PILOT_CONFIG.read_text())
    assert slice_cfg["experiment_id"] != primary["experiment_id"]
    assert slice_cfg["backend"]["max_tokens"] == 8192 != FROZEN
    assert "config/pilot-slice.json" in frozen["diagnostic_only_configs"]