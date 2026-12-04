# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Tier 1 Contract Suite: Global mission rules, authoring/review skills, and deploy sync."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GLOBAL_CFG = REPO_ROOT / "global-config"
SKILLS_DIR = GLOBAL_CFG / "skills"


class TestMissionSkillsContract(unittest.TestCase):
    def test_missions_gemini_within_prompt_budget_and_has_core_invariants(self) -> None:
        path = GLOBAL_CFG / "missions-GEMINI.md"
        self.assertTrue(path.is_file(), "Missing global-config/missions-GEMINI.md")
        text = path.read_text(encoding="utf-8")
        # sandbox.py truncates shared GEMINI.md at 6,000 chars; keep well below 3,500 chars
        self.assertLessEqual(
            len(text),
            3500,
            f"missions-GEMINI.md is too large ({len(text)} chars > 3500)",
        )
        lower = text.lower()
        for expected in (
            "incremental",
            "2 mib",
            "quiet",
            "state/",
            "output/",
            "workspace/",
            "subagent",
            "url",
        ):
            self.assertIn(expected, lower, f"missions-GEMINI.md missing core invariant: {expected!r}")

    def test_all_global_skills_have_valid_frontmatter(self) -> None:
        expected_skills = ("commit-audit", "create-mission", "review-mission")
        for skill_name in expected_skills:
            skill_md = SKILLS_DIR / skill_name / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"Missing {skill_md}")
            text = skill_md.read_text(encoding="utf-8")
            m = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
            self.assertIsNotNone(m, f"{skill_md} missing YAML frontmatter")
            assert m is not None
            fm = m.group(1)
            self.assertIn(f"name: {skill_name}", fm, f"{skill_md} frontmatter name mismatch")
            self.assertIn("description:", fm, f"{skill_md} frontmatter missing description")

    def test_create_mission_delegates_to_review_mission_and_draft_flow(self) -> None:
        create_md = (SKILLS_DIR / "create-mission" / "SKILL.md").read_text(encoding="utf-8")
        checklist_md = (SKILLS_DIR / "create-mission" / "checklist.md").read_text(encoding="utf-8")
        self.assertIn("review-mission/SKILL.md", create_md)
        self.assertIn("--status draft", create_md)
        self.assertIn("Mode 2", create_md)
        self.assertIn("review-mission", checklist_md)

    def test_review_mission_lenses_exist_are_concise_and_referenced(self) -> None:
        review_md = (SKILLS_DIR / "review-mission" / "SKILL.md").read_text(encoding="utf-8")
        lenses_dir = SKILLS_DIR / "review-mission" / "lenses"
        expected_lenses = (
            "ingestion-and-kernel.md",
            "work-logic-and-rigor.md",
            "state-and-bitrot.md",
            "output-and-simplicity.md",
            "challenger.md",
        )
        for fname in expected_lenses:
            fpath = lenses_dir / fname
            self.assertTrue(fpath.is_file(), f"Missing review-mission lens: {fpath}")
            self.assertIn(f"lenses/{fname}", review_md, f"review-mission/SKILL.md does not reference lenses/{fname}")
            lines = fpath.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(
                len(lines),
                100,
                f"Lens file {fname} should stay concise (<= 100 lines, got {len(lines)})",
            )

        # Verify quiet-cycle existing-output reality verification + anti-bloat Challenger rules exist
        bitrot_text = (lenses_dir / "state-and-bitrot.md").read_text(encoding="utf-8").lower()
        self.assertIn("reality", bitrot_text)
        self.assertIn("state/", bitrot_text)
        challenger_text = (lenses_dir / "challenger.md").read_text(encoding="utf-8").lower()
        self.assertIn("confidence >= 80", challenger_text)
        self.assertIn("rigor theater", challenger_text)

    def test_deploy_scripts_sync_skills_recursively(self) -> None:
        for script_rel in ("scripts/deploy.ps1", "scripts/deploy-local.sh"):
            text = (REPO_ROOT / script_rel).read_text(encoding="utf-8")
            self.assertIn(
                "global-config/skills",
                text,
                f"{script_rel} must sync global-config/skills",
            )
            self.assertIn(
                "cp -r",
                text,
                f"{script_rel} must recursively copy managed skill directories (for review-mission/lenses/)",
            )


if __name__ == "__main__":
    unittest.main()
