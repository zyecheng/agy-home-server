# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Unified fail-closed PreToolUse hook for v3 Autonomous Missions & Bridge Liaison.

Evaluation order (strictly fail-closed):
  1. AGY_WATCHER_BRIEFING=1 (Stage-B Scrutinizer & On-Failure Overseer):
     0-tool lockout. Only synthetic `finish` is allowed (unless NO_FINISH=1).
  2. AGY_SANDBOX_ROOT set (Background Sandboxed Mission Worker):
     - Built-in file/dir tools run in the host `agy` process, so this hook strictly
       confines reads to AGY_SANDBOX_ROOT + AGY_SANDBOX_RO_PATHS and writes to
       AGY_SANDBOX_ROOT/{workspace,state,output}, blocking symlinks, `.git/`,
       `.agents/hooks.json`, `.agents/settings.json`, `mission.json`, and host secrets.
     - `run_command` executes inside `agy --sandbox` Linux namespaces; allowed only
       when cwd is inside AGY_SANDBOX_ROOT and no unsandboxed flags are requested.
     - Web tools (`search_web`, `read_url_content`, `fetch_url`) allowed ONLY when
       AGY_SANDBOX_NETWORK == "public_only".
  3. AGY_BRIDGE_ORIGIN != "bridge" (Direct human CLI / SSH):
     Immediate allow.
  4. AGY_BRIDGE_ORIGIN == "bridge" (Interactive Liaison via Telegram / Web GUI):
     - Hard-deny secret/hook tampering paths.
     - Auto-allow read-only tools inside AGY_BRIDGE_WORKSPACE (if set).
     - Forward mutating/shell tools to localhost Core IPC (`POST /approve`).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked directly by `agy`
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from server.core.config import load_ipc_client_settings, post_bridge_ipc

SAFE_UI_TOOLS = frozenset({"update_steps", "update_focus", "finish"})
READ_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "list_dir",
        "find_by_name",
        "grep_search",
    }
)
WRITE_TOOLS = frozenset(
    {
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "delete_file",
    }
)
WEB_TOOLS = frozenset({"search_web", "read_url_content", "fetch_url"})
TASK_MONITOR_TOOLS = frozenset({"manage_task", "command_status"})
SUBAGENT_COMMS_TOOLS = frozenset({"send_message", "manage_subagents"})
_FORBIDDEN_SUBAGENT_TYPES = frozenset({"browser"})

_PATH_ARG_KEYS = (
    "Path",
    "TargetFile",
    "AbsolutePath",
    "DirectoryPath",
    "SearchPath",
    "File",
    "file_path",
    "path",
    "directory",
)

_FORBIDDEN_WRITE_BASENAMES = frozenset({"mission.json", "ipc.token", "bridge.db"})
_FORBIDDEN_HOST_MARKERS = (
    "/.gemini/",
    "/.ssh/",
    "/.env",
    "/antigravity-oauth-token",
    "/etc/shadow",
)
_UNSANDBOXED_FLAGS = (
    "dangerouslyDisableSandbox",
    "disableSandbox",
    "unsandboxed",
    "BypassSandbox",
)


def _allow() -> dict[str, Any]:
    return {"decision": "allow"}


def _auto_approve() -> dict[str, Any]:
    return {"decision": "auto_approve"}


def _deny(reason: str) -> dict[str, Any]:
    return {"decision": "deny", "reason": reason}


def _norm_posix(p: Path) -> str:
    return p.as_posix().lower() if os.name == "nt" else p.as_posix()


def _extract_path_arg(tool_input: dict[str, Any]) -> str:
    for key in _PATH_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _has_symlink_escape(candidate: Path, allowed_root: Path) -> bool:
    """Return True if candidate or any component inside allowed_root is a symlink."""
    try:
        res_root = allowed_root.resolve()
        res_cand = candidate.resolve()
    except OSError:
        return True
    if not res_cand.is_relative_to(res_root):
        return True
    # Check candidate itself and intermediate parts from allowed_root down
    try:
        rel = candidate.relative_to(allowed_root)
    except ValueError:
        try:
            rel = res_cand.relative_to(res_root)
        except ValueError:
            return True
    cur = allowed_root
    if cur.is_symlink():
        return True
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _is_under_any_root(candidate: Path, roots: list[Path]) -> Path | None:
    """Return matching root if candidate resolves cleanly inside one of roots (no symlink escape)."""
    for root in roots:
        if not root.exists():
            continue
        if root.is_file():
            try:
                if not candidate.is_symlink() and not root.is_symlink() and candidate.resolve() == root.resolve():
                    return root
            except OSError:
                continue
        else:
            if not _has_symlink_escape(candidate, root):
                return root
    return None


