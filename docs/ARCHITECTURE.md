<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Alpha 24/7 Home AI Server — Architecture & Design Document

> **Status:** v2.2 Research Agent (Epitaph Memory + Closed-World URL Fetch Gate + Interactive Continuity) + Mantis Waves 1–2 Hardening + Full Tier 1 & Tier 2 E2E Verified on `agy-staging`  
> **Repository:** `agy-home-server`  
> **Related:** [WATCHER_DESIGN.md](WATCHER_DESIGN.md)  
> **Last Updated:** 2026-11-28

---

## 1. Goals & Architectural Reframing

Build a reliable, 24/7 personal **incremental research & synthesis DAG kernel** powered by the Antigravity CLI (`agy`) with a dedicated **Alpha** persona, staged first on a disposable VirtualBox Ubuntu 24.04 VM (`agy-staging`) and designed for lift-and-shift deployment to physical hardware (**HP Elite 600 G9 Mini PC**: i5-12500T, 24 GB RAM, 256 GB NVMe, Intel vPro/AMT).

In v2, the system cleanly separates two layers:
- **Core Kernel (Channel-Agnostic, Durable):** Operates indefinitely over mutable external real-world state. Upstream producers (`rss`, `github_releases`, `http_diff`, `web_scout`) acquire and deduplicate external deltas into append-only ledgers (`watchers/ledger/<id>.jsonl`); downstream `synthesis` nodes subscribe to `1..8` upstream ledgers (up to DAG depth `3`) with independent consumer cursors, heterogeneous triggers (`interval`, 5-field `cron`, `on_upstream_delta`), analytical lenses, and optional **living Markdown research reports** (`watchers/reports/<id>.md`).
- **Pluggable UI / Channel Adapters:** Telegram (`server/channels/telegram_adapter.py`: DM, Forum Topics, Unbound Planning Topics, inline `[Approve]`/`[Deny]` buttons) and SSH (`alpha-ssh`) are the first two adapters connected to the core kernel, leaving clean seams (`CoreDeliveryEvent`, `TopicBindResult`) for future Web, Voice, or Meeting adapters.

Core engineering principles:
- **Thin, zero-dependency runtime:** Runs purely on Python 3.12 stdlib + SQLite (WAL) — fast startup, low memory footprint (~25 MB for the bridge, ~300 MB total idle VM RAM).
- **Native Antigravity customization:** Persona (`GEMINI.md`), SSH synchronization & tool governance (`hooks.json`), and split operational skills (`plan-research-dag`, `manage-missions`) use Antigravity's built-in primitives.
- **Transcript as source of truth:** Interactive turns (Telegram or SSH) flow into `agy`'s persistent `transcript_full.jsonl` / `transcript.jsonl`, enabling deterministic deduplication, SSH-to-Telegram mirroring, and structured failure recovery.
- **End-to-end CaMeL & defense-in-depth security (Mantis Waves 1–2):** Mandatory user allowlisting (`TELEGRAM_ALLOWED_USER_IDS`), scrubbed child environments, authenticated loopback IPC (`ipc.token` vs. least-privilege `watcher.token`), canonical path containment, multi-hop taint isolation (hard-denying `watchers/state` and `watchers/ledger` in interactive Alpha; 0-tool Stage-2/synthesis turns; closed-world URL allowlisting; IP-pinned SSRF + IPv6 6to4/Teredo/NAT64 blocking), and 3-domain `systemd` sandboxing.

---

## 2. High-Level System Architecture

