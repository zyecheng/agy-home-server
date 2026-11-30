# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""DAG topology validation (Kahn's topo-sort, cycle/depth caps) and ASCII graph rendering."""

from __future__ import annotations

import html
import re
import shutil
import subprocess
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
MAX_GRAPH_NODES = 40
MAX_PNG_BYTES = 2 * 1024 * 1024  # 2 MiB
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_SAFE_DOT_ID_RE = re.compile(r"[^A-Za-z0-9_]+")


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


def find_all_dependents(missions_dir: Path, mission_id: str) -> list[str]:
    """Return sorted IDs of ALL non-archived (active/paused/scoping) synthesis missions subscribing to mission_id."""
    deps: list[str] = []
    for m in list_missions(missions_dir):
        if m.get("kind") != "synthesis" or m.get("status") == "archived":
            continue
        sources = [str(s).strip() for s in ((m.get("config") or {}).get("sources") or [])]
        if mission_id in sources:
            deps.append(str(m["id"]))
    return sorted(deps)


def extract_mission_subgraph(
    missions: list[dict[str, Any]],
    mission_id: str,
) -> list[dict[str, Any]]:
    """Return the focused dependency subgraph for `mission_id`:
    the target mission itself, all its transitive upstream sources, and all
    transitive downstream consumers of `mission_id` (excluding unrelated sibling
    consumers of shared upstreams).
    """
    by_id = {str(m["id"]): m for m in missions if isinstance(m, dict) and m.get("id")}
    if mission_id not in by_id:
        return []

    included: set[str] = {mission_id}

    up_queue: deque[str] = deque([mission_id])
    while up_queue:
        cur = up_queue.popleft()
        m = by_id.get(cur)
        if not m or m.get("kind") != "synthesis":
            continue
        for raw_src in (m.get("config") or {}).get("sources") or []:
            src = str(raw_src).strip()
            if src and src in by_id and src not in included:
                included.add(src)
                up_queue.append(src)

    down_queue: deque[str] = deque([mission_id])
    down_visited: set[str] = {mission_id}
    while down_queue:
        cur = down_queue.popleft()
        for mid, m in by_id.items():
            if mid in down_visited or m.get("kind") != "synthesis":
                continue
            srcs = [str(s).strip() for s in (m.get("config") or {}).get("sources") or []]
            if cur in srcs:
                down_visited.add(mid)
                included.add(mid)
                down_queue.append(mid)

    return [by_id[mid] for mid in sorted(included)]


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


# ---------------------------------------------------------------------------
# Graphviz DOT & PNG rendering (for Telegram sendPhoto + graceful ASCII fallback)
# ---------------------------------------------------------------------------


def _dot_node_id(prefix: str, raw_id: str) -> str:
    cleaned = _SAFE_DOT_ID_RE.sub("_", str(raw_id or "")).strip("_") or "node"
    return f"{prefix}_{cleaned[:48]}"


def _html_esc(text: str, max_len: int = 64) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()[:max_len]
    return html.escape(clean, quote=True)


def _dot_header(title: str) -> list[str]:
    safe_title = _html_esc(title, 80)
    return [
        "digraph research_dag {",
        '  graph [rankdir=LR, dpi=180, bgcolor="#ffffff", pad="0.28", nodesep="0.38", ranksep="0.72", fontname="WenQuanYi Zen Hei,DejaVu Sans", labelloc="t", fontsize=13, fontcolor="#0f172a", label=<<b>'
        + safe_title
        + "</b>>];",
        '  node [shape=box, style="rounded,filled", fontname="WenQuanYi Zen Hei,DejaVu Sans", fontsize=10, margin="0.14,0.10", penwidth=1.5];',
        '  edge [fontname="WenQuanYi Zen Hei,DejaVu Sans", fontsize=9, arrowsize=0.75, penwidth=1.4];',
    ]


