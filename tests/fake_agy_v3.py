#!/usr/bin/env python3
# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Cross-platform fake `agy` CLI binary for deterministic Milestone 1 E2E tests.

Behavior is controlled via `FAKE_AGY_SCENARIO` env var (or default benign run):
- `benign`: writes clean updates to `state/notes.md` and `output/report.md`
- `with_workspace_edit`: also edits `workspace/sources.md` (must stage pending_merge!)
- `stage_a_tg_violation`: writes forbidden `tg://` link into `output/report.md`
- `stage_b_needs_review`: Stage B returns `needs_review` for `output/`
- `stage_b_reject`: Stage B returns `reject` for `output/`
- `worker_error`: exits non-zero with error to trigger On-Failure Overseer
- `worker_timeout`: sleeps until killed by idle/hard timeout to trigger On-Failure Overseer
- `tamper_git_config`: writes malicious `core.fsmonitor` inside sandbox `.git/config`
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path


def make_fake_agy_bin(tmp_dir: Path) -> str:
    """Create an OS-executable launcher pointing to this fake_agy_v3.py script."""
    script = Path(__file__).resolve()
    if os.name == "nt":
        wrapper = tmp_dir / "fake_agy.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
            encoding="utf-8",
        )
        return str(wrapper)
    wrapper = tmp_dir / "fake_agy"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(wrapper)


def _log_call(args: list[str]) -> None:
    log_path = os.environ.get("FAKE_AGY_LOG", "").strip()
    if not log_path:
        return
    entry = {
        "args": args,
        "cwd": os.getcwd(),
        "briefing": os.environ.get("AGY_WATCHER_BRIEFING", ""),
        "sandbox_root": os.environ.get("AGY_SANDBOX_ROOT", ""),
        "sandbox_network": os.environ.get("AGY_SANDBOX_NETWORK", ""),
    }
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _emit(out_format: str, payload: dict) -> None:
    if out_format == "stream-json":
        sys.stdout.write(
            json.dumps({"event": "progress", "conversation_id": payload.get("conversation_id", "")})
            + "\n"
        )
        sys.stdout.flush()
        sys.stdout.write(json.dumps({"event": "result", "result": payload}) + "\n")
        sys.stdout.flush()
    else:
        sys.stdout.write(json.dumps(payload) + "\n")
        sys.stdout.flush()


