# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Single-daemon Telegram UI Adapter for Autonomous Missions v3.

Architecture:
  - Runs strictly inside the single `server.cli serve` process alongside MissionScheduler + CoreApiServer.
  - Dedicated Alpha Chief-of-Staff workspace (`~/alpha/`, outside `~/missions/`) with `--add-dir ~/missions`.
  - Dedicated 1:1 DM conversation (`thread_id=0`) + dedicated per-mission Forum Topic conversation
    (when `WATCHER_FORUM_CHAT_ID` is configured) for notifications, `[Merge]`/`[Discard]` PR cards,
    On-Failure Overseer alerts, and lightweight mission discussion.
  - Interactive mutating tools in Alpha turns route through `POST /approve` -> `ApprovalManager`
    (`[Approve]` / `[Deny]` inline buttons, fail-closed on timeout).
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core.briefing import compose_alpha_output_briefing
from ..core.config import ServerConfig
from ..core.db import LiaisonBinding, LiaisonBriefing, MissionStore, PendingMerge
from ..core.missions import list_missions, load_mission
from ..core.scheduler import MissionScheduler
from ..utils.agy_runner import AgyRunner, format_channel_envelope
from ..utils.approvals import ApprovalManager
from ..utils.attachments import extract_telegram_media, prune_inbox, stage_telegram_media
from ..utils.telegram_client import FileTooLargeError, TelegramClient

log = logging.getLogger("agy-missions.telegram")

V3_BOT_COMMANDS: list[dict[str, str]] = [
    {"command": "missions", "description": "List all missions and status"},
    {"command": "status", "description": "Show mission status & recent runs"},
    {"command": "run", "description": "Trigger a mission run now"},
    {"command": "merges", "description": "List staged pending merges"},
    {"command": "pause", "description": "Pause a mission"},
    {"command": "resume", "description": "Resume/activate a mission"},
    {"command": "new", "description": "Start a fresh conversation in this chat/topic"},
    {"command": "compact", "description": "Compact current conversation context"},
    {"command": "help", "description": "Show available commands"},
]

_INLINE_DIFF_PREVIEW_CHARS = 1200


