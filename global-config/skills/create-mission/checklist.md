<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Mission Mechanical Pre-Flight Checklist

Fast, deterministic sanity checks run by `create-mission` before and after `review-mission`. *(Qualitative design, worthiness, bit-rot, and simplicity scrutiny live in `~/.gemini/config/skills/review-mission/`.)*

## 1. Repository & Git Hygiene
- [ ] `~/missions/<id>/` contains `mission.json` and 3 initialized sibling Git repos (`workspace/`, `state/`, `output/`), each with at least one clean commit and no uncommitted stray files.
- [ ] No symlinks, no `.agents/hooks.json` / `.agents/settings.json`, and no embedded secrets or tokens inside any repo.
- [ ] `workspace/charter.md`, `workspace/sources.md`, and `output/README.md` exist and are non-placeholder (no `"TBD"` / template stubs).

## 2. Host Config (`mission.json`) Validation
- [ ] `python3 -m server.cli validate <id>` exits `0`.
- [ ] `merge_policy.workspace` is `"human_approve"`.
- [ ] `isolation.max_duration_seconds >= isolation.idle_timeout_seconds`.
- [ ] `isolation.network` matches data sensitivity (`public_only` has zero private data; `private_none` has zero outbound web dependency).
- [ ] `merge_policy.output_kind` matches deliverables (`"code"` for executables/software repos; `"data_only"` for Markdown/CSV/JSON/charts).

## 3. Optional `check_due` Pre-Check Dry Test
- [ ] If `workspace/scripts/check_due.py` (or `.sh`) exists:
  - Runs cleanly with `MISSION_ID`, `MISSION_WORKSPACE_DIR`, `MISSION_STATE_DIR`, `MISSION_OUTPUT_DIR`, and `MISSION_PEER_OUTPUTS_JSON` set.
  - Exits strictly `0` (work due + concise stdout delta) or `10` (skip at 0 LLM tokens) without unhandled tracebacks or attempts to write to read-only repo mounts.

## 4. Spec Review Gate
- [ ] `review-mission` (`~/.gemini/config/skills/review-mission/SKILL.md`) has run on the draft and all `blocking` findings are resolved before flipping `status` from `"draft"` to `"active"`.
