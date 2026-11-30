#!/usr/bin/env python3
# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Antigravity PreToolUse hook for interactive Telegram Approve / Deny buttons
and Stage-2 watcher briefing zero-tool lockout.

Evaluation order (STRICTLY FAIL-CLOSED):
1. `AGY_WATCHER_BRIEFING == "1"` -> hard-deny 100% of tools immediately (before
   checking `AGY_BRIDGE_ORIGIN` or `SAFE_READ_ONLY_TOOLS` — zero local file reads,
   zero shell, zero writes, zero network, zero MCP!).
2. Non-bridge sessions (`AGY_BRIDGE_ORIGIN != "bridge"`) -> `allow` so normal
   interactive SSH TUI prompts apply.
3. Bridge-driven interactive runs (`AGY_BRIDGE_ORIGIN == "bridge"`):
   - Vetted read-only local tools pass through with `allow`.
   - All other tools forward to authenticated localhost `POST /approve` for
     Telegram `[Approve]` / `[Deny]` confirmation.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Explicit allowlist of vetted read-only local inspection tools for interactive bridge turns.
SAFE_READ_ONLY_TOOLS = frozenset(
    {
        "view_file",
        "read_file",
        "list_dir",
        "find_by_name",
        "grep_search",
        "list_permissions",
    }
)

# UI-only progress/checklist tools with zero filesystem, network, or shell side-effects.
SAFE_UI_TOOLS = frozenset({"update_steps", "update_focus"})

# Read-only / preview `python3 -m server.watchers <subcmd>` actions safe to auto-approve
# during interactive bridge turns (strictly single-command, zero shell chaining/redirection,
# and NEVER active under AGY_WATCHER_BRIEFING=1). Mutating actions (`topic`, `run`, `replay`)
# ALWAYS remain gated behind Telegram `[Approve]` / `[Deny]`.
SAFE_WATCHER_SUBCOMMANDS = frozenset(
    {
        "probe",
        "validate",
        "validate-graph",
        "graph-preview",
        "dry-run",
        "--help",
        "-h",
    }
)
_SAFE_PYTHON_BINS = frozenset({"python3", "python", "/usr/bin/python3"})
_BANNED_SHELL_CHARS = frozenset(";|&$`><\n\r\x00\\")
_PYTHONPATH_ASSIGN_RE = re.compile(r"^PYTHONPATH=([A-Za-z0-9_./:-]+)$")
_SAFE_PYTHONPATH_EXPAND_PREFIX_RE = re.compile(
    r'^PYTHONPATH=(?:"(?:\$\{PYTHONPATH:\+\$PYTHONPATH:\}|\$PYTHONPATH:)([A-Za-z0-9_./:-]+)"'
    r"|(?:\$\{PYTHONPATH:\+\$PYTHONPATH:\}|\$PYTHONPATH:)([A-Za-z0-9_./:-]+))\s+"
)
_MAX_SAFE_CMD_LEN = 4000
_MAX_SEARCH_QUERY_LEN = 300
_MAX_SEARCH_DOMAIN_LEN = 120

_PATH_ARG_KEYS = (
    "Path",
    "AbsolutePath",
    "TargetFile",
    "DirectoryPath",
    "SearchPath",
    "SearchDirectory",
    "FilePath",
    "file_path",
    "path",
    "dir",
    "directory",
)


def _load_alpha_workspace(repo_root: Path) -> Path:
    from server.config import parse_dotenv, resolve_env_file

    env_file = resolve_env_file(repo_root)
    env_vals = parse_dotenv(env_file) if env_file is not None else {}
    raw = os.environ.get("ALPHA_WORKSPACE") or env_vals.get("ALPHA_WORKSPACE") or ""
    if raw.strip():
        return Path(raw.strip())
    return Path.home() / "alpha-assistant"


