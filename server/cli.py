# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Mission Control v3 CLI & daemon entry point (`python3 -m server.cli`)."""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import signal
import socket
import sys
import threading
from pathlib import Path
from typing import Any

from .core.api import CoreApiServer
from .core.config import ServerConfig, resolve_env_file
from .core.db import MissionStore
from .core.missions import (
    MissionValidationError,
    init_mission,
    list_missions,
    load_mission,
)
from .core.scheduler import MissionScheduler
from .ui.telegram import TelegramAdapter
from .utils.agy_runner import AgyRunner

log = logging.getLogger("agy-missions.cli")


def _sd_notify(message: str) -> bool:
    """Send systemd sd_notify datagram if NOTIFY_SOCKET is set (no external deps)."""
    addr = os.environ.get("NOTIFY_SOCKET", "").strip()
    if not addr or os.name == "nt":
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode("utf-8"), addr)
        return True
    except OSError:
        return False


def _load_config() -> ServerConfig:
    repo_root = Path(__file__).resolve().parent.parent
    env_file = resolve_env_file(repo_root)
    return ServerConfig.from_env(env_file, repo_root=repo_root)


def _cmd_init(config: ServerConfig, args: argparse.Namespace) -> int:
    spec = init_mission(
        config.missions_dir,
        args.mission_id,
        title=args.title,
        status=args.status,
        trigger=args.trigger,
        cron=args.cron,
        interval_minutes=args.interval_minutes,
        network=args.network,
        output_kind=args.output_kind,
    )
    if args.json:
        print(json.dumps(spec, indent=2))
    else:
        print(f"Initialized mission '{spec['id']}' at {config.missions_dir / spec['id']}")
    return 0


def _cmd_list(config: ServerConfig, args: argparse.Namespace) -> int:
    missions = list_missions(config.missions_dir)
    store = MissionStore(config.db_path)
    try:
        rows: list[dict[str, Any]] = []
        for m in missions:
            st = store.get_schedule_state(m["id"])
            pms = store.list_pending_merges(mission_id=m["id"], status="pending")
            rows.append(
                {
                    "id": m["id"],
                    "title": m["title"],
                    "status": m["status"],
                    "trigger": m["schedule"]["trigger"],
                    "network": m["isolation"]["network"],
                    "last_status": st.last_status or "-",
                    "pending_merges": len(pms),
                }
            )
    finally:
        store.close()

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print(f"No missions found in {config.missions_dir}")
        return 0
    print(f"{'ID':<22} {'STATUS':<9} {'TRIGGER':<9} {'NETWORK':<13} {'LAST':<10} {'MERGES':<6} TITLE")
    for r in rows:
        print(
            f"{r['id']:<22} {r['status']:<9} {r['trigger']:<9} {r['network']:<13} "
            f"{r['last_status']:<10} {r['pending_merges']:<6} {r['title']}"
        )
    return 0


def _cmd_validate(config: ServerConfig, args: argparse.Namespace) -> int:
    if args.mission_id:
        m = load_mission(config.missions_dir, args.mission_id)
        if m is None:
            print(f"ERROR: Mission '{args.mission_id}' not found", file=sys.stderr)
            return 1
        print(f"OK: {m['id']} (schema v{m['schema_version']}, status={m['status']})")
        return 0

    if not config.missions_dir.exists():
        print(f"No missions directory at {config.missions_dir}")
        return 0
    errors = 0
    checked = 0
    for p in sorted(config.missions_dir.iterdir()):
        if not p.is_dir() or p.name.startswith(".") or not (p / "mission.json").exists():
            continue
        checked += 1
        try:
            m = load_mission(config.missions_dir, p.name)
            assert m is not None
            print(f"OK: {m['id']} ({m['status']})")
        except MissionValidationError as exc:
            errors += 1
            print(f"INVALID: {p.name}: {exc}", file=sys.stderr)
    print(f"Validated {checked} mission(s), {errors} error(s).")
    return 1 if errors else 0


