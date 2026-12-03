---
name: create-mission
description: >-
  Dual-mode skill to (1) create new autonomous v3 missions from natural language using a
  proposal-first completeness checklist, and (2) audit existing missions under ~/missions/<id>/
  for due diligence and recommended upgrades.
---

<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Create & Audit Autonomous Missions (`create-mission`)

Read [checklist.md](./checklist.md) for the authoritative completeness rubric before creating or auditing a mission.

## Core Operating Principle: Proposal-First (Consultative, Not Interrogative)
Treat `checklist.md` as a **completeness rubric, never a rigid Q&A form**:
1. When the user gives a high-level goal, **proactively infer and draft optimal defaults** for every derivable checklist item (probe URLs/RSS feeds to decide whether a 0-LLM `workspace/scripts/check_due.py` fits, recommend concrete `output/` filenames & table columns, recommend `state/` dedup/tracking files, and pick safe `isolation`, `schedule`, and `merge_policy` defaults).
2. Ask clarifying questions **only** for genuine ambiguity or personal preference (criteria, exclusions, private-data sensitivity, budget/radius).
3. Present one complete, concrete draft proposal so the user can tweak or approve in a single turn.

## Mode 1 — Guided Creation
1. Parse the user's goal and check existing missions (`python3 -m server.cli list`) to avoid overlap or discover reusable sibling `output/` repos.
2. Proactively fill out every item in [checklist.md](./checklist.md), asking at most 2–3 high-leverage clarifying questions if truly ambiguous.
3. On confirmation, scaffold the mission via CLI (`python3 -m server.cli init <id> --title "..." ...`), populate:
   - `mission.json` (schedule, isolation `network`, `idle_timeout_seconds`, `max_duration_seconds`, `merge_policy`)
   - `workspace/charter.md` (goals, scope, exclusions, workflow)
   - `workspace/sources.md` (semi-formal data source map)
   - Optional `workspace/scripts/check_due.py` (for fixed-source 0-LLM pre-checks: exit `10` = skip at 0 tokens, exit `0` = run) and any collection/helper scripts or `.agents/skills/`
   - `output/README.md` (initial deliverable schema & layout)
   - Optional initial `state/` files (if stateful)
4. Test `workspace/scripts/check_due.py` (if created) and run **Mode 2** self-audit before marking `status: "active"`.

## Mode 2 — Post-Creation & Retrospective Sanity-Check Audit
When asked to audit one mission (`~/missions/<id>/`) or all missions after rubric updates:
1. Inspect `mission.json`, `workspace/{charter.md, GEMINI.md, sources.md, scripts/, .agents/skills/}`, `state/`, and `output/README.md`.
2. Score every item in [checklist.md](./checklist.md) (`PASS` / `WARN` / `GAP`).
3. Flag specific missing due diligence (e.g., vague exclusions, stale `sources.md`, missing 0-LLM `check_due.py` on a fixed RSS/API feed, missing `state/` dedup for open-web search, overly tight `max_duration_seconds`, or risky `merge_policy`).
4. Present concrete, ready-to-apply upgrade patches and apply only what the user approves.
