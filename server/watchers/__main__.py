# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""CLI entrypoint for `python3 -m server.watchers` (topic lifecycle IPC & runner)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..config import WatcherRuntimeConfig, load_ipc_client_settings, post_bridge_ipc, resolve_env_file
from .collectors import probe_url
from .graph import validate_graph
from .schema import (
    LOOKBACK_DAYS_RE,
    MissionValidationError,
    list_missions,
    load_mission,
    validate_mission_charter,
    write_trigger_file,
)


def _cmd_topic(args: argparse.Namespace) -> int:
    repo_root = Path(__file__).resolve().parent.parent.parent
    url_host, ipc_port, token_path, _timeout = load_ipc_client_settings(repo_root)
    action_map = {
        "plan-create": "plan_create",
        "plan-close": "plan_close",
        "plan-delete": "plan_delete",
    }
    action = action_map.get(args.action, args.action)
    payload: dict[str, object] = {"action": action}
    if action in ("create", "plan_create"):
        payload["title"] = args.title
        if args.request:
            payload["initial_request"] = args.request
        if args.questions:
            payload["opening_questions"] = args.questions
        if action == "create" and getattr(args, "kind", ""):
            payload["kind"] = args.kind
    elif action == "bind":
        payload["mission_id"] = args.id
        payload["thread_id"] = args.thread_id
        if args.chat_id:
            payload["chat_id"] = args.chat_id
        if args.title:
            payload["title"] = args.title
        if getattr(args, "no_graph", False):
            payload["no_graph"] = True
    elif action == "plan_close":
        payload["thread_id"] = args.thread_id
        if args.chat_id:
            payload["chat_id"] = args.chat_id
        if args.summary:
            payload["summary"] = args.summary
    elif action == "plan_delete":
        payload["thread_id"] = args.thread_id
        if args.chat_id:
            payload["chat_id"] = args.chat_id
    else:
        payload["mission_id"] = args.id
        if getattr(args, "force", False):
            payload["force"] = True
        if getattr(args, "keep_upstreams", False):
            payload["keep_upstreams"] = True

    code, body = post_bridge_ipc(
        url_host,
        ipc_port,
        token_path,
        "/watcher/topic",
        payload,
        timeout=30.0,
    )
    print(json.dumps(body, indent=2))
    return 0 if code == 200 and body.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m server.watchers")
    sub = parser.add_subparsers(dest="cmd", required=True)

    topic_p = sub.add_parser("topic", help="Manage Mission Forum Topics via Bridge IPC")
    topic_sub = topic_p.add_subparsers(dest="action", required=True)

    pc_p = topic_sub.add_parser(
        "plan-create",
        help="Create an unbound Planning Topic (mission_id=NULL) for DAG scoping",
    )
    pc_p.add_argument("--title", required=True)
    pc_p.add_argument("--request", default="")
    pc_p.add_argument("--questions", default="")

    b_p = topic_sub.add_parser(
        "bind",
        help="Bind an unbound Planning Topic in-place to a mission, rename it, and send its DAG graph",
    )
    b_p.add_argument("--id", required=True)
    b_p.add_argument("--thread-id", type=int, required=True)
    b_p.add_argument("--chat-id", default="")
    b_p.add_argument("--title", default="")
    b_p.add_argument("--no-graph", action="store_true", help="Skip auto-sending the mission DAG PNG")

    pcl_p = topic_sub.add_parser(
        "plan-close",
        help="Close an unbound Planning Topic after spawning multiple child Mission Topics",
    )
    pcl_p.add_argument("--thread-id", type=int, required=True)
    pcl_p.add_argument("--chat-id", default="")
    pcl_p.add_argument("--summary", default="")

    pdel_p = topic_sub.add_parser(
        "plan-delete",
        help="Permanently delete an unbound Planning Topic (Telegram topic + DB binding)",
    )
    pdel_p.add_argument("--thread-id", type=int, required=True)
    pdel_p.add_argument("--chat-id", default="")

    c_p = topic_sub.add_parser("create", help="Create a Mission Forum Topic and draft mission")
    c_p.add_argument("--title", required=True)
    c_p.add_argument("--request", default="")
    c_p.add_argument("--questions", default="")
    c_p.add_argument("--kind", default="web_scout")

    a_p = topic_sub.add_parser("archive", help="Archive a mission and close its Forum Topic")
    a_p.add_argument("--id", required=True)

    r_p = topic_sub.add_parser("reopen", help="Reopen an archived/paused mission and its Forum Topic")
    r_p.add_argument("--id", required=True)

    d_p = topic_sub.add_parser(
        "delete",
        help="Permanently delete a mission, its runtime state, and its Telegram Forum Topic",
    )
    d_p.add_argument("--id", required=True)
    d_p.add_argument(
        "--force",
        action="store_true",
        help="Delete even if downstream synthesis missions subscribe to this mission",
    )
    d_p.add_argument(
        "--keep-upstreams",
        action="store_true",
        help="Do not auto-delete unreferenced hidden (ledger_only) upstream producers",
    )

    run_p = sub.add_parser("run", help="Execute watcher runner tick")
    run_p.add_argument("--mission", default="")
    run_p.add_argument("--force", action="store_true")

    probe_p = sub.add_parser(
        "probe",
        help="CaMeL-safe structural pre-flight probe to check Tier-A viability for a URL",
    )
    probe_p.add_argument("url", help="Public http(s) URL to probe")

    val_p = sub.add_parser(
        "validate",
        help="Validate a mission JSON spec for runnability against the canonical schema",
    )
    val_p.add_argument("id", help="Mission slug ID (without .json)")
    val_p.add_argument("--missions-dir", default="", help="Optional missions directory override")

    vg_p = sub.add_parser(
        "validate-graph",
        help="Validate all mission specs and DAG topology (acyclicity, sources, max depth)",
    )
    vg_p.add_argument("--missions-dir", default="", help="Optional missions directory override")
    vg_p.add_argument(
        "--preview-thread-id",
        type=int,
        default=0,
        help="Optional Forum Topic thread_id to auto-upload the validated DAG PNG preview to",
    )
    vg_p.add_argument(
        "--mission",
        default="",
        help="Optional mission ID to focus the --preview-thread-id graph on its dependency subgraph",
    )

    rep_p = sub.add_parser(
        "replay",
        help="Reset a synthesis mission's upstream cursor(s) to reprocess ledger history",
    )
    rep_p.add_argument("id", help="Synthesis mission ID")
    rep_p.add_argument("--source", default="", help="Optional single upstream source ID (default: all)")
    rep_p.add_argument(
        "--lookback",
        default="all",
        help="History window: 'all', '<N>d' (e.g. '7d', '30d'), or integer count (default: all)",
    )
    rep_p.add_argument(
        "--trigger",
        action="store_true",
        help="Also queue an immediate background watcher run",
    )

    dr_p = sub.add_parser(
        "dry-run",
        help="Run a 1-shot 0-tool synthesis preview without advancing cursors or writing reports",
    )
    dr_p.add_argument("id", help="Synthesis mission ID")
    dr_p.add_argument("--lookback", type=int, default=10, help="Latest entries per upstream source (1..25)")
    dr_p.add_argument("--chat-id", default="", help="Optional forum chat_id to post preview into")
    dr_p.add_argument("--thread-id", type=int, default=0, help="Optional topic thread_id to post preview into")
    dr_p.add_argument(
        "--include-output",
        action="store_true",
        help="Include sanitized brief/report text in JSON stdout (for local CLI inspection)",
    )

    gp_p = sub.add_parser(
        "graph-preview",
        help="Render a Graphviz PNG of a proposed blueprint (--spec), mission subgraph (--mission), or live DAG and send it to Telegram",
    )
    gp_p.add_argument("--thread-id", type=int, default=0, help="Target Forum Topic thread_id (0 = primary DM)")
    gp_p.add_argument("--mission", default="", help="Optional mission ID to render only its dependency subgraph from disk")
    gp_p.add_argument("--spec", default="", help="JSON blueprint object: {title, nodes:[{id,kind,schedule,role,sources,...}]}")
    gp_p.add_argument("--caption", default="", help="Optional Telegram photo caption")

    ns = parser.parse_args(argv)
    if ns.cmd == "topic":
        return _cmd_topic(ns)
    if ns.cmd == "probe":
        allow_loopback = os.environ.get("WATCHER_ALLOW_LOOPBACK_FOR_TESTS") == "1"
        report = probe_url(ns.url, allow_loopback_for_tests=allow_loopback)
        print(json.dumps(report, indent=2))
        return 0
    if ns.cmd == "validate":
        repo_root = Path(__file__).resolve().parent.parent.parent
        if ns.missions_dir:
            missions_dir = Path(ns.missions_dir)
        else:
            env_file = resolve_env_file(repo_root)
            cfg = WatcherRuntimeConfig.from_env(env_file, repo_root=repo_root)
            missions_dir = cfg.missions_dir
        try:
            mission = load_mission(missions_dir, ns.id, require_runnable=True)
            charter = (
                validate_mission_charter(missions_dir, mission, require_runnable=True)
                if mission is not None
                else None
            )
        except MissionValidationError as exc:
            print(json.dumps({"ok": False, "mission_id": ns.id, "error": str(exc)}, indent=2))
            return 1
        if mission is None:
            print(
                json.dumps(
                    {"ok": False, "mission_id": ns.id, "error": "mission_not_found"},
                    indent=2,
                )
            )
            return 1
        print(
            json.dumps(
                {
                    "ok": True,
                    "mission_id": mission["id"],
                    "status": mission["status"],
                    "kind": mission["kind"],
                    "has_charter": charter is not None,
                    "interval_minutes": (mission.get("schedule") or {}).get("interval_minutes"),
                },
                indent=2,
            )
        )
        return 0
    if ns.cmd == "validate-graph":
        repo_root = Path(__file__).resolve().parent.parent.parent
        if ns.missions_dir:
            missions_dir = Path(ns.missions_dir)
        else:
            env_file = resolve_env_file(repo_root)
            cfg = WatcherRuntimeConfig.from_env(env_file, repo_root=repo_root)
            missions_dir = cfg.missions_dir
        try:
            missions = list_missions(missions_dir)
            for m in missions:
                is_active = m.get("status") == "active"
                if is_active:
                    load_mission(missions_dir, str(m["id"]), require_runnable=True)
                validate_mission_charter(missions_dir, m, require_runnable=is_active)
            graph = validate_graph(missions)
        except MissionValidationError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        out_vg: dict[str, object] = {
            "ok": True,
            "mission_count": len(missions),
            "topo_order": graph["topo_order"],
            "depths": graph["depths"],
        }
        if getattr(ns, "preview_thread_id", 0) > 0:
            url_host, ipc_port, token_path, _timeout = load_ipc_client_settings(repo_root)
            gp_payload: dict[str, object] = {"thread_id": int(ns.preview_thread_id)}
            if getattr(ns, "mission", "").strip():
                gp_payload["mission_id"] = str(ns.mission).strip()
            p_code, p_body = post_bridge_ipc(
                url_host,
                ipc_port,
                token_path,
                "/watcher/graph-preview",
                gp_payload,
                timeout=30.0,
            )
            out_vg["preview_sent"] = bool(p_code == 200 and p_body.get("ok"))
            if not out_vg["preview_sent"]:
                out_vg["preview_error"] = str(p_body.get("error") or f"HTTP {p_code}")
        print(json.dumps(out_vg, indent=2))
        return 0
    if ns.cmd == "replay":
        from .runner import reset_synthesis_cursors

        repo_root = Path(__file__).resolve().parent.parent.parent
        env_file = resolve_env_file(repo_root)
        cfg = WatcherRuntimeConfig.from_env(env_file, repo_root=repo_root)
        lb_raw = str(ns.lookback).strip().lower()
        if lb_raw == "all" or LOOKBACK_DAYS_RE.match(lb_raw):
            lb: int | str = lb_raw
        else:
            lb = int(lb_raw)
        try:
            cursors = reset_synthesis_cursors(
                cfg.missions_dir,
                cfg.state_dir,
                cfg.resolved_ledger_dir,
                ns.id,
                source_id=ns.source.strip() or None,
                lookback=lb,
            )
            if ns.trigger:
                write_trigger_file(cfg.triggers_dir, ns.id)
        except (MissionValidationError, ValueError) as exc:
            print(json.dumps({"ok": False, "mission_id": ns.id, "error": str(exc)}, indent=2))
            return 1
        print(
            json.dumps(
                {
                    "ok": True,
                    "mission_id": ns.id,
                    "cursors": cursors,
                    "triggered": bool(ns.trigger),
                },
                indent=2,
            )
        )
        return 0
    if ns.cmd == "dry-run":
        repo_root = Path(__file__).resolve().parent.parent.parent
        url_host, ipc_port, token_path, _timeout = load_ipc_client_settings(repo_root)
        payload: dict[str, object] = {
            "mission_id": ns.id,
            "lookback": ns.lookback,
            "include_output": bool(ns.include_output),
        }
        if ns.chat_id:
            payload["chat_id"] = ns.chat_id
        if ns.thread_id:
            payload["thread_id"] = ns.thread_id
        code, body = post_bridge_ipc(
            url_host,
            ipc_port,
            token_path,
            "/watcher/dry-run",
            payload,
            timeout=130.0,
        )
        print(json.dumps(body, indent=2))
        return 0 if code == 200 and body.get("ok") else 1
    if ns.cmd == "graph-preview":
        repo_root = Path(__file__).resolve().parent.parent.parent
        url_host, ipc_port, token_path, _timeout = load_ipc_client_settings(repo_root)
        payload: dict[str, object] = {}
        if ns.thread_id:
            payload["thread_id"] = ns.thread_id
        if getattr(ns, "mission", "").strip():
            payload["mission_id"] = str(ns.mission).strip()
        if ns.caption:
            payload["caption"] = ns.caption
        if ns.spec.strip():
            try:
                spec_obj = json.loads(ns.spec)
            except json.JSONDecodeError as exc:
                print(json.dumps({"ok": False, "error": f"Invalid --spec JSON: {exc}"}, indent=2))
                return 1
            if not isinstance(spec_obj, dict):
                print(json.dumps({"ok": False, "error": "--spec must be a JSON object"}, indent=2))
                return 1
            payload["spec"] = spec_obj
        code, body = post_bridge_ipc(
            url_host,
            ipc_port,
            token_path,
            "/watcher/graph-preview",
            payload,
            timeout=30.0,
        )
        print(json.dumps(body, indent=2))
        return 0 if code == 200 and body.get("ok") else 1
    if ns.cmd == "run":
        from .runner import main as runner_main

        r_args: list[str] = []
        if ns.mission:
            r_args.extend(["--mission", ns.mission])
        if ns.force:
            r_args.append("--force")
        return runner_main(r_args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
