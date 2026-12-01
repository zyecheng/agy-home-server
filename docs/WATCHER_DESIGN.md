<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Proactive Watchers & Incremental Research/Synthesis DAG Kernel — Design Document

> **Status:** Implemented v2.2 (Research Agent: Epitaph Working Memory + Closed-World URL Fetch Gate + Interactive Continuity — Verified via 55 Tier 1 + 2 Tier 2 Live-`agy` E2E Tests & `systemd` Smoke Check on `agy-staging`)  
> **Repository:** `agy-home-server`  
> **Related:** [ARCHITECTURE.md](ARCHITECTURE.md)  
> **Last Updated:** 2026-11-28

---

## 1. Problem Statement & v2 Architectural Evolution

In v1, watchers were framed as independent single-node monitors (`collector → Stage-2 brief → Telegram Topic`).  
In **v2 / v2.1**, the subsystem evolves into a **channel-agnostic, 24/7 incremental research & synthesis DAG kernel** operating indefinitely over mutable external state, while remaining **100% backward-compatible with v1 single-node missions**:

1. **Decoupled Acquisition vs. Multi-Lens Synthesis:** Upstream producers (`rss`, `github_releases`, `http_diff`, `web_scout`) append deduplicated signals to bounded, append-only per-node ledgers (`watchers/ledger/<id>.jsonl`). Silent producers (`notify.mode: "ledger_only"`) require **0 Telegram Topics** and **0 Stage-2 LLM calls** and can feed **N** downstream `synthesis` missions with independent cursors, cadences, and decision lenses.
2. **Indefinite Incremental Synthesis & Living Markdown Dossiers:** Downstream `kind: "synthesis"` nodes subscribe to `1..8` upstream ledgers (up to DAG depth `3`), execute on heterogeneous schedules (`interval`, stdlib 5-field `cron`, or event-driven `on_upstream_delta`), and maintain bounded **living Markdown research reports** (`watchers/reports/<id>.md`) with 5-version rolling history (`watchers/reports/.history/<id>/`).
3. **End-to-End Multi-Hop CaMeL Security:** Untrusted web ingestion stays quarantined in `agy-watcher.service` (`~/agy-scout-sandbox/`, IP-pinned SSRF + IPv6 6to4/Teredo/NAT64 blocks, `hook_scout_guard.py`). Interactive Alpha is hard-denied from reading `watchers/state/` and `watchers/ledger/`. All Stage-2 briefings, synthesis evaluations, and dry-run previews execute strictly **0-tool** (`AGY_WATCHER_BRIEFING=1`) with closed-world URL allowlisting across both push briefs and living reports.
4. **Conversational Control Plane with Unbound Planning Topics:** Scoping begins in an unbound `Plan: <title>` Forum Topic (`mission_id = NULL`). Alpha inspects existing missions, probes candidate URLs safely, proposes an ASCII DAG blueprint, runs optional 1-shot `dry-run` previews, and on confirmation either **binds & renames** the same topic in place (`editForumTopic`) for single-output graphs or spawns child Mission Topics and closes the Planning Topic for multi-output graphs.

### Non-Goals
- Autonomous external side effects (enrolling in classes, submitting web forms, purchasing, sending external emails). Watchers remain strictly **observe, deduplicate, synthesize, advise, and notify**.
- Heavy external orchestration infrastructure (no Redis, Celery, Kafka, or external vector DB). Built purely on Python 3.12 stdlib, JSONL/JSON/Markdown state, SQLite (WAL), `agy -p`, and `systemd`.

---

## 2. DAG Archetypes & User Journeys

### Core v2 DAG Archetypes (Used by `plan-research-dag`)
| Archetype | Topology | Use Case |
| --- | --- | --- |
| **Weekly Radar** | `N` silent `ledger_only` producers → `1` `cron` `synthesis` node | *"Every Sunday evening, brief me on releases & blog posts affecting my Linux home server."* |
| **Living Dossier** | Scouts + portal `http_diff` trackers → `1` `synthesis` node w/ living `reports/<id>.md` | *"Track local piano schools for a 6yo and keep a living shortlist, ruled-out list, and open questions."* |
| **Multi-Lens Split** | `1` broad `ledger_only` producer → `2+` parallel `synthesis` missions (separate topics/goals) | *"One ArXiv/HN feed feeding both an AI-Agent Architecture lens and a Home-Server Ops lens."* |
| **Signal → Personal Impact** | Release/policy feeds + user constraints (`decision_lens`) → actionable `on_upstream_delta` synthesis | *"Only alert me when a change breaks my setup or triggers a concrete decision."* |