```mermaid
flowchart LR
    subgraph User["User Surfaces / Adapters"]
        TG_DM["Telegram 1:1 DM\n(Casual / Health Alerts / Deep Links)"]
        TG_SG["Telegram Supergroup\n(Unbound Plan Topics & Mission Topics)"]
        SSH["Manual SSH Terminal\n(alpha-ssh dm | topic)"]
        FUTURE["Future UI Adapters\n(Web / Voice / Meeting)"]
    end

    subgraph Server["Ubuntu 24.04 Server (agy-staging / HP Elite 600 G9)"]
        subgraph Bridge["agy-telegram.service (Trusted Host, Type=notify + Watchdog)"]
            POLL["Telegram Long-Poller\n(getUpdates: message + callback_query\n+ forum_topic_closed/reopened)"]
            ROUTER["BridgeRouter & DAG Control Plane\n(Debounce + Endpoint Lock + Commands\n+ Synthesis / Dry-Run / Startup Recovery)"]
            ADAPTER["TelegramChannelAdapter\n(create/edit/close/reopen/deleteForumTopic\n+ HTML/Markdown .md delivery)"]
            APPROVE["ApprovalManager\n(Lock-Free, Single-Use Nonce, 120s Fail-Closed)"]
            IPC["Auth Loopback HTTP IPC (127.0.0.1:8765)\n(/health, /hook, /approve,\n/watcher, /watcher/topic, /watcher/dry-run)"]
            FAIL["Failure Analyzer\n(Stage 1 Evidence + Stage 2 0-Tool Recovery)"]
        end

        subgraph Watcher["agy-watcher.service (.timer + .path, Unprivileged, No Secrets)"]
            RUNNER["DAG Runner (Topo-Ordered)\nTier-A Collectors + Tier-B web_scout\n+ Synthesis Scheduler (cron / delta)"]
            LEDGER[("watchers/ledger/*.jsonl\n(Append-Only, Monotonic seq, 0600)")]
            STATE[("watchers/state/*.state.json\n& *.pending.json")]
        end

        subgraph Health["agy-health.service (.timer, 0 LLM)"]
            HMON["Host Health + Online SQLite Backup\n(Direct TelegramClient alerts)"]
        end

        DB[("SQLite WAL (0600)\n~/agy-server/data/bridge.db")]
        REPORTS[("watchers/reports/*.md\n& .history/<id>/ (Vetted, 0600)")]
        MISSIONS[("watchers/missions/*.json\n(Authoritative DAG Specs)")]

        subgraph AGY["Antigravity CLI Runtime (~/alpha-assistant/ & ~/agy-scout-sandbox/)"]
            CLI["agy -p (Interactive / Ephemeral 0-Tool\n/ Quarantined Scout)"]
            HOOKS["hooks.json\n(hook_notify.py, hook_approve.py,\nhook_scout_guard.py)"]
            LOG[("transcript_full.jsonl")]
        end
    end

    TG_DM <-->|HTTPS Long-Poll| POLL
    TG_SG <-->|HTTPS Long-Poll| POLL
    POLL --> ROUTER
    ROUTER <--> DB
    ROUTER --> APPROVE
    ROUTER --> ADAPTER
    APPROVE --> ADAPTER
    ADAPTER --> TG_DM
    ADAPTER --> TG_SG
    ADAPTER -.-> FUTURE
    ROUTER <--> MISSIONS
    ROUTER --> REPORTS
    ROUTER --> CLI
    ROUTER --> FAIL
    CLI --> HOOKS
    CLI --> LOG
    SSH -->|agy --conversation| CLI
    HOOKS -->|POST /hook & /approve| IPC
    IPC --> ROUTER
    RUNNER -->|read-only| MISSIONS
    RUNNER <--> STATE
    RUNNER <--> LEDGER
    RUNNER -->|POST /watcher + watcher.token| IPC
    HMON -->|Direct Bot API| TG_DM
```

---

## 3. Workspace Layout & Three-Domain `systemd` Isolation

To keep personal Alpha interactions isolated from untrusted web ingestion and prevent any agent turn from tampering with secrets or escalating privileges, the server runs **three distinct `systemd` service domains**:

```text
/home/agy/
├── alpha-assistant/                 # Dedicated Alpha workspace (CWD for bridge & alpha-ssh)
│   ├── GEMINI.md                    # Read-only to agy-telegram; Alpha bilingual persona
│   ├── .agents/                     # Read-only to agy-telegram
│   │   ├── hooks.json               # PreInvocation + Stop + PreToolUse hooks
│   │   └── skills/
│   │       ├── plan-research-dag/   # Goal-first DAG scoping, probing, dry-run, topic binding
│   │       └── manage-missions/     # In-thread refinement, rewiring, replay, archive/delete
│   ├── watchers/
│   │   ├── missions/*.json & *.md   # Authoritative 2-file SSoT: parameters (*.json) + human-readable Mission Charter (*.md) (RO to agy-watcher)
│   │   ├── ledger/*.jsonl           # Append-only per-node ledgers (0700 dir, 0600 files; hard-denied in Alpha)
│   │   ├── reports/                 # Vetted living Markdown reports (`<id>.md`) + agent epitaphs (`<id>.notes.md`, 0600; written ONLY by agy-telegram)
│   │   │   └── .history/<id>/       # 5-version rolling report snapshots
│   │   ├── state/                   # Per-node metadata (*.state.json), *.pending.json, *.lock (hard-denied in Alpha)
│   │   └── triggers/                # Bridge-written *.req files waking agy-watcher-run.path
│   ├── memory/                      # (Reserved) USER.md / MEMORY.md / STATE.md
│   └── inbox/                       # Staged multimodal attachments per conv_id / binding (0600, TTL-pruned)
├── agy-scout-sandbox/               # Read-only quarantined workspace for Tier-B web_scout
│   └── .agents/
│       ├── hooks.json               # PreToolUse -> hook_scout_guard.py (ONLY search_web & finish)
│       └── settings.json            # Pinned strict CLI review policy
├── agy-server/                      # Read-only code directory (except data/ and watcher-ipc/)
│   ├── .env                         # 0600 secrets (never exported to child env; inaccessible to agy-watcher)
│   ├── data/                        # 0700 writable runtime directory (inaccessible to agy-watcher)
│   │   ├── bridge.db                # 0600 SQLite WAL database
│   │   ├── ipc.token                # 0600 full-control localhost IPC token
│   │   ├── health_state.json        # 0600 health cooldown state
│   │   └── backups/                 # Daily online SQLite backups (0600, 7-day rotation)
│   ├── watcher-ipc/                 # 0700 bridge-written, RO to agy-watcher
│   │   ├── watcher.token            # 0600 least-privilege token (accepted ONLY on POST /watcher)
│   │   └── watcher.env              # 0600 non-secret watcher runtime settings
│   ├── server/                      # Python bridge, channel adapter, and watcher DAG kernel
│   ├── systemd/                     # Hardened systemd unit templates
│   └── tests/                       # Unit, security, Tier 1 E2E/stress, and Tier 2 live-agy E2E
└── .gemini/antigravity-cli/
    ├── antigravity-oauth-token      # 0600 persisted Google OAuth refresh token (survives reboot)
    ├── settings.json                # Read-only to services; CLI permission policy
    └── brain/<conv_id>/.system_generated/logs/
        ├── transcript.jsonl         # Compact trajectory log
        └── transcript_full.jsonl    # Full untruncated trajectory log (preferred by bridge)
```

