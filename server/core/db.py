# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""SQLite (WAL) store for v3 Mission Control schedules, runs, pending merges, and Liaison bindings."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 3


@dataclass
class ScheduleState:
    mission_id: str
    last_run_at: float
    next_run_at: float
    runs_today_date: str
    runs_today_count: int
    consecutive_failures: int
    last_status: str
    last_error: str
    last_run_id: str
    updated_at: float


@dataclass
class MissionRun:
    run_id: str
    mission_id: str
    trigger_kind: str
    status: str
    started_at: float
    finished_at: float | None
    duration_seconds: float | None
    conv_id: str
    summary: str
    error: str
    overseer_report: str
    artifacts_dir: str


@dataclass
class PendingMerge:
    merge_id: str
    nonce: str
    mission_id: str
    run_id: str
    repo_name: str
    status: str
    risk_level: str
    verdict: str
    summary: str
    findings: list[str]
    diff_text: str
    file_ops: list[dict[str, Any]]
    staging_dir: str
    commit_message: str
    created_at: float
    expires_at: float
    base_head_sha: str = ""
    resolved_at: float | None = None
    resolved_by: str = ""


@dataclass
class LiaisonBinding:
    id: int
    mission_id: str | None
    channel: str
    chat_id: str
    thread_id: int
    topic_name: str
    agy_conversation_id: str | None
    active: bool
    created_at: float
    updated_at: float
    last_briefing_text: str = ""
    last_briefing_sha: str = ""
    last_briefing_at: float = 0.0
    last_briefing_delivered: bool = True


@dataclass
class LiaisonBriefing:
    id: int
    binding_id: int
    commit_sha: str
    briefing_text: str
    created_at: float
    delivered: bool = False