*(Classic v1 single-node direct watchers — `notify.mode: "telegram"` on `rss`, `github_releases`, `http_diff`, or `web_scout` — remain first-class citizens for simple single-source alerts like waitlist sniping or single-repo release pings, alongside built-in `agy-health.service` for 0-LLM host monitoring & SQLite backups.)*

### End-to-End Scoping & Lifecycle Flow (Unbound Planning Topic)
1. **DM Entry:** User runs `/newwatch <title>` (0 LLM, 0 approval prompts) or describes a research goal in DM (Alpha calls `python3 -m server.watchers topic plan-create --title "..." --request "..."`). Bridge creates an unbound Forum Topic titled `Plan: <title>` (`bindings.mission_id = NULL`) and replies with a 1-tap deep link.
2. **Goal-First Decomposition:** Inside the Planning Topic (`[planning_topic: chat_id=... thread_id=...]`), Alpha inspects existing `watchers/missions/*.json` for reusable producers, probes candidate URLs via SSRF-safe `python3 -m server.watchers probe "<url>"` (returns structural metadata only, zero untrusted prose), and proposes an ASCII DAG blueprint (`[reuse]`, `[new ledger_only]`, `[new synthesis]`).
3. **Optional 1-Shot Dry-Run Preview:** Before activating, Alpha or the user can run `python3 -m server.watchers dry-run <synthesis_id>` (`POST /watcher/dry-run`). The bridge runs the exact **0-tool** synthesis prompt against the latest `<= 10` upstream ledger entries (or bounded live Tier-A sample), sanitizes URLs, and delivers a preview directly to the topic **without** mutating cursors, writing `reports/<id>.md`, or leaking raw untrusted content back into Alpha's stdout.
4. **Activation (Single-Output vs. Multi-Output):**
   - Alpha writes/validates silent `ledger_only` producers and output mission spec(s), then runs `python3 -m server.watchers validate-graph` (enforces acyclicity, depth `<= 3`, fan-in `<= 8`).
   - **1 user-facing output (+ 0..N silent producers):** Calls `topic bind` → atomically binds the current Planning Topic to `mission_id`, updates `notify.target`, and calls `editForumTopic("Watch: <title>")` in place (zero topic hopping).
   - **2+ user-facing outputs:** Calls `topic create` for each child Mission Topic, shares their deep links, and closes the Planning Topic via `topic plan-close`.
5. **In-Thread Evolution & Rewiring:** Later inside any Mission Topic, the user can refine `relevance_criteria`/`decision_lens`, add/remove upstream IDs in `config.sources`, backfill history via `/watch replay <source|all> <all|7d|30d|N>`, read the dossier via `/watch report`, inspect the live topology via `/watches graph`, or close/archive/delete (`topic archive` / `/watch delete [--force]`).

---

## 3. System Architecture & Three-Domain `systemd` Isolation

```mermaid
flowchart TB
    subgraph Ext["External World (Untrusted)"]
        WEB["RSS / Atom / GitHub / HTML / Open Web"]
    end

    subgraph AsyncWatcher["1. Untrusted Collectors & DAG Scheduler (agy-watcher.service + .timer + .path)"]
        RUNNER["runner.py (Topo-Ordered)\nTier-A (rss, github_releases, http_diff)\nTier-B (web_scout in ~/agy-scout-sandbox/)\nSynthesis Scheduler (interval / cron / on_upstream_delta)"]
        LEDGER[("watchers/ledger/<id>.jsonl\nAppend-Only, Monotonic seq, 0600\n(trust_level, event_kind)")]
        STATE[("watchers/state/<id>.state.json (cursors, seen_ids)\n& <id>.pending.json (untrusted queue)")]
    end

    subgraph Bridge["2. Trusted Control Plane & Evaluator (agy-telegram.service)"]
        ROUTER["BridgeRouter + DAG Engine\n(validate-graph, dry-run, replay,\n[upstream_health], /watches graph)"]
        ADAPTER["TelegramChannelAdapter\n(Plan Topics, editForumTopic,\nHTML / .md sendDocument)"]
        JUDGE["Ephemeral 0-Tool Judge / Synthesis\n(AGY_WATCHER_BRIEFING=1;\n--json-schema finish-only or 100% deny)"]
        SAN["Host Sanitizer\n(Closed-World URL Allowlist,\nSize Cap, 5-Version .history/)"]
        MISSIONS[("watchers/missions/*.json\n(RO to agy-watcher)")]
        REPORTS[("watchers/reports/<id>.md\n& .history/<id>/ (Vetted, 0600)")]
        TRIGGERS[("watchers/triggers/*.req")]
    end

    subgraph HealthUnit["3. Host Health & Backup (agy-health.service + .timer)"]
        HEALTH["health.py (0 LLM, no web)\nDisk %, service active, OAuth mtime,\ndaily online SQLite backup -> direct TelegramClient"]
    end

    WEB --> RUNNER
    RUNNER -->|append seq+1| LEDGER
    RUNNER <--> STATE
    RUNNER -->|read-only| MISSIONS
    RUNNER -->|unlink at intake| TRIGGERS
    RUNNER -->|"POST /watcher (watcher.token)\ndelta | synthesis_delta | expired | checkin | failure_*"| ROUTER
    ROUTER --> JUDGE
    JUDGE -->|structured JSON / brief| SAN
    SAN -->|atomic 0600 + .history/| REPORTS
    SAN -->|append synthesis_summary| LEDGER
    SAN -->|CoreDeliveryEvent| ADAPTER
    ROUTER <--> MISSIONS
    ROUTER -->|O_NOFOLLOW create| TRIGGERS
    HEALTH -->|Direct Bot API| ADAPTER
```