def _cmd_status(config: ServerConfig, args: argparse.Namespace) -> int:
    m = load_mission(config.missions_dir, args.mission_id)
    if m is None:
        print(f"ERROR: Mission '{args.mission_id}' not found", file=sys.stderr)
        return 1
    store = MissionStore(config.db_path)
    try:
        st = store.get_schedule_state(m["id"])
        runs = store.list_runs(m["id"], limit=5)
        pms = store.list_pending_merges(mission_id=m["id"], status="pending")
    finally:
        store.close()
    payload = {
        "mission": m,
        "schedule_state": dataclasses.asdict(st),
        "recent_runs": [dataclasses.asdict(r) for r in runs],
        "pending_merges": [dataclasses.asdict(pm) for pm in pms],
    }
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_run(config: ServerConfig, args: argparse.Namespace) -> int:
    if args.no_sandbox:
        config = dataclasses.replace(config, use_agy_sandbox=False)
    store = MissionStore(config.db_path)
    try:
        runner = AgyRunner(config)
        scheduler = MissionScheduler(config, store, runner)
        try:
            outcome = scheduler.run_mission_sync(
                args.mission_id,
                trigger_kind="manual",
                force=bool(args.force),
            )
        finally:
            scheduler.stop(wait=False)
    finally:
        store.close()

    if args.json:
        print(
            json.dumps(
                {
                    "run_id": outcome.run.run_id,
                    "status": outcome.status,
                    "summary": outcome.summary,
                    "error": outcome.error,
                    "overseer_report": outcome.overseer_report,
                    "auto_merged": outcome.auto_merged,
                    "pending_merges": [dataclasses.asdict(p) for p in outcome.pending_merges],
                    "rejected_repos": outcome.rejected_repos,
                },
                indent=2,
            )
        )
    else:
        print(f"Run {outcome.run.run_id}: status={outcome.status}")
        if outcome.summary:
            print(outcome.summary)
        if outcome.auto_merged:
            print("Auto-merged:", outcome.auto_merged)
        for pm in outcome.pending_merges:
            print(f"Pending merge: {pm.merge_id} ({pm.repo_name}, risk={pm.risk_level}) — {pm.summary}")
        if outcome.rejected_repos:
            print("Rejected:", json.dumps(outcome.rejected_repos, indent=2))
        if outcome.overseer_report:
            print("\n--- Overseer Report ---\n" + outcome.overseer_report)
    return 0 if outcome.status in ("succeeded", "skipped") else 1


def _cmd_merges(config: ServerConfig, args: argparse.Namespace) -> int:
    store = MissionStore(config.db_path)
    try:
        status = None if args.all else "pending"
        merges = store.list_pending_merges(mission_id=args.mission, status=status)
    finally:
        store.close()
    if args.json:
        print(json.dumps([dataclasses.asdict(m) for m in merges], indent=2))
        return 0
    if not merges:
        print("No pending merges.")
        return 0
    for m in merges:
        print(
            f"{m.merge_id} [{m.status}] {m.mission_id}/{m.repo_name} "
            f"(risk={m.risk_level}, verdict={m.verdict}) — {m.summary}"
        )
    return 0


def _cmd_resolve_merge(config: ServerConfig, args: argparse.Namespace, *, approve: bool) -> int:
    store = MissionStore(config.db_path)
    try:
        runner = AgyRunner(config)
        scheduler = MissionScheduler(config, store, runner)
        try:
            res = scheduler.resolve_merge(args.merge_id, approve=approve, resolved_by="cli")
        finally:
            scheduler.stop(wait=False)
    finally:
        store.close()
    print(json.dumps(res, indent=2))
    return 0


def _cmd_set_status(config: ServerConfig, args: argparse.Namespace, new_status: str) -> int:
    store = MissionStore(config.db_path)
    try:
        runner = AgyRunner(config)
        scheduler = MissionScheduler(config, store, runner)
        try:
            spec = scheduler.set_mission_status(args.mission_id, new_status)
        finally:
            scheduler.stop(wait=False)
    finally:
        store.close()
    print(f"Mission '{spec['id']}' status set to '{spec['status']}'.")
    return 0


def _cmd_delete(config: ServerConfig, args: argparse.Namespace) -> int:
    if not args.yes:
        print("Refusing to delete without --yes.", file=sys.stderr)
        return 2
    store = MissionStore(config.db_path)
    try:
        runner = AgyRunner(config)
        scheduler = MissionScheduler(config, store, runner)
        try:
            ok = scheduler.delete_mission(args.mission_id)
        finally:
            scheduler.stop(wait=False)
    finally:
        store.close()
    if not ok:
        print(f"Mission '{args.mission_id}' not found.", file=sys.stderr)
        return 1
    print(f"Deleted mission '{args.mission_id}'.")
    return 0