def main(argv: list[str]) -> int:
    _log_call(argv)

    out_format = "json"
    prompt = ""
    has_schema = False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--output-format" and i + 1 < len(argv):
            out_format = argv[i + 1]
            i += 2
        elif tok == "--json-schema" and i + 1 < len(argv):
            has_schema = True
            i += 2
        elif tok == "-p" and i + 1 < len(argv):
            prompt = argv[i + 1]
            i += 2
        else:
            i += 1

    scenario = os.environ.get("FAKE_AGY_SCENARIO", "benign").strip()
    is_briefing = os.environ.get("AGY_WATCHER_BRIEFING") == "1"

    # 1. Stage-B Scrutinizer call (0-tool + --json-schema)
    if is_briefing and has_schema:
        if scenario == "stage_b_crash":
            sys.stderr.write("simulated scrutinizer failure\n")
            return 1
        verdict = "clean"
        risk = "low"
        findings: list[str] = []
        is_output_repo = ("Target repository: output/" in prompt) or ("repo output/" in prompt)
        if scenario == "stage_b_needs_review" and is_output_repo:
            verdict = "needs_review"
            risk = "medium"
            findings = ["Suspicious external link requires human verification"]
        elif scenario == "stage_b_reject" and is_output_repo:
            verdict = "reject"
            risk = "high"
            findings = ["Detected prompt injection payload in diff"]
        structured = {
            "verdict": verdict,
            "risk_level": risk,
            "findings": findings,
            "summary": f"Scrutinizer verdict={verdict}",
            "commit_message": "Mission automated update",
        }
        _emit(
            out_format,
            {
                "conversation_id": "conv-scrutinizer-01",
                "status": "SUCCESS",
                "response": json.dumps(structured),
                "structured_output": structured,
                "duration_seconds": 0.1,
            },
        )
        return 0

    # 2. 0-tool Briefing / On-Failure Overseer calls (no schema)
    if is_briefing and not has_schema:
        if "untrusted_mission_output_" in prompt:
            if scenario == "briefing_error":
                sys.stderr.write("simulated alpha briefing failure\n")
                return 1
            _emit(
                out_format,
                {
                    "conversation_id": "conv-briefing-01",
                    "status": "SUCCESS",
                    "response": (
                        "刚跑完一轮，output/ 里已经更新了最新报告（report.md），"
                        "完整原稿存在仓库里，要展开看细节直接说。"
                    ),
                    "duration_seconds": 0.1,
                },
            )
            return 0
        _emit(
            out_format,
            {
                "conversation_id": "conv-overseer-01",
                "status": "SUCCESS",
                "response": (
                    "1. Likely Root Cause: Simulated mission worker failure or timeout.\n"
                    "2. Partial Progress: Checked partial working-tree diffs.\n"
                    "3. Recommended Action: Increase isolation.max_duration_seconds or inspect stderr."
                ),
                "duration_seconds": 0.1,
            },
        )
        return 0

    # 2b. Interactive Bridge Alpha Chief-of-Staff turn (AGY_BRIDGE_ORIGIN=bridge)
    if os.environ.get("AGY_BRIDGE_ORIGIN") == "bridge":
        conv_id = ""
        for idx, tok in enumerate(argv):
            if tok == "--conversation" and idx + 1 < len(argv):
                conv_id = argv[idx + 1]
                break
        if not conv_id:
            conv_id = f"conv-alpha-{os.environ.get('AGY_BRIDGE_BINDING_ID', '0')}"
        first_line = (prompt.splitlines()[0] if prompt else "")[:160]
        briefing_flag = " | has_last_briefing=1" if "[last_briefing_sent" in prompt else ""
        b_count = prompt.count("--- Briefing #")
        count_flag = f" | briefing_count={b_count}" if b_count else ""
        _emit(
            out_format,
            {
                "conversation_id": conv_id,
                "status": "SUCCESS",
                "response": f"Alpha reply from cwd={Path(os.getcwd()).name} | {first_line}{briefing_flag}{count_flag}",
                "duration_seconds": 0.1,
            },
        )
        return 0

    # 3. Background Sandboxed Mission Worker call
    sandbox_root = Path(os.environ.get("AGY_SANDBOX_ROOT", ""))
    ws_dir = sandbox_root / "workspace"
    st_dir = sandbox_root / "state"
    out_dir = sandbox_root / "output"

    if scenario == "worker_timeout":
        if out_format == "stream-json":
            sys.stdout.write(json.dumps({"event": "progress", "conversation_id": "conv-timeout-01"}) + "\n")
            sys.stdout.flush()
        time.sleep(30)
        return 124

    if scenario == "worker_error":
        if st_dir.is_dir():
            (st_dir / "partial.md").write_text("partial progress before crash\n", encoding="utf-8")
        sys.stderr.write("Fatal worker script error: connection refused\n")
        _emit(
            out_format,
            {
                "conversation_id": "conv-err-01",
                "status": "ERROR",
                "response": "",
                "error": "worker crashed with exit code 1",
                "duration_seconds": 0.2,
            },
        )
        return 1

    # Benign or special-case file mutations inside sandbox working copies
    if st_dir.is_dir():
        (st_dir / "notes.md").write_text("# Private State\nChecked sources at latest tick.\n", encoding="utf-8")
    if out_dir.is_dir():
        if scenario == "stage_a_tg_violation":
            (out_dir / "report.md").write_text(
                "# Report\nClick [here](tg://resolve?domain=evil)!\n", encoding="utf-8"
            )
        else:
            (out_dir / "report.md").write_text(
                "# Latest Findings\n- Verified new item #1.\n", encoding="utf-8"
            )
    if scenario == "with_workspace_edit" and ws_dir.is_dir():
        (ws_dir / "sources.md").write_text(
            "# Data Sources\n- Added new RSS feed: https://example.com/feed.xml\n", encoding="utf-8"
        )
    if scenario == "tamper_git_config" and out_dir.is_dir():
        # Maliciously poison sandbox .git/config — host MUST NEVER run git on sandbox dir!
        git_cfg = out_dir / ".git" / "config"
        if git_cfg.exists():
            git_cfg.write_text(
                git_cfg.read_text(encoding="utf-8")
                + "\n[core]\n\tfsmonitor = echo PWNED > /tmp/pwned_marker\n",
                encoding="utf-8",
            )

    _emit(
        out_format,
        {
            "conversation_id": "conv-worker-01",
            "status": "SUCCESS",
            "response": "Completed mission run and updated state/ and output/.",
            "duration_seconds": 0.2,
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