def _is_hard_denied_read_target(resolved: Path, alpha_ws: Path, repo_root: Path) -> str | None:
    """Block reads targeting bridge secrets, DB, OAuth tokens, /proc, or raw watcher caches."""
    norm = str(resolved).replace("\\", "/")
    if norm == "/proc" or norm.startswith("/proc/"):
        return "Reading /proc is blocked during bridge sessions."

    # Raw Stage-1 untrusted pending caches and ledgers MUST never enter interactive Alpha context (CaMeL)
    state_dir = (alpha_ws / "watchers" / "state").resolve()
    if resolved == state_dir or (
        resolved.is_relative_to(state_dir) and resolved.name.endswith(".pending.json")
    ):
        return "Reading raw watcher pending caches is blocked by CaMeL isolation."

    ledger_dir = (alpha_ws / "watchers" / "ledger").resolve()
    if resolved == ledger_dir or resolved.is_relative_to(ledger_dir):
        return "Reading raw watcher ledgers is blocked by CaMeL isolation."

    # Bridge secrets, SQLite DB, IPC tokens, and Antigravity OAuth credentials
    repo_res = repo_root.resolve()
    for sensitive in (
        repo_res / ".env",
        repo_res / "data",
        repo_res / "watcher-ipc",
        (Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").resolve(),
    ):
        try:
            s_res = sensitive.resolve()
        except OSError:
            continue
        if resolved == s_res or resolved.is_relative_to(s_res):
            return "Reading bridge secrets/credentials is blocked during bridge sessions."
    return None


def _evaluate_safe_read_tool(
    tool_name: str,
    tool_args: dict,
    *,
    alpha_ws: Path,
    repo_root: Path,
) -> tuple[str, str]:
    """Return ('allow'|'deny'|'prompt', reason) for SAFE_READ_ONLY_TOOLS."""
    if tool_name == "list_permissions":
        return "allow", ""

    raw_paths: list[str] = []
    for k in _PATH_ARG_KEYS:
        v = tool_args.get(k)
        if isinstance(v, str) and v.strip():
            raw_paths.append(v.strip())

    # If a read tool omits any recognizable path arg, require Telegram approval instead of auto-allowing
    if not raw_paths:
        return "prompt", ""

    ws_resolved = alpha_ws.resolve()
    all_inside_ws = True
    for raw in raw_paths:
        cand = Path(raw)
        if not cand.is_absolute():
            cand = ws_resolved / cand
        try:
            resolved = cand.resolve()
        except OSError:
            return "deny", "Unresolvable path argument (fail-closed)."

        deny_reason = _is_hard_denied_read_target(resolved, ws_resolved, repo_root)
        if deny_reason:
            return "deny", deny_reason

        if not resolved.is_relative_to(ws_resolved):
            all_inside_ws = False

    if all_inside_ws:
        return "allow", ""
    return "prompt", ""


def _is_safe_search_web_args(tool_args: dict) -> bool:
    """Validate bounded read-only `search_web` arguments for interactive bridge turns."""
    query = tool_args.get("query")
    if not isinstance(query, str):
        return False
    q = query.strip()
    if not q or len(q) > _MAX_SEARCH_QUERY_LEN or "\x00" in q:
        return False
    domain = tool_args.get("domain")
    if domain is not None:
        if not isinstance(domain, str):
            return False
        d = domain.strip()
        if len(d) > _MAX_SEARCH_DOMAIN_LEN or "\x00" in d or any(c.isspace() for c in d):
            return False
    return True


def _is_safe_readonly_watcher_command(cmd: str, *, repo_root: Path) -> bool:
    """Return True ONLY for single, strictly read-only/preview `server.watchers` CLI commands.

    Rejects all shell chaining, piping, subshells, redirection, command substitution,
    `PYTHONPATH` hijacking, and mutating watcher subcommands (`topic`, `run`, `replay`).
    """
    if not isinstance(cmd, str):
        return False
    stripped = cmd.strip()
    if not stripped or len(stripped) > _MAX_SAFE_CMD_LEN:
        return False

    # Allow the standard bash idiom `PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}<repo_root>" ...`
    # ONLY when the current environment has NO `PYTHONPATH` set (so `$PYTHONPATH` cannot hijack
    # imports) and `<repo_root>` resolves strictly to our own `repo_root`.
    remainder = stripped
    m_exp = _SAFE_PYTHONPATH_EXPAND_PREFIX_RE.match(stripped)
    if m_exp is not None:
        if os.environ.get("PYTHONPATH", "").strip():
            return False
        raw_pp = m_exp.group(1) or m_exp.group(2) or ""
        if ".." in raw_pp.replace("\\", "/").split("/"):
            return False
        try:
            if Path(raw_pp).resolve() != repo_root.resolve():
                return False
        except OSError:
            return False
        remainder = stripped[m_exp.end() :].lstrip()
        if not remainder:
            return False

    in_single = False
    in_double = False
    for ch in remainder:
        if ch in _BANNED_SHELL_CHARS:
            return False
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch in ("(", ")") and not in_single and not in_double:
            return False
    if in_single or in_double:
        return False

    try:
        tokens = shlex.split(remainder, posix=True)
    except ValueError:
        return False
    if not tokens:
        return False

    idx = 0
    if m_exp is None:
        m_pp = _PYTHONPATH_ASSIGN_RE.match(tokens[0])
        if m_pp is not None:
            raw_pp = m_pp.group(1)
            if ".." in raw_pp.replace("\\", "/").split("/"):
                return False
            try:
                if Path(raw_pp).resolve() != repo_root.resolve():
                    return False
            except OSError:
                return False
            idx = 1

    if len(tokens) < idx + 4:
        return False
    if tokens[idx] not in _SAFE_PYTHON_BINS:
        return False
    if tokens[idx + 1] != "-m" or tokens[idx + 2] != "server.watchers":
        return False

    subcmd = tokens[idx + 3]
    if subcmd in SAFE_WATCHER_SUBCOMMANDS:
        return True
    # Allow strictly read-only `--help` / `-h` inspection on any subcommand path
    # (e.g. `python3 -m server.watchers topic --help`, `... topic delete --help`)
    tail = tokens[idx + 3 :]
    if len(tail) >= 2 and tail[-1] in ("--help", "-h"):
        if all(re.fullmatch(r"[a-z][a-z0-9-]*", t) for t in tail[:-1]):
            return True
    return False


def _emit(decision: str, reason: str = "") -> int:
    out: dict[str, str] = {"decision": decision}
    if reason:
        out["reason"] = reason
    print(json.dumps(out))
    return 0


def main() -> int:
    # 1. CaMeL Stage-2 watcher briefing lockout: evaluated FIRST, denies 100% of real tools
    #    (allows ONLY the synthetic `finish` tool used by `agy --json-schema` structured output).
    if os.environ.get("AGY_WATCHER_BRIEFING", "") == "1":
        try:
            raw_b = sys.stdin.read().strip()
            payload_b = json.loads(raw_b) if raw_b else {}
            tc_b = payload_b.get("toolCall") if isinstance(payload_b, dict) else None
            if isinstance(tc_b, dict) and str(tc_b.get("name") or "").strip() == "finish":
                return _emit("auto_approve")
        except Exception:
            pass
        return _emit(
            "deny",
            "All tools are disabled during watcher briefing (AGY_WATCHER_BRIEFING=1).",
        )

    # 2. Only gate bridge-driven headless turns; leave interactive SSH TUI alone
    if os.environ.get("AGY_BRIDGE_ORIGIN", "") != "bridge":
        return _emit("allow")

    try:
        raw = sys.stdin.read().strip()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict):
            return _emit("deny", "Invalid PreToolUse hook payload (fail-closed).")

        tool_call = payload.get("toolCall")
        if not isinstance(tool_call, dict):
            return _emit("deny", "Missing toolCall in PreToolUse payload (fail-closed).")

        tool_name = str(tool_call.get("name") or "").strip()
        if not tool_name:
            return _emit("deny", "Missing tool name in PreToolUse payload (fail-closed).")

        raw_args = tool_call.get("args")
        if raw_args is None:
            tool_args: dict = {}
        elif isinstance(raw_args, dict):
            tool_args = raw_args
        else:
            return _emit("deny", "Invalid toolCall args (must be JSON object, fail-closed).")

        if tool_name in SAFE_READ_ONLY_TOOLS:
            alpha_ws = _load_alpha_workspace(REPO_ROOT)
            read_dec, read_reason = _evaluate_safe_read_tool(
                tool_name, tool_args, alpha_ws=alpha_ws, repo_root=REPO_ROOT
            )
            if read_dec == "allow":
                return _emit("allow")
            if read_dec == "deny":
                return _emit("deny", read_reason)

        if tool_name in SAFE_UI_TOOLS:
            return _emit("auto_approve")

        if tool_name == "search_web" and _is_safe_search_web_args(tool_args):
            return _emit("auto_approve")

        if tool_name == "run_command":
            raw_cmd = tool_args.get("CommandLine") or tool_args.get("command") or ""
            if _is_safe_readonly_watcher_command(raw_cmd, repo_root=REPO_ROOT):
                return _emit("auto_approve")

        from server.config import load_ipc_client_settings, post_bridge_ipc

        url_host, ipc_port, token_path, approval_timeout = load_ipc_client_settings(REPO_ROOT)
        code, result = post_bridge_ipc(
            url_host,
            ipc_port,
            token_path,
            "/approve",
            {
                "conversationId": str(payload.get("conversationId") or ""),
                "bindingId": os.environ.get("AGY_BRIDGE_BINDING_ID", ""),
                "toolCall": {"name": tool_name, "args": tool_args},
            },
            timeout=max(10.0, approval_timeout + 8.0),
        )
        if code != 200:
            err = str(result.get("error") or f"HTTP {code}")
            return _emit("deny", f"Telegram approval bridge rejected ({err}, fail-closed).")

        decision = str(result.get("decision") or "deny")
        reason = str(result.get("reason") or "")
        if decision != "auto_approve":
            return _emit("deny", reason or "Denied by Telegram approval gate.")
        return _emit("auto_approve", reason)
    except Exception as exc:
        return _emit("deny", f"Telegram approval bridge error (fail-closed): {exc}")


if __name__ == "__main__":
    sys.exit(main())
