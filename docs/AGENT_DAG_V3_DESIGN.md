<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Agent DAG v3 — Control Plane for Workspace Conversations (Design Document)

> **Status:** Proposed v3 Architecture (Design Reference — Pre-Implementation)  
> **Repository:** `agy-home-server`  
> **Related:** [ARCHITECTURE.md](ARCHITECTURE.md), [WATCHER_DESIGN.md](WATCHER_DESIGN.md)  
> **Last Updated:** 2026-11-30

---

## 1. Core Reframing: Control Plane vs. Agent Runtime

In v1–v2.2, the system grew outward from "proactive web watchers" into a research & synthesis DAG kernel. Stepping back to first principles reveals a simpler, more general abstraction:

> **`agy-home-server` is a DAG control plane for standard AI conversations.**

Instead of inventing custom workspace frameworks, skill registries, or domain-specific schemas (such as hardcoded "experiments"), responsibilities split cleanly between the **AI runtime** (`agy` today; Claude Code or Codex in the same mold) and **our server**:

| Layer | Owner | Responsibilities |
| :--- | :--- | :--- |
| **Agent Runtime** (`agy` CLI) | AI Product | Conversation state & transcripts (`--conversation <uuid>`), workspace conventions (`cwd`, `GEMINI.md`, `.agents/skills/`, global `~/.gemini/config/skills/`), progressive disclosure, tool execution. |
| **DAG Control Plane** (`agy-home-server`) | Our Server | **1. Dataflow:** Cheap headless sensors (`rss`, `github_releases`, `http_diff`, `web_scout`) + append-only ledgers & consumer cursors.<br>**2. Step Activation:** Schedules (`interval`, `cron`, `on_upstream_delta`), human triggers, and Worker vs. Liaison orchestration.<br>**3. Permissions & Trust Boundaries:** `PreToolUse` gating by trigger trust (0-tool over untrusted external inputs; unified `[Approve]` / `[Deny]` for actions & tool calls) + secret/taint isolation.<br>**4. Human UI Adapters:** Telegram Forum Topics, `alpha-ssh`, and compatibility with `agy remote-control` / future Web or Voice UIs. |

### Verified `agy` CLI (`v1.5.20`) Mechanics
Verified empirically on `agy-staging` in an isolated temp-`HOME` probe (2026-11-30):
1. **Workspace = `cwd`:** `agy` does not create workspace folders automatically; launching `agy` from a directory attaches to that directory as the workspace (additional folders can be attached with `--add-dir`).
2. **Conversation = External UUID:** Conversation history lives *outside* the workspace in `~/.gemini/antigravity-cli/brain/<uuid>/` (`transcript_full.jsonl`, artifacts). Multiple independent conversations (e.g., Worker + Liaison) can run in the exact same `cwd` without colliding. *(Same pattern as Claude Code's `--resume <session_id>` and Codex CLI's `codex resume <session_id>`.)*
3. **Global + Local Discovery:** `~/.gemini/config/skills/` (global) and `<cwd>/.agents/skills/` (local) compose natively via progressive disclosure, alongside `<cwd>/GEMINI.md`.
4. **Global Hooks & Fail-Closed Merging:** `~/.gemini/config/hooks.json` fires `PreToolUse` in any workspace directory (passing `cwd`, `workspacePaths`, and `conversationId` on stdin) with zero per-workspace `hooks.json` copying. When both global and local hooks exist (e.g., `scout-sandbox/.agents/hooks.json`), both execute and any `deny` wins.

---

## 2. Node Taxonomy & Unified Workspace Layout

There are only **two** node classes in the DAG — no optional workspace feature flags or dual code paths:

1. **Hidden Nodes (`notify.mode: "ledger_only"`):**
   - Pure headless sensors (`rss`, `github_releases`, `http_diff`, `web_scout`) or silent intermediate transformers.
   - No workspace directory, no Liaison conversation, no Telegram Topic.
