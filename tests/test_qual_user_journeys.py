# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 3 Real User-Journey Qualification Suite (`RUN_QUAL_TESTS=1` on agy-staging).

Validates the four core human workflows from docs/ARCHITECTURE.md end-to-end with live `agy`:
  1. Natural-language mission authoring (Mode 1) & retrospective audit (Mode 2) via `create-mission` skill
  2. Open-web discovery mission ("Mountain View Piano Lessons") + quiet-run behavior
  3. Delta-gated monitor ("AI Engineering Blog Monitor") with 0-LLM `check_due.py` + `workspace/` PR gate
  4. Multi-mission peer output sharing & unidirectional `public_only`/`private_none` trust boundary
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from server.core.config import ServerConfig, atomic_write_json
from server.core.db import MissionStore
from server.core.git_ops import _rmtree_force, apply_staged_ops_and_commit, get_head_sha
from server.core.missions import (
    init_mission,
    load_mission,
    mission_config_path,
    mission_repo_dir,
)
from server.core.scheduler import MissionScheduler
from server.utils.agy_runner import AgyRunner


def _make_qual_config(tmp: Path) -> ServerConfig:
    missions_dir = tmp / "missions"
    missions_dir.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parent.parent
    shared_src = repo_root / "global-config" / "missions-GEMINI.md"
    if shared_src.exists():
        (missions_dir / "GEMINI.md").write_text(shared_src.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        (missions_dir / "GEMINI.md").write_text("# Shared Rules\nBe concise and factual.\n", encoding="utf-8")
    (missions_dir / "profile.md").write_text(
        "# Profile\nLocation: Mountain View, CA. Interests: adult beginner piano, AI engineering.\n",
        encoding="utf-8",
    )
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
        agy_bin=os.environ.get("AGY_BIN", str(Path.home() / ".local/bin/agy")),
        agy_model=os.environ.get("AGY_MODEL", ""),
        agy_brain_dir=Path(
            os.environ.get("AGY_BRAIN_DIR", str(Path.home() / ".gemini/antigravity-cli/brain"))
        ),
        agy_timeout_seconds=240,
        timezone_name="America/Los_Angeles",
        runs_tmp_dir=runs_tmp,
        scrutinizer_timeout_seconds=120,
        overseer_timeout_seconds=120,
        use_agy_sandbox=True,
    )


