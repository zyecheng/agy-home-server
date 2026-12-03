# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Mission scheduler, concurrency coordinator, EventBus, and unified merge resolution."""

from __future__ import annotations

import logging
import queue
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..utils.agy_runner import AgyRunner
from ..utils.cron import most_recent_cron_slot, next_cron_slot
from .config import ServerConfig, atomic_write_json
from .db import MissionStore, PendingMerge, ScheduleState
from .git_ops import apply_staged_ops_and_commit, get_head_sha
from .missions import (
    MissionValidationError,
    delete_mission_dir,
    list_missions,
    load_mission,
    mission_config_path,
    mission_repo_dir,
    validate_mission_spec,
)
from .sandbox import RunOutcome, execute_mission_run

log = logging.getLogger("agy-missions.scheduler")


class EventBus:
    """Thread-safe in-process pub/sub bus powering SSE `/events` and UI adapters."""

    def __init__(self, *, max_queue_size: int = 200) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._max_queue_size = max_queue_size

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {
            "type": event_type,
            "ts": time.time(),
            "data": payload,
        }
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except Exception:
                    pass


def _local_date_str(now_ts: float, timezone_name: str) -> str:
    try:
        tz = ZoneInfo(timezone_name)
        return datetime.fromtimestamp(now_ts, tz=tz).strftime("%Y-%m-%d")
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.fromtimestamp(now_ts).astimezone().strftime("%Y-%m-%d")


