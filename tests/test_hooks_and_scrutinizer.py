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
from unittest import mock

from server.core.api import CoreApiServer
from server.core.db import MissionStore
from server.core.git_ops import FileChange, RepoDiff, _rmtree_force
from server.core.missions import init_mission, resolve_readable_peer_outputs
from server.core.sandbox import (
    _build_sandbox_settings,
    _build_worker_prompt,
    _collect_sandbox_deny_paths,
    _stage_readonly_context,
)
from server.core.scheduler import MissionScheduler
from server.core.scrutinizer import (
    MAX_STAGE_B_DIFF_CHARS,
    decide_merge_action,
    run_stage_a,
    run_stage_b,
    scrutinize_repo_diff,
)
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

            # Safe in-sandbox subagent primitives allowed; browser/branch/MCP/run_workflow denied
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Worker", "Prompt": "go", "Workspace": "inherit"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research", "Role": "Reader", "Prompt": "go"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Role": "Web", "Prompt": "go"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Esc", "Prompt": "go", "Workspace": "branch"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "define_subagent", "args": {"Name": "critic", "EnableMCPTools": True}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "deny",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "define_subagent", "args": {"Name": "critic", "EnableMCPTools": False}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "send_message", "args": {"Recipient": "c1", "Message": "done"}}, "cwd": ws},
                    env=env_pub,
                )["decision"],
                "allow",
            )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "run_workflow", "args": {"Script": "print(1)"}}, "cwd": ws},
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
                if body.get("tool_name") == "run_command" and "print(123)" in str(body.get("tool_input", {})):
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
                # Safe read inside mission workspace auto-approves without calling /approve
                self.assertIn(
                    _invoke_hook_subprocess(
                        {"toolCall": {"name": "read_file", "args": {"Path": str(m_dir / "workspace" / "charter.md")}}, "cwd": str(m_dir)},
                        bridge_env,
                    )["decision"],
                    ("allow", "auto_approve"),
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

                # Global ~/.gemini/config/skills/ read-only allowlist in bridge mode (secrets still hard-denied!)
                fake_gemini = tmp / ".gemini"
                fake_skills = fake_gemini / "config" / "skills"
                skill_md = fake_skills / "review-mission" / "SKILL.md"
                skill_md.parent.mkdir(parents=True, exist_ok=True)
                skill_md.write_text("# review-mission\n", encoding="utf-8")
                fake_hooks_json = fake_gemini / "config" / "hooks.json"
                fake_hooks_json.write_text("{}\n", encoding="utf-8")
                fake_cli_tok = fake_gemini / "antigravity-cli" / "oauth.json"
                fake_cli_tok.parent.mkdir(parents=True, exist_ok=True)
                fake_cli_tok.write_text("SECRET\n", encoding="utf-8")
                bridge_env["AGY_BRIDGE_SKILLS_DIR"] = str(fake_skills)

                # Read inside ~/.gemini/config/skills/ auto-approves (0 /approve calls)
                self.assertEqual(
                    evaluate_hook_request(
                        {"toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}}, "cwd": str(m_dir)},
                        env=bridge_env,
                    )["decision"],
                    "auto_approve",
                )
                # Write inside ~/.gemini/config/skills/ is STILL hard-denied (0 /approve calls)
                self.assertEqual(
                    evaluate_hook_request(
                        {"toolCall": {"name": "write_file", "args": {"Path": str(skill_md)}}, "cwd": str(m_dir)},
                        env=bridge_env,
                    )["decision"],
                    "deny",
                )
                # Sibling ~/.gemini secrets/configs remain hard-denied (0 /approve calls)
                for bad_gemini in (fake_hooks_json, fake_cli_tok):
                    self.assertEqual(
                        evaluate_hook_request(
                            {"toolCall": {"name": "read_file", "args": {"Path": str(bad_gemini)}}, "cwd": str(m_dir)},
                            env=bridge_env,
                        )["decision"],
                        "deny",
                    )
                # Sandbox mode STILL denies reading ~/.gemini/config/skills/
                self.assertEqual(
                    evaluate_hook_request(
                        {"toolCall": {"name": "read_file", "args": {"Path": str(skill_md)}}, "cwd": str(m_dir / "workspace")},
                        env={"AGY_SANDBOX_ROOT": str(m_dir), "AGY_SANDBOX_NETWORK": "private_none"},
                    )["decision"],
                    "deny",
                )

                # Strictly read-only subagent orchestration auto-approves in bridge mode (0 /approve calls)
                for sub_payload in (
                    {"toolCall": {"name": "define_subagent", "args": {"Name": "mission_spec_reviewer", "EnableWriteTools": False, "EnableMCPTools": False}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "mission_spec_reviewer", "Role": "Lens 1", "Prompt": "Review", "Workspace": "inherit"}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "mission_spec_challenger", "Role": "Challenger", "Prompt": "Challenge"}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "send_message", "args": {"Recipient": "c-1", "Message": "hi"}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "manage_subagents", "args": {"Action": "list"}}, "cwd": str(m_dir)},
                ):
                    self.assertEqual(
                        evaluate_hook_request(sub_payload, env=bridge_env)["decision"],
                        "auto_approve",
                        f"Expected auto_approve for read-only subagent call: {sub_payload}",
                    )
                self.assertEqual(len(seen_calls), 0)

                # Write/MCP/browser/branched subagents STILL forward to /approve
                gated_subagents = (
                    {"toolCall": {"name": "define_subagent", "args": {"Name": "writer", "EnableWriteTools": True}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "define_subagent", "args": {"Name": "mcp_agent", "EnableMCPTools": True}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "define_subagent", "args": {"Name": "spawner", "EnableSubagentTools": True}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "browser", "Role": "Web", "Prompt": "go"}}, "cwd": str(m_dir)},
                    {"toolCall": {"name": "invoke_subagent", "args": {"TypeName": "self", "Role": "Worker", "Prompt": "go", "Workspace": "branch"}}, "cwd": str(m_dir)},
                )
                with mock.patch.dict(os.environ, bridge_env, clear=False):
                    for gated_sub in gated_subagents:
                        self.assertEqual(
                            evaluate_hook_request(gated_sub, env=bridge_env)["decision"],
                            "deny",
                            f"Expected /approve gate for: {gated_sub}",
                        )
                self.assertEqual(len(seen_calls), len(gated_subagents))
                seen_calls.clear()

                # Option 1 read-only shell commands, host diagnostics, safe pipes, and search_web auto-approve (0 /approve calls!)
                m_posix = m_dir.as_posix()
                for safe_cmd in (
                    "ls -la",
                    f"ls {m_posix}",
                    f"find {m_posix} -maxdepth 2",
                    f"cat {(m_dir / 'workspace' / 'charter.md').as_posix()}",
                    f"cat {skill_md.as_posix()}",
                    f"head -n 5 {(m_dir / 'workspace' / 'charter.md').as_posix()}",
                    f"git -C {(m_dir / 'output').as_posix()} log -n 5",
                    f"git -C {(m_dir / 'output').as_posix()} branch --show-current",
                    "python3 -m server.cli list",
                    "python3 -m server.cli status m-bridge",
                    "uname -a",
                    "uptime",
                    "hostname -f",
                    "date -u +%Y-%m-%d",
                    "df -h",
                    f"du -sh {m_posix}",
                    "free -h",
                    "lscpu",
                    "lsblk",
                    "top -bn1",
                    "hostnamectl status",
                    "ip -br addr",
                    "ip route show",
                    "systemctl status agy-telegram.service --no-pager",
                    "journalctl -u agy-telegram.service -n 10 --no-pager",
                    "tailscale status",
                    "tailscale serve status",
                    "cat /etc/os-release",
                    "cat /proc/meminfo",
                    "ps aux | grep agy | head -n 5",
                    "cat /etc/os-release | grep PRETTY_NAME | cut -d= -f2",
                    "uname -a && free -h && df -h",
                    "uptime; hostname -f",
                    (
                        f"git -C {(m_dir / 'output').as_posix()} log -n 10 --oneline "
                        "&& echo '---STATE---' "
                        f"&& git -C {(m_dir / 'state').as_posix()} log -n 10 --oneline "
                        "&& echo '---LENSES---' "
                        f"&& ls -la {fake_skills.as_posix()}"
                    ),
                ):
                    self.assertEqual(
                        evaluate_hook_request(
                            {"toolCall": {"name": "run_command", "args": {"CommandLine": safe_cmd}}, "cwd": str(m_dir)},
                            env=bridge_env,
                        )["decision"],
                        "auto_approve",
                        f"Expected auto_approve for safe read-only cmd: {safe_cmd}",
                    )
                # Subprocess sanity check on a host-info pipe + search_web
                self.assertEqual(
                    _invoke_hook_subprocess(
                        {"toolCall": {"name": "run_command", "args": {"CommandLine": "ps aux | grep agy | head -n 5"}}, "cwd": str(m_dir)},
                        bridge_env,
                    )["decision"],
                    "auto_approve",
                )
                self.assertEqual(
                    _invoke_hook_subprocess(
                        {"toolCall": {"name": "search_web", "args": {"query": "piano lessons"}}, "cwd": str(m_dir)},
                        bridge_env,
                    )["decision"],
                    "auto_approve",
                )
                self.assertEqual(len(seen_calls), 0)

                # Unsafe / chained-mutating / out-of-scope / backgrounded shell commands STILL forward to /approve!
                gated_cmds = (
                    "ls && touch /tmp/x",
                    "ls & uname",
                    "ls &&& uname",
                    "echo ok > /tmp/x",
                    "ps aux || id",
                    f"find {m_posix} -delete",
                    f"ls {tmp.as_posix()}",
                    f"du -sh {tmp.as_posix()}",
                    f"cat -n {tmp.as_posix()}",
                    "cat /proc/self/environ",
                    "python3 -m server.cli run m-bridge",
                    f"git -C {(m_dir / 'output').as_posix()} -c core.pager=id log",
                    f"git -C {(m_dir / 'output').as_posix()} branch evil-branch",
                    f"git -C {(m_dir / 'output').as_posix()} diff --no-index /etc/passwd /etc/hosts",
                    f"rg --pre id foo {m_posix}",
                    "hostname evil-host",
                    "date -s 2026-01-01",
                    "ip addr add 1.2.3.4/24 dev eth0",
                    "systemctl restart agy-telegram.service",
                    "systemctl show agy-telegram.service",
                    "journalctl -f",
                    "journalctl --vacuum-size=1M",
                    "tailscale down",
                    "ps aux | sort -o /tmp/out",
                    "sort /etc/passwd",
                )
                with mock.patch.dict(os.environ, bridge_env, clear=False):
                    for gated_cmd in gated_cmds:
                        res_gated = evaluate_hook_request(
                            {"toolCall": {"name": "run_command", "args": {"CommandLine": gated_cmd}}, "cwd": str(m_dir)},
                            env=bridge_env,
                        )
                        self.assertEqual(res_gated["decision"], "deny", f"Expected /approve gate for: {gated_cmd}")
                self.assertEqual(len(seen_calls), len(gated_cmds))
                seen_calls.clear()

                # Arbitrary code/shell command forwards to /approve -> allowed by handler
                self.assertEqual(
                    _invoke_hook_subprocess(
                        {"toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -c 'print(123)'"}}, "cwd": str(m_dir)},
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

    def test_bridge_mode_allows_base_dir_reads_and_hard_denies_credentials_dir(self) -> None:
        td = Path(tempfile.mkdtemp())
        try:
            base_dir = td / "agy-periodic-agent-tasks"
            alpha_dir = base_dir / "alpha"
            missions_dir = base_dir / "missions"
            server_dir = base_dir / "agy-server"
            cred_dir = base_dir / "credentials"
            for d in (alpha_dir, missions_dir, server_dir / "server", server_dir / "docs", cred_dir):
                d.mkdir(parents=True, exist_ok=True)
            (server_dir / "README.md").write_text("# agy-server\n", encoding="utf-8")
            (server_dir / "server" / "cli.py").write_text("# cli\n", encoding="utf-8")
            (cred_dir / ".env").write_text("TELEGRAM_BOT_TOKEN=secret\n", encoding="utf-8")
            (cred_dir / "oauth.json").write_text('{"token":"secret"}\n', encoding="utf-8")
            (cred_dir / "ipc.token").write_text("deadbeef\n", encoding="utf-8")

            from server.core.config import ServerConfig

            cfg = ServerConfig(
                missions_dir=missions_dir,
                db_path=server_dir / "data" / "bridge.db",
                ipc_host="127.0.0.1",
                ipc_port=8765,
                ipc_token_path=cred_dir / "ipc.token",
                agy_bin="/usr/bin/true",
                agy_model="",
                agy_brain_dir=td / "brain",
                agy_timeout_seconds=60,
                timezone_name="America/Los_Angeles",
                runs_tmp_dir=td / "runs",
                alpha_dir=alpha_dir,
                base_dir=base_dir,
                credentials_dir=cred_dir,
            )
            self.assertEqual(cfg.effective_base_dir, base_dir)
            self.assertEqual(cfg.effective_credentials_dir, cred_dir)
            self.assertIn(base_dir, cfg.effective_bridge_read_roots)

            read_roots = os.pathsep.join(str(p) for p in cfg.effective_bridge_read_roots)
            env = {
                "AGY_BRIDGE_ORIGIN": "bridge",
                "AGY_BRIDGE_WORKSPACE": str(alpha_dir),
                "AGY_BRIDGE_READ_ROOTS": read_roots,
                "AGY_CREDENTIALS_DIR": str(cred_dir),
                "BRIDGE_ENV_FILE": "",
            }

            # Reads anywhere in base_dir (including agy-server/server & docs) auto-approve
            for ok_path in (
                server_dir / "README.md",
                server_dir / "server" / "cli.py",
                missions_dir,
                base_dir,
            ):
                self.assertEqual(
                    evaluate_hook_request(
                        {"toolCall": {"name": "read_file", "args": {"Path": str(ok_path)}}, "cwd": str(alpha_dir)},
                        env=env,
                    )["decision"],
                    "auto_approve",
                    f"Expected auto_approve for read inside base_dir: {ok_path}",
                )
            self.assertEqual(
                evaluate_hook_request(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": f"cat {(server_dir / 'README.md').as_posix()}"}}, "cwd": str(alpha_dir)},
                    env=env,
                )["decision"],
                "auto_approve",
            )

            # Reads & writes to credentials/ (folder or any file inside) and ipc.token are HARD-DENIED
            for bad_path in (
                cred_dir,
                cred_dir / ".env",
                cred_dir / "oauth.json",
                cred_dir / "ipc.token",
                Path("/run/agy-telegram/ipc.token"),
            ):
                for tool in ("read_file", "list_dir", "write_file"):
                    res = evaluate_hook_request(
                        {"toolCall": {"name": tool, "args": {"Path": str(bad_path)}}, "cwd": str(alpha_dir)},
                        env=env,
                    )
                    self.assertEqual(
                        res["decision"],
                        "deny",
                        f"Expected hard-deny for {tool}({bad_path}), got {res}",
                    )
                    self.assertIn("forbidden", res.get("reason", "").lower())

            # Shell read commands targeting credentials/ are NOT auto-approved
            for bad_cmd in (
                f"ls {cred_dir.as_posix()}",
                f"cat {(cred_dir / '.env').as_posix()}",
                f"cat {(cred_dir / 'oauth.json').as_posix()}",
                f"cat {(cred_dir / 'ipc.token').as_posix()}",
                "cat /run/agy-telegram/ipc.token",
            ):
                res = evaluate_hook_request(
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}}, "cwd": str(alpha_dir)},
                    env=env,
                )
                self.assertEqual(
                    res["decision"],
                    "deny",
                    f"Expected non-auto-approved deny for shell cmd: {bad_cmd}",
                )

            # Sandbox deny paths include credentials_dir
            my_run = cfg.runs_tmp_dir / "public" / "agy-run-1"
            my_run.mkdir(parents=True)
            deny_paths = _collect_sandbox_deny_paths(cfg, "m1", my_run, {}, network="public_only")
            self.assertIn(cred_dir, deny_paths)
        finally:
            _rmtree_force(td)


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

    def test_sandbox_settings_masks_missions_private_bucket_data_and_opt_in_profile(self) -> None:
        td = Path(tempfile.mkdtemp())
        try:
            cfg = make_test_config(td)
            init_mission(cfg.missions_dir, "pub-a", title="Pub A", network="public_only")
            init_mission(cfg.missions_dir, "priv-b", title="Priv B", network="private_none")
            pub_c = init_mission(cfg.missions_dir, "pub-c", title="Pub C", network="public_only")

            my_run = cfg.runs_tmp_dir / "public" / "agy-run-111"
            other_run = cfg.runs_tmp_dir / "public" / "agy-run-222"
            my_run.mkdir(parents=True)
            other_run.mkdir(parents=True)

            peers = resolve_readable_peer_outputs(cfg.missions_dir, pub_c)
            peers_dir, shared_dir, snaps, ro_paths = _stage_readonly_context(cfg, pub_c, my_run, peers)
            self.assertIn("pub-a", snaps)
            self.assertNotIn("priv-b", snaps)
            # Peer snapshot has README.md but NEVER .git
            self.assertTrue((peers_dir / "pub-a" / "README.md").exists())
            self.assertFalse((peers_dir / "pub-a" / ".git").exists())
            # profile.md is NOT mounted by default (opt-in mount_shared_profile=False)
            self.assertTrue((shared_dir / "GEMINI.md").exists())
            self.assertFalse((shared_dir / "profile.md").exists())

            # Opt-in mount_shared_profile=True mounts profile.md cleanly
            pub_c_opt = dict(pub_c, isolation=dict(pub_c["isolation"], mount_shared_profile=True))
            my_run_opt = cfg.runs_tmp_dir / "public" / "agy-run-111-opt"
            my_run_opt.mkdir(parents=True)
            _, shared_opt, _, _ = _stage_readonly_context(cfg, pub_c_opt, my_run_opt, peers)
            self.assertTrue((shared_opt / "profile.md").exists())

            deny_paths = _collect_sandbox_deny_paths(cfg, "pub-c", my_run, peers, network="public_only")
            settings = _build_sandbox_settings(
                my_run / "workspace",
                my_run / "state",
                my_run / "output",
                ro_paths,
                deny_paths,
                network="public_only",
            )
            deny_rules = set(settings["permissions"]["deny"])
            # Entire ~/missions/ AND runs_tmp/private/ masked unconditionally (zero TOCTOU!)
            self.assertIn(f"read_file({cfg.missions_dir})", deny_rules)
            self.assertIn(f"read_file({cfg.runs_tmp_dir / 'private'})", deny_rules)
            self.assertIn(f"read_file({cfg.db_path.parent})", deny_rules)
            self.assertIn(f"read_file({other_run})", deny_rules)
            self.assertNotIn(f"read_file({my_run})", deny_rules)

            # Default bootstrap prompt vs optional workspace/run_prompt.md override
            ws_dir = my_run / "workspace"
            st_dir = my_run / "state"
            out_dir = my_run / "output"
            for d in (ws_dir, st_dir, out_dir):
                d.mkdir(parents=True, exist_ok=True)
            default_prompt = _build_worker_prompt(
                cfg, pub_c, ws_dir, st_dir, out_dir, shared_dir, snaps,
                trigger_kind="schedule", check_due_note="",
            )
            self.assertIn("Execute the workflow defined in `charter.md`", default_prompt)
            self.assertNotIn("TASK (from workspace/run_prompt.md):", default_prompt)

            (ws_dir / "run_prompt.md").write_text("Run nightly benchmark suite and update output/bench.json.\n", encoding="utf-8")
            custom_prompt = _build_worker_prompt(
                cfg, pub_c, ws_dir, st_dir, out_dir, shared_dir, snaps,
                trigger_kind="manual", check_due_note="delta=1",
            )
            self.assertIn("TASK (from workspace/run_prompt.md):", custom_prompt)
            self.assertIn("Run nightly benchmark suite and update output/bench.json.", custom_prompt)
            self.assertIn("PRE-CHECK DELTA NOTE:", custom_prompt)
        finally:
            _rmtree_force(td)

    def test_stage_b_truncation_fails_closed_and_url_grounding_guard(self) -> None:
        td = Path(tempfile.mkdtemp())
        try:
            fake_bin = make_fake_agy_bin(td)
            cfg = make_test_config(td, agy_bin=fake_bin)
            runner = AgyRunner(cfg)
            mission = {
                "id": "kb",
                "title": "KB",
                "merge_policy": {
                    "workspace": "human_approve",
                    "state": "auto_if_clean",
                    "output": "auto_if_clean",
                    "output_kind": "data_only",
                    "verify_new_urls_in_transcript": True,
                },
            }

            # Oversized diff (>40KB) MUST fail-closed to needs_review without calling Stage B
            big_diff = RepoDiff(
                repo_name="output",
                changes=[FileChange("big.md", "upsert", False, MAX_STAGE_B_DIFF_CHARS + 500)],
                unified_diff="+" + ("x" * (MAX_STAGE_B_DIFF_CHARS + 500)),
            )
            verdict, risk, findings, _s, _m = run_stage_b(cfg, runner, mission, "output", big_diff)
            self.assertEqual(verdict, "needs_review")
            self.assertTrue(any("limit" in f.lower() for f in findings))

            # Grounded URL passes auto_merge; fabricated URL escalates to pending_merge
            ok_diff = RepoDiff(
                repo_name="output",
                changes=[FileChange("a.md", "upsert", False, 40)],
                unified_diff="--- /dev/null\n+++ b/a.md\n@@ -0,0 +1 @@\n+See https://real.example/doc\n",
            )
            sr_ok = scrutinize_repo_diff(
                cfg, runner, mission, "output", ok_diff, {"a.md": b"See https://real.example/doc\n"},
                observed_urls={"https://real.example/doc"},
            )
            self.assertEqual(sr_ok.action, "auto_merge")

            sr_hallucinated = scrutinize_repo_diff(
                cfg, runner, mission, "output", ok_diff, {"a.md": b"See https://real.example/doc\n"},
                observed_urls={"https://other.example/page"},
            )
            self.assertEqual(sr_hallucinated.action, "pending_merge")
            self.assertTrue(any("ungrounded" in f.lower() for f in sr_hallucinated.findings))
        finally:
            _rmtree_force(td)


if __name__ == "__main__":
    unittest.main()
