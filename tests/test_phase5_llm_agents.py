"""Phase 5 tests: GeminiBackend, opt-in LLM CTAP agents, budget caps, and ablation tiers.

All tests are offline and deterministic; none read the repository's ``.secrets/``
directory or make live network calls.
"""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import requests

from reconx.__main__ import main as cli_main
from reconx.ablation import run_ctap_ablation
from reconx.agent_runtime import (
    AGENT_MODE_LLM,
    AgentBudgetPolicy,
    AgentRegistry,
    AgentRunner,
)
from reconx.arms import RunContext, run_arm
from reconx.backend import (
    DEFAULT_GEMINI_MODEL,
    BackendBase,
    BackendError,
    GeminiBackend,
    MockBackend,
    ModelResponse,
    resolve_gemini_api_key,
)
from reconx.ledger import Ledger
from reconx.runner import smoke_config
from reconx.targets import DEFAULT_BIN_DIR, load_oracle
from reconx.verify import REPRO_ERROR, frozen_token_budget, verify_artifacts

FROZEN_MAX_TOKENS = frozen_token_budget()[0]


class _FakeHTTPResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | str) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = (
            payload if isinstance(payload, str) else json.dumps(payload)
        )

    def json(self) -> Any:
        if isinstance(self._payload, str):
            raise json.JSONDecodeError("not json", self._payload, 0)
        return self._payload


# ===========================================================================
# 1. GeminiBackend Key Resolution, Secret Hygiene & Response Parsing
# ===========================================================================


def test_gemini_backend_key_resolution_and_secret_hygiene(tmp_path, monkeypatch):
    missing_file = tmp_path / "does_not_exist.txt"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("RECONX_GEMINI_MODEL", raising=False)

    with pytest.raises(BackendError) as exc_info:
        resolve_gemini_api_key(secrets_path=missing_file)
    assert "GEMINI_API_KEY" in str(exc_info.value)
    assert str(tmp_path) not in str(exc_info.value)

    # Secrets file resolution (whitespace stripped)
    sec_file = tmp_path / "gemini_api_key.txt"
    sec_file.write_text("  AIzaFakeSecretFromFile12345 \n", encoding="utf-8")
    key, src = resolve_gemini_api_key(secrets_path=sec_file)
    assert key == "AIzaFakeSecretFromFile12345"
    assert src == "file:.secrets/gemini_api_key.txt"

    # Environment variable takes precedence over secrets file
    monkeypatch.setenv("GEMINI_API_KEY", "  AIzaFakeEnvSecret99999  ")
    monkeypatch.setenv("RECONX_GEMINI_MODEL", "models/gemini-2.5-pro")
    backend = GeminiBackend(secrets_path=sec_file, max_tokens=FROZEN_MAX_TOKENS)
    assert backend.model == "gemini-2.5-pro"
    assert backend.key_source == "env:GEMINI_API_KEY"
    assert backend.experimental is True
    assert "AIzaFakeEnvSecret99999" not in repr(backend)
    desc = backend.describe()
    assert desc["kind"] == "gemini"
    assert desc["api_key"] == "set"
    assert desc["max_tokens"] == FROZEN_MAX_TOKENS
    assert "AIzaFakeEnvSecret99999" not in json.dumps(desc)


