# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Parser for Antigravity CLI transcript.jsonl / transcript_full.jsonl logs."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL
)
_BRIDGE_HEADER_RE = re.compile(r"^\[channel:\s*[^\]]+\]\s*\n?", re.IGNORECASE)
_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ALLOWED_TRANSCRIPT_NAMES = frozenset({"transcript.jsonl", "transcript_full.jsonl"})
_MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024  # 64 MiB safety ceiling
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


@dataclass(frozen=True)
class TranscriptStep:
    step_index: int
    step_type: str  # "USER_INPUT" or "PLANNER_RESPONSE"
    text: str
    raw_content: str
    created_at: str


def is_safe_conversation_id(conversation_id: str | None) -> bool:
    return bool(
        conversation_id
        and ".." not in conversation_id
        and _SAFE_CONV_ID_RE.match(conversation_id)
    )


def extract_user_request_text(raw_content: str) -> str:
    """Extract clean user text from Antigravity's <USER_REQUEST> wrapper."""
    match = _USER_REQUEST_RE.search(raw_content)
    text = match.group(1) if match else raw_content
    return text.strip()


def strip_bridge_header(text: str) -> str:
    return _BRIDGE_HEADER_RE.sub("", text, count=1).strip()


def iter_transcript_entries(path: Path | None) -> Iterator[dict]:
    """Yield parsed JSON dict entries from a regular non-symlink transcript JSONL file."""
    if path is None:
        return
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return
    except OSError:
        os.close(fd)
        return

    bytes_read = 0
    with os.fdopen(fd, "rb") as raw_fh:
        for raw_line in raw_fh:
            bytes_read += len(raw_line)
            if bytes_read > _MAX_TRANSCRIPT_BYTES:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


def _has_symlink_component(base: Path, rel_parts: tuple[str, ...]) -> bool:
    if base.is_symlink():
        return True
    cur = base
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def resolve_transcript_file(
    transcript_path: Path | None = None,
    brain_dir: Path | None = None,
    conversation_id: str | None = None,
) -> Path | None:
    """Resolve transcript_full.jsonl / transcript.jsonl strictly contained in brain_dir."""
    candidates: list[Path] = []
    allowed_root: Path | None = None

    if brain_dir is not None and conversation_id:
        if not is_safe_conversation_id(conversation_id):
            return None
        if _has_symlink_component(brain_dir, (conversation_id, ".system_generated", "logs")):
            return None
        try:
            resolved_brain = brain_dir.resolve()
            logs_dir = brain_dir / conversation_id / ".system_generated" / "logs"
            allowed_root = logs_dir.resolve()
        except OSError:
            return None
        if not allowed_root.is_relative_to(resolved_brain) or allowed_root == resolved_brain:
            return None
        if transcript_path is not None:
            try:
                if (
                    not transcript_path.is_symlink()
                    and transcript_path.name in _ALLOWED_TRANSCRIPT_NAMES
                ):
                    resolved_tp = transcript_path.resolve()
                    if resolved_tp.is_relative_to(allowed_root) and resolved_tp.parent == allowed_root:
                        if resolved_tp.name == "transcript.jsonl":
                            candidates.append(allowed_root / "transcript_full.jsonl")
                        candidates.append(resolved_tp)
            except OSError:
                pass
        candidates.append(logs_dir / "transcript_full.jsonl")
        candidates.append(logs_dir / "transcript.jsonl")
    elif transcript_path is not None and brain_dir is None:
        # Standalone helper usage (e.g., direct path in tests)
        if transcript_path.name == "transcript.jsonl":
            candidates.append(transcript_path.with_name("transcript_full.jsonl"))
        candidates.append(transcript_path)

    for path in candidates:
        try:
            if path.is_symlink():
                continue
            resolved = path.resolve()
        except OSError:
            continue
        if allowed_root is not None and (
            not resolved.is_relative_to(allowed_root)
            or resolved.parent != allowed_root
            or resolved.name not in _ALLOWED_TRANSCRIPT_NAMES
        ):
            continue
        if resolved.is_file():
            return resolved
    return None


def read_steps_after(path: Path, after_step_index: int = -1) -> list[TranscriptStep]:
    """Return DONE USER_INPUT and non-empty PLANNER_RESPONSE steps after watermark."""
    steps: list[TranscriptStep] = []
    for obj in iter_transcript_entries(path):
        step_idx = obj.get("step_index")
        if not isinstance(step_idx, int) or step_idx <= after_step_index:
            continue
        if obj.get("status") != "DONE":
            continue

        step_type = obj.get("type", "")
        if step_type not in ("USER_INPUT", "PLANNER_RESPONSE"):
            continue
        raw = obj.get("content") or obj.get("response") or ""
        if not isinstance(raw, str):
            continue

        clean = (
            extract_user_request_text(raw)
            if step_type == "USER_INPUT"
            else raw.strip()
        )
        if clean:
            steps.append(
                TranscriptStep(
                    step_index=step_idx,
                    step_type=step_type,
                    text=clean,
                    raw_content=raw,
                    created_at=str(obj.get("created_at", "")),
                )
            )

    steps.sort(key=lambda s: s.step_index)
    return steps


def get_latest_step_index(path: Path) -> int:
    """Return the highest step_index present in a transcript file, or -1."""
    latest = -1
    for obj in iter_transcript_entries(path):
        idx = obj.get("step_index")
        if isinstance(idx, int) and idx > latest:
            latest = idx
    return latest
