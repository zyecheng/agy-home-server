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
import shlex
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
    "/credentials/",
    "/ipc.token",
    "/antigravity-oauth-token",
    "/etc/shadow",
)
_UNSANDBOXED_FLAGS = (
    "dangerouslyDisableSandbox",
    "disableSandbox",
    "unsandboxed",
    "BypassSandbox",
)
_BANNED_SHELL_CHARS = frozenset("$`><\n\r\x00\\()")
_SAFE_RO_INSPECT_BINS = frozenset({"ls", "stat", "cat", "head", "tail", "wc", "tree"})
_SAFE_RO_SEARCH_BINS = frozenset({"grep", "rg"})
_SAFE_RO_GIT_SUBCMDS = frozenset({"status", "log", "diff", "show", "branch", "rev-parse"})
_SAFE_RO_GIT_BRANCH_FLAGS = frozenset({"-a", "--all", "-r", "--remotes", "-v", "-vv", "--list", "--show-current"})
_SAFE_RO_CLI_SUBCMDS = frozenset({"list", "status", "merges", "validate", "--help", "-h"})
_SAFE_PYTHON_BINS = frozenset({"python3", "python", "/usr/bin/python3"})
_FIND_FORBIDDEN_FLAGS = frozenset(
    {
        "-L",
        "-H",
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-delete",
        "-fprint",
        "-fprint0",
        "-fprintf",
        "-fls",
        "-files0-from",
    }
)
_GREP_NUMERIC_VALUE_FLAGS = frozenset({"-m", "-A", "-B", "-C"})
_GREP_PATTERN_VALUE_FLAGS = frozenset({"-e", "-g", "-t", "-T", "--glob", "--type"})

# Standard read-only host diagnostic binaries (Option 1 — broad host-info allowlist)
_SAFE_RO_HOST_INFO_BINS = frozenset(
    {
        "uname",
        "uptime",
        "nproc",
        "whoami",
        "id",
        "arch",
        "free",
        "lscpu",
        "lsblk",
        "lsmem",
        "vmstat",
        "mpstat",
        "iostat",
        "ps",
        "lsusb",
        "lspci",
        "sensors",
    }
)
_SAFE_RO_PIPE_FILTER_BINS = frozenset({"sort", "uniq", "cut", "tr"})
_SAFE_RO_SYSTEMCTL_SUBCMDS = frozenset(
    {"status", "is-active", "is-enabled", "is-failed", "list-units", "list-unit-files", "list-timers"}
)
_SAFE_RO_IP_OBJECTS = frozenset({"addr", "address", "a", "route", "r", "link", "l", "neigh", "n"})
_SAFE_RO_IP_FORBIDDEN_ACTIONS = frozenset({"add", "del", "delete", "set", "change", "replace", "flush", "netns"})
_SAFE_RO_JOURNALCTL_FORBIDDEN = (
    "--follow",
    "--vacuum",
    "--rotate",
    "--flush",
    "--relinquish-var",
    "--sync",
    "--file",
    "--directory",
    "--update-catalog",
    "--setup-keys",
    "--verify",
)
_SAFE_BRIDGE_HOST_INFO_FILES = frozenset(
    {
        "/etc/os-release",
        "/usr/lib/os-release",
        "/etc/hostname",
        "/proc/cpuinfo",
        "/proc/meminfo",
        "/proc/uptime",
        "/proc/loadavg",
        "/proc/version",
    }
)
_MAX_RO_CMD_LEN = 2000
_MAX_RO_PIPE_STAGES = 6
_MAX_RO_CHAIN_CMDS = 8


def _is_numeric_count(val: str) -> bool:
    s = val.lstrip("+-")
    if not s:
        return False
    idx = 0
    while idx < len(s) and s[idx].isdigit():
        idx += 1
    return idx > 0 and (idx == len(s) or s[idx:].isalpha())


def _is_safe_bridge_host_info_file(path: Path) -> bool:
    """Return True iff path matches one of the explicit non-secret host info files."""
    norm = _norm_posix(path)
    if os.name == "nt" and len(norm) >= 3 and norm[1] == ":":
        norm = norm[2:]
    return norm in _SAFE_BRIDGE_HOST_INFO_FILES


