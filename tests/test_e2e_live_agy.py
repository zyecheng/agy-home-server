# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 2: Automated E2E suite against the REAL `agy` CLI binary and real hooks.

Opt-in via `RUN_LIVE_AGY_E2E=1` so offline/CI unit runs consume zero LLM quota.
Runs a completely isolated `python3 -m server.bot` + temp SQLite DB + temp workspace
pointed at the local `MockTelegramServer` (never touches production DB or real Telegram).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.mock_telegram import MockTelegramServer
from tests.test_e2e_stress import BotProcessHarness

REPO_ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(
    os.environ.get("RUN_LIVE_AGY_E2E") == "1",
    "Set RUN_LIVE_AGY_E2E=1 on agy-staging to run live agy CLI automated E2E tests",
)
class Tier2LiveAgyE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self.agy_bin = Path(
            os.environ.get("AGY_BIN") or str(Path.home() / ".local/bin/agy")
        )
        if not self.agy_bin.exists():
            self.skipTest(f"Real agy binary not found at {self.agy_bin}")

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.tg = MockTelegramServer()

        self.bot = BotProcessHarness(
            root=self.root,
            mock_tg=self.tg,
            agy_bin=self.agy_bin,
            debounce_seconds=0.0,
            approval_timeout_seconds=60.0,
            extra_env={
                # Real agy writes transcripts to ~/.gemini/antigravity-cli/brain
                "AGY_BRAIN_DIR": str(Path.home() / ".gemini/antigravity-cli/brain"),
                "AGY_TIMEOUT_SECONDS": "120",
            },
        )
        # Copy real Alpha persona, real split skills, & real hooks.json (rewriting checkout path to REPO_ROOT)
        ws_agents = self.bot.workspace / ".agents"
        ws_agents.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "alpha-workspace" / "GEMINI.md", self.bot.workspace / "GEMINI.md")
        for skill_name in ("plan-research-dag", "manage-missions"):
            s_dir = ws_agents / "skills" / skill_name
            s_dir.mkdir(parents=True, exist_ok=True)
            skill_text = (
                REPO_ROOT / "alpha-workspace" / ".agents" / "skills" / skill_name / "SKILL.md"
            ).read_text(encoding="utf-8")
            (s_dir / "SKILL.md").write_text(
                skill_text.replace("/home/agy/agy-server", str(REPO_ROOT)),
                encoding="utf-8",
            )
        hooks_text = (REPO_ROOT / "alpha-workspace" / ".agents" / "hooks.json").read_text(
            encoding="utf-8"
        )
        (ws_agents / "hooks.json").write_text(
            hooks_text.replace("/home/agy/agy-server", str(REPO_ROOT)),
            encoding="utf-8",
        )
        self.bot.start(timeout=15.0)

    def tearDown(self) -> None:
        self.bot.stop(timeout=15.0)
        self.tg.close()
        self.tmp.cleanup()

    def test_real_agy_normal_approve_deny_and_ssh_mirror_e2e(self) -> None:
        # 1. Basic DM turn with real agy CLI
        self.tg.push_message(
            chat_id=111,
            text="Reply with exactly the single token AGY_LIVE_PONG and nothing else. Do not run any tools.",
        )
        ok = self.tg.wait_for(
            lambda: any("AGY_LIVE_PONG" in m["text"] for m in self.tg.sent_messages),
            timeout=90.0,
        )
        self.assertTrue(
            ok,
            f"Real agy basic turn failed. msgs={self.tg.sent_messages}\nstderr={self.bot.read_stderr()}",
        )

        # Fetch real conversation UUID via /id
        self.tg.push_message(chat_id=111, text="/id")
        ok = self.tg.wait_for(
            lambda: any("agy_conversation_id:" in m["text"] for m in self.tg.sent_messages),
            timeout=10.0,
        )
        self.assertTrue(ok)
        id_msg = next(m["text"] for m in self.tg.sent_messages if "agy_conversation_id:" in m["text"])
        conv_id = [
            ln.split(": ", 1)[1].strip()
            for ln in id_msg.splitlines()
            if ln.startswith("agy_conversation_id:")
        ][0]
        self.assertNotEqual(conv_id, "(none yet)")
        print(f"\n[TIER2 LIVE] Bound real agy conversation: {conv_id}", flush=True)

        # 2. Real PreToolUse Approve flow (MockTelegram auto-clicks Approve!)
        self.tg.set_approval_policy(lambda _rec: ("approve", 0.2, 111))
        before_approve = len(self.tg.sent_messages)
        self.tg.push_message(
            chat_id=111,
            text="Please run the shell command `echo AGY_E2E_APPROVE_OK` using run_command and include its exact output in your reply.",
        )
        ok = self.tg.wait_for(
            lambda: any(
                "AGY_E2E_APPROVE_OK" in m["text"]
                and m.get("reply_markup") is None
                for m in self.tg.sent_messages[before_approve:]
            ),
            timeout=120.0,
        )
        self.assertTrue(
            ok,
            f"Real agy Approve E2E failed. msgs={self.tg.sent_messages[before_approve:]}\nedits={self.tg.edited_messages}",
        )
        self.assertTrue(
            any("Approved via Telegram" in e["text"] for e in self.tg.edited_messages),
            f"Expected Approved edit, got {self.tg.edited_messages}",
        )
        print("[TIER2 LIVE] PreToolUse [Approve] verified end-to-end!", flush=True)

        # 3. Real PreToolUse Deny flow (MockTelegram auto-clicks Deny!)
        self.tg.set_approval_policy(lambda _rec: ("deny", 0.2, 111))
        before_deny = len(self.tg.sent_messages)
        self.tg.push_message(
            chat_id=111,
            text="Please run the shell command `echo AGY_E2E_FORBIDDEN_TOKEN` using run_command and show the output.",
        )
        ok = self.tg.wait_for(
            lambda: any("Denied via Telegram" in e["text"] for e in self.tg.edited_messages)
            and any(
                m.get("reply_markup") is None
                for m in self.tg.sent_messages[before_deny:]
            ),
            timeout=120.0,
        )
        self.assertTrue(
            ok,
            f"Real agy Deny E2E failed. msgs={self.tg.sent_messages[before_deny:]}\nedits={self.tg.edited_messages}",
        )
        deny_replies = [
            m["text"] for m in self.tg.sent_messages[before_deny:] if m.get("reply_markup") is None
        ]
        self.assertTrue(deny_replies)
        self.assertFalse(any("agy error (SUCCESS)" in r for r in deny_replies))
        print(f"[TIER2 LIVE] PreToolUse [Deny] verified end-to-end! reply={deny_replies[-1][:140]!r}", flush=True)

        # 4. Real SSH Stop hook mirroring on the SAME live conversation
        before_ssh = len(self.tg.sent_messages)
        ssh_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("TELEGRAM_", "BRIDGE_", "AGY_"))
        }
        ssh_env["BRIDGE_ENV_FILE"] = str(self.bot.env_file)
        ssh_proc = subprocess.run(
            [
                str(self.agy_bin),
                "-p",
                "Reply with exactly AGY_SSH_MIRROR_OK and nothing else. Do not run any tools.",
                "--conversation",
                conv_id,
                "--output-format",
                "json",
                "--disable-slash-commands",
            ],
            cwd=str(self.bot.workspace),
            env=ssh_env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(ssh_proc.returncode, 0, ssh_proc.stderr)
        ok = self.tg.wait_for(
            lambda: any(
                m["disable_notification"] and "AGY_SSH_MIRROR_OK" in m["text"]
                for m in self.tg.sent_messages[before_ssh:]
            ),
            timeout=20.0,
        )
        self.assertTrue(
            ok,
            f"Real SSH Stop hook mirror missing. msgs={self.tg.sent_messages[before_ssh:]}\nstderr={self.bot.read_stderr()}",
        )
        print("[TIER2 LIVE] Real SSH Stop hook mirror verified end-to-end!", flush=True)

    def test_real_agy_synthesis_json_schema_zero_tool_and_living_report_e2e(self) -> None:
        """P0 contract test: REAL `agy --json-schema` + `AGY_WATCHER_BRIEFING=1` (`finish` tool) + living report + dry-run."""
        from server.config import post_bridge_ipc
        from server.watchers.ledger import append_ledger_items
        from server.watchers.schema import (
            atomic_write_json,
            mission_path,
            report_path,
            safe_read_text,
            validate_mission,
        )

        # Register primary DM target first
        self.tg.push_message(chat_id=111, text="/id")
        self.assertTrue(
            self.tg.wait_for(lambda: any("user_id: 111" in m["text"] for m in self.tg.sent_messages), timeout=10.0)
        )

        missions_dir = self.bot.workspace / "watchers" / "missions"
        ledger_dir = self.bot.workspace / "watchers" / "ledger"
        reports_dir = self.bot.workspace / "watchers" / "reports"
        missions_dir.mkdir(parents=True, exist_ok=True)

        m_src = validate_mission(
            {
                "id": "live-src",
                "title": "Live Test Feed",
                "status": "active",
                "kind": "rss",
                "config": {"url": "https://example.com/feed.xml"},
                "notify": {"mode": "ledger_only"},
            }
        )
        m_syn = validate_mission(
            {
                "id": "live-synth",
                "title": "Live Synthesis Radar",
                "status": "active",
                "kind": "synthesis",
                "schedule": {"trigger": "on_upstream_delta", "min_cooldown_minutes": 15},
                "config": {
                    "sources": ["live-src"],
                    "effort": "low",
                    "analysis_goal": "Summarize any uv release that impacts a Linux home server.",
                    "decision_lens": "Linux home server operator",
                    "report": {"enabled": True, "max_chars": 8000},
                },
                "relevance_criteria": "Report any uv release with lockfile or security improvements.",
                "notify": {"mode": "telegram", "quiet_hours": {"disabled": True}, "target": None},
            }
        )
        atomic_write_json(mission_path(missions_dir, "live-src"), missions_dir, m_src)
        atomic_write_json(mission_path(missions_dir, "live-synth"), missions_dir, m_syn)

        entries, _nxt = append_ledger_items(
            ledger_dir,
            "live-src",
            [
                {
                    "id": "uv-rel-1",
                    "title": "astral-sh/uv 0.9.9 Security & Lockfile Release",
                    "url": "https://github.com/astral-sh/uv/releases/tag/0.9.9",
                    "summary": "Fixes lockfile hash verification bug and reduces resolver RAM usage by 30% on Linux.",
                }
            ],
        )

        # 1. Real 1-shot dry-run preview against REAL agy binary (--json-schema + AGY_WATCHER_BRIEFING=1)
        c_dr, b_dr = post_bridge_ipc(
            "127.0.0.1",
            self.bot.ipc_port,
            self.bot.token_path,
            "/watcher/dry-run",
            {"mission_id": "live-synth", "lookback": 5, "include_output": True},
            timeout=135.0,
        )
        self.assertEqual(c_dr, 200, f"Live dry-run failed: code={c_dr} body={b_dr}\nstderr={self.bot.read_stderr()}")
        self.assertTrue(b_dr.get("ok"), b_dr)
        self.assertEqual(b_dr.get("items_sampled"), 1)
        self.assertFalse(report_path(reports_dir, "live-synth").exists(), "Dry-run MUST NOT write report file")
        print(f"\n[TIER2 LIVE] Real agy dry-run ok! status={b_dr.get('status')} brief_chars={b_dr.get('brief_chars')}", flush=True)

        # 2. Real synthesis_delta delivery against REAL agy binary -> persists living report & sends Telegram brief!
        before_msgs = len(self.tg.sent_messages)
        c_syn, b_syn = post_bridge_ipc(
            "127.0.0.1",
            self.bot.ipc_port,
            self.bot.token_path,
            "/watcher",
            {
                "mission_id": "live-synth",
                "event_type": "synthesis_delta",
                "source_deltas": {"live-src": entries},
                "upstream_health": {
                    "live-src": {"status": "active", "consecutive_failures": 0, "degraded": False}
                },
            },
            timeout=135.0,
        )
        self.assertEqual(c_syn, 200, f"Live synthesis_delta failed: code={c_syn} body={b_syn}\nstderr={self.bot.read_stderr()}")
        self.assertEqual(b_syn.get("status"), "delivered", b_syn)
        self.assertTrue(b_syn.get("report_updated"), b_syn)
        rep_txt = safe_read_text(report_path(reports_dir, "live-synth"), reports_dir) or ""
        self.assertIn("0.9.9", rep_txt)
        self.assertIn("https://github.com/astral-sh/uv/releases/tag/0.9.9", rep_txt)
        self.assertGreater(len(self.tg.sent_messages), before_msgs)
        print(f"[TIER2 LIVE] Real agy synthesis + living report verified! report_len={len(rep_txt)}", flush=True)


if __name__ == "__main__":
    unittest.main()
