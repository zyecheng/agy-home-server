# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Scheduler & two-phase delivery engine for agy-watcher.service (`python3 -m server.watchers.runner`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..agy_runner import AgyRunner
from ..config import WatcherRuntimeConfig, post_bridge_ipc, resolve_env_file
from .collectors import (
    CollectResult,
    collect_github_releases,
    collect_http_diff,
    collect_rss,
    collect_web_scout,
    investigate_synthesis_deltas,
)
from .cron import most_recent_cron_slot, next_cron_slot
from .graph import MAX_DAG_DEPTH, validate_graph
from .ledger import append_ledger_items, compute_bootstrap_cursor, read_ledger_entries
from .schema import (
    MAX_KNOWN_ENTITIES,
    MAX_PENDING_ITEMS,
    MAX_SEEN_IDS,
    MissionValidationError,
    atomic_write_json,
    is_valid_mission_id,
    list_missions,
    load_mission,
    load_mission_charter,
    load_safe_state,
    mission_path,
    parse_iso_timestamp,
    pending_path,
    report_note_path,
    report_path,
    safe_read_json,
    safe_read_text,
    state_lock_path,
    state_path,
    validate_mission_id,
)

try:
    import fcntl
except ImportError:  # Windows unit tests
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("agy-bridge.watchers.runner")

MAX_WEB_SCOUTS_PER_TICK = 3
MAX_CONCURRENT_FAST = 4
MAX_CONCURRENT_SCOUTS = 2
MAX_BACKOFF_SECONDS = 24 * 3600
WATCHER_IPC_TIMEOUT_SECONDS = 125.0
FAILURE_ALERT_THRESHOLD = 2
_SAFE_ERR_RE = re.compile(r"[^A-Za-z0-9_.:/\- ]+")


def _sanitize_error_code(exc: Exception | str) -> str:
    raw = str(exc or type(exc).__name__)
    cleaned = _SAFE_ERR_RE.sub(" ", raw).strip()
    return (cleaned or "collector_error")[:120]


def _append_seen_ids(existing: list[str], new_ids: list[str]) -> list[str]:
    return list(dict.fromkeys([*existing, *new_ids]))[-MAX_SEEN_IDS:]