2. **Visible Nodes (Conversation Agents):**
   - Every user-facing mission (`synthesis` or interactive agent node) is **unconditionally workspace-based**.
   - Default workspace: `~/alpha-assistant/workspaces/<id>/` (zero overhead when empty; grows naturally as you or the agent add `GEMINI.md`, `.agents/skills/`, scripts, notes, or charts).
   - Optional override: `config.workspace_dir` may point to an existing local project/repo directory (validated symlink-safe under allowed roots; never deleted by `/watch delete`, whereas managed `workspaces/<id>/` folders *are* cleaned up on delete).
   - **Domain-agnostic:** A/B benchmarks, staging dev-instance checks, chart generation, or maintenance runbooks are simply **local skills** in `<workspace>/.agents/skills/` — not special-cased kernel concepts.

### Filesystem Layout & `systemd` Boundaries

The filesystem is split strictly by **Trust Boundary** so every visible node has one browsable, auditable folder for human/agent artifacts while `systemd` keeps kernel-level write isolation intact (since `systemd` `ReadOnlyPaths`/`ReadWritePaths` and `DirectoryNotEmpty=` require static directory roots without wildcards):

```text
/home/agy/
├── .gemini/
│   ├── antigravity-cli/
│   │   ├── settings.json                # RO to services; trustedWorkspaces: ["/home/agy"]
│   │   └── brain/<uuid>/                # Per-conversation transcripts (Worker & Liaison UUIDs)
│   └── config/                          # Global agy customizations (ReadOnlyPaths in agy-telegram)
│       ├── hooks.json                   # Single immutable hook config (hook_notify.py + hook_approve.py)
│       └── skills/                      # Shared global skills (plan-research-dag, manage-missions)
│                                        # (InaccessiblePaths in agy-watcher.service!)
├── alpha-assistant/                     # Alpha home workspace (1:1 DM & unbound Plan: topics)
│   ├── GEMINI.md                        # Home workspace persona/rules (RO to agy-telegram)
│   ├── workspaces/                      # ReadWrite to agy-telegram; ReadOnlyPaths to agy-watcher!
│   │   └── <mission_id>/                # Standard auditable workspace for each visible DAG node
│   │       ├── GEMINI.md                # Optional workspace-specific technical rules
│   │       ├── .agents/skills/          # Agent-local skills (e.g. run-ab-benchmark, spawn-dev-instance)
│   │       ├── report.md                # Latest vetted living dossier ("Wiki page" — you + next self)
│   │       ├── notes.md                 # Latest continuity epitaph ("Sticky note" — next self)
│   │       ├── history/                 # Full auditable version trail (timestamped Markdown snapshots)
│   │       │   ├── reports/             # e.g. 2026-11-30T18-00-00Z.md
│   │       │   └── notes/               # e.g. 2026-11-30T18-00-00Z.md
│   │       ├── outputs/                 # Formal per-activation reports (bridge-vetted, immutable)
│   │       │   ├── 2026-11-30T18-00-00Z-synthesis-a1b2.md  # Full findings + resource list for downstream nodes
│   │       │   └── 2026-11-30T20-15-00Z-worker-c3d4.md     # Approved Worker run output + metrics
│   │       ├── inbox/                   # Staged attachments for this node (TTL-pruned)
│   │       └── ...                      # Scripts, charts (*.png), experiment logs, working files
│   └── watchers/                        # Internal DAG Control Plane bus
│       ├── missions/<id>.{json,md}      # Authoritative DAG specs & charters (RO to agy-watcher)
│       ├── ledger/<id>.jsonl            # Lightweight monotonic-seq event index (RW agy-watcher; hard-denied in Alpha)
│       ├── state/<id>.{state,pending,lock} # Cursors, seen_ids, flocks (RW agy-watcher; hard-denied in Alpha)
│       └── triggers/<id>.req            # Immediate run triggers (RW agy-watcher; watched by agy-watcher-run.path)
├── agy-scout-sandbox/                   # Read-only quarantined sandbox for web_scout (hook_scout_guard.py)
└── agy-server/                          # Bridge & watcher code, .env, data/bridge.db, watcher-ipc/
```

### Artifact Roles & Deep-Research Ledger Pattern ("Index + Formal Output File")

