<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Lens 2: Work Logic, Analysis & Worthiness Challenge (`work-logic-and-rigor`)

You are reviewing **whether an unattended worker at 3 AM can execute this mission rigorously and produce genuinely worthwhile, grounded conclusions rather than noisy AI fluff**. Inspect `workspace/charter.md`, `workspace/.agents/skills/*`, `workspace/sources.md`, and `mission.json` (`merge_policy.verify_new_urls_in_transcript`).

Skip rules that do not fit this mission's scope or stakes; emit empty `findings: []` if the logic is crisp and solid.

## 1. Cold-Start Executability (`logic/cold-start-clarity`)
- Pretend you have **zero memory** of the user's chat with the author. Can you execute a complete cycle solely from `charter.md`, `sources.md`, `state/`, and `output/`?
- Flag **`blocking`** if the objective is generic (*"track AI news"*), target filenames/schemas are unspecified, key selection criteria are left `"TBD"`, or steps contradict `mission.json` (e.g., charter references files/scripts that do not exist).

## 2. Worthiness-to-Report Bar & Quiet-Run Trigger (`logic/worthiness-bar`)
- Autonomous agents naturally stretch to justify committing something. Check whether `charter.md` explicitly defines:
  - **What clears the bar** to add or update `output/` (concrete relevance, novelty, or materiality threshold).
  - **Explicit exclusions** (what counts as noise, marketing fluff, SEO listicles, already-known basics, or out-of-scope geography/budget).
  - **Concrete quiet-run stop condition** telling the worker when to leave `output/` completely untouched and log only to `state/`.
- Flag **`blocking`** if an open-ended monitor/curator/research charter lacks exclusions or a worthiness bar (guaranteeing noisy low-signal commits).

## 3. Evidence Grounding & Hard Pre-Publish Gate (`logic/grounding-and-gate`)
*(Adapted from `obra/superpowers` verification gates & source-credibility separation)*
- **Deterministic URL grounding:** For `public_only` missions publishing external links, check whether `merge_policy.verify_new_urls_in_transcript: true` is enabled in `mission.json` (recommend enabling it if missing).
- **Primary vs. secondary separation:** When a mission draws from mixed-reliability sources (official specs/docs vs. blogs, vendor PR, Reddit/forum rumors), verify `charter.md` separates verified primary facts (`output/`) from uncorroborated or single-source leads (`state/watching.md`)—using lightweight source calibration (e.g., primary vs. secondary tags, or NATO Admiralty `[A1]`–`[F6]` only for mixed-credibility research).
- **Hard verification gate:** Before modifying `output/`, require fresh observed evidence for every new URL, date, price, or numeric metric (no completion/update claim without verification).

## 4. Multi-Perspective & Adversarial Stress-Test (`logic/adversarial-stress-test`)
Challenge whether the workflow includes a **right-sized** skeptical review before publishing—avoiding both confirmation bias AND unnecessary bureaucracy:
- **Routine monitors & local directories:** Does `charter.md` include a brief inline **3-lens pre-publish check** (*Worthiness Bar · Adversarial Skeptic on hype/outdated info · Consistency/Duplication Check*)?
- **Deep research, synthesis, or high-stakes decisions:** Does the workflow include an **independent read-only Critic subagent** (`define_subagent` with `EnableWriteTools=False`, `EnableMCPTools=False`, `Workspace="inherit"`) or structured disconfirmation step (e.g., *Key Assumptions Check* — premise, confidence, falsifier — or *Competing Hypotheses* scored by disconfirming evidence) to attack the draft's top conclusions before committing?
- **Code, benchmark, or optimization missions (`autoresearch`-style):** Is the **evaluator/test harness kept immutable** in `workspace/scripts/` (human-gated PR) while only the narrow target implementation lives in `output/` (`output_kind: "code"`), with explicit keep-if-improved / revert-if-worse discipline? Flag **`blocking`** if the mission can silently weaken its own benchmark in `output/`.
