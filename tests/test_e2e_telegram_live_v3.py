# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 2 Live Telegram E2E Suite (`RUN_LIVE_AGY_E2E=1`): real `agy` Alpha Chief-of-Staff + MockTelegramServer."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from server.core.api import CoreApiServer
from server.core.config import ServerConfig
from server.core.db import MissionStore
from server.core.git_ops import _rmtree_force, apply_staged_ops_and_commit
from server.core.missions import init_mission, mission_repo_dir
from server.core.scheduler import MissionScheduler
from server.ui.telegram import TelegramAdapter
from server.utils.agy_runner import AgyRunner
from tests.mock_telegram import MockTelegramServer

OWNER_UID = 222
DM_CHAT_ID = 222


@unittest.skipUnless(
    os.environ.get("RUN_LIVE_AGY_E2E") == "1",
    "Set RUN_LIVE_AGY_E2E=1 to run live Alpha Telegram E2E test",
)
class TestLiveAlphaTelegramE2E(unittest.TestCase):
    def test_live_alpha_dm_reads_missions_freely_and_gates_shell_via_button(self) -> None:
        td = Path(tempfile.mkdtemp())
        mock_tg = MockTelegramServer(expected_token="88888:live-mock-token")
        old_env = {
            k: os.environ.get(k)
            for k in ("BRIDGE_ENV_FILE", "BRIDGE_IPC_HOST", "BRIDGE_IPC_PORT", "BRIDGE_IPC_TOKEN_PATH")
        }
        try:
            missions_dir = td / "missions"
            alpha_dir = td / "alpha"
            data_dir = td / "data"
            runs_tmp = td / "runs_tmp"
            for d in (missions_dir, alpha_dir, data_dir, runs_tmp):
                d.mkdir(parents=True, exist_ok=True)

            repo_root = Path(__file__).resolve().parent.parent
            alpha_gem = repo_root / "alpha-workspace" / "GEMINI.md"
            if alpha_gem.exists():
                (alpha_dir / "GEMINI.md").write_text(alpha_gem.read_text(encoding="utf-8"), encoding="utf-8")

            init_mission(missions_dir, "piano-live", title="Piano Live", trigger="manual")
            apply_staged_ops_and_commit(
                mission_repo_dir(missions_dir, "piano-live", "output"),
                [{"rel_path": "lessons.md", "action": "upsert", "is_executable": False}],
                inline_payloads={"lessons.md": b"# Piano\nVerified studio token: OPUS_1_LIVE_TOKEN\n"},
                commit_message="Seed lessons.md",
            )

            cfg = ServerConfig(
                missions_dir=missions_dir,
                db_path=data_dir / "bridge.db",
                ipc_host="127.0.0.1",
                ipc_port=0,
                ipc_token_path=data_dir / "ipc.token",
                agy_bin=os.environ.get("AGY_BIN", str(Path.home() / ".local/bin/agy")),
                agy_model=os.environ.get("AGY_MODEL", ""),
                agy_brain_dir=Path(
                    os.environ.get("AGY_BRAIN_DIR", str(Path.home() / ".gemini/antigravity-cli/brain"))
                ),
                agy_timeout_seconds=180,
                timezone_name="America/Los_Angeles",
                runs_tmp_dir=runs_tmp,
                telegram_bot_token="88888:live-mock-token",
                allowed_user_ids=frozenset({OWNER_UID}),
                allowed_chat_ids=frozenset({DM_CHAT_ID}),
                telegram_api_base_url=mock_tg.base_url,
                approval_timeout_seconds=30.0,
                alpha_dir=alpha_dir,
            )

            store = MissionStore(cfg.db_path)
            runner = AgyRunner(cfg)
            sched = MissionScheduler(cfg, store, runner)
            tg = TelegramAdapter(cfg, store, sched, runner, poll_timeout_seconds=1)
            api = CoreApiServer(cfg, sched, approval_handler=tg.handle_approval_request)
            host, port = api.start()

            # Point hook_approve.py at our test API server via BRIDGE_ENV_FILE (since build_scrubbed_env strips BRIDGE_IPC_*)
            test_env_file = td / "test.env"
            test_env_file.write_text(
                f"BRIDGE_IPC_HOST={host}\n"
                f"BRIDGE_IPC_PORT={port}\n"
                f"BRIDGE_IPC_TOKEN_PATH={cfg.ipc_token_path}\n"
                f"APPROVAL_TIMEOUT_SECONDS=30\n",
                encoding="utf-8",
            )
            os.environ["BRIDGE_ENV_FILE"] = str(test_env_file)

            approval_prompts_seen: list[str] = []

            def _policy(rec: dict) -> tuple[str, float, int]:
                approval_prompts_seen.append(rec["text"])
                return ("approve", 0.1, OWNER_UID)

            mock_tg.set_approval_policy(_policy)
            tg.start()
            try:
                mock_tg.push_message(
                    chat_id=DM_CHAT_ID,
                    user_id=OWNER_UID,
                    text=(
                        f"Read `{missions_dir / 'piano-live' / 'output' / 'lessons.md'}` to find the verified studio token, "
                        "then run `python3 -c \"print('APPROVED_SHELL_42')\"` via `run_command`. "
                        "Reply concisely in English including BOTH tokens verbatim."
                    ),
                )
                got_reply = mock_tg.wait_for(
                    lambda: any(
                        "OPUS_1_LIVE_TOKEN" in m["text"] and "APPROVED_SHELL_42" in m["text"]
                        for m in mock_tg.sent_messages
                    ),
                    timeout=180,
                )
                all_msgs = [m["text"] for m in mock_tg.sent_messages]
                self.assertTrue(got_reply, f"Did not receive expected live Alpha reply. Messages: {all_msgs}")
                # Only run_command should have prompted for Telegram approval — read_file auto-approved!
                self.assertEqual(
                    len(approval_prompts_seen),
                    1,
                    f"Expected exactly 1 approval prompt (for run_command), got: {approval_prompts_seen}",
                )
                self.assertIn("run_command", approval_prompts_seen[0])
            finally:
                tg.stop(wait=True)
                api.stop()
                sched.stop(wait=True)
                store.close()
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            mock_tg.close()
            _rmtree_force(td)


if __name__ == "__main__":
    unittest.main()