def _cmd_serve(config: ServerConfig, _args: argparse.Namespace) -> int:
    store = MissionStore(config.db_path)
    runner = AgyRunner(config)
    scheduler = MissionScheduler(config, store, runner)
    tg = TelegramAdapter(config, store, scheduler, runner)
    api = CoreApiServer(
        config,
        scheduler,
        approval_handler=tg.handle_approval_request if tg.telegram.configured else None,
    )

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        log.info("Received signal %d; shutting down...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        api.start()
        scheduler.start()
        tg.start()
        _sd_notify("READY=1")

        watchdog_usec = int(os.environ.get("WATCHDOG_USEC", "0") or "0")
        ping_interval = max(5.0, (watchdog_usec / 1_000_000.0) / 2.0) if watchdog_usec > 0 else 30.0
        while not stop_event.wait(timeout=ping_interval):
            if watchdog_usec > 0:
                _sd_notify("WATCHDOG=1")
    finally:
        _sd_notify("STOPPING=1")
        tg.stop(wait=True)
        scheduler.stop(wait=True)
        api.stop()
        store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agy-missions", description="Antigravity Autonomous Missions v3 CLI")
    p.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    sub = p.add_subparsers(dest="command", required=True)

    sp_init = sub.add_parser("init", help="Scaffold a new mission with 3 Git repos")
    sp_init.add_argument("mission_id")
    sp_init.add_argument("--title", required=True)
    sp_init.add_argument("--status", default="active", choices=("draft", "active", "paused", "archived"))
    sp_init.add_argument("--trigger", default="cron", choices=("cron", "interval", "manual"))
    sp_init.add_argument("--cron", default="0 20 * * 0")
    sp_init.add_argument("--interval-minutes", type=int, default=1440)
    sp_init.add_argument("--network", default="public_only", choices=("public_only", "private_none"))
    sp_init.add_argument("--output-kind", default="data_only", choices=("data_only", "code"))
    sp_init.add_argument("--json", action="store_true")

    sp_list = sub.add_parser("list", help="List all missions")
    sp_list.add_argument("--json", action="store_true")

    sp_val = sub.add_parser("validate", help="Validate mission.json spec(s)")
    sp_val.add_argument("mission_id", nargs="?")

    sp_stat = sub.add_parser("status", help="Inspect mission status, runs, and pending merges")
    sp_stat.add_argument("mission_id")

    sp_run = sub.add_parser("run", help="Run a mission synchronously now")
    sp_run.add_argument("mission_id")
    sp_run.add_argument("--force", action="store_true", help="Bypass check_due.py pre-check")
    sp_run.add_argument("--no-sandbox", action="store_true", help="Disable --sandbox (for debugging only)")
    sp_run.add_argument("--json", action="store_true")

    sp_merges = sub.add_parser("merges", help="List staged pending merges")
    sp_merges.add_argument("--mission", default=None)
    sp_merges.add_argument("--all", action="store_true")
    sp_merges.add_argument("--json", action="store_true")

    sp_mrg = sub.add_parser("merge", help="Approve and commit a pending merge")
    sp_mrg.add_argument("merge_id")

    sp_disc = sub.add_parser("discard", help="Discard a pending merge")
    sp_disc.add_argument("merge_id")

    sp_pause = sub.add_parser("pause", help="Pause a mission")
    sp_pause.add_argument("mission_id")

    sp_resume = sub.add_parser("resume", help="Activate/resume a mission")
    sp_resume.add_argument("mission_id")

    sp_del = sub.add_parser("delete", help="Delete a mission directory and state")
    sp_del.add_argument("mission_id")
    sp_del.add_argument("--yes", action="store_true")

    sub.add_parser("serve", help="Run Mission Control scheduler + localhost HTTP/SSE API daemon")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    config = _load_config()
    cmd = args.command
    try:
        if cmd == "init":
            return _cmd_init(config, args)
        if cmd == "list":
            return _cmd_list(config, args)
        if cmd == "validate":
            return _cmd_validate(config, args)
        if cmd == "status":
            return _cmd_status(config, args)
        if cmd == "run":
            return _cmd_run(config, args)
        if cmd == "merges":
            return _cmd_merges(config, args)
        if cmd == "merge":
            return _cmd_resolve_merge(config, args, approve=True)
        if cmd == "discard":
            return _cmd_resolve_merge(config, args, approve=False)
        if cmd == "pause":
            return _cmd_set_status(config, args, "paused")
        if cmd == "resume":
            return _cmd_set_status(config, args, "active")
        if cmd == "delete":
            return _cmd_delete(config, args)
        if cmd == "serve":
            return _cmd_serve(config, args)
        return 2
    except (MissionValidationError, FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
