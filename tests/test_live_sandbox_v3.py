# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Opt-in Tier-2 live `agy --sandbox` E2E verification (runs only when RUN_LIVE_AGY_E2E=1)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from server.core.config import ServerConfig
from server.core.db import MissionStore
from server.core.git_ops import apply_staged_ops_and_commit, get_log
from server.core.missions import init_mission, mission_repo_dir
from server.core.scheduler import MissionScheduler
from server.utils.agy_runner import AgyRunner


@unittest.skipUnless(os.environ.get("RUN_LIVE_AGY_E2E") == "1", "Set RUN_LIVE_AGY_E2E=1 to run live agy --sandbox E2E")
class TestLiveAgySandboxV3(unittest.TestCase):
    def test_live_sandbox_run_check_due_and_scrutinizer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missions_dir = tmp / "missions"
            missions_dir.mkdir(parents=True)
            (missions_dir / "GEMINI.md").write_text(
                "# Shared Mission Rules\nBe concise and factual. Never invent URLs.\n",
                encoding="utf-8",
            )
            data_dir = tmp / "data"
            runs_tmp = tmp / "runs_tmp"
            runs_tmp.mkdir(parents=True)

            agy_bin = os.environ.get("AGY_BIN", str(Path.home() / ".local/bin/agy"))
            config = ServerConfig(
                missions_dir=missions_dir,
                db_path=data_dir / "bridge.db",
                ipc_host="127.0.0.1",
                ipc_port=0,
                ipc_token_path=data_dir / "ipc.token",
                agy_bin=agy_bin,
                agy_model=os.environ.get("AGY_MODEL", ""),
                agy_brain_dir=Path(os.environ.get("AGY_BRAIN_DIR", str(Path.home() / ".gemini/antigravity-cli/brain"))),
                agy_timeout_seconds=180,
                timezone_name="America/Los_Angeles",
                runs_tmp_dir=runs_tmp,
                scrutinizer_timeout_seconds=120,
                overseer_timeout_seconds=120,
                use_agy_sandbox=True,
            )
            store = MissionStore(config.db_path)
            runner = AgyRunner(config)
            scheduler = MissionScheduler(config, store, runner)
            try:
                # 1. Create a real mission with a 0-LLM check_due.py
                init_mission(
                    missions_dir,
                    "ai-blog-smoke",
                    title="AI Engineering Blog Monitor (Live Smoke)",
                    trigger="manual",
                    network="private_none",
                    charter_md=(
                        "# AI Engineering Blog Monitor (Live Smoke)\n\n"
                        "## Workflow\n"
                        "1. Read `sources.md` and `state/notes.md`.\n"
                        "2. Write a short status entry to `state/notes.md` noting that the smoke check ran.\n"
                        "3. Write a 3-line summary to `output/latest.md` titled '# AI Blog Smoke Digest' "
                        "confirming the mission completed cleanly.\n"
                        "4. Do NOT modify `workspace/`.\n"
                    ),
                    sources_md="# Data Sources\n- Mock offline feed (smoke test).\n",
                    idle_timeout_seconds=120,
                    max_duration_seconds=180,
                )
                ws = mission_repo_dir(missions_dir, "ai-blog-smoke", "workspace")
                check_due_code = (
                    "import os, sys\n"
                    "flag = os.path.join(os.environ['MISSION_STATE_DIR'], 'notes.md')\n"
                    "print('No new blog updates detected')\n"
                    "sys.exit(10)\n"
                ).encode("utf-8")
                apply_staged_ops_and_commit(
                    ws,
                    [{"rel_path": "scripts/check_due.py", "action": "upsert", "is_executable": False}],
                    inline_payloads={"scripts/check_due.py": check_due_code},
                    commit_message="Add 0-LLM check_due.py",
                )

                # 2. Verify 0-LLM skip works cleanly
                skip_res = scheduler.run_mission_sync("ai-blog-smoke", trigger_kind="schedule", force=False)
                self.assertEqual(skip_res.status, "skipped")

                # 3. Verify live `agy --sandbox` run + real Stage-A + real Stage-B Scrutinizer!
                live_res = scheduler.run_mission_sync("ai-blog-smoke", trigger_kind="manual", force=True)
                self.assertEqual(live_res.status, "succeeded", f"Live run failed: {live_res.error}\n{live_res.overseer_report}")
                out_file = mission_repo_dir(missions_dir, "ai-blog-smoke", "output") / "latest.md"
                self.assertTrue(
                    "output" in live_res.auto_merged or any(pm.repo_name == "output" for pm in live_res.pending_merges),
                    f"Expected output/ to auto-merge or stage pending merge; got summary={live_res.summary}",
                )
                if "output" in live_res.auto_merged:
                    self.assertTrue(out_file.exists())
                    self.assertGreaterEqual(len(get_log(mission_repo_dir(missions_dir, "ai-blog-smoke", "output"))), 2)
            finally:
                scheduler.stop(wait=True)
                store.close()


if __name__ == "__main__":
    unittest.main()
