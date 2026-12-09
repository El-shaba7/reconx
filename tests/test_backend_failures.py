"""Backend failure handling: truncation, diagnostics, config validation.

Covers the pilot failure mode (HTTP 200 with empty content and
finish_reason='length'): incomplete generations are classified as failures
with full safe diagnostics, reasoning-style channels are recorded but never
mistaken for the answer, structured content is only accepted in unambiguous
OpenAI formats, and environment overrides (RECON_MAX_TOKENS,
RECON_EXTRA_BODY) are validated and merged instead of replacing the
committed configuration.

All provider responses are mocked (requests.post is patched); no real model
credits are spent and no network access occurs.
"""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import pytest

from reconx.backend import BackendBase, BackendError, ModelResponse, OpenAICompatBackend
from reconx.config import ExperimentConfig, load_config
from reconx.generator import load_splits
from reconx.report import aggregate, collect_data, decide
from reconx.runner import generate_splits, run_experiment

API_KEY = "SECRET-KEY-DO-NOT-LEAK"
BASE = "https://example.invalid/v1"


def _backend(**kw):
    kw.setdefault("base_url", BASE)
    kw.setdefault("model", "test-model")
    kw.setdefault("api_key", API_KEY)
    return OpenAICompatBackend(**kw)


class FakeResponse:
    def __init__(self, payload=None, status_code=200, raw_text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = raw_text if raw_text is not None else json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


def _chat(payload, backend=None):
    backend = backend or _backend()
    fake = FakeResponse(payload)
    with patch("reconx.backend.requests.post", return_value=fake) as post:
        resp = backend.chat([{"role": "user", "content": "hi"}],
                            role="implementer")
    return resp, post


LENGTH_PAYLOAD = {
    "model": "prov-model-2026",
    "choices": [{"message": {"content": None}, "finish_reason": "length"}],
    "usage": {"prompt_tokens": 1500, "completion_tokens": 4096,
              "completion_tokens_details": {"reasoning_tokens": 4020}},
}


# --- 1. truncation (finish_reason='length') --------------------------------

def test_empty_content_with_length_is_incomplete_not_success():
    resp, _ = _chat(LENGTH_PAYLOAD)
    assert resp.ok is False
    assert resp.text == ""
    assert resp.finish_reason == "length"
    assert "incomplete generation" in resp.error
    assert "finish_reason='length'" in resp.error


def test_truncated_nonempty_content_is_never_returned():
    partial = "int main(void){ return 0;"
    payload = {
        "model": "m",
        "choices": [{"message": {"content": partial},
                     "finish_reason": "length"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4096},
    }
    resp, _ = _chat(payload)
    assert resp.ok is False
    assert resp.text == ""          # partial C source must not flow downstream
    assert "incomplete generation" in resp.error
    assert resp.content_chars == len(partial)


# --- 2. missing choices / message / content --------------------------------

@pytest.mark.parametrize("payload", [
    {},
    {"model": "m", "choices": []},
    {"model": "m", "choices": [{}]},
    {"model": "m", "choices": [{"finish_reason": "stop"}]},
    {"model": "m", "choices": [{"message": {}, "finish_reason": "stop"}]},
    {"model": "m", "choices": [{"message": {"content": None},
                                "finish_reason": "stop"}]},
    {"model": "m", "choices": [{"message": {"content": ""},
                                "finish_reason": "stop"}]},
])
def test_missing_choices_message_or_content_fail_cleanly(payload):
    resp, _ = _chat(payload)
    assert resp.ok is False
    assert resp.text == ""
    assert "content" in resp.error or "choices" in resp.error
    assert resp.model == payload.get("model", "test-model")


def test_200_with_error_object_is_reported_safely():
    payload = {"error": {"type": "invalid_request_error",
                         "message": "model not found"}}
    resp, _ = _chat(payload)
    assert resp.ok is False
    assert "provider error" in resp.error
    assert "invalid_request_error" in resp.error
    assert "model not found" in resp.error


# --- 3. usage metadata on error responses ----------------------------------

def test_usage_metadata_preserved_on_error_responses():
    resp, _ = _chat(LENGTH_PAYLOAD)
    assert resp.usage_available is True
    assert resp.prompt_tokens == 1500
    assert resp.completion_tokens == 4096
    assert resp.reasoning_tokens == 4020
    assert resp.response_model == "prov-model-2026"
    assert resp.usage_dict() == {"available": True, "prompt_tokens": 1500,
                                 "completion_tokens": 4096,
                                 "reasoning_tokens": 4020}


# --- 4. structured content / separate reasoning fields ----------------------

def test_text_part_list_content_is_supported_and_unambiguous():
    payload = {"model": "m", "choices": [{"finish_reason": "stop", "message": {
        "content": [{"type": "text", "text": "int main(void){"},
                    {"type": "text", "text": "return 0;}"}]}}]}
    resp, _ = _chat(payload)
    assert resp.ok is True
    assert resp.text == "int main(void){return 0;}"


def test_non_text_content_parts_are_rejected_not_coerced():
    payload = {"model": "m", "choices": [{"finish_reason": "stop", "message": {
        "content": [{"type": "text", "text": "hello"},
                    {"type": "image_url", "image_url": {"url": "x"}}]}}]}
    resp, _ = _chat(payload)
    assert resp.ok is False
    assert resp.text == ""
    assert "unsupported structured content format" in resp.error
    assert "image_url" in resp.error


def test_non_string_content_types_are_rejected():
    for content in ({"nested": "dict"}, 42):
        payload = {"model": "m", "choices": [{"finish_reason": "stop",
                                              "message": {"content": content}}]}
        resp, _ = _chat(payload)
        assert resp.ok is False
        assert "unsupported message content type" in resp.error


def test_reasoning_field_is_diagnosed_but_never_used_as_answer():
    payload = {"model": "m", "choices": [{"finish_reason": "stop", "message": {
        "content": "THE ANSWER", "reasoning": "secret chain of thought"}}]}
    resp, _ = _chat(payload)
    assert resp.ok is True
    assert resp.text == "THE ANSWER"          # reasoning NOT mixed into text
    assert resp.reasoning_field_chars == len("secret chain of thought")
    assert "secret chain of thought" not in json.dumps(resp.diagnostics_dict())


def test_reasoning_alone_is_not_an_answer():
    payload = {
        "model": "m",
        "choices": [{"message": {"content": None, "reasoning": "1234567890"},
                     "finish_reason": "length"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 4096},
    }
    resp, _ = _chat(payload)
    assert resp.ok is False
    assert resp.text == ""                    # reasoning is never the answer
    assert "reasoning_field_chars=10" in resp.error


def test_reasoning_content_key_recorded():
    payload = {"model": "m", "choices": [{"finish_reason": "stop", "message": {
        "content": "ok", "reasoning_content": "abc"}}]}
    resp, _ = _chat(payload)
    assert resp.ok is True
    assert resp.reasoning_field_chars == 3


# --- request payload construction -------------------------------------------

def test_payload_carries_configured_parameters():
    backend = _backend(max_tokens=2048,
                       extra_body={"reasoning_effort": "none"},
                       seed=777, temperature=0.0)
    _, post = _chat(LENGTH_PAYLOAD, backend=backend)
    payload = post.call_args.kwargs["json"]
    assert payload["max_tokens"] == 2048
    assert payload["reasoning_effort"] == "none"
    assert payload["seed"] == 777
    assert payload["temperature"] == 0.0
    assert payload["stream"] is False
    assert payload["model"] == "test-model"


def test_api_key_never_appears_in_errors():
    backend = _backend()
    fake = FakeResponse(status_code=401,
                        raw_text=f"unauthorized for key {API_KEY}")
    with patch("reconx.backend.requests.post", return_value=fake):
        resp = backend.chat([{"role": "user", "content": "hi"}])
    assert resp.ok is False
    assert API_KEY not in resp.error
    assert "***" in resp.error


# --- 5. environment override parsing and validation ------------------------

@pytest.fixture
def clean_env(monkeypatch):
    for var in ("RECON_BASE_URL", "RECON_MODEL", "RECON_API_KEY",
                "RECON_API_KEY_FILE", "RECON_EXTRA_HEADERS",
                "RECON_EXTRA_BODY", "RECON_MAX_TOKENS"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _write_cfg(tmp_path, backend_extra=None):
    p = tmp_path / "cfg.json"
    p.write_text(json.dumps({"experiment_id": "cfgtest",
                             "backend": backend_extra or {}}))
    return p


def test_env_max_tokens_override(clean_env, tmp_path):
    clean_env.setenv("RECON_MAX_TOKENS", "8192")
    cfg = load_config(_write_cfg(tmp_path))
    assert cfg.backend.max_tokens == 8192


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "100000000", "4096.5"])
def test_env_max_tokens_validation(clean_env, tmp_path, bad):
    clean_env.setenv("RECON_MAX_TOKENS", bad)
    with pytest.raises(ValueError):
        load_config(_write_cfg(tmp_path))


def test_env_extra_body_empty_object_does_not_discard_config(clean_env, tmp_path):
    # the exact pilot failure trigger: RECON_EXTRA_BODY='{}'
    clean_env.setenv("RECON_EXTRA_BODY", "{}")
    cfg = load_config(_write_cfg(
        tmp_path, {"extra_body": {"reasoning_effort": "none"}}))
    assert cfg.backend.extra_body == {"reasoning_effort": "none"}


def test_env_extra_body_merges_per_key(clean_env, tmp_path):
    clean_env.setenv("RECON_EXTRA_BODY", '{"reasoning_effort": "low"}')
    cfg = load_config(_write_cfg(
        tmp_path, {"extra_body": {"reasoning_effort": "none", "top_p": 1}}))
    assert cfg.backend.extra_body == {"reasoning_effort": "low", "top_p": 1}


@pytest.mark.parametrize("bad", ["{oops", "[1]", '"string"'])
def test_env_extra_body_malformed_rejected(clean_env, tmp_path, bad):
    clean_env.setenv("RECON_EXTRA_BODY", bad)
    with pytest.raises(ValueError):
        load_config(_write_cfg(tmp_path))


def test_extra_body_reserved_keys_rejected_from_env_and_file(clean_env, tmp_path):
    clean_env.setenv("RECON_EXTRA_BODY", '{"max_tokens": 99}')
    with pytest.raises(ValueError, match="max_tokens"):
        load_config(_write_cfg(tmp_path))
    clean_env.delenv("RECON_EXTRA_BODY")
    with pytest.raises(ValueError, match="seed"):
        load_config(_write_cfg(tmp_path, {"extra_body": {"seed": 1}}))


def test_backend_constructor_rejects_reserved_extra_body():
    with pytest.raises(BackendError, match="max_tokens"):
        _backend(extra_body={"max_tokens": 99})


def test_describe_reports_effective_secret_free_settings(clean_env, tmp_path):
    clean_env.setenv("RECON_BASE_URL", BASE)
    clean_env.setenv("RECON_MODEL", "m1")
    clean_env.setenv("RECON_MAX_TOKENS", "2048")
    clean_env.setenv("RECON_EXTRA_BODY", '{"reasoning_effort": "none"}')
    clean_env.setenv("RECON_API_KEY", API_KEY)
    cfg = load_config(_write_cfg(tmp_path))
    d = cfg.backend.describe()
    assert d["max_tokens"] == 2048
    assert d["extra_body"] == {"reasoning_effort": "none"}
    assert d["api_key"] == "set"
    assert API_KEY not in json.dumps(d)


# --- 6/7. run-level: error categories, isolation, labeling ------------------

class FailingBackend(BackendBase):
    """Round-0 truncation failure with full diagnostics (as fixed)."""
    experimental = True
    model_id = "fake-model"

    def describe(self):
        return {"kind": "fake", "model": self.model_id, "experimental": True}

    def chat(self, messages, *, role=None, seed=None):
        return ModelResponse(
            text="", ok=False, model=self.model_id,
            error="incomplete generation: finish_reason='length' "
                  "(content_chars=0, reasoning_field_chars=4000, "
                  "completion_tokens=4096)",
            usage_available=True, prompt_tokens=1500, completion_tokens=4096,
            reasoning_tokens=4000, http_attempts=1, latency_ms=42,
            finish_reason="length", response_model="prov-model-2026",
            content_chars=0, reasoning_field_chars=4000)


def _tiny_cfg(experiment_id, arm):
    cfg = ExperimentConfig()
    cfg.experiment_id = experiment_id
    cfg.targets = ["pktdec"]
    cfg.n_initial = 5
    cfg.n_refinement = 10
    cfg.n_heldout = 15
    cfg.repetitions = 1
    cfg.arms = [arm]
    cfg.backend.kind = "openai_compat"
    cfg.backend.base_url = BASE
    cfg.backend.model = "fake-model"
    return cfg


@pytest.fixture
def failed_run(built_targets, tmp_path):
    cfg = _tiny_cfg("diag-fake", "A")
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=FailingBackend(), ensure_built=False)
    return cfg, runs_root


def test_model_call_failure_recorded_with_category(failed_run):
    cfg, runs_root = failed_run
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armA_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["status"] == "error"
    assert res["failure_category"] == "model_call"
    assert res["model_calls"] == 1
    assert res["counterexamples_recorded"] == 0
    assert res["final_candidate_compiles"] is False
    assert any("model call failed" in n for n in res["notes"])
    assert res["usage"]["prompt_tokens"] == 1500
    assert res["usage"]["completion_tokens"] == 4096
    assert res["usage"]["calls_without_usage"] == 0


def test_failed_call_leaves_diagnostics_in_prompt_record(failed_run):
    cfg, runs_root = failed_run
    prompt_dir = runs_root / cfg.experiment_id / "pktdec" / "armA_rep0" / "prompts"
    prompt = json.loads(next(prompt_dir.glob("*.json")).read_text())
    assert prompt["response_finish_reason"] == "length"
    assert prompt["response_model"] == "prov-model-2026"
    assert prompt["response_error"].startswith("incomplete generation")
    assert prompt["response_usage"]["reasoning_tokens"] == 4000
    assert prompt["response_diagnostics"]["reasoning_field_chars"] == 4000
    assert API_KEY not in json.dumps(prompt)     # never secrets in artifacts


def test_failed_run_ledger_call_row(failed_run):
    cfg, runs_root = failed_run
    db = sqlite3.connect(runs_root / cfg.experiment_id / "ledger.sqlite")
    rows = db.execute("SELECT role, status, error, prompt_tokens, "
                      "completion_tokens FROM model_calls").fetchall()
    db.close()
    assert len(rows) == 1
    role, status, error, pt, ct = rows[0]
    assert role == "implementer"
    assert status == "error"
    assert "finish_reason='length'" in error
    assert int(pt) == 1500
    assert int(ct) == 4096


def test_report_surfaces_error_category_and_stays_inconclusive(failed_run):
    """A missing eval.json is a PIPELINE DEFECT, not a zero outcome.

    Approved P4-OP: the technical failure itself is no longer decisive (it
    would be scored 0.0 under ITT); the *absent* evaluation artifact is.
    """
    cfg, runs_root = failed_run
    data = collect_data(cfg, runs_root / cfg.experiment_id)
    assert any("status=error (model_call)" in t
               for t in data["technical_failures"])
    assert data["pipeline_defects"], "missing eval.json must be a pipeline defect"
    assert data["evaluated_cells"] == []
    decision = decide(cfg, aggregate(data["rows"]), data)
    assert decision["decision"] == "INCONCLUSIVE"
    assert "pipeline defect" in decision["rationale"][0]
    # a backend/model-call failure is NOT the non-experimental label
    assert decision["decision"] != "NON-EXPERIMENTAL"


def test_no_heldout_inputs_in_failed_run_prompts(failed_run):
    cfg, runs_root = failed_run
    heldout = load_splits(runs_root / cfg.experiment_id / "splits",
                          "pktdec", "heldout")
    prompt_dir = runs_root / cfg.experiment_id / "pktdec" / "armA_rep0" / "prompts"
    for path in prompt_dir.glob("*.json"):
        text = path.read_text()
        # exact rendered input_hex field values only (short inputs would
        # otherwise collide as substrings of longer hex strings)
        fields = [ln.split("input_hex:")[-1].strip() for ln in text.splitlines()
                  if "input_hex:" in ln]
        for inp in heldout:
            assert inp.hex() not in fields, f"held-out input leaked into {path}"


ECHO_SOURCE = """#include <stdio.h>

int main(void) {
    int ch;
    while ((ch = getchar()) != EOF) {
        putchar(ch);
    }
    return 0;
}
"""


class Round0OkThenFailBackend(BackendBase):
    """Round-0 succeeds (compiling echo candidate); refinement call truncates."""
    experimental = True
    model_id = "fake-model"

    def __init__(self):
        self.calls = 0

    def describe(self):
        return {"kind": "fake", "model": self.model_id, "experimental": True}

    def chat(self, messages, *, role=None, seed=None):
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                text=f"```c\n{ECHO_SOURCE}```\n", ok=True, model=self.model_id,
                usage_available=True, prompt_tokens=1200, completion_tokens=300,
                http_attempts=1, latency_ms=10, finish_reason="stop",
                response_model="prov-model-2026")
        return ModelResponse(
            text="", ok=False, model=self.model_id,
            error="empty or missing message content (finish_reason='length', "
                  "reasoning_field_chars=4096, completion_tokens=4096)",
            usage_available=True, prompt_tokens=1300, completion_tokens=4096,
            reasoning_tokens=4000, http_attempts=1, latency_ms=20,
            finish_reason="length", response_model="prov-model-2026",
            content_chars=0, reasoning_field_chars=4096)