class TelegramAdapter:
    """Event-driven Telegram UI Adapter + Alpha Chief-of-Staff conversation controller."""

    def __init__(
        self,
        config: ServerConfig,
        store: MissionStore,
        scheduler: MissionScheduler,
        runner: AgyRunner,
        *,
        telegram: TelegramClient | None = None,
        approvals: ApprovalManager | None = None,
        poll_timeout_seconds: int = 30,
    ) -> None:
        self.config = config
        self.store = store
        self.scheduler = scheduler
        self.runner = runner
        self.telegram = telegram or TelegramClient(
            config.telegram_bot_token,
            max_inline_chars=config.max_inline_chars,
            api_base_url=config.telegram_api_base_url,
        )
        self.approvals = approvals or ApprovalManager(
            self.telegram,
            timeout_seconds=config.approval_timeout_seconds,
        )
        self.poll_timeout_seconds = max(1, int(poll_timeout_seconds))

        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._event_thread: threading.Thread | None = None
        self._event_queue: queue.Queue[dict[str, Any]] | None = None
        self._turn_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tg-alpha-turn")

        self._locks_guard = threading.Lock()
        self._binding_locks: dict[int, threading.Lock] = {}
        self._topic_cache: dict[str, tuple[str, int]] = {}  # mission_id -> (chat_id, thread_id)

    def _get_binding_lock(self, binding_id: int) -> threading.Lock:
        with self._locks_guard:
            lock = self._binding_locks.get(binding_id)
            if lock is None:
                lock = threading.Lock()
                self._binding_locks[binding_id] = lock
            return lock

    # ------------------------------------------------------------------
    # Authorization (Fail-Closed)
    # ------------------------------------------------------------------

    def _is_authorized(self, *, user_id: int | None, chat_id: int | None) -> bool:
        if not self.config.allowed_user_ids and not self.config.allowed_chat_ids:
            return False
        if self.config.allowed_user_ids:
            if user_id is None or int(user_id) not in self.config.allowed_user_ids:
                return False
        if self.config.allowed_chat_ids:
            allowed_chats = set(self.config.allowed_chat_ids)
            if self.config.watcher_forum_chat_id is not None:
                allowed_chats.add(int(self.config.watcher_forum_chat_id))
            if chat_id is None or int(chat_id) not in allowed_chats:
                return False
        return True

    # ------------------------------------------------------------------
    # Mission Forum Topic Routing
    # ------------------------------------------------------------------

    def _resolve_dm_fallback(self) -> tuple[str, int] | None:
        primary = self.store.get_primary_dm_binding("telegram")
        if primary is not None:
            return str(primary.chat_id), 0
        if self.config.allowed_chat_ids:
            return str(sorted(self.config.allowed_chat_ids)[0]), 0
        if self.config.allowed_user_ids:
            return str(sorted(self.config.allowed_user_ids)[0]), 0
        return None

    def ensure_mission_topic(self, mission_id: str) -> tuple[str, int] | None:
        """Return `(chat_id, thread_id)` for a mission's dedicated Forum Topic (or DM fallback)."""
        existing = self.store.get_binding_for_mission(mission_id)
        if existing is not None and existing.channel == "telegram":
            target = (str(existing.chat_id), int(existing.thread_id))
            with self._locks_guard:
                self._topic_cache[mission_id] = target
            return target

        if self.config.watcher_forum_chat_id is not None and self.telegram.configured:
            forum_chat = str(self.config.watcher_forum_chat_id)
            mission = load_mission(self.config.missions_dir, mission_id)
            topic_title = str((mission or {}).get("title") or mission_id)[:128]
            try:
                res = self.telegram.create_forum_topic(forum_chat, topic_title)
                thread_id = int(((res.get("result") or {}).get("message_thread_id")) or 0)
                if thread_id > 0:
                    self.store.get_or_create_binding(
                        channel="telegram",
                        chat_id=forum_chat,
                        thread_id=thread_id,
                        mission_id=mission_id,
                        topic_name=topic_title,
                    )
                    target = (forum_chat, thread_id)
                    with self._locks_guard:
                        self._topic_cache[mission_id] = target
                    return target
            except Exception as exc:
                log.warning("Could not create Telegram Forum Topic for %s: %s", mission_id, exc)

        return self._resolve_dm_fallback()

    # ------------------------------------------------------------------
    # EventBus Push Notifications (Noise-Controlled)
    # ------------------------------------------------------------------

    def handle_event(self, event: dict[str, Any]) -> None:
        """Process one MissionScheduler EventBus notification."""
        if not self.telegram.configured:
            return
        etype = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}

        if etype == "run_finished":
            self._push_run_finished(data)
        elif etype == "merge_pending":
            self._push_merge_pending(data)
        elif etype == "mission_deleted":
            mid = str(data.get("mission_id") or "")
            with self._locks_guard:
                cached = self._topic_cache.pop(mid, None)
            if cached and cached[1] > 1:
                try:
                    self.telegram.close_forum_topic(cached[0], cached[1])
                except Exception as exc:
                    log.debug("Could not close forum topic for deleted mission %s: %s", mid, exc)

    def _push_run_finished(self, data: dict[str, Any]) -> None:
        mid = str(data.get("mission_id") or "")
        status = str(data.get("status") or "")
        if not mid or status == "skipped":
            return  # 0-LLM skipped runs stay completely silent

        auto_merged = data.get("auto_merged") if isinstance(data.get("auto_merged"), dict) else {}
        rejected = data.get("rejected_repos") if isinstance(data.get("rejected_repos"), dict) else {}
        pending_ids = data.get("pending_merge_ids") or []

        # Quiet run: only state/ auto-merged, no output change, no rejection, no pending merges -> SILENT
        if (
            status == "succeeded"
            and "output" not in auto_merged
            and not rejected
            and not pending_ids
        ):
            return

        target = self.ensure_mission_topic(mid)
        if target is None:
            return
        chat_id, thread_id = target

        if status in ("failed", "timeout"):
            err = str(data.get("error") or status)
            report = str(data.get("overseer_report") or "").strip()
            lines = [f"**[{mid}] Run {status}**", f"Error: `{err[:400]}`"]
            if report:
                lines.extend(["", "**Overseer Diagnosis:**", report])
            self.telegram.send_text_or_markdown_file(
                chat_id,
                "\n".join(lines),
                thread_id=thread_id,
                disable_web_page_preview=True,
                filename_prefix=f"overseer-{mid}",
            )
            return

        parts: list[str] = []
        briefing_text: str | None = None
        output_sha = str(auto_merged.get("output") or "")
        if "output" in auto_merged:
            sha = output_sha[:7]
            summary = str(data.get("summary") or "").strip()
            briefing_text = compose_alpha_output_briefing(
                self.config,
                self.runner,
                mission_id=mid,
                commit_sha=output_sha,
                raw_summary=summary,
                rejected_repos=rejected or None,
            )
            if briefing_text:
                parts.append(briefing_text)
            else:
                # Fail-safe fallback if briefing LLM failed or timed out
                parts.append(f"**[{mid}] New output committed (`{sha}`)**")
                if summary:
                    parts.append(summary)
                if rejected:
                    rej_lines = [f"**[{mid}] Scrutinizer rejected changes:**"]
                    for repo, findings in rejected.items():
                        joined = "; ".join(str(x) for x in (findings or [])[:5])
                        rej_lines.append(f"- `{repo}/`: {joined or 'rejected'}")
                    parts.append("\n".join(rej_lines))
        elif rejected:
            rej_lines = [f"**[{mid}] Scrutinizer rejected changes:**"]
            for repo, findings in rejected.items():
                joined = "; ".join(str(x) for x in (findings or [])[:5])
                rej_lines.append(f"- `{repo}/`: {joined or 'rejected'}")
            parts.append("\n".join(rej_lines))

        if parts:
            delivered_text = "\n\n".join(parts)
            # Option 2 seamless memory: persist BEFORE sending so immediate user replies see it race-free
            binding = self.store.get_binding_by_endpoint(
                channel="telegram", chat_id=chat_id, thread_id=thread_id
            )
            if binding is not None:
                self.store.record_binding_briefing(
                    binding.id,
                    text=delivered_text,
                    commit_sha=output_sha,
                )
            self.telegram.send_text_or_markdown_file(
                chat_id,
                delivered_text,
                thread_id=thread_id,
                disable_web_page_preview=True,
                filename_prefix=f"update-{mid}",
            )

    def _push_merge_pending(self, data: dict[str, Any]) -> None:
        merge_id = str(data.get("merge_id") or "")
        pm = self.store.get_pending_merge(merge_id)
        if pm is None or pm.status != "pending":
            return
        target = self.ensure_mission_topic(pm.mission_id)
        if target is None:
            return
        chat_id, thread_id = target

        # Attach full diff as .diff file if longer than inline preview cap so nothing is ever hidden
        if len(pm.diff_text) > _INLINE_DIFF_PREVIEW_CHARS:
            try:
                self.telegram.send_document(
                    chat_id,
                    filename=f"{pm.mission_id}-{pm.repo_name}-{pm.merge_id}.diff",
                    content=pm.diff_text.encode("utf-8", errors="replace"),
                    caption=f"Full diff for {pm.mission_id}/{pm.repo_name} ({pm.merge_id})",
                    thread_id=thread_id,
                )
            except Exception as exc:
                log.warning("Failed attaching full diff for %s: %s", pm.merge_id, exc)

        card = self._format_merge_card(pm)
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "Merge", "callback_data": f"mg:{pm.nonce}"},
                    {"text": "Discard", "callback_data": f"ds:{pm.nonce}"},
                ]
            ]
        }
        try:
            self.telegram.send_message(
                chat_id,
                card,
                thread_id=thread_id,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except Exception as exc:
            log.warning("Failed sending merge PR card for %s: %s", pm.merge_id, exc)

    @staticmethod
    def _format_merge_card(pm: PendingMerge) -> str:
        lines = [
            f"Merge Approval Required: {pm.mission_id}/{pm.repo_name}",
            f"ID: {pm.merge_id} | Risk: {pm.risk_level} | Verdict: {pm.verdict}",
        ]
        if pm.summary:
            lines.append(f"Summary: {pm.summary[:500]}")
        if pm.findings:
            lines.append("Findings:")
            for f in pm.findings[:5]:
                lines.append(f"- {f[:200]}")
        preview = (pm.diff_text or "").strip()
        if preview:
            if len(preview) > _INLINE_DIFF_PREVIEW_CHARS:
                preview = preview[:_INLINE_DIFF_PREVIEW_CHARS] + "\n... (full .diff attached above)"
            lines.extend(["", preview])
        return "\n".join(lines)[:3900]

    # ------------------------------------------------------------------
    # Interactive Tool Approval Handler (CoreApiServer POST /approve)
    # ------------------------------------------------------------------

    def handle_approval_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Bridge hook_approve.py `POST /approve` directly into Telegram `[Approve]`/`[Deny]` buttons."""
        raw_bid = str(payload.get("binding_id") or "").strip()
        if not raw_bid.isdigit():
            return {"decision": "deny", "reason": "missing or invalid binding_id (fail-closed)"}
        binding = self.store.get_binding_by_id(int(raw_bid))
        if binding is None or binding.channel != "telegram":
            return {"decision": "deny", "reason": "unknown Telegram binding for approval (fail-closed)"}

        tool_name = str(payload.get("tool_name") or "tool")
        tool_args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        return self.approvals.request_approval(
            chat_id=binding.chat_id,
            thread_id=binding.thread_id,
            tool_name=tool_name,
            tool_args=tool_args,
        )

    # ------------------------------------------------------------------
    # Inbound Update Processing (Commands, Callbacks, Alpha Chat)
    # ------------------------------------------------------------------

    def handle_update(self, update: dict[str, Any]) -> None:
        if not isinstance(update, dict):
            return
        if isinstance(update.get("callback_query"), dict):
            self._handle_callback_query(update["callback_query"])
            return
        if isinstance(update.get("message"), dict):
            self._handle_message(update["message"])

    def _handle_callback_query(self, cb: dict[str, Any]) -> None:
        cb_id = str(cb.get("id") or "")
        data = str(cb.get("data") or "")
        from_user = cb.get("from") if isinstance(cb.get("from"), dict) else {}
        user_id = from_user.get("id")
        msg = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        chat_id = chat.get("id")
        message_id = msg.get("message_id")

        if not self._is_authorized(user_id=user_id, chat_id=chat_id):
            if cb_id:
                try:
                    self.telegram.answer_callback_query(cb_id, text="Unauthorized.")
                except Exception:
                    pass
            return

        if ":" not in data:
            return
        prefix, nonce = data.split(":", 1)

        # 1. Interactive PreToolUse approval buttons (`ap:<nonce>` / `dn:<nonce>`)
        if prefix in ("ap", "dn"):
            self.approvals.resolve_callback(
                chat_id=str(chat_id),
                callback_query_id=cb_id,
                callback_data=data,
                message_id=int(message_id) if message_id is not None else None,
            )
            return

        # 2. Staged Git PR merge buttons (`mg:<nonce>` / `ds:<nonce>`)
        if prefix in ("mg", "ds") and nonce:
            approve = prefix == "mg"
            try:
                res = self.scheduler.resolve_merge(
                    nonce, approve=approve, resolved_by=f"telegram:{user_id}"
                )
                status = res["status"]
                sha = str(res.get("commit_sha") or "")[:7]
                toast = f"Merged ({sha})" if approve else "Discarded"
                header = (
                    f"Merged {res['mission_id']}/{res['repo_name']} ({res['merge_id']}, commit {sha})"
                    if approve
                    else f"Discarded {res['mission_id']}/{res['repo_name']} ({res['merge_id']})"
                )
                if cb_id:
                    self.telegram.answer_callback_query(cb_id, text=toast)
                if chat_id is not None and message_id is not None:
                    try:
                        self.telegram.edit_message_text(str(chat_id), int(message_id), header)
                    except Exception:
                        pass
            except Exception as exc:
                if cb_id:
                    try:
                        self.telegram.answer_callback_query(cb_id, text=str(exc)[:190])
                    except Exception:
                        pass

    def _handle_message(self, msg: dict[str, Any]) -> None:
        from_user = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        if from_user.get("is_bot"):
            return
        user_id = from_user.get("id")
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        chat_id = chat.get("id")
        if chat_id is None or not self._is_authorized(user_id=user_id, chat_id=chat_id):
            return

        thread_id = int(msg.get("message_thread_id") or 0)
        chat_type = str(chat.get("type") or "")
        if chat_type == "private":
            thread_id = 0

        text = str(msg.get("text") or msg.get("caption") or "").strip()
        media_items, loc_note = extract_telegram_media(msg)
        if not text and not media_items and not loc_note:
            return

        binding = self.store.get_or_create_binding(
            channel="telegram",
            chat_id=str(chat_id),
            thread_id=thread_id,
        )

        # Handle slash commands immediately (0 LLM tokens)
        if text.startswith("/") and not media_items:
            handled = self._handle_command(binding, text)
            if handled:
                return

        sender_name = str(
            from_user.get("first_name") or from_user.get("username") or user_id or "user"
        ).strip()
        msg_id = str(msg.get("message_id") or "0")

        # Dispatch Alpha turn on background pool so polling & approval callbacks NEVER block!
        self._turn_pool.submit(
            self._run_alpha_turn,
            binding,
            text,
            sender_name,
            media_items,
            loc_note,
            msg_id,
        )

    def _handle_command(self, binding: LiaisonBinding, text: str) -> bool:
        parts = text.split()
        raw_cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1:]

        def _reply(body: str, *, markdown: bool = False) -> None:
            self.telegram.send_message(
                binding.chat_id,
                body,
                thread_id=binding.thread_id,
                disable_web_page_preview=True,
                markdown=markdown,
            )

        if raw_cmd in ("/start", "/help"):
            lines = [
                "Autonomous Missions v3 (Alpha Chief-of-Staff):",
                "/missions — list all missions",
                "/status [id] — mission details & recent runs",
                "/run [id] [--force] — trigger a mission now",
                "/merges [id] — list staged pending merges",
                "/pause [id] / /resume [id] — toggle mission schedule",
                "/new — start a fresh conversation in this chat/topic",
                "/compact — compact current conversation context",
            ]
            _reply("\n".join(lines))
            return True

        if raw_cmd == "/missions":
            missions = list_missions(self.config.missions_dir)
            if not missions:
                _reply("No missions configured yet.")
                return True
            lines = []
            for m in missions:
                st = self.store.get_schedule_state(m["id"])
                pms = self.store.list_pending_merges(mission_id=m["id"], status="pending")
                pm_tag = f" | {len(pms)} pending" if pms else ""
                lines.append(
                    f"- `{m['id']}` [{m['status']}] ({m['schedule']['trigger']}, last={st.last_status or '-'}){pm_tag}: {m['title']}"
                )
            _reply("\n".join(lines), markdown=True)
            return True

        if raw_cmd == "/merges":
            mid = args[0] if args else binding.mission_id
            pms = self.store.list_pending_merges(mission_id=mid, status="pending", limit=20)
            if not pms:
                _reply("No pending merges.")
                return True
            lines = [
                f"- `{pm.merge_id}` ({pm.mission_id}/{pm.repo_name}, risk={pm.risk_level}): {pm.summary[:120]}"
                for pm in pms
            ]
            _reply("\n".join(lines), markdown=True)
            return True

        if raw_cmd == "/new":
            self.store.set_binding_conversation(binding.id, None)
            _reply("Started a fresh conversation for this thread.")
            return True

        if raw_cmd == "/compact":
            fresh = self.store.get_binding_by_id(binding.id)
            if fresh is None or not fresh.agy_conversation_id:
                _reply("No active conversation to compact yet.")
                return True
            rc, out = self.runner.run_cli_slash(
                "/compact",
                conversation_id=fresh.agy_conversation_id,
                workspace_dir=self.config.effective_alpha_dir,
            )
            _reply(out[:1500] or f"/compact finished (rc={rc}).")
            return True

        # Mission-targeted commands: default to current Forum Topic's bound mission if omitted
        if raw_cmd in ("/status", "/run", "/pause", "/resume"):
            force = "--force" in args
            clean_args = [a for a in args if not a.startswith("-")]
            mid = clean_args[0] if clean_args else (binding.mission_id or "")
            if not mid:
                _reply(f"Usage: {raw_cmd} <mission_id>")
                return True
            try:
                if raw_cmd == "/status":
                    m = load_mission(self.config.missions_dir, mid)
                    if m is None:
                        _reply(f"Mission '{mid}' not found.")
                        return True
                    st = self.store.get_schedule_state(mid)
                    runs = self.store.list_runs(mid, limit=3)
                    pms = self.store.list_pending_merges(mission_id=mid, status="pending")
                    lines = [
                        f"**{m['id']}** — {m['title']}",
                        f"Status: `{m['status']}` | Trigger: `{m['schedule']['trigger']}` | Network: `{m['isolation']['network']}`",
                        f"Last status: `{st.last_status or '-'}` | Failures: `{st.consecutive_failures}` | Pending merges: `{len(pms)}`",
                    ]
                    for r in runs:
                        lines.append(f"- `{r.run_id}`: `{r.status}` ({(r.summary or r.error or '-')[:100]})")
                    _reply("\n".join(lines), markdown=True)
                elif raw_cmd == "/run":
                    queued = self.scheduler.trigger_run_async(mid, trigger_kind="manual", force=force or True)
                    _reply(
                        f"Triggered `{mid}` in background."
                        if queued
                        else f"Mission `{mid}` is already running.",
                        markdown=True,
                    )
                elif raw_cmd == "/pause":
                    self.scheduler.set_mission_status(mid, "paused")
                    _reply(f"Paused `{mid}`.", markdown=True)
                elif raw_cmd == "/resume":
                    self.scheduler.set_mission_status(mid, "active")
                    _reply(f"Resumed `{mid}`.", markdown=True)
            except Exception as exc:
                _reply(f"Error: {exc}")
            return True

        return False

    def _format_briefing_ts(self, ts: float) -> str:
        try:
            tz = ZoneInfo(self.config.timezone_name)
            return datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d %H:%M %Z")
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z")

    def _run_alpha_turn(
        self,
        binding: LiaisonBinding,
        text: str,
        sender_name: str,
        media_items: list[Any],
        loc_note: str,
        msg_id: str,
    ) -> None:
        lock = self._get_binding_lock(binding.id)
        with lock:
            # Re-read binding inside lock to pick up latest agy_conversation_id (or /new reset)
            fresh = self.store.get_binding_by_id(binding.id) or binding
            alpha_dir = self.config.effective_alpha_dir
            alpha_dir.mkdir(parents=True, exist_ok=True)
            self.config.missions_dir.mkdir(parents=True, exist_ok=True)

            # Stage inbound attachments safely under ~/alpha/inbox/<scope>/
            staged_paths: list[str] = []
            scope_name = f"m-{fresh.mission_id}" if fresh.mission_id else f"dm-{fresh.id}"
            for media in media_items:
                try:
                    staged = stage_telegram_media(
                        self.telegram,
                        media,
                        workspace_dir=alpha_dir,
                        scope_name=scope_name,
                        message_id=msg_id,
                    )
                    staged_paths.append(str(staged.path))
                except FileTooLargeError as exc:
                    self.telegram.send_message(
                        fresh.chat_id, f"Attachment skipped: {exc}", thread_id=fresh.thread_id
                    )
                except Exception as exc:
                    log.warning("Failed staging Telegram attachment: %s", exc)

            body_parts = [p for p in (text, loc_note) if p]
            combined_text = "\n".join(body_parts) or "(attachment)"
            ctx_blocks: list[str] = []
            if fresh.mission_id and not fresh.agy_conversation_id:
                ctx_blocks.append(
                    f"[context: dedicated Telegram topic for mission `{fresh.mission_id}`; "
                    f"files live at `{self.config.missions_dir / fresh.mission_id}`]"
                )
            injected_briefing_max_id: int | None = None
            undelivered, omitted_earlier = self.store.list_undelivered_briefings(fresh.id, limit=10)
            if undelivered:
                block_lines: list[str] = []
                omitted_note = (
                    f" | omitted_earlier: {omitted_earlier} (check output/ git log if needed)"
                    if omitted_earlier > 0
                    else ""
                )
                block_lines.append(
                    f"[last_briefing_sent | count: {len(undelivered)}{omitted_note}]"
                )
                # Keep total injected briefing context bounded while preserving newest briefings in full
                max_total_chars = 6000
                formatted_items: list[str] = []
                for idx, br in enumerate(undelivered, 1):
                    ts_str = self._format_briefing_ts(br.created_at)
                    sha_note = f" | commit: {br.commit_sha[:7]}" if br.commit_sha else ""
                    header = f"--- Briefing #{idx} | time: {ts_str}{sha_note} ---"
                    formatted_items.append(f"{header}\n{br.briefing_text}")
                # Trim oldest entries first only if total exceeds budget
                total_len = sum(len(x) for x in formatted_items)
                trimmed_count = 0
                while len(formatted_items) > 1 and total_len > max_total_chars:
                    removed = formatted_items.pop(0)
                    total_len -= len(removed)
                    trimmed_count += 1
                if trimmed_count > 0:
                    block_lines.append(
                        f"(+{trimmed_count} earlier briefing(s) truncated for context budget; check output/ git log if needed)"
                    )
                block_lines.extend(formatted_items)
                block_lines.append("[/last_briefing_sent]")
                ctx_blocks.append("\n".join(block_lines))
                injected_briefing_max_id = undelivered[-1].id
            initial_ctx = "\n".join(ctx_blocks)

            prompt = format_channel_envelope(
                "telegram",
                combined_text,
                topic_name=fresh.topic_name,
                sender=sender_name,
                attachments=staged_paths or None,
                mission_tag=fresh.mission_id or "",
                initial_context=initial_ctx,
                timezone_name=self.config.timezone_name,
            )

            # Keep Telegram's 5s "typing..." indicator alive throughout the entire turn
            typing_stop = threading.Event()

            def _typing_keepalive() -> None:
                while not typing_stop.is_set() and not self._stop_event.is_set():
                    self.telegram.send_typing(fresh.chat_id, fresh.thread_id)
                    typing_stop.wait(timeout=4.0)

            t_typing = threading.Thread(target=_typing_keepalive, name="tg-typing", daemon=True)
            t_typing.start()
            read_roots = os.pathsep.join(str(p) for p in self.config.effective_bridge_read_roots)
            try:
                res = self.runner.run_prompt(
                    prompt,
                    conversation_id=fresh.agy_conversation_id,
                    workspace_dir=alpha_dir,
                    add_dirs=[self.config.missions_dir],
                    sandbox=False,
                    timeout_seconds=min(self.config.agy_timeout_seconds, 600),
                    binding_id=fresh.id,
                    bridge_origin=True,
                    extra_env={
                        "AGY_BRIDGE_WORKSPACE": str(alpha_dir),
                        "AGY_BRIDGE_READ_ROOTS": read_roots,
                        "AGY_CREDENTIALS_DIR": str(self.config.effective_credentials_dir),
                    },
                )
            finally:
                typing_stop.set()
                t_typing.join(timeout=1.0)

            if res.conversation_id:
                self.store.set_binding_conversation(fresh.id, res.conversation_id)
            if res.status == "SUCCESS" and injected_briefing_max_id is not None:
                self.store.mark_briefings_delivered(fresh.id, up_to_id=injected_briefing_max_id)

            if res.status == "SUCCESS" and res.response:
                self.telegram.send_text_or_markdown_file(
                    fresh.chat_id,
                    res.response,
                    thread_id=fresh.thread_id,
                    disable_web_page_preview=True,
                )
            else:
                err_msg = res.error or f"Alpha turn failed (status={res.status})."
                self.telegram.send_message(
                    fresh.chat_id,
                    f"Error: {err_msg[:1000]}",
                    thread_id=fresh.thread_id,
                )

    # ------------------------------------------------------------------
    # Background Loops (Polling + EventBus Subscriber)
    # ------------------------------------------------------------------

    def _event_loop(self) -> None:
        assert self._event_queue is not None
        while not self._stop_event.is_set():
            try:
                ev = self._event_queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self.handle_event(ev)
            except Exception:
                log.exception("Error handling EventBus event in TelegramAdapter")

    def _poll_loop(self) -> None:
        raw_offset = self.store.get_kv("telegram_update_offset", "0")
        offset = int(raw_offset) if raw_offset.isdigit() else 0
        last_prune = 0.0
        log.info("Telegram polling started (offset=%d)", offset)

        while not self._stop_event.is_set():
            now = time.monotonic()
            if now - last_prune >= 3600.0:
                try:
                    prune_inbox(self.config.effective_alpha_dir)
                except Exception:
                    pass
                last_prune = now

            try:
                updates = self.telegram.get_updates(offset=offset, timeout=self.poll_timeout_seconds)
            except Exception as exc:
                if not self._stop_event.is_set():
                    log.warning("Telegram getUpdates error: %s", exc)
                    self._stop_event.wait(timeout=3.0)
                continue

            for upd in updates:
                uid = int(upd.get("update_id") or 0)
                if uid >= offset:
                    offset = uid + 1
                    self.store.set_kv("telegram_update_offset", str(offset))
                try:
                    self.handle_update(upd)
                except Exception:
                    log.exception("Unhandled error processing Telegram update %s", uid)

        log.info("Telegram polling stopped")

    def start(self) -> bool:
        """Start Telegram EventBus listener & polling loop if bot token is configured."""
        if not self.telegram.configured:
            log.info("Telegram bot token not configured; running in headless API-only mode.")
            return False

        self._stop_event.clear()
        try:
            self.telegram.set_my_commands(V3_BOT_COMMANDS)
        except Exception as exc:
            log.warning("Could not register Telegram bot commands: %s", exc)

        # Warm topic cache from active mission bindings
        for b in self.store.list_active_bindings(channel="telegram"):
            if b.mission_id:
                with self._locks_guard:
                    self._topic_cache[b.mission_id] = (str(b.chat_id), int(b.thread_id))

        self._event_queue = self.scheduler.events.subscribe()
        self._event_thread = threading.Thread(
            target=self._event_loop, name="tg-events", daemon=True
        )
        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="tg-poll", daemon=True
        )
        self._event_thread.start()
        self._poll_thread.start()
        return True

    def stop(self, *, wait: bool = True) -> None:
        self._stop_event.set()
        self.approvals.cancel_all()
        if self._event_queue is not None:
            self.scheduler.events.unsubscribe(self._event_queue)
            self._event_queue = None
        if self._event_thread is not None:
            self._event_thread.join(timeout=3.0)
            self._event_thread = None
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=3.0)
            self._poll_thread = None
        self._turn_pool.shutdown(wait=wait)
