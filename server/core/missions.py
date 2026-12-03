# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Mission v3 schema validation, scaffolding, listing, and peer-output access policy."""

from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..utils.cron import validate_cron_expression
from .config import atomic_write_json, safe_read_json
from .git_ops import REPO_NAMES, _rmtree_force, ensure_git_repo

MISSION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
VALID_STATUSES = ("draft", "active", "paused", "archived")
VALID_TRIGGERS = ("cron", "interval", "manual")
VALID_BACKENDS = ("agy_sandbox",)
VALID_NETWORKS = ("public_only", "private_none")
VALID_PEER_OUTPUTS = ("none", "public_all")
VALID_MERGE_MODES = ("auto_if_clean", "human_approve")
VALID_OUTPUT_KINDS = ("data_only", "code")
VALID_EFFORTS = ("low", "medium", "high")

MIN_INTERVAL_MINUTES = 15
DEFAULT_IDLE_TIMEOUT_SECONDS = 300
DEFAULT_MAX_DURATION_SECONDS = 1800
MAX_DURATION_CAP_SECONDS = 14_400  # 4 hours


class MissionValidationError(ValueError):
    """Raised when a mission ID, path, or mission.json spec is invalid."""


def iso_now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_valid_mission_id(mission_id: str) -> bool:
    return bool(MISSION_ID_RE.match(mission_id or ""))


def validate_mission_id(mission_id: str) -> str:
    clean = (mission_id or "").strip()
    if not is_valid_mission_id(clean):
        raise MissionValidationError(
            f"Invalid mission id {mission_id!r}; must match {MISSION_ID_RE.pattern}"
        )
    return clean


def mission_dir(missions_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    if missions_dir.is_symlink():
        raise MissionValidationError(f"Refusing symlink missions_dir: {missions_dir}")
    target = missions_dir / mid
    if target.is_symlink():
        raise MissionValidationError(f"Refusing symlink mission directory: {target}")
    resolved_base = missions_dir.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_base) or resolved_target.parent != resolved_base:
        raise MissionValidationError(f"Mission path escapes missions_dir: {target}")
    return target


def mission_config_path(missions_dir: Path, mission_id: str) -> Path:
    mdir = mission_dir(missions_dir, mission_id)
    cfg_path = mdir / "mission.json"
    if cfg_path.is_symlink():
        raise MissionValidationError(f"Refusing symlink mission.json: {cfg_path}")
    return cfg_path


def mission_repo_dir(missions_dir: Path, mission_id: str, repo_name: str) -> Path:
    if repo_name not in REPO_NAMES:
        raise MissionValidationError(f"Invalid repo name {repo_name!r}; expected {REPO_NAMES}")
    mdir = mission_dir(missions_dir, mission_id)
    rdir = mdir / repo_name
    if rdir.is_symlink():
        raise MissionValidationError(f"Refusing symlink repo directory: {rdir}")
    return rdir


