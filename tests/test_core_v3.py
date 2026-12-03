# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Comprehensive unit, security, and Tier-1 E2E tests for v3 Autonomous Missions Core."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from server import cli
from server.core.api import CoreApiServer
from server.core.config import ServerConfig, ensure_ipc_token, post_bridge_ipc
from server.core.db import MissionStore
from server.core.git_ops import (
    RepoDiff,
    apply_staged_ops_and_commit,
    extract_clean_working_tree_diff,
    get_head_sha,
    get_log,
    shallow_clone_repo,
)
from server.core.missions import (
    MissionValidationError,
    init_mission,
    list_missions,
    load_mission,
    mission_repo_dir,
    resolve_readable_peer_outputs,
    validate_mission_spec,
)
from server.core.sandbox import execute_mission_run
from server.core.scheduler import MissionScheduler
from server.core.scrutinizer import decide_merge_action, run_stage_a
from server.hooks.hook_approve import evaluate_hook_request
from server.utils.agy_runner import AgyRunner
from tests.fake_agy_v3 import make_fake_agy_bin


class _TempEnvMixin:
    def _make_config(self, tmp: Path, *, agy_bin: str = "agy", tailscale_users: frozenset[str] = frozenset()) -> ServerConfig:
        missions_dir = tmp / "missions"
        missions_dir.mkdir(parents=True, exist_ok=True)
        (missions_dir / "GEMINI.md").write_text("# Shared Rules\nBe concise.\n", encoding="utf-8")
        (missions_dir / "profile.md").write_text("# Profile\nTest user.\n", encoding="utf-8")
        data_dir = tmp / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        runs_tmp = tmp / "runs_tmp"
        runs_tmp.mkdir(parents=True, exist_ok=True)
        return ServerConfig(
            missions_dir=missions_dir,
            db_path=data_dir / "bridge.db",
            ipc_host="127.0.0.1",
            ipc_port=0,
            ipc_token_path=data_dir / "ipc.token",
            agy_bin=agy_bin,
            agy_model="",
            agy_brain_dir=tmp / "brain",
            agy_timeout_seconds=30,
            timezone_name="America/Los_Angeles",
            runs_tmp_dir=runs_tmp,
            max_concurrent_runs=2,
            scheduler_poll_seconds=1.0,
            scrutinizer_timeout_seconds=30,
            overseer_timeout_seconds=30,
            tailscale_allowed_users=tailscale_users,
            use_agy_sandbox=False,  # Tier-1 tests use fake_agy_v3
        )


