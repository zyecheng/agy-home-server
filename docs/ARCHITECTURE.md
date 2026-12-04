<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Autonomous Missions (v3) — Architecture

> **Status:** Active v3 Architecture (Milestone 1 Implemented & Live-Verified on Ubuntu 24.04; Milestones 2–3 Planned)  
> **Repository:** `agy-home-server` (`v3` branch; `main` preserved at v2.2 baseline `28e3a9a`)  
> **Last Updated:** 2026-12-02

---

## 1. Core Paradigm: OS Isolation + 3-Repo Commit Scrutiny + Pluggable UIs

Fine-grained per-tool hook allowlists work for simple RSS digests, but break down as soon as a **Mission** needs real-world flexibility: JS-heavy websites, Python scripts, charts/multimedia, or building/maintaining software.

This architecture moves the security boundary **from per-tool micromanagement → to Disposable OS Isolation (`agy --sandbox`) + a Two-Stage Commit Scrutinizer**, and cleanly separates a tiny, persona-free **Mission Microkernel** from human UI surfaces:

1. **At rest:** Each Mission is a self-contained folder (`~/missions/<id>/`) with an immutable host config (`mission.json`) and **three sibling Git repositories** (`workspace/`, `state/`, `output/`). All scheduler, run history, and pending-merge metadata lives in SQLite (`data/bridge.db`) — **no `runtime/`, no `ledger/`, no `triggers/`, no second `agy-watcher.service`**.
2. **During an activation:** Missions activate **unconditionally on schedule** (no fragile host-side dependency list that drifts out of sync). Each mission owns its own optional 0-LLM pre-check script (`workspace/scripts/check_due.*`) to short-circuit quiet ticks at 0 tokens. When work is due, the host shallow-clones the three repos into `PrivateTmp` (`/tmp/run-<id>/`) and runs **one vanilla `agy --sandbox` session with full tools** inside Linux kernel namespaces (0 mid-run approval clicks!).
3. **After exit:** The sandbox exits and `/tmp/run-<id>/` passes through a trusted host **2-Stage Commit Scrutinizer** (never trusting `.git/` metadata from the run) before committing to canonical repos — either auto-merging clean data/state diffs or creating a **`[Merge]` / `[Discard]`** review in both Telegram and the Web GUI. If anything fails or times out, an **On-Failure Overseer `agy` session** automatically investigates the logs/transcript and alerts you with root cause and recommended fixes (never silently dropping work).

### Microkernel vs. User-Space Split

| Dimension | Microkernel Contract (Universal, Domain-Agnostic) | User-Space / Mission-Owned (Task-Specific) |
| :--- | :--- | :--- |
| **`workspace/` (.git)** | Mission capabilities & rules (`GEMINI.md`, `charter.md`, `sources.md`, optional `run_prompt.md`, `.agents/skills/`, `scripts/`). **Always human-gated `[Merge]` / `[Discard]`.** | Domain charter, semi-formal `sources.md`, optional custom `run_prompt.md` activation task, optional 0-LLM `scripts/check_due.*`, reusable skills, custom scripts. |
| **`state/` (.git)** | Optional private self-memory repo. Commits stay silent. **Scanned auto-merge** (escalate if flagged). | Empty (stateless), `notes.md`, `ruled-out.md`, `watching.md`, ETag/SHA cursors, benchmark baselines. |
| **`output/` (.git)** | Public deliverable repo with `README.md`. New release = **`HEAD` SHA advances** + commit summary. **Mission-configured merge policy.** | Any format: Markdown tables, blog digests, piano-school directory, PNG charts, multimedia, or executable software. |
| **Activation & Input Sourcing** | Unconditional schedule (`cron`/`interval`/manual) + optional mission-owned 0-LLM `scripts/check_due.*` + read-only visibility into allowed peer missions' `output/` repos. **No central DAG or host-managed dependency graph.** | Each mission independently defines where to source its inputs (web search, RSS/APIs, local scripts, or peer `output/` files), owns its own delta tracking, and documents its sources in `workspace/sources.md`. |
| **UI & Persona Boundary** | Core Daemon exposes a **localhost HTTP/JSON + Event API** (`/missions`, `/runs`, `/merges`, `/files`, `/events`). All native CLI/sandbox/SSH interactions use **vanilla `agy`**. | **Human-to-human UI adapters** (Telegram, future Voice / Video "battle room" calls) apply the **Alpha persona** strictly at the UI boundary; **Web GUI** (via Tailscale HTTPS) handles pull browsing, visual Git diffs, and PR merges. |