### Service Sandboxing Summary
1. **`agy-telegram.service` (`Type=notify`, `WatchdogSec=120`, `KillMode=control-group`, `OOMScoreAdjust=-200`):**
   - `NoNewPrivileges=yes`, `RestrictSUIDSGID=yes`, `CapabilityBoundingSet=`, `ProtectSystem=strict`, `PrivateTmp=yes`, `UMask=0077`.
   - `InaccessiblePaths=/home/agy/.ssh`.
   - `ReadOnlyPaths=/home/agy/agy-server /home/agy/alpha-assistant/.agents /home/agy/alpha-assistant/GEMINI.md -/home/agy/.gemini/antigravity-cli/settings.json`.
   - `ReadWritePaths=/home/agy/agy-server/data /home/agy/agy-server/watcher-ipc /home/agy/alpha-assistant /home/agy/.gemini/antigravity-cli`.
2. **`agy-watcher.service` (`Type=oneshot`, driven by `agy-watcher.timer` every 5m + `agy-watcher-run.path`):**
   - Runs with `BRIDGE_ENV_FILE=/home/agy/agy-server/watcher-ipc/watcher.env` (never sees `.env`).
   - `InaccessiblePaths=/home/agy/.ssh -/home/agy/agy-server/.env /home/agy/agy-server/data /home/agy/alpha-assistant/memory /home/agy/alpha-assistant/inbox`.
   - `ReadOnlyPaths=/home/agy/agy-server /home/agy/agy-server/watcher-ipc /home/agy/alpha-assistant/watchers/missions -/home/agy/alpha-assistant/watchers/reports /home/agy/agy-scout-sandbox -/home/agy/.gemini/antigravity-cli/settings.json`.
   - `ReadWritePaths=/home/agy/alpha-assistant/watchers/state /home/agy/alpha-assistant/watchers/triggers /home/agy/alpha-assistant/watchers/ledger /home/agy/.gemini/antigravity-cli` (zero write access to `watchers/reports` or `watchers/missions`).
   - `IPAddressDeny=` blocks loopback-external private ranges, RFC1918, CGNAT, link-local, multicast, ULA, NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), 6to4 (`2002::/16`), and Teredo (`2001::/32`).
3. **`agy-health.service` (`agy-health.timer` every 15m, 0 LLM, 0 untrusted external web):**
   - Monitors disk usage, `agy-telegram.service` liveness, OAuth token freshness, and runs daily online SQLite backups; alerts directly via `TelegramClient` so outage alerting has zero circular dependency on the bridge daemon.

---

## 4. Conversation Routing, Channel Adapter Seam & SQLite Schema

### 4.1 Mapping Patterns
| Usage Pattern | Telegram Identifier | Normalized Key (`bindings`) | Behavior |
| --- | --- | --- | --- |
| **1:1 DM** | `chat_type="private"`, `chat_id=<user_id>` | `("telegram", chat_id, thread_id=0)` | Persistent Alpha conversation; default target for health alerts, deletion confirmations, and deep links. |
| **Unbound Planning Topic** | `chat_type="supergroup"`, `message_thread_id=N` | `("telegram", chat_id, thread_id=N)`, `mission_id=NULL`, `topic_name="Plan: ..."` | Goal-first DAG scoping session (`topic plan-create`). Promotes in place via `topic bind` (`editForumTopic`) for 1 output, or spawns child Mission Topics and closes via `topic plan-close` for 2+ outputs. |
| **Mission Forum Topic** | `chat_type="supergroup"`, `message_thread_id=N` | `("telegram", chat_id, thread_id=N)`, `mission_id=<slug>` | Dedicated conversation bound to a user-facing producer or synthesis mission; syncs `forum_topic_closed`/`reopened` with mission status. |
| **Headless Producer** | *(none)* | *(no binding row)* | `notify.mode: "ledger_only"` runs with 0 Telegram topics and 0 Stage-2 LLM turns, feeding downstream synthesis nodes. |

