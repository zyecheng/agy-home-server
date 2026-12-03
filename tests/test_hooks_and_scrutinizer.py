# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 1 Subsystem Suite: PreToolUse hook (including subprocess mode) & 2-Stage Scrutinizer."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from server.core.api import CoreApiServer
from server.core.db import MissionStore
from server.core.git_ops import FileChange, RepoDiff, _rmtree_force
from server.core.missions import init_mission, resolve_readable_peer_outputs
from server.core.sandbox import _build_sandbox_settings, _collect_sandbox_deny_paths
from server.core.scheduler import MissionScheduler
from server.core.scrutinizer import decide_merge_action, run_stage_a, run_stage_b
from server.hooks.hook_approve import evaluate_hook_request
from server.utils.agy_runner import AgyRunner
from tests.fake_agy_v3 import make_fake_agy_bin
from tests.test_helpers_v3 import make_test_config

HOOK_SCRIPT = Path(__file__).resolve().parent.parent / "server" / "hooks" / "hook_approve.py"


def _invoke_hook_subprocess(payload: dict, env_overrides: dict[str, str]) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AGY_", "BRIDGE_", "TELEGRAM_", "WATCHER_"))
    }
    env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0, f"Hook exited rc={proc.returncode}: stderr={proc.stderr}"
    return json.loads(proc.stdout.strip())