---

## 2. Minimalist Filesystem Layout: `~/missions/` (Zero `runtime/`)

All mission data lives flat under `~/missions/` — persona-free and immediately browsable. All control-plane metadata lives in `agy-server/data/bridge.db` (SQLite WAL, `0600`, daily online backup via `agy-health.service`, and **invisible inside `agy --sandbox`**):

```text
/home/agy/
├── .gemini/
│   ├── antigravity-cli/                    # Host-only auth & transcripts (INVISIBLE inside agy --sandbox!)
│   └── config/                             # Global agy customizations (ReadOnlyPaths in systemd)
│       ├── hooks.json                      # Single immutable hook config (hook_approve.py)
│       ├── agents/                         # Optional UI-adapter personas (e.g. alpha/agent.md for Telegram/Voice only)
│       └── skills/                         # Shared global skills (create-mission, manage-missions, deep-research, commit-audit)
├── missions/                               # Canonical Mission Root (persona-free, vanilla `agy`)
│   ├── GEMINI.md                           # Always-on shared Mission General Operating Rules (inherited by all missions!)
│   ├── profile.md                          # Optional shared reader baseline (opt-in via mount_shared_profile)
│   ├── taste_log.md                        # Optional append-only [HIT]/[MISS] calibration log (opt-in)
│   └── <mission_id>/                       # 100% of one Mission in ONE folder
│       ├── mission.json                    # Host-owned schedule, isolation, timeouts & merge policy (ALWAYS :ro!)
│       ├── workspace/ (.git)               # GEMINI.md, charter.md, sources.md, .agents/skills/, scripts/
│       ├── state/     (.git)               # Private self-memory & mission-owned cursors/ETags (optional)
│       └── output/    (.git)               # Public deliverable (README.md + arbitrary task files)
├── alpha/                                  # Chief-of-Staff UI Workspace (outside ~/missions/; Telegram & future Voice/Video)
│   ├── GEMINI.md                           # Alpha bilingual persona & Chief-of-Staff navigation rules
│   ├── .agents/skills/manage-missions/     # Telegram-focused mission status, triage, tuning & summary skill
│   └── inbox/                              # Staged inbound Telegram media/attachments (TTL-pruned)
└── agy-server/                             # Core daemon, UI adapters, .env, data/bridge.db
```

*(Why 3 sibling Git repos? Clean separate commit logs, zero nested-git/submodule quirks, and an unambiguous 1-to-1 merge rule per repo. Keeping `mission.json` outside all writable repos guarantees a mission can never modify its own network boundary, timeouts, or merge policy.)*

### Illustrative `mission.json`

```json
{
  "schema_version": 3,
  "id": "mv-piano-lessons",
  "title": "Mountain View Piano Lessons (10mi)",
  "status": "active",
  "schedule": {
    "trigger": "cron",
    "cron": "0 20 * * 0",
    "min_cooldown_minutes": 720,
    "max_runs_per_day": 2
  },
  "isolation": {
    "backend": "agy_sandbox",
    "network": "public_only",
    "readable_peer_outputs": "public_all",
    "idle_timeout_seconds": 300,
    "max_duration_seconds": 1800
  },
  "merge_policy": {
    "workspace": "human_approve",
    "state": "auto_if_clean",
    "output": "auto_if_clean",
    "output_kind": "data_only"
  }
}
```

---

## 3. Activation Lifecycle, Mission-Owned Checks & On-Failure Overseer