def _bridge_skills_roots(env: dict[str, str]) -> list[Path]:
    """Return existing, non-symlink global skills directory roots readable in bridge mode."""
    override = env.get("AGY_BRIDGE_SKILLS_DIR", "").strip()
    candidates = [Path(override)] if override else [Path.home() / ".gemini" / "config" / "skills"]
    roots: list[Path] = []
    for root in candidates:
        if root.is_dir() and not root.is_symlink():
            roots.append(root)
    return roots


def _is_under_bridge_skills(candidate: Path, skills_roots: list[Path]) -> bool:
    """Return True iff candidate is cleanly inside ~/.gemini/config/skills/ (no symlinks/secrets)."""
    if not skills_roots:
        return False
    if _is_under_any_root(candidate, skills_roots) is None:
        return False
    norm = "/" + _norm_posix(candidate).lstrip("/")
    if any(bad in norm for bad in ("/.ssh/", "/.env", "/antigravity-oauth-token", "/antigravity-cli/")):
        return False
    if candidate.name in ("hooks.json", "settings.json", "ipc.token", "bridge.db"):
        return False
    return True


def _split_safe_pipe_stages(cmd: str) -> list[str] | None:
    """Split a shell command on unquoted single `|` pipes; reject `||`, empty stages, or unclosed quotes."""
    stages: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in cmd:
        if quote is not None:
            if ch == quote:
                quote = None
            buf.append(ch)
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "|":
            stage = "".join(buf).strip()
            if not stage:
                return None
            stages.append(stage)
            buf = []
        else:
            buf.append(ch)
    if quote is not None:
        return None
    last = "".join(buf).strip()
    if not last:
        return None
    stages.append(last)
    return stages if len(stages) <= _MAX_RO_PIPE_STAGES else None


def _split_safe_command_chain(cmd: str) -> list[list[str]] | None:
    """Split a shell command on unquoted `;` / `&&` into pipelines (rejecting single `&` and `||`)."""
    commands: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote is not None:
            if ch == quote:
                quote = None
            buf.append(ch)
            i += 1
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
        elif ch == ";":
            part = "".join(buf).strip()
            if not part:
                return None
            commands.append(part)
            buf = []
            i += 1
        elif ch == "&":
            if i + 1 < n and cmd[i + 1] == "&":
                part = "".join(buf).strip()
                if not part:
                    return None
                commands.append(part)
                buf = []
                i += 2
            else:
                return None
        else:
            buf.append(ch)
            i += 1
    if quote is not None:
        return None
    last = "".join(buf).strip()
    if not last:
        return None
    commands.append(last)
    if len(commands) > _MAX_RO_CHAIN_CMDS:
        return None

    pipelines: list[list[str]] = []
    for sub in commands:
        stages = _split_safe_pipe_stages(sub)
        if not stages:
            return None
        pipelines.append(stages)
    return pipelines