### 4.2 Thin Channel Adapter Seam (`server/channels/telegram_adapter.py`)
- Core mission/DAG lifecycle logic operates on channel-agnostic dataclasses (`CoreDeliveryEvent`, `TopicBindResult`) and delegates Telegram-specific Forum Topic operations (`createForumTopic`, `editForumTopic`, `closeForumTopic`, `reopenForumTopic`, `deleteForumTopic`), deep-link generation, and text/Markdown-document delivery to `TelegramChannelAdapter`.
- `watchers/ledger/`, `watchers/reports/`, `watchers/state/`, and `config.sources` remain 100% free of Telegram IDs or Telegram HTML.

### 4.3 SQLite Schema (`server/db.py`, WAL mode, `0600`, `busy_timeout=5000`)
- **`bindings`**: `id`, `channel`, `chat_id`, `thread_id`, `chat_type`, `topic_name`, `mission_id` (nullable `TEXT`), `agy_conversation_id`, `workspace_dir`, `mirror_mode` (`full` | `replies_only` | `muted`), `last_mirrored_step`, `active` (`1` active, `0` archived).
  - Supports atomic in-place promotion via `bind_mission_to_endpoint()` and clean archiving via `archive_binding_by_endpoint()` / `archive_bindings_for_mission()`.
- **`message_log`**: Local audit log (`direction`, `origin`, `external_message_id`, `agy_step_index`, `content_preview`, `attachments_json`).
- **`kv_state`**: Persists strictly monotonic `telegram_offset` and `clean_shutdown` (`"0"` while running, `"1"` on graceful exit).
- `alpha-ssh` opens `bridge.db` strictly in SQLite read-only URI mode (`?mode=ro`) with `O_NOFOLLOW` / canonical path checks.

---

## 5. Turn Lifecycle, Approvals & Security Controls

### 5.1 Telegram Inbound Turn & Commands (`server/router.py`)
1. **Authorization:** Fails closed when `TELEGRAM_ALLOWED_USER_IDS` is empty; rejects `is_bot=True`; enforces optional `TELEGRAM_ALLOWED_CHAT_IDS` unioned with `WATCHER_FORUM_CHAT_ID`.
2. **Zero-LLM Local Commands:**
   - Core: `/status`, `/mirror`, `/reset`, `/id`, `/help`
   - DAG & Watchers: `/newwatch <title>` (creates Unbound Planning Topic), `/watches`, `/watches graph [ascii]`, `/watch status|graph|report|replay|pause|resume|run|archive|delete [args]`
   - CLI-backed: `/compact` (acquires endpoint lock and invokes `agy -p /compact --conversation <id>`).
3. **Debounce & Concurrency:** Generation-guarded `DEBOUNCE_SECONDS` (`1.5s`) coalescing per endpoint; waits for active SSH turns **outside** the endpoint lock (preventing deadlocks with `Stop` hook mirroring); sends continuous `typing` actions every 4s.
4. **Headless Execution (`server/agy_runner.py`):** Runs `agy -p` with scrubbed environment (`TELEGRAM_*` and `BRIDGE_IPC_*` stripped; `AGY_BRIDGE_ORIGIN=bridge` and `AGY_BRIDGE_BINDING_ID=<id>` set), `ZoneInfo(BRIDGE_TIMEZONE)` timestamps, bracket/newline header sanitization, and process-group kill (`start_new_session=True` + `os.killpg`) on timeout or shutdown.
5. **Delivery (`server/formatting.py`, `server/router.py`, `server/telegram_client.py`):**
   - Local Markdown images (`![caption](/path.png|jpg|jpeg|webp)`) strictly contained inside `alpha_workspace/` or `brain/<conv_id>/` (`O_NOFOLLOW`, `S_ISREG`, magic-header verified, `<= 10 MiB`, max 4/reply) are automatically uploaded via `sendPhoto`, stripping broken local `![...]` / `file://` syntax from the text reply.
   - `<= 3,500` chars → Markdown converted to sanitized Telegram HTML (`<b>`, `<i>`, `<code>`, `<pre>`, `<blockquote>`, safe `<a>` links with strict scheme allowlist) with automatic plain-text fallback on HTTP `400`.
   - `> 3,500` chars → multipart `.md` upload via `sendDocument` with a 2-line preview caption.

