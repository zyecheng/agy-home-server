# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Shared helpers for v3 Milestone 1 tests."""

from __future__ import annotations

from pathlib import Path

from server.core.config import ServerConfig


def make_test_config(
    tmp: Path,
    *,
    agy_bin: str = "agy",
    tailscale_users: frozenset[str] = frozenset(),
    use_agy_sandbox: bool = False,
    max_concurrent_runs: int = 2,
    pending_merge_ttl_seconds: int = 7 * 86400,
) -> ServerConfig:
    missions_dir = tmp / "missions"
    missions_dir.mkdir(parents=True, exist_ok=True)
    (missions_dir / "GEMINI.md").write_text("# Shared Rules\nBe concise and factual.\n", encoding="utf-8")
    (missions_dir / "profile.md").write_text("# Profile\nTest user.\n", encoding="utf-8")
    data_dir = tmp / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    runs_tmp = tmp / "runs_tmp"
    runs_tmp.mkdir(parents=True, exist_ok=True)
    return ServerConfig(
        missions_dir=missions_dir,
        db_path=data_dir / "bridge.db",
        ipc_host="127.0.0.1",
        ipc_port=0,
        ipc_token_path=data_dir / "ipc.token",
        agy_bin=agy_bin,
        agy_model="",
        agy_brain_dir=tmp / "brain",
        agy_timeout_seconds=30,
        timezone_name="America/Los_Angeles",
        runs_tmp_dir=runs_tmp,
        max_concurrent_runs=max_concurrent_runs,
        scheduler_poll_seconds=1.0,
        scrutinizer_timeout_seconds=30,
        overseer_timeout_seconds=30,
        pending_merge_ttl_seconds=pending_merge_ttl_seconds,
        tailscale_allowed_users=tailscale_users,
        use_agy_sandbox=use_agy_sandbox,
    )