def _is_safe_readonly_stage(
    tokens: list[str],
    *,
    stage_idx: int,
    cwd: Path,
    ro_roots: list[Path],
    skills_roots: list[Path],
    denied_roots: list[Path] | None = None,
) -> bool:
    """Validate a single pipeline stage against Option 1 read-only rules."""
    if not tokens:
        return False

    def _path_ok(raw_p: str, *, allow_host_info: bool = False) -> bool:
        expanded = os.path.expanduser(raw_p)
        cand = _resolve_candidate(expanded, cwd)
        if cand is None:
            return False
        if allow_host_info and _is_safe_bridge_host_info_file(cand):
            return True
        if _is_under_bridge_skills(cand, skills_roots):
            return True
        if _is_sensitive_host_path(cand, extra_denied_roots=denied_roots):
            return False
        return _is_under_any_root(cand, ro_roots) is not None

    prog = Path(tokens[0]).name if "/" in tokens[0] else tokens[0]

    # 1. Read-only `python3 -m server.cli list|status|merges|validate`
    if tokens[0] in _SAFE_PYTHON_BINS:
        if len(tokens) >= 4 and tokens[1] == "-m" and tokens[2] == "server.cli":
            if tokens[3] in _SAFE_RO_CLI_SUBCMDS:
                return True
        return False

    # 2. Read-only `git [-C <ro_path>] status|log|diff|show|branch|rev-parse`
    if prog == "git":
        idx = 1
        target_repo = cwd
        while idx < len(tokens) and tokens[idx].startswith("-"):
            flag = tokens[idx]
            if flag == "-C" and idx + 1 < len(tokens):
                if not _path_ok(tokens[idx + 1]):
                    return False
                target_repo = _resolve_candidate(os.path.expanduser(tokens[idx + 1]), cwd) or cwd
                idx += 2
            elif flag in ("--no-pager",):
                idx += 1
            else:
                return False  # Reject -c config overrides, --git-dir, --work-tree, etc.
        if idx >= len(tokens) or tokens[idx] not in _SAFE_RO_GIT_SUBCMDS:
            return False
        subcmd = tokens[idx]
        if not _path_ok(str(target_repo)):
            return False
        rest = tokens[idx + 1 :]
        if subcmd == "branch":
            for arg in rest:
                if arg in _SAFE_RO_GIT_BRANCH_FLAGS or arg.startswith("--format="):
                    continue
                return False
            return True
        for extra in rest:
            if extra in ("-c",) or extra.startswith(
                ("--ext-diff", "--output", "--exec", "--no-index", "--textconv", "--paginate", "--git-dir", "--work-tree")
            ):
                return False
        return True

    # 3. Read-only `find` (no -exec/-delete/-fprint/-L/-H; leading path args inside ro_roots)
    if prog == "find":
        for tok in tokens[1:]:
            if tok in _FIND_FORBIDDEN_FLAGS or tok.startswith(("-exec", "-ok", "-fprint", "-files0-from")):
                return False
        paths: list[str] = []
        for tok in tokens[1:]:
            if tok.startswith("-") or tok == "!":
                break
            paths.append(tok)
        return all(_path_ok(p) for p in paths) if paths else _path_ok(str(cwd))

    # 4. Read-only `ls`, `stat`, `cat`, `head`, `tail`, `wc`, `tree`
    if prog in _SAFE_RO_INSPECT_BINS:
        paths = []
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if prog in ("head", "tail") and tok in ("-n", "-c") and idx + 1 < len(tokens):
                if not _is_numeric_count(tokens[idx + 1]):
                    return False
                idx += 2
                continue
            if prog == "tree" and tok == "-L" and idx + 1 < len(tokens):
                if not tokens[idx + 1].isdigit():
                    return False
                idx += 2
                continue
            if tok == "--":
                paths.extend(tokens[idx + 1 :])
                break
            if tok.startswith("-"):
                if prog in ("ls", "stat") and (tok in ("-L", "--dereference") or (not tok.startswith("--") and "L" in tok[1:])):
                    return False
                if prog == "tree" and (tok == "-l" or (not tok.startswith("--") and "l" in tok[1:])):
                    return False
                idx += 1
                continue
            paths.append(tok)
            idx += 1
        if not paths:
            # Stdin filter (`... | head -n 5`, `... | wc -l`) is safe on downstream pipe stages
            if stage_idx > 0 and prog in ("cat", "head", "tail", "wc"):
                return True
            return _path_ok(str(cwd))
        allow_host_info = prog in ("cat", "head", "tail", "wc", "stat")
        return all(_path_ok(p, allow_host_info=allow_host_info) for p in paths)

    # 5. Read-only `grep` / `rg` (no --pre/--file/--follow; path args inside ro_roots or safe host files)
    if prog in _SAFE_RO_SEARCH_BINS:
        used_e = False
        positionals: list[str] = []
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok.startswith(("--file", "--pre", "--follow", "--files-from", "--ignore-file", "--search-zip")):
                return False
            if tok.startswith("-") and not tok.startswith("--") and any(ch in tok[1:] for ch in ("f", "L", "z")):
                return False
            if tok in _GREP_NUMERIC_VALUE_FLAGS and idx + 1 < len(tokens):
                if not tokens[idx + 1].isdigit():
                    return False
                idx += 2
                continue
            if tok in _GREP_PATTERN_VALUE_FLAGS and idx + 1 < len(tokens):
                if tok == "-e":
                    used_e = True
                idx += 2
                continue
            if tok == "--":
                positionals.extend(tokens[idx + 1 :])
                break
            if tok.startswith("-"):
                idx += 1
                continue
            positionals.append(tok)
            idx += 1
        path_args = positionals if used_e else positionals[1:]
        if not path_args:
            return True if stage_idx > 0 else _path_ok(str(cwd))
        return all(_path_ok(p, allow_host_info=True) for p in path_args)

    # 6. Pure stdin-only pipe filters (only allowed downstream of a safe stage, no file paths)
    if prog in _SAFE_RO_PIPE_FILTER_BINS:
        if stage_idx == 0:
            return False
        if prog == "sort":
            for tok in tokens[1:]:
                if tok.startswith(("-o", "--output", "--files0-from", "--compress-program")):
                    return False
                if not tok.startswith("-"):
                    return False
            return True
        if prog == "uniq":
            return all(tok.startswith("-") for tok in tokens[1:])
        if prog == "cut":
            idx = 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok in ("-d", "-f", "-c", "-b") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                return False
            return True
        if prog == "tr":
            # `tr` never takes file path arguments — only flags and character sets
            return True

    # 7. Broad read-only host diagnostics & pure stdout separators (Option 1)
    if prog in _SAFE_RO_HOST_INFO_BINS:
        return True

    if prog == "echo":
        # Safe static stdout separator (all $, `, >, <, \, () are already banned)
        return True

    if prog == "hostname":
        # Reject positional args (which attempt to SET the hostname)
        return all(tok.startswith("-") for tok in tokens[1:])

    if prog == "date":
        for tok in tokens[1:]:
            if tok in ("-s", "-f", "-r") or tok.startswith(("--set", "--file", "--reference", "-s", "-f")):
                return False
            if not (tok.startswith("-") or tok.startswith("+")):
                return False
        return True

    if prog == "ss":
        for tok in tokens[1:]:
            if tok in ("-F", "--filter") or tok.startswith(("--filter=", "-F")):
                return False
        return True

    if prog == "top":
        # Only allow non-interactive batch single-shot (`top -bn1` / `top -b -n 1`)
        joined_flags = " ".join(tokens[1:])
        has_batch = "-b" in tokens[1:] or any(t.startswith("-") and not t.startswith("--") and "b" in t[1:] for t in tokens[1:])
        has_iter = "-n" in tokens[1:] or any(t.startswith("-") and not t.startswith("--") and "n" in t[1:] for t in tokens[1:])
        return bool(has_batch and has_iter and len(joined_flags) <= 80)

    if prog == "hostnamectl":
        rest = [t for t in tokens[1:] if not t.startswith("-")]
        return not rest or rest in (["status"], ["hostname"])

    if prog == "timedatectl":
        rest = [t for t in tokens[1:] if not t.startswith("-")]
        return not rest or rest in (["status"], ["show"])

    if prog == "df":
        # `df` only reports mount/disk usage stats, never reads file contents or mutates disk
        return True

    if prog == "du":
        paths = []
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in ("-d", "--max-depth") and idx + 1 < len(tokens):
                if not tokens[idx + 1].isdigit():
                    return False
                idx += 2
                continue
            if tok == "--":
                paths.extend(tokens[idx + 1 :])
                break
            if tok.startswith("-"):
                if tok in ("-L", "--dereference") or (not tok.startswith("--") and "L" in tok[1:]):
                    return False
                idx += 1
                continue
            paths.append(tok)
            idx += 1
        return all(_path_ok(p) for p in paths) if paths else _path_ok(str(cwd))

    if prog == "ip":
        # Allow `ip [flags] addr|route|link|neigh [show|list] [iface]` — never add/del/set/flush
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            idx += 1
        if idx >= len(tokens) or tokens[idx] not in _SAFE_RO_IP_OBJECTS:
            return False
        rest = tokens[idx + 1 :]
        if any(t in _SAFE_RO_IP_FORBIDDEN_ACTIONS for t in rest):
            return False
        return True

    if prog == "systemctl":
        positionals = []
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in ("-n", "--lines", "-t", "--type", "--state") and idx + 1 < len(tokens):
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            positionals.append(tok)
            idx += 1
        return bool(positionals and positionals[0] in _SAFE_RO_SYSTEMCTL_SUBCMDS)

    if prog == "journalctl":
        for tok in tokens[1:]:
            if tok.startswith(_SAFE_RO_JOURNALCTL_FORBIDDEN):
                return False
            if tok.startswith("-") and not tok.startswith("--") and any(ch in tok[1:] for ch in ("f", "D")):
                return False
        return True

    if prog == "tailscale":
        rest = [t for t in tokens[1:] if not t.startswith("-")]
        if not rest:
            return False
        if rest[0] in ("status", "ip", "version", "netcheck"):
            return True
        if rest[:2] == ["serve", "status"]:
            return True
        return False

    return False