class TestPreToolUseHookSubprocessAndRules(unittest.TestCase):
    def test_subprocess_briefing_zero_tool_lockout(self) -> None:
        env = {"AGY_WATCHER_BRIEFING": "1"}
        self.assertEqual(
            _invoke_hook_subprocess({"toolCall": {"name": "read_file", "args": {"Path": "/etc/passwd"}}}, env)["decision"],
            "deny",
        )
        self.assertEqual(
            _invoke_hook_subprocess({"toolCall": {"name": "run_command", "args": {"CommandLine": "id"}}}, env)["decision"],
            "deny",
        )
        self.assertEqual(
            _invoke_hook_subprocess({"toolCall": {"name": "finish", "args": {}}}, env)["decision"],
            "auto_approve",
        )
        env_nf = {"AGY_WATCHER_BRIEFING": "1", "AGY_WATCHER_BRIEFING_NO_FINISH": "1"}
        self.assertEqual(
            _invoke_hook_subprocess({"toolCall": {"name": "finish", "args": {}}}, env_nf)["decision"],
            "deny",
        )

    def test_subprocess_malformed_json_and_missing_tool_fail_closed(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input="not-valid-json{{{",
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.strip())["decision"], "deny")
        self.assertEqual(_invoke_hook_subprocess({}, {"AGY_SANDBOX_ROOT": "/tmp"})["decision"], "deny")

    def test_sandbox_mode_confines_files_symlinks_traversal_and_network(self) -> None:
        td = tempfile.mkdtemp()
        try:
            tmp = Path(td)
            sb = tmp / "run-1"
            for r in ("workspace", "state", "output"):
                (sb / r).mkdir(parents=True)
            profile = tmp / "profile.md"
            profile.write_text("user", encoding="utf-8")
            secret = tmp / ".env"
            secret.write_text("SECRET=1", encoding="utf-8")
            peer_out = tmp / "peer_output"
            peer_out.mkdir()
            (peer_out / "summary.md").write_text("peer info", encoding="utf-8")
            (peer_out / ".git").mkdir()
            (peer_out / ".git" / "config").write_text("[core]", encoding="utf-8")

            env_pub = {
                "AGY_SANDBOX_ROOT": str(sb),
                "AGY_SANDBOX_NETWORK": "public_only",
                "AGY_SANDBOX_RO_PATHS": os.pathsep.join([str(profile), str(peer_out)]),
            }
            ws = str(sb / "workspace")

            # Allowed writes & RO reads via real subprocess
            self.assertEqual(
                _invoke_hook_subprocess(
                    {"toolCall": {"name": "write_file", "args": {"Path": str(sb / "output" / "a.md")}}, "cwd": ws},
                    env_pub,
                )["decision"],
                "allow",
            )
            self.assertEqual(
                _invoke_hook_subprocess(
                    {"toolCall": {"name": "read_file", "args": {"Path": str(profile)}}, "cwd": ws},
                    env_pub,
                )["decision"],
                "allow",
            )
            self.assertEqual(
                _invoke_hook_subprocess(
                    {"toolCall": {"name": "read_file", "args": {"Path": str(peer_out / "summary.md")}}, "cwd": ws},
                    env_pub,
                )["decision"],
                "allow",
            )
            # Peer .git metadata read is denied
            self.assertEqual(
                _invoke_hook_subprocess(
                    {"toolCall": {"name": "read_file", "args": {"Path": str(peer_out / ".git" / "config")}}, "cwd": ws},
                    env_pub,
                )["decision"],
                "deny",
            )
            # Traversal out of sandbox via .. denied
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "read_file", "args": {"Path": "../../.env"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            # Write to RO profile, .agents/hooks.json, .agents/settings.json, .git/, mission.json denied
            for bad_write in (
                str(profile),
                str(sb / "workspace" / ".agents" / "hooks.json"),
                str(sb / "workspace" / ".agents" / "settings.json"),
                str(sb / "workspace" / ".git" / "config"),
                str(sb / "workspace" / "mission.json"),
                str(secret),
            ):
                self.assertEqual(
                    evaluate_hook_request(
                        {"toolCall": {"name": "write_file", "args": {"Path": bad_write}}, "cwd": ws},
                        env=env_pub,
                    )["decision"],
                    "deny",
                    f"Expected deny for write to {bad_write}",
                )

            # Unsandboxed run_command and outside-sandbox Cwd denied; sandboxed run_command allowed
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": "id", "dangerouslyDisableSandbox": True}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls", "Cwd": str(tmp)}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -V"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )

            # Web tools gated on network policy
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "search_web", "args": {"query": "piano"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            env_priv = dict(env_pub, AGY_SANDBOX_NETWORK="private_none")
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "search_web", "args": {"query": "piano"}}, "cwd": ws},
                    env=env_priv,
                )["decision"],
                "deny",
            )

            # Unknown / subagent tools fail closed
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "invoke_subagent", "args": {}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
        finally:
            _rmtree_force(Path(td))

    def test_bridge_mode_forwards_to_live_approve_ipc_and_blocks_secrets(self) -> None:
        td = tempfile.mkdtemp()
        try:
            tmp = Path(td)
            cfg = make_test_config(tmp)
            init_mission(cfg.missions_dir, "m-bridge", title="Bridge Mission")
            store = MissionStore(cfg.db_path)
            runner = AgyRunner(cfg)
            sched = MissionScheduler(cfg, store, runner)
            seen_calls: list[dict] = []

            def _handler(body: dict) -> dict:
                seen_calls.append(body)
                if body.get("tool_name") == "run_command" and "echo ok" in str(body.get("tool_input", {})):
                    return {"decision": "allow"}
                return {"decision": "deny", "reason": "human clicked deny"}

            api = CoreApiServer(cfg, sched, approval_handler=_handler)
            host, port = api.start()
            try:
                m_dir = cfg.missions_dir / "m-bridge"
                bridge_env = {
                    "AGY_BRIDGE_ORIGIN": "bridge",
                    "AGY_BRIDGE_WORKSPACE": str(m_dir),
                    "BRIDGE_ENV_FILE": "",
                    "BRIDGE_IPC_HOST": host,
                    "BRIDGE_IPC_PORT": str(port),
                    "BRIDGE_IPC_TOKEN_PATH": str(cfg.ipc_token_path),
                    "APPROVAL_TIMEOUT_SECONDS": "5",
                }
                # Safe read inside mission workspace auto-allows without calling /approve
                self.assertEqual(
                    _invoke_hook_subprocess(
                        {"toolCall": {"name": "read_file", "args": {"Path": str(m_dir / "workspace" / "charter.md")}}, "cwd": str(m_dir)},
                        bridge_env,
                    )["decision"],
                    "allow",
                )
                self.assertEqual(len(seen_calls), 0)

                # Mutating hook config write is hard-denied BEFORE even calling /approve
                self.assertEqual(
                    _invoke_hook_subprocess(
                        {"toolCall": {"name": "write_file", "args": {"Path": str(m_dir / "workspace" / ".agents" / "hooks.json")}}, "cwd": str(m_dir)},
                        bridge_env,
                    )["decision"],
                    "deny",
                )
                self.assertEqual(len(seen_calls), 0)

                # Shell command forwards to /approve -> allowed by handler
                self.assertEqual(
                    _invoke_hook_subprocess(
                        {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok"}}, "cwd": str(m_dir)},
                        bridge_env,
                    )["decision"],
                    "allow",
                )
                self.assertEqual(len(seen_calls), 1)

                # Denied by handler -> deny
                res_deny = _invoke_hook_subprocess(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /"}}, "cwd": str(m_dir)},
                    bridge_env,
                )
                self.assertEqual(res_deny["decision"], "deny")
                self.assertIn("human clicked deny", res_deny["reason"])
            finally:
                api.stop()
                sched.stop(wait=True)
                store.close()
        finally:
            _rmtree_force(Path(td))


class TestCommitScrutinizerStageAAndB(unittest.TestCase):
    def test_stage_a_blocks_forbidden_schemes_secrets_and_executables(self) -> None:
        diff = RepoDiff(
            repo_name="output",
            changes=[
                FileChange("bad.md", "upsert", is_binary=False, size_bytes=80),
                FileChange("evil.bin", "upsert", is_binary=True, size_bytes=16),
                FileChange("run.sh", "upsert", is_binary=False, size_bytes=10, is_executable=True),
                FileChange(".agents/hooks.json", "upsert", is_binary=False, size_bytes=10),
            ],
        )
        ok, viols = run_stage_a(
            "output",
            diff,
            {
                "bad.md": (
                    b"Click javascript:alert(1) or tg://resolve?domain=x "
                    b"or -----BEGIN RSA PRIVATE KEY-----\n"
                    b"123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
                ),
                "evil.bin": b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8,
                "run.sh": b"#!/bin/sh\n",
                ".agents/hooks.json": b"{}",
            },
            output_kind="data_only",
        )
        self.assertFalse(ok)
        self.assertGreaterEqual(len(viols), 5)

    def test_stage_b_fail_closed_on_crash_and_policy_matrix(self) -> None:
        td = tempfile.mkdtemp()
        old_scen = os.environ.get("FAKE_AGY_SCENARIO")
        try:
            tmp = Path(td)
            fake_bin = make_fake_agy_bin(tmp)
            cfg = make_test_config(tmp, agy_bin=fake_bin)
            runner = AgyRunner(cfg)
            mission = {"id": "m1", "title": "M1", "merge_policy": {"output_kind": "data_only"}}
            diff = RepoDiff("output", changes=[FileChange("a.md", "upsert", False, 5)], unified_diff="+hi\n")

            os.environ["FAKE_AGY_SCENARIO"] = "stage_b_crash"
            verdict, risk, findings, _summary, _msg = run_stage_b(cfg, runner, mission, "output", diff)
            self.assertEqual(verdict, "needs_review")
            self.assertEqual(risk, "high")
            self.assertTrue(findings)
        finally:
            if old_scen is None:
                os.environ.pop("FAKE_AGY_SCENARIO", None)
            else:
                os.environ["FAKE_AGY_SCENARIO"] = old_scen
            _rmtree_force(Path(td))

        m_data = {"merge_policy": {"workspace": "human_approve", "state": "auto_if_clean", "output": "auto_if_clean", "output_kind": "data_only"}}
        m_code = {"merge_policy": {"workspace": "human_approve", "state": "auto_if_clean", "output": "human_approve", "output_kind": "code"}}
        self.assertEqual(decide_merge_action(m_data, "workspace", stage_a_passed=True, verdict="clean"), "pending_merge")
        self.assertEqual(decide_merge_action(m_data, "state", stage_a_passed=True, verdict="clean"), "auto_merge")
        self.assertEqual(decide_merge_action(m_data, "output", stage_a_passed=True, verdict="clean"), "auto_merge")
        self.assertEqual(decide_merge_action(m_data, "output", stage_a_passed=True, verdict="needs_review"), "pending_merge")
        self.assertEqual(decide_merge_action(m_data, "output", stage_a_passed=True, verdict="reject"), "reject")
        self.assertEqual(decide_merge_action(m_code, "output", stage_a_passed=True, verdict="clean"), "pending_merge")

    def test_sandbox_settings_masks_private_peers_peer_internals_data_and_sibling_runs(self) -> None:
        td = Path(tempfile.mkdtemp())
        try:
            cfg = make_test_config(td)
            init_mission(cfg.missions_dir, "pub-a", title="Pub A", network="public_only")
            init_mission(cfg.missions_dir, "priv-b", title="Priv B", network="private_none")
            pub_c = init_mission(cfg.missions_dir, "pub-c", title="Pub C", network="public_only")

            my_run = cfg.runs_tmp_dir / "agy-run-111"
            other_run = cfg.runs_tmp_dir / "agy-run-222"
            my_run.mkdir(parents=True)
            other_run.mkdir(parents=True)

            peers = resolve_readable_peer_outputs(cfg.missions_dir, pub_c)
            deny_paths = _collect_sandbox_deny_paths(cfg, "pub-c", my_run, peers)
            settings = _build_sandbox_settings(
                my_run / "workspace",
                my_run / "state",
                my_run / "output",
                list(peers.values()),
                deny_paths,
                network="public_only",
            )
            deny_rules = set(settings["permissions"]["deny"])
            # Non-allowed sibling mission `priv-b` masked completely
            self.assertIn(f"read_file({cfg.missions_dir / 'priv-b'})", deny_rules)
            # Canonical self dir `pub-c` masked completely
            self.assertIn(f"read_file({cfg.missions_dir / 'pub-c'})", deny_rules)
            # Allowed peer `pub-a` has workspace/state/mission.json/output/.git masked, but NOT output/
            self.assertIn(f"read_file({cfg.missions_dir / 'pub-a' / 'state'})", deny_rules)
            self.assertIn(f"read_file({cfg.missions_dir / 'pub-a' / 'workspace'})", deny_rules)
            self.assertIn(f"read_file({cfg.missions_dir / 'pub-a' / 'mission.json'})", deny_rules)
            self.assertIn(f"read_file({cfg.missions_dir / 'pub-a' / 'output' / '.git'})", deny_rules)
            self.assertNotIn(f"read_file({cfg.missions_dir / 'pub-a' / 'output'})", deny_rules)
            # Server data dir & concurrent sibling run dir masked
            self.assertIn(f"read_file({cfg.db_path.parent})", deny_rules)
            self.assertIn(f"read_file({other_run})", deny_rules)
            self.assertNotIn(f"read_file({my_run})", deny_rules)
        finally:
            _rmtree_force(td)


if __name__ == "__main__":
    unittest.main()
