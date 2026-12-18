"""Integration tests for reconx_arena HTTP API, SSE replay, CORS, and recovery."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from reconx_arena.adapter import ReconXAdapter
from reconx_arena.api import ArenaHandler, ArenaHTTPServer
from reconx_arena.run_manager import RunManager


@pytest.fixture()
def arena_server(tmp_path: Path):
    runs_root = tmp_path / "runs"
    reg_dir = tmp_path / "registry"
    cfg_path = Path(__file__).resolve().parents[1] / "config" / "smoke.json"
    adapter = ReconXAdapter(runs_root=runs_root, config_path=cfg_path)
    manager = RunManager(
        adapter,
        registry_dir=reg_dir,
        runs_root=runs_root,
        config_path=cfg_path,
        max_workers=1,
    )
    server = ArenaHTTPServer(("127.0.0.1", 0), ArenaHandler, manager=manager)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        yield base_url, runs_root, reg_dir, cfg_path
    finally:
        server.shutdown()
        server.server_close()
        manager.close()


def _get_json(url: str, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], dict]:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_health_capabilities_participants_and_restricted_cors(arena_server):
    base_url, _, _, _ = arena_server
    status, headers, health = _get_json(
        f"{base_url}/api/health",
        headers={"Origin": "http://127.0.0.1:5173"},
    )
    assert status == 200
    assert health["ok"] is True
    assert health["service"] == "reconx-arena"
    assert headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:5173"

    _, evil_headers, _ = _get_json(
        f"{base_url}/api/health",
        headers={"Origin": "https://evil.example"},
    )
    assert evil_headers.get("Access-Control-Allow-Origin") != "https://evil.example"
    assert evil_headers.get("Access-Control-Allow-Origin") != "*"

    status, _, caps = _get_json(f"{base_url}/api/capabilities")
    assert status == 200
    assert caps["ok"] is True
    assert "backend" in caps
    assert "toolchain" in caps

    status, _, parts = _get_json(f"{base_url}/api/participants")
    assert status == 200
    ids = {p["id"] for p in parts["participants"]}
    assert {"orchestrator", "implementer", "oracle", "differential_tester"}.issubset(ids)


def test_unconfigured_real_mode_rejected(arena_server):
    import time
    base_url, _, _, _ = arena_server
    status, created = _post_json(
        f"{base_url}/api/runs",
        {"target": "pktdec", "backend_mode": "config"},
    )
    assert status == 201
    run_id = created["run_id"]
    deadline = time.monotonic() + 10.0
    final_rec = None
    while time.monotonic() < deadline:
        _, _, rec = _get_json(f"{base_url}/api/runs/{run_id}")
        if not rec["active"]:
            final_rec = rec
            break
        time.sleep(0.05)
    assert final_rec is not None
    assert final_rec["status"] == "failed"
    assert "mock" in (final_rec.get("error") or "").lower()


def test_mock_run_lifecycle_sse_replay_evaluate_and_restart(arena_server):
    base_url, runs_root, reg_dir, cfg_path = arena_server
    status, created = _post_json(
        f"{base_url}/api/runs",
        {"target": "pktdec", "backend_mode": "mock"},
    )
    assert status == 201
    run_id = created["run_id"]

    # Wait for run completion via RunManager or polling /api/runs/{run_id}
    import time
    deadline = time.monotonic() + 30.0
    final_rec = None
    while time.monotonic() < deadline:
        _, _, rec = _get_json(f"{base_url}/api/runs/{run_id}")
        if not rec["active"]:
            final_rec = rec
            break
        time.sleep(0.1)
    assert final_rec is not None
    assert final_rec["status"] == "completed"

    # Verify events & replay slicing (?after=N)
    _, _, ev_all = _get_json(f"{base_url}/api/runs/{run_id}/events?after=0")
    assert len(ev_all["events"]) >= 5
    assert ev_all["events"][0]["type"] == "run.started"
    assert ev_all["events"][-1]["type"] == "run.finished"

    _, _, ev_tail = _get_json(f"{base_url}/api/runs/{run_id}/events?after=2")
    assert all(e["seq"] > 2 for e in ev_tail["events"])

    # Verify held-out evaluation endpoint
    eval_status, eval_payload = _post_json(f"{base_url}/api/runs/{run_id}/evaluate", {})
    assert eval_status == 200
    assert eval_payload["run_id"] == run_id

    # Verify recovery after RunManager restart
    restarted = RunManager(
        ReconXAdapter(runs_root=runs_root, config_path=cfg_path),
        registry_dir=reg_dir,
        runs_root=runs_root,
        config_path=cfg_path,
        max_workers=1,
    )
    try:
        recovered = restarted.get(run_id)
        assert recovered.run_id == run_id
        assert recovered.status == "completed"
    finally:
        restarted.close()
