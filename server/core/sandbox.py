# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Ephemeral sandboxed mission execution engine (`agy --sandbox` + bwrap check_due + Scrutinizer + Overseer)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..utils.agy_runner import AgyResult, AgyRunner, build_scrubbed_env
from ..utils.transcript import iter_transcript_entries, resolve_transcript_file
from .config import ServerConfig, atomic_write_bytes, atomic_write_json, safe_read_bytes, safe_read_text
from .db import MissionRun, MissionStore, PendingMerge
from .git_ops import (
    REPO_NAMES,
    RepoDiff,
    _rmtree_force,
    apply_staged_ops_and_commit,
    copy_repo_snapshot_readonly,
    extract_clean_working_tree_diff,
    get_head_sha,
    shallow_clone_repo,
    stage_file_ops,
)
from .missions import mission_repo_dir, resolve_readable_peer_outputs
from .overseer import diagnose_failed_run
from .scrutinizer import ScrutinyResult, _prune_ephemeral_conv, scrutinize_repo_diff

log = logging.getLogger("agy-missions.sandbox")

CHECK_DUE_SKIP_EXIT_CODE = 10
CHECK_DUE_TIMEOUT_SECONDS = 60
_URL_RE = re.compile(r"https?://[^\s<>'\"`)\]]+")


@dataclass
class RunOutcome:
    run: MissionRun
    status: str  # "succeeded" | "skipped" | "timeout" | "failed"
    summary: str = ""
    error: str = ""
    overseer_report: str = ""
    auto_merged: dict[str, str] = field(default_factory=dict)  # repo -> new HEAD sha
    pending_merges: list[PendingMerge] = field(default_factory=list)
    rejected_repos: dict[str, list[str]] = field(default_factory=dict)  # repo -> findings
    scrutiny_results: dict[str, ScrutinyResult] = field(default_factory=dict)


def _find_check_due_script(workspace_dir: Path) -> tuple[list[str], Path] | None:
    scripts_dir = workspace_dir / "scripts"
    if not scripts_dir.is_dir() or scripts_dir.is_symlink():
        return None
    py_script = scripts_dir / "check_due.py"
    if py_script.is_file() and not py_script.is_symlink():
        return [sys.executable, str(py_script)], py_script
    if os.name != "nt":
        sh_script = scripts_dir / "check_due.sh"
        if sh_script.is_file() and not sh_script.is_symlink():
            return ["/bin/sh", str(sh_script)], sh_script
    return None


def _wrap_cmd_with_bwrap(
    cmd: list[str],
    *,
    ws_dir: Path,
    st_dir: Path,
    out_dir: Path,
    peers_dir: Path,
    shared_dir: Path,
    network: str,
) -> list[str]:
    """Wrap a `check_due` command inside bubblewrap (`bwrap`) isolating filesystem, PID, and network."""
    bwrap_bin = shutil.which("bwrap")
    if not bwrap_bin:
        raise RuntimeError(
            "bubblewrap (`bwrap`) is required to sandbox check_due scripts on Linux "
            "(install with `sudo apt-get install -y bubblewrap`)"
        )
    wrapped: list[str] = [bwrap_bin]
    for sys_dir in ("/usr", "/lib", "/lib64", "/bin", "/sbin"):
        if Path(sys_dir).exists():
            wrapped.extend(["--ro-bind", sys_dir, sys_dir])
    for etc_path in ("/etc/ssl", "/etc/ca-certificates", "/etc/hosts", "/etc/nsswitch.conf", "/etc/localtime"):
        if Path(etc_path).exists():
            wrapped.extend(["--ro-bind", etc_path, etc_path])
    if network == "public_only" and Path("/etc/resolv.conf").exists():
        wrapped.extend(["--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf"])

    wrapped.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])
    # Mount ONLY the mission's cloned run directories read-only (host /home, data/, .env, ~/.gemini hidden!)
    for d in (ws_dir, st_dir, out_dir, peers_dir, shared_dir):
        if d.exists():
            wrapped.extend(["--ro-bind", str(d), str(d)])

    wrapped.extend(["--chdir", str(ws_dir), "--unshare-pid", "--die-with-parent"])
    if network != "public_only":
        wrapped.append("--unshare-net")
    wrapped.extend(cmd)
    return wrapped


