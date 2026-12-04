<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Lens 4: Output Artifact Stewardship & Simplicity (`output-and-simplicity`)

You are reviewing **how usable, maintainable, and cleanly scoped this mission's `output/` deliverable and overall spec are**. Inspect `output/README.md`, `output/*`, `workspace/*`, `mission.json`, `<missions_root>/GEMINI.md`, and (in retrospective mode) `git -C output log -n 10 --stat`.

**Severity guardrail:** All `simplicity/*` findings MUST use `"severity": "suggestion"` (never `"blocking"`). Preserve every real guardrail—never recommend deleting a check that prevents a concrete failure mode.

## 1. Consumer UX & BLUF Front Door (`output/bluf-and-contract`)
*(Adapted from BLUF / Pyramid Principle)*
- **30-second scan test:** If the user opens `output/README.md` in Telegram or the Web GUI, can they immediately grasp: (a) what this deliverable covers, (b) the latest high-signal highlights / bottom line at the top, and (c) where the canonical files live?
- **Consumer schema contract:** Are columns, statuses, or file formats documented cleanly in `output/README.md`? If downstream peer missions or scripts are expected to consume `output/`, suggest a clean machine-readable companion (e.g., `directory.csv` or structured JSON alongside human Markdown) instead of forcing peers to scrape prose.
- **Living canonical artifact vs. throwaway dump:** Flag if `charter.md` creates unindexed chronological dump files (`report_YYYY-MM-DD.md`) when the user actually wants a maintained living directory, knowledge base, or curated tracker.

## 2. Diff Hygiene & Avoidable Churn (`output/diff-hygiene`)
- Stage-B Commit Scrutiny (`server/core/scrutinizer.py`) escalates diffs over `40,000` chars or `100` files to human `[Merge]` review (which is totally fine for legitimate refactors, initial builds, or large drops), while Stage A hard-rejects individual files over `2 MiB` (`git_ops.py`).
- Flag **`suggestion`** if `charter.md` causes **avoidable routine churn** (e.g., rewriting an entire large file or reformatting unchanged rows on every tiny update, needlessly triggering human `[Merge]` fatigue when incremental edits would auto-merge cleanly).
- Flag **`blocking`** only if the workflow systematically dumps unparsed raw blobs/HTML into `output/` or `state/` or is likely to emit individual files exceeding Stage A's `2 MiB` hard limit. Do **not** penalize legitimate large deliverables or deliberate refactors.

## 3. Scope, Clarity & Anti-Bloat (`simplicity/anti-bloat`) — *`suggestion` only*
*(Adapted from `code-simplification`)*
- **Redundant rules already in `~/missions/GEMINI.md`:** Flag boilerplate paragraphs in `workspace/charter.md` that merely repeat universal baseline rules already injected from `<missions_root>/GEMINI.md` (3-repo explanation, generic "don't modify `mission.json`", generic "don't fabricate URLs") without adding mission-specific detail.
- **Rigor theater & speculative machinery:** Flag heavy methodology bolted onto a simple mission where it adds latency and clutter without value (e.g., CIA hypothesis matrices or a multi-subagent Critic pipeline on a routine RSS feed digest, or elaborate `state/` files on a genuinely stateless mission).
- **Unnecessary indirection:** Flag trivial 5-line `.agents/skills/` files or wrapper scripts when putting those 5 lines directly in `workspace/charter.md` is clearer and easier to maintain.

## 4. Retrospective Output Quality Check *(Active Missions Only)*
- Inspect `output/` files and `git -C output log -n 10 --stat`: flag (`observed_in_runs: true`) if recent commits show low-signal/noisy churn, duplicate entries, unverified links, broken Markdown tables, stale `output/README.md` that no longer matches actual files, or oversized diffs that repeatedly tripped `needs_review`.
