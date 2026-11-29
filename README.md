<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Antigravity 24/7 Home AI Server (`agy-home-server`)

> [!NOTE]
> **Personal Hobby Project:** This repository is a personal hobby project built specifically for the author's own home-server setup, workflow, and bilingual assistant persona (**Alpha**). It is shared publicly as-is under the [BSD-3-Clause license](LICENSE) for reference and inspiration rather than as a turnkey general-purpose product. Expect opinionated paths, Windows-host staging scripts, and hardware assumptions tailored to the author's environment.

Staging (VirtualBox Ubuntu 24.04 LTS) and deployment scaffolding for a **24/7 personal incremental research & synthesis DAG kernel** powered by the **Antigravity CLI (`agy`)**, built on zero-dependency Python 3.12 stdlib + SQLite (WAL) and hardened `systemd` services, with **Telegram** (`server/channels/telegram_adapter.py`) and **SSH** (`alpha-ssh`) as its first pluggable UI adapters.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full system architecture, threat boundaries, and deployment details, and [docs/WATCHER_DESIGN.md](docs/WATCHER_DESIGN.md) for the v2.1 Research & Synthesis DAG kernel specification.

## Highlights

- **Incremental Research & Synthesis DAG Kernel (v2.2):** Combines deterministic Tier-A producers (`rss`, `github_releases`, `http_diff`) and quarantined open-web scouts (`web_scout`) writing to bounded append-only ledgers (`watchers/ledger/<id>.jsonl`) with downstream multi-source `synthesis` nodes (`interval`, 5-field `cron`, or `on_upstream_delta` triggers), independent cursors, overridable history replay (`/watch replay`), living Markdown reports (`watchers/reports/<id>.md`), free-form agent continuity epitaphs (`<id>.notes.md`), and optional quarantined web investigation (`web_access: "none" | "search_only" | "search_and_fetch"` with a Closed-World URL Fetch Gate).
- **End-to-End Multi-Hop CaMeL Isolation:** Quarantined Stage-1 scouts (`hook_scout_guard.py`), hard-denied raw cache/ledger reads in `hook_approve.py`, strictly 0-tool Stage-2 & synthesis turns (`AGY_WATCHER_BRIEFING=1`), and closed-world host URL sanitization across both push briefs and living reports.
- **Unbound Planning Topics & Thin UI Adapter Seam:** Goal-first DAG scoping starts in an unbound `Plan: <title>` topic (`mission_id = NULL`) with 1-shot `dry-run` previews, then either binds/renames in place (`editForumTopic`) or fans out child Mission Topics while silent `ledger_only` producers run headless with zero topic clutter.
- **Telegram DM, Forum Topics & Interactive `PreToolUse` Approvals:** Maps DM and Forum Topics to isolated SQLite (WAL) `agy` conversations, gates non-read-only tools via fail-closed Telegram `[Approve]` / `[Deny]` inline buttons (single-use cryptographic nonces, 120s TTL), and supports `/watches graph`, `/watch report`, `/watch replay`, and dependent-guarded `/watch delete`.
- **SSH ↔ Telegram Sync & Mobile-Friendly Rendering:** Mirrors interactive SSH sessions (`alpha-ssh`) silently via `PreInvocation`/`Stop` hooks (`full` | `replies_only` | `muted`), converts Markdown replies (`<= 3,500` chars) to Telegram HTML with plain-text fallback, and uploads longer replies/reports as `.md` files.
- **24/7 Resilience & Automated Testing:** `systemd` `Type=notify` watchdog (`WatchdogSec=120`), startup transcript reconciliation, SSRF + IPv6 6to4/Teredo/NAT64 + wall-clock timeout guards, authenticated loopback IPC, 55 Tier 1 unit + full-process Linux E2E/stress/chaos/DAG tests, 2 opt-in Tier 2 live-`agy` CLI E2E suites, and 5 opt-in Tier 3 LLM-in-the-loop DAG qualification scenarios.

## Quick Commands (Windows PowerShell)

```powershell
# SSH into staging VM (configured in ~/.ssh/config)
ssh agy-staging

# Deploy latest repo from Windows to staging VM (or swap to target host)
powershell -ExecutionPolicy Bypass -File .\scripts\deploy.ps1 -TargetHost agy-staging

# Or deploy directly on the Linux home server from a separate dev checkout (runs Tier 1 tests first)
# ./scripts/deploy-local.sh --service-user agy-prod

# Check service status & logs
ssh agy-staging "systemctl status agy-telegram.service --no-pager && journalctl -u agy-telegram.service -n 30 --no-pager"

# Run offline Unit + Tier 1 E2E / Stress / Chaos tests on the server
ssh agy-staging "cd ~/agy-server && python3 -m unittest discover -s tests -v"

# Snapshot / rollback staging VM
& "C:\Program Files\Oracle\VirtualBox\VBoxManage.exe" snapshot agy-staging list
& "C:\Program Files\Oracle\VirtualBox\VBoxManage.exe" controlvm agy-staging acpipowerbutton
& "C:\Program Files\Oracle\VirtualBox\VBoxManage.exe" snapshot agy-staging restore clean-base
& "C:\Program Files\Oracle\VirtualBox\VBoxManage.exe" startvm agy-staging --type headless
```

## Enabling the Telegram Bot

1. Create a bot with `@BotFather` on Telegram and copy the token.
2. Create `/home/agy/agy-server/.env` on the server (using `.env.example` as a template) or use `scripts/set-bot-token.ps1`:
   ```bash
   cp ~/agy-server/.env.example ~/agy-server/.env
   chmod 600 ~/agy-server/.env
   nano ~/agy-server/.env
   sudo systemctl restart agy-telegram.service
   ```

## Notes for Windows Host (VirtualBox + WHPX/Hyper-V)

- `scripts/setup-vm.ps1` uses `1 vCPU` by default when Windows Hyper-V / Memory Integrity forces VirtualBox into WHPX (NEM) fallback mode, avoiding a Linux 6.8 multi-vCPU SMP spinlock on boot.
- Always take **cold** snapshots (after `sudo poweroff`) rather than `--live` snapshots under WHPX NEM.

## License

Licensed under the [BSD 3-Clause License](LICENSE).