def _is_safe_bridge_readonly_command(
    cmd: str,
    *,
    cwd: Path,
    ro_roots: list[Path],
    skills_roots: list[Path] | None = None,
    denied_roots: list[Path] | None = None,
) -> bool:
    """Return True iff `cmd` is a strictly read-only command, `|` pipeline, or `&&`/`;` chain of them."""
    if not isinstance(cmd, str):
        return False
    stripped = cmd.strip()
    if not stripped or len(stripped) > _MAX_RO_CMD_LEN:
        return False
    if any(ch in _BANNED_SHELL_CHARS for ch in stripped):
        return False
    pipelines = _split_safe_command_chain(stripped)
    if not pipelines:
        return False
    s_roots = skills_roots or []
    for stages in pipelines:
        for stage_idx, stage in enumerate(stages):
            try:
                tokens = shlex.split(stage, posix=True)
            except ValueError:
                return False
            if not _is_safe_readonly_stage(
                tokens,
                stage_idx=stage_idx,
                cwd=cwd,
                ro_roots=ro_roots,
                skills_roots=s_roots,
                denied_roots=denied_roots,
            ):
                return False
    return True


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


def _collect_denied_credential_roots(env: dict[str, str]) -> list[Path]:
    """Collect credential/runtime-secret directories & files that must always be hard-denied."""
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(raw: str | Path) -> None:
        s = str(raw).strip()
        if not s:
            return
        if s not in seen:
            seen.add(s)
            roots.append(Path(s))

    for key in ("AGY_CREDENTIALS_DIR", "BRIDGE_ENV_FILE", "BRIDGE_IPC_TOKEN_PATH", "RUNTIME_DIRECTORY"):
        val = env.get(key, "").strip()
        if val:
            _add(val)
    _add(_REPO_ROOT.parent / "credentials")
    if os.name != "nt":
        _add(Path("/run/agy-telegram"))
    return roots


