# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Append-only, bounded per-mission JSONL ledgers with monotonic sequence numbers."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from .schema import (
    MissionValidationError,
    _atomic_write_bytes,
    _verify_direct_child,
    iso_now_utc,
    ledger_path,
    validate_mission_id,
)

MAX_LEDGER_LINES = 500
MAX_LEDGER_BYTES = 512 * 1024  # 512 KiB retained window
MAX_LEDGER_READ_BYTES = 1024 * 1024  # 1 MiB hard read cap

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _read_raw_ledger_bytes(path: Path, ledger_dir: Path) -> bytes | None:
    """Safely read raw ledger bytes with O_NOFOLLOW, O_NONBLOCK, S_ISREG, and byte cap."""
    target = _verify_direct_child(path, ledger_dir)
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MissionValidationError(f"Cannot safely open ledger {target.name}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MissionValidationError(f"Refusing non-regular ledger file: {target.name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_LEDGER_READ_BYTES:
                raise MissionValidationError(
                    f"Ledger {target.name} exceeds {MAX_LEDGER_READ_BYTES:,}-byte read cap"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _parse_ledger_lines(raw: bytes) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        seq = obj.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            continue
        entries.append(obj)
    entries.sort(key=lambda e: int(e["seq"]))
    return entries


def read_ledger_entries(
    ledger_dir: Path,
    mission_id: str,
    *,
    after_seq: int = 0,
    limit: int | None = None,
    tail: int | None = None,
) -> list[dict[str, Any]]:
    """Read ledger entries strictly inside ledger_dir with seq > after_seq.

    - If `tail` is set, returns the newest `tail` matching entries (chronological order).
    - Else if `limit` is set, returns the oldest `limit` matching entries.
    """
    mid = validate_mission_id(mission_id)
    if not ledger_dir.exists():
        return []
    if ledger_dir.is_symlink():
        raise MissionValidationError(f"Refusing symlink ledger directory: {ledger_dir}")
    path = ledger_path(ledger_dir, mid)
    raw = _read_raw_ledger_bytes(path, ledger_dir)
    if not raw:
        return []

    filtered = [e for e in _parse_ledger_lines(raw) if int(e["seq"]) > int(after_seq)]
    if tail is not None:
        return filtered[-max(0, int(tail)) :] if int(tail) > 0 else []
    if limit is not None:
        return filtered[: max(0, int(limit))]
    return filtered


def get_latest_ledger_seq(ledger_dir: Path, mission_id: str) -> int:
    """Return the highest monotonic seq present in the mission's ledger (0 if empty/absent)."""
    entries = read_ledger_entries(ledger_dir, mission_id, after_seq=0)
    return int(entries[-1]["seq"]) if entries else 0


def compute_bootstrap_cursor(
    ledger_dir: Path,
    mission_id: str,
    *,
    lookback: int | str = 10,
) -> int:
    """Compute initial consumer cursor_seq for a new downstream subscription.

    - lookback == "all" or lookback < 0 -> 0 (process all retained ledger history)
    - lookback == 0 -> latest_seq (strictly future items only)
    - lookback > 0 -> cursor positioned to read the newest `lookback` entries
    """
    entries = read_ledger_entries(ledger_dir, mission_id, after_seq=0)
    if not entries:
        return 0
    if isinstance(lookback, str):
        if lookback.strip().lower() == "all":
            return 0
        try:
            n = int(lookback.strip())
        except ValueError:
            n = 10
    else:
        n = int(lookback)
    if n < 0:
        return 0
    if n == 0:
        return int(entries[-1]["seq"])
    if len(entries) <= n:
        return 0
    return int(entries[-n - 1]["seq"])


def _encode_bounded_jsonl(
    entries: list[dict[str, Any]],
    *,
    max_lines: int = MAX_LEDGER_LINES,
    max_bytes: int = MAX_LEDGER_BYTES,
) -> bytes:
    """Serialize newest entries within both line-count and byte-size bounds."""
    trimmed = entries[-max(1, int(max_lines)) :]
    encoded_lines = [
        (json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        for e in trimmed
    ]
    total = sum(len(b) for b in encoded_lines)
    start_idx = 0
    while total > max_bytes and start_idx < len(encoded_lines) - 1:
        total -= len(encoded_lines[start_idx])
        start_idx += 1
    return b"".join(encoded_lines[start_idx:])


def append_ledger_items(
    ledger_dir: Path,
    mission_id: str,
    items: list[dict[str, Any]],
    *,
    next_seq: int = 1,
    ts: str | None = None,
    max_lines: int = MAX_LEDGER_LINES,
    max_bytes: int = MAX_LEDGER_BYTES,
) -> tuple[list[dict[str, Any]], int]:
    """Atomically append normalized items to watchers/ledger/<id>.jsonl with monotonic seq.

    Must be called under the mission's per-mission flock.
    Returns (appended_entries, updated_next_seq).
    """
    mid = validate_mission_id(mission_id)
    if ledger_dir.is_symlink():
        raise MissionValidationError(f"Refusing symlink ledger directory: {ledger_dir}")
    ledger_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(ledger_dir, 0o700)
    except OSError:
        pass

    path = ledger_path(ledger_dir, mid)
    existing_raw = _read_raw_ledger_bytes(path, ledger_dir)
    existing = _parse_ledger_lines(existing_raw) if existing_raw else []
    existing_max = int(existing[-1]["seq"]) if existing else 0
    cur_seq = max(1, int(next_seq or 1), existing_max + 1)

    valid_items = [it for it in items if isinstance(it, dict)]
    if not valid_items:
        return [], cur_seq

    stamp = ts or iso_now_utc()
    new_entries: list[dict[str, Any]] = []
    for it in valid_items:
        rec = {
            "seq": cur_seq,
            "ts": stamp,
            "source_id": mid,
            "item_id": str(it.get("id") or "")[:128],
            "key": str(it.get("key") or "")[:80],
            "title": str(it.get("title") or "")[:200],
            "url": str(it.get("url") or "")[:400],
            "summary": str(it.get("summary") or "")[:500],
        }
        new_entries.append(rec)
        cur_seq += 1

    combined = existing + new_entries
    encoded = _encode_bounded_jsonl(combined, max_lines=max_lines, max_bytes=max_bytes)
    _atomic_write_bytes(path, ledger_dir, encoded, exclusive=False)
    return new_entries, cur_seq