def test_gemini_backend_mocked_http_parsing_and_error_scrubbing(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSuperSecretKeyXYZ")
    monkeypatch.delenv("RECONX_GEMINI_MODEL", raising=False)
    backend = GeminiBackend(
        secrets_path=tmp_path / "unused.txt",
        max_tokens=FROZEN_MAX_TOKENS,
        retries=0,
    )
    assert backend.model == DEFAULT_GEMINI_MODEL

    captured_requests: list[dict[str, Any]] = []

    def fake_post(url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float):
        captured_requests.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return _FakeHTTPResponse(
            200,
            {
                "modelVersion": "gemini-2.5-flash",
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"text": "internal thought", "thought": True},
                                {"text": '{"hypothesis":"ok","focus_evidence_ids":[]}'},
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 42,
                    "candidatesTokenCount": 15,
                    "thoughtsTokenCount": 7,
                },
            },
        )

    monkeypatch.setattr(requests, "post", fake_post)
    resp = backend.chat(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello"},
        ],
        role="ctap_agent:agt-probe:generate",
        seed=123,
    )
    assert resp.ok is True
    assert resp.text == '{"hypothesis":"ok","focus_evidence_ids":[]}'
    assert resp.prompt_tokens == 42
    assert resp.completion_tokens == 15
    assert resp.reasoning_tokens == 7
    assert resp.reasoning_field_chars == len("internal thought")
    assert resp.finish_reason == "stop"
    assert captured_requests[0]["headers"]["x-goog-api-key"] == "AIzaSuperSecretKeyXYZ"
    assert captured_requests[0]["json"]["generationConfig"]["responseMimeType"] == "application/json"

    # Error response must scrub any echoed secret
    monkeypatch.setattr(
        requests,
        "post",
        lambda *_a, **_kw: _FakeHTTPResponse(
            403,
            {"error": {"status": "PERMISSION_DENIED", "message": "bad key AIzaSuperSecretKeyXYZ"}},
        ),
    )
    err_resp = backend.chat([{"role": "user", "content": "hi"}], role="analyst")
    assert err_resp.ok is False
    assert err_resp.error is not None
    assert "AIzaSuperSecretKeyXYZ" not in err_resp.error
    assert "***" in err_resp.error

    # MAX_TOKENS must fail closed as finish_reason='length'
    monkeypatch.setattr(
        requests,
        "post",
        lambda *_a, **_kw: _FakeHTTPResponse(
            200,
            {
                "candidates": [
                    {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "partial"}]}}
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            },
        ),
    )
    trunc_resp = backend.chat([{"role": "user", "content": "hi"}], role="implementer")
    assert trunc_resp.ok is False
    assert trunc_resp.finish_reason == "length"


# ===========================================================================
# 2. Opt-In LLM Agent Policies, Budget Caps & Fail-Safe Fallback
# ===========================================================================


class _ScriptedExperimentalBackend(BackendBase):
    """Scripted real-backend stand-in (experimental=True) exercising LLM CTAP agents."""

    experimental = True
    model_id = "scripted-exp-llm-v1"

    def __init__(
        self,
        *,
        malformed_agent_eval: bool = False,
        agent_prompt_tokens: int = 100,
        agent_completion_tokens: int = 40,
    ) -> None:
        self.malformed_agent_eval = malformed_agent_eval
        self.agent_prompt_tokens = agent_prompt_tokens
        self.agent_completion_tokens = agent_completion_tokens
        self.roles_called: list[str] = []

    def describe(self) -> dict[str, Any]:
        return {
            "kind": "mock_experimental_scripted",
            "model": self.model_id,
            "seed": 1,
            "max_tokens": FROZEN_MAX_TOKENS,
            "experimental": True,
        }

    def chat(self, messages, *, role=None, seed=None) -> ModelResponse:
        r = str(role or "")
        self.roles_called.append(r)
        user_text = str(messages[-1]["content"])

        if r.startswith("ctap_agent:"):
            if r.endswith(":evaluate"):
                if self.malformed_agent_eval:
                    text = "NOT VALID JSON {{{"
                else:
                    # Prefer a cross-agent action_ref if visible in pool to verify
                    # LLM semantic pool evaluation works with CTAP.
                    parsed_in = json.loads(user_text)
                    aid = parsed_in["agent_id"]
                    visible = parsed_in["visible_pool_instances"]
                    cross = next(
                        (v for v in visible if v["creator_agent_id"] != aid),
                        visible[0],
                    )
                    text = json.dumps(
                        {
                            "preferred_action_ref": cross["action_ref"],
                            "utility_bonus": 2.5,
                            "rationale": "LLM prefers highest utility visible action",
                        }
                    )
            else:
                parsed_in = json.loads(user_text)
                citable = parsed_in.get("citable_evidence_ids") or []
                text = json.dumps(
                    {
                        "hypothesis": "Binary validates prefix byte and echoes remainder.",
                        "focus_evidence_ids": citable[:2],
                        "probe_k": 2,
                        "tournament_k": 2,
                        "selection_reason": "llm_boundary_probe",
                        "probe_inputs_hex": ["0001", "ff7f"],
                    }
                )
            return ModelResponse(
                text=text,
                ok=True,
                model=self.model_id,
                usage_available=True,
                prompt_tokens=self.agent_prompt_tokens,
                completion_tokens=self.agent_completion_tokens,
                http_attempts=1,
                finish_reason="stop",
            )

        # Standard MockBackend-equivalent responses for core analyst/implementer roles
        return MockBackend(max_tokens=FROZEN_MAX_TOKENS).chat(
            messages, role=role, seed=seed
        )