### Trust Boundary Matrix
| Store / Surface | Writer | Untrusted Content? | Interactive Alpha (`hook_approve.py`) | `agy-watcher.service` |
| --- | --- | --- | --- | --- |
| `watchers/missions/*.json` | Alpha (approval-gated) / Bridge | Trusted (user-approved spec) | **Allow** (workspace-scoped) | `ReadOnlyPaths` |
| `watchers/state/*` | `agy-watcher.service` | Tainted (`*.pending.json`) | **Hard-Deny** (`watchers/state`) | `ReadWritePaths` |
| `watchers/ledger/*.jsonl` | `agy-watcher.service` (producers) / Bridge (synthesis) | **Tainted** (external titles/summaries) | **Hard-Deny** (`watchers/ledger`) | `ReadWritePaths` (`0700` dir) |
| `watchers/reports/*.md`, `*.notes.md` & `.history/` | Bridge host code **only** (post-0-tool + URL-vetted) | Vetted data (never executable) | **Allow** (read-only via `view_file`) | `ReadOnlyPaths` (investigator context only; zero write access) |
| `agy-server/.env` & `data/` | Admin / `agy-telegram.service` | Secrets & SQLite DB | Protected by hooks/sandbox | `InaccessiblePaths` |

- `agy-watcher.service` reads only `watcher-ipc/watcher.env` (non-secret settings) and `watcher-ipc/watcher.token` (accepted **exclusively** on `POST /watcher`), and enforces kernel `IPAddressDeny` including RFC1918, CGNAT, link-local, multicast, ULA, NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), 6to4 (`2002::/16`), and Teredo (`2001::/32`).

---

## 4. Data Model, Schemas & Ledger Contract

### 4.1 Producer & Synthesis Mission Specs (`watchers/missions/<id>.json`)
All v1 mission specs (`schema_version: 1`) remain 100% valid (`notify.mode` defaults to `"telegram"`, `schedule.trigger` defaults to `"interval"`, `report.enabled` defaults to `false`).

**Supported `kind` values & minimum intervals:**
- `"rss"` (`>= 15m`): RSS 2.0 / Atom XML (`url`, optional `match_keywords`, `max_items`).
- `"github_releases"` (`>= 15m`): GitHub Releases API (`repo: "owner/name"`, `include_prereleases`, `max_items`). Rejects path-traversal segments in `repo`; ignores untrusted `api_base_url` in mission JSON.
- `"http_diff"` (`>= 15m`): Normalized visible-text webpage/JSON diff (`url`, optional `regex`, optional `ignore_regex` to strip noisy timestamps/counters/banners before hashing, optional `match_keywords`).
- `"web_scout"` (`>= 60m`): Quarantined open-web scout (`queries` 1–4 strings, `effort: "low"|"medium"|"high"`, `max_searches` default `5` cap `15`, `max_items`).
- `"synthesis"` (`>= 15m`): Multi-source DAG synthesis node subscribing to `1..8` upstream mission IDs (producers or upstream synthesis nodes, max DAG depth `3`).

**Synthesis Mission Schema (`schema_version: 2`):**
```json
{
  "schema_version": 2,
  "id": "home-server-upgrade-radar",
  "title": "Home Server Upgrade Radar",
  "status": "active",
  "kind": "synthesis",
  "schedule": {
    "trigger": "cron",
    "cron": "0 18 * * 0",
    "interval_minutes": 10080,
    "min_cooldown_minutes": 60
  },
  "config": {
    "sources": ["simon-willison-ai-agent", "astral-sh-uv", "claude-code-releases"],
    "effort": "medium",
    "bootstrap_lookback": "7d",
    "min_new_events": 1,
    "web_access": "search_and_fetch",
    "max_searches": 3,
    "max_fetches": 2,
    "max_items_per_source": 25,
    "max_total_items": 60,
    "analysis_goal": "Identify releases, security fixes, or agent workflow shifts that warrant upgrading our home server.",
    "decision_lens": "Highlight concrete breaking changes, security patches, or workflow improvements worth acting on this week.",
    "report": {
      "enabled": true,
      "max_chars": 24000,
      "sections": [
        "Current Snapshot / Shortlist",
        "Open Questions",
        "Ruled Out",
        "Recent Changelog"
      ]
    }
  },
  "relevance_criteria": "Only notify when a concrete upgrade, breaking change, or high-leverage capability appears.",
  "exclusions": ["minor patch releases without behavioral impact"],
  "notify": {
    "mode": "telegram",
    "priority": "normal",
    "quiet_hours": null,
    "target": { "chat_id": "-1001234567890", "thread_id": 742 }
  },
  "lifecycle": { "expires_at": null, "checkin_after_days": 30 }
}
```

