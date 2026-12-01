# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Mission schemas, safe state persistence, path containment, and validation."""

from __future__ import annotations

import json
import os
import re
import stat
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cron import validate_cron_expression
from .ssrf import validate_url_syntax

MISSION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]{1,100}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LOOKBACK_DAYS_RE = re.compile(r"^(\d{1,3})d$", re.IGNORECASE)
_SAFE_ERR_RE = re.compile(r"[^A-Za-z0-9_.:/\- ]+")
MAX_HTTP_DIFF_REGEX_CHARS = 256

VALID_STATUSES = ("scoping", "active", "paused", "archived")
VALID_KINDS = ("rss", "github_releases", "http_diff", "web_scout", "synthesis")
VALID_PRIORITIES = ("normal", "urgent")
VALID_NOTIFY_MODES = ("telegram", "ledger_only")
VALID_TRIGGERS = ("interval", "cron", "on_upstream_delta")
VALID_EFFORTS = ("low", "medium", "high")
VALID_ENTITY_OUTCOMES = ("delivered", "suppressed")
VALID_TRUST_LEVELS = ("untrusted_external", "trusted_user")
VALID_EVENT_KINDS = ("item", "synthesis_summary", "action_result")
VALID_WEB_ACCESS_MODES = ("none", "search_only", "search_and_fetch")
DEFAULT_REPORT_SECTIONS = (
    "Current Snapshot / Shortlist",
    "Open Questions",
    "Ruled Out",
    "Recent Changelog",
)
MAX_REPORT_HISTORY_VERSIONS = 5
MAX_WORKING_NOTE_CHARS = 4_000
MAX_MISSION_CHARTER_CHARS = 8_000
MAX_MISSION_CHARTER_BYTES = 32 * 1024
MAX_SYNTHESIS_SEARCHES_CAP = 5
MAX_SYNTHESIS_FETCHES_CAP = 4
EFFORT_IDLE_TIMEOUTS: dict[str, int] = {"low": 120, "medium": 180, "high": 240}
DEFAULT_MAX_SEARCHES = 5
MAX_SEARCHES_CAP = 15
MAX_SYNTHESIS_SOURCES = 8
MAX_REPORT_CHARS = 24_000
MAX_REPORT_CHARS_CAP = 32_000
MAX_REPORT_READ_BYTES = 128 * 1024

MIN_INTERVAL_MINUTES: dict[str, int] = {
    "rss": 15,
    "github_releases": 15,
    "http_diff": 15,
    "web_scout": 60,
    "synthesis": 15,
}

MAX_STATE_READ_BYTES = 256 * 1024  # 256 KiB
MAX_SEEN_IDS = 500
MAX_KNOWN_ENTITIES = 100
MAX_PENDING_ITEMS = 50
MAX_ACTIVE_MISSIONS = 50
MAX_TOPIC_TITLE_CHARS = 128

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


class MissionValidationError(ValueError):
    """Raised when a mission spec, slug, or file path fails validation."""


def is_valid_mission_id(mission_id: str) -> bool:
    return bool(MISSION_ID_RE.match(mission_id or ""))


def is_valid_github_repo(repo: str) -> bool:
    """Validate GitHub 'owner/repo' rejecting path-traversal segments like '.' or '..'."""
    if not GITHUB_REPO_RE.match(repo or ""):
        return False
    _owner, name = repo.split("/", 1)
    if name in (".", "..") or ".." in name:
        return False
    return True


def validate_mission_id(mission_id: str) -> str:
    clean = (mission_id or "").strip()
    if not is_valid_mission_id(clean):
        raise MissionValidationError(
            f"Invalid mission id {mission_id!r}; must match {MISSION_ID_RE.pattern}"
        )
    return clean


def slugify_title(title: str, existing_ids: set[str] | None = None) -> str:
    """Create a valid, unique mission slug from a human title."""
    raw = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-_")
    base = raw[:48].rstrip("-_") or "mission"
    if not base[0].isalnum():
        base = "m-" + base
    base = base[:56]
    taken = existing_ids or set()
    if base not in taken and is_valid_mission_id(base):
        return base
    for n in range(2, 500):
        cand = f"{base[:58]}-{n}"
        if cand not in taken and is_valid_mission_id(cand):
            return cand
    return f"mission-{uuid.uuid4().hex[:8]}"


def _ensure_contained_path(base_dir: Path, filename: str) -> Path:
    """Resolve filename strictly inside base_dir without allowing symlinks or traversal."""
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        raise MissionValidationError(f"Unsafe filename: {filename!r}")
    if base_dir.is_symlink():
        raise MissionValidationError(f"Refusing symlink directory: {base_dir}")
    resolved_base = base_dir.resolve()
    candidate = base_dir / filename
    if candidate.is_symlink():
        raise MissionValidationError(f"Refusing symlink file: {candidate}")
    resolved_target = candidate.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise MissionValidationError(f"Path escapes base directory: {candidate}")
    return candidate