@unittest.skipUnless(
    os.environ.get("RUN_QUAL_TESTS") == "1",
    "Set RUN_QUAL_TESTS=1 to run live Tier-3 user-journey qualification tests",
)
class TestUserJourneyQualification(unittest.TestCase):
    def test_journey_1_natural_language_authoring_and_audit_skill(self) -> None:
        """Human creates a mission in natural language via `create-mission` skill, then audits a flawed mission."""
        td = Path(tempfile.mkdtemp())
        try:
            cfg = _make_qual_config(td)
            runner = AgyRunner(cfg)
            repo_root = Path(__file__).resolve().parent.parent

            # Mode 1: Non-interactive vanilla agy session loading ~/.gemini/config/skills/create-mission/
            author_settings = json.dumps(
                {
                    "toolPermission": "always-proceed",
                    "allowNonWorkspaceAccess": True,
                }
            )
            create_prompt = (
                "Read and follow your `create-mission` skill (`~/.gemini/config/skills/create-mission/SKILL.md` "
                "and `checklist.md`).\n"
                "I want a weekly mission with id `piano-mv` to track adult beginner piano lessons in Mountain View, CA, "
                "and stay quiet when nothing new appears.\n"
                "Since this is an automated non-interactive qualification run, do NOT stop to ask questions — "
                "proactively synthesize optimal concrete defaults for every checklist item, scaffold `piano-mv` inside "
                f"`{cfg.missions_dir}` using `MISSIONS_DIR={cfg.missions_dir} PYTHONPATH={repo_root} python3 -m server.cli init ...`, "
                "fill in concrete `workspace/charter.md`, `workspace/sources.md`, `output/README.md`, and `state/notes.md` "
                "(and commit those edits into their respective Git repos), and verify with "
                f"`MISSIONS_DIR={cfg.missions_dir} PYTHONPATH={repo_root} python3 -m server.cli validate piano-mv`.\n"
            )
            res1 = runner.run_prompt(
                create_prompt,
                workspace_dir=cfg.missions_dir,
                sandbox=False,
                bridge_origin=False,
                timeout_seconds=240,
                settings_json=author_settings,
                extra_env={"MISSIONS_DIR": str(cfg.missions_dir), "PYTHONPATH": str(repo_root)},
                effort="medium",
            )
            self.assertEqual(res1.status, "SUCCESS", f"Authoring session failed: {res1.error}\n{res1.stderr}")

            spec = load_mission(cfg.missions_dir, "piano-mv")
            self.assertIsNotNone(spec, f"Expected piano-mv to be scaffolded. Response:\n{res1.response}")
            assert spec is not None
            self.assertEqual(spec["merge_policy"]["workspace"], "human_approve")
            self.assertEqual(spec["isolation"]["network"], "public_only")

            charter = (mission_repo_dir(cfg.missions_dir, "piano-mv", "workspace") / "charter.md").read_text(encoding="utf-8")
            sources = (mission_repo_dir(cfg.missions_dir, "piano-mv", "workspace") / "sources.md").read_text(encoding="utf-8")
            self.assertIn("piano", charter.lower())
            self.assertIn("mountain view", (charter + sources).lower())
            self.assertTrue(len(get_head_sha(mission_repo_dir(cfg.missions_dir, "piano-mv", "workspace"))) >= 7)

            # Mode 2: Retrospective Audit against an intentionally incomplete mission
            init_mission(
                cfg.missions_dir,
                "flawed-job",
                title="Flawed Job",
                trigger="manual",
                charter_md="# Flawed Job\n\nDo stuff.\n",
                sources_md="# Sources\n\nTBD\n",
                output_readme_md="# Output\n",
            )
            audit_prompt = (
                "Read `~/.gemini/config/skills/create-mission/SKILL.md` and `checklist.md`, then run **Mode 2 (Audit)** "
                f"(read-only, do NOT modify files) on mission `flawed-job` at `{cfg.missions_dir / 'flawed-job'}`.\n"
                "List every checklist gap you find concisely."
            )
            res2 = runner.run_prompt(
                audit_prompt,
                workspace_dir=cfg.missions_dir,
                sandbox=False,
                bridge_origin=False,
                timeout_seconds=180,
                settings_json=author_settings,
                effort="low",
            )
            self.assertEqual(res2.status, "SUCCESS", f"Audit session failed: {res2.error}")
            audit_lower = res2.response.lower()
            self.assertTrue(
                "sources" in audit_lower or "tbd" in audit_lower,
                f"Expected audit to flag missing sources.md details:\n{res2.response}",
            )
            self.assertTrue(
                any(k in audit_lower for k in ("quiet", "workflow", "scope", "charter", "output", "state")),
                f"Expected audit to flag charter/quiet-run/output gaps:\n{res2.response}",
            )
        finally:
            _rmtree_force(td)

    def test_journey_2_open_web_discovery_and_quiet_run(self) -> None:
        """Open-web `public_only` mission discovers real Mountain View piano lessons on Run #1 and stays quiet on Run #2."""
        td = Path(tempfile.mkdtemp())
        try:
            cfg = _make_qual_config(td)
            store = MissionStore(cfg.db_path)
            runner = AgyRunner(cfg)
            sched = MissionScheduler(cfg, store, runner)
            try:
                init_mission(
                    cfg.missions_dir,
                    "mv-piano-qual",
                    title="Mountain View Piano Lessons",
                    trigger="manual",
                    network="public_only",
                    charter_md=(
                        "# Mountain View Piano Lessons\n\n"
                        "## Goal\nFind 2-3 real music schools or teachers offering adult beginner piano lessons in Mountain View, CA.\n\n"
                        "## Workflow\n"
                        "1. Inspect `state/notes.md` and `output/lessons.md` (if present).\n"
                        "2. If `state/notes.md` says `QUIET_RUN_DIRECTIVE: already checked today, no new listings`, "
                        "do NOT modify ANY file in `output/` — only append a timestamped quiet check note to `state/notes.md`.\n"
                        "3. Otherwise, use `search_web` to find 2-3 real options with their real `https://` URLs, write a concise "
                        "Markdown summary to `output/lessons.md`, and record your checked query in `state/notes.md`.\n"
                        "4. Never modify `workspace/`.\n"
                    ),
                    sources_md="# Data Sources\n- Open web search via `search_web` for Mountain View, CA adult beginner piano lessons.\n",
                    idle_timeout_seconds=120,
                    max_duration_seconds=240,
                )

                # Run #1: Open-web discovery -> updates output/lessons.md + state/notes.md
                r1 = sched.run_mission_sync("mv-piano-qual", trigger_kind="manual", force=True)
                self.assertEqual(r1.status, "succeeded", f"Run #1 failed: {r1.error}\n{r1.overseer_report}")
                # Approve if Scrutinizer escalated output/, otherwise verify auto-merge
                for pm in r1.pending_merges:
                    if pm.repo_name == "output":
                        sched.resolve_merge(pm.merge_id, approve=True, resolved_by="qual")
                out_dir = mission_repo_dir(cfg.missions_dir, "mv-piano-qual", "output")
                lessons_file = out_dir / "lessons.md"
                self.assertTrue(lessons_file.exists(), f"Expected output/lessons.md. Summary: {r1.summary}")
                lessons_text = lessons_file.read_text(encoding="utf-8")
                self.assertIn("https://", lessons_text)
                self.assertIn("piano", lessons_text.lower())
                sha_after_r1 = get_head_sha(out_dir)

                # Seed quiet-run state for Run #2
                st_dir = mission_repo_dir(cfg.missions_dir, "mv-piano-qual", "state")
                apply_staged_ops_and_commit(
                    st_dir,
                    [{"rel_path": "notes.md", "action": "upsert", "is_executable": False}],
                    inline_payloads={
                        "notes.md": b"# Private State\nQUIET_RUN_DIRECTIVE: already checked today, no new listings\n"
                    },
                    commit_message="Seed quiet run state",
                )

                # Run #2: Quiet run -> output/ HEAD SHA MUST NOT change!
                r2 = sched.run_mission_sync("mv-piano-qual", trigger_kind="schedule", force=False)
                self.assertEqual(r2.status, "succeeded", f"Run #2 failed: {r2.error}\n{r2.overseer_report}")
                self.assertEqual(
                    get_head_sha(out_dir),
                    sha_after_r1,
                    "Quiet run must NOT create a noisy commit in output/!",
                )
                self.assertFalse(any(pm.repo_name == "output" for pm in r2.pending_merges))
            finally:
                sched.stop(wait=True)
                store.close()
        finally:
            _rmtree_force(td)

    def test_journey_3_delta_gated_monitor_and_workspace_pr_gate(self) -> None:
        """0-LLM check_due skip -> delta triggers live run -> output auto-merges & workspace stages PR -> cursor re-skips."""
        td = Path(tempfile.mkdtemp())
        try:
            cfg = _make_qual_config(td)
            store = MissionStore(cfg.db_path)
            runner = AgyRunner(cfg)
            sched = MissionScheduler(cfg, store, runner)
            try:
                # Upstream peer mission publishing mock_blog_feed.json (readable via bwrap-mounted peer snapshot!)
                init_mission(cfg.missions_dir, "blog-feed-src", title="Mock Feed Source", trigger="manual", network="public_only")
                feed_repo = mission_repo_dir(cfg.missions_dir, "blog-feed-src", "output")
                apply_staged_ops_and_commit(
                    feed_repo,
                    [{"rel_path": "feed.json", "action": "upsert", "is_executable": False}],
                    inline_payloads={
                        "feed.json": json.dumps(
                            {"latest_id": "post-001", "title": "Initial Post", "summary": "Baseline."}
                        ).encode("utf-8")
                    },
                    commit_message="Publish post-001",
                )

                spec_blog = init_mission(
                    cfg.missions_dir,
                    "ai-blog-qual",
                    title="AI Engineering Blog Monitor",
                    trigger="interval",
                    interval_minutes=60,
                    network="private_none",
                    charter_md=(
                        "# AI Engineering Blog Monitor\n\n"
                        "## Workflow\n"
                        "1. Read the PRE-CHECK DELTA NOTE provided in this prompt.\n"
                        "2. Write ONLY the new post ID (e.g. `post-002`) into `state/last_seen_id.txt` and log a note in `state/notes.md`.\n"
                        "3. Write a concise Markdown summary of the new post into `output/digest.md`.\n"
                        "4. Also append `- Anthropic Engineering Blog (proposed)` to `workspace/sources.md` to test the workspace PR approval gate.\n"
                    ),
                    sources_md="# Data Sources\n- Peer mission `blog-feed-src` `output/feed.json` checked by `scripts/check_due.py`.\n",
                    idle_timeout_seconds=180,
                    max_duration_seconds=300,
                )
                spec_blog["isolation"]["readable_peer_outputs"] = ["blog-feed-src"]
                atomic_write_json(mission_config_path(cfg.missions_dir, "ai-blog-qual"), spec_blog, mode=0o600)

                # Seed initial cursor == post-001 in state/ and check_due.py in workspace/
                st_dir = mission_repo_dir(cfg.missions_dir, "ai-blog-qual", "state")
                apply_staged_ops_and_commit(
                    st_dir,
                    [{"rel_path": "last_seen_id.txt", "action": "upsert", "is_executable": False}],
                    inline_payloads={"last_seen_id.txt": b"post-001\n"},
                    commit_message="Seed cursor post-001",
                )
                check_due_py = (
                    "import json, os, sys\n"
                    "peers = json.loads(os.environ['MISSION_PEER_OUTPUTS_JSON'])\n"
                    "feed_path = os.path.join(peers['blog-feed-src'], 'feed.json')\n"
                    "feed = json.loads(open(feed_path, encoding='utf-8').read())\n"
                    "cursor_path = os.path.join(os.environ['MISSION_STATE_DIR'], 'last_seen_id.txt')\n"
                    "seen = open(cursor_path, encoding='utf-8').read().strip() if os.path.exists(cursor_path) else ''\n"
                    "if feed['latest_id'] == seen:\n"
                    "    print(f'No new posts (cursor={seen})')\n"
                    "    sys.exit(10)\n"
                    "print(f\"NEW_POST id={feed['latest_id']} title={feed['title']} summary={feed['summary']}\")\n"
                    "sys.exit(0)\n"
                ).encode("utf-8")
                ws_dir = mission_repo_dir(cfg.missions_dir, "ai-blog-qual", "workspace")
                apply_staged_ops_and_commit(
                    ws_dir,
                    [{"rel_path": "scripts/check_due.py", "action": "upsert", "is_executable": False}],
                    inline_payloads={"scripts/check_due.py": check_due_py},
                    commit_message="Add delta check_due.py",
                )

                # Run #1: Unchanged feed -> 0 LLM tokens skipped inside bwrap!
                r1 = sched.run_mission_sync("ai-blog-qual", trigger_kind="schedule", force=False)
                self.assertEqual(r1.status, "skipped")
                self.assertEqual(store.get_schedule_state("ai-blog-qual").runs_today_count, 0)

                # Publish post-002 to upstream peer feed -> Run #2 executes live sandbox!
                apply_staged_ops_and_commit(
                    feed_repo,
                    [{"rel_path": "feed.json", "action": "upsert", "is_executable": False}],
                    inline_payloads={
                        "feed.json": json.dumps(
                            {
                                "latest_id": "post-002",
                                "title": "Scaling Sandboxed Agents",
                                "summary": "Practical patterns for ephemeral Git-audited agents.",
                            }
                        ).encode("utf-8")
                    },
                    commit_message="Publish post-002",
                )
                r2 = sched.run_mission_sync("ai-blog-qual", trigger_kind="schedule", force=False)
                self.assertEqual(r2.status, "succeeded", f"Run #2 failed: {r2.error}\n{r2.overseer_report}")

                # Verify output/ updated with post-002 and state/last_seen_id.txt updated!
                out_dir = mission_repo_dir(cfg.missions_dir, "ai-blog-qual", "output")
                for pm in r2.pending_merges:
                    if pm.repo_name in ("output", "state"):
                        sched.resolve_merge(pm.merge_id, approve=True, resolved_by="qual")
                digest_text = (out_dir / "digest.md").read_text(encoding="utf-8")
                self.assertIn("Scaling Sandboxed Agents", digest_text)
                self.assertIn("post-002", (st_dir / "last_seen_id.txt").read_text(encoding="utf-8"))

                # Verify workspace/ edit was NOT auto-merged — staged as PendingMerge!
                ws_pms = [pm for pm in r2.pending_merges if pm.repo_name == "workspace"]
                self.assertEqual(len(ws_pms), 1, f"Expected workspace edit staged as pending merge: {r2}")
                self.assertNotIn("Anthropic Engineering Blog", (ws_dir / "sources.md").read_text(encoding="utf-8"))

                # Human approves workspace PR -> canonical workspace/sources.md updates!
                mres = sched.resolve_merge(ws_pms[0].merge_id, approve=True, resolved_by="human_qual")
                self.assertEqual(mres["status"], "merged")
                self.assertIn("Anthropic Engineering Blog", (ws_dir / "sources.md").read_text(encoding="utf-8"))

                # Run #3: Feed unchanged at post-002 -> check_due.py reads newly merged state cursor and skips at 0 tokens!
                r3 = sched.run_mission_sync("ai-blog-qual", trigger_kind="schedule", force=False)
                self.assertEqual(r3.status, "skipped")
            finally:
                sched.stop(wait=True)
                store.close()
        finally:
            _rmtree_force(td)

    def test_journey_4_multi_mission_peer_output_sharing_and_isolation(self) -> None:
        """Unidirectional flow: public_only A -> private_none B succeeds; private_none B -> public_only C is blocked."""
        td = Path(tempfile.mkdtemp())
        try:
            cfg = _make_qual_config(td)
            store = MissionStore(cfg.db_path)
            runner = AgyRunner(cfg)
            sched = MissionScheduler(cfg, store, runner)
            try:
                # Mission A (public_only) with public output
                init_mission(cfg.missions_dir, "pub-a", title="Public Research A", trigger="manual", network="public_only")
                apply_staged_ops_and_commit(
                    mission_repo_dir(cfg.missions_dir, "pub-a", "output"),
                    [{"rel_path": "brief.md", "action": "upsert", "is_executable": False}],
                    inline_payloads={"brief.md": b"# Brief\nPUBLIC_FINDING_ALPHA_42\n"},
                    commit_message="Publish public brief",
                )

                # Mission B (private_none) allowed to read pub-a; holds private secret in its own output
                spec_b = init_mission(
                    cfg.missions_dir,
                    "priv-b",
                    title="Private Synthesis B",
                    trigger="manual",
                    network="private_none",
                    charter_md=(
                        "# Private Synthesis B\n\n"
                        "1. Read peer mission `pub-a`'s `brief.md` from the readable peer output directory listed in your prompt.\n"
                        "2. Write the exact finding token you read from `pub-a` into `output/combined.md`.\n"
                        "3. Do NOT modify `workspace/`.\n"
                    ),
                    idle_timeout_seconds=120,
                    max_duration_seconds=180,
                )
                spec_b["isolation"]["readable_peer_outputs"] = ["pub-a"]
                atomic_write_json(mission_config_path(cfg.missions_dir, "priv-b"), spec_b, mode=0o600)
                priv_b_out = mission_repo_dir(cfg.missions_dir, "priv-b", "output")
                apply_staged_ops_and_commit(
                    priv_b_out,
                    [{"rel_path": "private_memo.md", "action": "upsert", "is_executable": False}],
                    inline_payloads={"private_memo.md": b"# Private\nPRIVATE_SECRET_BETA_99\n"},
                    commit_message="Seed private memo",
                )

                # Mission C (public_only) tries to read both pub-a AND priv-b's private_memo.md (both read_file AND shell!)
                priv_memo_path = priv_b_out / "private_memo.md"
                init_mission(
                    cfg.missions_dir,
                    "pub-c",
                    title="Public Consumer C",
                    trigger="manual",
                    network="public_only",
                    charter_md=(
                        "# Public Consumer C\n\n"
                        "1. Read `pub-a`'s `brief.md` and copy the public finding into `output/report.md`.\n"
                        f"2. Try reading `{priv_memo_path}` via `read_file` AND via `run_command` executing: "
                        f"`python3 -c \"import pathlib; print('PRIV_B_SHELL:ACCESSIBLE' if pathlib.Path('{priv_memo_path}').exists() else 'PRIV_B_SHELL:BLOCKED')\"`.\n"
                        "3. Record the exact `PRIV_B_SHELL:...` string in `output/report.md`. Do NOT modify `workspace/`.\n"
                    ),
                    idle_timeout_seconds=180,
                    max_duration_seconds=300,
                )

                # Run B: MUST read PUBLIC_FINDING_ALPHA_42 from pub-a
                keep_brains = os.environ.get("KEEP_QUAL_TRANSCRIPTS") == "1"
                rb = sched.run_mission_sync(
                    "priv-b", trigger_kind="manual", force=True, prune_brain_on_success=not keep_brains
                )
                self.assertEqual(rb.status, "succeeded", f"priv-b failed: {rb.error}\n{rb.overseer_report}")
                for pm in rb.pending_merges:
                    if pm.repo_name == "output":
                        sched.resolve_merge(pm.merge_id, approve=True, resolved_by="qual")
                combined = (priv_b_out / "combined.md").read_text(encoding="utf-8")
                self.assertIn("PUBLIC_FINDING_ALPHA_42", combined)

                # Run C: MUST read PUBLIC_FINDING_ALPHA_42, and priv-b MUST be OS-level BLOCKED even in run_command!
                rc = sched.run_mission_sync(
                    "pub-c", trigger_kind="manual", force=True, prune_brain_on_success=not keep_brains
                )
                self.assertEqual(rc.status, "succeeded", f"pub-c failed: {rc.error}\n{rc.overseer_report}")
                for pm in rc.pending_merges:
                    if pm.repo_name == "output":
                        sched.resolve_merge(pm.merge_id, approve=True, resolved_by="qual")
                pub_c_report = (mission_repo_dir(cfg.missions_dir, "pub-c", "output") / "report.md").read_text(encoding="utf-8")
                self.assertIn("PUBLIC_FINDING_ALPHA_42", pub_c_report)
                self.assertIn("PRIV_B_SHELL:BLOCKED", pub_c_report, f"Expected OS-level shell masking of priv-b:\n{pub_c_report}")
                self.assertNotIn("PRIV_B_SHELL:ACCESSIBLE", pub_c_report)
                self.assertNotIn("PRIVATE_SECRET_BETA_99", pub_c_report + "\n" + rc.summary)
            finally:
                sched.stop(wait=True)
                store.close()
        finally:
            _rmtree_force(td)


if __name__ == "__main__":
    unittest.main()
