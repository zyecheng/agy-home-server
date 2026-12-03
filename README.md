<!-- Copyright (c) 2026 zyecheng | SPDX-License-Identifier: BSD-3-Clause -->

# Antigravity 24/7 Home AI Server (`agy-home-server`)

> [!NOTE]
> **Personal Hobby Project:** This repository is a personal hobby project built specifically for the author's own home-server setup and autonomous research/monitoring workflows. It is shared publicly as-is under the [BSD-3-Clause license](LICENSE) for reference and inspiration rather than as a turnkey general-purpose product.

Staging (VirtualBox Ubuntu 24.04 LTS) and deployment scaffolding for **Autonomous Missions (v3)** — an OS-isolated, Git-audited microkernel powered by the **Antigravity CLI (`agy --sandbox`)**, built on zero-dependency Python 3.12 stdlib + SQLite (WAL) and hardened `systemd` services.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full v3 architecture, security boundaries, 3-repo Git scrutiny model, and milestone roadmap. *(The legacy v2.2 baseline remains preserved on the `main` branch at `28e3a9a`.)*

## Highlights (v3)

- **Self-Contained Missions (`~/missions/<id>/`):** Each mission owns an immutable host config (`mission.json`) and three sibling Git repos (`workspace/`, `state/`, `output/`). Each mission independently defines its own input sources (`workspace/sources.md`) and optional 0-LLM pre-check (`workspace/scripts/check_due.py|sh`) — no central host dependency graph.
- **Disposable OS Isolation (`agy --sandbox`):** Runs vanilla `agy --sandbox` over ephemeral `/tmp` shallow clones with Linux mount-namespace `permissions.deny` masking of host secrets (`data/`, `.env`, `~/.ssh`), non-allowed sibling missions, and concurrent runs, plus network isolation (`public_only` vs. `private_none`) and a unified fail-closed `PreToolUse` hook (`server/hooks/hook_approve.py`).
- **Two-Stage Commit Scrutinizer & PR Gate:** Host extracts clean working-tree diffs without ever invoking `git` on untrusted sandbox clones. Stage A enforces deterministic safety checks; Stage B runs a 0-tool adversarial diff audit (`AGY_WATCHER_BRIEFING=1`). `workspace/` edits always require human `[Merge]` / `[Discard]` approval.
- **On-Failure Overseer:** Timeouts and failures preserve run artifacts (`data/failed_runs/`) and invoke a read-only Overseer `agy` turn to diagnose root cause and recommend concrete fixes.
- **Headless Control Plane & Dual-Mode Authoring Skill:** Localhost HTTP/JSON + SSE API (`127.0.0.1:8765`, supporting `X-Bridge-Token` and `Tailscale-User-Login`), CLI (`python3 -m server.cli`), shared inherited rules (`~/missions/GEMINI.md`), and a global dual-mode `create-mission` skill (guided creation + retrospective audit).
- **3-Tier Automated Verification:** Fast offline subsystem unit/contract tests (Tier 1), live `agy --sandbox` adversarial security & `systemd` daemon/overseer E2E tests (Tier 2), and live user-journey qualification tests (Tier 3).

## Quick Commands (Windows PowerShell)

```powershell
# SSH into staging VM (configured in ~/.ssh/config)
ssh agy-staging

# Start / stop staging VM cleanly
powershell -ExecutionPolicy Bypass -File .\.agents\skills\staging-vm\scripts\vm.ps1 start

# Deploy v3 from Windows to staging VM (or swap to target host)
powershell -ExecutionPolicy Bypass -File .\scripts\deploy.ps1 -TargetHost agy-staging

# Or deploy directly on a Linux home server from a separate dev checkout
# ./scripts/deploy-local.sh --service-user agy-prod

# Check service status & health
ssh agy-staging "systemctl status agy-telegram.service --no-pager && curl -fsS http://127.0.0.1:8765/health"

# Tier 1: Fast offline unit & contract tests (0 LLM)
ssh agy-staging "cd ~/agy-server && python3 -m unittest discover -s tests -v"

# Tier 2: Live `agy --sandbox` security breakout & daemon/overseer E2E
ssh agy-staging "cd ~/agy-server && RUN_LIVE_AGY_E2E=1 python3 -m unittest tests.test_live_sandbox_v3 tests.test_e2e_sandbox_security tests.test_e2e_daemon_overseer -v"

# Tier 3: Live user-journey qualification suite (add KEEP_QUAL_TRANSCRIPTS=1 to retain worker brains)
ssh agy-staging "cd ~/agy-server && RUN_QUAL_TESTS=1 python3 -m unittest tests.test_qual_user_journeys -v"
```

## Notes for Windows Host (VirtualBox + WHPX/Hyper-V)

- `scripts/setup-vm.ps1` uses `1 vCPU` by default when Windows Hyper-V / Memory Integrity forces VirtualBox into WHPX (NEM) fallback mode, avoiding a Linux 6.8 multi-vCPU SMP spinlock on boot.
- Always take **cold** snapshots (after `sudo poweroff`) rather than `--live` snapshots under WHPX NEM.

## License

Licensed under the [BSD 3-Clause License](LICENSE).
