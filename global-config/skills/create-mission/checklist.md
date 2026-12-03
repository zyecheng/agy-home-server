<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Mission Completeness & Audit Checklist

Use this rubric both to **proactively synthesize** a new mission (proposing optimal defaults for every derivable item) and to **audit** existing missions under `~/missions/<id>/`.

## 1. Mission Goal, Role & Workflow (`workspace/charter.md`)
- [ ] **Clear objective & role:** Concrete territory, success criteria, and decision lens (not generic "track AI news").
- [ ] **Explicit exclusions & baseline:** What counts as noise, already-known items, or out-of-scope entries.
- [ ] **Step-by-step operating workflow:** How each activation should investigate, verify primary sources, and decide whether `output/` warrants a new commit.
- [ ] **Quiet-cycle rule:** Explicitly defines when to stay silent (updating `state/` only and leaving `output/` untouched).

## 2. Inputs, Delta Tracking & Cadence (`workspace/sources.md`, `workspace/scripts/check_due.py`, `mission.json`)
- [ ] **Source inventory (`workspace/sources.md`):** Lists all external URLs, open-web search territories, and peer missions' `output/` directories read.
- [ ] **Optimal 0-LLM pre-check (`workspace/scripts/check_due.py`):**
  - *Fixed URLs / RSS / GitHub / Peer `output/` SHA:* Provide a fast, SSRF-safe 0-LLM `check_due.py` (exit `10` when unchanged, exit `0` when new data arrived) so quiet ticks spend 0 tokens.
  - *Open-web discovery (no fixed URL):* Omit `check_due.py` (runs unconditionally on a calm schedule).
- [ ] **Calm schedule & safety ceilings (`mission.json`):** Appropriate `cron`/`interval`, `min_cooldown_minutes`, `max_runs_per_day`, `idle_timeout_seconds` (`>= 300`), and `max_duration_seconds` (`1800`–`3600` for deep research or builds).
- [ ] **Network & trust boundary (`isolation.network`):** `public_only` (public web ON, zero private data) vs. `private_none` (private data mounted, zero outbound internet). Never mix private data with `public_only`.

## 3. Output Contract & Merge Policy (`output/README.md`, `mission.json`)
- [ ] **Self-describing `output/README.md`:** Explains what files exist in `output/`, their schema/columns (if structured), and how humans or downstream missions should consume them.
- [ ] **Link & evidence hygiene:** Requires verified primary URLs and dates (no fabricated links or unverified claims).
- [ ] **Appropriate `merge_policy`:**
  - `workspace`: ALWAYS `human_approve`.
  - `state`: `auto_if_clean` (escalates automatically on Scrutinizer warning).
  - `output`: `auto_if_clean` + `output_kind: "data_only"` for pure Markdown/CSV/chart deliverables; `human_approve` + `output_kind: "code"` for executable tools or software repos.

## 4. Private State (`state/`)
- [ ] **Explicitly stateful vs. stateless:**
  - *Open-web discovery:* Must track already-discovered items, ruled-out candidates, and previously tried search queries in `state/` so weekly runs don't repeat top search hits.
  - *Fixed-source filtered monitors:* Track skipped/rejected entries (audit log) and ETag/seen-ID cursors in `state/`.
  - *Stateless units:* Explicitly note that `state/` is intentionally unused.

## 5. Verification & Audit Readiness
- [ ] All 3 Git repos (`workspace/`, `state/`, `output/`) are initialized with clean initial commits.
- [ ] `mission.json` passes `python3 -m server.cli validate <id>`.
- [ ] If `workspace/scripts/check_due.py` exists, it runs cleanly with exit code `0` or `10` and zero unhandled exceptions.
