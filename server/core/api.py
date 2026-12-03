# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Localhost HTTP/JSON + SSE Control Plane API for CLI, Telegram adapter, and Tailscale Web GUI."""

from __future__ import annotations

import dataclasses
import hmac
import json
import logging
import queue
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .config import ServerConfig, ensure_ipc_token, safe_read_text
from .git_ops import REPO_NAMES, get_head_sha, get_log, list_repo_files
from .missions import (
    MissionValidationError,
    init_mission,
    list_missions,
    load_mission,
    mission_repo_dir,
    validate_mission_id,
)
from .scheduler import MissionScheduler

log = logging.getLogger("agy-missions.api")

MAX_REQUEST_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB


def _to_jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _safe_repo_file_read(repo_dir: Path, rel_path: str) -> str:
    raw = (rel_path or "").replace("\\", "/")
    if not raw or raw.startswith("/") or "\x00" in raw:
        raise ValueError(f"Unsafe repo file path: {rel_path!r}")
    norm = raw.rstrip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts) or ".git" in parts or ":" in parts[0]:
        raise ValueError(f"Unsafe repo file path: {rel_path!r}")
    candidate = repo_dir.joinpath(*parts)
    cur = repo_dir
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("Refusing symlink in file path")
    if not candidate.resolve().is_relative_to(repo_dir.resolve()):
        raise ValueError("Path escapes repository")
    text = safe_read_text(candidate)
    if text is None:
        raise FileNotFoundError(f"File not found: {rel_path}")
    return text


