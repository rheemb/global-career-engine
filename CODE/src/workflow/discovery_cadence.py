"""UTC occurrences for discovery cadences.

The daily schedule keeps its historical ``local_occurrence`` semantics: a DST
fold uses the first occurrence, a DST gap moves to the first valid local
minute, and a wholly skipped civil date has no occurrence.

This module adds the durable, policy-bound occurrence calculation used by the
GCE-016 scheduler: a cadence describes *when* an occurrence happens, and the
occurrence itself is a single UTC instant that can be claimed exactly once.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

CADENCE_DAILY = "daily"
CADENCE_INTERVAL = "interval"
CADENCE_WEEKDAYS = "weekdays"
CADENCE_MANUAL = "manual"
CADENCE_CUSTOM = "custom"
CADENCES = (CADENCE_DAILY, CADENCE_INTERVAL, CADENCE_WEEKDAYS, CADENCE_CUSTOM, CADENCE_MANUAL)
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

#: How many civil days ahead a local cadence is searched for its next
#: occurrence. A weekly cadence needs at most seven; the extra days cover a
#: skipped civil date (a whole day can vanish in a DST-zone change).
LOOKAHEAD_DAYS = 15


def local_occurrence(day: date, clock: time, zone: ZoneInfo) -> datetime | None:
    """Use the first fold, or the first valid local minute after a clock gap.

    A gap that consumes the rest of the date produces no occurrence that day.
    """
    if clock.tzinfo is not None or clock.second or clock.microsecond:
        raise ValueError("a local clock time at minute precision is required")
    wall = datetime.combine(day, clock)
    while wall.date() == day:
        utc = wall.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
        if utc.astimezone(zone).replace(tzinfo=None) == wall:
            return utc
        wall += timedelta(minutes=1)
    return None


def parse_local_clock(text: Any) -> time:
    """``"07:00"`` → ``time(7, 0)``. Invalid input raises ``ValueError``."""
    raw = str(text or "").strip()
    hour_text, sep, minute_text = raw.partition(":")
    if not sep or not (hour_text.isdigit() and minute_text.isdigit()):
        raise ValueError("a local clock must look like 'HH:MM'")
    hour, minute = int(hour_text), int(minute_text)
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError("a local clock must be a valid time of day")
    return time(hour, minute)


def parse_cadence(value: Any) -> dict[str, Any]:
    """Normalize a cadence description into its explicit parts.

    Accepted shapes (case-insensitive, whitespace tolerant):

    * ``"daily"`` / ``"daily 07:00 America/New_York"``
    * ``"weekdays 09:00 Europe/Paris"``
    * ``"interval 30m"`` / ``"interval 90"`` (minutes)
    * ``"manual"``

    An unknown cadence raises ``ValueError`` so a typo disables the schedule
    instead of silently scheduling something else.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("a cadence is required")
    parts = raw.split()
    kind = parts[0].lower()
    if kind not in CADENCES:
        raise ValueError("a cadence must be one of " + ", ".join(CADENCES))
    cadence: dict[str, Any] = {"cadence": kind, "clock_local": "", "timezone": "", "interval_minutes": 0, "weekdays": []}
    if kind == CADENCE_MANUAL:
        if len(parts) != 1:
            raise ValueError("manual cadence takes no time or timezone")
        return cadence
    if kind == CADENCE_INTERVAL:
        if len(parts) != 2:
            raise ValueError("an interval cadence looks like 'interval 30m'")
        amount = parts[1].lower().removesuffix("m")
        if not amount.isdigit() or int(amount) <= 0:
            raise ValueError("an interval cadence needs a positive number of minutes")
        cadence["interval_minutes"] = int(amount)
        return cadence
    if kind == CADENCE_WEEKDAYS:
        cadence["weekdays"] = list(range(5))
    if kind == CADENCE_CUSTOM:
        if len(parts) != 4:
            raise ValueError("a custom cadence looks like 'custom mon,wed 07:00 America/New_York'")
        names = parts.pop(1).lower().split(",")
        if len(names) != len(set(names)) or any(day not in WEEKDAY_NAMES for day in names):
            raise ValueError("choose distinct weekdays using mon,tue,wed,thu,fri,sat,sun")
        cadence["weekdays"] = sorted(WEEKDAY_NAMES.index(day) for day in names)
    if len(parts) == 1:
        raise ValueError(f"a {kind} cadence needs a clock and a timezone")
    if len(parts) != 3:
        raise ValueError(f"a {kind} cadence looks like '{kind} 07:00 America/New_York'")
    cadence["clock_local"] = parse_local_clock(parts[1]).strftime("%H:%M")
    cadence["timezone"] = parts[2]
    try:
        ZoneInfo(parts[2])
    except Exception as exc:  # noqa: BLE001 - any tzdata failure means "unknown zone"
        raise ValueError(f"unknown IANA timezone {parts[2]!r}") from exc
    return cadence