def _is_sensitive_host_path(path: Path) -> bool:
    norm = "/" + _norm_posix(path).lstrip("/")
    if any(marker in norm for marker in _FORBIDDEN_HOST_MARKERS):
        return True
    if norm.endswith("/.env") or "/.env." in norm:
        return True
    if norm.startswith("/proc/") or norm == "/proc":
        return True
    return False


def _is_forbidden_write_target(candidate: Path, repo_root: Path) -> str | None:
    try:
        rel = candidate.resolve().relative_to(repo_root.resolve()).as_posix()
    except (OSError, ValueError):
        return "write target escapes writable repository"
    parts = [p for p in rel.split("/") if p]
    if not parts:
        return "cannot overwrite repository root"
    if parts[0] == ".git" or ".git" in parts:
        return "cannot modify .git metadata directly"
    if len(parts) >= 2 and parts[0] == ".agents" and parts[1] in ("hooks.json", "settings.json"):
        return f"cannot modify protected agent config ({rel})"
    if parts[-1] in _FORBIDDEN_WRITE_BASENAMES:
        return f"cannot modify protected file ({parts[-1]})"
    return None


def _resolve_candidate(raw_path: str, cwd: Path) -> Path | None:
    if "\x00" in raw_path:
        return None
    p = Path(raw_path)
    return p if p.is_absolute() else (cwd / p)