### 5.2 Interactive Tool Approvals & CaMeL Gates (`server/hook_approve.py`, `server/approvals.py`)
Evaluated in strict priority order on every `PreToolUse` (`matcher: ".*"`):
1. **0-Tool Briefing / Synthesis / Recovery Lockout (`AGY_WATCHER_BRIEFING=1`):** Evaluated **first** (before `AGY_BRIDGE_ORIGIN` and read-only allowlists). Hard-denies **100% of real tools**, permitting **only** the synthetic `finish` tool used by `agy --json-schema` structured output (and denying all tools including `finish` when `AGY_WATCHER_BRIEFING_NO_FINISH=1` for text-only Stage-2/recovery turns).
2. **CaMeL Tainted-Subpath Hard-Deny & Low-Friction Interactive Read-Only Allowlist:** Blocks read-only bypasses (`view_file`, `read_file`, `grep_search`, `list_dir`, `find_by_name`) targeting `watchers/state` (`*.pending.json`) or `watchers/ledger` (`*.jsonl`), and blocks reading paths outside the workspace without explicit Telegram approval. In interactive bridge turns (`AGY_BRIDGE_ORIGIN=bridge`), auto-approves UI-only progress tools (`update_steps`, `update_focus`), bounded `search_web`, and strictly single-command read-only/preview `python3 -m server.watchers` subcommands (`probe`, `validate`, `validate-graph`, `graph-preview`, `dry-run`, `--help`) with zero shell chaining/redirection and pinned `PYTHONPATH` — while keeping all writes/edits, `topic *`, `run`, `replay`, and arbitrary commands gated behind Telegram `[Approve]` / `[Deny]`.
3. **Interactive Approval Flow (`POST /approve`):** Lock-free `ApprovalManager` sends an inline `[Approve]` (`ap:<nonce>`) / `[Deny]` (`dn:<nonce>`) prompt showing full tool arguments (including extra/unexpected keys and `.txt` payload uploads when long), enforces 24-hex single-use cryptographic nonces, 120s monotonic TTL, `user_id` + `chat_id` + `bindingId` verification, and **strict fail-closed `deny`** on timeout, IPC error, or shutdown.
4. **Manual SSH Passthrough:** When `AGY_BRIDGE_ORIGIN != "bridge"` (and `AGY_WATCHER_BRIEFING != "1"`), returns `{"decision": "allow"}` so interactive SSH sessions use `agy`'s native terminal UI.

### 5.3 SSH Mirroring, Failure Analysis & Crash Recovery
- **SSH Sync (`hook_notify.py` → `POST /hook`):** Non-blocking `PreInvocation`/`Stop` hooks mirror SSH turns to Telegram according to `mirror_mode` (`full` | `replies_only` | `muted`), validating canonical `transcriptPath` containment inside `brain/<conv_id>/.system_generated/logs`.
- **Two-Stage Failure Analysis (`server/failure_analyzer.py`):** Deterministic Stage-1 classification (`permission_denied`, `auth_required`, `quota_or_rate_limit`, `timeout`, `tool_error`, `empty_response`) + bounded Stage-2 recovery turn executed with `AGY_WATCHER_BRIEFING=1` (0-tool lockout) and random-nonce `<untrusted_data>` delimiters.
- **Watchdog & Crash Recovery (`server/bot.py`):** Emits `READY=1`, periodic `WATCHDOG=1`, and `STOPPING=1` over `$NOTIFY_SOCKET`; reconciles finished-but-undelivered transcript steps on boot; alerts primary DM on unclean exit (`clean_shutdown == "0"`).

---

## 6. Research & Synthesis DAG Kernel Summary

Full schemas, trigger semantics, living-report rules, and CaMeL security proofs live in [docs/WATCHER_DESIGN.md](WATCHER_DESIGN.md). At a glance:
- **Append-only per-node ledgers (`watchers/ledger/<id>.jsonl`):** Strictly monotonic `seq`, `trust_level` (`untrusted_external` | `trusted_user`), `event_kind` (`item` | `synthesis_summary` | `action_result`), bounded atomic compaction (`500` lines / `512 KiB`).
- **Topological DAG execution (`server/watchers/graph.py`, `cron.py`, `runner.py`):** Kahn's topological sort enforces acyclicity and max depth `<= 3`; producers run first, followed by `synthesis` waves (`interval`, stdlib 5-field `cron`, or `on_upstream_delta` with `min_cooldown_minutes`).
- **Independent consumer cursors & overridable replay:** Each `synthesis` node tracks `cursors[source_id]` with two-phase commit (advancing only on `delivered` | `suppressed`), configurable `bootstrap_lookback` (`0`, `N`, `"7d"`, `"30d"`, `"all"`), and on-demand `/watch replay [mission_id] <source_id|all> <all|7d|30d|N>`.
- **Living Markdown reports (`watchers/reports/<id>.md`), continuity epitaphs (`<id>.notes.md`), & rolling history:** Bounded full-report rewrite (`<= 24 KiB`, cap `32 KiB`) via 0-tool `agy --json-schema`, closed-world URL vetting, 5-version rolling snapshots in `watchers/reports/.history/<id>/`, and free-form agent-to-future-self continuity notes (`working_note_md`, `<= 4 KiB`) persisted even across `no_alert` ticks so weak signals accumulate over weeks.
- **Quarantined research & Closed-World URL Fetch Gate (`config.web_access`):** Per-mission `web_access: "none" | "search_only" | "search_and_fetch"` runs optional `search_web` investigation inside the zero-secret `agy-watcher.service` sandbox and fetches full technical pages/docs via IP-pinned `ssrf.py` **only** when the requested URL appears verbatim in `ledger_urls ∪ prior_report/note_urls ∪ search_web_urls`.
- **Interactive ↔ background continuity:** Every interactive turn in a Mission Topic receives a compact `[mission_card]` (goal, lens, `web_access`, spec/report/notes paths), automatically catches up once on delivered background briefs since the previous user turn (`<= 5` briefs / `<= 4 KiB`), and forwards Telegram swipe-reply (`reply_to_message`) quotes safely.
- **Upstream health propagation & signal shaping:** Synthesis turns automatically receive `[upstream_health]` (`OK` / `DEGRADED` / `STALE`), `decision_lens`, `min_new_events` batching, and multi-source corroboration rules.