```mermaid
flowchart TB
    TRIG["Unconditional Schedule Trigger (cron · interval · manual /run)"]
    CLONE["1. Ephemeral Clone (Host, ~15ms)\nShallow-clone workspace/, state/, output/ -> /tmp/run-<id>/\n(mission.json, profile.md, & allowed peer missions' output/ mounted :ro)"]
    PRE{"2. Optional Mission-Owned\n0-LLM Pre-Check\n(workspace/scripts/check_due.*)"}
    SKIP["Quiet Exit (0 LLM Tokens)\nDiscard /tmp/run-<id>/"]
    RUN["3. Disposable Isolated Run (Vanilla `agy --sandbox`, Full Tools!)\nSingle `agy -p --output-format stream-json` inside Linux namespace\nProgress-based idle_timeout (e.g. 300s) + generous max_duration (e.g. 1800-3600s)"]
    FAIL{"Exit OK?"}
    OVERSEER["On-Failure Overseer (`agy` Diagnostician)\nReads preserved transcript, stderr, partial diff & mission.json\nIdentifies root cause & recommends fix (e.g. adjust max_duration) -> Alerts User"]
    SCRUT_A["4a. Stage-A Deterministic Host Gate (0 LLM)\nExtract clean working-tree diffs ONLY (ignore run .git/ metadata!)\nBlock symlinks, hooks.json, path escapes, tg://, oversized blobs"]
    SCRUT_B["4b. Stage-B 0-Tool Adversarial Commit Scanner\nReviews raw diff for prompt-injection persistence,\nmalicious scripts/exfil, silent data corruption"]
    DEC{"Merge Policy\n& Verdict"}
    AUTO["Host Commits to Canonical Repo(s)\n(state/ silent; output/ advances HEAD & emits event)"]
    HUMAN["Pending Merge in bridge.db\n(Review & [Merge]/[Discard] in Web GUI OR Telegram)"]
    DROP["Discard /tmp/run-<id>/ & Alert via Overseer"]

    TRIG --> CLONE --> PRE
    PRE -->|"script exits SKIP (10)"| SKIP
    PRE -->|"absent OR exits RUN (0)"| RUN
    RUN --> FAIL
    FAIL -->|"timeout / crash / error"| OVERSEER
    FAIL -->|"success"| SCRUT_A --> SCRUT_B --> DEC
    DEC -->|"clean + auto_if_clean"| AUTO
    DEC -->|"workspace/ changed OR needs_review OR human_approve"| HUMAN
    DEC -->|"reject"| DROP
    HUMAN -->|"Merge (Web or Telegram)"| AUTO
    HUMAN -->|"Discard (Web or Telegram)"| DROP
```

