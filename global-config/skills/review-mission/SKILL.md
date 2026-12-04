---
name: review-mission
description: >-
  Two-round, multi-perspective review of an Autonomous Missions v3 specification
  (~/missions/<id>/): runs 4 parallel specialist reviewer lenses (Ingestion & Kernel,
  Work Logic & Rigor, State & Bit-Rot, Output & Simplicity) followed by a Round-2
  Adversarial Spec Challenger (confidence >= 80). Works both pre-activation (drafts)
  and as a post-run retrospective audit over live output/ and state/ Git history.
---

<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Multi-Perspective Mission Spec Review (`review-mission`)

This skill reviews an Autonomous Missions v3 mission directory (`~/missions/<id>/`, or `$MISSIONS_DIR/<id>/`) using a two-round **Parallel Specialist Reviewers -> Adversarial Spec Challenger** pipeline. It is **read-only by default**: never modify mission files unless the user explicitly asks to apply fixes.

Let `<SKILL_DIR>` be the directory containing this `SKILL.md` (typically `~/.gemini/config/skills/review-mission`).

## Modes
- **`standard` (default):** All 4 parallel Round-1 specialist subagents -> deduplication -> Round-2 Adversarial Spec Challenger (`confidence >= 80`). Use for all new mission drafts and retrospective audits.
- **`quick` ("quick", "sanity check"):** Single read-only pass across all 4 lenses reporting only high-certainty `blocking` defects (`confidence >= 90`), skipping Round 2.

## Step 1: Identify Target & Review Context
1. Locate `<mission_dir>` (`~/missions/<id>` or `$MISSIONS_DIR/<id>`) and verify `mission.json`, `workspace/`, `state/`, and `output/` exist. Also note the shared rules file `<missions_root>/GEMINI.md` if present.
2. Determine review context:
   - **Pre-activation draft** (`status == "draft"` or `output/` and `state/` have only initial commit(s)).
   - **Active retrospective** (`output/` or `state/` has multiple commits from real runs): reviewers should additionally inspect `git -C <mission_dir>/output log -n 10 --stat` and `git -C <mission_dir>/state log -n 10 --stat` to spot observed live drift, noise, duplicates, or oversized diffs.

## Step 2: Write a Factual Intent Summary (Anti-Bias Rule)
Write a 2–4 line factual summary stating ONLY:
- Mission ID, title, status (`draft`/`active`), and `<mission_dir>` path.
- The user's stated goal in plain words (1–2 sentences).
- Whether live run history exists (`draft` vs `retrospective`).

**Anti-bias rule:** When reviewing a mission drafted earlier in the same session, do **NOT** include justifications for your design choices or claims that something is "already handled"—those bias the reviewers.

## Step 3: Round 1 — Parallel Multi-Perspective Review (`standard` mode)
*(For `quick` mode, skip to a single combined read-only pass applying all 4 lenses strictly for `blocking` defects with `confidence >= 90`, then jump to Step 6.)*

If `define_subagent` and `invoke_subagent` are available:
1. Define a strictly read-only subagent `mission_spec_reviewer` (`EnableWriteTools=False`, `EnableMCPTools=False`) instructed to:
   - Never edit files or run mutating commands (only read files and read-only `git log`/`git status` if available).
   - Read `<mission_dir>/mission.json`, `<missions_root>/GEMINI.md` (if present), the mission files relevant to its lens, and its assigned lens file under `<SKILL_DIR>/lenses/`.
   - Return ONLY a JSON object via its reply with:
     ```json
     {
       "lens": "<lens-name>",
       "findings": [
         {
           "severity": "blocking | suggestion",
           "rule_id": "<lens>/<rule>",
           "headline": "Short plain-English title (no file path)",
           "file_path": "mission.json | workspace/charter.md | ...",
           "section_or_lines": "e.g. ## Workflow (L18-L30)",
           "why": "1-2 direct sentences on what fails in an unattended 3 AM run.",
           "proposed_fix": "Minimal concrete change or short snippet.",
           "observed_in_runs": false
         }
       ]
     }
     ```
   - Emit empty `findings: []` if nothing concrete applies to its lens; never stretch rules to fit.
2. In a single turn, invoke **4 parallel `mission_spec_reviewer` subagents** with the factual intent summary, `<mission_dir>`, `<missions_root>/GEMINI.md`, and one lens each:
   - **Lens 1 (`ingestion-and-kernel`):** `<SKILL_DIR>/lenses/ingestion-and-kernel.md`
   - **Lens 2 (`work-logic-and-rigor`):** `<SKILL_DIR>/lenses/work-logic-and-rigor.md`
   - **Lens 3 (`state-and-bitrot`):** `<SKILL_DIR>/lenses/state-and-bitrot.md`
   - **Lens 4 (`output-and-simplicity`):** `<SKILL_DIR>/lenses/output-and-simplicity.md`
3. Wait for all 4 replies. Retry a failed/malformed reviewer once; if it fails twice, note the gap in the final summary and continue.

*(Sequential fallback: if subagent tools are unavailable, evaluate all 4 lens files sequentially in one pass and note "single-session review" in the summary.)*

## Step 4: Deduplicate Round-1 Candidates
Collect all findings from the 4 lenses and assign a 0-based `finding_index`. Merge duplicates pointing to the same file/section and the exact same underlying flaw (priority on tie: `ingestion-and-kernel` > `work-logic-and-rigor` > `state-and-bitrot` > `output-and-simplicity`). Never merge distinct flaws in the same section.
- If **zero** candidate findings remain, skip Step 5 and present `Decision: Ready` in Step 6.

## Step 5: Round 2 — Adversarial Spec Challenger (`standard` mode)
Define and invoke a **separate** read-only subagent `mission_spec_challenger` (`EnableWriteTools=False`, `EnableMCPTools=False`) instructed to read and follow `<SKILL_DIR>/lenses/challenger.md`.
Pass it:
- `<mission_dir>`, `<missions_root>/GEMINI.md`, factual intent summary, review context (`draft` vs `retrospective`), and the numbered deduplicated Round-1 candidates.
- Wait for its JSON `evaluations` array covering every `finding_index`.
- Keep ONLY findings with `verdict == "accept"` AND `confidence >= 80`, applying `adjusted_severity` (note: `simplicity/*` findings must remain `"suggestion"`). Record `challenger_kept` and `challenger_total`.

## Step 6: Present the Final Report
Derive `Decision` strictly from surviving findings:
- **`Needs Changes`**: At least 1 surviving `blocking` finding.
- **`Ready with Suggestions`**: Zero `blocking`, at least 1 `suggestion`.
- **`Ready`**: Zero surviving findings.

Render a crisp, numbered Markdown report (read-only by default):
1. **Header:** Mission ID, mode (`standard`/`quick`), context (`draft`/`retrospective`), `Decision`, and `Challenger kept X / Y Round-1 candidates` (when Round 2 ran).
2. **Coverage summary (1–2 sentences):** What was checked and what already looks solid.
3. **Blocking (Must Fix)** followed by **Suggestions (Worth Adding)**, continuously numbered (`1.`, `2.`, ...):
   - `N. **[Blocking|Suggestion]**` *(append `[Observed in Runs]` if `observed_in_runs` is true)* `**Headline**` — `` `file_path` `` *(section/lines, rule_id, confidence)*
   - 1–2 concise sentences explaining the concrete unattended failure scenario.
   - Minimal proposed fix / snippet.
4. Close with one line asking which numbered items (if any) the user wants applied.