def render_live_dag_dot(
    missions: list[dict[str, Any]],
    *,
    state_dir: Path,
    ledger_dir: Path,
    title: str = "Research & Synthesis DAG",
) -> str:
    """Render live missions from disk into a clean left-to-right Graphviz DOT graph."""
    capped = list(missions)[:MAX_GRAPH_NODES]
    if not capped:
        lines = _dot_header(title)
        lines.append(
            '  empty [label=<<i>No watch missions yet. Use /newwatch to start one.</i>>, fillcolor="#f8fafc", color="#94a3b8", fontcolor="#475569"];'
        )
        lines.append("}")
        return "\n".join(lines)

    by_id = {str(m["id"]): m for m in capped}
    states = {mid: load_safe_state(state_dir, m) for mid, m in by_id.items()}
    latest_seqs = {mid: get_latest_ledger_seq(ledger_dir, mid) for mid in by_id}

    lines = _dot_header(f"{title} ({len(capped)} nodes)")

    producers = sorted(mid for mid, m in by_id.items() if m.get("kind") != "synthesis")
    synths = sorted(mid for mid, m in by_id.items() if m.get("kind") == "synthesis")

    if producers:
        lines.append("  subgraph cluster_producers {")
        lines.append('    label=<<b>PRODUCERS (Wave 0)</b>>; fontsize=9; fontcolor="#475569"; style="rounded,dashed"; color="#cbd5e1"; bgcolor="#f8fafc";')
        for mid in producers:
            m = by_id[mid]
            st = states[mid]
            status = str(m.get("status") or "active")
            kind = str(m.get("kind") or "rss")
            mode = str((m.get("notify") or {}).get("mode") or "telegram")
            fails = int(st.get("consecutive_failures") or 0)
            degraded = (status != "active") or (fails >= 2)
            seq = latest_seqs[mid]
            sched = _format_schedule_short(m)

            if status == "scoping":
                fill, border, style = "#fffbeb", "#d97706", "rounded,filled,dashed"
                badge = f"DRAFT · {mode}"
                badge_color = "#b45309"
            elif degraded:
                fill, border, style = "#fef2f2", "#dc2626", "rounded,filled"
                badge = f"DEGRADED ({fails} fails)" if fails >= 2 else status.upper()
                badge_color = "#dc2626"
            elif mode == "ledger_only":
                fill, border, style = "#f1f5f9", "#64748b", "rounded,filled,dashed"
                badge = "SILENT · ledger_only"
                badge_color = "#475569"
            else:
                fill, border, style = "#ecfdf5", "#16a34a", "rounded,filled"
                badge = "ACTIVE · telegram"
                badge_color = "#15803d"

            nid = _dot_node_id("p", mid)
            label = (
                f"<<b>{_html_esc(mid, 40)}</b>"
                f'<br/><font point-size="8.5" color="{badge_color}">{_html_esc(badge, 32)}</font>'
                f'<br/><font point-size="8.5" color="#475569">{_html_esc(kind, 20)} · {_html_esc(sched, 24)} · seq={seq}</font>>'
            )
            lines.append(
                f'    {nid} [label={label}, fillcolor="{fill}", color="{border}", style="{style}"];'
            )
        lines.append("  }")

    if synths:
        lines.append("  subgraph cluster_synthesis {")
        lines.append('    label=<<b>SYNTHESIS &amp; REPORTS</b>>; fontsize=9; fontcolor="#1d4ed8"; style="rounded,dashed"; color="#bfdbfe"; bgcolor="#f8fafc";')
        for sid in synths:
            sm = by_id[sid]
            cfg = sm.get("config") or {}
            status = str(sm.get("status") or "active")
            sched = _format_schedule_short(sm)
            rep_on = bool((cfg.get("report") or {}).get("enabled"))
            web_acc = str(cfg.get("web_access") or "none")
            extras = []
            if rep_on:
                extras.append("living report")
            if web_acc != "none":
                extras.append(web_acc)
            extra_line = " · ".join(extras) if extras else "brief only"

            if status == "scoping":
                fill, border, s_style = "#fffbeb", "#d97706", "rounded,filled,dashed"
                s_badge = "SYNTHESIS · DRAFT (SCOPING)"
                s_bcol = "#b45309"
            elif status != "active":
                fill, border, s_style = "#f8fafc", "#94a3b8", "rounded,filled"
                s_badge = f"SYNTHESIS · {status.upper()}"
                s_bcol = "#475569"
            else:
                fill, border, s_style = "#eff6ff", "#2563eb", "rounded,filled"
                s_badge = f"SYNTHESIS · {status.upper()}"
                s_bcol = "#1d4ed8"

            nid = _dot_node_id("s", sid)
            label = (
                f"<<b>{_html_esc(sid, 40)}</b>"
                f'<br/><font point-size="8.5" color="{s_bcol}">{_html_esc(s_badge, 32)}</font>'
                f'<br/><font point-size="8.5" color="#334155">{_html_esc(sched, 28)}</font>'
                f'<br/><font point-size="8" color="#475569">{_html_esc(extra_line, 44)}</font>>'
            )
            lines.append(
                f'    {nid} [label={label}, fillcolor="{fill}", color="{border}", style="{s_style}", penwidth=2.0];'
            )
        lines.append("  }")

    # Edges with live unread / stale badges
    for sid in synths:
        sm = by_id[sid]
        s_st = states[sid]
        cursors = s_st.get("cursors") or {}
        s_nid = _dot_node_id("s", sid)
        for raw_src in (sm.get("config") or {}).get("sources") or []:
            src = str(raw_src).strip()
            if not src:
                continue
            if src not in by_id:
                miss_nid = _dot_node_id("m", src)
                lines.append(
                    f'  {miss_nid} [label=<<b>{_html_esc(src, 36)}</b><br/><font point-size="8" color="#dc2626">MISSING</font>>, fillcolor="#fef2f2", color="#dc2626", style="rounded,filled,dashed"];'
                )
                lines.append(f'  {miss_nid} -> {s_nid} [label=" missing", color="#dc2626", fontcolor="#dc2626", style="dashed"];')
                continue
            pm = by_id[src]
            p_st = states[src]
            p_nid = _dot_node_id("s" if pm.get("kind") == "synthesis" else "p", src)
            fails = int(p_st.get("consecutive_failures") or 0)
            p_status = str(pm.get("status") or "")
            p_degraded = (p_status not in ("active", "scoping")) or (fails >= 2)
            cur_seq = int(cursors.get(src, 0))
            unread = (
                len(read_ledger_entries(ledger_dir, src, after_seq=cur_seq))
                if src in cursors
                else latest_seqs[src]
            )
            if p_status == "scoping" or str(sm.get("status") or "") == "scoping":
                lines.append(
                    f'  {p_nid} -> {s_nid} [label=" draft", color="#d97706", fontcolor="#b45309", style="dashed"];'
                )
            elif p_degraded:
                elabel = f" stale (+{unread})" if unread > 0 else " stale!"
                lines.append(
                    f'  {p_nid} -> {s_nid} [label="{_html_esc(elabel, 24)}", color="#dc2626", fontcolor="#dc2626", style="dashed"];'
                )
            elif unread > 0:
                lines.append(
                    f'  {p_nid} -> {s_nid} [label=" +{unread} new", color="#16a34a", fontcolor="#15803d"];'
                )
            else:
                lines.append(
                    f'  {p_nid} -> {s_nid} [label=" synced", color="#64748b", fontcolor="#64748b"];'
                )

    lines.append("}")
    return "\n".join(lines)