class EchoBackend(BackendBase):
    """Always returns a compiling echo candidate (successful-run control)."""
    experimental = True
    model_id = "fake-model"

    def describe(self):
        return {"kind": "fake", "model": self.model_id, "experimental": True}

    def chat(self, messages, *, role=None, seed=None):
        return ModelResponse(
            text=f"```c\n{ECHO_SOURCE}```\n", ok=True, model=self.model_id,
            usage_available=True, prompt_tokens=1200, completion_tokens=300,
            http_attempts=1, latency_ms=10, finish_reason="stop",
            response_model="prov-model-2026")


def test_refinement_call_failure_keeps_round0_candidate(built_targets, tmp_path):
    cfg = _tiny_cfg("diag-refine", "B")
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=Round0OkThenFailBackend(),
                   ensure_built=False)
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armB_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["status"] == "error"
    assert res["failure_category"] == "model_call"
    assert res["model_calls"] == 2
    assert res["rounds_used"] == 1
    assert res["counterexamples_recorded"] > 0
    assert res["final_candidate_compiles"] is True   # round-0 candidate kept
    assert (run_dir / "candidates" / "round0_initial.c").exists()
    assert not list((run_dir / "candidates").glob("round1_*"))


# --- 8. structured model-failure record (stage/round distinguishable) -------

