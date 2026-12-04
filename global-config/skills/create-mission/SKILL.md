---
name: create-mission
description: >-
  Conversational, proposal-first workflow to draft new Autonomous Missions v3 under
  ~/missions/<id>/ in `draft` status, automatically run a fresh-eyes multi-perspective
  `review-mission` pass before activation, and validate/activate cleanly. Also supports
  Mode 2 retrospective audits by delegating to `review-mission`.
---

<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Create Autonomous Missions (`create-mission`)

Keep mission creation fast, conversational, and low-friction: **draft naturally first, then let the sibling `review-mission` skill (`~/.gemini/config/skills/review-mission/SKILL.md`) harden the spec from a fresh cold-start perspective before activation.**

Read [checklist.md](./checklist.md) for the mechanical pre-flight verification checks.

## Operating Principle: Proposal-First Drafting (Not an Interrogation)
1. When the user describes a goal, check existing missions (`python3 -m server.cli list`) to avoid duplication and spot reusable peer `output/` repos.
2. Proactively draft concrete defaults for `mission.json`, `workspace/charter.md`, `workspace/sources.md`, `state/`, and `output/README.md` (probing candidate URLs/feeds if fixed-source so you know whether a 0-LLM `workspace/scripts/check_due.py` fits).
3. Ask at most **2–3 focused questions** only for genuine personal preference or ambiguity (criteria, exclusions, private-data sensitivity, budget/radius/cadence). Do **not** walk the user through a long upfront questionnaire.

## Mode 1 — Draft → Review → Activate
1. **Scaffold in `draft` status:** Run `python3 -m server.cli init <id> --title "..." --status draft ...` (with appropriate `--trigger`, `--cron`/`--interval-minutes`, `--network`, `--output-kind`).
2. **Populate the initial mission spec:**
   - Tune `mission.json` as needed (`effort`, `idle_timeout_seconds`, `max_duration_seconds`, `min_cooldown_minutes`, `max_runs_per_day`, `readable_peer_outputs`, `mount_shared_profile`, `merge_policy.verify_new_urls_in_transcript`). Keep `merge_policy.workspace == "human_approve"`.
   - Write concrete, self-contained `workspace/charter.md` and `workspace/sources.md` (plus optional `workspace/scripts/check_due.py` or `.agents/skills/` if warranted).
   - Initialize `output/README.md` (front-loaded BLUF + schema) and any initial `state/` tracking files.
   - Commit clean initial commits across `workspace/`, `state/`, and `output/`.
3. **Run Mechanical Pre-Flight ([checklist.md](./checklist.md)):** Verify `python3 -m server.cli validate <id>` passes and dry-test `workspace/scripts/check_due.py` (if present).
4. **Run Post-Draft Spec Review (`review-mission`):**
   - Load and execute `~/.gemini/config/skills/review-mission/SKILL.md` against `~/missions/<id>/` (default `standard` mode).
   - **Interactive sessions:** Present the Reviewer's numbered findings (`Blocking` vs `Suggestion`), apply the fixes the user approves, commit them cleanly, and re-run `python3 -m server.cli validate <id>`.
   - **Automated / non-interactive sessions:** Apply all surviving `blocking` fixes (and high-value low-risk suggestions), commit cleanly, and re-run `python3 -m server.cli validate <id>`.
5. **Activate:** Flip `status` from `"draft"` to `"active"` (via `python3 -m server.cli resume <id>` or updating `mission.json` + `cli validate <id>`) once zero unresolved `blocking` findings remain.

## Mode 2 — Retrospective Audit (Delegates to `review-mission`)
When asked to audit an existing mission (`~/missions/<id>/`) or multiple missions:
1. Run the mechanical checks in [checklist.md](./checklist.md).
2. Load and execute `~/.gemini/config/skills/review-mission/SKILL.md` in retrospective mode (inspecting `mission.json`, `workspace/`, `state/`, `output/`, and recent `output/`/`state/` Git history).
3. Stay read-only by default; present the numbered findings and apply only the patches the user approves.
