# ReconX Real Backend Contract (Phase 2)

**Date**: 2026-12-18  
**Sources Audited**:
- Primary repo (`feature/desktop-3d-arena`): `/home/grothyous/reconx-pr9/src/reconx/`
- Arena server package (`phase-6-empirical-benchmark-deep-re`, live at `127.0.0.1:8765`): `/home/grothyous/reconx/reconx_arena/`

---

## 1. Backend Architecture & Entrypoints

- **Core Engine (`src/reconx/`)**: Synchronous Python CLI (`__main__.py:main`) and experiment runner (`runner.py:run_experiment`). No HTTP server exists in `src/reconx/`.
- **Arena HTTP/SSE Wrapper (`reconx_arena/`)**: Standard-library `ThreadingHTTPServer` (`reconx_arena/api.py:ArenaHTTPServer`, `protocol_version = "HTTP/1.1"`). Entrypoint:
  ```bash
  PYTHONPATH=src:. python -m reconx_arena serve --host 127.0.0.1 --port 8765 --runs-root runs --registry-dir arena_runs --config config/smoke.json --max-workers 2
  ```
- **Execution Coupling (`reconx_arena/adapter.py` & `run_manager.py`)**:
  - `RunManager.create_run()` enqueues execution on a `ThreadPoolExecutor(max_workers=2)`.
  - `ReconXAdapter.run()` loads the JSON config, enforces `backend_mode`:
    - `"mock"` -> `MockBackend(seed=cfg.backend.seed, max_tokens=cfg.backend.max_tokens)`
    - `"config"` -> rejects if `cfg.backend.kind == "mock"` (`BackendNotConfiguredError` -> HTTP `400`), otherwise passes `backend=None` so `run_experiment` constructs the configured real LLM backend.
  - Invokes `reconx.runner.run_experiment(...)` fixed to **Arm B (`arms=["B"]`)**, **1 target**, **1 repetition (`repetitions=1`)**, passing `event_sink_factory` -> `JsonlEventSink` (`events.jsonl` + `events.meta.json`).
  - `RunManager.evaluate(run_id)` invokes `reconx.evaluate.evaluate_experiment(cfg, Path(record.run_dir))` deterministically (no LLM calls).

---

## 2. REST Contract (`reconx_arena/api.py`)

All responses include CORS headers (`Access-Control-Allow-Origin: *`, `Access-Control-Allow-Methods: GET, POST, OPTIONS`, `Access-Control-Allow-Headers: Content-Type, Last-Event-ID`).  
Error shape: `{"error": {"code": "<string>", "message": "<string>"}}`.

| Method | Path | Request / Query | Response (`200` / `201`) | Errors | Source |
|---|---|---|---|---|---|
| `GET` | `/api/health` | — | `{"ok": true, "service": "reconx-arena", "version": "reconx-arena-api-v1"}` | — | `api.py:186-188` |
| `GET` | `/api/targets` | — | `{"targets": [{"id": string, "label": string}, ...]}` | — | `api.py:189-191` |
| `GET` | `/api/participants` | — | `{"participants": Participant[]}` (5 participants) | — | `api.py:192-194` |
| `GET` | `/api/runs` | `?target=&status=` | `{"runs": RunRecord[]}` (sorted `created_at` desc) | — | `api.py:195-199` |
| `POST` | `/api/runs` | `{"target": string, "backend_mode"?: "mock"\|"config", "client_request_id"?: string, "config_path"?: string}` | `201` (new) / `200` (idempotent `client_request_id`): `RunRecord` | `400` (`invalid_json`, `invalid_body`, `invalid_config`, `unknown_target`, `launch_rejected`), `409` (`duplicate_run`), `413` (`body_too_large`) | `api.py:273-286` |
| `GET` | `/api/runs/{run_id}` | — | `RunRecord` (with `journal` as `Journal.to_dict()`) | `404` (`run_not_found`) | `api.py:200-209` |
| `GET` | `/api/runs/{run_id}/events` | `?after=0` (non-stream) | `{"run_id": string, "after": number, "events": ArenaEvent[], "last_seq": number}` | `400` (`invalid_query`), `404` (`run_not_found`) | `api.py:211-222` |
| `GET` | `/api/runs/{run_id}/acl` | `?after=0&participant=&performative=&round=&q=` | `{"run_id": string, "after": number, "participants": Participant[], "messages": AclMessage[]}` | `400` (`invalid_query`), `404` (`run_not_found`) | `api.py:223-240` |
| `GET` | `/api/runs/{run_id}/journal` | — | `Journal.to_dict()` (`path`, `run_id`, `complete`, `event_count`, `last_seq`, `errors`, `warnings`, `meta`) | `404` (`run_not_found`) | `api.py:241-243` |
| `GET` | `/api/runs/{run_id}/artifacts` | — | `ArtifactsPayload` (includes `held_out` and `held_out_behavioral_agreement`) | `404` (`run_not_found`) | `api.py:244-246` |
| `GET` | `/api/runs/{run_id}/candidates/{name}` | — | `{"name": string, "sha256": string \| null, "source": string, "chars": number}` | `404` (`run_not_found`, `candidate_not_found`) | `api.py:247-255` |
| `GET` | `/api/runs/{run_id}/replay` | `?allow_incomplete=1&seq=N&index=N` | `ReplayState` | `400` (`invalid_query`, `replay_error`), `404` (`run_not_found`) | `api.py:256-264` |
| `POST` | `/api/runs/{run_id}/evaluate` | — | `{"run_id": string, "evaluation": object}` | `400`/`404` | `api.py:287-294` |