def _require_int(val: Any, name: str, *, lo: int, hi: int, default: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        raise MissionValidationError(f"{name} must be an integer")
    try:
        iv = int(val)
    except (TypeError, ValueError) as exc:
        raise MissionValidationError(f"{name} must be an integer") from exc
    if not (lo <= iv <= hi):
        raise MissionValidationError(f"{name} ({iv}) must be between {lo} and {hi}")
    return iv


def validate_mission_spec(
    data: dict[str, Any],
    *,
    expected_id: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize a v3 mission.json spec."""
    if not isinstance(data, dict):
        raise MissionValidationError("mission.json must be a JSON object")

    mid = validate_mission_id(str(data.get("id") or ""))
    if expected_id is not None and mid != expected_id:
        raise MissionValidationError(
            f"Mission id {mid!r} does not match directory name {expected_id!r}"
        )

    title = str(data.get("title") or "").strip()
    if not title:
        raise MissionValidationError("Mission title is required")

    status = str(data.get("status") or "draft").strip().lower()
    if status not in VALID_STATUSES:
        raise MissionValidationError(f"Invalid status {status!r}; expected {VALID_STATUSES}")

    # Schedule
    raw_sched = data.get("schedule") if isinstance(data.get("schedule"), dict) else {}
    trigger = str(raw_sched.get("trigger") or "cron").strip().lower()
    if trigger not in VALID_TRIGGERS:
        raise MissionValidationError(
            f"Invalid schedule.trigger {trigger!r}; expected {VALID_TRIGGERS}"
        )
    cron_expr = str(raw_sched.get("cron") or "").strip()
    interval_minutes = _require_int(
        raw_sched.get("interval_minutes"),
        "schedule.interval_minutes",
        lo=MIN_INTERVAL_MINUTES,
        hi=60 * 24 * 365,
        default=1440,
    )
    if trigger == "cron":
        if not cron_expr:
            if status == "active":
                raise MissionValidationError("schedule.trigger='cron' requires schedule.cron")
            cron_expr = "0 20 * * 0"
        try:
            cron_expr = validate_cron_expression(cron_expr).raw
        except ValueError as exc:
            raise MissionValidationError(f"Invalid schedule.cron: {exc}") from exc

    min_cooldown = _require_int(
        raw_sched.get("min_cooldown_minutes"),
        "schedule.min_cooldown_minutes",
        lo=0,
        hi=60 * 24 * 30,
        default=60,
    )
    max_runs_per_day = _require_int(
        raw_sched.get("max_runs_per_day"),
        "schedule.max_runs_per_day",
        lo=1,
        hi=48,
        default=4,
    )

    norm_sched: dict[str, Any] = {
        "trigger": trigger,
        "min_cooldown_minutes": min_cooldown,
        "max_runs_per_day": max_runs_per_day,
    }
    if trigger == "cron":
        norm_sched["cron"] = cron_expr
    elif trigger == "interval":
        norm_sched["interval_minutes"] = interval_minutes

    # Isolation
    raw_iso = data.get("isolation") if isinstance(data.get("isolation"), dict) else {}
    backend = str(raw_iso.get("backend") or "agy_sandbox").strip().lower()
    if backend not in VALID_BACKENDS:
        raise MissionValidationError(
            f"Invalid isolation.backend {backend!r}; expected {VALID_BACKENDS}"
        )
    network = str(raw_iso.get("network") or "public_only").strip().lower()
    if network not in VALID_NETWORKS:
        raise MissionValidationError(
            f"Invalid isolation.network {network!r}; expected {VALID_NETWORKS}"
        )
    raw_peers = raw_iso.get("readable_peer_outputs", "public_all" if network == "public_only" else "none")
    if isinstance(raw_peers, str):
        peer_mode = raw_peers.strip().lower()
        if peer_mode not in VALID_PEER_OUTPUTS:
            raise MissionValidationError(
                f"Invalid isolation.readable_peer_outputs {peer_mode!r}; expected {VALID_PEER_OUTPUTS} or list of mission IDs"
            )
        readable_peers: str | list[str] = peer_mode
    elif isinstance(raw_peers, list):
        clean_peers: list[str] = []
        for item in raw_peers:
            pid = validate_mission_id(str(item))
            if pid != mid and pid not in clean_peers:
                clean_peers.append(pid)
        readable_peers = clean_peers
    else:
        raise MissionValidationError(
            "isolation.readable_peer_outputs must be 'none', 'public_all', or a list of mission IDs"
        )

    effort = str(raw_iso.get("effort") or "medium").strip().lower()
    if effort not in VALID_EFFORTS:
        raise MissionValidationError(f"Invalid isolation.effort {effort!r}; expected {VALID_EFFORTS}")

    idle_timeout = _require_int(
        raw_iso.get("idle_timeout_seconds"),
        "isolation.idle_timeout_seconds",
        lo=30,
        hi=3600,
        default=DEFAULT_IDLE_TIMEOUT_SECONDS,
    )
    max_duration = _require_int(
        raw_iso.get("max_duration_seconds"),
        "isolation.max_duration_seconds",
        lo=60,
        hi=MAX_DURATION_CAP_SECONDS,
        default=DEFAULT_MAX_DURATION_SECONDS,
    )
    if max_duration < idle_timeout:
        raise MissionValidationError(
            f"isolation.max_duration_seconds ({max_duration}) must be >= idle_timeout_seconds ({idle_timeout})"
        )
    mount_shared_profile = bool(raw_iso.get("mount_shared_profile", False))

    # Merge policy (CRITICAL INVARIANT: workspace is ALWAYS human_approve)
    raw_mp = data.get("merge_policy") if isinstance(data.get("merge_policy"), dict) else {}
    ws_policy = str(raw_mp.get("workspace") or "human_approve").strip().lower()
    if ws_policy != "human_approve":
        raise MissionValidationError(
            "merge_policy.workspace MUST be 'human_approve' (self-modifying workspace rules/skills cannot auto-merge)"
        )
    st_policy = str(raw_mp.get("state") or "auto_if_clean").strip().lower()
    if st_policy not in VALID_MERGE_MODES:
        raise MissionValidationError(
            f"Invalid merge_policy.state {st_policy!r}; expected {VALID_MERGE_MODES}"
        )
    out_kind = str(raw_mp.get("output_kind") or "data_only").strip().lower()
    if out_kind not in VALID_OUTPUT_KINDS:
        raise MissionValidationError(
            f"Invalid merge_policy.output_kind {out_kind!r}; expected {VALID_OUTPUT_KINDS}"
        )
    default_out_policy = "human_approve" if out_kind == "code" else "auto_if_clean"
    out_policy = str(raw_mp.get("output") or default_out_policy).strip().lower()
    if out_policy not in VALID_MERGE_MODES:
        raise MissionValidationError(
            f"Invalid merge_policy.output {out_policy!r}; expected {VALID_MERGE_MODES}"
        )
    verify_new_urls = bool(raw_mp.get("verify_new_urls_in_transcript", False))

    return {
        "schema_version": 3,
        "id": mid,
        "title": title[:128],
        "status": status,
        "created_at": str(data.get("created_at") or iso_now_utc()),
        "schedule": norm_sched,
        "isolation": {
            "backend": backend,
            "network": network,
            "readable_peer_outputs": readable_peers,
            "mount_shared_profile": mount_shared_profile,
            "effort": effort,
            "idle_timeout_seconds": idle_timeout,
            "max_duration_seconds": max_duration,
        },
        "merge_policy": {
            "workspace": "human_approve",
            "state": st_policy,
            "output": out_policy,
            "output_kind": out_kind,
            "verify_new_urls_in_transcript": verify_new_urls,
        },
    }


def load_mission(missions_dir: Path, mission_id: str) -> dict[str, Any] | None:
    mid = validate_mission_id(mission_id)
    if not missions_dir.exists() or missions_dir.is_symlink():
        return None
    cfg_path = mission_config_path(missions_dir, mid)
    try:
        raw = safe_read_json(cfg_path)
    except ValueError as exc:
        raise MissionValidationError(str(exc)) from exc
    if raw is None:
        return None
    return validate_mission_spec(raw, expected_id=mid)


def list_missions(missions_dir: Path) -> list[dict[str, Any]]:
    """List all valid v3 missions under missions_dir sorted by mission id."""
    if not missions_dir.exists() or missions_dir.is_symlink():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(missions_dir.iterdir()):
        if not p.is_dir() or p.is_symlink() or p.name.startswith("."):
            continue
        if not is_valid_mission_id(p.name):
            continue
        if not (p / "mission.json").exists():
            continue
        try:
            m = load_mission(missions_dir, p.name)
            if m is not None:
                out.append(m)
        except MissionValidationError:
            continue
    return out


def resolve_readable_peer_outputs(
    missions_dir: Path,
    mission: dict[str, Any],
) -> dict[str, Path]:
    """Resolve peer missions' public `output/` dirs safe to mount read-only into this mission.

    Enforces unidirectional trust boundary: a `public_only` mission may ONLY read `output/`
    of other `public_only` missions (never `private_none` missions).
    """
    mid = str(mission["id"])
    iso = mission.get("isolation") or {}
    my_network = str(iso.get("network") or "public_only")
    peer_cfg = iso.get("readable_peer_outputs", "none")
    if peer_cfg == "none" or peer_cfg == []:
        return {}

    peers_by_id = {m["id"]: m for m in list_missions(missions_dir) if m["id"] != mid}
    selected_ids: list[str]
    if peer_cfg == "public_all":
        selected_ids = sorted(peers_by_id.keys())
    elif isinstance(peer_cfg, list):
        selected_ids = [pid for pid in peer_cfg if pid in peers_by_id]
    else:
        return {}

    result: dict[str, Path] = {}
    for pid in selected_ids:
        pm = peers_by_id[pid]
        peer_net = str((pm.get("isolation") or {}).get("network") or "public_only")
        # Never leak private_none peer outputs into a public_only (internet-connected) mission!
        if my_network == "public_only" and peer_net != "public_only":
            continue
        out_dir = mission_repo_dir(missions_dir, pid, "output")
        if out_dir.is_dir() and not out_dir.is_symlink():
            result[pid] = out_dir
    return result


def init_mission(
    missions_dir: Path,
    mission_id: str,
    *,
    title: str,
    status: str = "active",
    trigger: str = "cron",
    cron: str = "0 20 * * 0",
    interval_minutes: int = 1440,
    network: str = "public_only",
    output_kind: str = "data_only",
    charter_md: str = "",
    sources_md: str = "",
    output_readme_md: str = "",
    idle_timeout_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS,
    max_duration_seconds: int = DEFAULT_MAX_DURATION_SECONDS,
) -> dict[str, Any]:
    """Scaffold a new v3 mission with immutable mission.json and 3 initialized Git repos."""
    mid = validate_mission_id(mission_id)
    missions_dir.mkdir(parents=True, exist_ok=True)
    mdir = mission_dir(missions_dir, mid)
    cfg_path = mission_config_path(missions_dir, mid)
    if cfg_path.exists():
        raise MissionValidationError(f"Mission '{mid}' already exists")

    sched: dict[str, Any] = {
        "trigger": trigger,
        "min_cooldown_minutes": 60,
        "max_runs_per_day": 4,
    }
    if trigger == "cron":
        sched["cron"] = cron
    elif trigger == "interval":
        sched["interval_minutes"] = interval_minutes

    spec = validate_mission_spec(
        {
            "schema_version": 3,
            "id": mid,
            "title": title,
            "status": status,
            "created_at": iso_now_utc(),
            "schedule": sched,
            "isolation": {
                "backend": "agy_sandbox",
                "network": network,
                "readable_peer_outputs": "public_all" if network == "public_only" else "none",
                "effort": "medium",
                "idle_timeout_seconds": idle_timeout_seconds,
                "max_duration_seconds": max_duration_seconds,
            },
            "merge_policy": {
                "workspace": "human_approve",
                "state": "auto_if_clean",
                "output": "human_approve" if output_kind == "code" else "auto_if_clean",
                "output_kind": output_kind,
            },
        },
        expected_id=mid,
    )

    mdir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(cfg_path, spec, mode=0o600, exclusive=True)

    default_charter = (
        charter_md.strip()
        or f"# {spec['title']}\n\n## Goal\nDescribe the mission's ongoing objective.\n\n"
        "## Scope & Exclusions\nSpecify what is relevant and what counts as noise.\n\n"
        "## Workflow\n1. Inspect inputs and `state/`.\n2. Update `output/` when genuinely new findings appear.\n"
        "3. Leave `output/` untouched on quiet runs (update only `state/`).\n"
    )
    default_sources = (
        sources_md.strip()
        or f"# Data Sources — {spec['title']}\n\n- (List external URLs, open-web queries, or peer missions read here.)\n"
    )
    default_output_readme = (
        output_readme_md.strip()
        or f"# {spec['title']} — Output\n\nMaintained automatically by mission `{mid}`.\n"
    )

    ensure_git_repo(
        mission_repo_dir(missions_dir, mid, "workspace"),
        initial_files={
            "charter.md": default_charter + "\n",
            "sources.md": default_sources + "\n",
        },
        initial_commit_message=f"Initialize workspace for mission {mid}",
    )
    ensure_git_repo(
        mission_repo_dir(missions_dir, mid, "state"),
        initial_files={"notes.md": f"# Private State — {mid}\n\n(No entries yet.)\n"},
        initial_commit_message=f"Initialize private state for mission {mid}",
    )
    ensure_git_repo(
        mission_repo_dir(missions_dir, mid, "output"),
        initial_files={"README.md": default_output_readme + "\n"},
        initial_commit_message=f"Initialize output repo for mission {mid}",
    )
    (mdir / "inbox").mkdir(exist_ok=True)
    return spec


def delete_mission_dir(missions_dir: Path, mission_id: str) -> bool:
    """Safely remove ~/missions/<id>/ without following symlinks."""
    mdir = mission_dir(missions_dir, mission_id)
    if not mdir.exists():
        return False
    _rmtree_force(mdir)
    return True
