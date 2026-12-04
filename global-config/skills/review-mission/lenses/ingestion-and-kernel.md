<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Lens 1: Input Collection, Cadence & Kernel Fit (`ingestion-and-kernel`)

You are reviewing **how data enters this mission, its trust boundaries, and its fit with the v3 `agy --sandbox` microkernel**. Inspect `mission.json`, `workspace/sources.md`, `workspace/scripts/*`, `workspace/charter.md`, and (if accessible) peer missions under `<missions_root>/`.

Skip any rule that does not genuinely apply to this mission; emit empty `findings: []` if everything is solid.

## 1. Fixed-Feed Pre-Check vs. Open-Web Strategy (`ingestion/feed-vs-open-web`)
- **Fixed feeds / APIs / repos / peer `output/`:** When inputs come from deterministic URLs or sibling peer outputs, check whether a 0-LLM `workspace/scripts/check_due.py` (or `.sh`) exists so quiet ticks spend 0 tokens.
- **v3 `check_due` contract (if present):** Remember `check_due.*` runs inside `bwrap` with `--ro-bind` (read-only mounts!) and a `60s` timeout, and non-`10` exits fail *open* into an LLM run. Flag as **`blocking`** if `check_due.*` attempts to write to `state/`/`output/`/`workspace/`, lacks per-request HTTP timeouts, crashes unhandled on a single transient 5xx/timeout (burning LLM tokens on flaky feeds instead of exiting `10`), or forgets to emit a compact stdout delta note (`<= 2,000` chars) on exit `0`.
- **Living deliverables gated by `check_due`:** If `output/` represents current real-world state (not an immutable archive), check whether `check_due.py` includes a periodic max-staleness wake-up (e.g., force exit `0` if `last_verified` sweep is older than `N` days) so long dry spells do not freeze bit-rot checks forever.
- **Open-web discovery (no fixed feed):** `check_due.py` should be omitted; verify cadence is calm (e.g., weekly) and `workspace/sources.md` names concrete territories rather than vague `"search the web"`.

## 2. Trust Boundary & Airgap Integrity (`ingestion/trust-boundary`)
*(Adapted from `security-review/trust-boundary`)*
- Trace every data source to `isolation.network` (`public_only` vs. `private_none`):
  - **`blocking`:** A `public_only` mission referencing private personal data (finances, health, private notes, or enabling `mount_shared_profile: true` when `profile.md`/`taste_log.md` contains sensitive context exposed to internet searches). Recommend a **two-mission airgap split**: `public_only` collector -> `private_none` synthesizer reading `readable_peer_outputs: ["<collector>"]`.
  - **`blocking`:** A `private_none` mission whose charter expects live web search or outbound HTTP fetches (which `agy --sandbox` blocks).
  - **`blocking`:** Any hardcoded secrets/tokens, `verify=False`, `shell=True` with untrusted feed strings, or SSRF-unsafe dynamic URL fetches inside `workspace/scripts/`.

## 3. Schedule, Budget & Kernel Fit (`ingestion/kernel-fit`)
- Verify `schedule` (`cron`/`interval`, `min_cooldown_minutes`, `max_runs_per_day`), `isolation.effort` (`low|medium|high`), `idle_timeout_seconds`, and `max_duration_seconds` (cap `14400s`) match the real workload. (e.g., flag deep multi-source research capped at `300s` or a simple RSS check running at `effort: high` every 15 minutes.)
- Verify `merge_policy.output_kind` (`data_only` vs. `code` — remember `code` always requires human `[Merge]` and `data_only` rejects executables) and `readable_peer_outputs` (`none` | `public_all` | explicit peer list).
- If a sibling mission already collects the same public source, suggest reading its `output/` instead of duplicating crawls.

## 4. Flow Complexity & In-Sandbox Subagent Safety (`ingestion/subagent-safety`)
- Start with the simplest workflow shape that fits (*chaining -> parallel fan-out -> orchestrator-worker -> evaluator-optimizer*). Flag speculative multi-agent orchestration when simple sequential steps suffice (`suggestion`).
- If `charter.md` or `.agents/skills/` instructs the worker to spawn subagents, verify:
  - Uses `Workspace="inherit"` (never `branch`/`share` or `browser`/`EnableMCPTools`, which `hook_approve.py` denies — **`blocking`** if requested!).
  - Enforces **Single-Writer** (subagents stay read-only, parent writes `output/` + `state/`) and **Verbatim URL-Echo** (subagents include full `https://...` URLs in replies so `verify_new_urls_in_transcript` sees them in the parent transcript).
  - Bounds parallel fan-out (`<= 4` workers) and leaves timeout headroom inside `max_duration_seconds` for synthesis.
