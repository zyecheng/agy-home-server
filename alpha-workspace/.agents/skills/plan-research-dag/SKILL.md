---
name: plan-research-dag
description: Scope and launch new long-term watch missions, silent ledger_only producers, and multi-source synthesis DAGs with living reports via Unbound Planning Topics and dry-run previews.
---

<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Plan Research & Synthesis DAG Skill

**Authoritative 2-file SSoT paths & CaMeL rules:**
- **Parameters SSoT:** `watchers/missions/<id>.json` (under `~/alpha-assistant/`) holds structured runtime parameters (`status`, `kind`, `schedule`, `config`, `notify`, `lifecycle`).
- **Charter / Rules SSoT:** For every `synthesis`, `web_scout`, or user-facing `telegram` mission, ALSO write a clean human-readable `watchers/missions/<id>.md` using canonical English `##` headings (`## Goal`, `## Relevance Criteria`, optional `## Exclusions`, `## Environment & Constraints`, `## Decision Lens & Output` [include explicit output language!], and `## Ledger Output` when `emit_to_ledger: true`) with body prose in the user's language. Silent Tier-A `ledger_only` producers (`rss`/`github_releases`/`http_diff`) stay JSON-only (no `.md` needed).
- Check `[existing_missions: ...]` in Turn 1 first and use `read_file`/`list_dir` (never shell `ls`) to inspect specific mission specs; do **NOT** scan `/home/agy/agy-server/`.
- **CaMeL hygiene:** NEVER run `curl`, `wget`, or raw HTTP fetches against external sites, and NEVER read `watchers/ledger/` or `watchers/state/*.pending.json`. Always probe candidate URLs with `PYTHONPATH=/home/agy/agy-server python3 -m server.watchers probe "<url>"`.
- **Keep scoping fast & low-friction:** Do not run `--help` or raw `dot` commands manually — use the exact `probe`, `graph-preview`, `dry-run`, and `validate-graph` commands below (they are pre-approved single commands).

## 1. 1:1 DM Handoff (Unbound Planning Topic)
When the user asks in **1:1 DM** to start monitoring, researching, or synthesizing something new:
- Run **ONLY** `plan-create` and stop:
  ```bash
  PYTHONPATH=/home/agy/agy-server python3 -m server.watchers topic plan-create \
    --title "<concise goal title>" \
    --request "<user's original goal>" \
    --questions "<2-3 high-leverage clarifying questions if ambiguous, else empty>"
  ```
- Share the returned `deep_link` and invite the user to continue inside that `Plan: ...` topic. Do **NOT** probe URLs, edit mission files, or activate from DM (unless `deep_link` is empty because `WATCHER_FORUM_CHAT_ID` is unset).

## 2. Goal-First DAG Blueprint (Inside `[planning_topic: chat_id=... | thread_id=...]`)
1. **Reuse first:** Inspect existing `watchers/missions/` to reuse active producers whenever they already cover part of the goal.
2. **Lightest Tier-A collector:** For any new source, find the official GitHub repo, RSS/Atom feed, or direct URL via `search_web`, then run `probe "<url>"` (`github_releases` → `rss` → `http_diff` [add optional `config.ignore_regex` for noisy timestamps/counters] → `web_scout` only if JS-rendered/blocked/open-web).
3. **Propose a visual DAG blueprint** matching one of 4 archetypes:
   - **Weekly Radar:** `N` silent `ledger_only` producers → 1 `cron`/`interval` `synthesis` digest.
   - **Living Dossier:** producers/scouts → 1 `synthesis` with `config.report.enabled: true` (`watchers/reports/<id>.md`).
   - **Multi-Lens Split:** 1 shared `ledger_only` producer → 2+ `synthesis` missions with distinct `config.decision_lens` (role + decision question) & topics.
   - **Signal → Personal Impact:** release/policy feeds → `on_upstream_delta` synthesis (optional `config.min_new_events`) evaluated against user constraints.
   *(Silent producers set `notify.mode: "ledger_only"`, `notify.target: null` — they need NO Telegram Topic. Synthesis nodes can set `config.bootstrap_lookback` to `10`, `"7d"`, `"30d"`, `"all"`, or `0`, and `config.web_access` to `"none"` [strict 0-tool for private/sensitive goals], `"search_only"` [sandboxed `search_web`, `max_searches` 1..5], or `"search_and_fetch"` [adds Closed-World URL fetching of full blog posts/docs, `max_fetches` 1..4].)*
   - **Show a visual Graphviz PNG before asking to activate:**
     - **Preferred (zero duplicate JSON):** Write the proposed new nodes as `status: "scoping"` JSON files under `watchers/missions/`, then run:
       ```bash
       PYTHONPATH=/home/agy/agy-server python3 -m server.watchers validate-graph --preview-thread-id <tid> --mission <synth_id>
       ```
       This validates the graph AND deterministically uploads a color-coded PNG showing reused active feeds + drafted (`scoping`) nodes directly from disk.
     - **Brainstorming alternative (before writing files):** Send a quick blueprint PNG with `graph-preview`:
       ```bash
       PYTHONPATH=/home/agy/agy-server python3 -m server.watchers graph-preview --thread-id <tid> \
         --spec '{"title":"<Goal Title>","nodes":[{"id":"<src>","kind":"rss","schedule":"6h","role":"reuse"},{"id":"<new_src>","kind":"github_releases","schedule":"1d","role":"new_silent"},{"id":"<synth>","kind":"synthesis","schedule":"Sun 18:00","role":"new_synthesis","web_access":"search_and_fetch","report":true,"sources":["<src>","<new_src>"]}]}'
       ```
4. **Optional 1-shot dry-run preview:** For a `synthesis` mission over existing ledgers, write the `scoping` spec and preview before activating (0 cursor/report mutations):
   ```bash
   PYTHONPATH=/home/agy/agy-server python3 -m server.watchers dry-run <synth_id> --thread-id <tid>
   ```

## 3. Activate, Bind, or Cancel
After user confirmation:
1. Set all silent `ledger_only` producers and user-facing mission JSONs to `status: "active"`, then validate the whole graph:
   ```bash
   PYTHONPATH=/home/agy/agy-server python3 -m server.watchers validate-graph
   ```
2. **1 user-facing mission (+ 0..N silent producers):** Bind *this* Planning Topic in place (renames to `Watch: ...` AND **automatically uploads the active mission's Graphviz DAG PNG** — no separate `graph-preview` call needed!):
   ```bash
   PYTHONPATH=/home/agy/agy-server python3 -m server.watchers topic bind --id <mission_id> --thread-id <tid>
   ```
3. **2+ user-facing missions:** Create a child topic for each via `topic create --title ... --kind synthesis` (then update its JSON spec & `validate-graph`), and close this Planning Topic with the child deep links:
   ```bash
   PYTHONPATH=/home/agy/agy-server python3 -m server.watchers topic plan-close --thread-id <tid> --summary "<links>"
   ```
4. **Cancel / delete an unstarted Planning Topic:** Permanently delete the Telegram topic and DB binding (and remove any `scoping` draft JSONs if written):
   ```bash
   PYTHONPATH=/home/agy/agy-server python3 -m server.watchers topic plan-delete --thread-id <tid>
   ```