**Trigger Modes (`schedule.trigger`):**
| Trigger | Semantics | Zero-Token Guarantee |
| --- | --- | --- |
| `"interval"` | Every `interval_minutes` (`>= 15`) | Skips LLM if no subscribed upstream has `seq > cursor_seq` (or total unseen `< min_new_events`) |
| `"cron"` | Stdlib 5-field wall-clock cron (`server/watchers/cron.py`) evaluated in `BRIDGE_TIMEZONE` | Runs only when cron slot is due **and** unseen delta meets `min_new_events` |
| `"on_upstream_delta"` | Wakes when any upstream appends new ledger entries, subject to `min_cooldown_minutes` (`>= 15`, default `30`) | Runs only on real upstream delta after cooldown & outside quiet hours |

**Canonical `status` Transitions & Forum Topic Sync:**
| Current `status` | Event | Next `status` | Side Effects |
| --- | --- | --- | --- |
| `scoping` | User/Alpha activates (valid runnable config) | `active` | Scheduled by runner |
| `scoping` | `/watch archive` or `topic archive` | `archived` | `closeForumTopic` |
| `scoping` | Telegram `forum_topic_closed` / `forum_topic_reopened` | `scoping` (unchanged) | Never auto-activates unconfigured drafts |
| `active` | `/watch pause` or Telegram `forum_topic_closed` | `paused` | Skipped by runner; retains state/cursors |
| `active` | `/watch archive`, `topic archive`, or `expires_at` reached | `archived` | `closeForumTopic` |
| `paused` / `archived` | `/watch resume`, `topic reopen`, or `forum_topic_reopened` (if runnable) | `active` | `reopenForumTopic` (for command/IPC) |
| `archived` | Telegram `forum_topic_closed` (echo) | `archived` (unchanged) | Preserves `archived` status |

### 4.2 Append-Only Per-Node Ledgers (`watchers/ledger/<id>.jsonl`)
Every producer (`telegram` **and** `ledger_only`) appends new deduplicated items to `watchers/ledger/<id>.jsonl`; `synthesis` nodes also append a compact `synthesis_summary` entry after successful delivery so 2-hop and 3-hop DAGs compose cleanly:

```json
{"seq":42,"ts":"2026-11-28T20:15:00Z","source_id":"astral-sh-uv","item_id":"sha256:9f82a1...","key":"uv-0-9-4","title":"astral-sh/uv 0.9.4","url":"https://github.com/astral-sh/uv/releases/tag/0.9.4","summary":"Added workspace lockfile pruning.","trust_level":"untrusted_external","event_kind":"item"}
```

- **Monotonic `seq` & Safe Compaction:** `next_seq` is tracked in `state/<id>.state.json` (recovering from `max(seq)+1`). When a ledger exceeds `MAX_LEDGER_LINES = 500` or `MAX_LEDGER_BYTES = 512 KiB`, host code atomically rewrites it keeping the newest window (`O_NOFOLLOW`, `0o600`, `fsync` + `os.replace`, `1 MiB` hard read cap). Because consumers store `cursor_seq` (never byte offsets), rotation never breaks any consumer.
- **Provenance Tags (v2.1):** Every entry carries `trust_level` (`"untrusted_external"` | `"trusted_user"`) and `event_kind` (`"item"` | `"synthesis_summary"` | `"action_result"`), defaulting safely to `"untrusted_external"` / `"item"` for legacy lines.
- **Independent Consumer Cursors & Bootstrap Lookback:** Each `synthesis` node stores `cursors: {<source_id>: <seq>}` in `state/<synth_id>.state.json`.
  - **Bootstrap:** `config.bootstrap_lookback` supports integer counts (default `10`, `0` = future-only), duration strings (`"7d"`, `"30d"`), or `"all"` (entire retained ledger window).
  - **Two-phase commit:** Cursors advance **only** after `POST /watcher` returns HTTP 200 with `status in ("delivered", "suppressed")`.
  - **On-demand Replay (`/watch replay [mission_id] <source_id|all> <all|7d|30d|N>`):** Rewinds one or all upstream cursors under `state/<id>.lock` and writes a trigger file (`watchers/triggers/<id>.req`) for immediate reprocessing without disturbing untouched upstream cursors.