def test_initial_truncation_records_structured_model_failure(failed_run):
    """Round-0 truncation: stage/round/call type/finish/usage in the record."""
    cfg, runs_root = failed_run
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armA_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    mf = res["model_failure"]
    assert mf["stage"] == "initial"          # initial generation
    assert mf["round"] == 0
    assert mf["call_type"] == "implementer"
    assert mf["finish_reason"] == "length"
    assert mf["completion_tokens"] == 4096
    assert mf["reasoning_tokens"] == 4000
    assert mf["content_chars"] == 0
    assert mf["prompt_path"].endswith(".json")
    # truncation never produced a candidate -> no compile attempt at all,
    # and it is NOT reported as a candidate compile failure
    assert res["compile_attempts"] == 0
    assert res["status"] == "error"
    assert res["status"] != "candidate_broken"


def test_refinement_truncation_is_distinguishable_from_initial(built_targets, tmp_path):
    """Round-1 truncation: stage/round differ from the round-0 case."""
    cfg = _tiny_cfg("diag-refine-record", "B")
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=Round0OkThenFailBackend(),
                   ensure_built=False)
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armB_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    mf = res["model_failure"]
    assert mf["stage"] == "refinement"
    assert mf["round"] >= 1
    assert mf["finish_reason"] == "length"
    assert res["failure_category"] == "model_call"
    # round-0 candidate was kept and compiled: truncation is not a compile
    # failure and does not erase the earlier successful stage
    assert res["final_candidate_compiles"] is True
    assert res["compile_failures"] == 0


def test_model_failure_absent_on_successful_run(built_targets, tmp_path):
    cfg = _tiny_cfg("diag-clean", "A")
    runs_root = tmp_path / "runs"
    generate_splits(cfg, runs_root / cfg.experiment_id / "splits")
    run_experiment(cfg, runs_root, backend=EchoBackend(), ensure_built=False)
    run_dir = runs_root / cfg.experiment_id / "pktdec" / "armA_rep0"
    res = json.loads((run_dir / "run_result.json").read_text())
    assert res["status"] == "ok"
    assert res["model_failure"] is None


def test_report_names_model_failure_stage(failed_run):
    cfg, runs_root = failed_run
    data = collect_data(cfg, runs_root / cfg.experiment_id)
    detail = " ".join(data["technical_failures"])
    assert "missing eval.json" in detail
    assert "(model_call)" in detail
    assert "stage=initial" in detail
    assert "finish_reason=length" in detail