def _path_matches_sensitive_norm(norm: str) -> bool:
    if any(marker in norm for marker in _FORBIDDEN_HOST_MARKERS):
        return True
    if norm.endswith("/.env") or "/.env." in norm:
        return True
    if norm.endswith("/credentials") or "/credentials/" in norm:
        return True
    if norm.endswith("/ipc.token"):
        return True
    if norm == "/run/agy-telegram" or norm.startswith("/run/agy-telegram/"):
        return True
    if norm.startswith("/proc/") or norm == "/proc":
        return True
    return False


def _is_sensitive_host_path(
    path: Path, *, extra_denied_roots: list[Path] | None = None
) -> bool:
    candidates = [path]
    try:
        resolved = path.resolve()
        if resolved != path:
            candidates.append(resolved)
    except OSError:
        pass

    for cand in candidates:
        norm = "/" + _norm_posix(cand).lstrip("/")
        if _path_matches_sensitive_norm(norm):
            return True

    if extra_denied_roots:
        for root in extra_denied_roots:
            root_variants = [root]
            try:
                r_res = root.resolve()
                if r_res != root:
                    root_variants.append(r_res)
            except OSError:
                pass
            for cand in candidates:
                for rv in root_variants:
                    try:
                        if cand == rv or cand.is_relative_to(rv):
                            return True
                    except ValueError:
                        continue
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

    denied_roots = _collect_denied_credential_roots(env)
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
        if _is_sensitive_host_path(target, extra_denied_roots=denied_roots):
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
        if _is_sensitive_host_path(target, extra_denied_roots=denied_roots):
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
        return _auto_approve()

    if tool_name == "command_status":
        return _auto_approve()
    if tool_name == "manage_task":
        action = str(tool_input.get("Action") or tool_input.get("action") or "").strip().lower()
        if action in ("list", "status"):
            return _auto_approve()

    cwd = Path(cwd_str) if cwd_str else Path.cwd()
    raw_path = _extract_path_arg(tool_input)
    target = _resolve_candidate(os.path.expanduser(raw_path), cwd) if raw_path else None

    denied_roots = _collect_denied_credential_roots(env)

    # Always block writes to secrets / hook configs even in interactive Alpha bridge mode
    if tool_name in WRITE_TOOLS and target is not None:
        if _is_sensitive_host_path(target, extra_denied_roots=denied_roots):
            return _deny("modifying sensitive host files/configs is forbidden via bridge")
        norm = _norm_posix(target)
        if norm.endswith("/.agents/hooks.json") or norm.endswith("/.agents/settings.json"):
            return _deny("modifying .agents/hooks.json or settings.json is forbidden via bridge")
        if target.name in ("ipc.token", "bridge.db"):
            return _deny(f"modifying {target.name} directly is forbidden via bridge")

    # Collect configured read roots (e.g. ~/agy-periodic-agent-tasks, ~/alpha, ~/missions) + global skills dir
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
    skills_roots = _bridge_skills_roots(env)

    # Auto-approve safe built-in reads across ~/.gemini/config/skills, safe host-info files, and configured read roots
    # (credentials, .env, ipc.token, ~/.ssh, and ~/.gemini secrets are always hard-denied first)
    if tool_name in READ_TOOLS:
        check_target = target or cwd
        if _is_under_bridge_skills(check_target, skills_roots):
            return _auto_approve()
        if _is_safe_bridge_host_info_file(check_target):
            return _auto_approve()
        if _is_sensitive_host_path(check_target, extra_denied_roots=denied_roots):
            return _deny("reading sensitive host path is forbidden via bridge")
        if ro_roots and _is_under_any_root(check_target, ro_roots):
            return _auto_approve()

    # Auto-approve web search in human-driven Alpha sessions (Option 1)
    if tool_name == "search_web":
        return _auto_approve()

    # Auto-approve strictly read-only subagent orchestration in bridge mode (e.g. review-mission)
    # Any mutating tool inside a subagent still inherits hook_approve.py and routes to /approve.
    if tool_name in SUBAGENT_COMMS_TOOLS:
        return _auto_approve()
    if tool_name == "define_subagent":
        wants_write = bool(tool_input.get("EnableWriteTools") or tool_input.get("enableWriteTools"))
        wants_mcp = bool(tool_input.get("EnableMCPTools") or tool_input.get("enableMcpTools"))
        wants_sub = bool(tool_input.get("EnableSubagentTools") or tool_input.get("enableSubagentTools"))
        if not wants_write and not wants_mcp and not wants_sub:
            return _auto_approve()
    if tool_name == "invoke_subagent":
        sub_type = str(tool_input.get("TypeName") or tool_input.get("typeName") or "").strip().lower()
        ws_mode = str(tool_input.get("Workspace") or tool_input.get("workspace") or "inherit").strip().lower()
        if sub_type and sub_type not in _FORBIDDEN_SUBAGENT_TYPES and ws_mode == "inherit":
            return _auto_approve()

    # Auto-approve strictly read-only shell inspection, host diagnostics, and safe pipes (Option 1)
    if tool_name == "run_command" and ro_roots:
        cmd_str = str(tool_input.get("CommandLine") or tool_input.get("command") or "")
        cmd_cwd_raw = str(tool_input.get("Cwd") or tool_input.get("cwd") or "").strip()
        cmd_cwd = _resolve_candidate(os.path.expanduser(cmd_cwd_raw), cwd) if cmd_cwd_raw else cwd
        if cmd_cwd is not None and _is_safe_bridge_readonly_command(
            cmd_str, cwd=cmd_cwd, ro_roots=ro_roots, skills_roots=skills_roots, denied_roots=denied_roots
        ):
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