*(Note: Cancellation `POST /api/runs/{run_id}/cancel` is **NOT IMPLEMENTED** in `reconx_arena`.)*

---

## 3. SSE / Event Streaming Contract (`api.py:433-501`, `events.py`)

- **Endpoint**: `GET /api/runs/{run_id}/events?after=N&stream=1` (also honors `Last-Event-ID` header via `after = max(after, int(Last-Event-ID))`).
- **Ordering & Replay**: Reads `events.jsonl` from disk in `seq` order, filtering `seq > after` (`0.2s` poll interval). Connecting with `after=0` replays all recorded events from the start.
- **SSE Frames**:
  - `event: reconx-event` with `id: <seq>` and `data: <ArenaEvent JSON>` (`schema_version: "reconx-event-v1"`).
  - `event: stream.end` with `data: {"run_id": string, "last_seq": number, "status": string, "run_result_status": string | null, "error": string | null}` when `run.finished` is seen or `record.status in ("completed", "failed", "interrupted")`, followed by a final drain and stream close.
  - Heartbeat: `: keepalive\n\n` every `15.0s` of inactivity.

### Event Types (`reconx-event-v1`)

| Event Type | Actual Producer | Key Payload Fields | GUI Consumer |
|---|---|---|---|
| `run.started` | `arms.py` / `runner.py` | `target`, `arm`, `rep`, `n_initial`, `n_refinement`, `n_heldout`, `budgets` | `orchestrator` active, `targetDoc -> in_progress` |
| `oracle.initial_observations` | `TargetOracle.observe` (`targets.py`, `observe.py`) | `count`, `inputs_preview` | `oracle` scanning, `initialObservations` counter |
| `refinement.round.started` | `arms.py` | `round`, `max_rounds` | `round` counter, `orchestrator` active |
| `model.call.requested` | `arms.py:_model_call` | `call_id`, `role`, `prompt_chars`, `model` | `implementer` thinking |
| `model.call.completed` | `arms.py:_model_call` | `call_id`, `role`, `ok`, `response_chars`, `tokens_in`, `tokens_out`, `latency_s`, `error` | `implementer` success/failed, `modelCalls` counter |
| `model.call.failed` | `arms.py:_model_call` | `call_id`, `role`, `error` | `implementer` failed |
| `candidate.saved` | `arms.py` | `candidate_name`, `sha256`, `chars` | `implementer` sending, `candidatesSaved` counter |
| `candidate.compiled` | `candidate.py:compile_candidate` | `candidate_name`, `ok`, `error_excerpt` | `compiler_tester` working/failed |
| `differential_test.completed` | `diff.py:diff_test` | `total_tested`, `mismatches`, `first_mismatch` | `compiler_tester` working/success |
| `counterexample.recorded` | `arms.py` | `round`, `input_preview`, `reason` | `counterexamplesRecorded` counter |
| `counterexample.disclosed` | `arms.py` | `round`, `input_preview`, `expected_preview`, `actual_preview` | `counterexamplesDisclosed` counter |
| `refinement.round.completed` | `arms.py` | `round`, `compiled`, `mismatches`, `stop_reason` | `orchestrator` / `compiler_tester` |
| `run.finished` | `arms.py` / `runner.py` | `status` (`"ok"` \| `"error"` \| ...), `stop_reason`, `best_candidate`, `wall_time_s`, `error` | Terminal run status (`completed` vs `failed`), `targetDoc -> verified \| error` |

---

## 4. ReconX Execution Semantics

| Function | Real Implementation (`src/reconx/`) | Autonomous LLM? | External Process? |
|---|---|---|---|
| **ReconX Orchestrator** | Deterministic Python loop in `arms.py` (`run_arm` / Arm B) | No (deterministic) | No |
| **Implementer** | `_model_call(ctx, "implementer", ...)` -> `BackendBase.chat` (`backend.py` / `pi_backend.py`) | Yes (when `backend_mode="config"`) | HTTP/subprocess to LLM provider |
| **Reference Oracle** | `TargetOracle.observe` (`targets.py` -> `observe.py:run_observed`) | **No** (deterministic) | Yes (compiled target binary under `setrlimit`/Job Object) |
| **Compiler / Runtime** | `compile_candidate` + `candidate_observe` (`candidate.py`) | **No** (deterministic) | Yes (`gcc -O1 -std=c11` + compiled candidate binary) |
| **Differential Tester** | `diff_test` (`diff.py`), `evaluate_experiment` (`evaluate.py`) | **No** (deterministic) | No |

---

## 5. FIPA-ACL Communication Audit

- **Classification**: **`BACKEND_EVENT_PROJECTION`** (NOT `REAL_ACL_MESSAGE`).
- **Evidence**:
  - `src/reconx/` produces **zero** FIPA-ACL messages.
  - `reconx_arena/acl_projection.py` deterministically maps each of the 13 `reconx-event-v1` events 1-to-1 into `reconx-acl-v1` using only 3 performatives (`request`, `inform`, `failure`).
  - `desktop-3d/src/state/aclMapper.ts` further re-maps events into 7 visual performatives (`cfp`, `request`, `propose`, `accept_proposal`, `reject_proposal`, `inform`, `failure`) for 3D capsules and bubbles.
  - Therefore, the GUI **must** label ACL/terminal items clearly as **event projections** (e.g., `Event Projection · reconx-acl-v1`), and never claim agents are conducting autonomous FIPA-ACL negotiation.