| Artifact | Analogy | Who Consumes It | Purpose & Versioning |
| :--- | :--- | :--- | :--- |
| **`workspaces/<id>/report.md`** + **`history/reports/`** | **Living Wiki Page** | **You / Liaison** *and* **next self** | Curated current-state dossier updated incrementally each cycle. Every revision is archived as a timestamped snapshot in `history/reports/` for a full auditable trail (replacing hidden `watchers/reports/.history/`). |
| **`workspaces/<id>/notes.md`** + **`history/notes/`** | **Sticky Note to Future Self** | **Next self** (and Liaison Q&A) | Compact (`<= 4 KB`) scratchpad of weak signals, hunches, and open questions persisted even on `no_alert` ticks, with snapshots archived in `history/notes/`. |
| **`workspaces/<id>/outputs/<ts>-<kind>-<id>.md`** | **Formal Activation Report** | **Downstream DAG agents**, **You**, & **Liaison** | Immutable, rich Markdown deliverable produced by each synthesis or Worker activation (full findings, resource listings, tables, vetted links — no 500-char truncation!). Written atomically by the bridge (`O_NOFOLLOW`, URL-vetted); mounted `ReadOnlyPaths` to `agy-watcher.service`. |
| **`watchers/ledger/<id>.jsonl`** | **Event Stream Index (Kafka topic)** | **DAG Scheduler & Downstream Cursors** | Lightweight append-only monotonic-`seq` index (`item`, `synthesis_summary`, `action_result`). Pure Tier-A sensors store compact items inline; rich synthesis/Worker activations store a brief summary **plus** `"artifact_path": "outputs/<file>.md"` so downstream agents pull full deep-research payloads safely (with symlink-safe containment & char caps) while preserving atomic cursors and `/watch replay`. |

---

## 3. Two-Lane Execution: Worker Lane vs. Liaison Conversation

To keep autonomous DAG state flows unpolluted while still giving the user non-invasive visibility and control across any UI channel, every visible node has **two lanes sharing one workspace** (`workspaces/<id>/`) via separate `conversation_id` UUIDs:

```mermaid
flowchart TB
    UP["Upstream Ledgers\n(watchers/ledger/<src>.jsonl)"] -->|"cron / interval / on_upstream_delta"| S2

    subgraph Node["Visible DAG Node (shared cwd: workspaces/<id>/)"]
        subgraph WorkerLane["1. Worker Lane (Data Plane)"]
            S2["Stage-2 Background Turn\n(ephemeral, 0-tool CaMeL)\nUpdates report.md / notes.md\nOptional proposed_action"]
            WRUN["Approved Worker Session\n(fresh worker_conv_id)\nRuns local + global skills\nInner-gate tool approvals"]
        end

        subgraph SharedFiles["Shared Vetted State"]
            WS["workspaces/<id>/\nGEMINI.md · .agents/skills/\nreport.md · notes.md · history/\noutputs/*.md · scripts · *.png"]
            META["watchers/missions/<id>.{json,md}"]
        end

        subgraph LiaisonLane["2. Liaison Conversation (Control Plane)"]
            LIA["Persistent Liaison Conv\n(binding.agy_conversation_id)\nNon-invasive Q&A, status,\nconfig/charter/skill edits"]
        end
    end

    BRIDGE["Bridge Control Plane\n(agy-telegram.service — Pure Python, 0 LLM)"]
    USER["User UI Channels\n(Telegram Topic · alpha-ssh ·\nagy remote-control · future Web/Voice)"]
    OUT["Outgoing Ledger Index\n(watchers/ledger/<id>.jsonl)\nseq + artifact_path -> outputs/*.md"]

    S2 --> WS
    S2 --> OUT
    S2 -->|"proposed_action"| BRIDGE
    BRIDGE -->|"Outer Gate [Approve]/[Deny]\n(SQLite pending_actions, 7d TTL)"| USER
    USER -->|"Approve"| BRIDGE
    BRIDGE -->|"Spawns Worker"| WRUN
    WRUN <--> WS
    WRUN -->|"Inner Gate PreToolUse\n[Approve]/[Deny] (120s)"| BRIDGE
    WRUN -->|"Summary + PNGs"| BRIDGE
    WRUN -->|"action_result + outputs/*.md"| OUT
    BRIDGE -->|"Deliver briefs & results"| USER
    USER <-->|"Chat / Inspect / Steer"| LIA
    LIA <--> WS
    LIA <--> META
```