---

## 5. Execution Engine, Living Reports & Signal Quality

### 5.1 Topological DAG Scheduling & Tier-Split Concurrency (`runner.py`, `graph.py`)
1. **Trigger Intake:** Unlinks all `watchers/triggers/*.req` at tick start (eliminating `DirectoryNotEmpty=` spin-loops).
2. **DAG Validation:** `validate_graph()` runs Kahn's topological sort, rejecting cycles and depth `> 3`.
3. **Wave Execution:**
   - **Producers (Depth 0):** Tier-A (`rss`, `github_releases`, `http_diff`) and Tier-B (`web_scout`) execute on separate bounded `ThreadPoolExecutor` pools (`WATCHER_MAX_CONCURRENT_FAST=4`, `WATCHER_MAX_CONCURRENT_SCOUTS=2`) with per-tick (`MAX_WEB_SCOUTS_PER_TICK=3`) and daily (`MAX_DAILY_WEB_SCOUTS=12`) budgets.
   - **Synthesis Waves (Depth 1 → 3):** Executed in topological order after upstream waves complete, so `on_upstream_delta` children can fire on the very same tick.
4. **Upstream Health & Staleness Propagation (`[upstream_health]` — v2.1):**
   - Before invoking a synthesis node, `runner.py` inspects each subscribed upstream's `state.json` and attaches structured `upstream_health` metadata (`OK`, `DEGRADED` when `consecutive_failures >= 1`, `STALE` when `last_run_at` exceeds `max(2 * interval, 24h)`, or `PAUSED`/`ARCHIVED`).
   - Bridge renders `[upstream_health]` into the synthesis prompt so the brief and living report explicitly flag stale/degraded feeds rather than presenting silent gaps as "no news."

### 5.2 Living Markdown Reports (`<id>.md`), Continuity Epitaphs (`<id>.notes.md`), & Rolling History
- **Bounded Full-Report Rewrite & Free-Form Agent Epitaph via Structured JSON (`--json-schema`):**
  - Host reads the existing vetted `watchers/reports/<id>.md` (capped at `report.max_chars`, default `24,000`, hard cap `32,000`), the prior agent-to-future-self continuity epitaph `watchers/reports/<id>.notes.md` (`<= 4,000` chars), optional quarantined `research_context` (when `web_access != "none"`), and newly arrived upstream ledger deltas since `cursor_seq`.
  - Runs an ephemeral **0-tool** `agy -p --json-schema <SYNTHESIS_OUTPUT_SCHEMA>` turn (`AGY_WATCHER_BRIEFING=1`) with distinct random-nonce `<untrusted_ledger_{nonce}>`, `<prior_report_{nonce}>`, `<prior_note_{nonce}>`, and `<research_context_{nonce}>` blocks.
  - Model outputs strict JSON: `{status: "updated"|"no_alert", brief_md, updated_report_md, report_changed, working_note_md}`.
  - **Continuity epitaph (`working_note_md` → `<id>.notes.md`):** Free-form handoff note from this cycle to the next cycle (evolving hunches, weak signals not yet worth alerting, open questions, dead ends) with zero rigid hardcoded domain template — persisted **even on `status == "no_alert"` cycles** so multi-week weak signals accumulate without spamming Telegram.
  - Prompt instructs multi-source corroboration, adherence to `decision_lens`, and organizing the living dossier cleanly for the mission's goal (honoring custom `report.sections` when provided).
- **Host Verification & 5-Version Rolling Snapshots:**
  - Computes closed-world `allowed_urls = urls_in_new_ledger_deltas ∪ urls_already_vetted_in_prior_report_and_notes ∪ verified_research_urls` (ignoring `research_context` completely when authoritative `config.web_access == "none"`).
  - Runs `sanitize_stage2_links()` over `brief_md`, `updated_report_md`, and `working_note_md` (stripping any non-allowlisted `http(s)` URL, `tg://`, `ton://`, `mailto:`, or schemeless `t.me/` links).
  - Before overwriting `watchers/reports/<id>.md` (`0o600`, `O_NOFOLLOW`, `fsync` + `os.replace`), copies the previous report into `watchers/reports/.history/<id>/<timestamp>.md` and retains the newest **5** snapshots (`MAX_REPORT_HISTORY_VERSIONS = 5`).

