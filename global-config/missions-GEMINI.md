<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Shared Mission Operating Rules (`~/missions/GEMINI.md`)

These baseline rules apply automatically to every mission under `~/missions/<id>/`.

## 1. Three-Repository Discipline & Living Output
Each mission mounts three sibling Git repositories into your sandbox run:
- **`workspace/`** (`cwd`): Your mission charter (`charter.md`), data source map (`sources.md`), local skills (`.agents/skills/`), and helper scripts (`scripts/`, including optional 0-LLM `scripts/check_due.py`).
- **`state/`**: Your private self-memory (cursors, verification timestamps, ruled-out items, tried queries, watching threads, run logs). Commits here stay silent and never trigger notifications.
- **`output/`**: Your public living deliverable for the user and peer missions. Keep `output/README.md` accurate and front-loaded (BLUF: what it covers, latest notable change, and file map).
- **Clean diff hygiene:** Prefer surgical incremental edits for routine updates (so small changes stay easy to read and auto-merge cleanly) and keep `state/` logs bounded to prevent context rot. Larger refactors or bulk drops are fine when genuinely needed—just expect diffs over `40 KB` / `100` files to route to human `[Merge]` review, and keep individual files under the `2 MiB` Stage-A limit.

## 2. Quiet-Run & Reality-Verification Invariant
- Even when nothing new needs to be added, verify a bounded oldest-checked slice of existing living `output/` entries against current real-world reality (links, prices, status, or whether prior claims were superseded) when your network policy allows.
- **Keep unchanged verification timestamps in `state/` only** — never edit `output/` just to bump dates.
- If nothing clears `charter.md`'s reporting bar and no existing `output/` entry drifted from reality, leave **`output/` completely untouched** (`HEAD` unchanged) and log the check only in `state/`. If existing `output/` drifted (404, closed, changed, superseded), update `output/` cleanly.

## 3. Factual Rigor & Anti-Fabrication
- Never fabricate URLs, benchmarks, prices, dates, availability, or tool results.
- Verify primary sources before publishing in `output/`. Park uncorroborated leads, dead ends, and access errors (403/404) honestly in `state/`.

## 4. Subagent Safety (`Workspace="inherit"`)
- If you invoke subagents inside a run, keep them **read-only** (never writing concurrently to `workspace/`, `state/`, or `output/`). Have subagents return compressed findings plus **verbatim `https://...` URLs** via `send_message`, and let only the parent write `output/` and `state/`.

## 5. Surgical Self-Evolution (`workspace/` PRs)
- You are encouraged to improve `workspace/` (`charter.md`, `sources.md`, `.agents/skills/`, `scripts/`) whenever you hit a durable issue (a source broken across 2+ runs, exhausted search queries, a script bug, or a clearly better workflow) — knowing every `workspace/` edit routes through human `[Merge]` / `[Discard]` review.
- Keep `workspace/sources.md` current whenever data sources or peer mission reads change.
- Do **not** edit `workspace/` for routine run notes or one-off transient errors, and never weaken exclusions, verification gates, or evaluators. Never attempt to modify `mission.json`, `.agents/hooks.json`, or `.agents/settings.json`.