### Lane Comparison

| Aspect | Worker Lane (Data Plane) | Liaison Conversation (Control Plane) |
| :--- | :--- | :--- |
| **Triggered by** | Upstream DAG deltas / schedule (Stage-2) or human Outer-Gate `[Approve]` (Worker run). | User message on Telegram Topic, `alpha-ssh`, `agy remote-control`, or future Web GUI. |
| **Conversation ID** | Ephemeral (Stage-2) or fresh `worker_conv_id` per approved run (saved in `/watch status` so you can attach directly via `agy --conversation <id>` if desired). | Persistent `binding.agy_conversation_id` (cleanly isolated from Worker execution loops). |
| **Tools & Hooks** | Stage-2: **0 tools** (`AGY_WATCHER_BRIEFING=1`).<br>Approved Worker: workspace read-only auto-allowed; every write/shell call gated by Telegram `[Approve]` / `[Deny]`. | Workspace + own mission/report read-only auto-allowed; writes/commands gated by Telegram `[Approve]` / `[Deny]`. |
| **CaMeL Isolation** | Stage-2 handles untrusted external inputs at 0 tools. Approved Worker executes only human-vetted tasks. | Reads all vetted workspace & mission files + delivered briefs (`<recent_briefs>`); hard-denied from raw `watchers/ledger/` and `*.pending.json`. |
| **Non-Blocking** | Uses per-mission worker lock; does not lock the Liaison chat thread while running. | Always responsive for Q&A or parameter/skill edits even while a Worker run is active. |

> **Note on Personas (`--agent`):** Deferred for now to keep v3 lean. Because `agy` supports global custom agents (`~/.gemini/config/agents/<name>/agent.md` selected via `--agent <name>`), channel-specific personas (e.g., Alpha text chat vs. a future concise voice/phone adapter) can be added cleanly later without modifying any mission workspace or affecting the Worker lane.

---

## 4. Unified Two-Gate Approval & Security Model

All human confirmations use a **single unified `[Approve]` / `[Deny]` UX** managed by `ApprovalManager`, with **zero temporary permission files** written to disk.

### Bridge ↔ Hook Signaling Contract
Env vars like `AGY_WATCHER_BRIEFING`, `AGY_BRIDGE_ORIGIN`, `AGY_BRIDGE_WORKSPACE`, `AGY_MISSION_ID`, and `AGY_WORKER_RUN_ID` are **bridge-internal variables** (not native `agy` CLI flags). The bridge sets them when spawning `agy -p`, and `agy` inherits them down to our `PreToolUse` script (`hook_approve.py`). Because the model cannot alter its own parent process environment, `hook_approve.py` enforces policy deterministically in code.

### Two Approval Gates

1. **Outer Gate — Launching a Worker (Exit-and-Resume, Async, 7-day TTL):**
   - Stage-2 synthesis runs at **0 tools** (`AGY_WATCHER_BRIEFING=1`, enforced by `hook_approve.py`). When `config.allow_action_proposals` is enabled and a follow-up action is warranted, it may populate an optional generic `proposed_action` (`{should_propose, title, summary, prompt}`) in `SYNTHESIS_OUTPUT_SCHEMA`, then **exits immediately**.
   - `proposed_action` carries **no** permission grants — it is purely host-sanitized task text (`sanitize_stage2_links` + untrusted-tag stripping).
   - Bridge persists the proposal in SQLite (`pending_actions`, 24-hex single-use nonce, 7-day TTL) and posts an `[Approve]` / `[Deny]` card to the Mission Topic (returning `delivered` to `agy-watcher.service` immediately so cursors advance).
   - Tapping **`[Approve]`** consumes the nonce and spawns a fresh Worker `agy -p` in `workspaces/<id>/` **without** `AGY_WATCHER_BRIEFING=1` (and with an in-memory `AGY_WORKER_RUN_ID` authorizing `/approve` routing to that topic). This prevents unsolicited token burn and enforces a CaMeL human checkpoint between untrusted feeds and workspace access.