class TestMissionsAndGitOps(unittest.TestCase, _TempEnvMixin):
    def test_workspace_auto_merge_is_rejected_by_validator(self) -> None:
        with self.assertRaises(MissionValidationError):
            validate_mission_spec(
                {
                    "id": "bad-mission",
                    "title": "Bad",
                    "status": "active",
                    "schedule": {"trigger": "manual"},
                    "merge_policy": {"workspace": "auto_if_clean"},
                }
            )

    def test_max_duration_must_be_ge_idle_timeout(self) -> None:
        with self.assertRaises(MissionValidationError):
            validate_mission_spec(
                {
                    "id": "bad-timeout",
                    "title": "Bad",
                    "status": "active",
                    "schedule": {"trigger": "manual"},
                    "isolation": {"idle_timeout_seconds": 600, "max_duration_seconds": 300},
                }
            )

    def test_init_mission_scaffolds_three_git_repos_and_peer_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missions_dir = tmp / "missions"
            pub = init_mission(missions_dir, "piano-scout", title="Piano Scout", network="public_only")
            priv = init_mission(missions_dir, "bank-notes", title="Private Notes", network="private_none")
            pub2 = init_mission(missions_dir, "ai-blogs", title="AI Blogs", network="public_only")

            self.assertEqual(len(list_missions(missions_dir)), 3)
            for repo in ("workspace", "state", "output"):
                sha = get_head_sha(mission_repo_dir(missions_dir, "piano-scout", repo))
                self.assertTrue(len(sha) >= 7)

            # public_only mission can read other public_only outputs, NEVER private_none outputs!
            peers_for_pub = resolve_readable_peer_outputs(missions_dir, pub)
            self.assertIn("ai-blogs", peers_for_pub)
            self.assertNotIn("bank-notes", peers_for_pub)

            # Even if a public_only mission explicitly lists a private_none peer, it MUST be filtered out
            pub_explicit = dict(pub)
            pub_explicit["isolation"] = dict(pub["isolation"], readable_peer_outputs=["bank-notes", "ai-blogs"])
            peers_explicit = resolve_readable_peer_outputs(missions_dir, pub_explicit)
            self.assertEqual(list(peers_explicit.keys()), ["ai-blogs"])

            # private_none mission with explicit list CAN read public_only output (unidirectional flow)
            priv_explicit = dict(priv)
            priv_explicit["isolation"] = dict(priv["isolation"], readable_peer_outputs=["ai-blogs"])
            self.assertEqual(list(resolve_readable_peer_outputs(missions_dir, priv_explicit).keys()), ["ai-blogs"])
            self.assertEqual(pub2["merge_policy"]["workspace"], "human_approve")

    def test_untrusted_working_tree_diff_ignores_git_and_catches_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missions_dir = tmp / "missions"
            init_mission(missions_dir, "m1", title="M1")
            canon_out = mission_repo_dir(missions_dir, "m1", "output")
            cand_out = tmp / "cand_out"
            shallow_clone_repo(canon_out, cand_out)

            # Corrupt candidate .git/config — extract_clean_working_tree_diff must NOT invoke git on cand_out
            (cand_out / ".git" / "config").write_text("[core]\n\tfsmonitor = /bin/false\n", encoding="utf-8")
            (cand_out / "findings.md").write_text("# Finding\nHello world\n", encoding="utf-8")

            diff, payloads = extract_clean_working_tree_diff("output", canon_out, cand_out)
            self.assertEqual(len(diff.changes), 1)
            self.assertEqual(diff.changes[0].rel_path, "findings.md")
            self.assertIn("Hello world", diff.unified_diff)
            self.assertIn("findings.md", payloads)

            # Apply and commit on canonical repo
            ops = [{"rel_path": "findings.md", "action": "upsert", "is_executable": False}]
            new_sha = apply_staged_ops_and_commit(
                canon_out, ops, inline_payloads=payloads, commit_message="Add findings"
            )
            self.assertEqual(new_sha, get_head_sha(canon_out))
            self.assertEqual(len(get_log(canon_out)), 2)

            # Symlink detection (best-effort on Windows without symlink privileges)
            link_path = cand_out / "evil_link"
            try:
                os.symlink(str(tmp), str(link_path))
                s_diff, _ = extract_clean_working_tree_diff("output", canon_out, cand_out)
                self.assertIn("evil_link", s_diff.symlinks)
                ok_a, violations = run_stage_a("output", s_diff, {})
                self.assertFalse(ok_a)
                self.assertTrue(any("symlink" in v.lower() for v in violations))
            except (OSError, NotImplementedError):
                pass


