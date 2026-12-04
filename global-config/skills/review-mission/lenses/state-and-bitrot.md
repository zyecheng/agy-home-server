<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Lens 3: State, Memory & Bit-Rot Maintenance (`state-and-bitrot`)

You are reviewing **how this mission stays truthful to current real-world reality and avoids context rot, repetition, and unbounded state growth across 10–100 cycles**. Inspect `workspace/charter.md`, `state/*`, `output/*`, `mission.json`, and (in retrospective mode on active missions) `git -C state log -n 10 --stat` and `git -C output log -n 10 --stat`.

Skip rules that genuinely do not apply (e.g., truly stateless transforms or strictly immutable point-in-time historical archives); emit empty `findings: []` if maintenance hygiene is solid.

## 1. Existing-Output Reality Verification on Quiet Cycles (`state/reality-verification`)
- A living deliverable degrades silently if a mission only hunts for *new* items and never checks whether existing `output/` still matches current reality.
- For any mission maintaining living facts, directories, links, prices, recommendations, tool matrices, or knowledge bases, check whether `charter.md` explicitly requires **verifying a bounded slice of existing `output/` entries (oldest-checked first, e.g. 2–3 items per run) against current real-world reality — even when nothing new needs to be added** (when `network == "public_only"`, or against upstream peer outputs/local files for `private_none`).
- Verify `charter.md` defines concrete drift handling when reality changed: update changed values (price/schedule/status), or explicitly mark decayed entries (`Stale`, `Closed`, `Deprecated`, or `Superseded YYYY-MM-DD`) rather than leaving zombie facts or silently appending conflicting claims.

## 2. Freshness Timestamps in `state/` vs. Real Drift in `output/` (`state/timestamp-vs-drift-split`)
- Check for the **noisy timestamp-churn trap**: if `charter.md` tells the worker to bump `"Last Checked: YYYY-MM-DD"` inside `output/` on every cycle even when nothing changed, every quiet run creates a noisy `output/` commit and fires a false alert! Flag as **`blocking`**.
- The clean contract: store per-item verification timestamps (`item_id -> last_verified`) inside **`state/`** (e.g. `state/verification_log.tsv` or `state/notes.md`) so confirming *"still accurate"* leaves `output/` untouched, while **actual real-world drift** triggers a clean `output/` commit.

## 3. Source & Script Bit-Rot Escalation (`state/source-bitrot-escalation`)
- Feeds move, sites add 403/bot walls, and search queries dry up. Check whether `charter.md` tells the worker to log consecutive source failures or zero-yield streaks in `state/` and propose a **surgical `workspace/` PR** (`sources.md` / `scripts/check_due.py` / `charter.md`) after persistent failure (`>= 2–3` runs)—rather than failing silently forever OR spamming `workspace/` PRs on a single transient error.

## 4. Bounded Memory, Dedup & Anti-Repetition (`state/bounded-memory-and-dedup`)
*(Adapted from PRISMA screening hygiene & Karpathy `LLM Wiki` maintenance)*
- **Rolling bounds:** Unbounded append-only `state/notes.md` or run logs bloat worker context windows and degrade reasoning over time. Check that run logs / screening funnels stay bounded (e.g., retain last ~15–20 runs or compact older history).
- **Open-web discovery / curation dedup:** Verify `state/` tracks:
  - `tried_queries` (query string, `last_run`, yield) so weekly runs rotate search angles instead of repeating the same top hits.
  - `ruled-out` (item, concise reason code such as `out_of_scope` | `stale` | `unverified` | `over_budget`, and a **`recheck_after` TTL** like `+90d` so items aren't re-screened every week nor banned forever).
- **Weak-signal decay (`state/watching.md`, if used):** Uncorroborated leads need explicit promotion criteria and a decay/prune rule (e.g., drop after ~3 checks / 60 days without corroboration) so `watching.md` stays compact.
- **Experiment / benchmark ledger (code/optimization missions):** Verify `state/experiments.tsv` logs *failed* as well as winning trials so future runs do not repeat dead hypotheses.

## 5. Retrospective Live Drift Check *(Active Missions Only)*
- Inspect `state/` file sizes and recent Git history: flag (`observed_in_runs: true`) if `state/` is growing unboundedly, verification timestamps are stale or missing, queries are repeating verbatim across runs, or unresolved errors are piling up.