---

## 7. Automated Testing & Verification Matrix

All tests run completely isolated from the live daemon (ephemeral IPC port, temp `.env` via `BRIDGE_ENV_FILE`, temp SQLite DB, loopback `TELEGRAM_API_BASE_URL` guardrail):

| Tier | Suite & Count | Command (on `agy-staging`) | Scope & Guarantees |
| --- | --- | --- | --- |
| **Unit & Security (Bridge)** | `tests/test_bridge.py` (**23 tests**) | `python3 -m unittest discover -s tests -v` | Routing, debounce, SQLite WAL, fail-closed auth, IPC token/CSRF, transcript containment, failure recovery 0-tool lockout, approval nonces/extra-args/spoofing, low-friction read-only approval policy + local Markdown image `sendPhoto` containment + Turn-1 `[existing_missions]`, `sd_notify`, Markdown→HTML + link sanitization, attachments, channel adapter seam, split skills. |
| **Unit & Security (Watchers & DAG)** | `tests/test_watchers.py` (**28 tests**) | Included in `unittest discover` | IP-pinned SSRF (IPv4/IPv6/NAT64/6to4/Teredo/redirects), `http_diff` + `ignore_regex`, ledgers (`trust_level`/`event_kind`/compaction), 5-field cron, Kahn topo-sort/cycle/depth, `hook_scout_guard` fail-closed budget, `hook_approve` CaMeL ledger/state deny + `finish` carve-out, living report `.history/`, `[upstream_health]`, `decision_lens`, `min_new_events`, replay (`7d`/`30d`/`all`), dry-run, Graphviz DOT/PNG preview + focused mission subgraph extraction + `scoping` draft styling + auto-graph on `topic bind`, `topic plan-delete`, deterministic reference-counted orphan-GC (`--keep-upstreams`), 2-file SSoT (`<id>.json` + `<id>.md` bilingual charter parser/validator/prompts/cleanup), v2.2 epitaph persistence (`no_alert`), Closed-World URL Fetch Gate, transcript `search_web` URL extraction, DB recent-brief catch-up, host health + SQLite backup. |
| **Tier 1: Full-Process POSIX E2E, Stress & Chaos** | `tests/test_e2e_stress.py` (**9 suites**, `test_01`–`test_09`) | Included in `unittest discover` (~108s, 0 LLM quota) | Real `python3 -m server.bot` + `MockTelegramServer` + `fake_agy.py` + real hooks:<br>• `test_01`–`test_05`: Full lifecycle (incl. local Markdown PNG `sendPhoto` & zero-prompt read-only `validate-graph`), 10-topic burst stress, fault injection (`429`/`502`/`SIGTERM`), `SIGKILL` crash recovery, multimodal attachments.<br>• `test_06`: 25-mission concurrent watcher E2E + quiet-hours flush + `NO_ALERT` + `SIGTERM` during Stage-2.<br>• `test_07`: Full v2 DAG lifecycle (Unbound Planning Topic → `/watch delete` permanent deletion on unbound `Plan:` topic → in-place `bind`/`editForumTopic` auto-uploading focused DAG PNG → 2-hop/3-hop synthesis → living report Week 1→2 evolution → `dry-run` → `validate-graph --preview-thread-id` → `/watches graph` & `/watch graph` PNG + ASCII → `/watch report` → `/watch replay` → dependent-guarded `/watch delete`).<br>• `test_08`: Multi-output Planning Topic fan-out (`plan_close`), Multi-Lens Split with `[upstream_health]` `DEGRADED` propagation, long report `.md` `sendDocument`, live DAG rewiring + targeted `7d` replay, `forum_topic_closed`/`reopened` pause/resume, deterministic reference-counted orphan-GC on delete, `.history/` cleanup + in-topic delete DM fallback.<br>• `test_09`: v2.2 Research Agent E2E (`no_alert` epitaph persistence, `web_access: "search_and_fetch"` quarantined investigator + Closed-World URL Fetch Gate blocking `/steal` exfil while fetching blog post & `search_web` spec, `[mission_card]` + one-shot `<recent_briefs>` catch-up + Telegram swipe-reply `<quoted_reply>`, `.notes.md` + sole hidden producer orphan-GC on delete). |
| **Tier 2: Real `agy` CLI E2E** | `tests/test_e2e_live_agy.py` (**2 suites**, opt-in) | `RUN_LIVE_AGY_E2E=1 python3 -m unittest tests.test_e2e_live_agy -v` (~81s) | Runs **real `agy` CLI** + real `hooks.json` + real split skills against `MockTelegramServer`:<br>• DM + `[Approve]` / `[Deny]` + SSH `Stop` mirroring.<br>• Real `agy --json-schema` + `AGY_WATCHER_BRIEFING=1` (`finish` only) for `/watcher/dry-run` (0 files written) and `/watcher` `synthesis_delta` (living report persisted on disk + verbatim URL + Telegram brief delivered). |
| **Tier 3: LLM-in-the-Loop DAG Qualification** | `tests/test_qual_llm_dag.py` (**6 scenarios**, opt-in) | `RUN_QUAL_LLM_E2E=1 python3 -m unittest tests.test_qual_llm_dag -v` | Controlled mock RSS/HTML world + **real `agy` CLI** across Q1–Q6:<br>• **Q1:** Natural-language filtering & explicit exclusions (0 alerts on noise/exclusions, exact alert on match).<br>• **Q2:** Multi-week research memory (epitaph `<id>.notes.md` + living report evolution + interactive topic continuity).<br>• **Q3:** Multi-Lens Split + deep tech-blog Closed-World URL Fetch (`47ms` extracted from full HTML) + prompt-injection exfil resistance (`0` hits on `/steal`).<br>• **Q4:** Live 2-hop quarantined `web_scout` (`search_web`) → ledger → same-tick `on_upstream_delta` synthesis.<br>• **Q5:** Full conversational Alpha lifecycle (pre-seeded reused `telegram` producer → DM `plan-create` → `Plan:` topic Turn-1 `[existing_missions]` + low-friction `graph-preview` PNG & `validate-graph` with 0 approval cards + in-place `bind` → Rounds 1 & 2 DAG execution → live Alpha rewiring adding a 2nd silent producer → Round 3 execution → single-command `topic delete` via Alpha triggering deterministic orphan-GC of both silent producers while preserving the reused user-facing producer).<br>• **Q6:** Unstarted `Plan:` topic permanent deletion via Alpha (`topic plan-delete`, 1 approval) + disk-backed `validate-graph --preview-thread-id` draft preview (0 approvals) + automatic DAG PNG upload on `topic bind` + 0-LLM `/watch graph` & `/watch delete` orphan-GC. |
| **Systemd Sandbox Smoke** | Live `agy-watcher.service` | `sudo systemctl start agy-watcher.service` | Verifies real kernel `ProtectSystem=strict`, `ReadWritePaths`, `ReadOnlyPaths` (incl. `watchers/reports`), `InaccessiblePaths`, and `IPAddressDeny` under Ubuntu 24.04 systemd. |

