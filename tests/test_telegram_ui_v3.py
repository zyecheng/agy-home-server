# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 1 Offline Suite: Telegram UI Adapter, Alpha DM/Forum Topics, PR Merge Cards, and Approvals."""

from __future__ import annotations

import dataclasses
import os
import tempfile
import threading
import unittest
from pathlib import Path

from server.core.api import CoreApiServer
from server.core.config import post_bridge_ipc
from server.core.db import MissionStore
from server.core.git_ops import _rmtree_force, apply_staged_ops_and_commit
from server.core.missions import init_mission, load_mission, mission_repo_dir
from server.core.scheduler import MissionScheduler
from server.ui.telegram import TelegramAdapter
from server.utils.agy_runner import AgyRunner
from tests.fake_agy_v3 import make_fake_agy_bin
from tests.mock_telegram import MockTelegramServer
from tests.test_helpers_v3 import make_test_config

OWNER_UID = 111
DM_CHAT_ID = 111
FORUM_CHAT_ID = -100777888


class TestTelegramAdapterV3(unittest.TestCase):
    def setUp(self) -> None:
        self._td_path = Path(tempfile.mkdtemp())
        self.fake_bin = make_fake_agy_bin(self._td_path)
        self.mock_tg = MockTelegramServer(expected_token="99999:mock-token")
        base_cfg = make_test_config(self._td_path, agy_bin=self.fake_bin)
        self.config = dataclasses.replace(
            base_cfg,
            telegram_bot_token="99999:mock-token",
            telegram_api_base_url=self.mock_tg.base_url,
            allowed_user_ids=frozenset({OWNER_UID}),
            allowed_chat_ids=frozenset({DM_CHAT_ID, FORUM_CHAT_ID}),
            watcher_forum_chat_id=FORUM_CHAT_ID,
            approval_timeout_seconds=1.5,
        )
        self.config.effective_alpha_dir.mkdir(parents=True, exist_ok=True)
        self.store = MissionStore(self.config.db_path)
        self.runner = AgyRunner(self.config)
        self.scheduler = MissionScheduler(self.config, self.store, self.runner)
        self.tg = TelegramAdapter(
            self.config,
            self.store,
            self.scheduler,
            self.runner,
            poll_timeout_seconds=1,
        )
        self.api = CoreApiServer(
            self.config,
            self.scheduler,
            approval_handler=self.tg.handle_approval_request,
        )
        self.api_host, self.api_port = self.api.start()
        self.tg.start()
        self._old_scen = os.environ.get("FAKE_AGY_SCENARIO")
        os.environ["FAKE_AGY_SCENARIO"] = "benign"

    def tearDown(self) -> None:
        self.tg.stop(wait=True)
        self.api.stop()
        self.scheduler.stop(wait=True)
        self.store.close()
        self.mock_tg.close()
        if self._old_scen is None:
            os.environ.pop("FAKE_AGY_SCENARIO", None)
        else:
            os.environ["FAKE_AGY_SCENARIO"] = self._old_scen
        _rmtree_force(self._td_path)

    def test_dm_alpha_chat_auth_commands_new_and_attachments(self) -> None:
        init_mission(self.config.missions_dir, "piano-mv", title="Piano MV", trigger="manual")

        # 1. Unauthorized user is strictly ignored
        self.mock_tg.push_message(chat_id=999999, user_id=999999, text="/missions")
        self.mock_tg.push_message(chat_id=DM_CHAT_ID, user_id=OWNER_UID, text="/missions")
        self.assertTrue(
            self.mock_tg.wait_for(lambda: any("piano-mv" in m["text"] for m in self.mock_tg.sent_messages), timeout=8)
        )
        self.assertFalse(any(m["chat_id"] == 999999 for m in self.mock_tg.sent_messages))

        # 2. Slash /pause and /resume work at 0 LLM tokens
        self.mock_tg.push_message(chat_id=DM_CHAT_ID, user_id=OWNER_UID, text="/pause piano-mv")
        self.assertTrue(
            self.mock_tg.wait_for(lambda: any("Paused" in m["text"] for m in self.mock_tg.sent_messages), timeout=8)
        )
        self.assertEqual(load_mission(self.config.missions_dir, "piano-mv")["status"], "paused")

        self.mock_tg.push_message(chat_id=DM_CHAT_ID, user_id=OWNER_UID, text="/resume piano-mv")
        self.assertTrue(
            self.mock_tg.wait_for(lambda: any("Resumed" in m["text"] for m in self.mock_tg.sent_messages), timeout=8)
        )
        self.assertEqual(load_mission(self.config.missions_dir, "piano-mv")["status"], "active")

        # 3. Normal DM chat runs Alpha inside ~/alpha/ (outside ~/missions/) & persists conversation_id
        self.mock_tg.push_message(chat_id=DM_CHAT_ID, user_id=OWNER_UID, text="How are my missions?")
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any("Alpha reply from cwd=alpha" in m["text"] for m in self.mock_tg.sent_messages),
                timeout=10,
            )
        )
        dm_binding = self.store.get_binding_by_endpoint(channel="telegram", chat_id=str(DM_CHAT_ID), thread_id=0)
        assert dm_binding is not None
        self.assertTrue(dm_binding.agy_conversation_id)

        # 4. /new resets the DM conversation cleanly
        self.mock_tg.push_message(chat_id=DM_CHAT_ID, user_id=OWNER_UID, text="/new")
        self.assertTrue(
            self.mock_tg.wait_for(lambda: any("fresh conversation" in m["text"].lower() for m in self.mock_tg.sent_messages), timeout=8)
        )
        dm_after = self.store.get_binding_by_id(dm_binding.id)
        assert dm_after is not None
        self.assertIsNone(dm_after.agy_conversation_id)

        # 5. Inbound attachment is staged safely under ~/alpha/inbox/
        self.mock_tg.register_file("file-doc-1", "docs/notes.txt", b"hello attachment")
        self.mock_tg.push_raw_message(
            {
                "from": {"id": OWNER_UID, "is_bot": False, "first_name": "owner"},
                "chat": {"id": DM_CHAT_ID, "type": "private"},
                "caption": "Check this file",
                "document": {"file_id": "file-doc-1", "file_name": "notes.txt", "mime_type": "text/plain", "file_size": 16},
            }
        )
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: len([m for m in self.mock_tg.sent_messages if "Alpha reply from cwd=alpha" in m["text"]]) >= 2,
                timeout=10,
            )
        )
        staged_files = list((self.config.effective_alpha_dir / "inbox").rglob("*notes.txt"))
        self.assertEqual(len(staged_files), 1)
        self.assertEqual(staged_files[0].read_bytes(), b"hello attachment")

    def test_forum_topic_notifications_quiet_silence_pr_merge_card_and_overseer(self) -> None:
        init_mission(self.config.missions_dir, "ai-news", title="AI News Monitor", trigger="manual")

        # 1. Quiet/skipped run via check_due.py exit 10 -> ZERO Telegram messages!
        ws = mission_repo_dir(self.config.missions_dir, "ai-news", "workspace")
        apply_staged_ops_and_commit(
            ws,
            [{"rel_path": "scripts/check_due.py", "action": "upsert", "is_executable": False}],
            inline_payloads={"scripts/check_due.py": b"import sys\nsys.exit(10)\n"},
            commit_message="Add quiet check_due",
        )
        out_skip = self.scheduler.run_mission_sync("ai-news", trigger_kind="schedule", force=False)
        self.assertEqual(out_skip.status, "skipped")
        self.assertEqual(len(self.mock_tg.sent_messages), 0)
        self.assertEqual(len(self.mock_tg.created_topics), 0)

        # 2. Run with output auto-merge + workspace pending merge -> auto-creates Forum Topic & pushes both!
        os.environ["FAKE_AGY_SCENARIO"] = "with_workspace_edit"
        out_run = self.scheduler.run_mission_sync("ai-news", trigger_kind="manual", force=True)
        self.assertEqual(out_run.status, "succeeded")
        self.assertEqual(len(out_run.pending_merges), 1)
        pm = out_run.pending_merges[0]

        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any("Merge Approval Required" in m["text"] for m in self.mock_tg.sent_messages),
                timeout=10,
            )
        )
        self.assertEqual(len(self.mock_tg.created_topics), 1)
        topic_tid = self.mock_tg.created_topics[0]["message_thread_id"]
        # Output notification ALSO arrived in that dedicated Forum Topic via Alpha Chinese briefing
        self.assertTrue(
            any(
                m["thread_id"] == topic_tid
                and "report.md" in m["text"]
                and "New output committed" not in m["text"]
                for m in self.mock_tg.sent_messages
            ),
            f"Expected Alpha Chinese briefing in topic {topic_tid}, got: {self.mock_tg.sent_messages}",
        )

        # 3. Click inline [Merge] button -> commits workspace/sources.md and edits PR card in place!
        pr_card = next(m for m in self.mock_tg.sent_messages if "Merge Approval Required" in m["text"])
        merge_cb = pr_card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(merge_cb, f"mg:{pm.nonce}")

        self.mock_tg.push_callback_query(
            chat_id=FORUM_CHAT_ID,
            data=merge_cb,
            user_id=OWNER_UID,
            message_id=pr_card["message_id"],
        )
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any("Merged ai-news/workspace" in e["text"] for e in self.mock_tg.edited_messages),
                timeout=8,
            )
        )
        self.assertIn("example.com/feed.xml", (ws / "sources.md").read_text(encoding="utf-8"))

        # 4. Replying in the Mission Forum Topic routes to a mission-tagged Alpha turn with Option-2 briefing memory
        self.mock_tg.push_message(
            chat_id=FORUM_CHAT_ID,
            user_id=OWNER_UID,
            chat_type="supergroup",
            thread_id=topic_tid,
            text="Summarize latest update",
        )
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any(
                    m["thread_id"] == topic_tid
                    and "Alpha reply from cwd=alpha" in m["text"]
                    and "has_last_briefing=1" in m["text"]
                    for m in self.mock_tg.sent_messages
                ),
                timeout=10,
            )
        )

        # 5. Failure triggers Overseer alert in the mission's Forum Topic
        os.environ["FAKE_AGY_SCENARIO"] = "worker_error"
        self.scheduler.run_mission_sync("ai-news", trigger_kind="manual", force=True)
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any(m["thread_id"] == topic_tid and "Overseer Diagnosis" in m["text"] for m in self.mock_tg.sent_messages),
                timeout=10,
            )
        )

    def test_interactive_post_approve_buttons_allow_deny_and_timeout_fail_closed(self) -> None:
        dm_binding = self.store.get_or_create_binding(
            channel="telegram", chat_id=str(DM_CHAT_ID), thread_id=0
        )

        # 1. Approve button -> auto_approve
        self.mock_tg.set_approval_policy(lambda _rec: ("approve", 0.05, OWNER_UID))
        code, resp = post_bridge_ipc(
            self.api_host,
            self.api_port,
            self.config.ipc_token_path,
            "/approve",
            {
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "python3 -m server.cli list"},
                "binding_id": str(dm_binding.id),
            },
            timeout=10,
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["decision"], "auto_approve")

        # 2. Deny button -> deny
        self.mock_tg.set_approval_policy(lambda _rec: ("deny", 0.05, OWNER_UID))
        code2, resp2 = post_bridge_ipc(
            self.api_host,
            self.api_port,
            self.config.ipc_token_path,
            "/approve",
            {
                "tool_name": "run_command",
                "tool_input": {"CommandLine": "rm -rf /"},
                "binding_id": str(dm_binding.id),
            },
            timeout=10,
        )
        self.assertEqual(code2, 200)
        self.assertEqual(resp2["decision"], "deny")

        # 3. No click (timeout) -> fail-closed deny
        self.mock_tg.set_approval_policy(lambda _rec: ("ignore", 0.0, OWNER_UID))
        code3, resp3 = post_bridge_ipc(
            self.api_host,
            self.api_port,
            self.config.ipc_token_path,
            "/approve",
            {
                "tool_name": "write_file",
                "tool_input": {"Path": "/tmp/x.txt", "Content": "hi"},
                "binding_id": str(dm_binding.id),
            },
            timeout=10,
        )
        self.assertEqual(code3, 200)
        self.assertEqual(resp3["decision"], "deny")

    def test_alpha_output_briefing_memory_continuity_and_fallback(self) -> None:
        init_mission(self.config.missions_dir, "brief-test", title="Briefing Test", trigger="manual")

        # 1. Two consecutive auto-merged runs BEFORE user replies -> BOTH briefings queued chronologically!
        os.environ["FAKE_AGY_SCENARIO"] = "benign"
        out1 = self.scheduler.run_mission_sync("brief-test", trigger_kind="manual", force=True)
        self.assertEqual(out1.status, "succeeded")
        self.assertIn("output", out1.auto_merged)

        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: len([m for m in self.mock_tg.sent_messages if "report.md" in m["text"]]) >= 1,
                timeout=10,
            )
        )
        topic_tid = self.mock_tg.created_topics[0]["message_thread_id"]
        out_dir = mission_repo_dir(self.config.missions_dir, "brief-test", "output")
        apply_staged_ops_and_commit(
            out_dir,
            [{"rel_path": "report.md", "action": "upsert", "is_executable": False}],
            inline_payloads={"report.md": b"# Intermediate\nchange between run 1 and run 2\n"},
            commit_message="Modify report so run 2 produces a second output commit",
        )
        out2_run = self.scheduler.run_mission_sync("brief-test", trigger_kind="manual", force=True)
        self.assertEqual(out2_run.status, "succeeded")
        self.assertIn("output", out2_run.auto_merged)
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: len([m for m in self.mock_tg.sent_messages if "report.md" in m["text"]]) >= 2,
                timeout=10,
            )
        )

        binding = self.store.get_binding_for_mission("brief-test")
        assert binding is not None
        self.assertIn("report.md", binding.last_briefing_text)
        self.assertEqual(binding.last_briefing_sha, out2_run.auto_merged["output"])
        self.assertFalse(binding.last_briefing_delivered)
        queued, omitted = self.store.list_undelivered_briefings(binding.id)
        self.assertEqual(omitted, 0)
        self.assertEqual(len(queued), 2)
        self.assertEqual(queued[0].commit_sha, out1.auto_merged["output"])
        self.assertEqual(queued[1].commit_sha, out2_run.auto_merged["output"])

        # 2. First interactive reply receives ALL 2 undelivered briefings once and marks both delivered
        self.mock_tg.push_message(
            chat_id=FORUM_CHAT_ID,
            user_id=OWNER_UID,
            chat_type="supergroup",
            thread_id=topic_tid,
            text="展开说说第一条报告",
        )
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any(
                    m["thread_id"] == topic_tid
                    and "Alpha reply from cwd=alpha" in m["text"]
                    and "has_last_briefing=1" in m["text"]
                    and "briefing_count=2" in m["text"]
                    for m in self.mock_tg.sent_messages
                ),
                timeout=10,
            )
        )
        binding_after = self.store.get_binding_by_id(binding.id)
        assert binding_after is not None
        self.assertTrue(binding_after.last_briefing_delivered)
        queued_after, _ = self.store.list_undelivered_briefings(binding.id)
        self.assertEqual(len(queued_after), 0)

        # Race-safety check: marking up_to_id leaves any newer briefing undelivered
        b_early = self.store.record_binding_briefing(binding.id, text="Early briefing", commit_sha="1111111")
        b_late = self.store.record_binding_briefing(binding.id, text="Late briefing", commit_sha="2222222")
        self.store.mark_briefings_delivered(binding.id, up_to_id=b_early)
        rem, _ = self.store.list_undelivered_briefings(binding.id)
        self.assertEqual([b.id for b in rem], [b_late])
        self.store.mark_briefings_delivered(binding.id, up_to_id=b_late)

        # 3. Second interactive reply does NOT duplicate [last_briefing_sent]
        self.mock_tg.push_message(
            chat_id=FORUM_CHAT_ID,
            user_id=OWNER_UID,
            chat_type="supergroup",
            thread_id=topic_tid,
            text="还有别的吗",
        )
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: len(
                    [
                        m
                        for m in self.mock_tg.sent_messages
                        if m["thread_id"] == topic_tid and "Alpha reply from cwd=alpha" in m["text"]
                    ]
                )
                >= 2,
                timeout=10,
            )
        )
        alpha_replies = [
            m["text"]
            for m in self.mock_tg.sent_messages
            if m["thread_id"] == topic_tid and "Alpha reply from cwd=alpha" in m["text"]
        ]
        self.assertNotIn("has_last_briefing=1", alpha_replies[-1])

        # 4. /new re-arms the stored briefing so the fresh conversation retains continuity
        self.mock_tg.push_message(
            chat_id=FORUM_CHAT_ID,
            user_id=OWNER_UID,
            chat_type="supergroup",
            thread_id=topic_tid,
            text="/new",
        )
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any(
                    m["thread_id"] == topic_tid and "fresh conversation" in m["text"].lower()
                    for m in self.mock_tg.sent_messages
                ),
                timeout=8,
            )
        )
        binding_reset = self.store.get_binding_by_id(binding.id)
        assert binding_reset is not None
        self.assertIsNone(binding_reset.agy_conversation_id)
        self.assertFalse(binding_reset.last_briefing_delivered)

        # 5. Briefing LLM failure gracefully falls back to raw summary (never drops the notification!)
        out_dir = mission_repo_dir(self.config.missions_dir, "brief-test", "output")
        apply_staged_ops_and_commit(
            out_dir,
            [{"rel_path": "report.md", "action": "upsert", "is_executable": False}],
            inline_payloads={"report.md": b"# Previous\nold content\n"},
            commit_message="Reset report so next run produces a diff",
        )
        os.environ["FAKE_AGY_SCENARIO"] = "briefing_error"
        out2 = self.scheduler.run_mission_sync("brief-test", trigger_kind="manual", force=True)
        self.assertEqual(out2.status, "succeeded")
        self.assertIn("output", out2.auto_merged)
        self.assertTrue(
            self.mock_tg.wait_for(
                lambda: any(
                    m["thread_id"] == topic_tid and "New output committed" in m["text"]
                    for m in self.mock_tg.sent_messages
                ),
                timeout=10,
            )
        )


if __name__ == "__main__":
    unittest.main()