2. **Inner Gate — Individual Tool Calls Inside a Worker (In-Process Hook Pause, 120s TTL):**
   - A single approved task/skill may involve multiple commands and file edits.
   - The Worker is **never** launched with `--dangerously-skip-permissions`. It gets scoped read-only access inside `workspaces/<id>/` + its own `missions/<id>.{json,md}` and `reports/<id>.*`.
   - Every mutating tool (`write_file`, `edit_file`, `run_command`, etc.) triggers `hook_approve.py` → authenticated localhost `POST /approve` → bridge daemon posts `[Approve]` / `[Deny]` directly to Telegram (0 Liaison LLM tokens, exact raw args shown).
   - Tapping **`[Approve]`** returns `{"decision": "auto_approve"}` over stdout for **that single tool call only**; the Worker immediately executes it and continues without restarting.

3. **Post-Run Handoff & Ledger Feedback:**
   - When the Worker exits, the bridge invalidates `AGY_WORKER_RUN_ID`, writes a formal vetted activation report to `workspaces/<id>/outputs/<ts>-worker-<id>.md`, uploads any local Markdown PNGs (`sendPhoto` resolved against `binding.workspace_dir`), posts the summary to the topic, logs it to `message_log` (`origin="worker_action"`) so the Liaison catches up via `<recent_briefs>`, saves `worker_conv_id` for optional direct inspection/attach, and acquires `state/<id>.lock` to append an `event_kind: "action_result"` index entry (with `artifact_path`) to `watchers/ledger/<id>.jsonl` (feeding downstream DAG nodes and future synthesis cycles).

### Containment Rules in `hook_approve.py`
1. `AGY_WATCHER_BRIEFING == "1"` → hard-deny 100% of real tools (`finish` only).
2. `AGY_BRIDGE_ORIGIN != "bridge"` → `allow` (normal SSH TUI; `scout-sandbox/.agents/hooks.json` still runs and denies independently).
3. **Hook/Config Immutability (Hard-Deny):** Block any file-edit tool targeting `.agents/hooks.json`, `.agents/settings.json`, or `~/.gemini/config/hooks.json` (plus `systemd` `ReadOnlyPaths` on `~/.gemini/config/hooks.json`).
4. **Scoped Workspace Containment:** Cross-check `payload["cwd"]` against `AGY_BRIDGE_WORKSPACE` (fail-closed on mismatch).
   - Hard-deny `/proc`, `watchers/ledger/`, `watchers/state/`, `.env`, `data/`, `watcher-ipc/`, OAuth token.
   - Inside a mission workspace (`AGY_MISSION_ID` set), hard-deny cross-mission paths (`workspaces/<other>/`, `missions/<other>.*`, `alpha-assistant/memory/`, `alpha-assistant/inbox/`).
   - Auto-allow `SAFE_READ_ONLY_TOOLS` strictly inside the active `cwd` (which already contains its own `report.md`, `notes.md`, `history/`, and `outputs/`) plus that mission's own `watchers/missions/<id>.{json,md}` (and legacy `watchers/reports/<id>.*` during migration).
   - Everything else outside `cwd` falls back to Telegram `[Approve]` / `[Deny]`.

---

## 5. Build vs. Rewrite Audit: Evolve In-Place, Do Not Start From Scratch

Auditing the current `server/` codebase (~13,800 LOC) shows that **~85% is hardened, reusable DAG & bridge infrastructure** that v3 relies on directly:

