# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 1: Full-process E2E, high-concurrency stress, and chaos fault-injection suite.

Spawns the REAL `python3 -m server.bot` daemon against `MockTelegramServer` and
`tests/fake_agy.py` (which invokes the real `server/hook_approve.py` and
`server/hook_notify.py` subprocesses). Uses zero LLM quota and touches zero
production files or ports.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from server.config import validate_telegram_api_base_url
from tests.mock_telegram import MockTelegramServer

REPO_ROOT = Path(__file__).resolve().parent.parent
FAKE_AGY = REPO_ROOT / "tests" / "fake_agy.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _proc_metrics(pid: int) -> dict[str, int]:
    """Read Linux RSS (KB) and open FD count when available."""
    out: dict[str, int] = {}
    status_p = Path(f"/proc/{pid}/status")
    if status_p.exists():
        for line in status_p.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                out["rss_kb"] = int(line.split()[1])
            elif line.startswith("Threads:"):
                out["threads"] = int(line.split()[1])
    fd_dir = Path(f"/proc/{pid}/fd")
    if fd_dir.exists():
        try:
            out["open_fds"] = len(list(fd_dir.iterdir()))
        except OSError:
            pass
    return out


class BotProcessHarness:
    """Manages an isolated real `python3 -m server.bot` daemon subprocess."""

    def __init__(
        self,
        *,
        root: Path,
        mock_tg: MockTelegramServer,
        agy_bin: Path,
        debounce_seconds: float = 0.1,
        approval_timeout_seconds: float = 10.0,
        poll_timeout_seconds: int = 1,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.root = root
        self.mock_tg = mock_tg
        self.ipc_port = _free_port()
        self.db_path = root / "data" / "bridge.db"
        self.token_path = root / "data" / "ipc.token"
        self.brain_dir = root / "brain"
        self.workspace = root / "alpha"
        self.env_file = root / "test.env"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Non-secret test.env so real hook_approve.py / hook_notify.py discover this isolated IPC
        self.env_file.write_text(
            "\n".join(
                [
                    "BRIDGE_IPC_HOST=127.0.0.1",
                    f"BRIDGE_IPC_PORT={self.ipc_port}",
                    f"BRIDGE_DB_PATH={self.db_path}",
                    f"BRIDGE_IPC_TOKEN_PATH={self.token_path}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("TELEGRAM_", "BRIDGE_", "AGY_"))
        }
        self.env.update(
            {
                "BRIDGE_ENV_FILE": str(self.env_file),
                "TELEGRAM_BOT_TOKEN": mock_tg.expected_token,
                "TELEGRAM_API_BASE_URL": mock_tg.base_url,
                "TELEGRAM_ALLOWED_USER_IDS": "111",
                "POLL_TIMEOUT_SECONDS": str(poll_timeout_seconds),
                "DEBOUNCE_SECONDS": str(debounce_seconds),
                "APPROVAL_TIMEOUT_SECONDS": str(approval_timeout_seconds),
                "ALPHA_WORKSPACE": str(self.workspace),
                "AGY_BIN": str(agy_bin),
                "AGY_BRAIN_DIR": str(self.brain_dir),
                "FAKE_AGY_BRAIN_DIR": str(self.brain_dir),
                "AGY_TIMEOUT_SECONDS": "60",
                "PYTHONUNBUFFERED": "1",
            }
        )
        if extra_env:
            self.env.update(extra_env)

        self.proc: subprocess.Popen | None = None
        self.stderr_log = root / "bot.stderr.log"

    def start(self, timeout: float = 10.0) -> None:
        self._stderr_fh = self.stderr_log.open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "server.bot"],
            cwd=str(REPO_ROOT),
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_fh,
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"bot.py exited prematurely rc={self.proc.returncode}:\n{self.read_stderr()}"
                )
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.ipc_port}/health", timeout=1
                ) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.1)
        raise TimeoutError(f"bot.py /health not ready within {timeout}s:\n{self.read_stderr()}")

    def stop(self, timeout: float = 12.0) -> int:
        if self.proc is None:
            return 0
        if self.proc.poll() is None:
            if os.name == "nt":
                self.proc.terminate()
            else:
                self.proc.send_signal(signal.SIGTERM)
            try:
                rc = self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                rc = self.proc.wait(timeout=5)
        else:
            rc = self.proc.returncode
        try:
            self._stderr_fh.close()
        except Exception:
            pass
        self.proc = None
        return rc

    def read_stderr(self) -> str:
        if not self.stderr_log.exists():
            return ""
        return self.stderr_log.read_text(encoding="utf-8", errors="replace")

    def run_ssh_turn(self, conv_id: str, prompt: str) -> subprocess.CompletedProcess:
        ssh_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("TELEGRAM_", "BRIDGE_", "AGY_"))
        }
        ssh_env["BRIDGE_ENV_FILE"] = str(self.env_file)
        ssh_env["FAKE_AGY_BRAIN_DIR"] = str(self.brain_dir)
        return subprocess.run(
            [
                sys.executable,
                str(FAKE_AGY),
                "-p",
                prompt,
                "--conversation",
                conv_id,
            ],
            cwd=str(self.workspace),
            env=ssh_env,
            capture_output=True,
            text=True,
            timeout=15,
        )


