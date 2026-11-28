# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""DAG topology validation (Kahn's topo-sort, cycle/depth caps) and ASCII graph rendering."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any

from .ledger import get_latest_ledger_seq, read_ledger_entries
from .schema import (
    MAX_SYNTHESIS_SOURCES,
    MissionValidationError,
    list_missions,
    load_safe_state,
)

MAX_DAG_DEPTH = 3


def validate_graph(missions: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate mission DAG acyclicity, source existence, and max depth via Kahn's algorithm.

    Returns {"topo_order": list[str], "depths": dict[str, int], "dependents": dict[str, list[str]]}.
    """
    by_id: dict[str, dict[str, Any]] = {}
    for m in missions:
        mid = str(m["id"])
        by_id[mid] = m

    dependents: dict[str, list[str]] = {mid: [] for mid in by_id}
    in_degree: dict[str, int] = {mid: 0 for mid in by_id}

    for mid, m in by_id.items():
        if m.get("kind") != "synthesis":
            continue
        cfg = m.get("config") or {}
        sources = list(cfg.get("sources") or [])
        if m.get("status") in ("active", "paused"):
            if not sources:
                raise MissionValidationError(f"synthesis mission '{mid}' has no config.sources")
            if len(sources) > MAX_SYNTHESIS_SOURCES:
                raise MissionValidationError(
                    f"synthesis mission '{mid}' exceeds {MAX_SYNTHESIS_SOURCES} sources"
                )
        seen_src: set[str] = set()
        for raw_src in sources:
            src = str(raw_src).strip()
            if src == mid:
                raise MissionValidationError(f"dag_cycle_detected: '{mid}' cannot subscribe to itself")
            if src in seen_src:
                continue
            seen_src.add(src)
            if src not in by_id:
                if m.get("status") in ("active", "paused"):
                    raise MissionValidationError(
                        f"synthesis mission '{mid}' references unknown source '{src}'"
                    )
                continue
            dependents[src].append(mid)
            in_degree[mid] += 1

    for src in dependents:
        dependents[src].sort()

    queue: deque[str] = deque(sorted(mid for mid, deg in in_degree.items() if deg == 0))
    topo_order: list[str] = []
    depths: dict[str, int] = {mid: 0 for mid in queue}

    while queue:
        cur = queue.popleft()
        topo_order.append(cur)
        cur_depth = depths.get(cur, 0)
        for nxt in dependents[cur]:
            depths[nxt] = max(depths.get(nxt, 0), cur_depth + 1)
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(topo_order) != len(by_id):
        cycled = sorted(mid for mid, deg in in_degree.items() if deg > 0)
        raise MissionValidationError(f"dag_cycle_detected: {', '.join(cycled)}")

    for mid, d in depths.items():
        if d > MAX_DAG_DEPTH:
            raise MissionValidationError(
                f"dag_max_depth_exceeded: '{mid}' has depth {d} (max {MAX_DAG_DEPTH})"
            )

    return {
        "topo_order": topo_order,
        "depths": depths,
        "dependents": dependents,
    }


def find_active_dependents(missions_dir: Path, mission_id: str) -> list[str]:
    """Return sorted IDs of active/paused synthesis missions subscribing to mission_id."""
    deps: list[str] = []
    for m in list_missions(missions_dir):
        if m.get("kind") != "synthesis" or m.get("status") not in ("active", "paused"):
            continue
        sources = [str(s).strip() for s in ((m.get("config") or {}).get("sources") or [])]
        if mission_id in sources:
            deps.append(str(m["id"]))
    return sorted(deps)


def _format_schedule_short(mission: dict[str, Any]) -> str:
    sched = mission.get("schedule") or {}
    trig = str(sched.get("trigger") or "interval")
    if trig == "cron" and sched.get("cron"):
        return f"cron '{sched['cron']}'"
    if trig == "on_upstream_delta":
        cd = int(sched.get("min_cooldown_minutes") or 30)
        return f"on_delta (cd {cd}m)"
    iv = int(sched.get("interval_minutes") or 60)
    if iv >= 1440 and iv % 1440 == 0:
        return f"{iv // 1440}d"
    if iv >= 60 and iv % 60 == 0:
        return f"{iv // 60}h"
    return f"{iv}m"


def format_dag_ascii(
    missions: list[dict[str, Any]],
    *,
    state_dir: Path,
    ledger_dir: Path,
) -> str:
    """Render a compact, channel-agnostic ASCII graph of producers and synthesis nodes."""
    if not missions:
        return "No watch missions yet. Use `/newwatch <title>` to start one."

    by_id = {str(m["id"]): m for m in missions}
    states = {mid: load_safe_state(state_dir, m) for mid, m in by_id.items()}
    latest_seqs = {mid: get_latest_ledger_seq(ledger_dir, mid) for mid in by_id}

    try:
        graph = validate_graph(missions)
        dependents = graph["dependents"]
    except MissionValidationError as exc:
        return f"Research Graph (INVALID: {exc})"

    synth_ids = sorted(mid for mid, m in by_id.items() if m.get("kind") == "synthesis")
    used_as_source: set[str] = set()
    for sid in synth_ids:
        for src in (by_id[sid].get("config") or {}).get("sources") or []:
            if str(src) in by_id:
                used_as_source.add(str(src))

    lines: list[str] = [f"Research & Synthesis Graph ({len(missions)} nodes):"]

    if synth_ids:
        lines.append("")
        lines.append("Synthesis Pipelines:")
        for sid in synth_ids:
            sm = by_id[sid]
            s_st = states[sid]
            cursors = s_st.get("cursors") or {}
            rep_on = bool(((sm.get("config") or {}).get("report") or {}).get("enabled"))
            rep_tag = ", report" if rep_on else ""
            s_mode = (sm.get("notify") or {}).get("mode", "telegram")
            lines.append(
                f"◆ {sid} ({sm['status']}, {_format_schedule_short(sm)}, {s_mode}{rep_tag})"
            )
            sources = [str(x) for x in ((sm.get("config") or {}).get("sources") or [])]
            for idx, src in enumerate(sources):
                branch = "└──" if idx == len(sources) - 1 else "├──"
                if src not in by_id:
                    lines.append(f"  {branch} [missing] {src}")
                    continue
                pm = by_id[src]
                p_mode = (pm.get("notify") or {}).get("mode", "telegram")
                cur_seq = int(cursors.get(src, 0))
                unread = len(read_ledger_entries(ledger_dir, src, after_seq=cur_seq)) if src in cursors else latest_seqs[src]
                unread_tag = f"+{unread} unread" if unread > 0 else "synced"
                lines.append(
                    f"  {branch} {src} ({pm['kind']}, {p_mode}, {_format_schedule_short(pm)}, seq={latest_seqs[src]}, {unread_tag})"
                )

    standalone = sorted(
        mid
        for mid, m in by_id.items()
        if m.get("kind") != "synthesis" and mid not in used_as_source and not dependents.get(mid)
    )
    if standalone:
        lines.append("")
        lines.append("Standalone Watchers:")
        for mid in standalone:
            m = by_id[mid]
            mode = (m.get("notify") or {}).get("mode", "telegram")
            lines.append(
                f"• {mid} ({m['status']}, {m['kind']}, {mode}, {_format_schedule_short(m)}, seq={latest_seqs[mid]})"
            )

    return "\n".join(lines)