def test_llm_agent_mode_fallback_on_malformed_json_and_budget_caps(
    tmp_path, built_targets
):
    cfg = smoke_config()
    cfg.targets = ["pktdec"]
    cfg.repetitions = 1
    cfg.arms = ["D"]
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS

    # Tight per-agent cap: max 1 call/run and max 150 tokens/run.
    # Each scripted agent response uses 140 tokens (100+40), so call #1 succeeds
    # and call #2 fails over cleanly via agent_budget_exhausted without exceeding cap.
    tight_policy = AgentBudgetPolicy(
        max_llm_calls_per_agent_per_step=2,
        max_llm_calls_per_agent_per_run=1,
        max_llm_tokens_per_agent_per_run=150,
    )
    oracle = load_oracle("pktdec", cfg.process, DEFAULT_BIN_DIR)
    ledger = Ledger(str(tmp_path / "ledger.sqlite"))
    backend = _ScriptedExperimentalBackend(malformed_agent_eval=True)
    out_dir = tmp_path / "pktdec" / "armD_rep0"
    try:
        ctx = RunContext(
            config=cfg,
            ledger=ledger,
            backend=backend,
            oracle=oracle,
            target_id="pktdec",
            arm="D",
            rep=0,
            seed=777,
            run_id="pktdec_armD_rep0",
            out_dir=out_dir,
            initial=[b"", b"\x01A"],
            refinement=[b"\x02B", b"\x03C", b"\xff"],
            agent_mode=AGENT_MODE_LLM,
            agent_budget_policy=tight_policy,
        )
        res = run_arm(ctx)
        db_agent_calls = ledger.list_agent_llm_calls("pktdec_armD_rep0")
        planner_calls = ledger.conn.execute(
            "SELECT COUNT(*) FROM model_calls WHERE run_id=? AND role='planner'",
            ("pktdec_armD_rep0",),
        ).fetchone()[0]
    finally:
        ledger.close()

    assert res["status"] == "ok"
    assert res["agent_mode"] == AGENT_MODE_LLM
    assert planner_calls == 0
    assert "planner" not in backend.roles_called

    usage = res["agent_llm_usage"]
    assert usage["total_calls"] == len(db_agent_calls)
    assert usage["total_fallbacks"] >= 1
    for astats in usage["per_agent"].values():
        assert astats["calls_used"] <= tight_policy.max_llm_calls_per_agent_per_run
        assert astats["accepted_tokens"] <= tight_policy.max_llm_tokens_per_agent_per_run

    # Token-cap rejection test when a single response exceeds max_llm_tokens_per_agent_per_run
    token_capped_policy = AgentBudgetPolicy(
        max_llm_calls_per_agent_per_step=1,
        max_llm_calls_per_agent_per_run=2,
        max_llm_tokens_per_agent_per_run=50,
    )
    reg = AgentRegistry()
    runner = AgentRunner(
        reg,
        budget_policy=token_capped_policy,
        agent_mode=AGENT_MODE_LLM,
        backend=_ScriptedExperimentalBackend(agent_prompt_tokens=40, agent_completion_tokens=30),
    )
    parsed, fb = runner._invoke_agent_llm(
        step=0,
        agent_id="agt-static",
        call_kind="generate",
        messages=[{"role": "user", "content": "{}"}],
    )
    assert parsed is None
    assert fb == "agent_token_budget_exceeded"
    assert runner.llm_usage_summary()["per_agent"]["agt-static"]["accepted_tokens"] == 0


# ===========================================================================
# 3. Controlled CTAP Ablation in LLM Mode & Evidence Tier Integrity
# ===========================================================================