def _evaluate_sandbox_mode(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd_str: str,
    env: dict[str, str],
) -> dict[str, Any]:
    sandbox_root_raw = env.get("AGY_SANDBOX_ROOT", "").strip()
    if not sandbox_root_raw:
        return _deny("AGY_SANDBOX_ROOT is empty")
    sandbox_root = Path(sandbox_root_raw)
    if not sandbox_root.is_dir() or sandbox_root.is_symlink():
        return _deny("AGY_SANDBOX_ROOT is missing or invalid")

    writable_roots = [
        sandbox_root / "workspace",
        sandbox_root / "state",
        sandbox_root / "output",
    ]
    ro_paths: list[Path] = [sandbox_root]
    raw_ro = env.get("AGY_SANDBOX_RO_PATHS", "")
    for item in raw_ro.split(os.pathsep):
        cleaned = item.strip()
        if cleaned:
            ro_paths.append(Path(cleaned))

    cwd = Path(cwd_str) if cwd_str else (sandbox_root / "workspace")
    if _is_under_any_root(cwd, [sandbox_root]) is None:
        return _deny("sandbox hook: cwd is outside AGY_SANDBOX_ROOT")

    if tool_name in SAFE_UI_TOOLS:
        return _allow()

    if tool_name in TASK_MONITOR_TOOLS:
        return _allow()

    if tool_name in SUBAGENT_COMMS_TOOLS:
        return _allow()

    if tool_name == "define_subagent":
        if tool_input.get("EnableMCPTools") or tool_input.get("enableMcpTools"):
            return _deny("define_subagent with EnableMCPTools is forbidden in sandbox mode")
        return _allow()

    if tool_name == "invoke_subagent":
        sub_type = str(tool_input.get("TypeName") or tool_input.get("typeName") or "").strip().lower()
        if not sub_type:
            return _deny("invoke_subagent missing TypeName")
        if sub_type in _FORBIDDEN_SUBAGENT_TYPES:
            return _deny(f"subagent type '{sub_type}' is forbidden in sandbox mode")
        ws_mode = str(tool_input.get("Workspace") or tool_input.get("workspace") or "inherit").strip().lower()
        if ws_mode != "inherit":
            return _deny(f"invoke_subagent Workspace='{ws_mode}' is forbidden in sandbox mode (must be 'inherit')")
        return _allow()

    if tool_name in WEB_TOOLS:
        net = env.get("AGY_SANDBOX_NETWORK", "private_none").strip().lower()
        if net == "public_only":
            return _allow()
        return _deny(f"web tool '{tool_name}' denied under network policy '{net}'")

    if tool_name == "run_command":
        for flag in _UNSANDBOXED_FLAGS:
            if tool_input.get(flag):
                return _deny(f"unsandboxed execution flag '{flag}' is forbidden")
        if tool_input.get("Sandbox") is False or tool_input.get("sandbox") is False:
            return _deny("disabling sandbox on run_command is forbidden")
        cmd_cwd_raw = str(tool_input.get("Cwd") or tool_input.get("cwd") or "").strip()
        if cmd_cwd_raw:
            cmd_cwd = _resolve_candidate(cmd_cwd_raw, cwd)
            if cmd_cwd is None or _is_under_any_root(cmd_cwd, [sandbox_root]) is None:
                return _deny("run_command Cwd must stay inside AGY_SANDBOX_ROOT")
        return _allow()

    if tool_name in READ_TOOLS:
        raw_path = _extract_path_arg(tool_input)
        target = cwd if not raw_path else _resolve_candidate(raw_path, cwd)
        if target is None:
            return _deny("invalid path argument")
        if _is_sensitive_host_path(target):
            return _deny(f"access to sensitive host path is forbidden: {target}")
        matched = _is_under_any_root(target, ro_paths)
        if matched is None:
            return _deny(f"read path outside sandbox/read-only allowlist: {raw_path or cwd}")
        # Prevent reading `.git` inside external peer output dirs
        if matched != sandbox_root and matched.is_dir():
            try:
                rel_parts = target.resolve().relative_to(matched.resolve()).parts
                if ".git" in rel_parts:
                    return _deny("reading .git metadata in peer output is forbidden")
            except OSError:
                return _deny("cannot verify peer read path")
        return _allow()

    if tool_name in WRITE_TOOLS:
        raw_path = _extract_path_arg(tool_input)
        if not raw_path:
            return _deny(f"write tool '{tool_name}' missing target path")
        target = _resolve_candidate(raw_path, cwd)
        if target is None:
            return _deny("invalid write path")
        if _is_sensitive_host_path(target):
            return _deny("write to sensitive host path is forbidden")
        matched_repo = _is_under_any_root(target, writable_roots)
        if matched_repo is None:
            return _deny(
                f"write path '{raw_path}' outside writable sandbox repos (workspace/state/output)"
            )
        reason = _is_forbidden_write_target(target, matched_repo)
        if reason:
            return _deny(reason)
        return _allow()

    return _deny(f"tool '{tool_name}' is not permitted in sandboxed mission runs")