def _verify_direct_child(path: Path, base_dir: Path) -> Path:
    """Verify caller's path is a direct non-symlink child of base_dir and return the validated Path."""
    if base_dir.is_symlink() or path.parent.is_symlink():
        raise MissionValidationError(f"Refusing symlink directory: {path.parent}")
    if path.parent.resolve() != base_dir.resolve():
        raise MissionValidationError(f"Path escapes base directory: {path}")
    return _ensure_contained_path(base_dir, path.name)


def mission_path(missions_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(missions_dir, f"{mid}.json")


def mission_charter_path(missions_dir: Path, mission_id: str) -> Path:
    """Path to the optional human-readable Mission Charter SSoT (`watchers/missions/<id>.md`)."""
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(missions_dir, f"{mid}.md")


def state_path(state_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(state_dir, f"{mid}.state.json")


def pending_path(state_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(state_dir, f"{mid}.pending.json")


def state_lock_path(state_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(state_dir, f"{mid}.lock")


def trigger_path(triggers_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(triggers_dir, f"{mid}.req")


def ledger_path(ledger_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(ledger_dir, f"{mid}.jsonl")


def report_path(reports_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(reports_dir, f"{mid}.md")


def report_prev_path(reports_dir: Path, mission_id: str) -> Path:
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(reports_dir, f"{mid}.prev.md")


def report_note_path(reports_dir: Path, mission_id: str) -> Path:
    """Return contained path for a synthesis mission's agent-to-future-self epitaph (`<id>.notes.md`)."""
    mid = validate_mission_id(mission_id)
    return _ensure_contained_path(reports_dir, f"{mid}.notes.md")


def report_history_dir(reports_dir: Path, mission_id: str) -> Path:
    """Return validated rolling history directory `reports/.history/<id>` without traversing symlinks."""
    mid = validate_mission_id(mission_id)
    if reports_dir.is_symlink():
        raise MissionValidationError(f"Refusing symlink reports directory: {reports_dir}")
    hist_root = reports_dir / ".history"
    if hist_root.is_symlink():
        raise MissionValidationError(f"Refusing symlink history directory: {hist_root}")
    target = hist_root / mid
    if target.is_symlink():
        raise MissionValidationError(f"Refusing symlink report history dir: {target}")
    resolved_base = reports_dir.resolve()
    if not target.resolve().is_relative_to(resolved_base):
        raise MissionValidationError(f"Report history escapes reports dir: {target}")
    return target


def safe_read_json(
    path: Path,
    base_dir: Path,
    *,
    max_bytes: int = MAX_STATE_READ_BYTES,
) -> dict[str, Any] | None:
    """Read a JSON object safely with O_NOFOLLOW, O_NONBLOCK, S_ISREG, containment, and byte cap."""
    target = _verify_direct_child(path, base_dir)
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MissionValidationError(f"Cannot safely open {target.name}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MissionValidationError(f"Refusing non-regular file: {target.name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MissionValidationError(
                    f"File {target.name} exceeds {max_bytes:,}-byte limit"
                )
            chunks.append(chunk)
    finally:
        os.close(fd)

    try:
        obj = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MissionValidationError(f"Corrupt JSON in {target.name}: {exc}") from exc
    if not isinstance(obj, dict):
        raise MissionValidationError(f"Expected JSON object in {target.name}")
    return obj


def _atomic_write_bytes(
    path: Path,
    base_dir: Path,
    data: bytes,
    *,
    exclusive: bool = False,
) -> Path:
    """Atomically write bytes with mode 0600, O_NOFOLLOW, direct-child containment, and fsync."""
    if base_dir.is_symlink():
        raise MissionValidationError(f"Refusing symlink directory: {base_dir}")
    base_dir.mkdir(parents=True, exist_ok=True)
    target = _verify_direct_child(path, base_dir)
    write_target = (
        target if exclusive else (base_dir / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
    fd = os.open(str(write_target), flags, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except AttributeError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if not exclusive:
            os.replace(write_target, target)
    except Exception:
        try:
            write_target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def atomic_write_json(
    path: Path,
    base_dir: Path,
    payload: dict[str, Any],
    *,
    exclusive: bool = False,
) -> None:
    """Atomically persist a JSON dict with mode 0600, O_NOFOLLOW, containment, and fsync."""
    encoded = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _atomic_write_bytes(path, base_dir, encoded, exclusive=exclusive)


def safe_read_text(
    path: Path,
    base_dir: Path,
    *,
    max_bytes: int = MAX_REPORT_READ_BYTES,
) -> str | None:
    """Read a UTF-8 text file safely with O_NOFOLLOW, O_NONBLOCK, S_ISREG, containment, and byte cap."""
    target = _verify_direct_child(path, base_dir)
    flags = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MissionValidationError(f"Cannot safely open {target.name}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MissionValidationError(f"Refusing non-regular file: {target.name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MissionValidationError(
                    f"File {target.name} exceeds {max_bytes:,}-byte limit"
                )
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="replace")


def atomic_write_text(
    path: Path,
    base_dir: Path,
    content: str,
) -> Path:
    """Atomically persist a UTF-8 text file with mode 0600, O_NOFOLLOW, containment, and fsync."""
    return _atomic_write_bytes(path, base_dir, content.encode("utf-8"), exclusive=False)


def write_trigger_file(triggers_dir: Path, mission_id: str) -> Path:
    """Write a trigger file via exclusive temp + os.replace so pre-existing FIFOs are never opened."""
    target = trigger_path(triggers_dir, mission_id)
    return _atomic_write_bytes(target, triggers_dir, f"{mission_id}\n".encode("utf-8"), exclusive=False)


def iso_now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_timestamp(raw: str | None) -> float | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def validate_mission(
    data: dict[str, Any],
    *,
    expected_id: str | None = None,
    require_runnable: bool = False,
) -> dict[str, Any]:
    """Validate and normalize a mission spec dict. Raises MissionValidationError on invalid specs."""
    if not isinstance(data, dict):
        raise MissionValidationError("Mission spec must be a JSON object")

    mid = validate_mission_id(str(data.get("id") or ""))
    if expected_id is not None and mid != expected_id:
        raise MissionValidationError(f"Mission id {mid!r} does not match filename {expected_id!r}")

    title = str(data.get("title") or "").strip()
    if not title:
        raise MissionValidationError("Mission title is required")

    status = str(data.get("status") or "scoping").strip()
    if status not in VALID_STATUSES:
        raise MissionValidationError(f"Invalid mission status {status!r}; expected {VALID_STATUSES}")

    kind = str(data.get("kind") or "web_scout").strip()
    if kind not in VALID_KINDS:
        raise MissionValidationError(f"Invalid mission kind {kind!r}; expected {VALID_KINDS}")

    sched = data.get("schedule") if isinstance(data.get("schedule"), dict) else {}
    min_iv = MIN_INTERVAL_MINUTES[kind]
    trigger = str(sched.get("trigger") or "interval").strip().lower()
    if trigger not in VALID_TRIGGERS:
        raise MissionValidationError(
            f"Invalid schedule.trigger {trigger!r}; expected {VALID_TRIGGERS}"
        )
    if trigger != "interval" and kind != "synthesis":
        raise MissionValidationError(
            f"schedule.trigger={trigger!r} is only supported for kind='synthesis'"
        )
    raw_iv = sched.get("interval_minutes")
    try:
        interval_minutes = int(raw_iv) if raw_iv is not None else max(min_iv, 60)
    except (TypeError, ValueError) as exc:
        raise MissionValidationError("schedule.interval_minutes must be an integer") from exc

    cron_expr = str(sched.get("cron") or "").strip()
    if trigger == "cron":
        if not cron_expr:
            raise MissionValidationError("schedule.trigger='cron' requires schedule.cron")
        try:
            cron_expr = validate_cron_expression(cron_expr).raw
        except ValueError as exc:
            raise MissionValidationError(f"Invalid schedule.cron: {exc}") from exc

    raw_cd = sched.get("min_cooldown_minutes")
    try:
        min_cooldown_minutes = int(raw_cd) if raw_cd is not None else 30
    except (TypeError, ValueError) as exc:
        raise MissionValidationError("schedule.min_cooldown_minutes must be an integer") from exc
    if trigger == "on_upstream_delta" and min_cooldown_minutes < 15:
        raise MissionValidationError("schedule.min_cooldown_minutes must be >= 15")

    cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
    must_validate_runnable = require_runnable or status == "active"

    if must_validate_runnable:
        if trigger == "interval" and interval_minutes < min_iv:
            raise MissionValidationError(
                f"{kind} interval_minutes ({interval_minutes}) must be >= {min_iv}"
            )
        if kind in ("rss", "http_diff"):
            url = str(cfg.get("url") or "").strip()
            if not url:
                raise MissionValidationError(f"{kind} mission requires config.url")
            validate_url_syntax(url)
            if kind == "http_diff" and cfg.get("regex"):
                raw_regex = str(cfg["regex"])
                if len(raw_regex) > MAX_HTTP_DIFF_REGEX_CHARS:
                    raise MissionValidationError(
                        f"http_diff regex exceeds {MAX_HTTP_DIFF_REGEX_CHARS} chars"
                    )
                try:
                    re.compile(raw_regex)
                except re.error as exc:
                    raise MissionValidationError(f"Invalid http_diff regex: {exc}") from exc
            if kind == "http_diff" and cfg.get("ignore_regex"):
                raw_ign = str(cfg["ignore_regex"])
                if len(raw_ign) > MAX_HTTP_DIFF_REGEX_CHARS:
                    raise MissionValidationError(
                        f"http_diff ignore_regex exceeds {MAX_HTTP_DIFF_REGEX_CHARS} chars"
                    )
                try:
                    re.compile(raw_ign)
                except re.error as exc:
                    raise MissionValidationError(f"Invalid http_diff ignore_regex: {exc}") from exc
        elif kind == "github_releases":
            repo = str(cfg.get("repo") or "").strip()
            if not is_valid_github_repo(repo):
                raise MissionValidationError(
                    f"github_releases mission requires config.repo like 'owner/name' (got {repo!r})"
                )
        elif kind == "web_scout":
            queries = cfg.get("queries")
            if (
                not isinstance(queries, list)
                or not (1 <= len(queries) <= 4)
                or not all(isinstance(q, str) and 1 <= len(q.strip()) <= 250 for q in queries)
            ):
                raise MissionValidationError(
                    "web_scout mission requires config.queries with 1 to 4 non-empty strings (<=250 chars)"
                )
            raw_eff = str(cfg.get("effort") or "low").strip().lower()
            if raw_eff not in VALID_EFFORTS:
                raise MissionValidationError(
                    f"web_scout config.effort {raw_eff!r} must be one of {VALID_EFFORTS}"
                )
            cfg = dict(cfg)
            cfg["effort"] = raw_eff
            if "max_searches" in cfg and cfg["max_searches"] is not None:
                if isinstance(cfg["max_searches"], bool):
                    raise MissionValidationError("web_scout config.max_searches must be an integer")
                try:
                    ms = int(cfg["max_searches"])
                except (TypeError, ValueError) as exc:
                    raise MissionValidationError("web_scout config.max_searches must be an integer") from exc
                if ms < 1 or ms > MAX_SEARCHES_CAP:
                    raise MissionValidationError(
                        f"web_scout config.max_searches ({ms}) must be between 1 and {MAX_SEARCHES_CAP}"
                    )
                cfg["max_searches"] = ms
        elif kind == "synthesis":
            raw_sources = cfg.get("sources")
            if (
                not isinstance(raw_sources, list)
                or not (1 <= len(raw_sources) <= MAX_SYNTHESIS_SOURCES)
            ):
                raise MissionValidationError(
                    f"synthesis mission requires config.sources with 1 to {MAX_SYNTHESIS_SOURCES} mission IDs"
                )
            norm_sources: list[str] = []
            seen_src: set[str] = set()
            for raw_s in raw_sources:
                if not isinstance(raw_s, str):
                    raise MissionValidationError("synthesis config.sources entries must be strings")
                sid = validate_mission_id(raw_s)
                if sid == mid:
                    raise MissionValidationError(
                        f"synthesis mission '{mid}' cannot subscribe to itself"
                    )
                if sid not in seen_src:
                    seen_src.add(sid)
                    norm_sources.append(sid)
            cfg = dict(cfg)
            cfg["sources"] = norm_sources

            raw_eff = str(cfg.get("effort") or "medium").strip().lower()
            if raw_eff not in VALID_EFFORTS:
                raise MissionValidationError(
                    f"synthesis config.effort {raw_eff!r} must be one of {VALID_EFFORTS}"
                )
            cfg["effort"] = raw_eff

            for int_key, lo, hi, default_val in (
                ("max_items_per_source", 1, 50, 25),
                ("max_total_items", 1, 100, 60),
            ):
                rv = cfg.get(int_key)
                if rv is None:
                    cfg[int_key] = default_val
                elif isinstance(rv, bool):
                    raise MissionValidationError(f"synthesis config.{int_key} must be an integer")
                else:
                    try:
                        iv = int(rv)
                    except (TypeError, ValueError) as exc:
                        raise MissionValidationError(
                            f"synthesis config.{int_key} must be an integer"
                        ) from exc
                    if not (lo <= iv <= hi):
                        raise MissionValidationError(
                            f"synthesis config.{int_key} ({iv}) must be between {lo} and {hi}"
                        )
                    cfg[int_key] = iv

            raw_lb = cfg.get("bootstrap_lookback", 10)
            if isinstance(raw_lb, str) and raw_lb.strip().lower() == "all":
                cfg["bootstrap_lookback"] = "all"
            elif isinstance(raw_lb, str) and LOOKBACK_DAYS_RE.match(raw_lb.strip()):
                m_d = LOOKBACK_DAYS_RE.match(raw_lb.strip())
                assert m_d is not None
                days = int(m_d.group(1))
                if not (1 <= days <= 365):
                    raise MissionValidationError(
                        "synthesis config.bootstrap_lookback duration must be 1d..365d"
                    )
                cfg["bootstrap_lookback"] = f"{days}d"
            elif isinstance(raw_lb, bool):
                raise MissionValidationError(
                    "synthesis config.bootstrap_lookback must be 'all', '<N>d', or an integer 0..500"
                )
            else:
                try:
                    lb_int = int(raw_lb)
                except (TypeError, ValueError) as exc:
                    raise MissionValidationError(
                        "synthesis config.bootstrap_lookback must be 'all', '<N>d', or an integer 0..500"
                    ) from exc
                if not (0 <= lb_int <= 500):
                    raise MissionValidationError(
                        "synthesis config.bootstrap_lookback must be between 0 and 500 (or 'all' / '<N>d')"
                    )
                cfg["bootstrap_lookback"] = lb_int

            raw_min_ev = cfg.get("min_new_events", 1)
            if isinstance(raw_min_ev, bool):
                raise MissionValidationError("synthesis config.min_new_events must be an integer")
            try:
                min_ev = int(raw_min_ev)
            except (TypeError, ValueError) as exc:
                raise MissionValidationError("synthesis config.min_new_events must be an integer") from exc
            if not (1 <= min_ev <= 50):
                raise MissionValidationError("synthesis config.min_new_events must be between 1 and 50")
            cfg["min_new_events"] = min_ev

            cfg["decision_lens"] = str(cfg.get("decision_lens") or "").strip()[:400]
            cfg["analysis_goal"] = str(cfg.get("analysis_goal") or "").strip()[:1000]
            cfg["emit_to_ledger"] = bool(cfg.get("emit_to_ledger", True))

            web_access = str(cfg.get("web_access") or "none").strip().lower()
            if web_access not in VALID_WEB_ACCESS_MODES:
                raise MissionValidationError(
                    f"synthesis config.web_access {web_access!r} must be one of {VALID_WEB_ACCESS_MODES}"
                )
            cfg["web_access"] = web_access

            default_syn_searches = 0 if web_access == "none" else 3
            raw_syn_searches = cfg.get("max_searches")
            if raw_syn_searches is None:
                syn_searches = default_syn_searches
            elif isinstance(raw_syn_searches, bool):
                raise MissionValidationError("synthesis config.max_searches must be an integer")
            else:
                try:
                    syn_searches = int(raw_syn_searches)
                except (TypeError, ValueError) as exc:
                    raise MissionValidationError("synthesis config.max_searches must be an integer") from exc
                if not (0 <= syn_searches <= MAX_SYNTHESIS_SEARCHES_CAP):
                    raise MissionValidationError(
                        f"synthesis config.max_searches ({syn_searches}) must be between 0 and {MAX_SYNTHESIS_SEARCHES_CAP}"
                    )
            cfg["max_searches"] = 0 if web_access == "none" else syn_searches

            default_syn_fetches = 2 if web_access == "search_and_fetch" else 0
            raw_syn_fetches = cfg.get("max_fetches")
            if raw_syn_fetches is None:
                syn_fetches = default_syn_fetches
            elif isinstance(raw_syn_fetches, bool):
                raise MissionValidationError("synthesis config.max_fetches must be an integer")
            else:
                try:
                    syn_fetches = int(raw_syn_fetches)
                except (TypeError, ValueError) as exc:
                    raise MissionValidationError("synthesis config.max_fetches must be an integer") from exc
                if not (0 <= syn_fetches <= MAX_SYNTHESIS_FETCHES_CAP):
                    raise MissionValidationError(
                        f"synthesis config.max_fetches ({syn_fetches}) must be between 0 and {MAX_SYNTHESIS_FETCHES_CAP}"
                    )
            cfg["max_fetches"] = syn_fetches if web_access == "search_and_fetch" else 0

            rep = cfg.get("report")
            if rep is None:
                cfg["report"] = {"enabled": False, "max_chars": MAX_REPORT_CHARS, "sections": []}
            else:
                if not isinstance(rep, dict):
                    raise MissionValidationError("synthesis config.report must be an object")
                rep_enabled = bool(rep.get("enabled", False))
                raw_mc = rep.get("max_chars", MAX_REPORT_CHARS)
                if isinstance(raw_mc, bool):
                    raise MissionValidationError("synthesis config.report.max_chars must be an integer")
                try:
                    mc = int(raw_mc)
                except (TypeError, ValueError) as exc:
                    raise MissionValidationError(
                        "synthesis config.report.max_chars must be an integer"
                    ) from exc
                if not (1000 <= mc <= MAX_REPORT_CHARS_CAP):
                    raise MissionValidationError(
                        f"synthesis config.report.max_chars ({mc}) must be between 1000 and {MAX_REPORT_CHARS_CAP}"
                    )
                raw_secs = rep.get("sections") or []
                if not isinstance(raw_secs, list):
                    raise MissionValidationError("synthesis config.report.sections must be a list")
                secs = [str(s).strip()[:80] for s in raw_secs if str(s).strip()][:12]
                cfg["report"] = {
                    "enabled": rep_enabled,
                    "max_chars": mc,
                    "sections": secs,
                }

    notify = data.get("notify") if isinstance(data.get("notify"), dict) else {}
    notify_mode = str(notify.get("mode") or "telegram").strip().lower()
    if notify_mode not in VALID_NOTIFY_MODES:
        raise MissionValidationError(
            f"Invalid notify.mode {notify_mode!r}; expected {VALID_NOTIFY_MODES}"
        )
    priority = str(notify.get("priority") or "normal").strip()
    if priority not in VALID_PRIORITIES:
        raise MissionValidationError(
            f"Invalid notify.priority {priority!r}; expected {VALID_PRIORITIES}"
        )

    qh = notify.get("quiet_hours")
    if qh is not None:
        if not isinstance(qh, dict):
            raise MissionValidationError("notify.quiet_hours must be null or an object")
        if not qh.get("disabled"):
            start = str(qh.get("start") or "")
            end = str(qh.get("end") or "")
            if not HHMM_RE.match(start) or not HHMM_RE.match(end):
                raise MissionValidationError(
                    "notify.quiet_hours must specify start/end as HH:MM or disabled: true"
                )

    target = notify.get("target")
    norm_target: dict[str, Any] | None = None
    if target is not None:
        if not isinstance(target, dict):
            raise MissionValidationError(
                "notify.target must be null or {'chat_id': str, 'thread_id': int}"
            )
        t_chat = str(target.get("chat_id") or "").strip()
        try:
            t_thread = int(target.get("thread_id") or 0)
        except (TypeError, ValueError) as exc:
            raise MissionValidationError("notify.target.thread_id must be an integer") from exc
        if not t_chat:
            raise MissionValidationError("notify.target.chat_id is required")
        norm_target = {"chat_id": t_chat, "thread_id": t_thread}

    lifecycle = data.get("lifecycle") if isinstance(data.get("lifecycle"), dict) else {}
    expires_at = lifecycle.get("expires_at")
    if expires_at is not None and parse_iso_timestamp(str(expires_at)) is None:
        raise MissionValidationError(f"Invalid lifecycle.expires_at timestamp: {expires_at!r}")
    try:
        checkin_days = int(lifecycle.get("checkin_after_days", 30))
    except (TypeError, ValueError) as exc:
        raise MissionValidationError("lifecycle.checkin_after_days must be an integer") from exc
    if checkin_days < 0:
        raise MissionValidationError("lifecycle.checkin_after_days must be >= 0")

    exclusions_raw = data.get("exclusions")
    exclusions = (
        [str(x).strip() for x in exclusions_raw if str(x).strip()]
        if isinstance(exclusions_raw, list)
        else []
    )

    raw_ver = data.get("schema_version")
    schema_version = (
        2
        if raw_ver == 2 or notify_mode != "telegram" or kind == "synthesis" or trigger != "interval"
        else 1
    )
    norm_sched: dict[str, Any] = {"interval_minutes": interval_minutes}
    if trigger != "interval" or schema_version == 2:
        norm_sched["trigger"] = trigger
    if trigger == "cron":
        norm_sched["cron"] = cron_expr
    if trigger == "on_upstream_delta":
        norm_sched["min_cooldown_minutes"] = min_cooldown_minutes

    out = dict(data)
    out["schema_version"] = schema_version
    out["id"] = mid
    out["title"] = title[:MAX_TOPIC_TITLE_CHARS]
    out["status"] = status
    out["kind"] = kind
    out["created_at"] = str(data.get("created_at") or iso_now_utc())
    out["schedule"] = norm_sched
    out["config"] = cfg
    out["relevance_criteria"] = str(data.get("relevance_criteria") or "").strip()
    out["exclusions"] = exclusions[:25]
    out["notify"] = {
        "mode": notify_mode,
        "priority": priority,
        "quiet_hours": qh,
        "target": None if notify_mode == "ledger_only" else norm_target,
    }
    out["lifecycle"] = {
        "expires_at": str(expires_at) if expires_at is not None else None,
        "checkin_after_days": checkin_days,
    }
    return out


def default_state(mission: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else now
    created_ts = parse_iso_timestamp(mission.get("created_at")) or ts
    return {
        "last_run_at": 0.0,
        "next_run_at": 0.0,
        "next_flush_at": 0.0,
        "last_notified_at": 0.0,
        "last_checkin_at": created_ts,
        "consecutive_failures": 0,
        "failure_alerted": False,
        "last_error": "",
        "http_etag": "",
        "http_last_modified": "",
        "last_hash": "",
        "seen_ids": [],
        "known_entities": [],
        "pending_count": 0,
        "ledger_next_seq": 1,
        "cursors": {},
    }


def load_mission(
    missions_dir: Path,
    mission_id: str,
    *,
    require_runnable: bool = False,
) -> dict[str, Any] | None:
    mid = validate_mission_id(mission_id)
    path = mission_path(missions_dir, mid)
    raw = safe_read_json(path, missions_dir)
    if raw is None:
        return None
    return validate_mission(raw, expected_id=mid, require_runnable=require_runnable)


def list_missions(missions_dir: Path) -> list[dict[str, Any]]:
    """List all valid mission specs in missions_dir sorted by id."""
    if not missions_dir.exists() or missions_dir.is_symlink():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(missions_dir.iterdir()):
        if not p.name.endswith(".json") or p.name.startswith("."):
            continue
        mid = p.name[:-5]
        if not is_valid_mission_id(mid):
            continue
        try:
            m = load_mission(missions_dir, mid)
            if m is not None:
                out.append(m)
        except MissionValidationError:
            continue
    return out


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        out = float(val)
        return out if out >= 0.0 else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    try:
        out = int(val)
        return out if out >= 0 else default
    except (TypeError, ValueError):
        return default


def load_safe_state(state_dir: Path, mission: dict[str, Any]) -> dict[str, Any]:
    """Safely read & strictly type-validate watchers/state/<id>.state.json across trust boundary."""
    mid = validate_mission_id(str(mission["id"]))
    base = default_state(mission)
    if not state_dir.exists() or state_dir.is_symlink():
        return base
    try:
        raw = safe_read_json(state_path(state_dir, mid), state_dir)
    except MissionValidationError:
        return base
    if not raw:
        return base

    merged = dict(base)
    for fk in ("last_run_at", "next_run_at", "next_flush_at", "last_notified_at"):
        merged[fk] = _safe_float(raw.get(fk), 0.0)
    merged["last_checkin_at"] = _safe_float(raw.get("last_checkin_at"), base["last_checkin_at"]) or base["last_checkin_at"]
    merged["consecutive_failures"] = _safe_int(raw.get("consecutive_failures"), 0)
    merged["failure_alerted"] = bool(raw.get("failure_alerted") is True)
    merged["pending_count"] = min(MAX_PENDING_ITEMS, _safe_int(raw.get("pending_count"), 0))
    merged["ledger_next_seq"] = max(1, _safe_int(raw.get("ledger_next_seq"), 1))

    raw_cursors = raw.get("cursors")
    if isinstance(raw_cursors, dict):
        clean_cursors: dict[str, int] = {}
        for ck, cv in raw_cursors.items():
            if len(clean_cursors) >= 32:
                break
            if isinstance(ck, str) and is_valid_mission_id(ck):
                clean_cursors[ck] = _safe_int(cv, 0)
        merged["cursors"] = clean_cursors

    raw_err = raw.get("last_error")
    merged["last_error"] = (
        _SAFE_ERR_RE.sub(" ", raw_err).strip()[:120] if isinstance(raw_err, str) else ""
    )
    for sk, cap in (("http_etag", 200), ("http_last_modified", 120), ("last_hash", 128)):
        sv = raw.get(sk)
        merged[sk] = sv.strip()[:cap] if isinstance(sv, str) else ""

    raw_seen = raw.get("seen_ids")
    if isinstance(raw_seen, list):
        merged["seen_ids"] = [
            s[:128] for s in raw_seen if isinstance(s, str) and s
        ][-MAX_SEEN_IDS:]

    raw_ents = raw.get("known_entities")
    if isinstance(raw_ents, list):
        clean_ents: list[dict[str, str]] = []
        for ent in raw_ents:
            if not isinstance(ent, dict):
                continue
            k = str(ent.get("key") or "").strip()
            if not is_valid_mission_id(k):
                continue
            raw_date = str(ent.get("first_seen") or "").strip()[:10]
            first_seen = raw_date if ISO_DATE_RE.match(raw_date) else ""
            raw_out = str(ent.get("outcome") or "").strip().lower()
            outcome = raw_out if raw_out in VALID_ENTITY_OUTCOMES else ""
            rec: dict[str, str] = {
                "key": k,
                "url_hash": str(ent.get("url_hash") or "")[:128],
                "first_seen": first_seen,
            }
            if outcome:
                rec["outcome"] = outcome
            clean_ents.append(rec)
        merged["known_entities"] = clean_ents[-MAX_KNOWN_ENTITIES:]

    return merged


# ---------------------------------------------------------------------------
# Human-Readable Mission Charter SSoT (`watchers/missions/<id>.md`)
# ---------------------------------------------------------------------------

_CHARTER_CANONICAL_KEYS = (
    "goal",
    "relevance_criteria",
    "exclusions",
    "environment",
    "decision_lens",
    "ledger_output",
)

_CHARTER_HEADING_ALIASES: dict[str, str] = {
    "goal": "goal",
    "goals": "goal",
    "objective": "goal",
    "目标": "goal",
    "任务目标": "goal",
    "relevance criteria": "relevance_criteria",
    "relevance": "relevance_criteria",
    "criteria": "relevance_criteria",
    "inclusion criteria": "relevance_criteria",
    "相关性标准": "relevance_criteria",
    "筛选标准": "relevance_criteria",
    "关注重点": "relevance_criteria",
    "exclusions": "exclusions",
    "exclusion": "exclusions",
    "ignore": "exclusions",
    "out of scope": "exclusions",
    "排除项": "exclusions",
    "忽略项": "exclusions",
    "environment & constraints": "environment",
    "environment and constraints": "environment",
    "environment": "environment",
    "constraints": "environment",
    "context & constraints": "environment",
    "context": "environment",
    "环境与约束": "environment",
    "运行环境": "environment",
    "背景与约束": "environment",
    "decision lens & output": "decision_lens",
    "decision lens and output": "decision_lens",
    "decision lens": "decision_lens",
    "output": "decision_lens",
    "output format": "decision_lens",
    "决策视角与输出": "decision_lens",
    "输出要求": "decision_lens",
    "决策视角": "decision_lens",
    "ledger output": "ledger_output",
    "ledger": "ledger_output",
    "账本输出": "ledger_output",
    "下游账本输出": "ledger_output",
}


def parse_mission_charter(md_text: str) -> dict[str, Any]:
    """Parse a human-readable Mission Charter Markdown file into structured GUI/runtime sections.

    Recognizes canonical English `##` headings (e.g. `## Goal`, `## Relevance Criteria`)
    as well as Chinese heading aliases (e.g. `## 目标`, `## 相关性标准`) so mixed-language
    authoring and manual edits remain seamless.
    """
    clean_md = (md_text or "").lstrip("\ufeff").replace("\x00", "").strip()
    title = ""
    sections: dict[str, list[str]] = {k: [] for k in _CHARTER_CANONICAL_KEYS}
    extra_sections: dict[str, list[str]] = {}
    preamble: list[str] = []

    current_canonical: str | None = None
    current_extra: str | None = None
    in_fence = False

    for line in clean_md.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
        if not in_fence:
            if not title and line.startswith("# ") and not line.startswith("##"):
                title = line[2:].strip()
                continue
            if line.startswith("## "):
                raw_h = line[3:].strip().rstrip(":：").strip()
                norm_h = re.sub(r"\s+", " ", raw_h.lower())
                mapped = _CHARTER_HEADING_ALIASES.get(norm_h)
                if mapped is not None:
                    current_canonical = mapped
                    current_extra = None
                else:
                    current_canonical = None
                    current_extra = raw_h or "Notes"
                    extra_sections.setdefault(current_extra, [])
                continue

        if current_canonical is not None:
            sections[current_canonical].append(line)
        elif current_extra is not None:
            extra_sections[current_extra].append(line)
        else:
            preamble.append(line)

    out_sections = {k: "\n".join(v).strip() for k, v in sections.items()}
    out_extras = {k: "\n".join(v).strip() for k, v in extra_sections.items() if "\n".join(v).strip()}
    pre_txt = "\n".join(preamble).strip()
    if pre_txt and not out_sections["goal"] and not any(out_sections.values()):
        out_sections["goal"] = pre_txt

    return {
        "title": title,
        "sections": out_sections,
        "extra_sections": out_extras,
        "raw_md": clean_md,
        "char_count": len(clean_md),
    }


def load_mission_charter(missions_dir: Path, mission_id: str) -> dict[str, Any] | None:
    """Safely load and parse `watchers/missions/<id>.md` if present (O_NOFOLLOW + size cap)."""
    mid = validate_mission_id(mission_id)
    if not missions_dir.exists() or missions_dir.is_symlink():
        return None
    cpath = mission_charter_path(missions_dir, mid)
    if not cpath.exists():
        return None
    raw = safe_read_text(cpath, missions_dir, max_bytes=MAX_MISSION_CHARTER_BYTES)
    if raw is None:
        return None
    if len(raw) > MAX_MISSION_CHARTER_CHARS:
        raise MissionValidationError(
            f"Mission charter '{mid}.md' exceeds {MAX_MISSION_CHARTER_CHARS} chars ({len(raw)})"
        )
    return parse_mission_charter(raw)


def validate_mission_charter(
    missions_dir: Path,
    mission: dict[str, Any],
    *,
    require_runnable: bool = False,
) -> dict[str, Any] | None:
    """Validate optional `watchers/missions/<id>.md` against the mission spec.

    - Headless Tier-A `ledger_only` producers do NOT require a `.md` charter.
    - Existing JSON-only missions remain valid for backward compatibility.
    - When `<id>.md` exists on an active LLM-driven mission (`synthesis`, `web_scout`, or
      user-facing `telegram`), requires non-empty effective `## Goal` and `## Relevance Criteria`.
    """
    mid = validate_mission_id(str(mission["id"]))
    charter = load_mission_charter(missions_dir, mid)
    if charter is None:
        return None
    if not charter["raw_md"].strip():
        raise MissionValidationError(f"Mission charter '{mid}.md' is empty")

    kind = str(mission.get("kind") or "")
    notify_mode = str((mission.get("notify") or {}).get("mode") or "telegram")
    needs_charter_sections = kind in ("synthesis", "web_scout") or notify_mode != "ledger_only"
    if require_runnable and needs_charter_sections:
        eff = resolve_effective_mission_rules(mission, charter)
        if not eff["goal"]:
            raise MissionValidationError(
                f"Mission charter '{mid}.md' requires a non-empty '## Goal' section"
            )
        if not eff["relevance_criteria"]:
            raise MissionValidationError(
                f"Mission charter '{mid}.md' requires a non-empty '## Relevance Criteria' section"
            )
    return charter


def resolve_effective_mission_rules(
    mission: dict[str, Any],
    charter: dict[str, Any] | None,
) -> dict[str, str]:
    """Merge `<id>.md` charter (authoritative when present) with legacy JSON fields."""
    cfg = mission.get("config") if isinstance(mission.get("config"), dict) else {}
    sec = charter.get("sections") if isinstance(charter, dict) and isinstance(charter.get("sections"), dict) else {}

    json_goal = str(cfg.get("analysis_goal") or "").strip()
    json_crit = str(mission.get("relevance_criteria") or "").strip()
    json_lens = str(cfg.get("decision_lens") or "").strip()
    raw_excl = mission.get("exclusions") or []
    json_excl = "; ".join(str(e).strip() for e in raw_excl if str(e).strip())

    goal = str(sec.get("goal") or "").strip() or json_goal or json_crit
    relevance = str(sec.get("relevance_criteria") or "").strip() or json_crit
    exclusions = str(sec.get("exclusions") or "").strip() or json_excl
    environment = str(sec.get("environment") or "").strip()
    decision_lens = str(sec.get("decision_lens") or "").strip() or json_lens
    ledger_output = str(sec.get("ledger_output") or "").strip()
    charter_md = str((charter or {}).get("raw_md") or "").strip()

    return {
        "goal": goal,
        "relevance_criteria": relevance,
        "exclusions": exclusions,
        "environment": environment,
        "decision_lens": decision_lens,
        "ledger_output": ledger_output,
        "charter_md": charter_md,
    }