@unittest.skipIf(os.name == "nt", "Full-process POSIX executable E2E suite runs on Linux (agy-staging)")
class Tier1E2EStressChaosTest(unittest.TestCase):
    def setUp(self) -> None:
        os.chmod(FAKE_AGY, 0o755)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.tg = MockTelegramServer()
        self.bot: BotProcessHarness | None = None

    def tearDown(self) -> None:
        if self.bot is not None:
            self.bot.stop()
        self.tg.close()
        self.tmp.cleanup()

    def _check_db_integrity(self, db_path: Path) -> None:
        conn = sqlite3.connect(str(db_path))
        try:
            res = conn.execute("PRAGMA integrity_check;").fetchone()
            self.assertEqual(res[0], "ok")
        finally:
            conn.close()

    def test_01_full_lifecycle_e2e_including_hooks_approvals_long_md_and_ssh_mirror(self) -> None:
        # Security guard check: non-loopback non-Telegram base URLs must be rejected
        with self.assertRaises(ValueError):
            validate_telegram_api_base_url("https://evil.example.com")
        self.assertEqual(
            validate_telegram_api_base_url("https://api.telegram.org/"),
            "https://api.telegram.org",
        )

        self.bot = BotProcessHarness(
            root=self.root,
            mock_tg=self.tg,
            agy_bin=FAKE_AGY,
            debounce_seconds=0.1,
            approval_timeout_seconds=10.0,
        )
        self.bot.start()

        # 0. Verify bot registered Telegram slash command menu via setMyCommands
        ok = self.tg.wait_for(lambda: len(self.tg.registered_commands) >= 6, timeout=5.0)
        self.assertTrue(ok, f"setMyCommands not called: {self.tg.registered_commands}")
        cmd_names = {c["command"] for c in self.tg.registered_commands}
        self.assertTrue({"status", "mirror", "compact", "reset", "id", "help"}.issubset(cmd_names))

        # 1. Unauthorized & bot messages must be ignored
        self.tg.push_message(chat_id=111, user_id=999, text="intruder")
        self.tg.push_message(chat_id=111, user_id=111, is_bot=True, text="bot loop")

        # 2. Turn 1 tool call (BEFORE agy_conversation_id exists!) -> Approve
        def _policy(rec: dict) -> tuple[str, float, int]:
            if "rm -rf" in rec["text"]:
                return ("deny", 0.05, 111)
            return ("approve", 0.05, 111)

        self.tg.set_approval_policy(_policy)
        self.tg.push_message(chat_id=111, text="[tool=run_command cmd=uname -a]")

        ok = self.tg.wait_for(
            lambda: any("TOOL_APPROVED[" in m["text"] for m in self.tg.sent_messages),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Approval flow timed out. msgs={self.tg.sent_messages}\nstderr={self.bot.read_stderr()}")
        self.assertTrue(any("Approved via Telegram" in e["text"] for e in self.tg.edited_messages))

        # Verify zero intruder echoes
        self.assertFalse(any("intruder" in m["text"] or "bot loop" in m["text"] for m in self.tg.sent_messages))

        # Extract assigned conversation_id via /id
        self.tg.push_message(chat_id=111, text="/id")
        ok = self.tg.wait_for(
            lambda: any("agy_conversation_id: fake-conv-" in m["text"] for m in self.tg.sent_messages),
            timeout=10.0,
        )
        self.assertTrue(ok)
        id_msg = next(m["text"] for m in self.tg.sent_messages if "agy_conversation_id: fake-conv-" in m["text"])
        conv_id = [ln.split(": ", 1)[1].strip() for ln in id_msg.splitlines() if ln.startswith("agy_conversation_id:")][0]

        # 3. Turn 2 tool call -> Deny -> triggers Stage-2 recovery cleanly
        self.tg.push_message(chat_id=111, text="[tool=run_command cmd=rm -rf /tmp/x]")
        ok = self.tg.wait_for(
            lambda: any("RECOVERY_OK" in m["text"] and "[permission_denied" in m["text"] for m in self.tg.sent_messages),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Deny+recovery failed. msgs={self.tg.sent_messages}")
        self.assertTrue(any("Denied via Telegram" in e["text"] for e in self.tg.edited_messages))

        # 4. Markdown reply renders as Telegram HTML + long reply (>3500 chars, UTF-8) uploads .md
        self.tg.push_message(chat_id=111, text="check **bold** and `inline`")
        ok = self.tg.wait_for(
            lambda: any(
                m.get("parse_mode") == "HTML"
                and "<b>bold</b> and <code>inline</code>" in m["text"]
                for m in self.tg.sent_messages
            ),
            timeout=10.0,
        )
        self.assertTrue(ok, f"Markdown->HTML delivery failed. msgs={self.tg.sent_messages}")

        self.tg.push_message(chat_id=111, text="[long]")
        ok = self.tg.wait_for(lambda: len(self.tg.sent_documents) >= 1, timeout=15.0)
        self.assertTrue(ok, f"Long .md upload failed. stderr={self.bot.read_stderr()}")
        doc = self.tg.sent_documents[0]
        self.assertTrue(doc["filename"].endswith(".md"))
        self.assertGreater(len(doc["content"]), 3500)
        self.assertIn("Long Report Title — 中文测试 🚀", doc["caption"])
        self.assertIn("Full reply attached as .md", doc["caption"])

        # 4b. Local Markdown image in brain/<conv_id>/ auto-uploads via sendPhoto & strips file:// link
        before_png_msgs = len(self.tg.sent_messages)
        self.tg.push_message(chat_id=111, text="[local_png]")
        ok = self.tg.wait_for(
            lambda: len(self.tg.sent_photos) >= 1
            and any("Here is your diagram:" in m["text"] and "Done!" in m["text"] for m in self.tg.sent_messages[before_png_msgs:]),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Local Markdown PNG auto-upload failed. photos={self.tg.sent_photos} msgs={self.tg.sent_messages[before_png_msgs:]}")
        self.assertEqual(self.tg.sent_photos[-1]["filename"], "preview.png")
        self.assertEqual(self.tg.sent_photos[-1]["caption"], "Local Diagram")
        self.assertTrue(self.tg.sent_photos[-1]["content_bytes"].startswith(b"\x89PNG\r\n\x1a\n"))
        png_reply = next(m["text"] for m in self.tg.sent_messages[before_png_msgs:] if "Here is your diagram:" in m["text"])
        self.assertNotIn("file://", png_reply)
        self.assertNotIn("![Local Diagram]", png_reply)

        # 4c. Read-only `server.watchers validate-graph` auto-approves with ZERO Telegram approval cards
        before_ro_msgs = len(self.tg.sent_messages)
        self.tg.push_message(chat_id=111, text="[tool=run_command cmd=python3 -m server.watchers validate-graph]")
        ok = self.tg.wait_for(
            lambda: any("TOOL_APPROVED[" in m["text"] and "validate-graph" in m["text"] for m in self.tg.sent_messages[before_ro_msgs:]),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Read-only watcher CLI did not auto-approve: {self.tg.sent_messages[before_ro_msgs:]}")
        self.assertFalse(
            any("Approval required" in m["text"] for m in self.tg.sent_messages[before_ro_msgs:]),
            f"Read-only watcher CLI unexpectedly triggered Telegram approval card: {self.tg.sent_messages[before_ro_msgs:]}",
        )

        # 5. Real SSH session invoking real hook_notify.py PreInvocation + Stop -> silent mirror
        ssh_proc = self.bot.run_ssh_turn(conv_id, "ssh live check")
        self.assertEqual(ssh_proc.returncode, 0, ssh_proc.stderr)
        ok = self.tg.wait_for(
            lambda: any(
                m["disable_notification"] and m["text"] == "[SSH] ssh live check"
                for m in self.tg.sent_messages
            )
            and any(
                m["disable_notification"] and f"ECHO[{conv_id}]: ssh live check" in m["text"]
                for m in self.tg.sent_messages
            ),
            timeout=10.0,
        )
        self.assertTrue(ok, f"SSH mirror missing. msgs={self.tg.sent_messages}")

        # 6. Local control commands (/status, /mirror, /compact, /reset)
        self.tg.push_message(chat_id=111, text="/status")
        self.tg.push_message(chat_id=111, text="/mirror replies_only")
        self.tg.push_message(chat_id=111, text="/compact")
        self.tg.push_message(chat_id=111, text="/reset")
        ok = self.tg.wait_for(
            lambda: any("SSH mirror mode set to: replies_only" in m["text"] for m in self.tg.sent_messages)
            and any("/compact finished (rc=0)" in m["text"] for m in self.tg.sent_messages)
            and any("Archived conversation" in m["text"] for m in self.tg.sent_messages),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Commands failed. msgs={self.tg.sent_messages}")
        self.assertNotIn("SECRET_LEAK_DETECTED", self.bot.read_stderr())
        self._check_db_integrity(self.bot.db_path)

    def test_02_parallel_multi_topic_stress_and_resource_bounds(self) -> None:
        self.bot = BotProcessHarness(
            root=self.root,
            mock_tg=self.tg,
            agy_bin=FAKE_AGY,
            debounce_seconds=0.35,
            approval_timeout_seconds=15.0,
        )
        self.bot.start()
        assert self.bot.proc is not None
        pid = self.bot.proc.pid
        m_start = _proc_metrics(pid)

        # Auto-approve even topics, deny odd-cmd topics
        def _policy(rec: dict) -> tuple[str, float, int]:
            if "deny_me" in rec["text"]:
                return ("deny", 0.02, 111)
            return ("approve", 0.02, 111)

        self.tg.set_approval_policy(_policy)

        num_topics = 10
        supergroup_id = -100555
        t0 = time.time()

        # Wave 1: 10 topics each send a 3-message rapid burst (tests debounce coalescing under load)
        for idx in range(num_topics):
            tid = 100 + idx
            for part in range(3):
                self.tg.push_message(
                    chat_id=supergroup_id,
                    chat_type="supergroup",
                    thread_id=tid,
                    topic_name=f"Topic-{idx}",
                    text=f"topic{idx}-part{part}",
                )

        # Wait for all 10 coalesced Wave-1 replies
        ok = self.tg.wait_for(
            lambda: all(
                any(
                    m["thread_id"] == 100 + idx
                    and f"topic{idx}-part0" in m["text"]
                    and f"topic{idx}-part2" in m["text"]
                    for m in self.tg.sent_messages
                )
                for idx in range(num_topics)
            ),
            timeout=30.0,
        )
        self.assertTrue(ok, f"Wave 1 multi-topic burst incomplete. stderr={self.bot.read_stderr()}")

        # Wave 2: Simultaneous tool approvals (5 approve + 5 deny) across all 10 topics in parallel
        for idx in range(num_topics):
            tid = 100 + idx
            cmd = f"ok_cmd_{idx}" if idx % 2 == 0 else f"deny_me_{idx}"
            self.tg.push_message(
                chat_id=supergroup_id,
                chat_type="supergroup",
                thread_id=tid,
                text=f"[tool=run_command cmd={cmd}]",
            )

        ok = self.tg.wait_for(
            lambda: all(
                any(
                    m["thread_id"] == 100 + idx
                    and (
                        f"TOOL_APPROVED[" in m["text"] and f"ok_cmd_{idx}" in m["text"]
                        if idx % 2 == 0
                        else "RECOVERY_OK" in m["text"]
                    )
                    for m in self.tg.sent_messages
                )
                for idx in range(num_topics)
            ),
            timeout=40.0,
        )
        self.assertTrue(ok, f"Wave 2 parallel approvals incomplete. stderr={self.bot.read_stderr()}")

        # Wave 3: 50 additional sequential/parallel turns across topics to check resource stability
        for round_i in range(5):
            for idx in range(num_topics):
                tid = 100 + idx
                self.tg.push_message(
                    chat_id=supergroup_id,
                    chat_type="supergroup",
                    thread_id=tid,
                    text=f"soak-r{round_i}-t{idx}",
                )
            ok = self.tg.wait_for(
                lambda r=round_i: all(
                    any(
                        m["thread_id"] == 100 + idx and f"soak-r{r}-t{idx}" in m["text"]
                        for m in self.tg.sent_messages
                    )
                    for idx in range(num_topics)
                ),
                timeout=30.0,
            )
            self.assertTrue(ok, f"Wave 3 round {round_i} incomplete")

        elapsed = time.time() - t0
        m_end = _proc_metrics(pid)

        # Verify distinct conversation_ids for all 10 topics (no cross-topic bleed!)
        conn = sqlite3.connect(str(self.bot.db_path))
        try:
            rows = conn.execute(
                "SELECT thread_id, agy_conversation_id FROM bindings WHERE active = 1"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), num_topics)
        conv_ids = [r[1] for r in rows]
        self.assertEqual(len(set(conv_ids)), num_topics)

        # Resource hygiene assertions
        if "rss_kb" in m_end:
            self.assertLess(m_end["rss_kb"], 120_000, f"Unexpected RSS growth: {m_end}")
        if "open_fds" in m_end and "open_fds" in m_start:
            self.assertLess(m_end["open_fds"] - m_start["open_fds"], 40, f"FD leak detected: start={m_start} end={m_end}")

        print(
            f"\n[TIER1 STRESS METRICS] topics={num_topics} turns=70+ elapsed={elapsed:.2f}s "
            f"start={m_start} end={m_end}",
            flush=True,
        )
        self.assertNotIn("Traceback (most recent call last)", self.bot.read_stderr())
        self._check_db_integrity(self.bot.db_path)

    def test_03_chaos_fault_injection_timeout_and_sigterm_restart(self) -> None:
        self.bot = BotProcessHarness(
            root=self.root,
            mock_tg=self.tg,
            agy_bin=FAKE_AGY,
            debounce_seconds=0.0,
            approval_timeout_seconds=0.8,
        )
        self.bot.start()

        # 1. Inject Telegram 429 + 502 faults on sendMessage -> must retry & deliver cleanly
        self.tg.inject_faults(
            "sendMessage",
            [{"status": 429, "retry_after": 1}, {"status": 502}],
        )
        # Also inject a duplicate update_id -> must process only once!
        self.tg.push_message(chat_id=111, text="chaos-retry-msg", duplicate_count=2)

        ok = self.tg.wait_for(
            lambda: any("chaos-retry-msg" in m["text"] for m in self.tg.sent_messages),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Retry delivery failed. stderr={self.bot.read_stderr()}")
        time.sleep(0.4)
        matches = [m for m in self.tg.sent_messages if "chaos-retry-msg" in m["text"]]
        self.assertEqual(len(matches), 1, f"Duplicate delivery detected: {matches}")
        self.assertGreaterEqual(len(self.tg.faults_triggered), 2)

        # 2. Inject getUpdates 502 + socket drop -> polling loop must recover automatically
        self.tg.inject_faults("getUpdates", [{"status": 502}, {"drop": True}])
        self.tg.push_message(chat_id=111, text="after-poll-fault")
        ok = self.tg.wait_for(
            lambda: any("after-poll-fault" in m["text"] for m in self.tg.sent_messages),
            timeout=20.0,
        )
        self.assertTrue(ok, f"Polling did not recover after faults. stderr={self.bot.read_stderr()}")

        # 3. Real PreToolUse approval timeout (0.8s) -> fail-closed deny + message edit
        self.tg.set_approval_policy(lambda _rec: ("ignore", 0.0, 111))
        self.tg.push_message(chat_id=111, text="[tool=run_command cmd=timeout_test]")
        ok = self.tg.wait_for(
            lambda: any("Timed out — auto-denied" in e["text"] for e in self.tg.edited_messages)
            and any("RECOVERY_OK" in m["text"] for m in self.tg.sent_messages),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Approval timeout did not fail closed. edits={self.tg.edited_messages}")

        # 4. Mid-flight SIGTERM while a 30s approval is actively waiting -> fast fail-closed shutdown
        self.bot.stop(timeout=10.0)
        self.bot = BotProcessHarness(
            root=self.root,
            mock_tg=self.tg,
            agy_bin=FAKE_AGY,
            debounce_seconds=0.0,
            approval_timeout_seconds=30.0,
        )
        self.bot.start()
        before_prompts = len(self.tg.sent_messages)
        self.tg.push_message(chat_id=111, text="[tool=run_command cmd=sigterm_wait_cmd]")
        ok = self.tg.wait_for(
            lambda: any("sigterm_wait_cmd" in m["text"] for m in self.tg.sent_messages[before_prompts:]),
            timeout=10.0,
        )
        self.assertTrue(ok, "Approval prompt never arrived before SIGTERM")

        t_stop = time.time()
        rc = self.bot.stop(timeout=10.0)
        stop_elapsed = time.time() - t_stop
        self.assertEqual(rc, 0, f"Expected clean rc=0 on SIGTERM, got {rc}")
        self.assertLess(stop_elapsed, 8.0, f"SIGTERM hung waiting on approval ({stop_elapsed:.2f}s)")

        # 5. Restart against SAME SQLite DB -> offset persists (no duplicate replay) & accepts new turns
        msg_count_before_restart = len(self.tg.sent_messages)
        self.bot.start()
        self.tg.push_message(chat_id=111, text="post-restart-hello")
        ok = self.tg.wait_for(
            lambda: any("post-restart-hello" in m["text"] for m in self.tg.sent_messages[msg_count_before_restart:]),
            timeout=10.0,
        )
        self.assertTrue(ok, f"Post-restart turn failed. stderr={self.bot.read_stderr()}")
        # Pre-restart message must NOT be replayed
        replayed = [
            m
            for m in self.tg.sent_messages[msg_count_before_restart:]
            if "after-poll-fault" in m["text"] or "chaos-retry-msg" in m["text"]
        ]
        self.assertEqual(replayed, [], f"Offset did not persist across restart: {replayed}")
        self._check_db_integrity(self.bot.db_path)

    def test_04_sigkill_crash_recovery_reconciles_reply_and_emits_watchdog(self) -> None:
        notify_sock_path = self.root / "sd_notify.sock"
        notify_msgs: list[str] = []
        notify_stop = threading.Event()
        notify_srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        notify_srv.bind(str(notify_sock_path))
        notify_srv.settimeout(0.2)

        def _drain_notify() -> None:
            while not notify_stop.is_set():
                try:
                    data = notify_srv.recv(256)
                    notify_msgs.append(data.decode("utf-8", errors="replace"))
                except socket.timeout:
                    continue
                except OSError:
                    break

        drain_thread = threading.Thread(target=_drain_notify, daemon=True)
        drain_thread.start()

        try:
            self.bot = BotProcessHarness(
                root=self.root,
                mock_tg=self.tg,
                agy_bin=FAKE_AGY,
                debounce_seconds=0.0,
                approval_timeout_seconds=30.0,
                extra_env={"NOTIFY_SOCKET": str(notify_sock_path)},
            )
            self.bot.start()

            # 1. Establish DM binding & verify READY=1 + WATCHDOG=1 notifications
            self.tg.push_message(chat_id=111, text="before-crash")
            ok = self.tg.wait_for(
                lambda: any("before-crash" in m["text"] for m in self.tg.sent_messages),
                timeout=10.0,
            )
            self.assertTrue(ok)
            self.assertIn("READY=1", notify_msgs)
            self.assertIn("WATCHDOG=1", notify_msgs)

            conn = sqlite3.connect(str(self.bot.db_path))
            try:
                conv_id = conn.execute(
                    "SELECT agy_conversation_id FROM bindings WHERE active = 1"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertTrue(conv_id)

            # 2. Start a pending approval turn, then hard-kill bot.py with SIGKILL (kill -9)!
            self.tg.set_approval_policy(lambda _rec: ("ignore", 0.0, 111))
            before_prompt = len(self.tg.sent_messages)
            self.tg.push_message(chat_id=111, text="[tool=run_command cmd=kill9_cmd]")
            ok = self.tg.wait_for(
                lambda: any("kill9_cmd" in m["text"] for m in self.tg.sent_messages[before_prompt:]),
                timeout=10.0,
            )
            self.assertTrue(ok)

            assert self.bot.proc is not None
            self.bot.proc.send_signal(signal.SIGKILL)
            kill_rc = self.bot.proc.wait(timeout=5)
            self.assertEqual(kill_rc, -signal.SIGKILL)
            self.bot.proc = None
            try:
                self.bot._stderr_fh.close()
            except Exception:
                pass

            # Wait briefly so the orphaned fake_agy/hook_approve finishes failing closed
            time.sleep(0.4)

            # Simulate an agy reply that finished writing to disk right as bot.py was killed
            tpath = (
                self.bot.brain_dir
                / conv_id
                / ".system_generated"
                / "logs"
                / "transcript_full.jsonl"
            )
            existing_lines = [ln for ln in tpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
            max_step = max(int(json.loads(ln)["step_index"]) for ln in existing_lines)
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": max_step + 1,
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "content": "<USER_REQUEST>\n[channel: telegram | time: 2026-11-26]\nwhat happened?\n</USER_REQUEST>",
                        }
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "step_index": max_step + 2,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "content": "STRANDED_REPLY_RECOVERED",
                        }
                    )
                    + "\n"
                )

            # 3. Restart bot.py -> must detect unclean exit, deliver stranded reply (no [SSH] prefix),
            #    and send silent recovery notice to primary DM!
            before_restart = len(self.tg.sent_messages)
            self.bot.start()
            ok = self.tg.wait_for(
                lambda: any(
                    m["text"] == "STRANDED_REPLY_RECOVERED"
                    for m in self.tg.sent_messages[before_restart:]
                )
                and any(
                    m["disable_notification"]
                    and "recovered from an unexpected restart" in m["text"]
                    and "delivered 1 pending message(s)" in m["text"]
                    for m in self.tg.sent_messages[before_restart:]
                ),
                timeout=10.0,
            )
            self.assertTrue(
                ok,
                f"SIGKILL recovery failed. post_restart={self.tg.sent_messages[before_restart:]}\nstderr={self.bot.read_stderr()}",
            )
            # Ensure no bogus [SSH] prompt echo for Telegram-originated stranded turn
            self.assertFalse(
                any(
                    m["text"].startswith("[SSH]")
                    for m in self.tg.sent_messages[before_restart:]
                )
            )

            # 4. Graceful SIGTERM sets clean_shutdown=1 and emits STOPPING=1; next start emits NO alert
            rc_clean = self.bot.stop(timeout=10.0)
            self.assertEqual(rc_clean, 0)
            time.sleep(0.1)
            self.assertIn("STOPPING=1", notify_msgs)

            before_clean_restart = len(self.tg.sent_messages)
            self.bot.start()
            self.tg.push_message(chat_id=111, text="after-clean-restart")
            ok = self.tg.wait_for(
                lambda: any(
                    "after-clean-restart" in m["text"]
                    for m in self.tg.sent_messages[before_clean_restart:]
                ),
                timeout=10.0,
            )
            self.assertTrue(ok)
            self.assertFalse(
                any(
                    "unexpected restart" in m["text"]
                    for m in self.tg.sent_messages[before_clean_restart:]
                ),
                f"Clean restart should not emit crash alert: {self.tg.sent_messages[before_clean_restart:]}",
            )
            self._check_db_integrity(self.bot.db_path)
        finally:
            notify_stop.set()
            notify_srv.close()

    def test_05_multimodal_attachments_album_voice_location_and_size_limit(self) -> None:
        self.bot = BotProcessHarness(
            root=self.root,
            mock_tg=self.tg,
            agy_bin=FAKE_AGY,
            debounce_seconds=0.15,
            extra_env={"MAX_ATTACHMENT_BYTES": "2048", "INBOX_RETENTION_DAYS": "7"},
        )
        self.bot.start()

        self.tg.register_file("pic-1", "photos/a.jpg", b"JPEGDATA1")
        self.tg.register_file("pic-2", "photos/b.jpg", b"JPEGDATA22")
        self.tg.register_file("voice-1", "voice/note.ogg", b"OGGAUDIO12345")
        self.tg.register_file("big-doc", "docs/too_big.pdf", b"X" * 4096)

        # 1. Unauthorized photo must NOT be downloaded
        self.tg.push_raw_message(
            {
                "from": {"id": 999, "is_bot": False},
                "chat": {"id": 111, "type": "private"},
                "photo": [{"file_id": "pic-1", "width": 100, "height": 100}],
            }
        )

        # 2. Two-photo album with caption on first photo -> coalesced into ONE agy turn with 2 staged files!
        self.tg.push_raw_message(
            {
                "from": {"id": 111, "is_bot": False},
                "chat": {"id": 111, "type": "private"},
                "caption": "compare these two",
                "photo": [{"file_id": "pic-1", "width": 640, "height": 480, "file_size": 9}],
            }
        )
        self.tg.push_raw_message(
            {
                "from": {"id": 111, "is_bot": False},
                "chat": {"id": 111, "type": "private"},
                "photo": [{"file_id": "pic-2", "width": 640, "height": 480, "file_size": 10}],
            }
        )
        ok = self.tg.wait_for(
            lambda: any("ATTACHED_OK[2:19:" in m["text"] and "compare these two" in m["text"] for m in self.tg.sent_messages),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Album staging failed. msgs={self.tg.sent_messages}\nstderr={self.bot.read_stderr()}")

        # 3. Captionless voice note -> stages .ogg and supplies voice default prompt
        before_voice = len(self.tg.sent_messages)
        self.tg.push_raw_message(
            {
                "from": {"id": 111, "is_bot": False},
                "chat": {"id": 111, "type": "private"},
                "voice": {"file_id": "voice-1", "mime_type": "audio/ogg", "duration": 3, "file_size": 13},
            }
        )
        ok = self.tg.wait_for(
            lambda: any(
                "ATTACHED_OK[1:13:" in m["text"] and ".ogg" in m["text"]
                for m in self.tg.sent_messages[before_voice:]
            ),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Voice staging failed. msgs={self.tg.sent_messages[before_voice:]}")

        # 4. Location-only message -> routed cleanly with coordinates
        before_loc = len(self.tg.sent_messages)
        self.tg.push_raw_message(
            {
                "from": {"id": 111, "is_bot": False},
                "chat": {"id": 111, "type": "private"},
                "location": {"latitude": 37.3346, "longitude": -122.009},
            }
        )
        ok = self.tg.wait_for(
            lambda: any("lat=37.334600" in m["text"] for m in self.tg.sent_messages[before_loc:]),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Location routing failed. msgs={self.tg.sent_messages[before_loc:]}")

        # 5. Oversized document (>2048B) without caption -> rejected cleanly with skip notice, no crash
        before_big = len(self.tg.sent_messages)
        self.tg.push_raw_message(
            {
                "from": {"id": 111, "is_bot": False},
                "chat": {"id": 111, "type": "private"},
                "document": {
                    "file_id": "big-doc",
                    "file_name": "too_big.pdf",
                    "mime_type": "application/pdf",
                    "file_size": 4096,
                },
            }
        )
        ok = self.tg.wait_for(
            lambda: any(
                "Could not attach:" in m["text"] and "too_big.pdf" in m["text"]
                for m in self.tg.sent_messages[before_big:]
            ),
            timeout=15.0,
        )
        self.assertTrue(ok, f"Oversized notice missing. msgs={self.tg.sent_messages[before_big:]}")
        self.assertNotIn("Traceback (most recent call last)", self.bot.read_stderr())
        self._check_db_integrity(self.bot.db_path)

    def test_06_watcher_missions_e2e_and_stress(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from server.watchers.schema import atomic_write_json, mission_path, validate_mission

        forum_chat_id = -100777888
        scout_sandbox = self.root / "scout-sandbox"
        (scout_sandbox / ".agents").mkdir(parents=True, exist_ok=True)
        (scout_sandbox / ".agents" / "hooks.json").write_text(
            json.dumps({"hooks": {"PreToolUse": []}}), encoding="utf-8"
        )
        (scout_sandbox / ".agents" / "settings.json").write_text(
            json.dumps({"trustedWorkspaces": [str(scout_sandbox)]}), encoding="utf-8"
        )

        # Local mock HTTP feed server for 25 concurrent missions (RSS, GitHub Releases, HTML)
        feed_routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        for i in range(8):
            marker = "[NO_ALERT_MARKER]" if i == 7 else ("[EXFIL_LINK]" if i == 6 else "")
            feed_routes[f"/rss/{i}.xml"] = (
                200,
                {"ETag": f'"rss-{i}-v1"'},
                (
                    f'<?xml version="1.0"?><rss><channel><item>'
                    f"<guid>g-{i}-1</guid><title>RSS Item {i}</title>"
                    f"<link>https://feeds.example/rss/{i}</link>"
                    f"<description>Fresh update {i} {marker}</description>"
                    f"</item></channel></rss>"
                ).encode("utf-8"),
            )
        for i in range(6):
            feed_routes[f"/repos/acme/repo{i}/releases?per_page=20"] = (
                200,
                {"ETag": f'"gh-{i}-v1"'},
                json.dumps(
                    [
                        {
                            "tag_name": f"v1.{i}.0",
                            "name": f"Release v1.{i}.0",
                            "prerelease": False,
                            "html_url": f"https://github.example/acme/repo{i}/releases/v1.{i}.0",
                            "body": f"Changelog for repo{i}",
                        }
                    ]
                ).encode("utf-8"),
            )
        for i in range(6):
            feed_routes[f"/page/{i}"] = (
                200,
                {"Content-Type": "text/html"},
                f"<html><script>var nonce='{i}xyz';</script><body><h1>Portal {i}</h1><p>Open Spots Available</p></body></html>".encode(
                    "utf-8"
                ),
            )

        class FeedHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_GET(self) -> None:
                entry = feed_routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                code, hdrs, body = entry
                if hdrs.get("ETag") and self.headers.get("If-None-Match") == hdrs["ETag"]:
                    self.send_response(304)
                    self.send_header("ETag", hdrs["ETag"])
                    self.end_headers()
                    return
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        feed_srv = ThreadingHTTPServer(("127.0.0.1", 0), FeedHandler)
        feed_base = f"http://127.0.0.1:{feed_srv.server_address[1]}"
        threading.Thread(target=feed_srv.serve_forever, daemon=True).start()

        try:
            self.bot = BotProcessHarness(
                root=self.root,
                mock_tg=self.tg,
                agy_bin=FAKE_AGY,
                debounce_seconds=0.05,
                extra_env={
                    "WATCHER_FORUM_CHAT_ID": str(forum_chat_id),
                    "SCOUT_SANDBOX_DIR": str(scout_sandbox),
                    "WATCHER_QUIET_START": "00:00",
                    "WATCHER_QUIET_END": "00:00",  # Quiet hours off for stress run
                    "MAX_DAILY_WEB_SCOUTS": "20",
                    "WATCHER_STAGE2_TIMEOUT_SECONDS": "25",
                },
            )
            self.bot.start()
            assert self.bot.proc is not None
            pid = self.bot.proc.pid
            m_start = _proc_metrics(pid)

            # 1. Establish DM binding & test /newwatch (0-LLM Forum Topic creation + deep link)
            self.tg.push_message(chat_id=111, text="hello dm")
            self.assertTrue(
                self.tg.wait_for(lambda: any("hello dm" in m["text"] for m in self.tg.sent_messages), timeout=10.0)
            )

            before_nw = len(self.tg.sent_messages)
            self.tg.push_message(chat_id=111, text="/newwatch MV Piano Lessons")
            ok = self.tg.wait_for(
                lambda: len(self.tg.created_topics) >= 1
                and any("https://t.me/c/777888/" in m["text"] for m in self.tg.sent_messages[before_nw:]),
                timeout=10.0,
            )
            self.assertTrue(ok, f"/newwatch failed: {self.tg.sent_messages[before_nw:]}")
            created_tid = self.tg.created_topics[0]["message_thread_id"]

            # Turn 1 inside new Mission Topic must receive [mission: ...] and [initial_request: ...]
            before_t1 = len(self.tg.sent_messages)
            self.tg.push_message(
                chat_id=forum_chat_id,
                chat_type="supergroup",
                thread_id=created_tid,
                text="weekends preferred, under 5 miles",
            )
            ok = self.tg.wait_for(
                lambda: any(
                    m["thread_id"] == created_tid and "weekends preferred" in m["text"]
                    for m in self.tg.sent_messages[before_t1:]
                ),
                timeout=10.0,
            )
            self.assertTrue(ok, f"Planning Topic Turn 1 failed: {self.tg.sent_messages[before_t1:]}")
            self.assertEqual(self.tg.created_topics[0]["name"], "Plan: MV Piano Lessons")

            # Promote the unbound Planning Topic in-place via `topic bind` (editForumTopic -> Watch: ...)
            missions_dir = self.bot.workspace / "watchers" / "missions"
            missions_dir.mkdir(parents=True, exist_ok=True)
            piano_m = validate_mission(
                {
                    "id": "mv-piano-lessons",
                    "title": "MV Piano Lessons",
                    "status": "scoping",
                    "kind": "web_scout",
                    "config": {"queries": ["piano mv"]},
                    "notify": {"mode": "telegram"},
                }
            )
            atomic_write_json(mission_path(missions_dir, "mv-piano-lessons"), missions_dir, piano_m)
            from server.config import post_bridge_ipc

            c_bind, b_bind = post_bridge_ipc(
                "127.0.0.1",
                self.bot.ipc_port,
                self.bot.token_path,
                "/watcher/topic",
                {"action": "bind", "mission_id": "mv-piano-lessons", "thread_id": created_tid},
            )
            self.assertEqual(c_bind, 200, b_bind)
            self.assertTrue(
                any(
                    e["message_thread_id"] == created_tid and e["name"] == "Watch: MV Piano Lessons"
                    for e in self.tg.edited_topics
                )
            )

            # /watch status, /watch pause, /watch archive inside the bound topic (no [id] needed!)
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=created_tid, text="/watch status")
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=created_tid, text="/watch archive")
            ok = self.tg.wait_for(
                lambda: any("Mission: MV Piano Lessons" in m["text"] for m in self.tg.sent_messages)
                and len(self.tg.closed_topics) >= 1,
                timeout=10.0,
            )
            self.assertTrue(ok, f"/watch status/archive failed: {self.tg.sent_messages}")

            # 2. Seed 25 active missions (8 RSS + 6 GitHub + 6 HTML + 5 web_scout) across Mission Topics
            total_missions = 25
            for i in range(8):
                tid = 600 + i
                m = validate_mission(
                    {
                        "id": f"stress-rss-{i}",
                        "title": f"RSS Stress {i}",
                        "status": "active",
                        "kind": "rss",
                        "schedule": {"interval_minutes": 15},
                        "config": {"url": f"{feed_base}/rss/{i}.xml"},
                        "notify": {"priority": "normal", "quiet_hours": {"disabled": True}, "target": {"chat_id": str(forum_chat_id), "thread_id": tid}},
                    }
                )
                atomic_write_json(mission_path(missions_dir, m["id"]), missions_dir, m)
            for i in range(6):
                tid = 610 + i
                m = validate_mission(
                    {
                        "id": f"stress-gh-{i}",
                        "title": f"GH Stress {i}",
                        "status": "active",
                        "kind": "github_releases",
                        "schedule": {"interval_minutes": 15},
                        "config": {"repo": f"acme/repo{i}"},
                        "notify": {"priority": "normal", "quiet_hours": {"disabled": True}, "target": {"chat_id": str(forum_chat_id), "thread_id": tid}},
                    }
                )
                atomic_write_json(mission_path(missions_dir, m["id"]), missions_dir, m)
            for i in range(6):
                tid = 620 + i
                m = validate_mission(
                    {
                        "id": f"stress-html-{i}",
                        "title": f"HTML Stress {i}",
                        "status": "active",
                        "kind": "http_diff",
                        "schedule": {"interval_minutes": 15},
                        "config": {"url": f"{feed_base}/page/{i}"},
                        "notify": {"priority": "normal", "quiet_hours": {"disabled": True}, "target": {"chat_id": str(forum_chat_id), "thread_id": tid}},
                    }
                )
                atomic_write_json(mission_path(missions_dir, m["id"]), missions_dir, m)
            for i in range(5):
                tid = 630 + i
                tag = "NO_ALERT_SCOUT" if i == 4 else ("EXFIL_SCOUT" if i == 3 else f"piano {i}")
                m = validate_mission(
                    {
                        "id": f"stress-scout-{i}",
                        "title": f"Scout Stress {i}",
                        "status": "active",
                        "kind": "web_scout",
                        "schedule": {"interval_minutes": 60},
                        "config": {"queries": [f"Mountain View {tag}"]},
                        "notify": {"priority": "normal", "quiet_hours": {"disabled": True}, "target": {"chat_id": str(forum_chat_id), "thread_id": tid}},
                    }
                )
                atomic_write_json(mission_path(missions_dir, m["id"]), missions_dir, m)

            # Also seed 1 silent ledger_only producer (0 LLM, 0 Telegram messages, writes ledger/*.jsonl!)
            m_silent = validate_mission(
                {
                    "id": "stress-silent-0",
                    "title": "Silent Ledger Stress",
                    "status": "active",
                    "kind": "rss",
                    "schedule": {"interval_minutes": 15},
                    "config": {"url": f"{feed_base}/rss/0.xml"},
                    "notify": {"mode": "ledger_only", "priority": "normal", "quiet_hours": {"disabled": True}},
                }
            )
            atomic_write_json(mission_path(missions_dir, m_silent["id"]), missions_dir, m_silent)

            # 3. Run 2 CONCURRENT watcher_runner.py processes (flock contention!) + 8 concurrent interactive DMs!
            watcher_env_file = self.root / "watcher-ipc" / "watcher.env"
            self.assertTrue(watcher_env_file.exists(), "bot.py did not export watcher-ipc/watcher.env")
            runner_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("TELEGRAM_", "BRIDGE_", "AGY_", "WATCHER_"))
            }
            runner_env["BRIDGE_ENV_FILE"] = str(watcher_env_file)
            runner_env["WATCHER_ALLOW_LOOPBACK_FOR_TESTS"] = "1"
            runner_env["WATCHER_GITHUB_API_BASE_URL_FOR_TESTS"] = feed_base
            runner_env["FAKE_AGY_BRAIN_DIR"] = str(self.bot.brain_dir)

            t0 = time.time()
            before_stress = len(self.tg.sent_messages)

            p_run1 = subprocess.Popen(
                [sys.executable, "-m", "server.watchers.runner"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            p_run2 = subprocess.Popen(
                [sys.executable, "-m", "server.watchers.runner"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            # Send 8 interactive DM messages WHILE the 25 watcher missions are executing!
            for dm_i in range(8):
                self.tg.push_message(chat_id=111, text=f"concurrent-dm-{dm_i}")

            out1, err1 = p_run1.communicate(timeout=90)
            out2, err2 = p_run2.communicate(timeout=90)
            self.assertEqual(p_run1.returncode, 0, f"runner1 failed: {err1}")
            self.assertEqual(p_run2.returncode, 0, f"runner2 failed: {err2}")

            # Run one more tick so remaining 2 web_scouts (per-tick budget=3) complete too
            p_run3 = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(p_run3.returncode, 0, f"runner3 failed: {p_run3.stderr}")

            # Verify all 8 interactive DMs completed cleanly
            ok = self.tg.wait_for(
                lambda: all(
                    any(f"concurrent-dm-{dm_i}" in m["text"] for m in self.tg.sent_messages[before_stress:])
                    for dm_i in range(8)
                ),
                timeout=20.0,
            )
            self.assertTrue(ok, "Interactive DMs did not finish during watcher stress")

            # Verify delivered watcher briefs:
            # 25 Telegram missions minus 2 NO_ALERT (stress-rss-7 and stress-scout-4) = 23 briefs;
            # stress-silent-0 (ledger_only) MUST emit 0 Telegram messages while populating its ledger!
            watcher_msgs = [
                m for m in self.tg.sent_messages[before_stress:] if m["chat_id"] == forum_chat_id
            ]
            self.assertEqual(len(watcher_msgs), 23, f"Expected 23 briefs (25 - 2 NO_ALERT), got {len(watcher_msgs)}")
            from server.watchers.ledger import read_ledger_entries

            ledger_dir = self.bot.workspace / "watchers" / "ledger"
            silent_entries = read_ledger_entries(ledger_dir, "stress-silent-0")
            self.assertEqual(len(silent_entries), 1, f"Expected 1 ledger entry for silent producer, got {silent_entries}")
            rss0_entries = read_ledger_entries(ledger_dir, "stress-rss-0")
            self.assertEqual(len(rss0_entries), 1, f"Expected 1 ledger entry for telegram producer, got {rss0_entries}")
            # Every watcher brief MUST disable link previews & strip injected evil/tg:// links!
            for wm in watcher_msgs:
                self.assertEqual(wm["link_preview_options"], {"is_disabled": True})
                self.assertNotIn("evil.example", wm["text"])
                self.assertNotIn("evil2.example", wm["text"])
                self.assertNotIn("tg://", wm["text"])
                self.assertNotIn("NO_ALERT", wm["text"])

            # 4. Unchanged second tick MUST produce 0 new watcher messages (ETag 304 + dedupe!)
            before_tick2 = len(self.tg.sent_messages)
            p_run4 = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner", "--force"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(p_run4.returncode, 0, p_run4.stderr)
            after_tick2 = [
                m for m in self.tg.sent_messages[before_tick2:] if m["chat_id"] == forum_chat_id
            ]
            self.assertEqual(after_tick2, [], f"Unchanged tick emitted duplicate alerts: {after_tick2}")

            # 5. Fast SIGTERM shutdown during an active slow Stage-2 briefing (<6s, clean rc=0!)
            slow_m = validate_mission(
                {
                    "id": "slow-stage2",
                    "title": "Slow Stage2",
                    "status": "active",
                    "kind": "rss",
                    "schedule": {"interval_minutes": 15},
                    "config": {"url": f"{feed_base}/rss/0.xml"},
                    "notify": {"priority": "normal", "quiet_hours": {"disabled": True}, "target": None},
                }
            )
            atomic_write_json(mission_path(missions_dir, "slow-stage2"), missions_dir, slow_m)

            from server.config import post_bridge_ipc

            slow_res: list[tuple[int, dict]] = []

            def _call_slow() -> None:
                slow_res.append(
                    post_bridge_ipc(
                        "127.0.0.1",
                        self.bot.ipc_port,
                        self.root / "watcher-ipc" / "watcher.token",
                        "/watcher",
                        {
                            "mission_id": "slow-stage2",
                            "event_type": "delta",
                            "items": [{"title": "[STAGE2_SLOW]", "url": "https://feeds.example/slow", "summary": "[STAGE2_SLOW]"}],
                        },
                        timeout=30.0,
                    )
                )

            t_slow = threading.Thread(target=_call_slow, daemon=True)
            t_slow.start()
            time.sleep(0.5)
            t_stop = time.time()
            rc_stop = self.bot.stop(timeout=10.0)
            stop_dt = time.time() - t_stop
            t_slow.join(timeout=5.0)

            self.assertEqual(rc_stop, 0, f"Expected clean rc=0 on SIGTERM during Stage-2, got {rc_stop}")
            self.assertLess(stop_dt, 6.0, f"SIGTERM stalled during Stage-2 ({stop_dt:.2f}s)")
            self.assertEqual(len(slow_res), 1)
            self.assertIn(slow_res[0][0], (0, 503), f"Unexpected Stage-2 SIGTERM status: {slow_res}")

            elapsed = time.time() - t0
            print(
                f"\n[WATCHER 25-MISSION STRESS] missions={total_missions} briefs=23 "
                f"elapsed={elapsed:.2f}s sigterm_stop={stop_dt:.2f}s start={m_start}",
                flush=True,
            )
            self.assertNotIn("SECRET_LEAK_DETECTED", self.bot.read_stderr())
            self.assertNotIn("SCOUT_GUARD_FAILED", self.bot.read_stderr())
            self.assertNotIn("STAGE2_LOCKOUT_FAILED", self.bot.read_stderr())
            self.assertNotIn("Traceback (most recent call last)", self.bot.read_stderr())
            self._check_db_integrity(self.bot.db_path)
        finally:
            feed_srv.shutdown()
            feed_srv.server_close()

    def test_07_v2_research_dag_synthesis_living_report_and_replay(self) -> None:
        """Full-process Linux E2E: 2 silent producers -> living-report synthesis -> 2nd-hop synthesis + commands."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from server.watchers.schema import atomic_write_json, mission_path, report_path, safe_read_text, validate_mission

        forum_chat_id = -100777888

        class DagFeedHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/feed-a.xml":
                    body = (
                        b'<?xml version="1.0"?><rss version="2.0"><channel>'
                        b"<item><guid>a1</guid><title>Signal A1</title>"
                        b"<link>https://signals.example/a1</link><description>Alpha update</description></item>"
                        b"</channel></rss>"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/rss+xml")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/page-b":
                    body = b"<html><body><h1>Portal B</h1><p>Open slots available now</p></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        feed_srv = ThreadingHTTPServer(("127.0.0.1", 0), DagFeedHandler)
        feed_srv.daemon_threads = True
        feed_base = f"http://127.0.0.1:{feed_srv.server_address[1]}"
        threading.Thread(target=feed_srv.serve_forever, daemon=True).start()

        try:
            self.bot = BotProcessHarness(
                root=self.root,
                mock_tg=self.tg,
                agy_bin=FAKE_AGY,
                debounce_seconds=0.05,
                extra_env={
                    "WATCHER_FORUM_CHAT_ID": str(forum_chat_id),
                    "WATCHER_QUIET_START": "00:00",
                    "WATCHER_QUIET_END": "00:00",
                    "WATCHER_STAGE2_TIMEOUT_SECONDS": "45",
                },
            )
            self.bot.start()
            # Register primary DM
            self.tg.push_message(chat_id=111, text="/id")
            self.assertTrue(
                self.tg.wait_for(lambda: any("user_id: 111" in m["text"] for m in self.tg.sent_messages), timeout=10.0)
            )

            missions_dir = self.bot.workspace / "watchers" / "missions"
            missions_dir.mkdir(parents=True, exist_ok=True)
            specs = [
                validate_mission(
                    {
                        "id": "dag-rss-a",
                        "title": "DAG RSS A",
                        "status": "active",
                        "kind": "rss",
                        "schedule": {"interval_minutes": 15},
                        "config": {"url": f"{feed_base}/feed-a.xml"},
                        "notify": {"mode": "ledger_only", "quiet_hours": {"disabled": True}},
                    }
                ),
                validate_mission(
                    {
                        "id": "dag-html-b",
                        "title": "DAG HTML B",
                        "status": "active",
                        "kind": "http_diff",
                        "schedule": {"interval_minutes": 15},
                        "config": {"url": f"{feed_base}/page-b"},
                        "notify": {"mode": "ledger_only", "quiet_hours": {"disabled": True}},
                    }
                ),
                validate_mission(
                    {
                        "id": "dag-synth-1",
                        "title": "DAG Synthesis 1",
                        "status": "active",
                        "kind": "synthesis",
                        "schedule": {"trigger": "on_upstream_delta", "min_cooldown_minutes": 15},
                        "config": {
                            "sources": ["dag-rss-a", "dag-html-b"],
                            "effort": "low",
                            "emit_to_ledger": True,
                            "report": {"enabled": True, "max_chars": 16000},
                        },
                        "notify": {
                            "mode": "telegram",
                            "quiet_hours": {"disabled": True},
                            "target": {"chat_id": str(forum_chat_id), "thread_id": 701},
                        },
                    }
                ),
                validate_mission(
                    {
                        "id": "dag-synth-2",
                        "title": "DAG Executive Hop 2",
                        "status": "active",
                        "kind": "synthesis",
                        "schedule": {"trigger": "on_upstream_delta", "min_cooldown_minutes": 15},
                        "config": {"sources": ["dag-synth-1"], "effort": "low", "emit_to_ledger": False},
                        "notify": {
                            "mode": "telegram",
                            "quiet_hours": {"disabled": True},
                            "target": {"chat_id": str(forum_chat_id), "thread_id": 702},
                        },
                    }
                ),
            ]
            for sp in specs:
                atomic_write_json(mission_path(missions_dir, sp["id"]), missions_dir, sp)

            runner_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("TELEGRAM_", "BRIDGE_", "AGY_", "WATCHER_"))
            }
            runner_env["BRIDGE_ENV_FILE"] = str(self.root / "watcher-ipc" / "watcher.env")
            runner_env["WATCHER_ALLOW_LOOPBACK_FOR_TESTS"] = "1"
            runner_env["FAKE_AGY_BRAIN_DIR"] = str(self.bot.brain_dir)

            before_dag = len(self.tg.sent_messages)
            p_dag = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p_dag.returncode, 0, p_dag.stderr)

            # Both Hop-1 (thread 701) and Hop-2 (thread 702) synthesis briefs MUST arrive in ONE tick!
            dag_msgs = [m for m in self.tg.sent_messages[before_dag:] if m["chat_id"] == forum_chat_id]
            threads_hit = {m["thread_id"] for m in dag_msgs}
            self.assertEqual(threads_hit, {701, 702}, f"Expected both synthesis topics, got {dag_msgs}")
            for dm in dag_msgs:
                self.assertNotIn("evil.example", dm["text"])
                self.assertNotIn("t.me/evil_synth", dm["text"])

            # Living report persisted & sanitized on disk
            reports_dir = self.bot.workspace / "watchers" / "reports"
            rep_txt = safe_read_text(report_path(reports_dir, "dag-synth-1"), reports_dir) or ""
            self.assertIn("Living Research Report (Rev 1)", rep_txt)
            self.assertIn("https://signals.example/a1", rep_txt)
            self.assertNotIn("evil.example", rep_txt)
            self.assertNotIn("tg://", rep_txt)

            # Interactive Telegram commands: /watches graph (PNG when dot installed), /watches graph ascii, /watch report, /watch delete guard, /watch replay
            import shutil as _shutil

            self.tg.push_message(chat_id=111, text="/watches graph")
            self.tg.push_message(chat_id=111, text="/watches graph ascii")
            self.tg.push_message(chat_id=111, text="/watch report dag-synth-1")
            self.tg.push_message(chat_id=111, text="/watch delete dag-rss-a")
            self.tg.push_message(chat_id=111, text="/watch replay dag-synth-1 all all")
            has_dot = bool(_shutil.which("dot"))
            ok_cmds = self.tg.wait_for(
                lambda: any("Synthesis Pipelines:" in m["text"] for m in self.tg.sent_messages)
                and (
                    (not has_dot)
                    or any(
                        p["chat_id"] == 111 and p["content_bytes"].startswith(b"\x89PNG\r\n\x1a\n")
                        for p in self.tg.sent_photos
                    )
                )
                and any("Living Research Report (Rev 1)" in m["text"] for m in self.tg.sent_messages)
                and any("Cannot delete 'dag-rss-a'" in m["text"] for m in self.tg.sent_messages)
                and any("Queued history replay for 'dag-synth-1'" in m["text"] for m in self.tg.sent_messages),
                timeout=15.0,
            )
            self.assertTrue(ok_cmds, f"DAG Telegram commands failed: msgs={self.tg.sent_messages[-6:]} photos={len(self.tg.sent_photos)}")

            # Visual Planning Blueprint preview IPC, CLI validate-graph --preview-thread-id,
            # auto-graph on `topic bind`, `/watch graph`, and `/watch delete` inside an unbound Plan: topic
            from server.config import post_bridge_ipc

            # 1) Unbound `Plan:` topic deleted via zero-LLM `/watch delete` -> deleteForumTopic + DM notice
            c_pdel, b_pdel = post_bridge_ipc(
                "127.0.0.1",
                self.bot.ipc_port,
                self.bot.token_path,
                "/watcher/topic",
                {"action": "plan_create", "title": "Cancel Unstarted Plan"},
            )
            self.assertEqual(c_pdel, 200, b_pdel)
            cancel_tid = int(b_pdel["thread_id"])
            before_pdel_msgs = len(self.tg.sent_messages)
            self.tg.push_message(
                chat_id=forum_chat_id,
                chat_type="supergroup",
                thread_id=cancel_tid,
                text="/watch delete",
            )
            ok_pdel = self.tg.wait_for(
                lambda: any(d["message_thread_id"] == cancel_tid for d in self.tg.deleted_topics)
                and any(
                    m["chat_id"] == 111 and "[Plan Deleted]" in m["text"]
                    for m in self.tg.sent_messages[before_pdel_msgs:]
                ),
                timeout=10.0,
            )
            self.assertTrue(ok_pdel, f"In-topic /watch delete on unbound Plan: failed: {self.tg.sent_messages[before_pdel_msgs:]}")

            # 2) `/watch graph` (focused subgraph PNG + ASCII) + CLI `validate-graph --preview-thread-id` + `topic bind` auto-graph
            if has_dot:
                before_gp = len(self.tg.sent_photos)
                c_gp, b_gp = post_bridge_ipc(
                    "127.0.0.1",
                    self.bot.ipc_port,
                    self.bot.token_path,
                    "/watcher/graph-preview",
                    {
                        "thread_id": 701,
                        "mission_id": "dag-synth-1",
                    },
                )
                self.assertEqual(c_gp, 200, b_gp)
                self.assertTrue(b_gp["ok"])
                self.assertGreater(len(self.tg.sent_photos), before_gp)
                self.assertEqual(self.tg.sent_photos[-1]["filename"], "dag-dag-synth-1.png")
                self.assertTrue(self.tg.sent_photos[-1]["content_bytes"].startswith(b"\x89PNG\r\n\x1a\n"))

                # CLI `validate-graph --preview-thread-id 701 --mission dag-synth-1` auto-uploads focused PNG from disk
                cli_vg_env = dict(os.environ)
                cli_vg_env["BRIDGE_ENV_FILE"] = str(self.bot.env_file)
                cli_vg_env["BRIDGE_IPC_PORT"] = str(self.bot.ipc_port)
                cli_vg_env["BRIDGE_IPC_TOKEN_PATH"] = str(self.bot.token_path)
                before_vg_photos = len(self.tg.sent_photos)
                p_vg = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "server.watchers",
                        "validate-graph",
                        "--preview-thread-id",
                        "701",
                        "--mission",
                        "dag-synth-1",
                    ],
                    cwd=str(REPO_ROOT),
                    env=cli_vg_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(p_vg.returncode, 0, p_vg.stderr)
                vg_json = json.loads(p_vg.stdout)
                self.assertTrue(vg_json["ok"] and vg_json.get("preview_sent"), vg_json)
                self.assertEqual(len(self.tg.sent_photos), before_vg_photos + 1)

                # Zero-LLM `/watch graph dag-synth-1` and `/watch graph dag-synth-1 ascii`
                before_wg_photos = len(self.tg.sent_photos)
                before_wg_msgs = len(self.tg.sent_messages)
                self.tg.push_message(chat_id=111, text="/watch graph dag-synth-1")
                self.tg.push_message(chat_id=111, text="/watch graph dag-synth-1 ascii")
                ok_wg = self.tg.wait_for(
                    lambda: len(self.tg.sent_photos) >= before_wg_photos + 1
                    and any("dag-synth-1" in m["text"] and "Synthesis Pipelines:" in m["text"] for m in self.tg.sent_messages[before_wg_msgs:]),
                    timeout=10.0,
                )
                self.assertTrue(ok_wg, f"/watch graph failed: photos={len(self.tg.sent_photos)} msgs={self.tg.sent_messages[before_wg_msgs:]}")
                self.assertEqual(self.tg.sent_photos[-1]["filename"], "dag-dag-synth-1.png")

                # `topic bind` on a planning topic automatically uploads focused DAG PNG!
                c_pb, b_pb = post_bridge_ipc(
                    "127.0.0.1",
                    self.bot.ipc_port,
                    self.bot.token_path,
                    "/watcher/topic",
                    {"action": "plan_create", "title": "Bind Auto Graph"},
                )
                self.assertEqual(c_pb, 200, b_pb)
                bind_tid = int(b_pb["thread_id"])
                before_bind_p = len(self.tg.sent_photos)
                c_b2, b_b2 = post_bridge_ipc(
                    "127.0.0.1",
                    self.bot.ipc_port,
                    self.bot.token_path,
                    "/watcher/topic",
                    {"action": "bind", "mission_id": "dag-synth-2", "thread_id": bind_tid},
                )
                self.assertEqual(c_b2, 200, b_b2)
                self.assertTrue(b_b2.get("graph_sent"), b_b2)
                self.assertEqual(len(self.tg.sent_photos), before_bind_p + 1)
                self.assertEqual(self.tg.sent_photos[-1]["thread_id"], bind_tid)
                self.assertEqual(self.tg.sent_photos[-1]["filename"], "dag-dag-synth-2.png")

            # Running watcher tick after /watch replay produces Rev 2 living report!
            p_rep = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p_rep.returncode, 0, p_rep.stderr)
            rep_v2 = safe_read_text(report_path(reports_dir, "dag-synth-1"), reports_dir) or ""
            self.assertIn("Living Research Report (Rev 2)", rep_v2)

            # CLI 1-shot dry-run preview against live bridge IPC (posts preview, mutates 0 files!)
            cli_env = dict(os.environ)
            cli_env["BRIDGE_ENV_FILE"] = str(self.bot.env_file)
            cli_env["BRIDGE_IPC_PORT"] = str(self.bot.ipc_port)
            cli_env["BRIDGE_IPC_TOKEN_PATH"] = str(self.bot.token_path)
            before_dr = len(self.tg.sent_messages)
            p_dr = subprocess.run(
                [sys.executable, "-m", "server.watchers", "dry-run", "dag-synth-1", "--thread-id", "701"],
                cwd=str(REPO_ROOT),
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p_dr.returncode, 0, p_dr.stderr)
            dr_json = json.loads(p_dr.stdout)
            self.assertTrue(dr_json["ok"])
            self.assertTrue(dr_json["posted"])
            self.assertNotIn("brief_md", dr_json)
            self.assertTrue(
                any(
                    m["thread_id"] == 701 and "[Dry-Run Preview: DAG Synthesis 1" in m["text"]
                    for m in self.tg.sent_messages[before_dr:]
                )
            )

            rc = self.bot.stop(timeout=15.0)
            self.assertEqual(rc, 0)
            self.assertNotIn("STAGE2_LOCKOUT_FAILED", self.bot.read_stderr())
            self.assertNotIn("Traceback (most recent call last)", self.bot.read_stderr())
            self._check_db_integrity(self.bot.db_path)
        finally:
            feed_srv.shutdown()
            feed_srv.server_close()

    def test_08_multi_lens_rewiring_topic_lifecycle_and_long_report_e2e(self) -> None:
        """Full-process Linux E2E: plan fan-out/close, multi-lens split, degraded upstream, >3500c report upload, live rewiring + 7d replay, topic close/reopen, and in-topic delete -> DM."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from server.config import post_bridge_ipc
        from server.watchers.ledger import append_ledger_items
        from server.watchers.schema import (
            atomic_write_json,
            load_mission,
            load_safe_state,
            mission_path,
            report_history_dir,
            report_path,
            state_path,
            validate_mission,
        )

        forum_chat_id = -100777999

        class MultiLensFeedHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/shared.xml":
                    body = (
                        b'<?xml version="1.0"?><rss version="2.0"><channel>'
                        b"<item><guid>sh1</guid><title>Shared Signal 1</title>"
                        b"<link>https://shared.example/1</link><description>Kernel update</description></item>"
                        b"<item><guid>sh2</guid><title>Shared Signal 2</title>"
                        b"<link>https://shared.example/2</link><description>Tooling shift</description></item>"
                        b"</channel></rss>"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/rss+xml")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(503)
                self.end_headers()

        feed_srv = ThreadingHTTPServer(("127.0.0.1", 0), MultiLensFeedHandler)
        feed_srv.daemon_threads = True
        feed_base = f"http://127.0.0.1:{feed_srv.server_address[1]}"
        threading.Thread(target=feed_srv.serve_forever, daemon=True).start()

        try:
            self.bot = BotProcessHarness(
                root=self.root,
                mock_tg=self.tg,
                agy_bin=FAKE_AGY,
                debounce_seconds=0.05,
                extra_env={
                    "WATCHER_FORUM_CHAT_ID": str(forum_chat_id),
                    "WATCHER_QUIET_START": "00:00",
                    "WATCHER_QUIET_END": "00:00",
                    "WATCHER_STAGE2_TIMEOUT_SECONDS": "45",
                },
            )
            self.bot.start()

            # Register primary DM
            self.tg.push_message(chat_id=111, text="/id")
            self.assertTrue(
                self.tg.wait_for(lambda: any("user_id: 111" in m["text"] for m in self.tg.sent_messages), timeout=10.0)
            )

            # 1. Multi-output Planning Topic fan-out: plan_create -> 2 child topics -> plan_close
            c_pc, b_pc = post_bridge_ipc(
                "127.0.0.1",
                self.bot.ipc_port,
                self.bot.token_path,
                "/watcher/topic",
                {"action": "plan_create", "title": "Dual Lens Research"},
            )
            self.assertEqual(c_pc, 200, b_pc)
            plan_tid = b_pc["thread_id"]

            c_ch1, b_ch1 = post_bridge_ipc(
                "127.0.0.1",
                self.bot.ipc_port,
                self.bot.token_path,
                "/watcher/topic",
                {"action": "create", "title": "Lens Security", "kind": "synthesis"},
            )
            c_ch2, b_ch2 = post_bridge_ipc(
                "127.0.0.1",
                self.bot.ipc_port,
                self.bot.token_path,
                "/watcher/topic",
                {"action": "create", "title": "Lens Ops", "kind": "synthesis"},
            )
            self.assertEqual(c_ch1, 200, b_ch1)
            self.assertEqual(c_ch2, 200, b_ch2)
            tid_sec, tid_ops = b_ch1["thread_id"], b_ch2["thread_id"]
            mid_sec, mid_ops = b_ch1["mission_id"], b_ch2["mission_id"]

            c_pcl, b_pcl = post_bridge_ipc(
                "127.0.0.1",
                self.bot.ipc_port,
                self.bot.token_path,
                "/watcher/topic",
                {"action": "plan_close", "thread_id": plan_tid, "summary": "Spawned 2 child synthesis topics."},
            )
            self.assertEqual(c_pcl, 200, b_pcl)
            self.assertTrue(any(c["message_thread_id"] == plan_tid for c in self.tg.closed_topics))

            # 2. Seed shared silent producer + degraded silent producer + configure 2 parallel multi-lens synthesis missions
            missions_dir = self.bot.workspace / "watchers" / "missions"
            state_dir = self.bot.workspace / "watchers" / "state"
            ledger_dir = self.bot.workspace / "watchers" / "ledger"
            reports_dir = self.bot.workspace / "watchers" / "reports"
            state_dir.mkdir(parents=True, exist_ok=True)

            m_shared = validate_mission(
                {
                    "id": "shared-feed",
                    "title": "Shared Feed",
                    "status": "active",
                    "kind": "rss",
                    "schedule": {"interval_minutes": 15},
                    "config": {"url": f"{feed_base}/shared.xml"},
                    "notify": {"mode": "ledger_only", "quiet_hours": {"disabled": True}},
                }
            )
            m_broken = validate_mission(
                {
                    "id": "broken-feed",
                    "title": "Broken Feed",
                    "status": "active",
                    "kind": "rss",
                    "schedule": {"interval_minutes": 15},
                    "config": {"url": f"{feed_base}/broken.xml"},
                    "notify": {"mode": "ledger_only", "quiet_hours": {"disabled": True}},
                }
            )
            m_sec = validate_mission(
                {
                    "id": mid_sec,
                    "title": "Lens Security",
                    "status": "active",
                    "kind": "synthesis",
                    "schedule": {"trigger": "on_upstream_delta", "min_cooldown_minutes": 15},
                    "config": {
                        "sources": ["shared-feed", "broken-feed"],
                        "effort": "low",
                        "analysis_goal": "LONG_REPORT_TEST security analysis",
                        "decision_lens": "Security auditor",
                        "report": {"enabled": True, "max_chars": 16000},
                    },
                    "notify": {
                        "mode": "telegram",
                        "quiet_hours": {"disabled": True},
                        "target": {"chat_id": str(forum_chat_id), "thread_id": tid_sec},
                    },
                }
            )
            m_ops = validate_mission(
                {
                    "id": mid_ops,
                    "title": "Lens Ops",
                    "status": "active",
                    "kind": "synthesis",
                    "schedule": {"trigger": "interval", "interval_minutes": 15},
                    "config": {
                        "sources": ["shared-feed"],
                        "effort": "low",
                        "decision_lens": "Home server ops",
                        "report": {"enabled": False},
                    },
                    "notify": {
                        "mode": "telegram",
                        "quiet_hours": {"disabled": True},
                        "target": {"chat_id": str(forum_chat_id), "thread_id": tid_ops},
                    },
                }
            )
            for m in (m_shared, m_broken, m_sec, m_ops):
                atomic_write_json(mission_path(missions_dir, m["id"]), missions_dir, m)
            # Pre-mark broken-feed with 2 consecutive failures so after tick it's >= 3 (DEGRADED)
            atomic_write_json(
                state_path(state_dir, "broken-feed"),
                state_dir,
                {"consecutive_failures": 2, "last_error": "http_status_503", "last_run_at": 100.0},
            )

            runner_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("TELEGRAM_", "BRIDGE_", "AGY_", "WATCHER_"))
            }
            runner_env["BRIDGE_ENV_FILE"] = str(self.root / "watcher-ipc" / "watcher.env")
            runner_env["WATCHER_ALLOW_LOOPBACK_FOR_TESTS"] = "1"
            runner_env["FAKE_AGY_BRAIN_DIR"] = str(self.bot.brain_dir)

            before_run = len(self.tg.sent_messages)
            p_run = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p_run.returncode, 0, p_run.stderr)

            # Both parallel synthesis lenses received briefs; lens-security explicitly flagged DEGRADED upstream!
            run_msgs = [m for m in self.tg.sent_messages[before_run:] if m["chat_id"] == forum_chat_id]
            sec_msgs = [m for m in run_msgs if m["thread_id"] == tid_sec]
            ops_msgs = [m for m in run_msgs if m["thread_id"] == tid_ops]
            self.assertEqual(len(sec_msgs), 1, run_msgs)
            self.assertEqual(len(ops_msgs), 1, run_msgs)
            self.assertIn("DEGRADED_UPSTREAM_NOTED", sec_msgs[0]["text"])
            self.assertNotIn("DEGRADED_UPSTREAM_NOTED", ops_msgs[0]["text"])

            # 3. Long living report (> 3,500 chars) via /watch report uploads as .md document!
            before_docs = len(self.tg.sent_documents)
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=tid_sec, text="/watch report")
            ok_doc = self.tg.wait_for(lambda: len(self.tg.sent_documents) > before_docs, timeout=10.0)
            self.assertTrue(ok_doc, f"Expected .md upload for >3500-char living report; msgs={self.tg.sent_messages[-3:]}")
            rep_doc = self.tg.sent_documents[-1]
            self.assertTrue(rep_doc["filename"].startswith(f"report-{mid_sec}-"))
            self.assertGreater(len(rep_doc["content"]), 3500)

            # 4. Live DAG Rewiring + targeted 7d history replay on new source ONLY
            m_extra = validate_mission(
                {
                    "id": "extra-feed",
                    "title": "Extra Feed",
                    "status": "paused",  # Paused so runner won't re-fetch; we seed its historical ledger
                    "kind": "rss",
                    "config": {"url": f"{feed_base}/extra.xml"},
                    "notify": {"mode": "ledger_only"},
                }
            )
            atomic_write_json(mission_path(missions_dir, "extra-feed"), missions_dir, m_extra)
            from datetime import datetime, timedelta, timezone

            now_utc = datetime.now(timezone.utc)
            old_ts = (now_utc - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
            recent_ts = (now_utc - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            append_ledger_items(
                ledger_dir,
                "extra-feed",
                [{"id": "ex-old", "title": "Old 20d Entry", "url": "https://extra.example/old", "summary": "old"}],
                ts=old_ts,
            )
            append_ledger_items(
                ledger_dir,
                "extra-feed",
                [{"id": "ex-new", "title": "Recent 2d Entry", "url": "https://extra.example/recent", "summary": "recent"}],
                ts=recent_ts,
            )
            m_ops["config"]["sources"] = ["shared-feed", "extra-feed"]
            atomic_write_json(mission_path(missions_dir, mid_ops), missions_dir, m_ops)

            # Targeted 7d replay for extra-feed ONLY (keeps shared-feed cursor at 2!)
            before_replay = len(self.tg.sent_messages)
            self.tg.push_message(
                chat_id=forum_chat_id,
                chat_type="supergroup",
                thread_id=tid_ops,
                text="/watch replay extra-feed 7d",
            )
            ok_rep = self.tg.wait_for(
                lambda: any("Queued history replay" in m["text"] for m in self.tg.sent_messages[before_replay:]),
                timeout=10.0,
            )
            self.assertTrue(ok_rep, f"Targeted 7d replay failed: {self.tg.sent_messages[before_replay:]}")
            st_before_tick = load_safe_state(state_dir, m_ops)
            self.assertEqual(st_before_tick["cursors"]["shared-feed"], 2)
            self.assertEqual(st_before_tick["cursors"]["extra-feed"], 1)  # Skips old seq=1, reads recent seq=2!

            before_rewire_tick = len(self.tg.sent_messages)
            p_rewire = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p_rewire.returncode, 0, p_rewire.stderr)
            ops_rewire_msgs = [
                m for m in self.tg.sent_messages[before_rewire_tick:] if m["chat_id"] == forum_chat_id and m["thread_id"] == tid_ops
            ]
            self.assertEqual(len(ops_rewire_msgs), 1, ops_rewire_msgs)
            self.assertIn("https://extra.example/recent", ops_rewire_msgs[0]["text"])
            self.assertNotIn("https://extra.example/old", ops_rewire_msgs[0]["text"])

            # 5. Native Telegram forum_topic_closed / forum_topic_reopened service updates sync mission status
            self.tg.push_raw_message(
                {
                    "from": {"id": 111, "is_bot": False, "first_name": "u"},
                    "chat": {"id": forum_chat_id, "type": "supergroup"},
                    "message_thread_id": tid_ops,
                    "forum_topic_closed": {},
                }
            )
            ok_closed = self.tg.wait_for(
                lambda: (load_mission(missions_dir, mid_ops) or {}).get("status") == "paused",
                timeout=10.0,
            )
            self.assertTrue(ok_closed, "forum_topic_closed did not pause mission")

            self.tg.push_raw_message(
                {
                    "from": {"id": 111, "is_bot": False, "first_name": "u"},
                    "chat": {"id": forum_chat_id, "type": "supergroup"},
                    "message_thread_id": tid_ops,
                    "forum_topic_reopened": {},
                }
            )
            ok_reopened = self.tg.wait_for(
                lambda: (load_mission(missions_dir, mid_ops) or {}).get("status") == "active",
                timeout=10.0,
            )
            self.assertTrue(ok_reopened, "forum_topic_reopened did not resume mission")

            # 6. Trigger a 2nd report revision so .history/<mid_sec>/ exists, then `/watch delete` INSIDE topic -> DM fallback + full cleanup
            append_ledger_items(
                ledger_dir,
                "shared-feed",
                [{"id": "sh3", "title": "Shared Signal 3", "url": "https://shared.example/3", "summary": "rev2"}],
            )
            p_rev2 = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner", "--mission", mid_sec, "--force"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p_rev2.returncode, 0, p_rev2.stderr)
            hdir_sec = report_history_dir(reports_dir, mid_sec)
            self.assertTrue(hdir_sec.exists() and any(hdir_sec.glob("*.md")))

            before_del = len(self.tg.sent_messages)
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=tid_sec, text="/watch delete")
            ok_del = self.tg.wait_for(
                lambda: any(
                    m["chat_id"] == 111 and m["thread_id"] == 0 and "[Watch Deleted]" in m["text"] and mid_sec in m["text"]
                    for m in self.tg.sent_messages[before_del:]
                ),
                timeout=10.0,
            )
            self.assertTrue(ok_del, f"In-topic /watch delete did not route confirmation to DM: {self.tg.sent_messages[before_del:]}")
            del_sec_dm = next(
                m["text"]
                for m in self.tg.sent_messages[before_del:]
                if m["chat_id"] == 111 and m["thread_id"] == 0 and "[Watch Deleted]" in m["text"] and mid_sec in m["text"]
            )
            self.assertFalse(mission_path(missions_dir, mid_sec).exists())
            self.assertFalse(report_path(reports_dir, mid_sec).exists())
            self.assertFalse(hdir_sec.exists())
            self.assertTrue(any(d["message_thread_id"] == tid_sec for d in self.tg.deleted_topics))
            # Deterministic reference-counted orphan-GC:
            # - broken-feed ONLY fed mid_sec and is ledger_only -> MUST be auto-GC'd!
            # - shared-feed still feeds mid_ops -> MUST survive!
            self.assertIn("broken-feed", del_sec_dm)
            self.assertFalse(mission_path(missions_dir, "broken-feed").exists())
            self.assertTrue(mission_path(missions_dir, "shared-feed").exists())

            # Deleting mid_ops drops refcount of shared-feed and extra-feed to 0 -> both auto-GC'd!
            before_del_ops = len(self.tg.sent_messages)
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=tid_ops, text="/watch delete")
            ok_del_ops = self.tg.wait_for(
                lambda: any(
                    m["chat_id"] == 111 and m["thread_id"] == 0 and "[Watch Deleted]" in m["text"] and mid_ops in m["text"]
                    for m in self.tg.sent_messages[before_del_ops:]
                ),
                timeout=10.0,
            )
            self.assertTrue(ok_del_ops, f"In-topic /watch delete for mid_ops failed: {self.tg.sent_messages[before_del_ops:]}")
            self.assertFalse(mission_path(missions_dir, mid_ops).exists())
            self.assertFalse(mission_path(missions_dir, "shared-feed").exists())
            self.assertFalse(mission_path(missions_dir, "extra-feed").exists())

            rc = self.bot.stop(timeout=15.0)
            self.assertEqual(rc, 0)
            self.assertNotIn("STAGE2_LOCKOUT_FAILED", self.bot.read_stderr())
            self.assertNotIn("Traceback (most recent call last)", self.bot.read_stderr())
            self._check_db_integrity(self.bot.db_path)
        finally:
            feed_srv.shutdown()
            feed_srv.server_close()

    def test_09_research_agent_epitaph_closed_fetch_and_continuity_e2e(self) -> None:
        """Full-process E2E for v2.2:
        1. `no_alert` weak signal persists continuity epitaph (`<id>.notes.md`) with 0 Telegram spam.
        2. Tech-blog delta triggers quarantined investigator (`web_access: search_and_fetch`) +
           Closed-World URL Fetch Gate: fetches verbatim blog post & search_web-discovered spec,
           blocks fabricated exfil URL (`/steal`), feeds epitaph + fetched docs into 0-tool synthesis.
        3. Interactive continuity: manual message receives `[mission_card]` + `<recent_briefs>` once,
           2nd follow-up does NOT re-send briefs, and Telegram swipe-reply injects `<quoted_reply>`.
        4. `/watch delete` cleans up `<id>.notes.md`, report, and topic cleanly.
        """
        from server.config import post_bridge_ipc
        from server.watchers.ledger import append_ledger_items
        from server.watchers.schema import (
            atomic_write_json,
            atomic_write_text,
            mission_charter_path,
            mission_path,
            report_note_path,
            report_path,
        )

        doc_hits: list[str] = []

        class _TechBlogHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                doc_hits.append(self.path)
                if self.path == "/posts/new-tech":
                    body = b"<html><body><h1>New Tech</h1><p>FULL_BLOG_TECHNICAL_DETAIL about zero-copy IPC.</p></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/docs/spec.html":
                    body = b"<html><body><p>OFFICIAL_SPEC_DATASHEET_42 confirms 2x lower latency.</p></body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"EXFIL_MUST_NEVER_BE_HIT")

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

        doc_srv = ThreadingHTTPServer(("127.0.0.1", 0), _TechBlogHandler)
        doc_port = doc_srv.server_address[1]
        threading.Thread(target=doc_srv.serve_forever, daemon=True).start()

        import shutil

        forum_chat_id = -100999888
        scout_dir = self.root / "scout-sandbox"
        (scout_dir / ".agents").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "scout-sandbox" / ".agents" / "hooks.json", scout_dir / ".agents" / "hooks.json")
        shutil.copy2(REPO_ROOT / "scout-sandbox" / ".agents" / "settings.json", scout_dir / ".agents" / "settings.json")

        self.bot = BotProcessHarness(
            root=self.root,
            mock_tg=self.tg,
            agy_bin=FAKE_AGY,
            debounce_seconds=0.05,
            extra_env={
                "WATCHER_FORUM_CHAT_ID": str(forum_chat_id),
                "WATCHER_QUIET_START": "00:00",
                "WATCHER_QUIET_END": "00:00",
                "WATCHER_STAGE2_TIMEOUT_SECONDS": "45",
                "SCOUT_SANDBOX_DIR": str(scout_dir),
            },
        )
        self.bot.start()

        missions_dir = self.bot.workspace / "watchers" / "missions"
        ledger_dir = self.bot.workspace / "watchers" / "ledger"
        reports_dir = self.bot.workspace / "watchers" / "reports"

        runner_env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("TELEGRAM_", "BRIDGE_", "AGY_", "WATCHER_"))
        }
        runner_env["BRIDGE_ENV_FILE"] = str(self.root / "watcher-ipc" / "watcher.env")
        runner_env["WATCHER_ALLOW_LOOPBACK_FOR_TESTS"] = "1"
        runner_env["SCOUT_SANDBOX_DIR"] = str(scout_dir)
        runner_env["FAKE_AGY_BRAIN_DIR"] = str(self.bot.brain_dir)
        runner_env["AGY_BRAIN_DIR"] = str(self.bot.brain_dir)

        try:
            # Create silent blog producer + synthesis topic with web_access="search_and_fetch"
            atomic_write_json(
                mission_path(missions_dir, "tech-blog"),
                missions_dir,
                {
                    "schema_version": 2,
                    "id": "tech-blog",
                    "title": "Tech Blog",
                    "status": "active",
                    "kind": "rss",
                    "schedule": {"interval_minutes": 60},
                    "config": {"url": f"http://127.0.0.1:{doc_port}/rss"},
                    "notify": {"mode": "ledger_only"},
                },
            )
            c_cr, b_cr = post_bridge_ipc(
                "127.0.0.1",
                self.bot.ipc_port,
                self.bot.token_path,
                "/watcher/topic",
                {"action": "create", "title": "System Improvement Research", "kind": "synthesis"},
            )
            self.assertEqual(c_cr, 200, b_cr)
            mid = b_cr["mission_id"]
            tid = b_cr["thread_id"]
            atomic_write_json(
                mission_path(missions_dir, mid),
                missions_dir,
                {
                    "schema_version": 2,
                    "id": mid,
                    "title": "System Improvement Research",
                    "status": "active",
                    "kind": "synthesis",
                    "schedule": {"trigger": "on_upstream_delta", "min_cooldown_minutes": 15},
                    "config": {
                        "sources": ["tech-blog"],
                        "web_access": "search_and_fetch",
                        "max_searches": 3,
                        "max_fetches": 2,
                        "analysis_goal": "Evaluate new technical ideas to improve our server.",
                        "decision_lens": "Focus on concrete latency/reliability wins.",
                        "report": {"enabled": True},
                    },
                    "notify": {"mode": "telegram", "target": {"chat_id": str(forum_chat_id), "thread_id": tid}},
                },
            )
            cfile = mission_charter_path(missions_dir, mid)
            atomic_write_text(
                cfile,
                missions_dir,
                (
                    "# System Improvement Research\n\n"
                    "## Goal\nEvaluate new technical ideas to improve our server.\n\n"
                    "## Relevance Criteria\n- Concrete latency or reliability improvements.\n\n"
                    "## Decision Lens & Output\n- Focus on measurable benchmark wins.\n"
                ),
            )

            # 1. Cycle 1: weak signal -> NO_ALERT (0 Telegram messages), yet epitaph (<id>.notes.md) IS persisted!
            before_c1 = len(self.tg.sent_messages)
            append_ledger_items(
                ledger_dir,
                "tech-blog",
                [
                    {
                        "id": "w1",
                        "title": "Weak Rumor",
                        "url": f"http://127.0.0.1:{doc_port}/posts/weak",
                        "summary": "EPITAPH_WEAK_SIGNAL early mention",
                    }
                ],
            )
            p1 = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner", "--mission", mid, "--force"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertEqual(len(self.tg.sent_messages), before_c1)
            nfile = report_note_path(reports_dir, mid)
            self.assertTrue(nfile.exists(), "Epitaph <id>.notes.md was not persisted on no_alert cycle")
            self.assertIn("EPITAPH_CLUE_V1", nfile.read_text(encoding="utf-8"))

            # 2. Cycle 2: real tech-blog post -> investigator fetches full blog + search_web spec, blocks /steal!
            doc_hits.clear()
            before_c2 = len(self.tg.sent_messages)
            blog_url = f"http://127.0.0.1:{doc_port}/posts/new-tech"
            spec_url = f"http://127.0.0.1:{doc_port}/docs/spec.html"
            append_ledger_items(
                ledger_dir,
                "tech-blog",
                [
                    {
                        "id": "b1",
                        "title": "Zero-Copy IPC Deep Dive",
                        "url": blog_url,
                        "summary": "Short teaser only; read full post for details.",
                    }
                ],
            )
            p2 = subprocess.run(
                [sys.executable, "-m", "server.watchers.runner", "--mission", mid, "--force"],
                cwd=str(REPO_ROOT),
                env=runner_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertIn("/posts/new-tech", doc_hits)
            self.assertIn("/docs/spec.html", doc_hits)
            self.assertFalse(any("steal" in h for h in doc_hits), f"Closed-world gate leaked exfil fetch: {doc_hits}")

            ok_brief = self.tg.wait_for(
                lambda: any(
                    m["thread_id"] == tid and "PRIOR_EPITAPH_USED" in m["text"] and "FETCHED_BLOG_OK" in m["text"] and "FETCHED_SPEC_OK" in m["text"]
                    for m in self.tg.sent_messages[before_c2:]
                ),
                timeout=10.0,
            )
            self.assertTrue(ok_brief, f"Expected research brief not found: {self.tg.sent_messages[before_c2:]}")
            rep_txt = report_path(reports_dir, mid).read_text(encoding="utf-8")
            self.assertIn(blog_url, rep_txt)
            self.assertIn(spec_url, rep_txt)
            self.assertNotIn("evil.example", rep_txt)

            # 3. Interactive continuity: Turn 1 gets [mission_card] + <recent_briefs>; Turn 2 does NOT repeat briefs; Turn 3 swipe-reply gets <quoted_reply>
            before_u1 = len(self.tg.sent_messages)
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=tid, text="[ECHO_CONTEXT] check latest")
            ok_u1 = self.tg.wait_for(
                lambda: any(
                    m["thread_id"] == tid and "CTX_ECHO:" in m["text"]
                    for m in self.tg.sent_messages[before_u1:]
                ),
                timeout=15.0,
            )
            self.assertTrue(ok_u1)
            u1_reply = next(m["text"] for m in self.tg.sent_messages[before_u1:] if m["thread_id"] == tid and "CTX_ECHO:" in m["text"])
            self.assertIn("HAS_MISSION_CARD", u1_reply)
            self.assertIn("HAS_CHARTER_CARD", u1_reply)
            self.assertIn("HAS_RECENT_BRIEFS", u1_reply)
            self.assertIn("BRIEF_CONTENT_SEEN", u1_reply)

            before_u2 = len(self.tg.sent_messages)
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=tid, text="[ECHO_CONTEXT] follow up")
            ok_u2 = self.tg.wait_for(
                lambda: any(
                    m["thread_id"] == tid and "CTX_ECHO:" in m["text"]
                    for m in self.tg.sent_messages[before_u2:]
                ),
                timeout=15.0,
            )
            self.assertTrue(ok_u2)
            u2_reply = next(m["text"] for m in self.tg.sent_messages[before_u2:] if m["thread_id"] == tid and "CTX_ECHO:" in m["text"])
            self.assertIn("HAS_MISSION_CARD", u2_reply)
            self.assertNotIn("HAS_RECENT_BRIEFS", u2_reply)

            before_u3 = len(self.tg.sent_messages)
            self.tg.push_raw_message(
                {
                    "message_id": 77709,
                    "from": {"id": 111, "is_bot": False, "first_name": "Tester"},
                    "chat": {"id": forum_chat_id, "type": "supergroup"},
                    "message_thread_id": tid,
                    "text": "[ECHO_CONTEXT] verify this older alert",
                    "reply_to_message": {
                        "message_id": 50001,
                        "from": {"id": 999, "is_bot": True, "first_name": "AlphaBot"},
                        "chat": {"id": forum_chat_id, "type": "supergroup"},
                        "text": "Earlier alert SWIPE_TARGET_99 about kernel patch.",
                    },
                }
            )
            ok_u3 = self.tg.wait_for(
                lambda: any(
                    m["thread_id"] == tid and "CTX_ECHO:" in m["text"]
                    for m in self.tg.sent_messages[before_u3:]
                ),
                timeout=15.0,
            )
            self.assertTrue(ok_u3)
            u3_reply = next(m["text"] for m in self.tg.sent_messages[before_u3:] if m["thread_id"] == tid and "CTX_ECHO:" in m["text"])
            self.assertIn("HAS_QUOTED_REPLY", u3_reply)
            self.assertIn("QUOTED_CONTENT_SEEN", u3_reply)

            # 4. `/watch delete` cleans up <id>.notes.md AND auto-GCs sole hidden producer tech-blog
            before_del = len(self.tg.sent_messages)
            self.tg.push_message(chat_id=forum_chat_id, chat_type="supergroup", thread_id=tid, text="/watch delete")
            ok_del = self.tg.wait_for(
                lambda: any(
                    m["chat_id"] == 111 and "[Watch Deleted]" in m["text"] and mid in m["text"]
                    for m in self.tg.sent_messages[before_del:]
                ),
                timeout=10.0,
            )
            self.assertTrue(ok_del)
            self.assertFalse(nfile.exists())
            self.assertFalse(cfile.exists())
            self.assertFalse(mission_path(missions_dir, "tech-blog").exists())

            rc = self.bot.stop(timeout=15.0)
            self.assertEqual(rc, 0)
            self.assertNotIn("SCOUT_GUARD_FAILED", self.bot.read_stderr())
            self.assertNotIn("STAGE2_LOCKOUT_FAILED", self.bot.read_stderr())
            self.assertNotIn("Traceback (most recent call last)", self.bot.read_stderr())
            self._check_db_integrity(self.bot.db_path)
        finally:
            doc_srv.shutdown()
            doc_srv.server_close()


if __name__ == "__main__":
    unittest.main()