### Mission-Owned Input Sourcing (No Central DAG)
- **Zero host dependency graph:** There is no central DAG, subscriber table, or host-managed `subscribes[]` list. Each mission independently defines where to source its inputs—open web, RSS/HTTP feeds, custom scripts, or another mission's public `output/` directory—and can evolve its inputs freely without drifting out of sync with host configs.
- **0-LLM pre-check when desired:** Fixed-source missions (like an RSS blog monitor or a mission tracking a peer's `output/` file/SHA) can keep a tiny `workspace/scripts/check_due.py` (or `.sh`) inside `workspace/` (human-reviewed via `[Merge]` like any other script). Host runs it first: exit `10` = nothing new (0 LLM tokens, daily run cap untouched), exit `0` = launch `agy --sandbox` with the script's delta note. Open-web missions (like Piano Lessons) simply omit `check_due.*` and run on each scheduled slot.
- **Self-documented inputs (`workspace/sources.md`):** Shared mission rules encourage maintaining a concise semi-formal `workspace/sources.md` listing external URLs, search topics, and any peer missions read—giving the Concierge and Web GUI an accurate, living overview of each mission's inputs without rigid schemas.
- **Peer mission reads (`readable_peer_outputs`):** For public missions (`public_all`), host exposes sibling public missions' `output/` directories strictly read-only (never their `state/`, `workspace/`, `mission.json`, or `output/.git/`). Any mission with `network: "private_none"` is masked at the OS mount-namespace level so private data can never flow into a `public_only` mission.

### Timeout Handling & On-Failure Overseer Pattern
- **Two-tier timeouts (via `stream-json`):**
  - `idle_timeout_seconds` (default `300s`): catches genuinely wedged/stalled processes, resetting on every tool or reasoning progress event.
  - `max_duration_seconds` (default `1800s`, tunable per mission up to `3600s+` for deep research or software builds): hard safety ceiling.
- **Never silently dropped + On-Failure Overseer:**
  - On the happy path (95% of runs), a lightweight deterministic Python supervisor manages the sandboxed run at **0 extra LLM tokens** and **0 extra host privileges**.
  - Whenever a run hits `idle_timeout`, `max_duration`, crashes, or fails scrutiny, host **preserves** the partial diff, `stderr`, and `transcript_full.jsonl` and automatically invokes an **Overseer `agy` session** (read-only over the failed run artifacts + `mission.json`) to diagnose the root cause, summarize what partial progress was made, and recommend concrete actions (e.g., *"Timed out at 1800s during test compilation — bump `max_duration_seconds` to 3600?"* or *"Target site returned 403 — switch query"*) — delivered directly to Telegram and the Web GUI.

---

## 4. Verified Isolation Model (`agy --sandbox` on Ubuntu 24.04)

Empirically verified live on `agy-staging` (Ubuntu 24.04, kernel `6.8.0`, `agy 1.5.20`) under `systemd-run` with `NoNewPrivileges=yes`, `RestrictSUIDSGID=yes`, `CapabilityBoundingSet=`, `PrivateTmp=yes`, and `ProtectSystem=strict`:

1. **Ubuntu 24.04 AppArmor `userns` profile (`/etc/apparmor.d/agy`):** 6-line profile granting `userns` strictly to `/home/agy/.local/bin/agy` while keeping `kernel.apparmor_restrict_unprivileged_userns = 1` enforced OS-wide.
2. **All 4 Security Holes Closed Natively (0 Docker images, 0 extra Gemini API billing):**
   - **Hole 1 — OAuth Token Isolation:** `agy` runs on the host (using your existing Google subscription), while sandboxed shell commands cannot see `~/.gemini/antigravity-cli/antigravity-oauth-token`, `.env`, or `~/.ssh` (`No such file or directory`).
   - **Hole 2 — LAN & Host IPC Blocked:** Even with `read_url(*)` enabling full public internet (`https://example.com` works), `agy`'s built-in sandbox proxy automatically returns `HTTP 400 BLOCKED` for both `127.0.0.1:8765` (host IPC) and `10.0.2.2` (RFC1918 LAN).
   - **Hole 3 — Public vs. Private Network Switch:** `public_only` sets `permissions.allow: ["read_url(*)", ...]` (public internet ON, zero private data mounted); `private_none` omits `read_url` (network 100% blocked, private data safe).
   - **Hole 4 — Built-In File Tools, Zero-TOCTOU Mount Masking, Sandboxed `check_due`, & Subagent Inheritance:**
     - `allowNonWorkspaceAccess: false` + directory-path `permissions.allow` (`write_file(<dir>)`, no `/*` globs),
     - Separate pre-created `runs_tmp/public/` and `runs_tmp/private/` buckets + read-only snapshots of allowed peer `output/` files into `run_dir/peers/<id>/` (and opt-in `mount_shared_profile` into `run_dir/shared/`), allowing `permissions.deny` to **unconditionally mask the entire `~/missions/` directory**, `runs_tmp/private/` (for `public_only`), `data/`, `.env`, `~/.ssh`, and concurrent sibling runs with **zero TOCTOU**,
     - Mission-owned `workspace/scripts/check_due.*` runs inside `bubblewrap` (`bwrap` + `/etc/apparmor.d/bwrap`) hiding `/home` and blocking network (`--unshare-net`) for `private_none`,
     - Global `~/.gemini/config/hooks.json` (`hook_approve.py`) confines built-in file tools strictly to `run_dir`, allows safe in-sandbox subagents (`invoke_subagent` with `Workspace="inherit"`, blocking `browser`/`MCP`/`run_workflow`) which empirically inherit `PreToolUse` + `--sandbox` mount & network isolation,
     - Host-side working-tree diff extraction (depth-1 clones, mode-diff tracking, never invoking `git` on `/tmp/run-...`) + 2-Stage Commit Scrutinizer (fail-closed to `needs_review` on truncation > 40 KB / 100 files, optional `verify_new_urls_in_transcript` citation guard, `base_head_sha` optimistic merge locking).
     - Control Plane IPC (`127.0.0.1:8765`) requires `X-Bridge-Token` exclusively; Milestone 3 Web GUI will expose Tailscale auth on a dedicated listener and serve raw `.html`/`.htm`/`.svg` repo files with `Content-Disposition: attachment` or strict sandboxed CSP isolation to prevent stored XSS.
3. **Optional Future Backend B (Rootless Podman on HP Elite 600 G9):** Only needed if a mission later requires custom OS packages/containers (e.g., headless Chromium/Playwright, custom compilers), authenticated via `modelProvider: "gemini"` + `customModelsConfig` pointing to a host-side API key proxy.

---

## 5. Two-Stage Commit Scrutinizer & Merge Policy

| Repo | Merge Policy | Rationale |
| :--- | :--- | :--- |
| **`workspace/`** | **Always** Stage A + Stage B + **Human `[Merge]` / `[Discard]`** | Self-modifying `GEMINI.md`, `charter.md`, `scripts/check_due.*`, `.agents/skills/`, or `scripts/` persists across every future run & Liaison chat. |
| **`state/`** | Stage A + Stage B → **Auto-merge if `"clean"`**, else human review | Private memory; never executes code and never wakes subscribers, while still scanned for prompt-injection persistence. |
| **`output/`** | Stage A + Stage B → **Auto-merge** (`data_only`) or **Human `[Merge]`** (`code` / flagged) | Zero-friction for data/research missions; PR-style review for executable tools or anomalies. |

- **Stage A — Deterministic Host Gate (0 LLM):** Extracts clean file diffs only (ignoring `.git/`), hard-blocking symlinks, path traversal, `.agents/hooks.json` / `.agents/settings.json`, oversized files, forbidden URL schemes (`tg://`, `javascript:`, `data:`), and unexpected binaries in `data_only` repos.
- **Stage B — 0-Tool Adversarial Commit Scanner (`AGY_WATCHER_BRIEFING=1`):** Runs a dedicated Commit Security Audit rubric over `<untrusted_diff_...>` checking for persistent prompt-injection smuggling, malicious code/exfiltration in scripts/skills, and silent data corruption/scope drift → `{verdict: "clean" | "needs_review" | "reject", risk_level, findings[], summary}`.

---

## 6. Unified UI Architecture & Persona Boundary

Because the Core Microkernel is headless and persona-free, **UI adapters cleanly own how you interact**:

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    UI Subsystems (Pluggable Frontends)                  │
│  ┌────────────────┐  ┌─────────────────┐  ┌──────────────────────────┐  │
│  │    Web GUI     │  │  Telegram &     │  │ Direct Native `agy` CLI  │  │
│  │ (Tailscale     │  │  Future Voice / │  │ (Vanilla `agy`, zero     │  │
│  │  HTTPS: repo   │  │  Video Calls    │  │  persona, no alpha-ssh   │  │
│  │  browser, Git  │  │ (Alpha persona  │  │  wrapper needed)         │  │
│  │  diffs, PR     │  │  applied here!  │  │                          │  │
│  │  [Merge], chat)│  │  Forum Topic    │  │                          │  │
│  │                │  │  Liaison + DM)  │  │                          │  │
│  └───────┬────────┘  └────────┬────────┘  └────────────┬─────────────┘  │
└──────────┼────────────────────┼────────────────────────┼────────────────┘
           │                    │                        │
           ▼                    ▼                        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│             Core Daemon HTTP/JSON + Event API (127.0.0.1)               │
│  GET/POST /missions · /missions/<id>/run · /merges/<id>/{approve,discard}│
│  /missions/<id>/repo/{output,state,workspace}/{tree,file,log,diff} ·    │
│  /events (SSE)                                                          │
├─────────────────────────────────────────────────────────────────────────┤
│                       Mission Microkernel Core                          │
│  • Scheduler (cron/interval) + per-mission run locks                    │
│  • Clone -> optional check_due -> `agy --sandbox` -> On-Failure Overseer│
│  • 2-Stage Commit Scrutinizer (Deterministic + 0-Tool Security Audit)   │
│  • 3-Repo Git Manager (`workspace/`, `state/`, `output/`)               │
│  • SQLite Store (`bridge.db`: schedules, run logs, pending merges, chat)│
└─────────────────────────────────────────────────────────────────────────┘
```

- **Dedicated Alpha Chief-of-Staff Workspace (`~/alpha/`, outside `~/missions/`):** Telegram (1:1 DM + per-mission Forum Topics) and future human-to-human Voice / Video ("battle room") adapters run with `cwd = ~/alpha` (`--add-dir ~/missions`), inheriting `~/alpha/GEMINI.md` and Telegram-focused chief-of-staff skills (`manage-missions`, plus global `create-mission`). Direct CLI logins, sandbox workers, and deep mission authoring stay 100% **vanilla `agy`** (`alpha-ssh` is retired).
- **Telegram-Owned Conversations (No Cross-UI Shared Liaison Sync):** Rather than syncing one live `agy_conversation_id` across Telegram, Web GUI, and CLI, Telegram owns one dedicated Alpha DM conversation (`thread_id=0`, cross-mission navigation) and one dedicated Forum Topic per mission (push notifications, `[Merge]`/`[Discard]` PR cards, Overseer alerts, and lightweight mission-focused discussion tagged `[mission: <id>]`). For deep dives or complex mission design, simply open a fresh vanilla `agy` session pointing at `~/missions/<id>/workspace`.
- **Human-Driven Alpha Read Trust + Mutating Approval Gate:** In Telegram turns (`AGY_BRIDGE_ORIGIN=bridge`), `hook_approve.py` auto-approves reads across `~/alpha/`, canonical `~/missions/`, global `~/.gemini/config/skills/` (symlink-checked), `search_web`, strictly read-only subagent orchestration (`define_subagent` without write/MCP/subagent tools, `invoke_subagent` with `Workspace="inherit"` and non-`browser`), and read-only shell/host-diagnostic commands + safe `|` pipes. It hard-denies host secrets (`.env`, `~/.gemini/antigravity-cli/`, `hooks.json`, `~/.ssh`, `data/`) and routes all mutating file edits and shell commands to Telegram **`[Approve]` / `[Deny]`** inline buttons.
- **Safe Anywhere Web GUI Access (Tailscale — Milestone 3):** Core IPC (`127.0.0.1:8765`) stays `X-Bridge-Token`-only; the Milestone 3 Web GUI binds a dedicated loopback listener exposed via **`tailscale serve`** with verified `Tailscale-User-Login` headers and strict CSP / `Content-Disposition: attachment` isolation for raw `.html`/`.svg` repo files.

---

## 6b. Global Skills & Shared Always-On Mission Rules

Antigravity's native distinction between **Skills** (loaded on demand) and **Rules** (`GEMINI.md`, always active and inherited hierarchically) maps directly onto the two authoring/operating layers:

1. **Mission Authoring & Audit Skill (`~/.gemini/config/skills/create-mission/SKILL.md` + `checklist.md`) — Dual-Mode On-Demand Skill:**
   - **Operating Principle — Proposal-First Synthesis (Consultative, Not Interrogative):** Treat `checklist.md` as a **completeness rubric, not a rigid questionnaire**. When the user gives high-level intent, the agent proactively infers and drafts optimal, concrete defaults for every derivable item (e.g., probing whether an RSS/API feed exists to choose `check_due.py` vs. open-web cadence, proposing concrete `output/` table columns/structure, recommending `state/` dedup/tracking files, and choosing appropriate network/merge/timeout settings). Ask clarifying questions **only** for genuine ambiguity or personal preference (criteria, exclusions, private-data boundaries), then present a complete concrete draft the user can tweak or approve in one turn.
   - **Mode 1 — Guided Creation (Primary User Journey):** Start any `agy` session (or Telegram DM / Web chat) and describe a goal in natural language. The agent fleshes out and synthesizes all five checklist areas:
     1. **Mission description, role & workflow** → synthesizes `workspace/charter.md` & `workspace/GEMINI.md`.
     2. **Inputs & delta/activation logic** → synthesizes `workspace/sources.md`, optional 0-LLM `workspace/scripts/check_due.py` + collection scripts, and `mission.json` schedule / `network` tier.
     3. **Output format & merge policy** → initializes `output/README.md` and `merge_policy` (`data_only` vs. `code`, auto-merge vs. human `[Merge]`).
     4. **Private state** → decides whether the mission is stateless or initializes `state/` files (`notes.md`, `ruled-out.md`, `watching.md`, cursors).
     5. **Scaffold & self-verify** → initializes the 3 Git repos, writes `mission.json`, tests `check_due.py` (if present), runs Mode 2's checklist audit, and activates.
   - **Mode 2 — Post-Creation & Retrospective Sanity-Check Audit:** Run the exact same rubric against any existing `~/missions/<id>/` (or across all missions after `checklist.md` evolves) to verify due diligence: flags missing/vague exclusions, stale `sources.md`, missing 0-LLM `check_due.py` where a fixed feed exists, under-specified `output/README.md`, misconfigured merge/network boundaries, or tight timeouts — and proposes concrete upgrade patches.
   - Companion global skills: `review-mission` (two-round parallel specialist lenses + Adversarial Spec Challenger), `manage-missions` (inspect/pause/tune/delete), `deep-research` (opt-in Spark Index / Kill-Step / TTD-DR methodology), and `commit-audit` (used by the Stage-B Commit Scrutinizer).
   - **Author-time vs. sandbox skill boundary:** Because `_evaluate_sandbox_mode` blocks all `~/.gemini/` reads, global skills in `~/.gemini/config/skills/` are strictly author-time/interactive (vanilla CLI + Alpha bridge mode). Background sandboxed mission workers read only `~/missions/GEMINI.md` and per-mission `workspace/` (`charter.md`, `GEMINI.md`, `.agents/skills/`).

2. **Shared Mission General Operating Rules (`~/missions/GEMINI.md`) — Always-On Inherited Rule:**
   - Because `agy` walks up from `cwd` (`~/missions/<id>/workspace`), placing universal mission guidelines in `~/missions/GEMINI.md` (and mounting it `:ro` into every sandboxed run) automatically applies them to **every** mission with zero duplication:
     - **Proactive self-evolution:** Missions are encouraged to improve their own `workspace/` (`charter.md`, `.agents/skills/`, `scripts/check_due.*`, helper scripts) whenever they discover better sources, dead links, or smarter workflows — knowing all `workspace/` edits pass through human `[Merge]` / `[Discard]` review.
     - **Keep `workspace/sources.md` current** whenever data sources or peer mission reads change.
     - **Output & quiet-run discipline:** Keep `output/README.md` accurate, write clear commit messages, and on quiet cycles commit only to `state/` so `output/` `HEAD` stays untouched.
     - **Factual rigor:** Never fabricate URLs, metrics, or execution results; log dead ends transparently in `state/`.

---

## 7. Clean `v3` Branch Strategy & Module Scaffold

On the **`v3`** branch (`main` untouched at `28e3a9a`), we build a lean, modular package while cherry-picking ~2,500 LOC of proven utilities (`telegram_client.py`, `formatting.py`, `attachments.py`, `ssrf.py`, `cron.py`, `agy_runner.py`, `transcript.py`, `approvals.py`, `health.py`, and VM/deploy scripts + `/etc/apparmor.d/agy`):

```text
server/ (clean v3 package on v3 branch)
├── core/
│   ├── config.py           # ~/missions paths, env settings, Tailscale/IPC auth
│   ├── db.py               # SQLite WAL: bindings, schedules, run history, pending_merges
│   ├── git_ops.py          # 3-repo init, shallow clone, clean working-tree diff extraction, atomic host commit
│   ├── missions.py         # mission.json schema validation & peer-output read-only policy
│   ├── sandbox.py          # Ephemeral clone -> optional check_due -> `agy --sandbox` (idle + max_duration)
│   ├── overseer.py         # On-failure `agy` diagnostician (analyzes timeouts/crashes/rejects -> actionable alert)
│   ├── scrutinizer.py      # Stage-A deterministic gate + Stage-B 0-tool adversarial diff scanner
│   ├── scheduler.py        # Unconditional cron/interval loop + per-mission run locks
│   └── api.py              # Localhost HTTP/JSON + SSE Core API (serving Web GUI, Telegram, & Liaison CLI)
├── ui/
│   ├── telegram.py         # Single-daemon Telegram adapter: Alpha DM + per-mission Forum Topics, [Merge]/[Discard], [Approve]/[Deny]
│   └── web/                # Lightweight pull-first Web GUI (Milestone 3: repo browser, Git diff/PR merge, tailscale serve)
├── hooks/
│   └── hook_approve.py     # Global ~/.gemini/config/hooks.json guard (0-tool lockout, /tmp/run-<id> confinement, approvals)
└── utils/                  # Cherry-picked: telegram_client.py, formatting.py, attachments.py, ssrf.py, cron.py, agy_runner.py, transcript.py, approvals.py, health.py
```

### Build Sequence & Verification on `v3`
1. **Milestone 1 — Core Engine, Security, Overseer & 3-Tier Tests (Completed & Live-Verified):**
   - Implemented `core/` (`config`, `db`, `git_ops`, `missions`, `sandbox`, `overseer`, `scrutinizer`, `scheduler`, `api`), `cli.py`, `hooks/hook_approve.py`, `global-config/` (`hooks.json`, `apparmor/agy`, `missions-GEMINI.md`, `skills/create-mission/`, `skills/commit-audit/`), and hardened systemd deployment.
   - **Tier 1 (Offline Subsystem Unit/Contract Suites):** `test_missions_and_git.py`, `test_hooks_and_scrutinizer.py`, `test_scheduler_api_cli.py` (18 tests, 0 LLM).
   - **Tier 2 (Live `agy --sandbox` Security & Daemon E2E, `RUN_LIVE_AGY_E2E=1`):** `test_live_sandbox_v3.py`, `test_e2e_sandbox_security.py` (OS-level secret/loopback/peer masking, `private_none` egress block, symlink & prompt-injection scrutiny), `test_e2e_daemon_overseer.py` (live `systemd` API/SSE + real timeout Overseer).
   - **Tier 3 (Live User-Journey Qualification, `RUN_QUAL_TESTS=1`, optional `KEEP_QUAL_TRANSCRIPTS=1`):** `test_qual_user_journeys.py` covering `create-mission` Mode 1/2, open-web Mountain View Piano discovery + quiet run, 3-run `check_due.py` + `workspace/` PR merge gate, and multi-mission unidirectional peer isolation.
2. **Milestone 2 — Telegram UI Adapter & `~/alpha/` Chief-of-Staff (In Progress):** `alpha-workspace/` (`GEMINI.md` + `manage-missions` skill deployed to `~/alpha/`) + `server/ui/telegram.py` wired into `server.cli serve` — dedicated Alpha DM + per-mission Forum Topics, event-driven push notifications (silent on quiet runs), inline `[Merge]`/`[Discard]` PR cards, Overseer failure alerts, and interactive `[Approve]`/`[Deny]` tool approvals.
3. **Milestone 3 — Pull-First Web GUI + Tailscale:** `ui/web/` dashboard (repo browser, side-by-side Git diff PR merges, `sources.md` viewer) served privately via `tailscale serve` on a dedicated listener with strict CSP/attachment isolation for `.html`/`.svg`.