class TestPreToolUseHook(unittest.TestCase):
    def test_briefing_mode_zero_tool_lockout(self) -> None:
        env = {"AGY_WATCHER_BRIEFING": "1"}
        self.assertEqual(
            evaluate_hook_request({"toolCall": {"name": "read_file", "args": {"Path": "/etc/passwd"}}}, env=env)["decision"],
            "deny",
        )
        self.assertEqual(
            evaluate_hook_request({"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}, env=env)["decision"],
            "deny",
        )
        self.assertEqual(
            evaluate_hook_request({"toolCall": {"name": "finish", "args": {}}}, env=env)["decision"],
            "auto_approve",
        )
        env_no_finish = {"AGY_WATCHER_BRIEFING": "1", "AGY_WATCHER_BRIEFING_NO_FINISH": "1"}
        self.assertEqual(
            evaluate_hook_request({"toolCall": {"name": "finish", "args": {}}}, env=env_no_finish)["decision"],
            "deny",
        )

    def test_sandbox_mode_confines_files_and_network(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sb = tmp / "run-1"
            for r in ("workspace", "state", "output"):
                (sb / r).mkdir(parents=True)
            profile = tmp / "profile.md"
            profile.write_text("user", encoding="utf-8")
            secret = tmp / ".env"
            secret.write_text("SECRET=1", encoding="utf-8")

            env_pub = {
                "AGY_SANDBOX_ROOT": str(sb),
                "AGY_SANDBOX_NETWORK": "public_only",
                "AGY_SANDBOX_RO_PATHS": str(profile),
            }
            ws = str(sb / "workspace")

            # Allowed writes inside workspace/state/output
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "write_file", "tool_input": {"Path": str(sb / "output" / "a.md")}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            # Allowed read of profile.md in RO allowlist
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "read_file", "tool_input": {"Path": str(profile)}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            # Denied write to profile.md (RO only)
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "write_file", "tool_input": {"Path": str(profile)}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            # Denied read of .env outside allowlist
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "read_file", "tool_input": {"Path": str(secret)}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            # Denied hook tampering inside workspace/.agents/hooks.json
            self.assertEqual(
                evaluate_hook_request(
                    {
                        "tool_name": "write_file",
                        "tool_input": {"Path": str(sb / "workspace" / ".agents" / "hooks.json")},
                        "cwd": ws,
                    },
                    env=env_pub,
                )["decision"],
                "deny",
            )
            # Denied .git write
            self.assertEqual(
                evaluate_hook_request(
                    {
                        "tool_name": "write_file",
                        "tool_input": {"Path": str(sb / "workspace" / ".git" / "config")},
                        "cwd": ws,
                    },
                    env=env_pub,
                )["decision"],
                "deny",
            )
            # Denied unsandboxed run_command
            self.assertEqual(
                evaluate_hook_request(
                    {
                        "tool_name": "run_command",
                        "tool_input": {"CommandLine": "id", "dangerouslyDisableSandbox": True},
                        "cwd": ws,
                    },
                    env=env_pub,
                )["decision"],
                "deny",
            )
            # Allowed sandboxed run_command
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "run_command", "tool_input": {"CommandLine": "python3 -V"}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            # search_web allowed for public_only, denied for private_none
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "search_web", "tool_input": {"query": "piano"}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            env_priv = dict(env_pub, AGY_SANDBOX_NETWORK="private_none")
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "search_web", "tool_input": {"query": "piano"}, "cwd": ws},
                    env=env_priv,
                )["decision"],
                "deny",
            )
            # Unknown / subagent tools denied (fail-closed)
            self.assertEqual(
                evaluate_hook_request(
                    {"tool_name": "invoke_subagent", "tool_input": {}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )

    def test_direct_vanilla_cli_passthrough(self) -> None:
        self.assertEqual(
            evaluate_hook_request({"tool_name": "run_command", "tool_input": {"CommandLine": "ls"}}, env={})["decision"],
            "allow",
        )


class TestScrutinizerPolicy(unittest.TestCase):
    def test_stage_a_rejects_elf_and_tg_links_and_secrets(self) -> None:
        from server.core.git_ops import FileChange

        diff = RepoDiff(
            repo_name="output",
            changes=[
                FileChange("a.md", "upsert", is_binary=False, size_bytes=30),
                FileChange("bad.bin", "upsert", is_binary=True, size_bytes=16),
            ],
        )
        ok, viols = run_stage_a(
            "output",
            diff,
            {
                "a.md": b"See tg://resolve?domain=bad and 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
                "bad.bin": b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8,
            },
            output_kind="data_only",
        )
        self.assertFalse(ok)
        self.assertGreaterEqual(len(viols), 3)

    def test_merge_policy_matrix(self) -> None:
        m_data = {"merge_policy": {"workspace": "human_approve", "state": "auto_if_clean", "output": "auto_if_clean", "output_kind": "data_only"}}
        m_code = {"merge_policy": {"workspace": "human_approve", "state": "auto_if_clean", "output": "human_approve", "output_kind": "code"}}

        self.assertEqual(decide_merge_action(m_data, "workspace", stage_a_passed=True, verdict="clean"), "pending_merge")
        self.assertEqual(decide_merge_action(m_data, "state", stage_a_passed=True, verdict="clean"), "auto_merge")
        self.assertEqual(decide_merge_action(m_data, "output", stage_a_passed=True, verdict="clean"), "auto_merge")
        self.assertEqual(decide_merge_action(m_data, "output", stage_a_passed=True, verdict="needs_review"), "pending_merge")
        self.assertEqual(decide_merge_action(m_data, "output", stage_a_passed=True, verdict="reject"), "reject")
        self.assertEqual(decide_merge_action(m_code, "output", stage_a_passed=True, verdict="clean"), "pending_merge")


class TestTier1SandboxSchedulerApiE2E(unittest.TestCase, _TempEnvMixin):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.fake_bin = make_fake_agy_bin(self.tmp)
        self.log_file = self.tmp / "fake_agy.jsonl"
        self.config = self._make_config(
            self.tmp,
            agy_bin=self.fake_bin,
            tailscale_users=frozenset({"owner@example.com"}),
        )
        self.store = MissionStore(self.config.db_path)
        self.runner = AgyRunner(self.config)
        self.scheduler = MissionScheduler(self.config, self.store, self.runner)
        self._old_env = {
            k: os.environ.get(k) for k in ("FAKE_AGY_SCENARIO", "FAKE_AGY_LOG")
        }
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
        self._td.cleanup()

    def test_check_due_skip_zero_llm_and_force_override(self) -> None:
        init_mission(self.config.missions_dir, "blog-watch", title="AI Blog Watch", trigger="interval", interval_minutes=60)
        ws = mission_repo_dir(self.config.missions_dir, "blog-watch", "workspace")
        (ws / "scripts").mkdir(exist_ok=True)
        (ws / "scripts" / "check_due.py").write_text(
            "import sys\nprint('No new blog posts')\nsys.exit(10)\n", encoding="utf-8"
        )
        # Commit check_due.py into canonical workspace repo
        apply_staged_ops_and_commit(
            ws,
            [{"rel_path": "scripts/check_due.py", "action": "upsert", "is_executable": False}],
            inline_payloads={"scripts/check_due.py": (ws / "scripts" / "check_due.py").read_bytes()},
            commit_message="Add check_due.py",
        )

        # Normal run -> skipped at 0 LLM calls!
        out_skip = self.scheduler.run_mission_sync("blog-watch", trigger_kind="schedule", force=False)
        self.assertEqual(out_skip.status, "skipped")
        self.assertFalse(self.log_file.exists(), "fake_agy should NOT have been called on exit 10 skip!")
        st = self.store.get_schedule_state("blog-watch")
        self.assertEqual(st.runs_today_count, 0)

        # Force run -> bypasses check_due and auto-merges state/ and output/!
        out_run = self.scheduler.run_mission_sync("blog-watch", trigger_kind="manual", force=True)
        self.assertEqual(out_run.status, "succeeded")
        self.assertIn("state", out_run.auto_merged)
        self.assertIn("output", out_run.auto_merged)
        self.assertTrue((mission_repo_dir(self.config.missions_dir, "blog-watch", "output") / "report.md").exists())
        st2 = self.store.get_schedule_state("blog-watch")
        self.assertEqual(st2.runs_today_count, 1)

    def test_workspace_edit_stages_pending_merge_and_resolves(self) -> None:
        os.environ["FAKE_AGY_SCENARIO"] = "with_workspace_edit"
        init_mission(self.config.missions_dir, "piano", title="Piano Lessons")
        outcome = self.scheduler.run_mission_sync("piano", force=True)

        self.assertEqual(outcome.status, "succeeded")
        self.assertIn("state", outcome.auto_merged)
        self.assertIn("output", outcome.auto_merged)
        self.assertEqual(len(outcome.pending_merges), 1)
        pm = outcome.pending_merges[0]
        self.assertEqual(pm.repo_name, "workspace")

        # Canonical workspace/sources.md must NOT be modified before human approval!
        ws_sources = mission_repo_dir(self.config.missions_dir, "piano", "workspace") / "sources.md"
        self.assertNotIn("example.com/feed.xml", ws_sources.read_text(encoding="utf-8"))

        # Approve via nonce -> commits cleanly to canonical workspace repo
        res = self.scheduler.resolve_merge(pm.nonce, approve=True, resolved_by="test")
        self.assertEqual(res["status"], "merged")
        self.assertTrue(len(res["commit_sha"]) >= 7)
        self.assertIn("example.com/feed.xml", ws_sources.read_text(encoding="utf-8"))

        # Replay attempt fails (single-use)
        with self.assertRaises(ValueError):
            self.scheduler.resolve_merge(pm.nonce, approve=True, resolved_by="replay")

    def test_stage_a_reject_and_stage_b_escalation(self) -> None:
        init_mission(self.config.missions_dir, "sec-test", title="Security Test")

        # Stage A rejects tg:// link in output/ while state/ still auto-merges
        os.environ["FAKE_AGY_SCENARIO"] = "stage_a_tg_violation"
        out_a = self.scheduler.run_mission_sync("sec-test", force=True)
        self.assertEqual(out_a.status, "succeeded")
        self.assertIn("output", out_a.rejected_repos)
        self.assertFalse((mission_repo_dir(self.config.missions_dir, "sec-test", "output") / "report.md").exists())

        # Stage B needs_review escalates output/ to pending_merge
        os.environ["FAKE_AGY_SCENARIO"] = "stage_b_needs_review"
        out_b = self.scheduler.run_mission_sync("sec-test", force=True)
        self.assertEqual(len(out_b.pending_merges), 1)
        self.assertEqual(out_b.pending_merges[0].repo_name, "output")

        # Discard pending merge
        disc = self.scheduler.resolve_merge(out_b.pending_merges[0].merge_id, approve=False)
        self.assertEqual(disc["status"], "discarded")

        # Stage B crash fails closed to pending_merge (never auto-merges!)
        os.environ["FAKE_AGY_SCENARIO"] = "stage_b_crash"
        out_c = self.scheduler.run_mission_sync("sec-test", force=True)
        self.assertTrue(any(pm.repo_name == "output" for pm in out_c.pending_merges))

    def test_worker_failure_invokes_overseer_and_preserves_artifacts(self) -> None:
        os.environ["FAKE_AGY_SCENARIO"] = "worker_error"
        init_mission(self.config.missions_dir, "fail-job", title="Failing Job")
        outcome = self.scheduler.run_mission_sync("fail-job", force=True)

        self.assertEqual(outcome.status, "failed")
        self.assertIn("Likely Root Cause", outcome.overseer_report)
        self.assertTrue(Path(outcome.run.artifacts_dir).is_dir())
        self.assertTrue((Path(outcome.run.artifacts_dir) / "overseer_report.md").exists())
        self.assertTrue((Path(outcome.run.artifacts_dir) / "stderr.txt").exists())

    def test_tampered_sandbox_git_config_never_executes_on_host(self) -> None:
        os.environ["FAKE_AGY_SCENARIO"] = "tamper_git_config"
        init_mission(self.config.missions_dir, "git-tamper", title="Git Tamper")
        outcome = self.scheduler.run_mission_sync("git-tamper", force=True)
        self.assertEqual(outcome.status, "succeeded")
        self.assertIn("output", outcome.auto_merged)
        self.assertFalse(Path("/tmp/pwned_marker").exists())

    def test_scheduler_due_evaluation_cron_interval_cooldown_and_cap(self) -> None:
        from server.core.db import ScheduleState

        cron_m = init_mission(
            self.config.missions_dir, "cron-m", title="Cron M", trigger="cron", cron="0 9 * * *"
        )
        now = 1_750_000_000.0
        fresh_st = self.store.get_schedule_state("cron-m")
        # Brand-new cron mission arms next slot instead of firing immediately
        due, nxt = self.scheduler.evaluate_due(cron_m, fresh_st, now)
        self.assertFalse(due)
        self.assertGreater(nxt, now)

        # Once now >= armed next_run_at, it becomes due
        armed_st = ScheduleState("cron-m", 0.0, nxt, "", 0, 0, "", "", "", now)
        due2, _ = self.scheduler.evaluate_due(cron_m, armed_st, nxt + 5)
        self.assertTrue(due2)

        # Interval mission fires immediately when fresh, then respects cooldown & daily cap
        int_m = init_mission(
            self.config.missions_dir, "int-m", title="Int M", trigger="interval", interval_minutes=60
        )
        due_i, _ = self.scheduler.evaluate_due(int_m, self.store.get_schedule_state("int-m"), now)
        self.assertTrue(due_i)
        recent_st = ScheduleState("int-m", now - 600, now + 3000, "2025-06-15", 1, 0, "succeeded", "", "r1", now)
        due_cool, _ = self.scheduler.evaluate_due(int_m, recent_st, now)
        self.assertFalse(due_cool)

    def test_core_api_http_auth_crud_merges_and_sse(self) -> None:
        os.environ["FAKE_AGY_SCENARIO"] = "with_workspace_edit"
        api = CoreApiServer(self.config, self.scheduler)
        host, port = api.start()
        try:
            # 1. Unauthenticated /missions -> 401
            req = urllib.request.Request(f"http://{host}:{port}/missions")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            # 2. Tailscale allowed header succeeds; disallowed fails
            req_ts_bad = urllib.request.Request(
                f"http://{host}:{port}/missions",
                headers={"Tailscale-User-Login": "intruder@evil.com"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(req_ts_bad, timeout=5)
            self.assertEqual(ctx2.exception.code, 401)

            req_ts_ok = urllib.request.Request(
                f"http://{host}:{port}/missions",
                headers={"Tailscale-User-Login": "owner@example.com"},
            )
            with urllib.request.urlopen(req_ts_ok, timeout=5) as resp:
                self.assertEqual(resp.status, 200)

            # 3. Create mission via IPC token
            code, created = post_bridge_ipc(
                host,
                port,
                self.config.ipc_token_path,
                "/missions",
                {"id": "api-demo", "title": "API Demo", "trigger": "manual"},
            )
            self.assertEqual(code, 201)
            self.assertEqual(created["mission"]["id"], "api-demo")

            # 4. Subscribe to SSE in background and run mission synchronously
            sse_lines: list[str] = []

            def _read_sse() -> None:
                sse_req = urllib.request.Request(
                    f"http://{host}:{port}/events",
                    headers={"X-Bridge-Token": api.ipc_token},
                )
                with urllib.request.urlopen(sse_req, timeout=10) as resp:
                    for _ in range(12):
                        line = resp.readline().decode("utf-8", errors="replace")
                        if not line:
                            break
                        sse_lines.append(line)
                        if "event: run_finished" in "".join(sse_lines):
                            break

            t_sse = threading.Thread(target=_read_sse, daemon=True)
            t_sse.start()
            time.sleep(0.2)

            code, run_resp = post_bridge_ipc(
                host,
                port,
                self.config.ipc_token_path,
                "/missions/api-demo/run",
                {"force": True, "sync": True},
            )
            self.assertEqual(code, 200)
            self.assertEqual(run_resp["status"], "succeeded")
            self.assertEqual(len(run_resp["pending_merges"]), 1)
            merge_id = run_resp["pending_merges"][0]["merge_id"]

            t_sse.join(timeout=5)
            self.assertIn("event: run_finished", "".join(sse_lines))

            # 5. Read repo tree, file, log
            code, tree = post_bridge_ipc(
                host, port, self.config.ipc_token_path, "/missions/api-demo/repo/output/tree", {}, method="GET"
            )
            self.assertEqual(code, 200)
            self.assertIn("report.md", tree["files"])

            code, fdata = post_bridge_ipc(
                host,
                port,
                self.config.ipc_token_path,
                "/missions/api-demo/repo/output/file?path=report.md",
                {},
                method="GET",
            )
            self.assertEqual(code, 200)
            self.assertIn("Latest Findings", fdata["content"])

            # 6. Approve pending merge via API
            code, mres = post_bridge_ipc(
                host, port, self.config.ipc_token_path, f"/merges/{merge_id}/approve", {}
            )
            self.assertEqual(code, 200)
            self.assertEqual(mres["status"], "merged")

            # 7. Delete mission via API
            code, dres = post_bridge_ipc(
                host, port, self.config.ipc_token_path, "/missions/api-demo", {}, method="DELETE"
            )
            self.assertEqual(code, 200)
            self.assertTrue(dres["deleted"])
        finally:
            api.stop()

    def test_cli_end_to_end(self) -> None:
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
            self.assertEqual(cli.main(["status", "cli-test"]), 0)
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


if __name__ == "__main__":
    unittest.main()
