"""HTTP API and live event streaming for ReconX Arena.

Standard-library only: no web framework is added to the ReconX dependency
surface. The API is a thin transport over ``RunManager``; it never executes
ReconX logic itself.

Endpoints
---------
GET  /api/health
GET  /api/targets
GET  /api/runs
POST /api/runs
GET  /api/runs/{run_id}
GET  /api/runs/{run_id}/events?after=N[&stream=1]
GET  /api/runs/{run_id}/acl?after=N
GET  /api/runs/{run_id}/journal
GET  /api/runs/{run_id}/artifacts
GET  /api/runs/{run_id}/candidates/{name}
GET  /api/runs/{run_id}/replay?index=N | ?seq=N
POST /api/runs/{run_id}/evaluate
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from reconx.config import load_config
from reconx.targets import REPO_ROOT

from .acl_projection import PARTICIPANTS, filter_messages
from .adapter import (
    AdapterError,
    BackendNotConfiguredError,
    RunExistsError,
    UnknownTargetError,
    sanitize_error,
)
from .run_manager import DuplicateRunError, RunManager, RunNotFoundError
from .simulation.manager import SimManager
from .simulation.runtime import RuntimeConfig

API_VERSION = "reconx-arena-api-v1"
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"
MAX_BODY_BYTES = 1_048_576
_RUN_ID_RE = re.compile(r"^arena-[A-Za-z0-9._-]{1,120}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _resolve_config_path(raw: str | None) -> Path | None:
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    config_dir = (REPO_ROOT / "config").resolve()
    candidate = Path(text)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (config_dir / candidate).resolve()
    if resolved.parent != config_dir or not resolved.is_file():
        raise ApiError(400, "invalid_config",
                       "config_path must name an existing file directly inside the repository config/ directory")
    return resolved


class ArenaHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, manager: RunManager,
                 static_dir: Path | None = None,
                 sim_manager: SimManager | None = None) -> None:
        super().__init__(address, handler)
        self.manager = manager
        self.sim_manager = sim_manager if sim_manager is not None else SimManager()
        self.static_dir = Path(static_dir) if static_dir else FRONTEND_DIST


class ArenaHandler(BaseHTTPRequestHandler):
    server: ArenaHTTPServer
    protocol_version = "HTTP/1.1"

    # --------------------------------------------------------------- helpers
    def log_message(self, format: str, *args) -> None:
        # Keep test/CI output quiet; real errors are returned in responses.
        return

    def _cors(self) -> None:
        origin = (self.headers.get("Origin") or "").strip()
        allowed_extra = {
            o.strip()
            for o in os.environ.get("RECONX_ALLOWED_ORIGINS", "").split(",")
            if o.strip()
        }
        allow_origin = "http://127.0.0.1"
        if origin in ("null", "file://") or origin in allowed_extra:
            allow_origin = origin
        elif origin:
            parsed = urlparse(origin)
            if parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                allow_origin = origin
        self.send_header("Access-Control-Allow-Origin", allow_origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Last-Event-ID")

    def _send_json(self, status: int, payload: Any) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "body_too_large", "request body exceeds 1 MiB")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "invalid_json", f"invalid JSON body: {exc}") from None
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_body", "JSON body must be an object")
        return data

    def _segments(self) -> list[str]:
        return [unquote(s) for s in urlparse(self.path).path.split("/") if s]

    # ------------------------------------------------------------- dispatch
    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except ApiError as exc:
            self._error(exc.status, exc.code, exc.message)
        except RunNotFoundError:
            self._error(404, "run_not_found", "run not found")
        except Exception as exc:  # noqa: BLE001 - transport boundary
            self._error(500, "internal_error", sanitize_error(f"{type(exc).__name__}: {exc}"))

    def do_POST(self) -> None:
        try:
            self._handle_post()
        except ApiError as exc:
            self._error(exc.status, exc.code, exc.message)
        except RunNotFoundError:
            self._error(404, "run_not_found", "run not found")
        except DuplicateRunError as exc:
            self._error(409, "duplicate_run", str(exc))
        except UnknownTargetError as exc:
            self._error(400, "unknown_target", str(exc))
        except (BackendNotConfiguredError, RunExistsError, AdapterError) as exc:
            self._error(400, "launch_rejected", sanitize_error(str(exc)))
        except Exception as exc:  # noqa: BLE001 - transport boundary
            self._error(500, "internal_error", sanitize_error(f"{type(exc).__name__}: {exc}"))

    # ------------------------------------------------------------------- GET
    def _handle_get(self) -> None:
        seg = self._segments()
        query = parse_qs(urlparse(self.path).query)
        if not seg or seg[0] != "api":
            self._serve_static()
            return
        if len(seg) >= 2 and seg[0] == "api" and seg[1] == "sim":
            self._handle_sim_get(seg, query)
            return
        if seg == ["api", "health"]:
            self._send_json(200, {"ok": True, "service": "reconx-arena", "version": API_VERSION})
            return
        if seg == ["api", "capabilities"]:
            cfg_path = getattr(self.server.manager.adapter, "config_path", None)
            cfg_info: dict[str, Any] = {
                "config_name": cfg_path.name if cfg_path else None,
                "kind": "mock",
                "model": "mock-backend-v1",
                "configured": False,
            }
            if cfg_path and cfg_path.is_file():
                try:
                    cfg = load_config(cfg_path)
                    cfg_info = {
                        "config_name": cfg_path.name,
                        "kind": cfg.backend.kind,
                        "model": cfg.backend.model or "mock-backend-v1",
                        "configured": bool(cfg.backend.configured) and cfg.backend.kind != "mock",
                    }
                except Exception as exc:  # noqa: BLE001
                    cfg_info["config_error"] = sanitize_error(str(exc))
            self._send_json(200, {
                "ok": True,
                "version": API_VERSION,
                "backend": cfg_info,
                "toolchain": {
                    "gcc": bool(shutil.which("gcc") or shutil.which("clang")),
                    "pi": bool(shutil.which("pi")),
                },
            })
            return
        if seg == ["api", "targets"]:
            self._send_json(200, {"targets": self.server.manager.adapter.targets()})
            return
        if seg == ["api", "participants"]:
            self._send_json(200, {"participants": list(PARTICIPANTS.values())})
            return
        if seg == ["api", "runs"]:
            runs = self.server.manager.list_runs(
                target=_one(query, "target"), status=_one(query, "status"))
            self._send_json(200, {"runs": runs})
            return
        if len(seg) >= 3 and seg[0] == "api" and seg[1] == "runs":
            run_id = seg[2]
            if not _RUN_ID_RE.match(run_id):
                raise ApiError(404, "run_not_found", "run not found")
            if len(seg) == 3:
                record = self.server.manager.get(run_id)
                payload = record.to_dict()
                payload["journal"] = self.server.manager.journal_state(run_id)
                self._send_json(200, payload)
                return
            action = seg[3]
            if action == "events":
                after = _int_query(query, "after", 0) or 0
                if _one(query, "stream") in ("1", "true", "yes"):
                    self._stream_events(run_id, after)
                else:
                    events = self.server.manager.events(run_id, after=after)
                    self._send_json(200, {
                        "run_id": run_id, "after": after,
                        "events": events,
                        "last_seq": events[-1]["seq"] if events else after,
                    })
                return
            if action == "acl":
                after = _int_query(query, "after", 0) or 0
                messages = self.server.manager.acl(run_id, after=after)
                filtered = filter_messages(
                    messages,
                    participant=_one(query, "participant"),
                    performative=_one(query, "performative"),
                    round=_int_query(query, "round", None),
                    query=_one(query, "q"),
                    after_seq=after,
                )
                self._send_json(200, {
                    "run_id": run_id,
                    "after": after,
                    "participants": list(PARTICIPANTS.values()),
                    "messages": filtered,
                })
                return
            if action == "journal":
                self._send_json(200, self.server.manager.journal_state(run_id))
                return
            if action == "artifacts":
                self._send_json(200, self.server.manager.artifacts(run_id))
                return
            if action == "candidates" and len(seg) == 5:
                from .artifacts import read_candidate

                record = self.server.manager.get(run_id)
                candidate = read_candidate(record.run_dir, record.target, seg[4])
                if candidate is None:
                    raise ApiError(404, "candidate_not_found", "candidate not found")
                self._send_json(200, candidate)
                return
            if action == "replay":
                controller = self.server.manager.replay(
                    run_id, allow_incomplete=_one(query, "allow_incomplete") in ("1", "true"))
                if "seq" in query:
                    controller.seek_seq(_int_query(query, "seq", 0) or 0)
                elif "index" in query:
                    controller.seek(_int_query(query, "index", 0) or 0)
                self._send_json(200, controller.state())
                return
        raise ApiError(404, "not_found", "endpoint not found")

    # ------------------------------------------------------------------ POST
    def _handle_post(self) -> None:
        seg = self._segments()
        if len(seg) >= 2 and seg[0] == "api" and seg[1] == "sim":
            self._handle_sim_post(seg)
            return
        if seg == ["api", "runs"]:
            body = self._body()
            target = str(body.get("target") or "").strip()
            backend_mode = str(body.get("backend_mode") or "mock").strip()
            client_request_id = body.get("client_request_id")
            config_path = _resolve_config_path(body.get("config_path"))
            record = self.server.manager.create_run(
                target,
                backend_mode=backend_mode,
                config_path=config_path,
                client_request_id=str(client_request_id) if client_request_id else None,
            )
            self._send_json(201 if record.status == "queued" else 200, record.to_dict())
            return
        if len(seg) == 4 and seg[0] == "api" and seg[1] == "runs" and seg[3] == "evaluate":
            run_id = seg[2]
            if not _RUN_ID_RE.match(run_id):
                raise ApiError(404, "run_not_found", "run not found")
            self.server.manager.get(run_id)
            result = self.server.manager.evaluate(run_id)
            self._send_json(200, {"run_id": run_id, "evaluation": result})
            return
        raise ApiError(404, "not_found", "endpoint not found")

    # ----------------------------------------------------------------- SIM
    def _handle_sim_get(self, seg: list[str], query: dict[str, list[str]]) -> None:
        sim = self.server.sim_manager
        if seg == ["api", "sim", "runs"]:
            self._send_json(200, {"runs": sim.list_runs()})
            return
        if len(seg) < 4 or seg[2] != "runs":
            raise ApiError(404, "not_found", "endpoint not found")
        run_id = seg[3]
        try:
            sim.get(run_id)
        except KeyError:
            raise ApiError(404, "sim_run_not_found", "simulation run not found") from None
        if len(seg) == 4:
            self._send_json(200, sim.snapshot(run_id))
            return
        action = seg[4]
        if action == "world":
            self._send_json(200, sim.world(run_id))
            return
        if action == "agents":
            self._send_json(200, sim.agents(run_id))
            return
        if action == "decisions":
            self._send_json(200, {"decisions": sim.decisions(run_id)})
            return
        if action == "messages":
            self._send_json(200, {"messages": sim.messages(run_id)})
            return
        if action == "events":
            after = _int_query(query, "after", 0) or 0
            if _one(query, "stream") in ("1", "true", "yes"):
                self._stream_sim_events(run_id, after)
            else:
                events = sim.events(run_id, after=after)
                self._send_json(200, {"run_id": run_id, "after": after, "events": events,
                                      "last_seq": events[-1]["seq"] if events else after})
            return
        if action == "replay":
            index = _int_query(query, "index", None)
            self._send_json(200, sim.replay(run_id, index=index))
            return
        raise ApiError(404, "not_found", "endpoint not found")

    def _handle_sim_post(self, seg: list[str]) -> None:
        sim = self.server.sim_manager
        if seg == ["api", "sim", "runs"]:
            body = self._body()
            agents: dict[str, dict[str, Any]] = {}
            for aid, spec in (body.get("agents") or {}).items():
                agents[str(aid)] = {
                    "role": str(spec.get("role", "sim_agent")),
                    "x": int(spec["x"]),
                    "y": int(spec["y"]),
                    "goal": spec.get("goal"),
                }
            config = RuntimeConfig(
                run_id=str(body.get("run_id") or ""),
                width=int(body.get("width", 40)),
                height=int(body.get("height", 30)),
                blocked={tuple(b) for b in body.get("blocked", [])},
                agents=agents,
                tick_rate_ms=int(body.get("tick_rate_ms", 500)),
                max_ticks=int(body.get("max_ticks", 1000)),
                interaction_range=int(body.get("interaction_range", 2)),
                policy_id=str(body.get("policy_id", "deterministic-baseline-v1")),
                seed=int(body.get("seed", 0)),
            )
            run = sim.create_run(config)
            self._send_json(201, sim.snapshot(run.run_id))
            return
        if len(seg) == 5 and seg[2] == "runs":
            run_id = seg[3]
            action = seg[4]
            try:
                sim.get(run_id)
            except KeyError:
                raise ApiError(404, "sim_run_not_found", "simulation run not found") from None
            if action == "start":
                self._send_json(200, sim.start(run_id))
                return
            if action == "pause":
                self._send_json(200, sim.pause(run_id))
                return
            if action == "resume":
                self._send_json(200, sim.resume(run_id))
                return
            if action == "stop":
                self._send_json(200, sim.stop(run_id))
                return
            if action == "step":
                self._send_json(200, sim.step(run_id) or {})
                return
        raise ApiError(404, "not_found", "endpoint not found")

    def _stream_sim_events(self, run_id: str, after: int) -> None:
        sim = self.server.sim_manager
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.end_headers()
        last = after
        last_keepalive = time.monotonic()
        try:
            while True:
                for event in sim.events(run_id, after=last):
                    seq = int(event.get("seq", 0))
                    if seq <= last:
                        continue
                    self.wfile.write(
                        b"id: " + str(seq).encode() + b"\n"
                        b"event: sim-event\n"
                        b"data: " + _json_bytes(event) + b"\n\n"
                    )
                    last = seq
                snap = sim.snapshot(run_id)
                if snap["status"] in ("finished", "stopped", "failed"):
                    end = _json_bytes({"run_id": run_id, "last_seq": last,
                                       "status": snap["status"]})
                    self.wfile.write(b"event: stream.end\ndata: " + end + b"\n\n")
                    self.wfile.flush()
                    break
                now = time.monotonic()
                if now - last_keepalive >= 15.0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_keepalive = now
                time.sleep(0.3)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            self.close_connection = True
    # ------------------------------------------------------------------- SSE
    def _stream_events(self, run_id: str, after: int) -> None:
        manager = self.server.manager
        manager.get(run_id)  # 404 before opening the stream
        header_last = self.headers.get("Last-Event-ID")
        if header_last:
            try:
                after = max(after, int(header_last))
            except ValueError:
                pass
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.end_headers()

        last = after
        terminal_seen = False
        last_keepalive = time.monotonic()
        try:
            while True:
                events = manager.events(run_id, after=last)
                for event in events:
                    seq = int(event.get("seq", 0))
                    if seq <= last:
                        continue
                    payload = _json_bytes(event)
                    self.wfile.write(
                        b"id: " + str(seq).encode() + b"\n"
                        b"event: reconx-event\n"
                        b"data: " + payload + b"\n\n"
                    )
                    last = seq
                    if event.get("type") == "run.finished":
                        terminal_seen = True
                record = manager.get(run_id)
                if terminal_seen or record.status in ("completed", "failed", "interrupted"):
                    # One final read closes the race between the terminal event
                    # and the status transition.
                    for event in manager.events(run_id, after=last):
                        seq = int(event.get("seq", 0))
                        if seq <= last:
                            continue
                        self.wfile.write(
                            b"id: " + str(seq).encode() + b"\n"
                            b"event: reconx-event\n"
                            b"data: " + _json_bytes(event) + b"\n\n"
                        )
                        last = seq
                    end = _json_bytes({
                        "run_id": run_id, "last_seq": last,
                        "status": record.status,
                        "run_result_status": record.run_result_status,
                        "error": record.error,
                    })
                    self.wfile.write(b"event: stream.end\ndata: " + end + b"\n\n")
                    self.wfile.flush()
                    break
                now = time.monotonic()
                if now - last_keepalive >= 15.0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_keepalive = now
                time.sleep(0.2)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            self.close_connection = True

    # ---------------------------------------------------------------- static
    def _serve_static(self) -> None:
        static_dir = self.server.static_dir
        path = unquote(urlparse(self.path).path)
        if path in ("", "/"):
            path = "/index.html"
        target = (static_dir / path.lstrip("/")).resolve()
        try:
            target.relative_to(static_dir.resolve())
        except ValueError:
            self._error(403, "forbidden", "path escapes the static directory")
            return
        if not target.is_file():
            if path == "/index.html":
                self._send_json(503, {
                    "error": {
                        "code": "frontend_not_built",
                        "message": "frontend/dist/index.html is missing; run `npm install && npm run build` in frontend/",
                    }
                })
            else:
                self._error(404, "not_found", "file not found")
            return
        body = target.read_bytes()
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if target.name == "index.html":
            self.send_header("Cache-Control", "no-cache")
        else:
            self.send_header("Cache-Control", "public, max-age=3600")
        self._cors()
        self.end_headers()
        self.wfile.write(body)


def _one(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return values[0] if values else None


def _int_query(query: dict[str, list[str]], key: str, default: int | None) -> int | None:
    raw = _one(query, key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise ApiError(400, "invalid_query", f"{key} must be an integer") from None


def create_server(
    manager: RunManager,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    static_dir: str | Path | None = None,
) -> ArenaHTTPServer:
    return ArenaHTTPServer(
        (host, int(port)), ArenaHandler, manager=manager,
        static_dir=Path(static_dir) if static_dir else FRONTEND_DIST,
    )


def serve(manager: RunManager, *, host: str = "127.0.0.1", port: int = 8765,
          static_dir: str | Path | None = None) -> None:
    server = create_server(manager, host=host, port=port, static_dir=static_dir)
    print(f"ReconX Arena API listening on http://{host}:{server.server_port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()