| Category | Modules (~LOC) | Verdict | Why |
| :--- | :--- | :--- | :--- |
| **Sensors, SSRF & DAG Dataflow** | `ssrf.py` (342), `collectors.py` (1,442), `ledger.py` (257), `cron.py` (194), `graph.py` (699), `runner.py` (1,214), `hook_scout_guard.py` (181) | **Keep (~100%)** | Battle-tested IP-pinned SSRF, IPv6 blocks, topo-sort, two-phase cursor commits, ledgers (already reserve `action_result`), Graphviz PNGs. Rewriting would reintroduce subtle bugs. |
| **Transport, Process & Ops** | `telegram_client.py` (548), `telegram_adapter.py` (196), `formatting.py` (117), `attachments.py` (310), `bot.py` (341), `agy_runner.py` (519), `transcript.py` (206), `failure_analyzer.py` (223), `health.py` (305), `hook_notify.py` (83), `systemd/`, `scripts/` | **Keep (~95%)** | Watchdog, crash recovery, HTML/Markdown/.md/PNG delivery, scrubbed env, process-group kill, and 68 automated tests are directly needed by v3. |
| **Workspace Binding & Containment** | `schema.py` (1,124), `config.py` (528), `db.py` (450), `hook_approve.py` (383), `alpha_ssh.py` (125) | **Targeted Upgrade** | Make workspaces standard for visible nodes, add `pending_actions` table, move hooks/skills to `~/.gemini/config/`, make `hook_approve.py` `cwd`-aware, allow bound workspaces in `alpha_ssh.py`. |
| **Router Monolith & Worker Seam** | `router.py` (3,935), `approvals.py` (406), `__main__.py` (418) | **Refactor & Extend** | Split `router.py` into focused modules (e.g., mission lifecycle, synthesis/worker engine, Telegram routing) while adding the unified `[Approve]`/`[Deny]` Outer Gate + Worker lane. |

**Conclusion:** Do **not** rewrite from scratch. Evolving in-place preserves all security hardening, `systemd` sandboxing, and the 3-tier test suite while letting us modularize `router.py` and retire duplicate per-workspace hook plumbing cleanly.

---

## 6. Phased Implementation Roadmap

- **Phase 3A — Global Hooks/Skills, Standard Auditable Workspaces & Output Artifacts:**
  - Move `hooks.json` → `~/.gemini/config/hooks.json` and shared skills → `~/.gemini/config/skills/` (`deploy.ps1`, `deploy-local.sh`, `systemd/agy-telegram.service`, `systemd/agy-watcher.service`), and mount `workspaces/` as `ReadOnlyPaths` in `agy-watcher.service`.
  - Provision `workspaces/<id>/` automatically for every visible mission on `topic bind`/`create`/rebind (with optional `config.workspace_dir` override), persist in `bindings.workspace_dir`, co-locate `report.md`, `notes.md`, `history/{reports,notes}/`, and `outputs/` inside the workspace, update `alpha_ssh.py` and `_extract_and_send_local_markdown_images`, and clean up managed `workspaces/<id>/` on `/watch delete`.
  - Extend `ledger/<id>.jsonl` entries with optional `"artifact_path": "outputs/<file>.md"` so synthesis/Worker activations emit formal full-detail Markdown reports and downstream nodes safely load them (bounded char cap, `O_NOFOLLOW`) while Tier-A sensors remain compact inline entries.
  - Upgrade `hook_approve.py` for `cwd`-aware workspace containment, cross-mission denial, and `hooks.json`/`settings.json` tamper blocking.
- **Phase 3B — Worker Lane, Unified `[Approve]` / `[Deny]`, & `router.py` Cleanup:**
  - Add `pending_actions` table (`db.py`) + unified `[Approve]` / `[Deny]` handling in `ApprovalManager`.
  - Add optional generic `proposed_action` to `SYNTHESIS_OUTPUT_SCHEMA` (gated by `config.allow_action_proposals`).
  - Implement separate Worker `agy` execution (`AGY_WORKER_RUN_ID`), write formal `outputs/<ts>-worker-<id>.md` reports, save `worker_conv_id` for `/watch status`, feed completions into Liaison `<recent_briefs>`, and append `event_kind: "action_result"` (with `artifact_path`) to `watchers/ledger/<id>.jsonl` under `state/<id>.lock`.
  - Extract mission/worker orchestration helpers out of `router.py` as we touch them, and add Unit, Tier 1 E2E, and Tier 3 live-`agy` qualification tests.
- **Phase 3C — Future Enhancements (HP Elite 600 G9 Mini PC):**
  - Optional disposable container / git worktree sandbox for autonomous Worker runs with zero host credentials.
  - Pluggable runtime adapter seam (`agy` / Claude Code / Codex CLI).
  - Optional `--agent <name>` personas if distinct channel formats (e.g., voice/phone adapter) are added.
