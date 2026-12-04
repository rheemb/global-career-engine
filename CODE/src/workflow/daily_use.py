"""Daily-use tracker — measures the v0.7 entry gate (plan 11 §5, plan 13 §6.1).

The gate reads *"only after 4 weeks of daily localhost use by the operator"*.
Until W23b nothing recorded which days counted, so at week 4 the gate would
rest on recollection. This module records the local days the operator actually
used the product and projects the gate ("28 of 28 distinct days").

What counts as use — the two hooks, both human-only by construction:

- opening the Web UI (``GET /`` document load; API polling hits ``/api/*``
  and never counts);
- an authorized Telegram inbound message or callback (RUNBOOK §4).

Worker ticks, scheduler runs and API polls are *not* operator use.

Storage: the machine-written ``daily_use`` block in ``data/settings.json``
(gitignored) — the same seam, and the same "never part of a POST surface"
rule, as ``discovery_settings.record_discovery_usage``. The day list is
bounded and keeps a ``first`` anchor that survives the bound, so the
attested start date is never lost to the cap.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import date, datetime, timedelta
from typing import Any

from src.workflow import ui_data

KEY = "daily_use"
TARGET_DAYS = 28  # "4 weeks of daily localhost use" — plan 11 §5
MAX_DAYS = 400  # bounded list; `first` keeps the anchor when old days drop
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RECORDED_BY = "ui-document-load + authorized telegram inbound (never worker/scheduler ticks)"


def _normalize_day(value: str | date | datetime | None) -> str:
    """Local day key ``YYYY-MM-DD``; rejects junk and future days."""
    if value is None:
        day = date.today()
    elif isinstance(value, datetime):
        day = value.date()
    elif isinstance(value, date):
        day = value
    else:
        text = str(value).strip()
        if not _DAY_RE.fullmatch(text):
            raise ValueError(f"day must be YYYY-MM-DD: {value!r}")
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid day: {value!r}") from exc
    if day > date.today():
        raise ValueError(f"cannot record a future day: {day.isoformat()}")
    return day.isoformat()


def _block(raw=None) -> dict[str, Any]:
    """Sanitized ``daily_use`` block: sorted unique valid days + ``first``."""
    if raw is None:
        raw = ui_data.load_ui_settings().get(KEY)
    block = dict(raw) if isinstance(raw, dict) else {}
    days: list[str] = []
    seen: set[str] = set()
    raw_days = block.get("days")
    for item in raw_days if isinstance(raw_days, list) else []:
        text = str(item)
        if _DAY_RE.fullmatch(text) and text not in seen:
            try:
                date.fromisoformat(text)
            except ValueError:
                continue
            seen.add(text)
            days.append(text)
    days.sort()
    first = block.get("first")
    valid_anchor = isinstance(first, str) and bool(_DAY_RE.fullmatch(first))
    if valid_anchor:
        try:
            date.fromisoformat(str(first))
        except ValueError:
            valid_anchor = False
    if not valid_anchor:
        # Derive the anchor only when it is missing or junk — a stored anchor
        # stays even after its day fell out of the bounded `days` list.
        first = days[0] if days else None
    elif days and str(first) > days[0]:
        first = days[0]  # an earlier recorded/attested day wins
    return {"days": days, "first": first}


def record_use(*, today: str | date | datetime | None = None) -> bool:
    """Stamp one local day of operator use. Idempotent per day.

    Returns ``True`` only when this call actually added a new day (a write
    happened); ``False`` when the day was already recorded. Raises on
    invalid/future days or IO failure — request-path hooks should call
    :func:`record_use_safe` instead.
    """
    day = _normalize_day(today)
    from src.workflow.settings_store import update
    def apply(settings):
        raw = settings.get(KEY)
        block = _block(raw if raw is not None else {})
        days = block["days"]
        if day in days:
            return False
        days.append(day)
        days.sort()
        first = block.get("first")
        if first is None or day < first:
            first = day
        if len(days) > MAX_DAYS:
            days = days[-MAX_DAYS:]
        preserved = dict(raw) if isinstance(raw, dict) else {}
        preserved.update(days=days, first=first)
        settings[KEY] = preserved
        return True
    return update(ui_data._settings_path(), apply, skip_unchanged=True)


def record_use_safe(*, today: str | date | datetime | None = None) -> bool:
    """Best-effort variant for request paths: never raises, logs instead."""
    try:
        return record_use(today=today)
    except Exception as exc:  # noqa: BLE001 - a usage stamp must never break a request
        print(f"[daily_use] record failed: {exc}")
        return False


def _streaks(days: list[str], today: str) -> tuple[int, int]:
    """(current, longest) consecutive-day runs; current ends at ``today``."""
    parsed = [date.fromisoformat(d) for d in days]
    longest = current = 0
    for i, day in enumerate(parsed):
        if i and day - parsed[i - 1] == timedelta(days=1):
            current += 1
        else:
            current = 1
        longest = max(longest, current)
    current = 0
    if parsed and parsed[-1] == date.fromisoformat(today):
        current = 1
        for i in range(len(parsed) - 1, 0, -1):
            if parsed[i] - parsed[i - 1] == timedelta(days=1):
                current += 1
            else:
                break
    return current, longest


def usage_summary(*, today: str | date | datetime | None = None) -> dict[str, Any]:
    """Facts + gate math for the v0.7 four-week entry gate (read-only)."""
    today_str = _normalize_day(today)
    block = _block()
    days = block["days"]
    first = block.get("first")
    days_used = len(days)
    gate_met = days_used >= TARGET_DAYS
    current, longest = _streaks(days, today_str)
    window_days = 0
    earliest: str | None = None
    if first:
        window_days = (date.fromisoformat(today_str) - date.fromisoformat(first)).days + 1
        if not gate_met:
            earliest = (date.fromisoformat(first) + timedelta(days=TARGET_DAYS - 1)).isoformat()
    return {
        "today": today_str,
        "days": days,
        "days_used": days_used,
        "target_days": TARGET_DAYS,
        "days_needed": max(0, TARGET_DAYS - days_used),
        "gate_met": gate_met,
        "first": first,
        "last": days[-1] if days else None,
        "window_days": window_days,
        "current_streak": current,
        "longest_streak": longest,
        "earliest_met_if_daily": earliest,
        "recorded_by": RECORDED_BY,
    }


def format_summary(summary: dict[str, Any]) -> str:
    """Human CLI rendering of :func:`usage_summary`."""
    lines = [
        f"Daily-use gate (plan 11 §5, v0.7 entry): {summary['days_used']} / {summary['target_days']} days recorded"
    ]
    if not summary["days_used"]:
        lines.append("no days recorded yet — open the Web UI or send a Telegram command to start the clock")
        return "\n".join(lines)
    lines.append(
        f"first {summary['first']} · last {summary['last']} · window {summary['window_days']} day(s)"
        f" · current streak {summary['current_streak']} · longest {summary['longest_streak']}"
    )
    if summary["gate_met"]:
        lines.append("status: MET — 28 distinct days recorded (plan 13 §6.1 criterion 1)")
    else:
        earliest = summary["earliest_met_if_daily"]
        lines.append(
            f"status: NOT MET — {summary['days_needed']} more day(s)"
            + (f"; earliest if used daily from first: {earliest}" if earliest else "")
        )
    # ASCII-only arrow: this prints to Windows consoles (cp1252 cannot encode →)
    lines.append(f"counted by: {summary['recorded_by']} — see data/settings.json -> daily_use")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.workflow.daily_use",
        description="Daily-use tracker for the v0.7 four-week gate (plan 11 §5).",
    )
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    parser.add_argument(
        "--mark",
        nargs="?",
        const="",
        metavar="DATE",
        help="attest a day of use as YYYY-MM-DD (default: today); for days before the tracker existed",
    )
    args = parser.parse_args(argv)
    if args.mark is not None:
        try:
            added = record_use(today=args.mark or None)
        except ValueError as exc:
            print(f"error: {exc}")
            return 2
        day = _normalize_day(args.mark or None)
        print(f"recorded {day}" if added else f"{day} already recorded")
        if args.json:
            print(json.dumps(usage_summary(), sort_keys=True))
        return 0
    summary = usage_summary()
    print(json.dumps(summary, sort_keys=True) if args.json else format_summary(summary))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via main() in tests
    raise SystemExit(main())
