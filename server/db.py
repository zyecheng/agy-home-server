# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""SQLite (WAL) store for channel <-> Antigravity conversation bindings."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import VALID_MIRROR_MODES
from .transcript import is_safe_conversation_id

SCHEMA_VERSION = 2


@dataclass
class Binding:
    id: int
    channel: str
    chat_id: str
    thread_id: int
    chat_type: str
    topic_name: str
    agy_conversation_id: str | None
    workspace_dir: str
    mirror_mode: str
    last_mirrored_step: int
    active: bool
    created_at: float
    updated_at: float
    mission_id: str | None = None


class BridgeStore:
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
                CREATE TABLE IF NOT EXISTS bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    thread_id INTEGER NOT NULL DEFAULT 0,
                    chat_type TEXT NOT NULL DEFAULT 'private',
                    topic_name TEXT NOT NULL DEFAULT '',
                    agy_conversation_id TEXT,
                    workspace_dir TEXT NOT NULL,
                    mirror_mode TEXT NOT NULL DEFAULT 'full',
                    last_mirrored_step INTEGER NOT NULL DEFAULT -1,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_bindings_active_endpoint
                    ON bindings(channel, chat_id, thread_id)
                    WHERE active = 1;

                CREATE INDEX IF NOT EXISTS idx_bindings_conv_active
                    ON bindings(agy_conversation_id)
                    WHERE active = 1 AND agy_conversation_id IS NOT NULL;

                CREATE TABLE IF NOT EXISTS message_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    binding_id INTEGER NOT NULL REFERENCES bindings(id),
                    direction TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    external_message_id TEXT,
                    agy_step_index INTEGER,
                    content_preview TEXT NOT NULL DEFAULT '',
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_message_log_binding_step
                    ON message_log(binding_id, agy_step_index);

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(bindings);").fetchall()
            }
            if "mission_id" not in cols:
                self._conn.execute("ALTER TABLE bindings ADD COLUMN mission_id TEXT;")
            self._conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_bindings_mission_active
                    ON bindings(mission_id)
                    WHERE active = 1 AND mission_id IS NOT NULL;
                """
            )
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_binding(row: sqlite3.Row | None) -> Binding | None:
        if row is None:
            return None
        keys = row.keys()
        return Binding(
            id=int(row["id"]),
            channel=row["channel"],
            chat_id=row["chat_id"],
            thread_id=int(row["thread_id"]),
            chat_type=row["chat_type"],
            topic_name=row["topic_name"],
            agy_conversation_id=row["agy_conversation_id"],
            workspace_dir=row["workspace_dir"],
            mirror_mode=row["mirror_mode"],
            last_mirrored_step=int(row["last_mirrored_step"]),
            active=bool(row["active"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            mission_id=row["mission_id"] if "mission_id" in keys else None,
        )

    def get_kv(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_state WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO kv_state(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_active_binding(
        self, channel: str, chat_id: str | int, thread_id: int = 0
    ) -> Binding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bindings "
                "WHERE channel = ? AND chat_id = ? AND thread_id = ? AND active = 1",
                (channel, str(chat_id), int(thread_id)),
            ).fetchone()
            return self._row_to_binding(row)

    def get_or_create_binding(
        self,
        channel: str,
        chat_id: str | int,
        thread_id: int,
        chat_type: str,
        workspace_dir: str,
        topic_name: str = "",
        default_mirror_mode: str = "full",
        mission_id: str | None = None,
    ) -> Binding:
        with self._lock, self._conn:
            existing = self.get_active_binding(channel, chat_id, thread_id)
            now = time.time()
            if mission_id is not None:
                # Avoid UNIQUE idx_bindings_mission_active conflict if a mission is rebound to a new topic
                self._conn.execute(
                    "UPDATE bindings SET mission_id = NULL, updated_at = ? "
                    "WHERE mission_id = ? AND active = 1 "
                    "AND NOT (channel = ? AND chat_id = ? AND thread_id = ?)",
                    (now, mission_id, channel, str(chat_id), int(thread_id)),
                )
            if existing is not None:
                changed = False
                if topic_name and topic_name != existing.topic_name:
                    existing.topic_name = topic_name
                    changed = True
                if mission_id is not None and mission_id != existing.mission_id:
                    existing.mission_id = mission_id
                    changed = True
                if changed:
                    self._conn.execute(
                        "UPDATE bindings SET topic_name = ?, mission_id = ?, updated_at = ? WHERE id = ?",
                        (existing.topic_name, existing.mission_id, now, existing.id),
                    )
                    existing.updated_at = now
                return existing

            cur = self._conn.execute(
                "INSERT INTO bindings "
                "(channel, chat_id, thread_id, chat_type, topic_name, workspace_dir, mirror_mode, active, created_at, updated_at, mission_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (
                    channel,
                    str(chat_id),
                    int(thread_id),
                    chat_type,
                    topic_name,
                    workspace_dir,
                    default_mirror_mode,
                    now,
                    now,
                    mission_id,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM bindings WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            binding = self._row_to_binding(row)
            assert binding is not None
            return binding

    def get_binding_by_id(self, binding_id: int) -> Binding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bindings WHERE id = ? AND active = 1",
                (int(binding_id),),
            ).fetchone()
            return self._row_to_binding(row)

    def get_binding_by_conversation(self, agy_conversation_id: str) -> Binding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bindings "
                "WHERE agy_conversation_id = ? AND active = 1 "
                "ORDER BY updated_at DESC LIMIT 1",
                (agy_conversation_id,),
            ).fetchone()
            return self._row_to_binding(row)

    def get_primary_dm_binding(self, channel: str = "telegram") -> Binding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bindings "
                "WHERE channel = ? AND chat_type = 'private' AND active = 1 "
                "ORDER BY updated_at DESC LIMIT 1",
                (channel,),
            ).fetchone()
            return self._row_to_binding(row)

    def list_active_bindings(self) -> list[Binding]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bindings WHERE active = 1 ORDER BY updated_at DESC"
            ).fetchall()
            return [b for r in rows if (b := self._row_to_binding(r)) is not None]

    def set_conversation_id(self, binding_id: int, agy_conversation_id: str) -> None:
        if not is_safe_conversation_id(agy_conversation_id):
            raise ValueError(f"Unsafe conversation_id: {agy_conversation_id!r}")
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE bindings SET agy_conversation_id = ?, updated_at = ? WHERE id = ?",
                (agy_conversation_id, now, binding_id),
            )

    def update_watermark(self, binding_id: int, step_index: int) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE bindings "
                "SET last_mirrored_step = MAX(last_mirrored_step, ?), updated_at = ? "
                "WHERE id = ?",
                (int(step_index), now, binding_id),
            )

    def set_mirror_mode(self, binding_id: int, mode: str) -> None:
        if mode not in VALID_MIRROR_MODES:
            raise ValueError(f"Invalid mirror mode: {mode}")
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE bindings SET mirror_mode = ?, updated_at = ? WHERE id = ?",
                (mode, now, binding_id),
            )

    def archive_binding(self, binding_id: int) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE bindings SET active = 0, updated_at = ? WHERE id = ?",
                (now, binding_id),
            )

    def get_active_binding_for_mission(self, mission_id: str) -> Binding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bindings WHERE mission_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
                (mission_id,),
            ).fetchone()
            return self._row_to_binding(row) if row else None

    def archive_bindings_for_mission(self, mission_id: str) -> int:
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE bindings SET active = 0, updated_at = ? WHERE mission_id = ? AND active = 1",
                (now, mission_id),
            )
            return int(cur.rowcount or 0)

    def bind_mission_to_endpoint(
        self,
        channel: str,
        chat_id: str | int,
        thread_id: int,
        *,
        mission_id: str,
        topic_name: str = "",
    ) -> Binding | None:
        """Promote an existing active unbound (planning) endpoint to a bound mission topic."""
        now = time.time()
        with self._lock, self._conn:
            existing = self.get_active_binding(channel, chat_id, thread_id)
            if existing is None:
                return None
            # Clear any stale active binding referencing the same mission_id elsewhere
            self._conn.execute(
                "UPDATE bindings SET mission_id = NULL, updated_at = ? "
                "WHERE mission_id = ? AND active = 1 AND id != ?",
                (now, mission_id, existing.id),
            )
            new_name = topic_name.strip() or existing.topic_name
            self._conn.execute(
                "UPDATE bindings SET mission_id = ?, topic_name = ?, updated_at = ? WHERE id = ?",
                (mission_id, new_name, now, existing.id),
            )
            row = self._conn.execute(
                "SELECT * FROM bindings WHERE id = ?", (existing.id,)
            ).fetchone()
            return self._row_to_binding(row)

    def archive_binding_by_endpoint(
        self, channel: str, chat_id: str | int, thread_id: int
    ) -> int:
        now = time.time()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE bindings SET active = 0, updated_at = ? "
                "WHERE channel = ? AND chat_id = ? AND thread_id = ? AND active = 1",
                (now, channel, str(chat_id), int(thread_id)),
            )
            return int(cur.rowcount or 0)

    def log_message(
        self,
        binding_id: int,
        direction: str,
        origin: str,
        external_message_id: str | None = None,
        agy_step_index: int | None = None,
        content_preview: str = "",
        attachments: list[dict] | None = None,
    ) -> None:
        preview_cap = 2000 if origin in ("watcher_brief", "watcher_synthesis") else 500
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO message_log "
                "(binding_id, direction, origin, external_message_id, agy_step_index, content_preview, attachments_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    binding_id,
                    direction,
                    origin,
                    external_message_id,
                    agy_step_index,
                    content_preview[:preview_cap],
                    json.dumps(attachments or []),
                    time.time(),
                ),
            )

    def get_recent_watcher_briefs_since_last_inbound(
        self,
        binding_id: int,
        *,
        max_briefs: int = 5,
        max_total_chars: int = 4000,
    ) -> list[dict[str, Any]]:
        """Return delivered watcher/synthesis briefs posted after the last user inbound turn.

        Ordered chronologically (oldest -> newest), bounded by `max_briefs` and `max_total_chars`.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(id) AS last_in_id FROM message_log "
                "WHERE binding_id = ? AND direction = 'in'",
                (binding_id,),
            ).fetchone()
            last_in_id = int(row["last_in_id"]) if (row and row["last_in_id"] is not None) else 0
            rows = self._conn.execute(
                "SELECT id, origin, content_preview, created_at FROM message_log "
                "WHERE binding_id = ? AND direction = 'out' "
                "AND origin IN ('watcher_brief', 'watcher_synthesis') "
                "AND id > ? "
                "ORDER BY id DESC LIMIT ?",
                (binding_id, last_in_id, max(1, int(max_briefs))),
            ).fetchall()

        selected: list[dict[str, Any]] = []
        total = 0
        for r in rows:
            txt = str(r["content_preview"] or "").strip()
            if not txt:
                continue
            remaining = max_total_chars - total
            if remaining <= 0:
                break
            if len(txt) > remaining:
                txt = txt[: max(0, remaining - 3)] + "..."
            selected.append(
                {
                    "id": int(r["id"]),
                    "origin": str(r["origin"]),
                    "text": txt,
                    "created_at": float(r["created_at"]),
                }
            )
            total += len(txt)
        selected.reverse()
        return selected