def render_blueprint_dot(spec: dict[str, Any]) -> str:
    """Render a proposed Planning Topic DAG blueprint into a Graphviz DOT graph.

    Expected spec shape:
      {
        "title": "Home Server Upgrade Radar (Proposed)",
        "nodes": [
          {"id": "...", "kind": "rss|github_releases|http_diff|web_scout|synthesis",
           "schedule": "6h | 1d | Sun 18:00", "role": "reuse|new_silent|new_telegram|new_synthesis",
           "web_access": "none|search_only|search_and_fetch", "report": true,
           "sources": ["upstream-id-1", ...]}
        ]
      }
    """
    title = str(spec.get("title") or "Proposed Research DAG Blueprint").strip() or "Proposed Research DAG Blueprint"
    raw_nodes = spec.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise MissionValidationError("Blueprint spec requires a non-empty 'nodes' list")
    nodes = [n for n in raw_nodes[:MAX_GRAPH_NODES] if isinstance(n, dict) and str(n.get("id") or "").strip()]
    if not nodes:
        raise MissionValidationError("Blueprint spec has no valid node objects with 'id'")

    by_id = {str(n["id"]).strip(): n for n in nodes}
    producers = [n for n in nodes if str(n.get("kind") or "").lower() != "synthesis"]
    synths = [n for n in nodes if str(n.get("kind") or "").lower() == "synthesis"]

    lines = _dot_header(title)

    if producers:
        lines.append("  subgraph cluster_producers {")
        lines.append('    label=<<b>PRODUCERS (Wave 0)</b>>; fontsize=9; fontcolor="#475569"; style="rounded,dashed"; color="#cbd5e1"; bgcolor="#f8fafc";')
        for n in producers:
            nid_raw = str(n["id"]).strip()
            kind = str(n.get("kind") or "rss").strip()
            sched = str(n.get("schedule") or "1h").strip()
            role = str(n.get("role") or "new_silent").strip().lower()
            if role == "reuse":
                fill, border, style = "#ecfdf5", "#16a34a", "rounded,filled"
                badge, bcol = "REUSE EXISTING", "#15803d"
            elif role == "new_telegram":
                fill, border, style = "#f0f9ff", "#0284c7", "rounded,filled"
                badge, bcol = "NEW · telegram topic", "#0369a1"
            else:
                fill, border, style = "#f1f5f9", "#64748b", "rounded,filled,dashed"
                badge, bcol = "NEW SILENT · ledger_only", "#475569"

            nid = _dot_node_id("p", nid_raw)
            label = (
                f"<<b>{_html_esc(nid_raw, 40)}</b>"
                f'<br/><font point-size="8.5" color="{bcol}">{_html_esc(badge, 32)}</font>'
                f'<br/><font point-size="8.5" color="#475569">{_html_esc(kind, 20)} · {_html_esc(sched, 24)}</font>>'
            )
            lines.append(
                f'    {nid} [label={label}, fillcolor="{fill}", color="{border}", style="{style}"];'
            )
        lines.append("  }")

    if synths:
        lines.append("  subgraph cluster_synthesis {")
        lines.append('    label=<<b>SYNTHESIS &amp; LIVING REPORTS</b>>; fontsize=9; fontcolor="#1d4ed8"; style="rounded,dashed"; color="#bfdbfe"; bgcolor="#f8fafc";')
        for n in synths:
            nid_raw = str(n["id"]).strip()
            sched = str(n.get("schedule") or "on_delta").strip()
            web_acc = str(n.get("web_access") or "none").strip()
            rep = bool(n.get("report", False))
            bits = []
            if rep:
                bits.append("living report + epitaph")
            if web_acc and web_acc != "none":
                bits.append(web_acc)
            sub = " · ".join(bits) if bits else "telegram brief"

            nid = _dot_node_id("s", nid_raw)
            label = (
                f"<<b>{_html_esc(nid_raw, 40)}</b>"
                f'<br/><font point-size="8.5" color="#1d4ed8">NEW SYNTHESIS</font>'
                f'<br/><font point-size="8.5" color="#334155">{_html_esc(sched, 28)}</font>'
                f'<br/><font point-size="8" color="#475569">{_html_esc(sub, 44)}</font>>'
            )
            lines.append(
                f'    {nid} [label={label}, fillcolor="#eff6ff", color="#2563eb", penwidth=2.0];'
            )
        lines.append("  }")

    for n in synths:
        s_nid = _dot_node_id("s", str(n["id"]).strip())
        for raw_src in n.get("sources") or []:
            src = str(raw_src).strip()
            if not src or src not in by_id:
                continue
            src_kind = str(by_id[src].get("kind") or "").lower()
            p_nid = _dot_node_id("s" if src_kind == "synthesis" else "p", src)
            lines.append(f'  {p_nid} -> {s_nid} [color="#475569"];')

    lines.append("}")
    return "\n".join(lines)


def render_dot_to_png(
    dot_source: str,
    *,
    dot_bin: str | None = None,
    timeout_seconds: float = 5.0,
) -> bytes | None:
    """Compile a Graphviz DOT string to PNG bytes safely (shell=False, bounded timeout & size).

    Returns None gracefully if `dot` is not installed or fails so callers can fall back to ASCII.
    """
    exe = dot_bin or shutil.which("dot")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "-Tpng"],
            input=dot_source.encode("utf-8"),
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    data = proc.stdout
    if len(data) > MAX_PNG_BYTES or not data.startswith(_PNG_MAGIC):
        return None
    return data
