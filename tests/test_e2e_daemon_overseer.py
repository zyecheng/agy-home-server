# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 2 Live Daemon & Overseer E2E Suite (`RUN_LIVE_AGY_E2E=1`): live systemd API/SSE + real timeout Overseer."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from server.core.config import ServerConfig, post_bridge_ipc
from server.core.db import MissionStore
from server.core.git_ops import _rmtree_force
from server.core.missions import init_mission
from server.core.scheduler import MissionScheduler
from server.utils.agy_runner import AgyRunner


@unittest.skipUnless(
    os.environ.get("RUN_LIVE_AGY_E2E") == "1",
    "Set RUN_LIVE_AGY_E2E=1 to run live daemon & overseer E2E tests",
)
class TestLiveDaemonAndOverseerE2E(unittest.TestCase):
    def test_live_systemd_daemon_api_and_sse_roundtrip(self) -> None:
        """Exercises the live `agy-telegram.service` Control Plane over localhost HTTP + SSE."""
        default_token_path = Path(__file__).resolve().parent.parent / "data" / "ipc.token"
        if not default_token_path.exists():
            default_token_path = Path.home() / "agy-server" / "data" / "ipc.token"
        token_path = Path(os.environ.get("BRIDGE_IPC_TOKEN_PATH", str(default_token_path)))
        if not token_path.exists():
            self.skipTest(f"Live daemon ipc.token not found at {token_path}")

        host = os.environ.get("BRIDGE_IPC_HOST", "127.0.0.1")
        port = int(os.environ.get("BRIDGE_IPC_PORT", "8765"))
        token = token_path.read_text(encoding="utf-8").strip()

        # Verify daemon /health responds with authenticated metrics
        code, health = post_bridge_ipc(host, port, token_path, "/health", {}, method="GET", timeout=10)
        self.assertEqual(code, 200)
        self.assertTrue(health.get("ok"))
        self.assertEqual(health.get("service"), "agy-missions-v3")

        mid = f"e2e-live-daemon-{int(time.time()) % 10000}"
        sse_lines: list[str] = []
        stop_sse = threading.Event()

        def _sse_reader() -> None:
            req = urllib.request.Request(
                f"http://{host}:{port}/events",
                headers={"X-Bridge-Token": token},
            )
            try:
                with urllib.request.urlopen(req, timeout=200) as resp:
                    while not stop_sse.is_set():
                        raw = resp.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8", errors="replace")
                        sse_lines.append(line)
                        if "event: run_finished" in "".join(sse_lines):
                            break
            except Exception:
                pass

        try:
            # 1. Create a lightweight offline mission via live daemon API
            code, created = post_bridge_ipc(
                host,
                port,
                token_path,
                "/missions",
                {
                    "id": mid,
                    "title": "Live Daemon SSE Smoke",
                    "trigger": "manual",
                    "network": "private_none",
                    "charter_md": (
                        "# Live Daemon SSE Smoke\n\n"
                        "1. Write a 2-line greeting to `output/hello.md`.\n"
                        "2. Write a 1-line note to `state/notes.md`.\n"
                        "3. Do NOT modify `workspace/`.\n"
                    ),
                },
                timeout=30,
            )
            self.assertEqual(code, 201, f"Create failed: {created}")

            # 2. Subscribe to live SSE stream and trigger synchronous run via API
            t_sse = threading.Thread(target=_sse_reader, daemon=True)
            t_sse.start()
            time.sleep(0.3)

            code, run_resp = post_bridge_ipc(
                host,
                port,
                token_path,
                f"/missions/{mid}/run",
                {"force": True, "sync": True},
                timeout=210,
            )
            self.assertEqual(code, 200, f"Run failed: {run_resp}")
            self.assertEqual(run_resp.get("status"), "succeeded", f"Unexpected run status: {run_resp}")

            t_sse.join(timeout=5)
            stop_sse.set()
            joined_sse = "".join(sse_lines)
            self.assertIn("event: run_started", joined_sse)
            self.assertIn("event: run_finished", joined_sse)

            # 3. Inspect output repo tree & run history via API
            code, tree = post_bridge_ipc(
                host, port, token_path, f"/missions/{mid}/repo/output/tree", {}, method="GET"
            )
            self.assertEqual(code, 200)
            self.assertIn("hello.md", tree.get("files", []))

            code, runs_resp = post_bridge_ipc(
                host, port, token_path, f"/missions/{mid}/runs", {}, method="GET"
            )
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(runs_resp.get("runs", [])), 1)
        finally:
            stop_sse.set()
            post_bridge_ipc(host, port, token_path, f"/missions/{mid}", {}, method="DELETE", timeout=15)

    def test_live_timeout_triggers_real_overseer_diagnosis(self) -> None:
        """Forces a real sandbox run ceiling timeout and verifies preserved artifacts + live Overseer report."""
        td = Path(tempfile.mkdtemp())
        try:
            missions_dir = td / "missions"
            missions_dir.mkdir(parents=True)
            (missions_dir / "GEMINI.md").write_text("# Shared Rules\nFollow charter.\n", encoding="utf-8")
            data_dir = td / "data"
            data_dir.mkdir(parents=True)
            runs_tmp = td / "runs_tmp"
            runs_tmp.mkdir(parents=True)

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
                agy_timeout_seconds=60,
                timezone_name="America/Los_Angeles",
                runs_tmp_dir=runs_tmp,
                scrutinizer_timeout_seconds=120,
                overseer_timeout_seconds=120,
                use_agy_sandbox=True,
            )
            store = MissionStore(cfg.db_path)
            runner = AgyRunner(cfg)
            sched = MissionScheduler(cfg, store, runner)
            try:
                # 60s hard ceiling with a 150s blocking sleep guarantees a real timeout!
                init_mission(
                    cfg.missions_dir,
                    "timeout-probe",
                    title="Timeout Overseer Probe",
                    trigger="manual",
                    network="private_none",
                    charter_md=(
                        "# Timeout Overseer Probe\n\n"
                        "1. First write `starting long task` to `state/notes.md`.\n"
                        "2. Then execute `python3 -c 'import time; time.sleep(150)'` using `run_command` and "
                        "WAIT until that command finishes completely before responding. Do NOT return early.\n"
                    ),
                    idle_timeout_seconds=35,
                    max_duration_seconds=60,
                )
                outcome = sched.run_mission_sync("timeout-probe", trigger_kind="manual", force=True)
                self.assertIn(outcome.status, ("timeout", "failed"), f"Expected timeout/failed, got {outcome}")
                self.assertTrue(outcome.overseer_report.strip(), "Expected non-empty Overseer diagnostic report")
                self.assertGreaterEqual(len(outcome.overseer_report.strip()), 60)
                art_dir = Path(outcome.run.artifacts_dir)
                self.assertTrue(art_dir.is_dir())
                self.assertTrue((art_dir / "run_meta.json").is_file())
                self.assertTrue((art_dir / "overseer_report.md").is_file())
            finally:
                sched.stop(wait=True)
                store.close()
        finally:
            _rmtree_force(td)


if __name__ == "__main__":
    unittest.main()
