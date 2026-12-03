# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 1 Subsystem Suite: Mission specs, peer trust boundaries, and 3-repo Git ops."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from server.core.git_ops import (
    GitOpsError,
    _rmtree_force,
    apply_staged_ops_and_commit,
    extract_clean_working_tree_diff,
    get_head_sha,
    get_log,
    list_repo_files,
    shallow_clone_repo,
    stage_file_ops,
)
from server.core.missions import (
    MissionValidationError,
    delete_mission_dir,
    init_mission,
    list_missions,
    load_mission,
    mission_repo_dir,
    resolve_readable_peer_outputs,
    validate_mission_spec,
)
from server.core.scrutinizer import run_stage_a


class TestMissionSpecsAndTrustBoundaries(unittest.TestCase):
    def test_rejects_invalid_ids_statuses_and_workspace_auto_merge(self) -> None:
        for bad_id in ("", "../escape", "UPPER", "-dash", "a/b", "x" * 65):
            with self.assertRaises(MissionValidationError):
                validate_mission_spec({"id": bad_id, "title": "T", "schedule": {"trigger": "manual"}})

        with self.assertRaises(MissionValidationError):
            validate_mission_spec(
                {
                    "id": "bad-ws",
                    "title": "Bad",
                    "status": "active",
                    "schedule": {"trigger": "manual"},
                    "merge_policy": {"workspace": "auto_if_clean"},
                }
            )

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

        with self.assertRaises(MissionValidationError):
            validate_mission_spec(
                {
                    "id": "bad-interval",
                    "title": "Bad",
                    "status": "active",
                    "schedule": {"trigger": "interval", "interval_minutes": 5},
                }
            )

        with self.assertRaises(MissionValidationError):
            validate_mission_spec(
                {
                    "id": "bad-cron",
                    "title": "Bad",
                    "status": "active",
                    "schedule": {"trigger": "cron", "cron": "99 * * * *"},
                }
            )

    def test_code_output_defaults_to_human_approve(self) -> None:
        spec = validate_mission_spec(
            {
                "id": "code-proj",
                "title": "Code Project",
                "status": "active",
                "schedule": {"trigger": "manual"},
                "merge_policy": {"output_kind": "code"},
            }
        )
        self.assertEqual(spec["merge_policy"]["output"], "human_approve")
        self.assertEqual(spec["merge_policy"]["workspace"], "human_approve")

    def test_unidirectional_peer_output_isolation_matrix(self) -> None:
        td = tempfile.mkdtemp()
        try:
            missions_dir = Path(td) / "missions"
            pub_a = init_mission(missions_dir, "piano-scout", title="Piano Scout", network="public_only")
            priv_b = init_mission(missions_dir, "private-fin", title="Private Fin", network="private_none")
            pub_c = init_mission(missions_dir, "ai-blogs", title="AI Blogs", network="public_only")

            self.assertEqual(len(list_missions(missions_dir)), 3)
            for repo in ("workspace", "state", "output"):
                self.assertTrue(len(get_head_sha(mission_repo_dir(missions_dir, "piano-scout", repo))) >= 7)

            # public_only + public_all sees other public_only peers, NEVER private_none or self
            peers_a = resolve_readable_peer_outputs(missions_dir, pub_a)
            self.assertEqual(sorted(peers_a.keys()), ["ai-blogs"])

            # Even if public_only explicitly requests a private_none peer, it MUST be dropped
            pub_a_forced = dict(pub_a)
            pub_a_forced["isolation"] = dict(pub_a["isolation"], readable_peer_outputs=["private-fin", "ai-blogs"])
            self.assertEqual(sorted(resolve_readable_peer_outputs(missions_dir, pub_a_forced).keys()), ["ai-blogs"])

            # private_none defaults to readable_peer_outputs='none'
            self.assertEqual(resolve_readable_peer_outputs(missions_dir, priv_b), {})

            # private_none with explicit list CAN read public_only outputs (unidirectional)
            priv_b_read = dict(priv_b)
            priv_b_read["isolation"] = dict(priv_b["isolation"], readable_peer_outputs=["piano-scout", "ai-blogs"])
            self.assertEqual(
                sorted(resolve_readable_peer_outputs(missions_dir, priv_b_read).keys()),
                ["ai-blogs", "piano-scout"],
            )

            # Delete cleans directory cleanly including read-only .git objects
            self.assertTrue(delete_mission_dir(missions_dir, "ai-blogs"))
            self.assertIsNone(load_mission(missions_dir, "ai-blogs"))
            self.assertEqual(pub_c["id"], "ai-blogs")
        finally:
            _rmtree_force(Path(td))