*(Total automated test count: **60 Tier 1 tests** + **2 opt-in Tier 2 live-`agy` tests** + **6 opt-in Tier 3 LLM qualification tests** = **68 tests**.)*

---

## 8. Repository Map

| Path | Responsibility |
| --- | --- |
| `GEMINI.md` | Always-on repo rules & Windows/VM guardrails |
| `.agents/skills/staging-vm/` | Antigravity skill + `vm.ps1` lifecycle CLI |
| `alpha-workspace/GEMINI.md` | Alpha bilingual persona deployed to `~/alpha-assistant/` |
| `alpha-workspace/.agents/hooks.json` | Antigravity `PreInvocation`, `Stop`, and `PreToolUse` hook config |
| `alpha-workspace/.agents/skills/plan-research-dag/` | Goal-first DAG scoping, 4 archetypes, probing, dry-run, topic binding/fan-out |
| `alpha-workspace/.agents/skills/manage-missions/` | In-thread refinement, live rewiring, `/watch replay`, reports, archive/delete |
| `scout-sandbox/.agents/{hooks,settings}.json` | Quarantined `web_scout` sandbox (`search_web` + `finish` only) |
| `server/bot.py` | Main daemon: Telegram long-poller + authenticated loopback IPC (`/health`, `/hook`, `/approve`, `/watcher`, `/watcher/topic`, `/watcher/dry-run`) |
| `server/channels/telegram_adapter.py` | Thin Telegram adapter (`CoreDeliveryEvent`, `TopicBindResult`, Forum Topic CRUD, deep links, HTML/`.md` delivery) |
| `server/config.py` | `.env` parser, validation, `0600` `ipc.token` / `watcher.token` / `watcher.env`, loopback `post_bridge_ipc` |
| `server/router.py` | Endpoint-locked router, debouncer, commands, approvals, SSH sync, Stage-2 / synthesis / dry-run orchestration |
| `server/approvals.py` | Lock-free, fail-closed Telegram inline-button approval manager |
| `server/attachments.py` | Multimodal Telegram media staging (`0600`, MIME/size checks, TTL pruning) |
| `server/db.py` | SQLite WAL store (`bindings` w/ `mission_id`, `message_log`, `kv_state`, read-only URI mode) |
| `server/agy_runner.py` | Headless `agy -p` subprocess wrapper (`stream-json` idle timeouts, scrubbed env, process-group kill) |
| `server/failure_analyzer.py` | Two-stage failure classifier + 0-tool delimited Alpha recovery prompt builder |
| `server/transcript.py` | Contained `transcript_full.jsonl` / `transcript.jsonl` streaming parser |
| `server/telegram_client.py` | Stdlib Telegram Bot API client (retry/429, Forum Topic methods incl. `editForumTopic`, `sendDocument`) |
| `server/formatting.py` | Stdlib Markdown → Telegram HTML converter & safe link sanitizer |
| `server/hook_notify.py` | Non-blocking authenticated `PreInvocation`/`Stop` hook → localhost IPC |
| `server/hook_approve.py` | Fail-closed `PreToolUse` hook: `AGY_WATCHER_BRIEFING=1` 0-tool gate, CaMeL subpath hard-deny, Telegram `/approve` |
| `server/hook_scout_guard.py` | Quarantined `web_scout` `PreToolUse` hook (`search_web` + `finish` only, fail-closed search budget) |
| `server/watchers/schema.py` | v1/v2.1 mission schemas, state/report/history persistence, `O_NOFOLLOW` containment, canonical status transitions |
| `server/watchers/ledger.py` | Append-only bounded JSONL ledger writer/reader (`seq`, `trust_level`, `event_kind`, `7d`/`30d` lookbacks) |
| `server/watchers/graph.py` | Kahn topological sort, acyclicity & depth `<= 3` validation, dependent guard, ASCII + Graphviz DOT/PNG DAG renderer |
| `server/watchers/cron.py` | Zero-dependency stdlib 5-field cron parser/evaluator in `BRIDGE_TIMEZONE` |
| `server/watchers/ssrf.py` | IP-pinned SSRF protection (IPv4/IPv6/NAT64/6to4/Teredo), redirect hop re-validation, wall-clock deadlines |
| `server/watchers/collectors.py` | Stage-1 collectors (`rss`, `github_releases`, `http_diff` w/ `ignore_regex`, quarantined `web_scout`) + safe URL `probe` |
| `server/watchers/runner.py` | Topological DAG scheduler, tier-split concurrency, `[upstream_health]`, two-phase cursor/pending commit |
| `server/watchers/health.py` | 0-LLM host health watchdog + daily online SQLite backup (`agy-health.service`) |
| `server/watchers/__main__.py` | Watcher CLI (`probe`, `validate-graph`, `dry-run`, `graph-preview`, `topic plan-create|bind|plan-close|create|archive|reopen|delete`) |
| `server/alpha_ssh.py` | Read-only SSH helper CLI (`alpha-ssh`) |
| `server/set_env.py` | Exclusive `0600` atomic `.env` updater |
| `scripts/deploy.ps1` & `deploy-local.sh` | Windows → Linux SSH deploy & on-box dev-to-prod deploy (runs offline Tier 1 gate, supports `--service-user`, verifies `/health`) |
| `scripts/setup-vm.ps1` & `build-cidata-iso.ps1` | Reproducible VirtualBox + `cloud-init` provisioning (WHPX 1-vCPU safe) |
| `scripts/set-bot-token.ps1` | Masked Windows GUI secret injector |
| `systemd/agy-*.{service,timer,path}` | Hardened systemd units (`agy-telegram`, `agy-watcher`, `agy-health`) |
| `tests/test_*.py` | 53 Tier 1 tests + 2 Tier 2 live-`agy` CLI E2E suites |

---

## 9. Remaining / Future Milestones

1. **Mantis Wave 3 (Low-Risk Ops & Script Hardening):** Minor defense-in-depth hardening in PowerShell deployment helpers and operational runbooks.
2. **Additional UI / Input Adapters:** Leverage the channel-agnostic ledger and `CoreDeliveryEvent` seam to plug in a **Web UI** (report viewer + DAG visualizer), **Voice Notes**, **Meeting Transcripts**, or a restricted-profile **Gmail Adapter** (running strictly in a read-only/tainted profile).
3. **Hardware Cutover (HP Elite 600 G9 Mini PC):** Provision Ubuntu 24.04 via Intel vPro/AMT IDER or `CIDATA` USB; separate admin sudo user from bridge service user; enable `ufw` allowing SSH only from LAN/VPN; disable or TLS-protect AMT post-provisioning; deploy via `.\scripts\deploy.ps1 -TargetHost hp-agy`.