### 5.2b Quarantined Research Investigator & Closed-World URL Fetch Gate (`config.web_access`)
Per-mission `config.web_access` controls whether background synthesis can investigate beyond upstream snippets:
- **`"none"` (default):** Pure 0-tool synthesis over upstream ledgers + living report/epitaph (ideal for private/sensitive goals).
- **`"search_only"` (`max_searches: 0..5`, default `3`):** Before posting `synthesis_delta`, `runner.py` runs `investigate_synthesis_deltas()` inside the zero-secret `agy-watcher.service` sandbox (`~/agy-scout-sandbox/`, `hook_scout_guard.py`: `search_web` + `finish` only) and extracts verbatim `search_web` URLs from `transcript_full.jsonl` before pruning.
- **`"search_and_fetch"` (`max_fetches: 0..4`, default `2`):** In addition to `search_web`, the investigator may request `urls_to_fetch`. Pure trusted Python (`fetch_closed_world_docs()` in `server/watchers/collectors.py`) enforces the **Closed-World URL Fetch Gate**: it fetches a URL via IP-pinned `ssrf.py` (HTML stripped to clean text, `<= 10 KiB`/doc) **only if the URL matches verbatim** an entry in `ledger_urls ∪ prior_report/note_urls ∪ search_web_urls` — blocking arbitrary/fabricated exfiltration URLs completely while letting synthesis read full blog posts, docs, and specs.

### 5.2c Interactive ↔ Background Continuity
- **Per-turn `[mission_card]`:** Every interactive Telegram turn in a bound Mission Topic injects a compact `[mission_card: spec=... | report=... | notes=... | web_access=... | goal=... | lens=...]` header so Alpha stays grounded in authoritative mission specs without extra tool calls.
- **One-shot Recent-Brief Catch-Up:** Before logging an inbound user message, `BridgeRouter` queries `message_log` (`get_recent_watcher_briefs_since_last_inbound`) for delivered `watcher_brief`/`watcher_synthesis` messages posted since the previous interactive user turn (capped at latest `5` briefs / `<= 4,000` chars) and attaches them once in `<recent_briefs_{nonce}>`.
- **Telegram Swipe-Reply (`reply_to_message`):** Replying directly to any earlier alert or message forwards its text safely in `<quoted_reply_{nonce}>`.

### 5.3 Stage 1A (IP-Pinned SSRF) & Stage 1B (Quarantined `web_scout`)
- **SSRF Protection (`server/watchers/ssrf.py`):** Allows `http`/`https` only (no userinfo), resolves DNS, unwraps `ipv4_mapped`, requires `ip.is_global`, rejects private/loopback/link-local/multicast/reserved/unspecified/NAT64/6to4/Teredo, **pins the validated IP** in custom `HTTPConnection`/`HTTPSConnection` preserving `Host` & TLS SNI, manually validates every redirect hop (max 5), enforces overall wall-clock fetch deadlines (`20s`–`30s`) and `2 MiB` body caps, and uses `ETag` / `Last-Modified` 304 caching.
- **Quarantined `web_scout`:** Runs `agy -p` in read-only `~/agy-scout-sandbox/` with `--output-format stream-json` progress-based idle timeouts (`120s`/`180s`/`240s` by `effort`, `900s` ceiling), `--settings` lock, `--json-schema`, and `hook_scout_guard.py` (allowing **only** `search_web` & `finish` and enforcing a **fail-closed** `max_searches` counter file without `O_CREAT`). Ephemeral brain directories are pruned immediately.

### 5.4 Stage-2 & Synthesis 0-Tool Lockout (`server/hook_approve.py`)
- Whenever `AGY_WATCHER_BRIEFING=1` is set, `hook_approve.py` evaluates the lockout **first** (before `AGY_BRIDGE_ORIGIN` and read-only allowlists):
  - Hard-denies **100% of real tools** (shell, file reads/writes, web search, MCP, subagents).
  - Permits **only** the synthetic `finish` tool required by `agy --json-schema` structured output (verified live against the real `agy` CLI binary in Tier 2 E2E!), and denies even `finish` when `AGY_WATCHER_BRIEFING_NO_FINISH=1` is set for plain-text Stage-2/recovery turns.
- Stage-2 concurrency is bounded by a shutdown-aware semaphore (`STAGE2_MAX_CONCURRENT = 2`), with active subprocesses registered for immediate process-group termination on `SIGTERM`.

---

## 6. Telegram UX, IPC Surface & Split Alpha Skills