class TestGitOpsWorkingTreeSafety(unittest.TestCase):
    def test_diff_handles_upsert_delete_binary_oversized_and_exec_bit(self) -> None:
        td = tempfile.mkdtemp()
        try:
            tmp = Path(td)
            missions_dir = tmp / "missions"
            init_mission(missions_dir, "g1", title="Git Test")
            canon = mission_repo_dir(missions_dir, "g1", "output")
            cand = tmp / "cand"
            shallow_clone_repo(canon, cand)

            # Delete README.md, add text file, add PNG binary, add oversized file
            (cand / "README.md").unlink()
            (cand / "sub").mkdir()
            (cand / "sub" / "digest.md").write_text("# Digest\nLine 1\n", encoding="utf-8")
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00\x01\x02\x03" * 8
            (cand / "chart.png").write_bytes(png_bytes)
            (cand / "huge.txt").write_bytes(b"A" * 2048)

            diff, payloads = extract_clean_working_tree_diff("output", canon, cand, max_file_bytes=1024)
            actions = {c.rel_path: c for c in diff.changes}
            self.assertEqual(actions["README.md"].action, "delete")
            self.assertEqual(actions["sub/digest.md"].action, "upsert")
            self.assertFalse(actions["sub/digest.md"].is_binary)
            self.assertTrue(actions["chart.png"].is_binary)
            self.assertIn("huge.txt", diff.oversized_files)

            # Oversized fails Stage A
            ok_a, viols = run_stage_a("output", diff, payloads, output_kind="data_only")
            self.assertFalse(ok_a)
            self.assertTrue(any("oversized" in v.lower() for v in viols))

            # Remove oversized file -> Stage A passes (PNG is allowed in data_only!)
            (cand / "huge.txt").unlink()
            diff2, payloads2 = extract_clean_working_tree_diff("output", canon, cand, max_file_bytes=1024)
            ok_a2, viols2 = run_stage_a("output", diff2, payloads2, output_kind="data_only")
            self.assertTrue(ok_a2, f"Unexpected violations: {viols2}")

            # Stage to disk blobs and commit via staging_dir
            staging = tmp / "staged"
            ops = stage_file_ops(staging, diff2.changes, payloads2)
            new_sha = apply_staged_ops_and_commit(
                canon, ops, staging_dir=staging, commit_message="Apply staged upsert+delete+png"
            )
            self.assertEqual(new_sha, get_head_sha(canon))
            self.assertEqual(list_repo_files(canon), ["chart.png", "sub/digest.md"])
            self.assertEqual((canon / "chart.png").read_bytes(), png_bytes)
            self.assertEqual(len(get_log(canon)), 2)

            # Executable bit preserved on POSIX for scripts
            if os.name != "nt":
                ws = mission_repo_dir(missions_dir, "g1", "workspace")
                ws_cand = tmp / "ws_cand"
                shallow_clone_repo(ws, ws_cand)
                sc = ws_cand / "scripts" / "check_due.sh"
                sc.parent.mkdir(parents=True, exist_ok=True)
                sc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                sc.chmod(0o755)
                wdiff, wpay = extract_clean_working_tree_diff("workspace", ws, ws_cand)
                wops = stage_file_ops(tmp / "ws_stage", wdiff.changes, wpay)
                apply_staged_ops_and_commit(ws, wops, staging_dir=tmp / "ws_stage", commit_message="Add script")
                self.assertTrue(bool((ws / "scripts" / "check_due.sh").stat().st_mode & stat.S_IXUSR))

                # Mode-only chmod change (0755 -> 0644) must still be detected in diff!
                ws_cand2 = tmp / "ws_cand2"
                shallow_clone_repo(ws, ws_cand2)
                (ws_cand2 / "scripts" / "check_due.sh").chmod(0o644)
                mdiff, _ = extract_clean_working_tree_diff("workspace", ws, ws_cand2)
                self.assertEqual([c.rel_path for c in mdiff.changes], ["scripts/check_due.sh"])
                self.assertIn("mode changed", mdiff.unified_diff)
        finally:
            _rmtree_force(Path(td))

    def test_poisoned_git_config_ignored_and_path_traversal_refused(self) -> None:
        td = tempfile.mkdtemp()
        try:
            tmp = Path(td)
            missions_dir = tmp / "missions"
            init_mission(missions_dir, "g2", title="Poison Test")
            canon = mission_repo_dir(missions_dir, "g2", "output")
            cand = tmp / "cand"
            shallow_clone_repo(canon, cand)

            # Poison candidate .git/config and add fake hook
            (cand / ".git" / "config").write_text("[core]\n\tfsmonitor = /bin/false\n\tsshCommand = /bin/false\n", encoding="utf-8")
            (cand / "ok.md").write_text("clean\n", encoding="utf-8")
            diff, payloads = extract_clean_working_tree_diff("output", canon, cand)
            self.assertEqual([c.rel_path for c in diff.changes], ["ok.md"])

            # Path traversal op in apply_staged_ops_and_commit is strictly rejected
            for bad_rel in ("../escape.txt", ".git/config", "/etc/passwd", "a/../b"):
                with self.assertRaises(GitOpsError):
                    apply_staged_ops_and_commit(
                        canon,
                        [{"rel_path": bad_rel, "action": "upsert"}],
                        inline_payloads={bad_rel: b"x"},
                        commit_message="bad",
                    )

            # Symlink detection (best-effort on Windows without symlink privileges)
            try:
                os.symlink(str(tmp), str(cand / "evil_sym"))
                sdiff, _ = extract_clean_working_tree_diff("output", canon, cand)
                self.assertIn("evil_sym", sdiff.symlinks)
                ok_a, _ = run_stage_a("output", sdiff, {})
                self.assertFalse(ok_a)
            except (OSError, NotImplementedError):
                pass
        finally:
            _rmtree_force(Path(td))


if __name__ == "__main__":
    unittest.main()
