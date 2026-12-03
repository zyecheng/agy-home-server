# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 1 Subsystem Suite: Scheduler, Sandbox lifecycle, HTTP/SSE API, CLI, and Health backup."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from server import cli
from server.core.api import CoreApiServer
from server.core.config import post_bridge_ipc
from server.core.db import MissionStore, ScheduleState
from server.core.git_ops import _rmtree_force, apply_staged_ops_and_commit
from server.core.missions import init_mission, load_mission, mission_repo_dir
from server.core.scheduler import MissionScheduler
from server.utils.agy_runner import AgyRunner
from server.utils.health import run_health_check
from tests.fake_agy_v3 import make_fake_agy_bin
from tests.test_helpers_v3 import make_test_config


class TestSchedulerApiCliAndHealth(unittest.TestCase):
    def setUp(self) -> None:
        self._td_path = Path(tempfile.mkdtemp())
        self.fake_bin = make_fake_agy_bin(self._td_path)
        self.log_file = self._td_path / "fake_agy.jsonl"
        self.config = make_test_config(
            self._td_path,
            agy_bin=self.fake_bin,
            tailscale_users=frozenset({"owner@example.com"}),
        )
        self.store = MissionStore(self.config.db_path)
        self.runner = AgyRunner(self.config)
        self.scheduler = MissionScheduler(self.config, self.store, self.runner)
        self._old_env = {k: os.environ.get(k) for k in ("FAKE_AGY_SCENARIO", "FAKE_AGY_LOG")}
        os.environ["FAKE_AGY_LOG"] = str(self.log_file)
        os.environ["FAKE_AGY_SCENARIO"] = "benign"

    def tearDown(self) -> None:
        self.scheduler.stop(wait=True)
        self.store.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _rmtree_force(self._td_path)

    def test_check_due_skip_zero_llm_and_force_override(self) -> None:
        init_mission(self.config.missions_dir, "blog-watch", title="AI Blog Watch", trigger="interval", interval_minutes=60)
        ws = mission_repo_dir(self.config.missions_dir, "blog-watch", "workspace")
        code = b"import sys\nprint('No new blog posts')\nsys.exit(10)\n"
        apply_staged_ops_and_commit(
            ws,
            [{"rel_path": "scripts/check_due.py", "action": "upsert", "is_executable": False}],
            inline_payloads={"scripts/check_due.py": code},
            commit_message="Add check_due.py",
        )

        # Normal run -> skipped at 0 LLM calls, daily run count stays 0
        out_skip = self.scheduler.run_mission_sync("blog-watch", trigger_kind="schedule", force=False)
        self.assertEqual(out_skip.status, "skipped")
        self.assertFalse(self.log_file.exists())
        self.assertEqual(self.store.get_schedule_state("blog-watch").runs_today_count, 0)

        # Force run -> bypasses check_due and auto-merges state/ & output/
        out_run = self.scheduler.run_mission_sync("blog-watch", trigger_kind="manual", force=True)
        self.assertEqual(out_run.status, "succeeded")
        self.assertIn("state", out_run.auto_merged)
        self.assertIn("output", out_run.auto_merged)
        self.assertEqual(self.store.get_schedule_state("blog-watch").runs_today_count, 1)

    def test_workspace_pr_gate_single_use_and_ttl_expiry(self) -> None:
        os.environ["FAKE_AGY_SCENARIO"] = "with_workspace_edit"
        init_mission(self.config.missions_dir, "piano", title="Piano Lessons")
        outcome = self.scheduler.run_mission_sync("piano", force=True)
        self.assertEqual(len(outcome.pending_merges), 1)
        pm = outcome.pending_merges[0]
        self.assertEqual(pm.repo_name, "workspace")

        # Canonical workspace/ untouched prior to merge
        ws_sources = mission_repo_dir(self.config.missions_dir, "piano", "workspace") / "sources.md"
        self.assertNotIn("example.com/feed.xml", ws_sources.read_text(encoding="utf-8"))

        # Approve via nonce -> commits & single-use
        res = self.scheduler.resolve_merge(pm.nonce, approve=True, resolved_by="test")
        self.assertEqual(res["status"], "merged")
        self.assertIn("example.com/feed.xml", ws_sources.read_text(encoding="utf-8"))
        with self.assertRaises(ValueError):
            self.scheduler.resolve_merge(pm.nonce, approve=True)

        # Pending merge refuses silently clobbering newer canonical commits (base_head_sha check)
        init_mission(self.config.missions_dir, "piano-stale", title="Piano Stale")
        outcome2 = self.scheduler.run_mission_sync("piano-stale", force=True)
        pm_stale = outcome2.pending_merges[0]
        # Advance canonical workspace HEAD behind the staged PR
        ws_repo = mission_repo_dir(self.config.missions_dir, "piano-stale", "workspace")
        apply_staged_ops_and_commit(
            ws_repo,
            [{"rel_path": "manual_edit.md", "action": "upsert", "is_executable": False}],
            inline_payloads={"manual_edit.md": b"human edit\n"},
            commit_message="Manual workspace edit",
        )
        with self.assertRaises(ValueError) as stale_ctx:
            self.scheduler.resolve_merge(pm_stale.merge_id, approve=True)
        self.assertIn("Stale merge", str(stale_ctx.exception))

        # Pending merge TTL expiration during scheduler.tick()
        stale = self.store.create_pending_merge(
            mission_id="piano",
            run_id="run-old",
            repo_name="workspace",
            risk_level="low",
            verdict="clean",
            summary="Old",
            findings=[],
            diff_text="",
            file_ops=[],
            staging_dir="",
            commit_message="old",
            ttl_seconds=60,
        )
        self.scheduler.tick(now_ts=stale.expires_at + 10.0)
        expired = self.store.get_pending_merge(stale.merge_id)
        assert expired is not None
        self.assertEqual(expired.status, "expired")

    def test_stage_a_reject_stage_b_escalation_and_overseer_on_failure(self) -> None:
        init_mission(self.config.missions_dir, "sec-test", title="Security Test")

        os.environ["FAKE_AGY_SCENARIO"] = "stage_a_tg_violation"
        out_a = self.scheduler.run_mission_sync("sec-test", force=True)
        self.assertIn("output", out_a.rejected_repos)
        self.assertFalse((mission_repo_dir(self.config.missions_dir, "sec-test", "output") / "report.md").exists())

        os.environ["FAKE_AGY_SCENARIO"] = "stage_b_needs_review"
        out_b = self.scheduler.run_mission_sync("sec-test", force=True)
        self.assertEqual(len(out_b.pending_merges), 1)
        self.assertEqual(out_b.pending_merges[0].repo_name, "output")
        self.assertEqual(self.scheduler.resolve_merge(out_b.pending_merges[0].merge_id, approve=False)["status"], "discarded")

        os.environ["FAKE_AGY_SCENARIO"] = "worker_error"
        out_err = self.scheduler.run_mission_sync("sec-test", force=True)
        self.assertEqual(out_err.status, "failed")
        self.assertIn("Likely Root Cause", out_err.overseer_report)
        self.assertTrue((Path(out_err.run.artifacts_dir) / "overseer_report.md").exists())
        self.assertEqual(self.store.get_schedule_state("sec-test").consecutive_failures, 1)

        # Recovery resets consecutive_failures to 0
        os.environ["FAKE_AGY_SCENARIO"] = "benign"
        out_ok = self.scheduler.run_mission_sync("sec-test", force=True)
        self.assertEqual(out_ok.status, "succeeded")
        self.assertEqual(self.store.get_schedule_state("sec-test").consecutive_failures, 0)

    def test_scheduler_due_evaluation_cron_interval_cooldown_daily_cap_and_paused(self) -> None:
        cron_m = init_mission(self.config.missions_dir, "cron-m", title="Cron M", trigger="cron", cron="0 9 * * *")
        now = 1_750_000_000.0
        due, nxt = self.scheduler.evaluate_due(cron_m, self.store.get_schedule_state("cron-m"), now)
        self.assertFalse(due)
        self.assertGreater(nxt, now)

        armed = ScheduleState("cron-m", 0.0, nxt, "", 0, 0, "", "", "", now)
        self.assertTrue(self.scheduler.evaluate_due(cron_m, armed, nxt + 5)[0])

        # Paused mission is never due
        paused_m = dict(cron_m, status="paused")
        self.assertFalse(self.scheduler.evaluate_due(paused_m, armed, nxt + 5)[0])

        # Interval fires immediately when fresh, respects cooldown & daily cap
        int_m = init_mission(self.config.missions_dir, "int-m", title="Int M", trigger="interval", interval_minutes=60)
        self.assertTrue(self.scheduler.evaluate_due(int_m, self.store.get_schedule_state("int-m"), now)[0])
        cool_st = ScheduleState("int-m", now - 600, now + 3000, "2025-06-15", 1, 0, "succeeded", "", "r1", now)
        self.assertFalse(self.scheduler.evaluate_due(int_m, cool_st, now)[0])
        capped_st = ScheduleState("int-m", now - 7200, now - 100, "2025-06-15", 4, 0, "succeeded", "", "r4", now)
        self.assertFalse(self.scheduler.evaluate_due(int_m, capped_st, now)[0])

        # Exponential failure backoff: 3 consecutive failures backs off 60m (3600s) even if min_cooldown=0
        fast_m = init_mission(self.config.missions_dir, "fast-m", title="Fast M", trigger="interval", interval_minutes=15)
        fast_m["schedule"]["min_cooldown_minutes"] = 0
        fail_st = ScheduleState("fast-m", now - 1800, now - 900, "2025-06-15", 1, 3, "failed", "err", "r1", now)
        self.assertFalse(self.scheduler.evaluate_due(fast_m, fail_st, now)[0])
        self.assertTrue(self.scheduler.evaluate_due(fast_m, fail_st, now + 2000)[0])

    def test_api_auth_crud_traversal_blocks_sse_and_merges(self) -> None:
        os.environ["FAKE_AGY_SCENARIO"] = "with_workspace_edit"
        # Default Control Plane IPC API rejects Tailscale-User-Login spoofing (X-Bridge-Token only!)
        api_ipc_only = CoreApiServer(self.config, self.scheduler)
        h0, p0 = api_ipc_only.start()
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx_spoof:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://{h0}:{p0}/missions",
                        headers={"Tailscale-User-Login": "owner@example.com"},
                    ),
                    timeout=5,
                )
            self.assertEqual(ctx_spoof.exception.code, 401)
        finally:
            api_ipc_only.stop()

        api = CoreApiServer(self.config, self.scheduler, allow_tailscale_header_auth=True)
        host, port = api.start()
        try:
            # 1. Unauthenticated /missions -> 401; Tailscale bad user -> 401; allowed -> 200
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://{host}:{port}/missions", timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://{host}:{port}/missions",
                        headers={"Tailscale-User-Login": "evil@attacker.org"},
                    ),
                    timeout=5,
                )
            self.assertEqual(ctx2.exception.code, 401)

            with urllib.request.urlopen(
                urllib.request.Request(
                    f"http://{host}:{port}/missions",
                    headers={"Tailscale-User-Login": "owner@example.com"},
                ),
                timeout=5,
            ) as resp:
                self.assertEqual(resp.status, 200)

            # 2. Create mission + subscribe two SSE clients + run sync
            code, _ = post_bridge_ipc(
                host, port, self.config.ipc_token_path, "/missions",
                {"id": "api-demo", "title": "API Demo", "trigger": "manual"},
            )
            self.assertEqual(code, 201)

            sse_events: list[str] = []

            def _read_sse() -> None:
                req = urllib.request.Request(
                    f"http://{host}:{port}/events",
                    headers={"X-Bridge-Token": api.ipc_token},
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    for _ in range(12):
                        line = r.readline().decode("utf-8", errors="replace")
                        if not line:
                            break
                        sse_events.append(line)
                        if "event: merge_pending" in "".join(sse_events):
                            break

            t_sse = threading.Thread(target=_read_sse, daemon=True)
            t_sse.start()
            time.sleep(0.2)

            code, run_resp = post_bridge_ipc(
                host, port, self.config.ipc_token_path, "/missions/api-demo/run",
                {"force": True, "sync": True},
            )
            self.assertEqual(code, 200)
            self.assertEqual(run_resp["status"], "succeeded")
            merge_id = run_resp["pending_merges"][0]["merge_id"]
            t_sse.join(timeout=5)
            joined_sse = "".join(sse_events)
            self.assertIn("event: run_finished", joined_sse)
            self.assertIn("event: merge_pending", joined_sse)

            # 3. Repo API blocks path traversal and .git reads
            for bad_path in ("../mission.json", ".git/config", "../../.env"):
                c_bad, _ = post_bridge_ipc(
                    host, port, self.config.ipc_token_path,
                    f"/missions/api-demo/repo/output/file?path={bad_path}",
                    {}, method="GET",
                )
                self.assertEqual(c_bad, 400, f"Expected 400 for {bad_path}")

            # 4. Approve merge and delete mission
            c_app, mres = post_bridge_ipc(host, port, self.config.ipc_token_path, f"/merges/{merge_id}/approve", {})
            self.assertEqual(c_app, 200)
            self.assertEqual(mres["status"], "merged")

            c_del, dres = post_bridge_ipc(host, port, self.config.ipc_token_path, "/missions/api-demo", {}, method="DELETE")
            self.assertEqual(c_del, 200)
            self.assertTrue(dres["deleted"])
        finally:
            api.stop()

    def test_cli_lifecycle_and_health_online_backup(self) -> None:
        old_env = {
            k: os.environ.get(k)
            for k in ("MISSIONS_DIR", "BRIDGE_DB_PATH", "AGY_BIN", "USE_AGY_SANDBOX", "BRIDGE_ENV_FILE")
        }
        try:
            os.environ["BRIDGE_ENV_FILE"] = ""
            os.environ["MISSIONS_DIR"] = str(self.config.missions_dir)
            os.environ["BRIDGE_DB_PATH"] = str(self.config.db_path)
            os.environ["AGY_BIN"] = self.fake_bin
            os.environ["USE_AGY_SANDBOX"] = "0"

            self.assertEqual(cli.main(["init", "cli-test", "--title", "CLI Test", "--trigger", "manual"]), 0)
            self.assertEqual(cli.main(["validate"]), 0)
            self.assertEqual(cli.main(["list"]), 0)
            self.assertEqual(cli.main(["run", "cli-test", "--force"]), 0)
            self.assertEqual(cli.main(["pause", "cli-test"]), 0)
            self.assertEqual(load_mission(self.config.missions_dir, "cli-test")["status"], "paused")
            self.assertEqual(cli.main(["resume", "cli-test"]), 0)
            self.assertEqual(cli.main(["delete", "cli-test", "--yes"]), 0)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # Health probe + online SQLite backup & integrity verification
        oauth = self._td_path / "oauth-token"
        oauth.write_text("dummy-token", encoding="utf-8")
        res = run_health_check(
            self.config,
            oauth_path=oauth,
            disk_path=str(self._td_path),
            service_unit=None,
            disk_threshold_pct=99.9,
        )
        self.assertTrue(res["ok"], f"Health check unexpected faults: {res}")
        backup_path = Path(res["backup_path"])
        self.assertTrue(backup_path.is_file())
        conn = sqlite3.connect(str(backup_path))
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check;").fetchone()[0], "ok")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