def cadence_from_schedule(schedule: Any) -> dict[str, Any]:
    """The historical ``"07:00 America/New_York"`` schedule as a daily cadence."""
    raw = str(schedule or "").strip()
    parts = raw.split()
    if len(parts) != 2:
        raise ValueError("a schedule must look like '07:00 America/New_York'")
    return parse_cadence(f"daily {parts[0]} {parts[1]}")


def _zone(cadence: dict[str, Any]) -> ZoneInfo:
    return ZoneInfo(str(cadence.get("timezone") or ""))


def next_occurrence(cadence: dict[str, Any], after_utc: datetime) -> datetime | None:
    """The next UTC occurrence strictly after ``after_utc``.

    ``None`` means the cadence never fires again (a manual cadence, or a
    weekly cadence whose weekday set is empty).
    """
    kind = str(cadence.get("cadence") or CADENCE_DAILY).lower()
    if kind == CADENCE_MANUAL:
        return None
    if kind == CADENCE_INTERVAL:
        minutes = int(cadence.get("interval_minutes") or 0)
        if minutes <= 0:
            return None
        return after_utc + timedelta(minutes=minutes)
    zone = _zone(cadence)
    clock = parse_local_clock(cadence.get("clock_local"))
    weekdays = {int(day) for day in (cadence.get("weekdays") or (range(5) if kind == CADENCE_WEEKDAYS else []))}
    local_day = after_utc.astimezone(zone).date()
    for offset in range(LOOKAHEAD_DAYS + 1):
        day = local_day + timedelta(days=offset)
        if kind in {CADENCE_WEEKDAYS, CADENCE_CUSTOM} and day.weekday() not in weekdays:
            continue
        occurrence = local_occurrence(day, clock, zone)
        if occurrence is None:
            continue
        if occurrence > after_utc:
            return occurrence
    return None


def occurrence_key(schedule_id: str, occurrence_utc: datetime) -> str:
    """The stable identity of one occurrence of one schedule.

    Two ticks that resolve to the same occurrence produce the same key, which
    is what makes the claim exactly-once across processes.
    """
    moment = occurrence_utc.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    return f"{schedule_id}@{moment}"


def previous_occurrence(cadence: dict[str, Any], before_utc: datetime) -> datetime | None:
    """The latest occurrence at or before ``before_utc``.

    Used when a schedule is created: the slot that already passed today is
    the one the owner is waiting for, not tomorrow's.
    """
    kind = str(cadence.get("cadence") or CADENCE_DAILY).lower()
    if kind == CADENCE_MANUAL:
        return None
    if kind == CADENCE_INTERVAL:
        minutes = int(cadence.get("interval_minutes") or 0)
        if minutes <= 0:
            return None
        return before_utc - timedelta(minutes=minutes)
    zone = _zone(cadence)
    clock = parse_local_clock(cadence.get("clock_local"))
    weekdays = {int(day) for day in (cadence.get("weekdays") or (range(5) if kind == CADENCE_WEEKDAYS else []))}
    local_day = before_utc.astimezone(zone).date()
    for offset in range(LOOKAHEAD_DAYS + 1):
        day = local_day - timedelta(days=offset)
        if kind in {CADENCE_WEEKDAYS, CADENCE_CUSTOM} and day.weekday() not in weekdays:
            continue
        occurrence = local_occurrence(day, clock, zone)
        if occurrence is None:
            continue
        if occurrence <= before_utc:
            return occurrence
    return None


__all__ = [
    "CADENCES",
    "CADENCE_DAILY",
    "CADENCE_INTERVAL",
    "CADENCE_MANUAL",
    "CADENCE_WEEKDAYS",
    "LOOKAHEAD_DAYS",
    "cadence_from_schedule",
    "local_occurrence",
    "next_occurrence",
    "occurrence_key",
    "parse_cadence",
    "parse_local_clock",
    "previous_occurrence",
]
