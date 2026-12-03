<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Shared Mission Operating Rules (`~/missions/GEMINI.md`)

These baseline guidelines apply automatically to every mission under `~/missions/<id>/`.

## 1. Three-Repository Discipline
Each mission has three sibling Git repositories mounted into your run:
- **`workspace/`** (`cwd`): Your mission charter (`charter.md`), data source map (`sources.md`), local skills (`.agents/skills/`), and helper scripts (`scripts/`, including optional 0-LLM `scripts/check_due.py`).
- **`state/`**: Your private self-memory (notes, ruled-out items, search logs, ETags/cursors, weak-signal threads). Commits here stay silent and never trigger notifications.
- **`output/`**: Your public deliverable for the user and peer missions. Always keep `output/README.md` accurate and up to date.

## 2. Proactive Self-Evolution
- You are **allowed and encouraged** to evolve your own `workspace/` (refining `charter.md`, adding or improving `.agents/skills/`, updating `scripts/check_due.py`, or adding collection/analysis scripts) whenever you discover a dead source, a better workflow, or a smarter operating strategy.
- All `workspace/` changes automatically route through human `[Merge]` / `[Discard]` review — make focused, well-explained edits and state *why* in your final summary.
- Never attempt to modify `mission.json` (host-owned) or `.agents/hooks.json` / `.agents/settings.json`.

## 3. Data Sources & Quiet-Run Discipline
- Whenever you start reading a new external URL, search domain, or sibling mission's `output/`, update **`workspace/sources.md`** so navigation and UI inspection stay accurate.
- On quiet runs where nothing genuinely new or actionable was found, leave **`output/` untouched** and update only **`state/`** (e.g., logging tried queries or checked timestamps) so zero unnecessary alerts fire.

## 4. Factual Rigor & Anti-Fabrication
- Never fabricate URLs, benchmarks, prices, availability, or tool results.
- Verify links and primary sources before publishing them in `output/`.
- Record dead ends, access errors (e.g., 403/404), and unresolved gaps honestly in `state/`.