class MissionStore:
    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self.read_only = read_only
        self._lock = threading.RLock()
        if read_only:
            uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA busy_timeout=5000;")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._init_schema()
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS mission_schedule_state (
                    mission_id TEXT PRIMARY KEY,
                    last_run_at REAL NOT NULL DEFAULT 0.0,
                    next_run_at REAL NOT NULL DEFAULT 0.0,
                    runs_today_date TEXT NOT NULL DEFAULT '',
                    runs_today_count INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    last_run_id TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mission_runs (
                    run_id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL,
                    trigger_kind TEXT NOT NULL DEFAULT 'schedule',
                    status TEXT NOT NULL DEFAULT 'running',
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    duration_seconds REAL,
                    conv_id TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    overseer_report TEXT NOT NULL DEFAULT '',
                    artifacts_dir TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_mission_runs_mid_started
                    ON mission_runs(mission_id, started_at DESC);

                CREATE TABLE IF NOT EXISTS pending_merges (
                    merge_id TEXT PRIMARY KEY,
                    nonce TEXT NOT NULL UNIQUE,
                    mission_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    repo_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    risk_level TEXT NOT NULL DEFAULT 'medium',
                    verdict TEXT NOT NULL DEFAULT 'needs_review',
                    summary TEXT NOT NULL DEFAULT '',
                    findings_json TEXT NOT NULL DEFAULT '[]',
                    diff_text TEXT NOT NULL DEFAULT '',
                    file_ops_json TEXT NOT NULL DEFAULT '[]',
                    staging_dir TEXT NOT NULL DEFAULT '',
                    commit_message TEXT NOT NULL DEFAULT '',
                    base_head_sha TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    resolved_at REAL,
                    resolved_by TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_pending_merges_status
                    ON pending_merges(status, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_pending_merges_mission
                    ON pending_merges(mission_id, status);

                CREATE TABLE IF NOT EXISTS liaison_bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT,
                    channel TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    thread_id INTEGER NOT NULL DEFAULT 0,
                    topic_name TEXT NOT NULL DEFAULT '',
                    agy_conversation_id TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_briefing_text TEXT NOT NULL DEFAULT '',
                    last_briefing_sha TEXT NOT NULL DEFAULT '',
                    last_briefing_at REAL NOT NULL DEFAULT 0.0,
                    last_briefing_delivered INTEGER NOT NULL DEFAULT 1
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_liaison_active_endpoint
                    ON liaison_bindings(channel, chat_id, thread_id)
                    WHERE active = 1;

                CREATE UNIQUE INDEX IF NOT EXISTS idx_liaison_active_mission
                    ON liaison_bindings(mission_id)
                    WHERE active = 1 AND mission_id IS NOT NULL;

                CREATE TABLE IF NOT EXISTS liaison_briefings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    binding_id INTEGER NOT NULL,
                    commit_sha TEXT NOT NULL DEFAULT '',
                    briefing_text TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (binding_id) REFERENCES liaison_bindings(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_liaison_briefings_binding
                    ON liaison_briefings(binding_id, delivered, id);

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Additive schema migration for existing v3 databases
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(pending_merges);").fetchall()
            }
            if "base_head_sha" not in cols:
                self._conn.execute(
                    "ALTER TABLE pending_merges ADD COLUMN base_head_sha TEXT NOT NULL DEFAULT '';"
                )
            binding_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(liaison_bindings);").fetchall()
            }
            if "last_briefing_text" not in binding_cols:
                self._conn.execute(
                    "ALTER TABLE liaison_bindings ADD COLUMN last_briefing_text TEXT NOT NULL DEFAULT '';"
                )
            if "last_briefing_sha" not in binding_cols:
                self._conn.execute(
                    "ALTER TABLE liaison_bindings ADD COLUMN last_briefing_sha TEXT NOT NULL DEFAULT '';"
                )
            if "last_briefing_at" not in binding_cols:
                self._conn.execute(
                    "ALTER TABLE liaison_bindings ADD COLUMN last_briefing_at REAL NOT NULL DEFAULT 0.0;"
                )
            if "last_briefing_delivered" not in binding_cols:
                self._conn.execute(
                    "ALTER TABLE liaison_bindings ADD COLUMN last_briefing_delivered INTEGER NOT NULL DEFAULT 1;"
                )
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Key-Value State
    # ------------------------------------------------------------------

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_state WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO kv_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # ------------------------------------------------------------------
    # Mission Schedule State
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> ScheduleState:
        return ScheduleState(
            mission_id=str(row["mission_id"]),
            last_run_at=float(row["last_run_at"]),
            next_run_at=float(row["next_run_at"]),
            runs_today_date=str(row["runs_today_date"]),
            runs_today_count=int(row["runs_today_count"]),
            consecutive_failures=int(row["consecutive_failures"]),
            last_status=str(row["last_status"]),
            last_error=str(row["last_error"]),
            last_run_id=str(row["last_run_id"]),
            updated_at=float(row["updated_at"]),
        )

    def get_schedule_state(self, mission_id: str) -> ScheduleState:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mission_schedule_state WHERE mission_id = ?",
                (mission_id,),
            ).fetchone()
            if row is not None:
                return self._row_to_schedule(row)
        return ScheduleState(
            mission_id=mission_id,
            last_run_at=0.0,
            next_run_at=0.0,
            runs_today_date="",
            runs_today_count=0,
            consecutive_failures=0,
            last_status="",
            last_error="",
            last_run_id="",
            updated_at=0.0,
        )

    def upsert_schedule_state(self, st: ScheduleState) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO mission_schedule_state (
                    mission_id, last_run_at, next_run_at, runs_today_date,
                    runs_today_count, consecutive_failures, last_status,
                    last_error, last_run_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mission_id) DO UPDATE SET
                    last_run_at = excluded.last_run_at,
                    next_run_at = excluded.next_run_at,
                    runs_today_date = excluded.runs_today_date,
                    runs_today_count = excluded.runs_today_count,
                    consecutive_failures = excluded.consecutive_failures,
                    last_status = excluded.last_status,
                    last_error = excluded.last_error,
                    last_run_id = excluded.last_run_id,
                    updated_at = excluded.updated_at
                """,
                (
                    st.mission_id,
                    float(st.last_run_at),
                    float(st.next_run_at),
                    st.runs_today_date,
                    int(st.runs_today_count),
                    int(st.consecutive_failures),
                    st.last_status[:64],
                    st.last_error[:500],
                    st.last_run_id[:64],
                    now,
                ),
            )

    def delete_mission_records(self, mission_id: str) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM mission_schedule_state WHERE mission_id = ?", (mission_id,)
            )
            self._conn.execute(
                "UPDATE pending_merges SET status = 'discarded', resolved_at = ?, resolved_by = 'mission_deleted' "
                "WHERE mission_id = ? AND status = 'pending'",
                (now, mission_id),
            )
            self._conn.execute(
                "UPDATE liaison_bindings SET active = 0, updated_at = ? WHERE mission_id = ? AND active = 1",
                (now, mission_id),
            )

    # ------------------------------------------------------------------
    # Mission Runs
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> MissionRun:
        return MissionRun(
            run_id=str(row["run_id"]),
            mission_id=str(row["mission_id"]),
            trigger_kind=str(row["trigger_kind"]),
            status=str(row["status"]),
            started_at=float(row["started_at"]),
            finished_at=float(row["finished_at"]) if row["finished_at"] is not None else None,
            duration_seconds=(
                float(row["duration_seconds"]) if row["duration_seconds"] is not None else None
            ),
            conv_id=str(row["conv_id"]),
            summary=str(row["summary"]),
            error=str(row["error"]),
            overseer_report=str(row["overseer_report"]),
            artifacts_dir=str(row["artifacts_dir"]),
        )

    def create_run(
        self,
        mission_id: str,
        *,
        trigger_kind: str = "schedule",
        run_id: str | None = None,
        artifacts_dir: str = "",
    ) -> MissionRun:
        rid = run_id or f"run-{int(time.time())}-{secrets.token_hex(4)}"
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO mission_runs (
                    run_id, mission_id, trigger_kind, status, started_at, artifacts_dir
                ) VALUES (?, ?, ?, 'running', ?, ?)
                """,
                (rid, mission_id, trigger_kind, now, artifacts_dir),
            )
        return MissionRun(
            run_id=rid,
            mission_id=mission_id,
            trigger_kind=trigger_kind,
            status="running",
            started_at=now,
            finished_at=None,
            duration_seconds=None,
            conv_id="",
            summary="",
            error="",
            overseer_report="",
            artifacts_dir=artifacts_dir,
        )

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        conv_id: str = "",
        summary: str = "",
        error: str = "",
        overseer_report: str = "",
        artifacts_dir: str | None = None,
    ) -> MissionRun | None:
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM mission_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            dur = max(0.0, now - float(row["started_at"]))
            art = row["artifacts_dir"] if artifacts_dir is None else artifacts_dir
            self._conn.execute(
                """
                UPDATE mission_runs
                SET status = ?, finished_at = ?, duration_seconds = ?,
                    conv_id = ?, summary = ?, error = ?, overseer_report = ?, artifacts_dir = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    now,
                    dur,
                    conv_id[:128],
                    summary[:4000],
                    error[:2000],
                    overseer_report[:8000],
                    art,
                    run_id,
                ),
            )
            updated = self._conn.execute(
                "SELECT * FROM mission_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return self._row_to_run(updated) if updated else None

    def get_run(self, run_id: str) -> MissionRun | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mission_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return self._row_to_run(row) if row else None

    def list_runs(self, mission_id: str | None = None, *, limit: int = 25) -> list[MissionRun]:
        lim = max(1, min(200, int(limit)))
        with self._lock:
            if mission_id:
                rows = self._conn.execute(
                    "SELECT * FROM mission_runs WHERE mission_id = ? "
                    "ORDER BY started_at DESC LIMIT ?",
                    (mission_id, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM mission_runs ORDER BY started_at DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            return [self._row_to_run(r) for r in rows]

    # ------------------------------------------------------------------
    # Pending Merges (Unified Web + Telegram PR Gate)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_merge(row: sqlite3.Row) -> PendingMerge:
        try:
            findings = json.loads(row["findings_json"] or "[]")
            if not isinstance(findings, list):
                findings = []
        except json.JSONDecodeError:
            findings = []
        try:
            file_ops = json.loads(row["file_ops_json"] or "[]")
            if not isinstance(file_ops, list):
                file_ops = []
        except json.JSONDecodeError:
            file_ops = []
        return PendingMerge(
            merge_id=str(row["merge_id"]),
            nonce=str(row["nonce"]),
            mission_id=str(row["mission_id"]),
            run_id=str(row["run_id"]),
            repo_name=str(row["repo_name"]),
            status=str(row["status"]),
            risk_level=str(row["risk_level"]),
            verdict=str(row["verdict"]),
            summary=str(row["summary"]),
            findings=[str(x) for x in findings],
            diff_text=str(row["diff_text"]),
            file_ops=file_ops,
            staging_dir=str(row["staging_dir"]),
            commit_message=str(row["commit_message"]),
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            base_head_sha=str(row["base_head_sha"]) if "base_head_sha" in row.keys() else "",
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            resolved_by=str(row["resolved_by"]),
        )

    def create_pending_merge(
        self,
        *,
        mission_id: str,
        run_id: str,
        repo_name: str,
        risk_level: str,
        verdict: str,
        summary: str,
        findings: list[str],
        diff_text: str,
        file_ops: list[dict[str, Any]],
        staging_dir: str,
        commit_message: str,
        base_head_sha: str = "",
        ttl_seconds: int = 7 * 86400,
    ) -> PendingMerge:
        now = time.time()
        merge_id = f"mrg-{secrets.token_hex(6)}"
        nonce = secrets.token_hex(12)  # 24 hex chars (Telegram callback_data friendly)
        expires_at = now + max(60, int(ttl_seconds))
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO pending_merges (
                    merge_id, nonce, mission_id, run_id, repo_name, status,
                    risk_level, verdict, summary, findings_json, diff_text,
                    file_ops_json, staging_dir, commit_message, base_head_sha,
                    created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    merge_id,
                    nonce,
                    mission_id,
                    run_id,
                    repo_name,
                    risk_level[:32],
                    verdict[:32],
                    summary[:2000],
                    json.dumps(findings[:30], ensure_ascii=False),
                    diff_text[:200_000],
                    json.dumps(file_ops, ensure_ascii=False),
                    staging_dir,
                    commit_message[:500],
                    base_head_sha[:64],
                    now,
                    expires_at,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM pending_merges WHERE merge_id = ?", (merge_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_merge(row)

    def get_pending_merge(self, merge_id: str) -> PendingMerge | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_merges WHERE merge_id = ?", (merge_id,)
            ).fetchone()
            return self._row_to_merge(row) if row else None

    def get_pending_merge_by_nonce(self, nonce: str) -> PendingMerge | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_merges WHERE nonce = ?", (nonce,)
            ).fetchone()
            return self._row_to_merge(row) if row else None

    def list_pending_merges(
        self,
        *,
        mission_id: str | None = None,
        status: str | None = "pending",
        limit: int = 50,
    ) -> list[PendingMerge]:
        lim = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if mission_id:
            clauses.append("mission_id = ?")
            params.append(mission_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM pending_merges {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_merge(r) for r in rows]

    def resolve_pending_merge(
        self,
        merge_id: str,
        *,
        new_status: str,
        resolved_by: str = "api",
    ) -> PendingMerge | None:
        """Atomically transition a pending merge (single-use consumption)."""
        if new_status not in ("merged", "discarded", "expired"):
            raise ValueError(f"Invalid merge resolution status: {new_status}")
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE pending_merges SET status = ?, resolved_at = ?, resolved_by = ? "
                "WHERE merge_id = ? AND status = 'pending'",
                (new_status, now, resolved_by[:64], merge_id),
            )
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM pending_merges WHERE merge_id = ?", (merge_id,)
            ).fetchone()
            return self._row_to_merge(row) if row else None

    # ------------------------------------------------------------------
    # Shared Liaison Bindings (1 conversation per mission across UIs)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_binding(row: sqlite3.Row) -> LiaisonBinding:
        keys = set(row.keys())
        return LiaisonBinding(
            id=int(row["id"]),
            mission_id=row["mission_id"],
            channel=str(row["channel"]),
            chat_id=str(row["chat_id"]),
            thread_id=int(row["thread_id"]),
            topic_name=str(row["topic_name"]),
            agy_conversation_id=row["agy_conversation_id"],
            active=bool(row["active"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            last_briefing_text=str(row["last_briefing_text"]) if "last_briefing_text" in keys else "",
            last_briefing_sha=str(row["last_briefing_sha"]) if "last_briefing_sha" in keys else "",
            last_briefing_at=float(row["last_briefing_at"]) if "last_briefing_at" in keys else 0.0,
            last_briefing_delivered=(
                bool(row["last_briefing_delivered"]) if "last_briefing_delivered" in keys else True
            ),
        )

    def get_or_create_binding(
        self,
        *,
        channel: str,
        chat_id: str,
        thread_id: int = 0,
        mission_id: str | None = None,
        topic_name: str = "",
    ) -> LiaisonBinding:
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM liaison_bindings "
                "WHERE channel = ? AND chat_id = ? AND thread_id = ? AND active = 1",
                (channel, str(chat_id), int(thread_id)),
            ).fetchone()
            if row is not None:
                return self._row_to_binding(row)
            cur = self._conn.execute(
                """
                INSERT INTO liaison_bindings (
                    mission_id, channel, chat_id, thread_id, topic_name, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (mission_id, channel, str(chat_id), int(thread_id), topic_name, now, now),
            )
            row = self._conn.execute(
                "SELECT * FROM liaison_bindings WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            assert row is not None
            return self._row_to_binding(row)

    def get_binding_by_id(self, binding_id: int) -> LiaisonBinding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM liaison_bindings WHERE id = ? AND active = 1 LIMIT 1",
                (int(binding_id),),
            ).fetchone()
            return self._row_to_binding(row) if row else None

    def get_binding_by_endpoint(
        self,
        *,
        channel: str,
        chat_id: str,
        thread_id: int = 0,
    ) -> LiaisonBinding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM liaison_bindings "
                "WHERE channel = ? AND chat_id = ? AND thread_id = ? AND active = 1 LIMIT 1",
                (channel, str(chat_id), int(thread_id)),
            ).fetchone()
            return self._row_to_binding(row) if row else None

    def list_active_bindings(self, *, channel: str | None = None) -> list[LiaisonBinding]:
        with self._lock:
            if channel:
                rows = self._conn.execute(
                    "SELECT * FROM liaison_bindings WHERE channel = ? AND active = 1 ORDER BY id ASC",
                    (channel,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM liaison_bindings WHERE active = 1 ORDER BY id ASC"
                ).fetchall()
            return [self._row_to_binding(r) for r in rows]

    def get_binding_for_mission(self, mission_id: str) -> LiaisonBinding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM liaison_bindings WHERE mission_id = ? AND active = 1 LIMIT 1",
                (mission_id,),
            ).fetchone()
            return self._row_to_binding(row) if row else None

    def get_primary_dm_binding(self, channel: str = "telegram") -> LiaisonBinding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM liaison_bindings "
                "WHERE channel = ? AND thread_id = 0 AND active = 1 "
                "ORDER BY updated_at DESC LIMIT 1",
                (channel,),
            ).fetchone()
            return self._row_to_binding(row) if row else None

    def set_binding_conversation(self, binding_id: int, conversation_id: str | None) -> None:
        now = time.time()
        with self._lock, self._conn:
            if conversation_id is None:
                # On /new reset, re-arm the most recent briefing (plus any already undelivered)
                self._conn.execute(
                    "UPDATE liaison_bindings SET agy_conversation_id = NULL, "
                    "last_briefing_delivered = CASE WHEN last_briefing_text != '' THEN 0 ELSE 1 END, "
                    "updated_at = ? WHERE id = ?",
                    (now, int(binding_id)),
                )
                self._conn.execute(
                    "UPDATE liaison_briefings SET delivered = 0 "
                    "WHERE id = (SELECT MAX(id) FROM liaison_briefings WHERE binding_id = ?)",
                    (int(binding_id),),
                )
            else:
                self._conn.execute(
                    "UPDATE liaison_bindings SET agy_conversation_id = ?, updated_at = ? WHERE id = ?",
                    (conversation_id, now, int(binding_id)),
                )

    @staticmethod
    def _row_to_briefing(row: sqlite3.Row) -> LiaisonBriefing:
        return LiaisonBriefing(
            id=int(row["id"]),
            binding_id=int(row["binding_id"]),
            commit_sha=str(row["commit_sha"]),
            briefing_text=str(row["briefing_text"]),
            created_at=float(row["created_at"]),
            delivered=bool(row["delivered"]),
        )

    def record_binding_briefing(
        self,
        binding_id: int,
        *,
        text: str,
        commit_sha: str = "",
        briefing_at: float | None = None,
        max_history: int = 50,
    ) -> int:
        """Append a sent Alpha briefing to the binding's undelivered queue (and update latest summary)."""
        ts = time.time() if briefing_at is None else float(briefing_at)
        clean_text = (text or "").strip()[:2000]
        clean_sha = (commit_sha or "")[:64]
        bid = int(binding_id)
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO liaison_briefings (binding_id, commit_sha, briefing_text, created_at, delivered) "
                "VALUES (?, ?, ?, ?, 0)",
                (bid, clean_sha, clean_text, ts),
            )
            briefing_id = int(cur.lastrowid or 0)
            self._conn.execute(
                "UPDATE liaison_bindings "
                "SET last_briefing_text = ?, last_briefing_sha = ?, last_briefing_at = ?, "
                "last_briefing_delivered = 0, updated_at = ? WHERE id = ?",
                (clean_text, clean_sha, ts, ts, bid),
            )
            # Prune old already-delivered history beyond max_history so DB stays bounded
            self._conn.execute(
                "DELETE FROM liaison_briefings "
                "WHERE binding_id = ? AND delivered = 1 AND id NOT IN ("
                "  SELECT id FROM liaison_briefings WHERE binding_id = ? ORDER BY id DESC LIMIT ?"
                ")",
                (bid, bid, max(10, int(max_history))),
            )
            return briefing_id

    def list_undelivered_briefings(
        self, binding_id: int, *, limit: int = 10
    ) -> tuple[list[LiaisonBriefing], int]:
        """Return `(chronological_briefings, omitted_earlier_count)` for undelivered briefings on a binding."""
        bid = int(binding_id)
        lim = max(1, min(50, int(limit)))
        with self._lock:
            total_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM liaison_briefings WHERE binding_id = ? AND delivered = 0",
                (bid,),
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            if total == 0:
                return [], 0
            rows = self._conn.execute(
                "SELECT * FROM liaison_briefings "
                "WHERE binding_id = ? AND delivered = 0 "
                "ORDER BY id DESC LIMIT ?",
                (bid, lim),
            ).fetchall()
            briefings = [self._row_to_briefing(r) for r in reversed(rows)]
            omitted = max(0, total - len(briefings))
            return briefings, omitted

    def mark_briefings_delivered(
        self,
        binding_id: int,
        *,
        up_to_id: int,
    ) -> None:
        """Mark all undelivered briefings up to `up_to_id` as delivered (race-safe if newer ones arrive mid-turn)."""
        now = time.time()
        bid = int(binding_id)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE liaison_briefings SET delivered = 1 "
                "WHERE binding_id = ? AND delivered = 0 AND id <= ?",
                (bid, int(up_to_id)),
            )
            remaining = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM liaison_briefings WHERE binding_id = ? AND delivered = 0",
                (bid,),
            ).fetchone()
            all_done = 1 if (remaining and int(remaining["cnt"]) == 0) else 0
            self._conn.execute(
                "UPDATE liaison_bindings SET last_briefing_delivered = ?, updated_at = ? WHERE id = ?",
                (all_done, now, bid),
            )

    def mark_binding_briefing_delivered(
        self,
        binding_id: int,
        *,
        expected_briefing_at: float | None = None,
    ) -> None:
        """Mark the stored briefing as surfaced to the interactive Alpha conversation (race-safe)."""
        now = time.time()
        bid = int(binding_id)
        with self._lock, self._conn:
            if expected_briefing_at is not None:
                self._conn.execute(
                    "UPDATE liaison_briefings SET delivered = 1 "
                    "WHERE binding_id = ? AND delivered = 0 AND created_at <= ?",
                    (bid, float(expected_briefing_at)),
                )
                self._conn.execute(
                    "UPDATE liaison_bindings SET last_briefing_delivered = 1, updated_at = ? "
                    "WHERE id = ? AND last_briefing_at = ?",
                    (now, bid, float(expected_briefing_at)),
                )
            else:
                self._conn.execute(
                    "UPDATE liaison_briefings SET delivered = 1 WHERE binding_id = ?",
                    (bid,),
                )
                self._conn.execute(
                    "UPDATE liaison_bindings SET last_briefing_delivered = 1, updated_at = ? WHERE id = ?",
                    (now, bid),
                )