def test_ablation_llm_mode_ctap_toggle_verify_and_experimental_tier(
    tmp_path, built_targets
):
    cfg = smoke_config()
    cfg.experiment_id = "phase5_ablation"
    cfg.targets = ["pktdec"]
    cfg.repetitions = 1
    cfg.backend.max_tokens = FROZEN_MAX_TOKENS

    # A. Experimental backend + agent_mode="llm" -> EXPERIMENTAL (real LLM backend)
    exp_report = run_ctap_ablation(
        cfg,
        tmp_path / "exp_ablation",
        backend_factory=lambda _c: _ScriptedExperimentalBackend(),
        ensure_built=False,
        progress=False,
        agent_mode=AGENT_MODE_LLM,
    )
    assert exp_report["experimental"] is True
    assert exp_report["evidence_tier"] == "EXPERIMENTAL (real LLM backend)"
    assert exp_report["controlled_constants"]["agent_mode"] == AGENT_MODE_LLM
    assert "Sample-size caveat" in exp_report["empirical_observations"]["interpretation_notice"]

    eng = exp_report["engineering_correctness"]
    assert eng["ok"] is True
    assert eng["without_ctap_verify_ok"] is True
    assert eng["with_ctap_verify_ok"] is True
    assert eng["zero_cross_agent_proposals_when_disabled"] is True
    assert eng["zero_cross_agent_reuses_when_disabled"] is True
    assert eng["no_terminate_in_pool"] is True
    assert eng["no_planner_llm_calls"] is True

    emp = exp_report["empirical_observations"]
    cond_no = emp["conditions"]["without_ctap"]
    cond_yes = emp["conditions"]["with_ctap"]
    assert cond_no["cross_agent_proposals"] == 0
    assert cond_no["cross_agent_authorized_reuses"] == 0
    assert cond_yes["cross_agent_proposals"] > 0
    assert cond_no["total_agent_llm_calls"] > 0
    assert cond_yes["total_agent_llm_calls"] > 0

    # Verify fail-closed rejection when agent_llm_usage breaches budget_policy
    ablation_root = Path(exp_report["ablation_root"])
    with_dir = ablation_root / "with_ctap"
    res_path = with_dir / "pktdec" / "armD_rep0" / "run_result.json"
    tampered = json.loads(res_path.read_text(encoding="utf-8"))
    tampered["agent_llm_usage"]["per_agent"]["agt-static"]["calls_used"] = 999
    res_path.write_text(json.dumps(tampered), encoding="utf-8")

    cfg_yes = copy.deepcopy(cfg)
    cfg_yes.experiment_id = "with_ctap"
    cfg_yes.arms = ["D"]
    v_tampered = verify_artifacts(cfg_yes, with_dir)
    assert v_tampered["ok"] is False
    assert any(
        REPRO_ERROR in err and "max_llm_calls_per_agent_per_run" in err
        for err in v_tampered["errors"]
    )

    # Confirm planner made 0 LLM calls in SQLite
    conn = sqlite3.connect(str(with_dir / "ledger.sqlite"))
    try:
        p_calls = conn.execute(
            "SELECT COUNT(*) FROM model_calls WHERE role='planner'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert p_calls == 0

    # B. Mock backend even with --agent-mode llm MUST remain NON-EXPERIMENTAL
    mock_report = run_ctap_ablation(
        cfg,
        tmp_path / "mock_ablation",
        backend_factory=lambda _c: MockBackend(max_tokens=FROZEN_MAX_TOKENS),
        ensure_built=False,
        progress=False,
        agent_mode=AGENT_MODE_LLM,
    )
    assert mock_report["experimental"] is False
    assert "NON-EXPERIMENTAL" in mock_report["evidence_tier"]
    assert mock_report["engineering_correctness"]["ok"] is True

    # CLI check with --backend mock --agent-mode llm
    rc = cli_main(
        [
            "ablate-ctap",
            "--backend",
            "mock",
            "--agent-mode",
            "llm",
            "--targets",
            "pktdec",
            "--runs-root",
            str(tmp_path / "cli_llm_mock"),
        ]
    )
    assert rc == 0