### 6.1 Bridge IPC Endpoints (`server/bot.py`)
| Endpoint | Auth Token | Purpose |
| --- | --- | --- |
| `POST /watcher` | `watcher.token` (or `ipc.token` in tests) | Delivery of `delta`, `synthesis_delta`, `expired`, `checkin`, `failure_alert`, `failure_recovered` |
| `POST /watcher/topic` | `ipc.token` | `action: "plan_create" | "bind" | "plan_close" | "plan_delete" | "create" | "archive" | "reopen" | "delete"` (`bind` automatically sends the focused mission DAG PNG unless `no_graph: true`) |
| `POST /watcher/dry-run` | `ipc.token` | CaMeL-safe 1-shot 0-tool synthesis preview (posts preview directly to topic; returns metadata only to stdout by default; zero cursor/report mutations) |
| `POST /watcher/graph-preview` | `ipc.token` | Renders a Graphviz PNG (`dot -Tpng`, `shell=False`, 5s timeout) of a proposed Planning Blueprint (`spec`), a single mission's focused dependency subgraph (`mission_id`, incl. `scoping` drafts), or the full live DAG and sends via Telegram `sendPhoto` |

### 6.2 Zero-LLM Telegram Slash Commands
- `/newwatch <title>` — Creates an Unbound Planning Topic (`Plan: <title>`) and replies with its deep link.
- `/watches` — Lists all missions (`id`, `status`, `kind`, `notify.mode`, cadence, last/next run, pending/error status).
- `/watches graph [ascii]` — Renders the full live DAG as a color-coded Graphviz PNG (`sendPhoto`, falling back to ASCII automatically if `dot` is absent; `/watches graph ascii` prints copy-pasteable text).
- `/watch graph [id] [ascii]` — Renders the focused dependency subgraph for a single mission (its transitive upstreams + downstreams, excluding unrelated sibling consumers) as a Graphviz PNG (0 LLM tokens; `[id]` optional inside a Mission Topic).
- `/watch status [id]` — Detailed mission metadata, upstream health, cursors, criteria/exclusions, and living-report status.
- `/watch report [id]` — Delivers `watchers/reports/<id>.md` (inline if `<= 3,500` chars; `.md` `sendDocument` if longer).
- `/watch replay [mission_id] <source_id|all> <all|7d|30d|N>` — Rewinds cursor(s) and triggers immediate re-synthesis.
- `/watch pause|resume|run|archive [id]` — Lifecycle control (`[id]` optional inside a Mission Topic).
- `/watch delete [--force] [--keep-upstreams] [id]` — Works inside both bound Mission Topics and unbound `Plan:` topics (permanently deletes unbound `Plan:` topics via `deleteForumTopic` + DB cleanup). For bound missions, refuses deletion if active/paused downstream `synthesis` nodes depend on `[id]` unless `--force` is passed; cleans up mission JSON, state/pending/lock, ledger, living report, `.notes.md`, `.history/<id>/`, SQLite bindings, and Telegram topic; deterministically cascade-GCs any upstream hidden (`notify.mode == "ledger_only"`, `notify.target == null`, no active SQLite UI binding) dependencies whose remaining non-archived (`active`/`paused`/`scoping`) dependent reference count drops to `0` (while preserving shared and user-facing `telegram` upstreams; opt out with `--keep-upstreams`); routes `[Watch Deleted]` / `[Plan Deleted]` confirmation to DM.