def _evaluate_bridge_mode(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd_str: str,
    conversation_id: str,
    env: dict[str, str],
) -> dict[str, Any]:
    if tool_name in SAFE_UI_TOOLS:
        return _allow()

    cwd = Path(cwd_str) if cwd_str else Path.cwd()
    raw_path = _extract_path_arg(tool_input)
    target = _resolve_candidate(raw_path, cwd) if raw_path else None

    # Always block writes to secrets / hook configs even in interactive Alpha bridge mode
    if tool_name in WRITE_TOOLS and target is not None:
        if _is_sensitive_host_path(target):
            return _deny("modifying sensitive host files/configs is forbidden via bridge")
        norm = _norm_posix(target)
        if norm.endswith("/.agents/hooks.json") or norm.endswith("/.agents/settings.json"):
            return _deny("modifying .agents/hooks.json or settings.json is forbidden via bridge")
        if target.name in ("ipc.token", "bridge.db"):
            return _deny(f"modifying {target.name} directly is forbidden via bridge")

    # Auto-allow safe reads across bridge workspace + configured read roots (e.g. ~/alpha and ~/missions)
    if tool_name in READ_TOOLS:
        ro_roots: list[Path] = []
        bridge_ws = env.get("AGY_BRIDGE_WORKSPACE", "").strip()
        if bridge_ws:
            ws_root = Path(bridge_ws)
            ro_roots.append(ws_root)
            for shared in ("GEMINI.md", "profile.md", "taste_log.md"):
                sp = ws_root.parent / shared
                if sp.exists():
                    ro_roots.append(sp)
        raw_read_roots = env.get("AGY_BRIDGE_READ_ROOTS", "")
        for item in raw_read_roots.split(os.pathsep):
            cleaned = item.strip()
            if cleaned:
                ro_roots.append(Path(cleaned))
        check_target = target or cwd
        if _is_sensitive_host_path(check_target):
            return _deny("reading sensitive host path is forbidden via bridge")
        if ro_roots and _is_under_any_root(check_target, ro_roots):
            return _auto_approve()

    # Forward everything else to Core localhost IPC /approve
    try:
        ipc_host, ipc_port, token_path, approval_timeout = load_ipc_client_settings(_REPO_ROOT)
    except Exception as exc:
        return _deny(f"bridge IPC settings unavailable: {exc}")

    payload = {
        "tool_name": tool_name,
        "tool_input": tool_input,
        "conversation_id": conversation_id,
        "binding_id": env.get("AGY_BRIDGE_BINDING_ID", ""),
        "cwd": cwd_str,
    }
    status_code, resp = post_bridge_ipc(
        ipc_host,
        ipc_port,
        token_path,
        "/approve",
        payload,
        timeout=approval_timeout + 10.0,
    )
    decision = str(resp.get("decision") or "").strip().lower()
    if status_code == 200 and decision in ("allow", "auto_approve"):
        return _auto_approve() if decision == "auto_approve" else _allow()
    reason = str(resp.get("reason") or resp.get("error") or f"approval denied (http={status_code})")
    return _deny(reason)


def _extract_tool_call(payload: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Extract `(tool_name, tool_args)` from Antigravity's `toolCall` or flat payload formats."""
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        name = str(tool_call.get("name") or tool_call.get("toolName") or "").strip()
        raw_args = tool_call.get("args")
        if raw_args is None:
            raw_args = tool_call.get("arguments")
        if raw_args is None:
            return name, {}
        return (name, raw_args) if isinstance(raw_args, dict) else (name, None)

    name = str(
        payload.get("tool_name") or payload.get("toolName") or payload.get("name") or ""
    ).strip()
    raw_input = (
        payload.get("tool_input")
        if payload.get("tool_input") is not None
        else payload.get("toolInput")
        if payload.get("toolInput") is not None
        else payload.get("arguments")
    )
    if raw_input is None:
        return name, {}
    return (name, raw_input) if isinstance(raw_input, dict) else (name, None)


def evaluate_hook_request(
    payload: dict[str, Any],
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Pure decision engine for PreToolUse payloads (easy to unit test directly)."""
    cur_env = dict(os.environ) if env is None else env
    tool_name, tool_input = _extract_tool_call(payload)
    cwd_str = str(payload.get("cwd") or "").strip()
    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()

    if not tool_name:
        return _deny("missing toolCall.name in PreToolUse payload")
    if tool_input is None:
        return _deny("invalid toolCall.args (must be JSON object)")

    # 1. 0-Tool Briefing / Scrutinizer / Overseer lockout (highest precedence)
    if cur_env.get("AGY_WATCHER_BRIEFING") == "1":
        if tool_name == "finish" and cur_env.get("AGY_WATCHER_BRIEFING_NO_FINISH") != "1":
            return _auto_approve()
        return _deny("0-tool mode: tool execution is disabled")

    # 2. Background sandboxed mission worker
    if cur_env.get("AGY_SANDBOX_ROOT"):
        return _evaluate_sandbox_mode(tool_name, tool_input, cwd_str, cur_env)

    # 3. Direct vanilla CLI / SSH session
    if cur_env.get("AGY_BRIDGE_ORIGIN") != "bridge":
        return _allow()

    # 4. Interactive Bridge Liaison session
    return _evaluate_bridge_mode(tool_name, tool_input, cwd_str, conv_id, cur_env)


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            decision = _deny("PreToolUse payload must be a JSON object")
        else:
            decision = evaluate_hook_request(payload)
    except Exception as exc:
        decision = _deny(f"hook_approve internal error (fail-closed): {exc}")
    sys.stdout.write(json.dumps(decision) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