def _append_entities(
    existing: list[dict[str, Any]], new_entities: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    out = [e for e in existing if isinstance(e, dict)]
    keys = {e.get("key") for e in out}
    for ent in new_entities:
        if isinstance(ent, dict) and ent.get("key") not in keys:
            out.append(ent)
            keys.add(ent.get("key"))
    return out[-MAX_KNOWN_ENTITIES:]


def _dedupe_items(
    existing: list[dict[str, Any]], new_items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    out = [it for it in existing if isinstance(it, dict)]
    seen = {
        str(it.get("id") or f"{it.get('key', '')}:{it.get('url', '')}:{it.get('title', '')}")
        for it in out
    }
    for it in new_items:
        if not isinstance(it, dict):
            continue
        k = str(it.get("id") or f"{it.get('key', '')}:{it.get('url', '')}:{it.get('title', '')}")
        if k not in seen:
            out.append(it)
            seen.add(k)
    return out[-MAX_PENDING_ITEMS:]


def _get_tz(tz_name: str):
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.now().astimezone().tzinfo


def _parse_hhmm(hhmm: str) -> int:
    h, m = hhmm.split(":", 1)
    return int(h) * 60 + int(m)


def is_in_quiet_hours(
    mission: dict[str, Any],
    *,
    now_ts: float,
    timezone_name: str,
    default_start: str,
    default_end: str,
) -> bool:
    """Return True if non-urgent delivery should be held until quiet hours end."""
    notify = mission.get("notify") or {}
    if str(notify.get("priority") or "normal") == "urgent":
        return False

    qh = notify.get("quiet_hours")
    if isinstance(qh, dict):
        if qh.get("disabled"):
            return False
        start_str = str(qh.get("start") or default_start)
        end_str = str(qh.get("end") or default_end)
    else:
        start_str = default_start
        end_str = default_end

    if not start_str or not end_str or start_str == end_str:
        return False

    dt = datetime.fromtimestamp(now_ts, tz=_get_tz(timezone_name))
    cur_min = dt.hour * 60 + dt.minute
    start_min = _parse_hhmm(start_str)
    end_min = _parse_hhmm(end_str)
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


@contextlib.contextmanager
def _file_lock(lock_file: Path, *, blocking: bool = False) -> Iterator[bool]:
    """Acquire an advisory flock; yields True if acquired, False if busy."""
    if lock_file.parent.is_symlink():
        raise MissionValidationError(f"Refusing symlink lock directory: {lock_file.parent}")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    acquired = False
    try:
        if fcntl is not None:
            flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, flags)
                acquired = True
            except BlockingIOError:
                acquired = False
        else:
            acquired = True
        yield acquired
    finally:
        if acquired and fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def reset_synthesis_cursors(
    missions_dir: Path,
    state_dir: Path,
    ledger_dir: Path,
    mission_id: str,
    *,
    source_id: str | None = None,
    lookback: int | str = "all",
) -> dict[str, int]:
    """Safely reset one or all upstream cursors for a synthesis mission under per-mission flock."""
    mid = validate_mission_id(mission_id)
    mission = load_mission(missions_dir, mid, require_runnable=False)
    if mission is None:
        raise MissionValidationError(f"Mission '{mid}' not found")
    if mission.get("kind") != "synthesis":
        raise MissionValidationError(f"Mission '{mid}' is not a synthesis mission")

    sources = [str(s).strip() for s in ((mission.get("config") or {}).get("sources") or []) if str(s).strip()]
    if source_id is not None:
        sid = validate_mission_id(source_id)
        if sid not in sources:
            raise MissionValidationError(f"Source '{sid}' is not subscribed by '{mid}'")
        targets = [sid]
    else:
        targets = sources

    lpath = state_lock_path(state_dir, mid)
    with _file_lock(lpath, blocking=True) as acquired:
        if not acquired:
            raise MissionValidationError(f"Could not acquire lock for '{mid}'")
        state = load_safe_state(state_dir, mission)
        cursors = dict(state.get("cursors") or {})
        for src in targets:
            cursors[src] = compute_bootstrap_cursor(ledger_dir, src, lookback=lookback)
        state["cursors"] = cursors
        state["next_run_at"] = 0.0
        state["consecutive_failures"] = 0
        state["last_error"] = ""
        atomic_write_json(state_path(state_dir, mid), state_dir, state)
        return dict(cursors)


class WatcherRunner:
    def __init__(
        self,
        config: WatcherRuntimeConfig,
        *,
        allow_loopback_for_tests: bool = False,
        agy_runner: AgyRunner | None = None,
        max_concurrent_fast: int | None = None,
        max_concurrent_scouts: int | None = None,
    ) -> None:
        self.config = config
        self.allow_loopback_for_tests = allow_loopback_for_tests
        self.max_concurrent_fast = max(
            1,
            int(
                config.max_concurrent_fast
                if max_concurrent_fast is None
                else max_concurrent_fast
            ),
        )
        self.max_concurrent_scouts = max(
            1,
            int(
                config.max_concurrent_scouts
                if max_concurrent_scouts is None
                else max_concurrent_scouts
            ),
        )
        self._scout_budget_lock = threading.Lock()
        self.agy_runner = agy_runner or AgyRunner.from_cli_settings(
            agy_bin=config.agy_bin,
            agy_model=config.agy_model,
            alpha_workspace=config.scout_sandbox_dir,
            agy_timeout_seconds=150,
        )

    def _today_str(self, now_ts: float) -> str:
        return datetime.fromtimestamp(now_ts, tz=_get_tz(self.config.timezone_name)).strftime(
            "%Y-%m-%d"
        )

    def _consume_daily_web_scout_quota(self, now_ts: float) -> bool:
        """Atomically check & increment daily web_scout run counter in _runner_meta.json."""
        meta_file = self.config.state_dir / "_runner_meta.json"
        lock_file = self.config.state_dir / "_runner_meta.lock"
        today = self._today_str(now_ts)
        with _file_lock(lock_file, blocking=True) as ok:
            if not ok:
                return False
            try:
                meta = safe_read_json(meta_file, self.config.state_dir) or {}
            except MissionValidationError:
                meta = {}
            if meta.get("date") != today:
                meta = {"date": today, "web_scout_runs": 0}
            used = int(meta.get("web_scout_runs") or 0)
            if used >= self.config.max_daily_web_scouts:
                return False
            meta["web_scout_runs"] = used + 1
            atomic_write_json(meta_file, self.config.state_dir, meta)
            return True

    def drain_triggers(self) -> list[str]:
        """Unlink trigger files at intake while skipping in-flight atomic temp files."""
        tdir = self.config.triggers_dir
        if not tdir.exists() or tdir.is_symlink():
            return []
        triggered: list[str] = []
        seen: set[str] = set()
        for entry in sorted(tdir.iterdir()):
            name = entry.name
            if name.startswith(".") and name.endswith(".tmp"):
                continue
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                continue
            if not name.endswith(".req"):
                continue
            mid = name[:-4]
            if is_valid_mission_id(mid) and mid not in seen:
                seen.add(mid)
                triggered.append(mid)
        return triggered

    def _load_pending(self, mission_id: str) -> dict[str, Any]:
        pfile = pending_path(self.config.state_dir, mission_id)
        try:
            raw = safe_read_json(pfile, self.config.state_dir)
        except MissionValidationError:
            return {"items": [], "new_seen_ids": [], "new_entities": []}
        if not raw:
            return {"items": [], "new_seen_ids": [], "new_entities": []}
        return {
            "items": list(raw.get("items") or [])[:MAX_PENDING_ITEMS],
            "new_seen_ids": list(raw.get("new_seen_ids") or []),
            "new_entities": list(raw.get("new_entities") or []),
        }

    def _save_pending(self, mission_id: str, pending: dict[str, Any]) -> None:
        pfile = pending_path(self.config.state_dir, mission_id)
        if not pending.get("items"):
            try:
                pfile.unlink(missing_ok=True)
            except OSError:
                pass
            return
        trimmed = {
            "items": list(pending.get("items") or [])[-MAX_PENDING_ITEMS:],
            "new_seen_ids": list(pending.get("new_seen_ids") or [])[-MAX_SEEN_IDS:],
            "new_entities": list(pending.get("new_entities") or [])[-MAX_KNOWN_ENTITIES:],
        }
        atomic_write_json(pfile, self.config.state_dir, trimmed)

    def _post_watcher(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return post_bridge_ipc(
            self.config.ipc_host,
            self.config.ipc_port,
            self.config.watcher_token_path,
            "/watcher",
            payload,
            timeout=WATCHER_IPC_TIMEOUT_SECONDS,
        )

    def _maybe_notify_failure(
        self,
        mission_id: str,
        state: dict[str, Any],
        *,
        backoff_seconds: float,
    ) -> None:
        failures = int(state.get("consecutive_failures") or 0)
        if failures < FAILURE_ALERT_THRESHOLD or state.get("failure_alerted"):
            return
        code, body = self._post_watcher(
            {
                "mission_id": mission_id,
                "event_type": "failure_alert",
                "consecutive_failures": failures,
                "error_code": str(state.get("last_error") or "collector_error")[:120],
                "backoff_minutes": max(1, int(round(backoff_seconds / 60.0))),
            }
        )
        if code == 200 and body.get("status") == "delivered":
            state["failure_alerted"] = True

    def _maybe_notify_recovery(self, mission_id: str, state: dict[str, Any]) -> None:
        if not state.get("failure_alerted"):
            return
        code, body = self._post_watcher(
            {
                "mission_id": mission_id,
                "event_type": "failure_recovered",
            }
        )
        if code == 200 and body.get("status") == "delivered":
            state["failure_alerted"] = False

    def _commit_delivered(
        self,
        mission_id: str,
        state: dict[str, Any],
        pending: dict[str, Any],
        *,
        status: str,
        now_ts: float,
    ) -> None:
        state["seen_ids"] = _append_seen_ids(
            list(state.get("seen_ids") or []),
            list(pending.get("new_seen_ids") or []),
        )
        tagged_entities: list[dict[str, Any]] = []
        for ent in list(pending.get("new_entities") or []):
            if isinstance(ent, dict):
                rec = dict(ent)
                if status in ("delivered", "suppressed"):
                    rec["outcome"] = status
                tagged_entities.append(rec)
        state["known_entities"] = _append_entities(
            list(state.get("known_entities") or []),
            tagged_entities,
        )
        state["pending_count"] = 0
        state["next_flush_at"] = 0.0
        state["consecutive_failures"] = 0
        state["last_error"] = ""
        if status == "delivered":
            state["last_notified_at"] = now_ts
        self._maybe_notify_recovery(mission_id, state)
        # Persist state.json BEFORE unlinking pending.json so a crash never loses committed IDs
        atomic_write_json(state_path(self.config.state_dir, mission_id), self.config.state_dir, state)
        self._save_pending(mission_id, {"items": [], "new_seen_ids": [], "new_entities": []})

    def _attempt_flush(
        self,
        mission: dict[str, Any],
        state: dict[str, Any],
        *,
        now_ts: float,
        force: bool = False,
    ) -> str:
        """Attempt two-phase delivery of pending items. Returns outcome string."""
        mid = str(mission["id"])
        pending = self._load_pending(mid)
        items = pending.get("items") or []
        if not items:
            state["pending_count"] = 0
            state["next_flush_at"] = 0.0
            return "empty"

        if not force and is_in_quiet_hours(
            mission,
            now_ts=now_ts,
            timezone_name=self.config.timezone_name,
            default_start=self.config.quiet_start,
            default_end=self.config.quiet_end,
        ):
            state["pending_count"] = len(items)
            state["next_flush_at"] = 0.0  # Ready immediately when quiet hours end
            return "quiet_held"

        code, body = self._post_watcher(
            {
                "mission_id": mid,
                "event_type": "delta",
                "items": items,
            }
        )
        delivery_status = str(body.get("status") or "")
        if code == 200 and delivery_status in ("delivered", "suppressed"):
            self._commit_delivered(mid, state, pending, status=delivery_status, now_ts=now_ts)
            return delivery_status

        # Delivery failed: keep pending.json intact, do NOT advance seen_ids, and apply backoff
        failures = int(state.get("consecutive_failures") or 0) + 1
        state["pending_count"] = len(items)
        state["consecutive_failures"] = failures
        state["last_error"] = _sanitize_error_code(
            body.get("detail") or body.get("error") or f"ipc_http_{code}"
        )
        state["next_flush_at"] = self._compute_next_run(mission, now_ts=now_ts, failures=failures)
        return "delivery_failed"

    def _compute_next_run(
        self, mission: dict[str, Any], *, now_ts: float, failures: int
    ) -> float:
        sched = mission.get("schedule") or {}
        trig = str(sched.get("trigger") or "interval")
        if failures <= 0:
            if trig == "cron" and sched.get("cron"):
                nxt = next_cron_slot(
                    str(sched["cron"]),
                    after_ts=now_ts,
                    timezone_name=self.config.timezone_name,
                )
                if nxt is not None:
                    return nxt
            if trig == "on_upstream_delta":
                cd_sec = max(15, int(sched.get("min_cooldown_minutes") or 30)) * 60
                return now_ts + cd_sec
            base_sec = max(60, int(sched.get("interval_minutes") or 60) * 60)
            return now_ts + base_sec

        if trig == "on_upstream_delta":
            base_sec = max(60, int(sched.get("min_cooldown_minutes") or 30) * 60)
        else:
            base_sec = max(60, int(sched.get("interval_minutes") or 60) * 60)
        backoff = min(base_sec * (2 ** min(failures, 6)), MAX_BACKOFF_SECONDS)
        return now_ts + backoff

    def _collect_synthesis_deltas(
        self, mission: dict[str, Any], state: dict[str, Any]
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int], dict[str, int], int]:
        """Read unread upstream ledger entries per source with balanced round-robin capping."""
        cfg = mission.get("config") or {}
        sources = [str(s).strip() for s in (cfg.get("sources") or []) if str(s).strip()]
        max_per_src = max(1, min(50, int(cfg.get("max_items_per_source") or 25)))
        max_total = max(1, min(100, int(cfg.get("max_total_items") or 60)))
        lookback = cfg.get("bootstrap_lookback", 10)

        existing_cursors = dict(state.get("cursors") or {})
        initialized_cursors: dict[str, int] = {}
        per_source_raw: dict[str, list[dict[str, Any]]] = {}
        base_cursors: dict[str, int] = {}

        for src in sources:
            if src in existing_cursors:
                cur_seq = int(existing_cursors[src])
            else:
                cur_seq = compute_bootstrap_cursor(
                    self.config.resolved_ledger_dir, src, lookback=lookback
                )
                initialized_cursors[src] = cur_seq
            base_cursors[src] = cur_seq
            try:
                per_source_raw[src] = read_ledger_entries(
                    self.config.resolved_ledger_dir,
                    src,
                    after_seq=cur_seq,
                    limit=max_per_src,
                )
            except MissionValidationError as exc:
                log.warning("Could not read ledger for upstream source %s: %s", src, exc)
                per_source_raw[src] = []

        # Balanced round-robin selection across sources so one chatty source never starves others
        selected: dict[str, list[dict[str, Any]]] = {src: [] for src in sources}
        total = 0
        idx = 0
        while total < max_total:
            progressed = False
            for src in sources:
                bucket = per_source_raw.get(src) or []
                if idx < len(bucket) and total < max_total:
                    selected[src].append(bucket[idx])
                    total += 1
                    progressed = True
            if not progressed:
                break
            idx += 1

        non_empty = {src: ents for src, ents in selected.items() if ents}
        proposed_cursors = dict(base_cursors)
        for src, ents in non_empty.items():
            proposed_cursors[src] = max(base_cursors[src], int(ents[-1]["seq"]))

        return non_empty, proposed_cursors, initialized_cursors, total

    def _collect_upstream_health(self, mission: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Collect Dagster-style freshness & failure metadata for subscribed upstream sources."""
        cfg = mission.get("config") or {}
        sources = [str(s).strip() for s in (cfg.get("sources") or []) if str(s).strip()]
        health: dict[str, dict[str, Any]] = {}
        for src in sources:
            try:
                um = load_mission(self.config.missions_dir, src, require_runnable=False)
            except MissionValidationError as exc:
                health[src] = {
                    "status": "invalid",
                    "consecutive_failures": 0,
                    "last_run_at": 0.0,
                    "last_error": _sanitize_error_code(exc),
                    "degraded": True,
                }
                continue
            if um is None:
                health[src] = {
                    "status": "missing",
                    "consecutive_failures": 0,
                    "last_run_at": 0.0,
                    "last_error": "mission_not_found",
                    "degraded": True,
                }
                continue
            ust = load_safe_state(self.config.state_dir, um)
            failures = int(ust.get("consecutive_failures") or 0)
            status = str(um.get("status") or "unknown")
            health[src] = {
                "status": status,
                "consecutive_failures": failures,
                "last_run_at": float(ust.get("last_run_at") or 0.0),
                "last_error": str(ust.get("last_error") or "")[:120],
                "degraded": (status != "active") or (failures >= FAILURE_ALERT_THRESHOLD),
            }
        return health

    def _run_synthesis_mission_locked(
        self,
        mission: dict[str, Any],
        state: dict[str, Any],
        *,
        sfile: Path,
        now: float,
        force: bool,
    ) -> dict[str, Any]:
        """Evaluate trigger readiness, gather unread ledger deltas, and POST synthesis_delta."""
        mid = str(mission["id"])
        sched = mission.get("schedule") or {}
        trig = str(sched.get("trigger") or "interval")
        notify_mode = str((mission.get("notify") or {}).get("mode") or "telegram")

        selected_by_source, proposed_cursors, initialized_cursors, total_selected = (
            self._collect_synthesis_deltas(mission, state)
        )
        if initialized_cursors:
            state["cursors"] = {**dict(state.get("cursors") or {}), **initialized_cursors}

        next_run_at = float(state.get("next_run_at") or 0.0)
        last_run_at = float(state.get("last_run_at") or 0.0)
        created_ts = parse_iso_timestamp(mission.get("created_at")) or 0.0

        if force:
            is_due = True
        elif trig == "cron":
            last_slot = most_recent_cron_slot(
                str(sched.get("cron") or ""),
                now_ts=now,
                timezone_name=self.config.timezone_name,
            )
            anchor = last_run_at if last_run_at > 0.0 else created_ts
            backoff_ok = (int(state.get("consecutive_failures") or 0) == 0) or (now >= next_run_at)
            is_due = bool(last_slot is not None and last_slot > anchor and backoff_ok)
        elif trig == "on_upstream_delta":
            cd_sec = max(15, int(sched.get("min_cooldown_minutes") or 30)) * 60
            cooldown_ok = (last_run_at == 0.0) or ((now - last_run_at) >= cd_sec)
            backoff_ok = (int(state.get("consecutive_failures") or 0) == 0) or (now >= next_run_at)
            is_due = bool(total_selected > 0 and cooldown_ok and backoff_ok)
        else:
            is_due = now >= next_run_at

        if not is_due:
            if initialized_cursors:
                atomic_write_json(sfile, self.config.state_dir, state)
            return {"mission_id": mid, "outcome": "not_due"}

        if total_selected == 0:
            state["last_run_at"] = now
            state["next_run_at"] = self._compute_next_run(mission, now_ts=now, failures=0)
            state["consecutive_failures"] = 0
            state["last_error"] = ""
            atomic_write_json(sfile, self.config.state_dir, state)
            return {"mission_id": mid, "outcome": "no_change"}

        min_new_events = max(1, min(50, int((mission.get("config") or {}).get("min_new_events") or 1)))
        if not force and total_selected < min_new_events:
            if initialized_cursors:
                atomic_write_json(sfile, self.config.state_dir, state)
            return {"mission_id": mid, "outcome": "below_min_events", "items": total_selected}

        if (
            not force
            and notify_mode != "ledger_only"
            and is_in_quiet_hours(
                mission,
                now_ts=now,
                timezone_name=self.config.timezone_name,
                default_start=self.config.quiet_start,
                default_end=self.config.quiet_end,
            )
        ):
            if initialized_cursors:
                atomic_write_json(sfile, self.config.state_dir, state)
            return {"mission_id": mid, "outcome": "quiet_held", "items": total_selected}

        upstream_health = self._collect_upstream_health(mission)

        # Optional v2.2 quarantined web investigation + Closed-World URL Fetch Gate inside agy-watcher.service
        research_context: dict[str, Any] | None = None
        web_access = str((mission.get("config") or {}).get("web_access") or "none").strip().lower()
        if web_access in ("search_only", "search_and_fetch"):
            prior_report = ""
            prior_note = ""
            rep_dir = self.config.resolved_reports_dir
            if rep_dir.exists() and not rep_dir.is_symlink():
                try:
                    prior_report = safe_read_text(report_path(rep_dir, mid), rep_dir) or ""
                except MissionValidationError:
                    prior_report = ""
                try:
                    prior_note = safe_read_text(report_note_path(rep_dir, mid), rep_dir) or ""
                except MissionValidationError:
                    prior_note = ""
            try:
                try:
                    inv_charter = load_mission_charter(self.config.missions_dir, mid)
                except MissionValidationError:
                    inv_charter = None
                research_context = investigate_synthesis_deltas(
                    mission,
                    source_deltas=selected_by_source,
                    prior_report=prior_report,
                    prior_note=prior_note,
                    agy_runner=self.agy_runner,
                    scout_sandbox_dir=self.config.scout_sandbox_dir,
                    brain_dir=self.config.agy_brain_dir,
                    allow_loopback_for_tests=self.allow_loopback_for_tests,
                    charter=inv_charter,
                )
            except Exception as exc:
                log.warning("Quarantined research investigator failed for %s: %s", mid, exc)
                research_context = {
                    "search_findings": "",
                    "fetched_docs": [],
                    "verified_urls": [],
                    "blocked_fetches": 0,
                    "investigator_error": _sanitize_error_code(exc),
                }

        watcher_payload: dict[str, Any] = {
            "mission_id": mid,
            "event_type": "synthesis_delta",
            "source_deltas": selected_by_source,
            "upstream_health": upstream_health,
        }
        if research_context is not None:
            watcher_payload["research_context"] = research_context
        code, body = self._post_watcher(watcher_payload)
        delivery_status = str(body.get("status") or "")
        if code == 200 and delivery_status in ("delivered", "suppressed"):
            state["cursors"] = {**dict(state.get("cursors") or {}), **proposed_cursors}
            state["last_run_at"] = now
            state["next_run_at"] = self._compute_next_run(mission, now_ts=now, failures=0)
            state["consecutive_failures"] = 0
            state["last_error"] = ""
            if delivery_status == "delivered":
                state["last_notified_at"] = now
                ledger_entry = body.get("ledger_entry")
                if isinstance(ledger_entry, dict):
                    _app, new_next_seq = append_ledger_items(
                        self.config.resolved_ledger_dir,
                        mid,
                        [ledger_entry],
                        next_seq=int(state.get("ledger_next_seq") or 1),
                        trust_level="untrusted_external",
                        event_kind="synthesis_summary",
                    )
                    state["ledger_next_seq"] = new_next_seq
            self._maybe_notify_recovery(mid, state)
            atomic_write_json(sfile, self.config.state_dir, state)
            return {
                "mission_id": mid,
                "outcome": delivery_status,
                "items": total_selected,
                "report_updated": bool(body.get("report_updated")),
            }

        # Failure: keep cursors unchanged so unread ledger entries retry cleanly after backoff
        failures = int(state.get("consecutive_failures") or 0) + 1
        state["consecutive_failures"] = failures
        state["last_error"] = _sanitize_error_code(
            body.get("detail") or body.get("error") or f"synthesis_http_{code}"
        )
        next_ts = self._compute_next_run(mission, now_ts=now, failures=failures)
        state["next_run_at"] = next_ts
        self._maybe_notify_failure(mid, state, backoff_seconds=max(60.0, next_ts - now))
        atomic_write_json(sfile, self.config.state_dir, state)
        return {
            "mission_id": mid,
            "outcome": "delivery_failed",
            "detail": state["last_error"],
        }

    def _run_collector(self, mission: dict[str, Any], state: dict[str, Any]) -> CollectResult:
        kind = str(mission["kind"])
        if kind == "rss":
            return collect_rss(
                mission, state, allow_loopback_for_tests=self.allow_loopback_for_tests
            )
        if kind == "github_releases":
            gh_kwargs: dict[str, Any] = {
                "allow_loopback_for_tests": self.allow_loopback_for_tests,
            }
            if self.allow_loopback_for_tests:
                test_gh_base = os.environ.get("WATCHER_GITHUB_API_BASE_URL_FOR_TESTS", "").strip()
                if test_gh_base:
                    gh_kwargs["api_base_url"] = test_gh_base
            return collect_github_releases(mission, state, **gh_kwargs)
        if kind == "http_diff":
            return collect_http_diff(
                mission, state, allow_loopback_for_tests=self.allow_loopback_for_tests
            )
        if kind == "web_scout":
            try:
                scout_charter = load_mission_charter(self.config.missions_dir, str(mission["id"]))
            except MissionValidationError:
                scout_charter = None
            return collect_web_scout(
                mission,
                state,
                agy_runner=self.agy_runner,
                scout_sandbox_dir=self.config.scout_sandbox_dir,
                brain_dir=self.config.agy_brain_dir,
                charter=scout_charter,
            )
        raise MissionValidationError(f"Unsupported mission kind: {kind}")

    def run_single_mission(
        self,
        mission_id: str,
        *,
        now_ts: float | None = None,
        force: bool = False,
        scout_budget_remaining: list[int] | None = None,
    ) -> dict[str, Any]:
        """Process flush, lifecycle checks, and collection for one mission under per-mission flock."""
        now = time.time() if now_ts is None else now_ts
        mid = validate_mission_id(mission_id)
        if not mission_path(self.config.missions_dir, mid).exists():
            return {"mission_id": mid, "outcome": "inactive"}

        lpath = state_lock_path(self.config.state_dir, mid)
        with _file_lock(lpath, blocking=False) as acquired:
            if not acquired:
                return {"mission_id": mid, "outcome": "locked"}

            # Load mission strictly INSIDE flock so concurrent /watch delete cannot race or resurrect state
            try:
                mission = load_mission(self.config.missions_dir, mid, require_runnable=True)
            except MissionValidationError as exc:
                log.warning("Skipping invalid mission %s: %s", mid, exc)
                return {"mission_id": mid, "outcome": "invalid", "detail": str(exc)}
            if mission is None or mission["status"] != "active":
                return {"mission_id": mid, "outcome": "inactive"}

            state = load_safe_state(self.config.state_dir, mission)
            sfile = state_path(self.config.state_dir, mid)

            # 1. Expiry check (honoring backoff after previous expiry_failed)
            exp_ts = parse_iso_timestamp((mission.get("lifecycle") or {}).get("expires_at"))
            if exp_ts is not None and now >= exp_ts:
                if (
                    not force
                    and int(state.get("consecutive_failures") or 0) > 0
                    and now < float(state.get("next_run_at") or 0.0)
                ):
                    return {"mission_id": mid, "outcome": "expiry_backoff"}
                code, body = self._post_watcher({"mission_id": mid, "event_type": "expired"})
                if code == 200 and body.get("status") in ("delivered", "archived"):
                    state["last_run_at"] = now
                    atomic_write_json(sfile, self.config.state_dir, state)
                    return {"mission_id": mid, "outcome": "expired"}
                state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
                state["last_error"] = _sanitize_error_code(
                    body.get("detail") or body.get("error") or f"expiry_http_{code}"
                )
                state["next_run_at"] = self._compute_next_run(
                    mission, now_ts=now, failures=state["consecutive_failures"]
                )
                atomic_write_json(sfile, self.config.state_dir, state)
                return {"mission_id": mid, "outcome": "expiry_failed"}

            # 1b. Downstream synthesis nodes read directly from upstream ledgers with two-phase cursors
            if mission["kind"] == "synthesis":
                return self._run_synthesis_mission_locked(
                    mission, state, sfile=sfile, now=now, force=force
                )

            # 2. Independent pending delivery flush (decoupled from next_run_at, honors next_flush_at backoff!)
            flush_outcome = "empty"
            has_pending = (
                int(state.get("pending_count") or 0) > 0
                or pending_path(self.config.state_dir, mid).exists()
            )
            if has_pending:
                next_flush_at = float(state.get("next_flush_at") or 0.0)
                if not force and next_flush_at > 0.0 and now < next_flush_at:
                    return {"mission_id": mid, "outcome": "flush_backoff"}
                flush_outcome = self._attempt_flush(mission, state, now_ts=now, force=force)
                if flush_outcome == "delivery_failed":
                    state["next_run_at"] = float(state["next_flush_at"])
                    atomic_write_json(sfile, self.config.state_dir, state)
                    return {"mission_id": mid, "outcome": "delivery_failed"}

            # 3. Collection due check
            next_run_at = float(state.get("next_run_at") or 0.0)
            is_due = force or now >= next_run_at
            if not is_due:
                if flush_outcome not in ("empty", "delivered", "suppressed"):
                    atomic_write_json(sfile, self.config.state_dir, state)
                return {
                    "mission_id": mid,
                    "outcome": f"flushed:{flush_outcome}" if flush_outcome != "empty" else "not_due",
                }

            if mission["kind"] == "web_scout":
                with self._scout_budget_lock:
                    if scout_budget_remaining is not None and scout_budget_remaining[0] <= 0:
                        return {"mission_id": mid, "outcome": "tick_budget_deferred"}
                    if not self._consume_daily_web_scout_quota(now):
                        state["last_error"] = "daily_web_scout_quota_reached"
                        state["next_run_at"] = now + 3600
                        atomic_write_json(sfile, self.config.state_dir, state)
                        return {"mission_id": mid, "outcome": "daily_quota_exceeded"}
                    if scout_budget_remaining is not None:
                        scout_budget_remaining[0] -= 1

            # Merge pending seen_ids/known_entities into collector view so quiet-hours ticks never duplicate items
            existing_pending = self._load_pending(mid)
            collector_state = dict(state)
            if existing_pending["new_seen_ids"]:
                collector_state["seen_ids"] = _append_seen_ids(
                    list(state.get("seen_ids") or []), existing_pending["new_seen_ids"]
                )
            if existing_pending["new_entities"]:
                collector_state["known_entities"] = _append_entities(
                    list(state.get("known_entities") or []), existing_pending["new_entities"]
                )

            try:
                collected = self._run_collector(mission, collector_state)
            except Exception as exc:
                log.warning("Collector failed for %s: %s", mid, exc)
                failures = int(state.get("consecutive_failures") or 0) + 1
                state["last_run_at"] = now
                state["consecutive_failures"] = failures
                state["last_error"] = _sanitize_error_code(exc)
                next_ts = self._compute_next_run(mission, now_ts=now, failures=failures)
                state["next_run_at"] = next_ts
                self._maybe_notify_failure(mid, state, backoff_seconds=max(60.0, next_ts - now))
                atomic_write_json(sfile, self.config.state_dir, state)
                return {"mission_id": mid, "outcome": "collector_failed", "detail": state["last_error"]}

            state["last_run_at"] = now
            state["next_run_at"] = self._compute_next_run(mission, now_ts=now, failures=0)
            if collected.http_etag:
                state["http_etag"] = collected.http_etag
            if collected.http_last_modified:
                state["http_last_modified"] = collected.http_last_modified
            if collected.last_hash:
                state["last_hash"] = collected.last_hash

            notify_mode = str((mission.get("notify") or {}).get("mode") or "telegram")

            if collected.items:
                # Always append deduplicated items to the mission's append-only ledger first
                _appended, new_next_seq = append_ledger_items(
                    self.config.resolved_ledger_dir,
                    mid,
                    collected.items,
                    next_seq=int(state.get("ledger_next_seq") or 1),
                )
                state["ledger_next_seq"] = new_next_seq

                # Silent producer mode: commit directly to state/ledger with 0 LLM & 0 Telegram calls
                if notify_mode == "ledger_only":
                    state["seen_ids"] = _append_seen_ids(
                        list(state.get("seen_ids") or []), collected.new_seen_ids
                    )
                    state["known_entities"] = _append_entities(
                        list(state.get("known_entities") or []), collected.new_entities
                    )
                    state["pending_count"] = 0
                    state["next_flush_at"] = 0.0
                    state["consecutive_failures"] = 0
                    state["last_error"] = ""
                    self._maybe_notify_recovery(mid, state)
                    atomic_write_json(sfile, self.config.state_dir, state)
                    return {
                        "mission_id": mid,
                        "outcome": "ledger_appended",
                        "items": len(collected.items),
                        "ledger_seq": new_next_seq - 1,
                    }

                # Two-phase durability: persist deduplicated pending items BEFORE calling POST /watcher
                merged_items = _dedupe_items(existing_pending["items"], collected.items)
                merged_seen = _append_seen_ids(
                    existing_pending["new_seen_ids"], collected.new_seen_ids
                )
                merged_ents = _append_entities(
                    existing_pending["new_entities"], collected.new_entities
                )
                self._save_pending(
                    mid,
                    {
                        "items": merged_items,
                        "new_seen_ids": merged_seen,
                        "new_entities": merged_ents,
                    },
                )
                state["pending_count"] = len(merged_items)
                atomic_write_json(sfile, self.config.state_dir, state)

                outcome = self._attempt_flush(mission, state, now_ts=now, force=force)
                if outcome == "delivery_failed":
                    state["next_run_at"] = float(state["next_flush_at"])
                if outcome not in ("delivered", "suppressed"):
                    atomic_write_json(sfile, self.config.state_dir, state)
                return {"mission_id": mid, "outcome": outcome, "items": len(collected.items)}

            # No matching items to notify: commit any filtered-out seen_ids cleanly
            if collected.new_seen_ids:
                state["seen_ids"] = _append_seen_ids(
                    list(state.get("seen_ids") or []), collected.new_seen_ids
                )
            state["consecutive_failures"] = 0
            state["last_error"] = ""
            self._maybe_notify_recovery(mid, state)

            # 4. 30-day check-in (when silent for checkin_after_days and outside quiet hours; skipped for ledger_only)
            checkin_days = int((mission.get("lifecycle") or {}).get("checkin_after_days") or 0)
            last_checkin = float(state.get("last_checkin_at") or now)
            if (
                notify_mode != "ledger_only"
                and checkin_days > 0
                and (now - last_checkin) >= checkin_days * 86400
                and not is_in_quiet_hours(
                    mission,
                    now_ts=now,
                    timezone_name=self.config.timezone_name,
                    default_start=self.config.quiet_start,
                    default_end=self.config.quiet_end,
                )
            ):
                code, body = self._post_watcher({"mission_id": mid, "event_type": "checkin"})
                if code == 200 and body.get("status") == "delivered":
                    state["last_checkin_at"] = now
                    atomic_write_json(sfile, self.config.state_dir, state)
                    return {"mission_id": mid, "outcome": "checkin_sent"}

            atomic_write_json(sfile, self.config.state_dir, state)
            return {"mission_id": mid, "outcome": "no_change"}

    def run_tick(
        self,
        *,
        now_ts: float | None = None,
        only_mission_id: str | None = None,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        """Execute one scheduler tick across triggered and due active missions."""
        now = time.time() if now_ts is None else now_ts
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        scout_budget = [MAX_WEB_SCOUTS_PER_TICK]

        if only_mission_id:
            return [
                self.run_single_mission(
                    only_mission_id,
                    now_ts=now,
                    force=force,
                    scout_budget_remaining=scout_budget,
                )
            ]

        triggered_ids = self.drain_triggers()
        triggered_set = set(triggered_ids)

        all_missions = list_missions(self.config.missions_dir)
        active_missions = [m for m in all_missions if m["status"] == "active"]
        active_by_id = {str(m["id"]): m for m in active_missions}

        def _sort_key(m: dict[str, Any]) -> tuple[int, int, float]:
            st = load_safe_state(self.config.state_dir, m)
            prio = 0 if (m.get("notify") or {}).get("priority") == "urgent" else 1
            tier = 1 if m.get("kind") == "web_scout" else 0
            return (prio, tier, float(st.get("next_run_at") or 0.0))

        # Split into Wave 0 (producers) and topological Waves 1..MAX_DAG_DEPTH (synthesis)
        producer_items: list[tuple[str, bool, bool]] = []
        seen_ids: set[str] = set()

        for mid in triggered_ids:
            m = active_by_id.get(mid)
            if m is None:
                # Still run single mission for non-active/invalid triggers so errors surface cleanly
                seen_ids.add(mid)
                producer_items.append((mid, True, False))
                continue
            if m.get("kind") != "synthesis":
                seen_ids.add(mid)
                producer_items.append((mid, True, m.get("kind") == "web_scout"))

        for m in sorted(active_missions, key=_sort_key):
            mid = str(m["id"])
            if mid in seen_ids or m.get("kind") == "synthesis":
                continue
            seen_ids.add(mid)
            producer_items.append((mid, force, m.get("kind") == "web_scout"))

        results: list[dict[str, Any]] = []

        def _run_wave(wave_items: list[tuple[str, bool, bool]]) -> list[dict[str, Any]]:
            if not wave_items:
                return []
            if len(wave_items) == 1:
                w_mid, w_force, _w_scout = wave_items[0]
                return [
                    self.run_single_mission(
                        w_mid,
                        now_ts=now,
                        force=w_force,
                        scout_budget_remaining=scout_budget,
                    )
                ]
            has_fast = any(not is_s for _m, _f, is_s in wave_items)
            has_scout = any(is_s for _m, _f, is_s in wave_items)
            futures: list[tuple[str, Future[dict[str, Any]]]] = []
            wave_out: list[dict[str, Any]] = []
            with contextlib.ExitStack() as stack:
                fast_pool = (
                    stack.enter_context(
                        ThreadPoolExecutor(
                            max_workers=self.max_concurrent_fast,
                            thread_name_prefix="watcher-fast",
                        )
                    )
                    if has_fast
                    else None
                )
                scout_pool = (
                    stack.enter_context(
                        ThreadPoolExecutor(
                            max_workers=self.max_concurrent_scouts,
                            thread_name_prefix="watcher-scout",
                        )
                    )
                    if has_scout
                    else None
                )
                for w_mid, w_force, is_s in wave_items:
                    pool = scout_pool if is_s else fast_pool
                    assert pool is not None
                    fut = pool.submit(
                        self.run_single_mission,
                        w_mid,
                        now_ts=now,
                        force=w_force,
                        scout_budget_remaining=scout_budget,
                    )
                    futures.append((w_mid, fut))
                for w_mid, fut in futures:
                    try:
                        wave_out.append(fut.result())
                    except Exception as exc:
                        log.exception("Unhandled watcher worker error for %s", w_mid)
                        wave_out.append(
                            {
                                "mission_id": w_mid,
                                "outcome": "runner_error",
                                "detail": _sanitize_error_code(exc),
                            }
                        )
            return wave_out

        # Wave 0: all producer collectors
        results.extend(_run_wave(producer_items))

        # Waves 1..MAX_DAG_DEPTH: downstream synthesis missions in strict topological order
        active_synths = [m for m in active_missions if m.get("kind") == "synthesis"]
        if active_synths:
            try:
                graph = validate_graph(all_missions)
                depths = graph["depths"]
            except MissionValidationError as exc:
                log.warning("Skipping synthesis waves due to invalid DAG graph: %s", exc)
                for sm in active_synths:
                    results.append(
                        {
                            "mission_id": str(sm["id"]),
                            "outcome": "invalid_graph",
                            "detail": _sanitize_error_code(exc),
                        }
                    )
                return results

            for depth in range(1, MAX_DAG_DEPTH + 1):
                wave_synths = [
                    (str(sm["id"]), force or (str(sm["id"]) in triggered_set), False)
                    for sm in sorted(active_synths, key=_sort_key)
                    if depths.get(str(sm["id"]), 0) == depth
                ]
                if wave_synths:
                    results.extend(_run_wave(wave_synths))

        return results


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="Run proactive watcher missions.")
    parser.add_argument("--mission", default="", help="Run a single mission ID.")
    parser.add_argument("--force", action="store_true", help="Force run ignoring next_run_at & quiet hours.")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent.parent
    env_file = resolve_env_file(repo_root)
    config = WatcherRuntimeConfig.from_env(env_file, repo_root=repo_root)
    allow_loopback = os.environ.get("WATCHER_ALLOW_LOOPBACK_FOR_TESTS") == "1"
    runner = WatcherRunner(config, allow_loopback_for_tests=allow_loopback)
    results = runner.run_tick(
        only_mission_id=args.mission.strip() or None,
        force=bool(args.force),
    )
    print(json.dumps({"results": results}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