class MissionScheduler:
    """Schedules due missions, enforces concurrency/cooldowns, and resolves staged merges."""

    def __init__(
        self,
        config: ServerConfig,
        store: MissionStore,
        runner: AgyRunner,
        *,
        events: EventBus | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runner = runner
        self.events = events or EventBus()

        self._locks_guard = threading.Lock()
        self._mission_locks: dict[str, threading.Lock] = {}
        self._active_missions: set[str] = set()
        self._pool = ThreadPoolExecutor(
            max_workers=config.max_concurrent_runs,
            thread_name_prefix="mission-worker",
        )
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _get_mission_lock(self, mission_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._mission_locks.get(mission_id)
            if lock is None:
                lock = threading.Lock()
                self._mission_locks[mission_id] = lock
            return lock

    def is_mission_running(self, mission_id: str) -> bool:
        with self._locks_guard:
            return mission_id in self._active_missions

    def compute_next_run_at(self, mission: dict[str, Any], after_ts: float) -> float:
        sched = mission.get("schedule") or {}
        trigger = str(sched.get("trigger") or "manual")
        if trigger == "cron":
            expr = str(sched.get("cron") or "")
            if not expr:
                return 0.0
            nxt = next_cron_slot(
                expr,
                after_ts=after_ts,
                timezone_name=self.config.timezone_name,
            )
            return float(nxt) if nxt is not None else 0.0
        if trigger == "interval":
            mins = int(sched.get("interval_minutes") or 1440)
            return after_ts + max(60, mins * 60)
        return 0.0

    def evaluate_due(
        self,
        mission: dict[str, Any],
        st: ScheduleState,
        now_ts: float,
    ) -> tuple[bool, float]:
        """Return `(is_due, next_run_at)` for a mission without mutating state."""
        if mission.get("status") != "active":
            return False, st.next_run_at

        sched = mission.get("schedule") or {}
        trigger = str(sched.get("trigger") or "manual")
        if trigger == "manual":
            return False, 0.0

        today = _local_date_str(now_ts, self.config.timezone_name)
        max_per_day = int(sched.get("max_runs_per_day") or 4)
        if st.runs_today_date == today and st.runs_today_count >= max_per_day:
            return False, self.compute_next_run_at(mission, now_ts)

        cooldown_sec = int(sched.get("min_cooldown_minutes") or 0) * 60
        if st.last_run_at > 0 and cooldown_sec > 0 and (now_ts - st.last_run_at) < cooldown_sec:
            return False, max(st.next_run_at, st.last_run_at + cooldown_sec)

        # Exponential failure backoff so broken missions don't burn max_runs_per_day LLM+Overseer calls
        if st.consecutive_failures >= 1 and st.last_run_at > 0:
            backoff_sec = min(6 * 3600, 900 * (2 ** min(st.consecutive_failures - 1, 5)))
            if (now_ts - st.last_run_at) < backoff_sec:
                return False, max(st.next_run_at, st.last_run_at + backoff_sec)

        if trigger == "cron":
            expr = str(sched.get("cron") or "")
            if not expr:
                return False, 0.0
            nxt = self.compute_next_run_at(mission, now_ts)
            if st.last_run_at == 0.0:
                if st.next_run_at == 0.0:
                    # Brand-new cron mission: arm its first upcoming slot rather than firing immediately
                    return False, nxt
                if now_ts >= st.next_run_at:
                    return True, nxt
                return False, st.next_run_at
            recent = most_recent_cron_slot(
                expr,
                now_ts=now_ts,
                timezone_name=self.config.timezone_name,
            )
            if recent is not None and recent > st.last_run_at:
                return True, nxt
            return False, nxt

        if trigger == "interval":
            interval_sec = max(60, int(sched.get("interval_minutes") or 1440) * 60)
            if st.last_run_at == 0.0:
                if st.next_run_at > now_ts:
                    return False, st.next_run_at
                return True, now_ts + interval_sec
            due_at = st.last_run_at + interval_sec
            if now_ts >= due_at:
                return True, now_ts + interval_sec
            return False, due_at

        return False, 0.0

    def _expire_stale_merges(self, now_ts: float) -> int:
        expired_count = 0
        for pm in self.store.list_pending_merges(status="pending", limit=200):
            if pm.expires_at > 0 and now_ts > pm.expires_at:
                resolved = self.store.resolve_pending_merge(
                    pm.merge_id, new_status="expired", resolved_by="scheduler_ttl"
                )
                if resolved is not None:
                    expired_count += 1
                    if pm.staging_dir:
                        shutil.rmtree(pm.staging_dir, ignore_errors=True)
                    self.events.publish(
                        "merge_resolved",
                        {
                            "merge_id": pm.merge_id,
                            "mission_id": pm.mission_id,
                            "repo_name": pm.repo_name,
                            "status": "expired",
                        },
                    )
        return expired_count

    def run_mission_sync(
        self,
        mission_id: str,
        *,
        trigger_kind: str = "manual",
        force: bool = False,
        prune_brain_on_success: bool = True,
    ) -> RunOutcome:
        """Execute a mission synchronously, updating schedule state and publishing events."""
        mission = load_mission(self.config.missions_dir, mission_id)
        if mission is None:
            raise FileNotFoundError(f"Mission '{mission_id}' not found")

        lock = self._get_mission_lock(mission_id)
        if not lock.acquire(blocking=False):
            raise RuntimeError(f"Mission '{mission_id}' is already running")

        with self._locks_guard:
            self._active_missions.add(mission_id)
        try:
            self.events.publish(
                "run_started",
                {"mission_id": mission_id, "trigger_kind": trigger_kind, "force": force},
            )
            outcome = execute_mission_run(
                self.config,
                self.store,
                self.runner,
                mission,
                trigger_kind=trigger_kind,
                force=force,
                prune_brain_on_success=prune_brain_on_success,
            )

            now_ts = time.time()
            st = self.store.get_schedule_state(mission_id)
            today = _local_date_str(now_ts, self.config.timezone_name)
            runs_today = st.runs_today_count if st.runs_today_date == today else 0
            # Only LLM-invoking runs consume the daily run cap (0-LLM skips do not)
            if outcome.status != "skipped":
                runs_today += 1
            if outcome.status in ("succeeded", "skipped"):
                consec_fail = 0
            else:
                consec_fail = st.consecutive_failures + 1

            next_at = self.compute_next_run_at(mission, now_ts)
            self.store.upsert_schedule_state(
                ScheduleState(
                    mission_id=mission_id,
                    last_run_at=now_ts,
                    next_run_at=next_at,
                    runs_today_date=today,
                    runs_today_count=runs_today,
                    consecutive_failures=consec_fail,
                    last_status=outcome.status,
                    last_error=outcome.error[:500],
                    last_run_id=outcome.run.run_id,
                    updated_at=now_ts,
                )
            )

            self.events.publish(
                "run_finished",
                {
                    "mission_id": mission_id,
                    "run_id": outcome.run.run_id,
                    "status": outcome.status,
                    "summary": outcome.summary[:1000],
                    "error": outcome.error[:500],
                    "overseer_report": outcome.overseer_report[:2000],
                    "auto_merged": outcome.auto_merged,
                    "pending_merge_ids": [pm.merge_id for pm in outcome.pending_merges],
                    "rejected_repos": outcome.rejected_repos,
                },
            )
            for pm in outcome.pending_merges:
                self.events.publish(
                    "merge_pending",
                    {
                        "merge_id": pm.merge_id,
                        "nonce": pm.nonce,
                        "mission_id": pm.mission_id,
                        "run_id": pm.run_id,
                        "repo_name": pm.repo_name,
                        "risk_level": pm.risk_level,
                        "verdict": pm.verdict,
                        "summary": pm.summary,
                    },
                )
            return outcome
        finally:
            with self._locks_guard:
                self._active_missions.discard(mission_id)
            lock.release()

    def trigger_run_async(
        self,
        mission_id: str,
        *,
        trigger_kind: str = "manual",
        force: bool = True,
    ) -> bool:
        """Schedule an asynchronous mission run on the worker pool. Returns False if busy."""
        mission = load_mission(self.config.missions_dir, mission_id)
        if mission is None:
            raise FileNotFoundError(f"Mission '{mission_id}' not found")
        if self.is_mission_running(mission_id):
            return False

        def _worker() -> None:
            try:
                self.run_mission_sync(mission_id, trigger_kind=trigger_kind, force=force)
            except RuntimeError as exc:
                log.info("Skipped async dispatch for %s: %s", mission_id, exc)
            except Exception:
                log.exception("Async mission run crashed for %s", mission_id)

        self._pool.submit(_worker)
        return True

    def tick(self, *, now_ts: float | None = None) -> list[str]:
        """Single scheduler tick: expire stale merges, arm new cron schedules, dispatch due missions."""
        now = time.time() if now_ts is None else now_ts
        self._expire_stale_merges(now)

        dispatched: list[str] = []
        missions = list_missions(self.config.missions_dir)
        for mission in missions:
            mid = str(mission["id"])
            if self.is_mission_running(mid):
                continue
            st = self.store.get_schedule_state(mid)
            due, next_at = self.evaluate_due(mission, st, now)
            if not due:
                # Persist newly armed next_run_at for first-seen cron missions
                if st.last_run_at == 0.0 and st.next_run_at == 0.0 and next_at > 0.0:
                    st.next_run_at = next_at
                    self.store.upsert_schedule_state(st)
                continue
            if self.trigger_run_async(mid, trigger_kind="schedule", force=False):
                dispatched.append(mid)
        return dispatched

    def _loop(self) -> None:
        log.info(
            "Mission scheduler started (poll=%.1fs, max_concurrent=%d)",
            self.config.scheduler_poll_seconds,
            self.config.max_concurrent_runs,
        )
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("Scheduler tick error")
            self._stop_event.wait(timeout=self.config.scheduler_poll_seconds)
        log.info("Mission scheduler stopped")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="mission-scheduler", daemon=True)
        self._thread.start()

    def stop(self, *, wait: bool = True) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._pool.shutdown(wait=wait)

    # ------------------------------------------------------------------
    # Unified Merge Resolution & Mission Lifecycle Operations
    # ------------------------------------------------------------------

    def find_merge(self, merge_id_or_nonce: str) -> PendingMerge | None:
        key = (merge_id_or_nonce or "").strip()
        if not key:
            return None
        pm = self.store.get_pending_merge(key)
        if pm is not None:
            return pm
        return self.store.get_pending_merge_by_nonce(key)

    def resolve_merge(
        self,
        merge_id_or_nonce: str,
        *,
        approve: bool,
        resolved_by: str = "cli",
        force: bool = False,
    ) -> dict[str, Any]:
        """Approve (commit to canonical host Git repo) or discard a staged pending merge."""
        pm = self.find_merge(merge_id_or_nonce)
        if pm is None:
            raise FileNotFoundError(f"Pending merge '{merge_id_or_nonce}' not found")
        if pm.status != "pending":
            raise ValueError(f"Merge '{pm.merge_id}' is already '{pm.status}'")
        if pm.expires_at > 0 and time.time() > pm.expires_at:
            self.store.resolve_pending_merge(
                pm.merge_id, new_status="expired", resolved_by="expired_on_resolve"
            )
            if pm.staging_dir:
                shutil.rmtree(pm.staging_dir, ignore_errors=True)
            raise ValueError(f"Merge '{pm.merge_id}' has expired")

        lock = self._get_mission_lock(pm.mission_id)
        with lock:
            # Re-read under lock
            fresh = self.store.get_pending_merge(pm.merge_id)
            if fresh is None or fresh.status != "pending":
                raise ValueError(f"Merge '{pm.merge_id}' was already resolved")

            new_sha = ""
            if approve:
                canonical_repo = mission_repo_dir(
                    self.config.missions_dir, fresh.mission_id, fresh.repo_name
                )
                # Optimistic concurrency lock: refuse silently clobbering newer commits unless force=True
                if fresh.base_head_sha and not force:
                    cur_head = get_head_sha(canonical_repo)
                    if cur_head and cur_head != fresh.base_head_sha:
                        raise ValueError(
                            f"Stale merge '{fresh.merge_id}': {fresh.repo_name}/ HEAD changed "
                            f"({fresh.base_head_sha[:7]} -> {cur_head[:7]}); discard or pass force=True"
                        )
                staging_path = Path(fresh.staging_dir) if fresh.staging_dir else None
                new_sha = apply_staged_ops_and_commit(
                    canonical_repo,
                    fresh.file_ops,
                    staging_dir=staging_path,
                    commit_message=fresh.commit_message or f"{fresh.mission_id}: merge {fresh.repo_name}/",
                )
                resolved = self.store.resolve_pending_merge(
                    fresh.merge_id, new_status="merged", resolved_by=resolved_by
                )
            else:
                resolved = self.store.resolve_pending_merge(
                    fresh.merge_id, new_status="discarded", resolved_by=resolved_by
                )

            if fresh.staging_dir:
                shutil.rmtree(fresh.staging_dir, ignore_errors=True)

        assert resolved is not None
        result = {
            "merge_id": resolved.merge_id,
            "mission_id": resolved.mission_id,
            "repo_name": resolved.repo_name,
            "status": resolved.status,
            "commit_sha": new_sha,
            "resolved_by": resolved.resolved_by,
        }
        self.events.publish("merge_resolved", result)
        return result

    def set_mission_status(self, mission_id: str, new_status: str) -> dict[str, Any]:
        mission = load_mission(self.config.missions_dir, mission_id)
        if mission is None:
            raise FileNotFoundError(f"Mission '{mission_id}' not found")
        updated = dict(mission)
        updated["status"] = new_status
        validated = validate_mission_spec(updated, expected_id=mission_id)
        cfg_path = mission_config_path(self.config.missions_dir, mission_id)
        atomic_write_json(cfg_path, validated, mode=0o600)
        self.events.publish("mission_updated", {"mission_id": mission_id, "status": validated["status"]})
        return validated

    def delete_mission(self, mission_id: str) -> bool:
        lock = self._get_mission_lock(mission_id)
        if not lock.acquire(blocking=False):
            raise RuntimeError(f"Cannot delete mission '{mission_id}' while a run is active")
        try:
            pending = self.store.list_pending_merges(mission_id=mission_id, status="pending", limit=200)
            deleted = delete_mission_dir(self.config.missions_dir, mission_id)
            self.store.delete_mission_records(mission_id)
            for pm in pending:
                if pm.staging_dir:
                    shutil.rmtree(pm.staging_dir, ignore_errors=True)
            if deleted:
                self.events.publish("mission_deleted", {"mission_id": mission_id})
            return deleted
        finally:
            lock.release()