class CoreApiServer:
    """Loopback-only HTTP/JSON + SSE server for v3 Mission Control."""

    def __init__(
        self,
        config: ServerConfig,
        scheduler: MissionScheduler,
        *,
        approval_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        allow_tailscale_header_auth: bool = False,
    ) -> None:
        self.config = config
        self.scheduler = scheduler
        self.store = scheduler.store
        self.events = scheduler.events
        self.ipc_token = ensure_ipc_token(config.ipc_token_path)
        self.approval_handler = approval_handler
        # Control Plane IPC (127.0.0.1:8765) defaults to X-Bridge-Token ONLY so local processes
        # cannot spoof Tailscale-User-Login. Milestone 3 Web GUI will enable Tailscale auth on its
        # dedicated tailscale-served listener.
        self.allow_tailscale_header_auth = allow_tailscale_header_auth
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def server_address(self) -> tuple[str, int]:
        if self._httpd is None:
            return (self.config.ipc_host, self.config.ipc_port)
        host, port = self._httpd.server_address[:2]
        return (str(host), int(port))

    def _authenticate(self, headers: Any) -> str | None:
        """Return authenticated actor string, or None if unauthorized."""
        tok = (headers.get("X-Bridge-Token") or "").strip()
        if tok and hmac.compare_digest(tok, self.ipc_token):
            return "ipc_token"
        if self.allow_tailscale_header_auth and self.config.tailscale_allowed_users:
            ts_user = (headers.get("Tailscale-User-Login") or "").strip().lower()
            if ts_user and ts_user in self.config.tailscale_allowed_users:
                return f"tailscale:{ts_user}"
        return None

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        api = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                log.debug("HTTP %s - " + format, self.address_string(), *args)

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, default=_to_jsonable, ensure_ascii=False).encode("utf-8")
                self.close_connection = True
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> dict[str, Any]:
                length_raw = self.headers.get("Content-Length") or "0"
                try:
                    length = int(length_raw)
                except ValueError as exc:
                    raise ValueError("Invalid Content-Length") from exc
                if length < 0 or length > MAX_REQUEST_BODY_BYTES:
                    raise ValueError("Request body too large")
                if length == 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"Invalid JSON body: {exc}") from exc
                if not isinstance(obj, dict):
                    raise ValueError("JSON body must be an object")
                return obj

            def _require_auth(self) -> str | None:
                actor = api._authenticate(self.headers)
                if actor is None:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return actor

            def _handle_sse(self) -> None:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                sub = api.events.subscribe()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            event = sub.get(timeout=15.0)
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        chunk = (
                            f"event: {event['type']}\n"
                            f"data: {json.dumps(event, default=_to_jsonable, ensure_ascii=False)}\n\n"
                        ).encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    api.events.unsubscribe(sub)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = parse_qs(parsed.query)

                if path == "/health":
                    actor = api._authenticate(self.headers)
                    if actor is None:
                        self._send_json(HTTPStatus.OK, {"ok": True, "service": "agy-missions-v3"})
                        return
                    missions = list_missions(api.config.missions_dir)
                    pending = api.store.list_pending_merges(status="pending", limit=200)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "service": "agy-missions-v3",
                            "missions_count": len(missions),
                            "pending_merges": len(pending),
                        },
                    )
                    return

                if self._require_auth() is None:
                    return

                if path == "/events":
                    self._handle_sse()
                    return

                parts = [unquote(p) for p in path.lstrip("/").split("/") if p]
                try:
                    if parts == ["missions"]:
                        items = []
                        for m in list_missions(api.config.missions_dir):
                            mid = m["id"]
                            st = api.store.get_schedule_state(mid)
                            pms = api.store.list_pending_merges(mission_id=mid, status="pending")
                            items.append(
                                {
                                    "mission": m,
                                    "schedule_state": _to_jsonable(st),
                                    "running": api.scheduler.is_mission_running(mid),
                                    "pending_merges_count": len(pms),
                                }
                            )
                        self._send_json(HTTPStatus.OK, {"missions": items})
                        return

                    if len(parts) == 2 and parts[0] == "missions":
                        mid = validate_mission_id(parts[1])
                        m = load_mission(api.config.missions_dir, mid)
                        if m is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "mission_not_found"})
                            return
                        st = api.store.get_schedule_state(mid)
                        runs = api.store.list_runs(mid, limit=20)
                        pms = api.store.list_pending_merges(mission_id=mid, status="pending")
                        heads = {
                            r: get_head_sha(mission_repo_dir(api.config.missions_dir, mid, r))
                            for r in REPO_NAMES
                        }
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "mission": m,
                                "schedule_state": _to_jsonable(st),
                                "running": api.scheduler.is_mission_running(mid),
                                "repo_heads": heads,
                                "recent_runs": [_to_jsonable(r) for r in runs],
                                "pending_merges": [_to_jsonable(pm) for pm in pms],
                            },
                        )
                        return

                    if len(parts) == 3 and parts[0] == "missions" and parts[2] == "runs":
                        mid = validate_mission_id(parts[1])
                        lim = int((qs.get("limit") or ["25"])[0])
                        runs = api.store.list_runs(mid, limit=lim)
                        self._send_json(HTTPStatus.OK, {"runs": [_to_jsonable(r) for r in runs]})
                        return

                    if len(parts) == 2 and parts[0] == "runs":
                        run = api.store.get_run(parts[1])
                        if run is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "run_not_found"})
                            return
                        self._send_json(HTTPStatus.OK, {"run": _to_jsonable(run)})
                        return

                    if len(parts) == 5 and parts[0] == "missions" and parts[2] == "repo":
                        mid = validate_mission_id(parts[1])
                        repo_name = parts[3]
                        action = parts[4]
                        rdir = mission_repo_dir(api.config.missions_dir, mid, repo_name)
                        if not rdir.is_dir():
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "repo_not_found"})
                            return
                        if action == "tree":
                            self._send_json(
                                HTTPStatus.OK,
                                {"repo": repo_name, "files": list_repo_files(rdir)},
                            )
                            return
                        if action == "log":
                            lim = int((qs.get("limit") or ["20"])[0])
                            self._send_json(
                                HTTPStatus.OK,
                                {"repo": repo_name, "commits": get_log(rdir, limit=lim)},
                            )
                            return
                        if action == "file":
                            rel = (qs.get("path") or [""])[0]
                            content = _safe_repo_file_read(rdir, rel)
                            self._send_json(
                                HTTPStatus.OK,
                                {"repo": repo_name, "path": rel, "content": content},
                            )
                            return

                    if parts == ["merges"]:
                        mid_filter = (qs.get("mission_id") or [None])[0]
                        status_filter = (qs.get("status") or ["pending"])[0]
                        if status_filter == "all":
                            status_filter = None
                        lim = int((qs.get("limit") or ["50"])[0])
                        pms = api.store.list_pending_merges(
                            mission_id=mid_filter, status=status_filter, limit=lim
                        )
                        self._send_json(HTTPStatus.OK, {"merges": [_to_jsonable(pm) for pm in pms]})
                        return

                    if len(parts) == 2 and parts[0] == "merges":
                        pm = api.scheduler.find_merge(parts[1])
                        if pm is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "merge_not_found"})
                            return
                        self._send_json(HTTPStatus.OK, {"merge": _to_jsonable(pm)})
                        return

                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                except (MissionValidationError, ValueError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    log.exception("Unhandled GET error on %s", path)
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

            def do_POST(self) -> None:
                actor = self._require_auth()
                if actor is None:
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                parts = [unquote(p) for p in path.lstrip("/").split("/") if p]
                try:
                    body = self._read_json_body()

                    if parts == ["missions"]:
                        spec = init_mission(
                            api.config.missions_dir,
                            str(body.get("id") or ""),
                            title=str(body.get("title") or ""),
                            status=str(body.get("status") or "active"),
                            trigger=str(body.get("trigger") or "cron"),
                            cron=str(body.get("cron") or "0 20 * * 0"),
                            interval_minutes=int(body.get("interval_minutes") or 1440),
                            network=str(body.get("network") or "public_only"),
                            output_kind=str(body.get("output_kind") or "data_only"),
                            charter_md=str(body.get("charter_md") or ""),
                            sources_md=str(body.get("sources_md") or ""),
                            output_readme_md=str(body.get("output_readme_md") or ""),
                        )
                        api.events.publish("mission_updated", {"mission_id": spec["id"], "status": spec["status"]})
                        self._send_json(HTTPStatus.CREATED, {"mission": spec})
                        return

                    if len(parts) == 3 and parts[0] == "missions" and parts[2] == "run":
                        mid = validate_mission_id(parts[1])
                        force = bool(body.get("force", True))
                        sync = bool(body.get("sync", False))
                        if sync:
                            outcome = api.scheduler.run_mission_sync(
                                mid, trigger_kind="manual", force=force
                            )
                            self._send_json(
                                HTTPStatus.OK,
                                {
                                    "run": _to_jsonable(outcome.run),
                                    "status": outcome.status,
                                    "summary": outcome.summary,
                                    "error": outcome.error,
                                    "overseer_report": outcome.overseer_report,
                                    "auto_merged": outcome.auto_merged,
                                    "pending_merges": [_to_jsonable(p) for p in outcome.pending_merges],
                                    "rejected_repos": outcome.rejected_repos,
                                },
                            )
                        else:
                            started = api.scheduler.trigger_run_async(
                                mid, trigger_kind="manual", force=force
                            )
                            if not started:
                                self._send_json(HTTPStatus.CONFLICT, {"error": "mission_already_running"})
                                return
                            self._send_json(HTTPStatus.ACCEPTED, {"queued": True, "mission_id": mid})
                        return

                    if len(parts) == 3 and parts[0] == "missions" and parts[2] == "status":
                        mid = validate_mission_id(parts[1])
                        new_status = str(body.get("status") or "")
                        spec = api.scheduler.set_mission_status(mid, new_status)
                        self._send_json(HTTPStatus.OK, {"mission": spec})
                        return

                    if len(parts) == 3 and parts[0] == "merges" and parts[2] in ("approve", "discard"):
                        approve = parts[2] == "approve"
                        res = api.scheduler.resolve_merge(
                            parts[1], approve=approve, resolved_by=actor
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return

                    if parts == ["approve"]:
                        if api.approval_handler is None:
                            self._send_json(
                                HTTPStatus.OK,
                                {
                                    "decision": "deny",
                                    "reason": "no interactive approval handler attached",
                                },
                            )
                            return
                        decision = api.approval_handler(body)
                        self._send_json(HTTPStatus.OK, decision)
                        return

                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                except (MissionValidationError, ValueError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    log.exception("Unhandled POST error on %s", path)
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

            def do_DELETE(self) -> None:
                if self._require_auth() is None:
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                parts = [unquote(p) for p in path.lstrip("/").split("/") if p]
                try:
                    if len(parts) == 2 and parts[0] == "missions":
                        mid = validate_mission_id(parts[1])
                        deleted = api.scheduler.delete_mission(mid)
                        if not deleted:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "mission_not_found"})
                            return
                        self._send_json(HTTPStatus.OK, {"deleted": True, "mission_id": mid})
                        return
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                except (MissionValidationError, ValueError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    log.exception("Unhandled DELETE error on %s", path)
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        return _Handler

    def start(self) -> tuple[str, int]:
        if self._httpd is not None:
            return self.server_address
        self._httpd = ThreadingHTTPServer(
            (self.config.ipc_host, self.config.ipc_port),
            self._make_handler(),
        )
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="missions-api",
            daemon=True,
        )
        self._thread.start()
        addr = self.server_address
        log.info("Mission Control API listening on http://%s:%d", addr[0], addr[1])
        return addr

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
