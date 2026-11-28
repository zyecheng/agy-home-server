# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Stdlib-only 5-field cron expression parser and slot evaluator (IANA timezone aware)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class CronSpec:
    raw: str
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]  # 0=Sunday .. 6=Saturday
    dom_wild: bool
    dow_wild: bool

    def matches_day(self, dt: datetime) -> bool:
        if dt.month not in self.months:
            return False
        cron_dow = (dt.weekday() + 1) % 7  # Python Mon=0..Sun=6 -> Cron Sun=0..Sat=6
        dom_ok = dt.day in self.doms
        dow_ok = cron_dow in self.dows
        if not self.dom_wild and not self.dow_wild:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def matches(self, dt: datetime) -> bool:
        return (
            self.matches_day(dt)
            and dt.hour in self.hours
            and dt.minute in self.minutes
        )


def _parse_field(
    field: str,
    *,
    lo: int,
    hi: int,
    allow_seven_as_zero: bool = False,
) -> tuple[frozenset[int], bool]:
    raw = field.strip()
    if not raw:
        raise ValueError("Empty cron field")
    is_wild = raw == "*"
    values: set[int] = set()

    for part in raw.split(","):
        p = part.strip()
        if not p:
            raise ValueError(f"Empty cron list item in {field!r}")
        step = 1
        if "/" in p:
            base, step_str = p.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"Invalid cron step in {p!r}")
            step = int(step_str)
        else:
            base = p

        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a_str, b_str = base.split("-", 1)
            if not (a_str.isdigit() and b_str.isdigit()):
                raise ValueError(f"Invalid cron range {base!r}")
            start, end = int(a_str), int(b_str)
            max_allowed = 7 if allow_seven_as_zero else hi
            if start < lo or end > max_allowed or start > end:
                raise ValueError(f"Cron range out of bounds: {base!r}")
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid cron value {base!r}")
            val = int(base)
            max_allowed = 7 if allow_seven_as_zero else hi
            if val < lo or val > max_allowed:
                raise ValueError(f"Cron value out of bounds: {base!r}")
            if "/" in p:
                start, end = val, hi
            else:
                start, end = val, val

        for v in range(start, end + 1, step):
            if allow_seven_as_zero and v == 7:
                values.add(0)
            else:
                values.add(v)

    if not values:
        raise ValueError(f"Cron field produced empty set: {field!r}")
    return frozenset(values), is_wild


def validate_cron_expression(expr: str) -> CronSpec:
    """Parse and validate a standard 5-field cron expression ('min hour dom month dow')."""
    clean = " ".join((expr or "").strip().split())
    parts = clean.split(" ")
    if len(parts) != 5:
        raise ValueError(f"Cron expression must have 5 fields (got {expr!r})")
    minutes, _ = _parse_field(parts[0], lo=0, hi=59)
    hours, _ = _parse_field(parts[1], lo=0, hi=23)
    doms, dom_wild = _parse_field(parts[2], lo=1, hi=31)
    months, _ = _parse_field(parts[3], lo=1, hi=12)
    dows, dow_wild = _parse_field(parts[4], lo=0, hi=6, allow_seven_as_zero=True)
    return CronSpec(
        raw=clean,
        minutes=minutes,
        hours=hours,
        doms=doms,
        months=months,
        dows=dows,
        dom_wild=dom_wild,
        dow_wild=dow_wild,
    )


def _get_zone(timezone_name: str):
    try:
        return ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return datetime.now().astimezone().tzinfo


def most_recent_cron_slot(
    expr: str,
    *,
    now_ts: float,
    timezone_name: str = "America/Los_Angeles",
    max_lookback_days: int = 366,
) -> float | None:
    """Return epoch timestamp of the most recent matching cron slot <= now_ts."""
    spec = validate_cron_expression(expr)
    tz = _get_zone(timezone_name)
    now_dt = datetime.fromtimestamp(now_ts, tz=tz).replace(second=0, microsecond=0)
    sorted_hours = sorted(spec.hours, reverse=True)
    sorted_mins = sorted(spec.minutes, reverse=True)

    for day_offset in range(max_lookback_days + 1):
        day_dt = now_dt - timedelta(days=day_offset)
        if not spec.matches_day(day_dt):
            continue
        max_h = now_dt.hour if day_offset == 0 else 23
        for h in sorted_hours:
            if h > max_h:
                continue
            max_m = now_dt.minute if (day_offset == 0 and h == now_dt.hour) else 59
            for m in sorted_mins:
                if m <= max_m:
                    cand = day_dt.replace(hour=h, minute=m, second=0, microsecond=0)
                    ts = cand.timestamp()
                    if ts <= now_ts:
                        return ts
    return None


def next_cron_slot(
    expr: str,
    *,
    after_ts: float,
    timezone_name: str = "America/Los_Angeles",
    max_lookahead_days: int = 366,
) -> float | None:
    """Return epoch timestamp of the earliest matching cron slot strictly > after_ts."""
    spec = validate_cron_expression(expr)
    tz = _get_zone(timezone_name)
    base_dt = datetime.fromtimestamp(after_ts, tz=tz).replace(second=0, microsecond=0) + timedelta(
        minutes=1
    )
    sorted_hours = sorted(spec.hours)
    sorted_mins = sorted(spec.minutes)

    for day_offset in range(max_lookahead_days + 1):
        day_dt = base_dt + timedelta(days=day_offset)
        if not spec.matches_day(day_dt):
            continue
        min_h = base_dt.hour if day_offset == 0 else 0
        for h in sorted_hours:
            if h < min_h:
                continue
            min_m = base_dt.minute if (day_offset == 0 and h == base_dt.hour) else 0
            for m in sorted_mins:
                if m >= min_m:
                    cand = day_dt.replace(hour=h, minute=m, second=0, microsecond=0)
                    ts = cand.timestamp()
                    if ts > after_ts:
                        return ts
    return None