### 6.3 Split Alpha Skills (`alpha-workspace/.agents/skills/`)
Legacy `watch-missions/` has been retired and replaced with two focused skills:
1. **`plan-research-dag/SKILL.md`** (*Creation & Scoping*): DM handoff via `topic plan-create`; inside Planning Topic (Turn 1 receives `[existing_missions: ...]`), inspects existing missions to reuse producers, probes URLs safely, previews drafted `scoping` JSONs deterministically via `validate-graph --preview-thread-id <tid> --mission <id>` (zero duplicate `--spec` JSON; CJK font fallback `"WenQuanYi Zen Hei,DejaVu Sans"`), runs optional `dry-run` preview, activates via `topic bind` (which automatically uploads the active mission's Graphviz PNG) or `topic create` + `topic plan-close` (2+ outputs), or permanently deletes cancelled planning topics via `topic plan-delete`.
2. **`manage-missions/SKILL.md`** (*Ongoing Operations*): In-thread refinement of criteria/lenses/schedules, live DAG rewiring (`config.sources` + `validate-graph --preview-thread-id` + `/watch replay`), viewing vetted `watchers/reports/<id>.md`, and lifecycle actions (`topic archive`, `topic reopen`, `topic delete [--keep-upstreams]`, `topic plan-delete`).

---

## 7. Verification Status (Deployed & Passing on `agy-staging`)

- **Unit & Security Tests (`tests/test_watchers.py` — 28 tests, `tests/test_bridge.py` — 23 tests):** SSRF (IPv4/IPv6/NAT64/6to4/Teredo/redirects), `http_diff` + `ignore_regex`, ledgers (`trust_level`/`event_kind`/compaction), 5-field cron, Kahn topo-sort/cycle/depth, `hook_scout_guard` fail-closed budget, `hook_approve` CaMeL ledger/state deny + `finish` carve-out + low-friction read-only/UI/`--help` allowlist, local Markdown image `sendPhoto` containment, Turn-1 `[existing_missions]` context, Graphviz DOT/PNG preview + focused mission subgraph extraction + `scoping` draft styling + auto-graph on `topic bind`, `topic plan-delete`, deterministic reference-counted orphan-GC (`--keep-upstreams`), 2-file SSoT (`<id>.json` + `<id>.md` bilingual charter parser/validator/prompts/cleanup), living report `.history/`, `[upstream_health]`, `decision_lens`, `min_new_events`, `7d`/`30d` replay, dry-run, v2.2 epitaph persistence (`no_alert`), Closed-World URL Fetch Gate, transcript `search_web` URL extraction, DB recent-brief catch-up, host health + SQLite backup.
- **Tier 1 Full-Process POSIX E2E (`tests/test_e2e_stress.py` — `test_01`–`test_09`):**
  - `test_01`–`test_05`: Full lifecycle (incl. local Markdown PNG auto-`sendPhoto` & zero-prompt `validate-graph`), 10-topic burst stress, fault injection, `SIGKILL` crash recovery, multimodal attachments.
  - `test_06`: 25-mission concurrent watcher stress + quiet-hours hold/flush + `NO_ALERT` + `SIGTERM` during Stage-2.
  - `test_07`: Unbound Planning Topic → zero-LLM `/watch delete` on unbound `Plan:` topic → single-output `bind`/`editForumTopic` auto-uploading focused DAG PNG → 2-hop/3-hop synthesis → living report Week 1→2 evolution & URL-injection rejection → `dry-run` → `validate-graph --preview-thread-id` → `/watches graph` & `/watch graph` PNG + ASCII, `/watch report`, `/watch replay`, dependent-guarded `/watch delete`.
  - `test_08`: Multi-output Planning Topic fan-out (`plan_close`), Multi-Lens Split with `[upstream_health]` `DEGRADED` propagation, long report `.md` `sendDocument`, live rewiring + targeted `7d` replay, `forum_topic_closed`/`reopened` pause/resume, deterministic reference-counted orphan-GC on delete, `.history/` cleanup + in-topic delete DM fallback.
  - `test_09`: v2.2 Research Agent E2E (`no_alert` epitaph persistence, `web_access: "search_and_fetch"` quarantined investigator + Closed-World URL Fetch Gate blocking `/steal` exfil while fetching full blog post & `search_web` spec, `[mission_card]` + one-shot `<recent_briefs>` catch-up + Telegram swipe-reply `<quoted_reply>`, `.notes.md` + sole hidden producer orphan-GC on delete).
- **Tier 2 Real-`agy` CLI E2E (`tests/test_e2e_live_agy.py` — 2/2 passing):** Verifies the real `agy` CLI binary with `--json-schema` + `AGY_WATCHER_BRIEFING=1` (`finish` only) across `/watcher/dry-run` (0 files written) and `/watcher` `synthesis_delta` (living report persisted on disk + verbatim URL + Telegram brief delivered).
- **Tier 3 LLM-in-the-Loop DAG Qualification (`tests/test_qual_llm_dag.py` — 6/6 passing, opt-in via `RUN_QUAL_LLM_E2E=1`):** Exercises real `agy` reasoning over controlled mock feeds/HTML + live `web_scout` + real interactive Alpha across Q1 (NL filtering & exclusions), Q2 (multi-week epitaph + living report + interactive continuity), Q3 (Multi-Lens Split + Closed-World URL Fetch extracting hidden full-page `47ms` metric + prompt-injection resistance), Q4 (live 2-hop quarantined `web_scout` → same-tick synthesis), Q5 (full conversational Alpha lifecycle: pre-seeded reused `telegram` producer → DM `plan-create` → low-friction `graph-preview` PNG & `validate-graph` + activation & `bind` → multi-round execution → live Alpha rewiring adding a 2nd silent producer → continued execution → single-command `topic delete` via Alpha verifying deterministic orphan-GC auto-deletes both silent producers while preserving the reused user-facing producer), and Q6 (unstarted `Plan:` topic permanent deletion via Alpha `topic plan-delete` with 1 approval + disk-backed `validate-graph --preview-thread-id` draft preview + automatic PNG upload on `topic bind` + 0-LLM `/watch graph` & `/watch delete` orphan-GC).
- **Real `systemd` Sandbox Smoke Test:** Verified `sudo systemctl start agy-watcher.service` completes cleanly (`exit 0`) under `ProtectSystem=strict`, `ReadWritePaths` (`state`, `triggers`, `ledger`), `InaccessiblePaths`, and `IPAddressDeny`.