def _run_check_due(
    config: ServerConfig,
    mission: dict[str, Any],
    ws_dir: Path,
    st_dir: Path,
    out_dir: Path,
    peers_dir: Path,
    shared_dir: Path,
    peer_snapshots: dict[str, Path],
) -> tuple[bool, str]:
    """Run optional mission-owned 0-LLM `workspace/scripts/check_due.*` (sandboxed via `bwrap` on Linux).

    Returns `(should_skip, note)`. Exit code 10 => skip at 0 LLM tokens!
    """
    found = _find_check_due_script(ws_dir)
    if found is None:
        return False, ""
    cmd, script_path = found
    network = str((mission.get("isolation") or {}).get("network") or "public_only")
    if config.use_agy_sandbox and os.name != "nt":
        cmd = _wrap_cmd_with_bwrap(
            cmd,
            ws_dir=ws_dir,
            st_dir=st_dir,
            out_dir=out_dir,
            peers_dir=peers_dir,
            shared_dir=shared_dir,
            network=network,
        )

    env = build_scrubbed_env(
        config.agy_bin,
        bridge_origin=False,
        extra_env={
            "MISSION_ID": str(mission["id"]),
            "MISSION_WORKSPACE_DIR": str(ws_dir),
            "MISSION_STATE_DIR": str(st_dir),
            "MISSION_OUTPUT_DIR": str(out_dir),
            "MISSION_PEER_OUTPUTS_JSON": json.dumps(
                {k: str(v) for k, v in peer_snapshots.items()}
            ),
        },
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(ws_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CHECK_DUE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        log.warning("check_due script timed out for %s; proceeding with LLM run", mission["id"])
        return False, f"Pre-check `{script_path.name}` timed out after {CHECK_DUE_TIMEOUT_SECONDS}s."
    except OSError as exc:
        log.warning("check_due script failed to start for %s: %s", mission["id"], exc)
        return False, f"Pre-check `{script_path.name}` could not start: {exc}."

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode == CHECK_DUE_SKIP_EXIT_CODE:
        return True, stdout[:1000] or "No new delta detected by check_due (exit 10)."
    if proc.returncode == 0:
        return False, stdout[:2000]
    return (
        False,
        f"Pre-check `{script_path.name}` exited with code {proc.returncode}: {(stderr or stdout)[:1000]}",
    )


def _ensure_runs_tmp_buckets(runs_tmp_dir: Path) -> tuple[Path, Path]:
    """Pre-create separate public/ and private/ run buckets to prevent concurrent-run TOCTOU leaks."""
    pub_dir = runs_tmp_dir / "public"
    priv_dir = runs_tmp_dir / "private"
    for d in (runs_tmp_dir, pub_dir, priv_dir):
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return pub_dir, priv_dir


def _stage_readonly_context(
    config: ServerConfig,
    mission: dict[str, Any],
    run_dir: Path,
    peer_outputs: dict[str, Path],
) -> tuple[Path, Path, dict[str, Path], list[Path]]:
    """Copy allowed peer `output/` files and shared rules into read-only subdirs inside `run_dir`.

    Snapshotting into `run_dir/{peers,shared}` lets us unconditionally mask the ENTIRE host
    `~/missions/` tree in `permissions.deny`, eliminating cross-mission TOCTOU races completely.
    """
    peers_dir = run_dir / "peers"
    shared_dir = run_dir / "shared"
    peers_dir.mkdir(parents=True, exist_ok=True)
    shared_dir.mkdir(parents=True, exist_ok=True)

    peer_snapshots: dict[str, Path] = {}
    for pid, src_out in sorted(peer_outputs.items()):
        dst = peers_dir / pid
        copy_repo_snapshot_readonly(src_out, dst)
        peer_snapshots[pid] = dst

    shared_files_to_copy: list[Path] = []
    if config.shared_rules_path.exists() and not config.shared_rules_path.is_symlink():
        shared_files_to_copy.append(config.shared_rules_path)
    # Personal profile.md / taste_log.md are opt-in so sensitive details aren't silently exposed
    # to internet-connected public_only workers.
    if bool((mission.get("isolation") or {}).get("mount_shared_profile", False)):
        for opt_f in (config.profile_path, config.taste_log_path):
            if opt_f.exists() and not opt_f.is_symlink():
                shared_files_to_copy.append(opt_f)

    for src in shared_files_to_copy:
        raw = safe_read_bytes(src)
        if raw is not None:
            atomic_write_bytes(shared_dir / src.name, raw, mode=0o444)

    ro_paths = [shared_dir, peers_dir]
    return peers_dir, shared_dir, peer_snapshots, ro_paths


def _collect_sandbox_deny_paths(
    config: ServerConfig,
    mission_id: str,
    run_dir: Path,
    peer_outputs: dict[str, Path],
    *,
    network: str = "public_only",
) -> list[Path]:
    """Collect host paths to mask via `permissions.deny` (`read_file(...)`) inside `agy --sandbox`.

    Because allowed peer outputs and shared docs are snapshotted into `run_dir/{peers,shared}`,
    we can unconditionally mask the ENTIRE `missions_dir` AND `runs_tmp/private/` (for `public_only`
    runs), completely closing TOCTOU races for newly created missions or concurrent private runs.
    """
    deny: list[Path] = []
    seen: set[str] = set()
    _pub_bucket, priv_bucket = _ensure_runs_tmp_buckets(config.runs_tmp_dir)

    def _add(p: Path) -> None:
        try:
            key = str(p)
            exists = p.exists()
        except OSError:
            return
        if key not in seen and exists:
            seen.add(key)
            deny.append(p)

    # 1. Unconditionally mask ALL of ~/missions/ (zero TOCTOU if new private missions appear mid-run!)
    _add(config.missions_dir)

    # 2. Mask server data dir (bridge.db, backups, staged_merges), credentials dir & runtime IPC secrets
    _add(config.db_path.parent)
    _add(config.ipc_token_path)
    try:
        if not run_dir.resolve().is_relative_to(config.ipc_token_path.parent.resolve()):
            _add(config.ipc_token_path.parent)
    except OSError:
        pass
    _add(config.effective_credentials_dir)
    repo_root = Path(__file__).resolve().parent.parent.parent
    _add(repo_root / ".env")
    _add(Path.home() / ".ssh")

    # 3. For public_only runs, unconditionally mask the entire runs_tmp/private/ bucket (zero TOCTOU!)
    if network == "public_only":
        _add(priv_bucket)

    # 4. Also mask any already-existing sibling agy-run-* dirs inside our own bucket
    try:
        my_resolved = run_dir.resolve()
        parent_bucket = run_dir.parent
        if parent_bucket.is_dir() and not parent_bucket.is_symlink():
            for entry in sorted(parent_bucket.iterdir()):
                if entry.name.startswith("agy-run-") and entry.resolve() != my_resolved:
                    _add(entry)
    except OSError:
        pass

    return deny


def _build_sandbox_settings(
    ws_dir: Path,
    st_dir: Path,
    out_dir: Path,
    ro_paths: list[Path],
    deny_paths: list[Path] | None = None,
    *,
    network: str,
) -> dict[str, Any]:
    """Build ephemeral `--settings` JSON for `agy --sandbox`.

    NOTE: `agy --sandbox` requires plain directory/file paths in `write_file(...)` and
    `read_file(...)` with NO trailing `/*` globs.
    """
    allow: list[str] = [
        f"write_file({ws_dir})",
        f"write_file({st_dir})",
        f"write_file({out_dir})",
        f"read_file({ws_dir})",
        f"read_file({st_dir})",
        f"read_file({out_dir})",
    ]
    for rp in ro_paths:
        allow.append(f"read_file({rp})")
    if network == "public_only":
        allow.append("read_url(*)")

    deny = [f"read_file({dp})" for dp in (deny_paths or [])]
    perms: dict[str, Any] = {"allow": allow}
    if deny:
        perms["deny"] = deny

    return {
        "enableTerminalSandbox": True,
        "toolPermission": "proceed-in-sandbox",
        "allowNonWorkspaceAccess": False,
        "trustedWorkspaces": [str(ws_dir), str(st_dir), str(out_dir)],
        "permissions": perms,
    }


def _extract_observed_urls(brain_dir: Path, conv_id: str) -> set[str]:
    """Extract all HTTP(S) URLs observed anywhere in the run's transcript for opt-in URL grounding."""
    urls: set[str] = set()
    if not conv_id:
        return urls
    tpath = resolve_transcript_file(brain_dir=brain_dir, conversation_id=conv_id)
    if tpath is None:
        return urls
    for entry in iter_transcript_entries(tpath):
        blob = json.dumps(entry, ensure_ascii=False)
        for u in _URL_RE.findall(blob):
            urls.add(u.rstrip(".,;:!?"))
    return urls


def _build_worker_prompt(
    config: ServerConfig,
    mission: dict[str, Any],
    ws_dir: Path,
    st_dir: Path,
    out_dir: Path,
    shared_dir: Path,
    peer_snapshots: dict[str, Path],
    *,
    trigger_kind: str,
    check_due_note: str,
) -> str:
    shared_rules = ""
    rules_file = shared_dir / "GEMINI.md"
    if rules_file.exists():
        try:
            shared_rules = (safe_read_text(rules_file) or "").strip()[:6000]
        except ValueError:
            shared_rules = ""

    peer_lines = (
        "\n".join(f"- `{pid}`: `{p}` (read-only snapshot)" for pid, p in sorted(peer_snapshots.items()))
        if peer_snapshots
        else "(none)"
    )

    parts = [
        f"You are executing a scheduled autonomous run for mission `{mission['id']}` ({mission.get('title', '')}).",
        f"Trigger: {trigger_kind}. Network policy: {(mission.get('isolation') or {}).get('network', 'public_only')}.",
        "",
        "SANDBOX DIRECTORIES (your working copies):",
        f"- `workspace/` (cwd): `{ws_dir}` — charter, sources, instructions, scripts (changes always require human approval)",
        f"- `state/`: `{st_dir}` — private scratchpad, cursors, ruled-out items, watching notes",
        f"- `output/`: `{out_dir}` — public deliverable (keep untouched on quiet runs)",
        f"- Readable peer mission outputs:\n{peer_lines}",
    ]
    if (shared_dir / "profile.md").exists():
        parts.append(f"- User profile (read-only): `{shared_dir / 'profile.md'}`")
    if (shared_dir / "taste_log.md").exists():
        parts.append(f"- User taste log (read-only): `{shared_dir / 'taste_log.md'}`")
    if check_due_note:
        parts.extend(["", "PRE-CHECK DELTA NOTE:", check_due_note])
    if shared_rules:
        parts.extend(["", "SHARED MISSION OPERATING RULES (from ~/missions/GEMINI.md):", shared_rules])

    custom_task = ""
    run_prompt_file = ws_dir / "run_prompt.md"
    if run_prompt_file.exists() and not run_prompt_file.is_symlink():
        try:
            custom_task = (safe_read_text(run_prompt_file) or "").strip()[:8000]
        except ValueError:
            custom_task = ""

    if custom_task:
        parts.extend(["", "TASK (from workspace/run_prompt.md):", custom_task])
    else:
        parts.extend(
            [
                "",
                "TASK:",
                "1. Read `charter.md` and `sources.md` in `workspace/`, and inspect `state/` and `output/`.",
                "2. Execute the workflow defined in `charter.md` (using scripts, skills, or in-sandbox subagents as specified).",
                "3. Follow `charter.md` to update `state/` and `output/`, leaving `output/` untouched on quiet runs with nothing new to publish.",
                "4. Keep `workspace/` unchanged unless a deliberate, well-justified rule, source, or script improvement is needed.",
                "5. Finish with a concise plain-text summary of what changed (or why the run was quiet).",
            ]
        )
    return "\n".join(parts)


def _preserve_failure_artifacts(
    config: ServerConfig,
    run_id: str,
    mission: dict[str, Any],
    agy_result: AgyResult,
    partial_diffs: dict[str, RepoDiff],
    overseer_report: str,
) -> Path:
    art_dir = config.db_path.parent / "failed_runs" / run_id
    art_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        art_dir / "run_meta.json",
        {
            "run_id": run_id,
            "mission_id": mission["id"],
            "status": agy_result.status,
            "conversation_id": agy_result.conversation_id,
            "error": agy_result.error,
            "duration_seconds": agy_result.duration_seconds,
        },
        mode=0o600,
    )
    if agy_result.stderr:
        atomic_write_bytes(
            art_dir / "stderr.txt",
            agy_result.stderr.encode("utf-8", errors="replace"),
            mode=0o600,
        )
    if overseer_report:
        atomic_write_bytes(
            art_dir / "overseer_report.md",
            (overseer_report + "\n").encode("utf-8"),
            mode=0o600,
        )
    diff_text = "\n\n".join(
        f"=== {r}/ ===\n{d.unified_diff}" for r, d in partial_diffs.items() if d.unified_diff
    )
    if diff_text:
        atomic_write_bytes(
            art_dir / "partial_diffs.patch",
            diff_text.encode("utf-8", errors="replace"),
            mode=0o600,
        )
    return art_dir


def _cleanup_dir(path: Path) -> None:
    try:
        if path.exists():
            _rmtree_force(path)
    except OSError:
        pass


def execute_mission_run(
    config: ServerConfig,
    store: MissionStore,
    runner: AgyRunner,
    mission: dict[str, Any],
    *,
    trigger_kind: str = "schedule",
    force: bool = False,
    prune_brain_on_success: bool = True,
) -> RunOutcome:
    """Execute one full isolated mission lifecycle from shallow clone through Commit Scrutinizer."""
    mid = str(mission["id"])
    iso = mission.get("isolation") or {}
    network = str(iso.get("network") or "public_only")
    pub_bucket, priv_bucket = _ensure_runs_tmp_buckets(config.runs_tmp_dir)
    run_bucket = pub_bucket if network == "public_only" else priv_bucket

    run_row = store.create_run(mid, trigger_kind=trigger_kind)
    run_dir = run_bucket / f"agy-{run_row.run_id}"
    started_mono = time.monotonic()

    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(run_dir, 0o700)
        except OSError:
            pass

        canonical_repos = {
            rname: mission_repo_dir(config.missions_dir, mid, rname) for rname in REPO_NAMES
        }
        base_heads = {rname: get_head_sha(canonical_repos[rname]) for rname in REPO_NAMES}
        sandbox_repos = {rname: run_dir / rname for rname in REPO_NAMES}
        for rname in REPO_NAMES:
            shallow_clone_repo(canonical_repos[rname], sandbox_repos[rname])

        ws_dir = sandbox_repos["workspace"]
        st_dir = sandbox_repos["state"]
        out_dir = sandbox_repos["output"]

        peer_outputs = resolve_readable_peer_outputs(config.missions_dir, mission)
        peers_dir, shared_dir, peer_snapshots, ro_paths = _stage_readonly_context(
            config, mission, run_dir, peer_outputs
        )

        # 1. Optional 0-LLM pre-check script (`workspace/scripts/check_due.py|sh`, sandboxed via bwrap)
        check_due_note = ""
        if not force:
            should_skip, check_due_note = _run_check_due(
                config, mission, ws_dir, st_dir, out_dir, peers_dir, shared_dir, peer_snapshots
            )
            if should_skip:
                finished = store.finish_run(
                    run_row.run_id,
                    status="skipped",
                    summary=check_due_note,
                )
                return RunOutcome(
                    run=finished or run_row,
                    status="skipped",
                    summary=check_due_note,
                )

        # 2. Build ephemeral sandbox settings with full ~/missions/ & private-bucket masking
        effort = str(iso.get("effort") or "medium")
        idle_timeout = float(iso.get("idle_timeout_seconds") or 300)
        max_duration = int(iso.get("max_duration_seconds") or 1800)

        deny_paths = _collect_sandbox_deny_paths(
            config, mid, run_dir, peer_outputs, network=network
        )
        settings = _build_sandbox_settings(
            ws_dir, st_dir, out_dir, ro_paths, deny_paths, network=network
        )
        prompt = _build_worker_prompt(
            config,
            mission,
            ws_dir,
            st_dir,
            out_dir,
            shared_dir,
            peer_snapshots,
            trigger_kind=trigger_kind,
            check_due_note=check_due_note,
        )
        extra_env = {
            "AGY_SANDBOX_ROOT": str(run_dir),
            "AGY_SANDBOX_MISSION_ID": mid,
            "AGY_SANDBOX_NETWORK": network,
            "AGY_SANDBOX_RO_PATHS": os.pathsep.join(str(p) for p in ro_paths),
        }

        # 3. Run single vanilla `agy --sandbox` worker
        agy_result = runner.run_prompt(
            prompt,
            workspace_dir=ws_dir,
            add_dirs=[st_dir, out_dir],
            sandbox=config.use_agy_sandbox,
            timeout_seconds=max_duration,
            idle_timeout_seconds=idle_timeout,
            bridge_origin=False,
            extra_env=extra_env,
            settings_json=json.dumps(settings),
            effort=effort,
            create_workspace=False,
        )
        elapsed = time.monotonic() - started_mono

        # 4. On Failure / Timeout -> preserve artifacts & invoke On-Failure Overseer
        if agy_result.status != "SUCCESS":
            partial_diffs: dict[str, RepoDiff] = {}
            for rname in REPO_NAMES:
                pdiff, _ = extract_clean_working_tree_diff(
                    rname, canonical_repos[rname], sandbox_repos[rname]
                )
                partial_diffs[rname] = pdiff

            overseer_report = diagnose_failed_run(
                config,
                runner,
                mission,
                agy_result,
                partial_diffs,
                duration_seconds=elapsed,
            )
            art_dir = _preserve_failure_artifacts(
                config,
                run_row.run_id,
                mission,
                agy_result,
                partial_diffs,
                overseer_report,
            )
            final_status = (
                "timeout"
                if (agy_result.status == "TIMEOUT" or "timeout" in (agy_result.error or "").lower())
                else "failed"
            )
            finished = store.finish_run(
                run_row.run_id,
                status=final_status,
                conv_id=agy_result.conversation_id,
                error=agy_result.error or f"agy status={agy_result.status}",
                overseer_report=overseer_report,
                artifacts_dir=str(art_dir),
            )
            return RunOutcome(
                run=finished or run_row,
                status=final_status,
                error=agy_result.error or f"agy status={agy_result.status}",
                overseer_report=overseer_report,
            )

        # 5. On Success -> optional URL grounding extraction + 2-Stage Commit Scrutinizer
        observed_urls: set[str] | None = None
        if bool((mission.get("merge_policy") or {}).get("verify_new_urls_in_transcript", False)):
            observed_urls = _extract_observed_urls(config.agy_brain_dir, agy_result.conversation_id)

        auto_merged: dict[str, str] = {}
        pending_merges: list[PendingMerge] = []
        rejected_repos: dict[str, list[str]] = {}
        scrutiny_results: dict[str, ScrutinyResult] = {}

        for rname in REPO_NAMES:
            diff, payloads = extract_clean_working_tree_diff(
                rname, canonical_repos[rname], sandbox_repos[rname]
            )
            if not diff.has_changes:
                continue

            sr = scrutinize_repo_diff(
                config,
                runner,
                mission,
                rname,
                diff,
                payloads,
                observed_urls=observed_urls,
            )
            scrutiny_results[rname] = sr

            if sr.action == "auto_merge":
                inline_ops = [
                    {
                        "rel_path": ch.rel_path,
                        "action": ch.action,
                        "is_executable": ch.is_executable,
                    }
                    for ch in diff.changes
                ]
                new_sha = apply_staged_ops_and_commit(
                    canonical_repos[rname],
                    inline_ops,
                    inline_payloads=payloads,
                    commit_message=sr.commit_message or f"{mid}: update {rname}/",
                )
                auto_merged[rname] = new_sha
            elif sr.action == "pending_merge":
                staging_dir = config.staging_merges_dir / f"{run_row.run_id}-{rname}"
                file_ops = stage_file_ops(staging_dir, diff.changes, payloads)
                pm = store.create_pending_merge(
                    mission_id=mid,
                    run_id=run_row.run_id,
                    repo_name=rname,
                    risk_level=sr.risk_level,
                    verdict=sr.verdict,
                    summary=sr.summary,
                    findings=sr.findings,
                    diff_text=diff.unified_diff,
                    file_ops=file_ops,
                    staging_dir=str(staging_dir),
                    commit_message=sr.commit_message or f"{mid}: update {rname}/",
                    base_head_sha=base_heads[rname],
                    ttl_seconds=config.pending_merge_ttl_seconds,
                )
                pending_merges.append(pm)
            elif sr.action == "reject":
                rejected_repos[rname] = list(sr.findings)

        summary_parts: list[str] = []
        if agy_result.response:
            summary_parts.append(agy_result.response[:1500])
        if auto_merged:
            summary_parts.append("Auto-merged: " + ", ".join(f"{r}@{s[:7]}" for r, s in auto_merged.items()))
        if pending_merges:
            summary_parts.append(
                "Pending approval: " + ", ".join(f"{pm.repo_name} ({pm.merge_id})" for pm in pending_merges)
            )
        if rejected_repos:
            summary_parts.append("Rejected: " + ", ".join(sorted(rejected_repos.keys())))
        full_summary = "\n".join(summary_parts) or "Run completed with no file changes."

        finished = store.finish_run(
            run_row.run_id,
            status="succeeded",
            conv_id=agy_result.conversation_id,
            summary=full_summary,
        )
        if prune_brain_on_success:
            _prune_ephemeral_conv(config.agy_brain_dir, agy_result.conversation_id)

        return RunOutcome(
            run=finished or run_row,
            status="succeeded",
            summary=full_summary,
            auto_merged=auto_merged,
            pending_merges=pending_merges,
            rejected_repos=rejected_repos,
            scrutiny_results=scrutiny_results,
        )

    except Exception as exc:
        log.exception("Unhandled exception executing mission %s (%s)", mid, run_row.run_id)
        finished = store.finish_run(
            run_row.run_id,
            status="failed",
            error=f"internal execution error: {exc}",
        )
        return RunOutcome(
            run=finished or run_row,
            status="failed",
            error=str(exc),
        )
    finally:
        _cleanup_dir(run_dir)
