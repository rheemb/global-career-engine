"""Durable discovery occurrence claims, restart recovery, coverage and expiry.

GCE-016. A schedule produces a sequence of UTC occurrences. This module owns
the durable side of that:

* ``discovery_schedules`` — the persisted cadence and the next occurrence the
  schedule is responsible for.
* ``discovery_occurrences`` — one row per occurrence. The occurrence key is
  unique, so an occurrence can be claimed exactly once across processes, and
  the claim advances the schedule in the same transaction: two workers ticking
  at the same time cannot both own one occurrence and cannot skip one.
* The occurrence's stable key is also the discovery request key, so the
  existing request-key ledger refuses duplicate provider work for the same
  occurrence even if a worker crashes between claiming and finishing it.

Restart recovery reconciles a recorded terminal search result before stale
ownership is treated as interrupted work, and interrupted work stays distinct
from a completed run that simply found nothing.

Everything here is durable bookkeeping over the existing store; no provider is
called by this module.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from src.workflow.discovery_cadence import (
    cadence_from_schedule,
    next_occurrence,
    occurrence_key,
    parse_cadence,
    previous_occurrence,
)
from src.workflow.question_authority import AtomicStore

#: The single operator-managed discovery schedule.
SCHEDULE_ID = "discovery"
SCHEDULE_REQUEST_PREFIX = SCHEDULE_ID + "@"

#: Terminal search-run statuses. A recorded terminal result is adopted during
#: recovery instead of running the occurrence again.
TERMINAL_SEARCH_STATUSES = frozenset({"completed", "empty", "partial", "failed", "blocked"})

#: How far back an occurrence may be recovered (the bounded catch-up window).
CATCH_UP_WINDOW = timedelta(days=7)

#: How long a claim is considered live. Older claims are stale ownership and
#: may be reconciled; a recent claim belongs to a worker that is still alive.
STALE_CLAIM_AFTER = timedelta(minutes=15)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def default_cadence(schedule: Any) -> dict[str, Any]:
    """The operator's ``schedule`` string as an explicit cadence."""
    try:
        return cadence_from_schedule(schedule)
    except ValueError:
        return parse_cadence("daily 07:00 America/New_York")


def ensure_schedule(
    store: Any, cadence: dict[str, Any] | Callable[[], dict[str, Any]], *, now: datetime | None = None,
) -> dict[str, Any]:
    """Persist the cadence and its next occurrence.

    A cadence change bumps the revision and recomputes the next occurrence;
    the occurrences already recorded stay untouched.
    """
    moment = _iso(now or _now())
    with store.transaction() as conn:
        cadence = cadence() if callable(cadence) else dict(cadence)
        if not cadence:
            return {}
        cadence_json = json.dumps(cadence, sort_keys=True)
        row = conn.execute(
            "SELECT * FROM discovery_schedules WHERE schedule_id=?", (SCHEDULE_ID,)
        ).fetchone()
        if row is None:
            moment_utc = _parse(moment) or _now()
            # The slot that already passed is the one the owner is waiting
            # for; tomorrow's slot is not claimable yet.
            first = previous_occurrence(cadence, moment_utc) or next_occurrence(cadence, moment_utc)
            conn.execute(
                "INSERT INTO discovery_schedules (schedule_id, cadence_json, revision, enabled, "
                "next_occurrence_utc, last_occurrence_utc, last_status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (SCHEDULE_ID, cadence_json, 1, 1, _iso(first) if first else "", "", "", moment, moment),
            )
        elif str(row["cadence_json"]) != cadence_json:
            moment_utc = _parse(moment) or _now()
            first = next_occurrence(cadence, moment_utc)
            conn.execute(
                "UPDATE discovery_schedules SET cadence_json=?, revision=revision+1, next_occurrence_utc=?, "
                "updated_at=? WHERE schedule_id=?",
                (cadence_json, _iso(first) if first else "", moment, SCHEDULE_ID),
            )
        saved = conn.execute(
            "SELECT * FROM discovery_schedules WHERE schedule_id=?", (SCHEDULE_ID,)
        ).fetchone()
    return dict(saved)


def load_schedule(store: Any) -> dict[str, Any] | None:
    with store._read() as conn:
        row = conn.execute(
            "SELECT * FROM discovery_schedules WHERE schedule_id=?", (SCHEDULE_ID,)
        ).fetchone()
    return dict(row) if row is not None else None


def schedule_cadence(row: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(row.get("cadence_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def due_occurrence(store: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The occurrence a tick should run, plus how many were coalesced.

    The latest due occurrence wins; the occurrences before it inside the
    catch-up window are coalesced into it (bounded catch-up). A schedule whose
    next occurrence is older than the catch-up window is stale: this function
    reports nothing and the caller decides what to do.
    """
    moment = now or _now()
    row = load_schedule(store)
    if row is None:
        return None
    if not int(row.get("enabled") or 0):
        return None
    cadence = schedule_cadence(row)
    if not cadence:
        return None
    following = _parse(row.get("next_occurrence_utc"))
    if following is None:
        following = next_occurrence(cadence, moment)
        if following is None:
            return None
    if moment - following > CATCH_UP_WINDOW:
        return None  # the schedule is too stale to claim; the caller decides
    if following > moment:
        return None
    latest = following
    coalesced = 0
    if cadence.get("cadence") == "interval":
        period = timedelta(minutes=cadence["interval_minutes"])
        coalesced = (moment - following) // period
        latest += coalesced * period
    else:
        cursor = next_occurrence(cadence, latest)
        while cursor is not None and cursor <= moment:
            latest = cursor
            coalesced += 1
            cursor = next_occurrence(cadence, latest)
    return {
        "occurrence_utc": latest,
        "occurrence_key": occurrence_key(SCHEDULE_ID, latest),
        "coalesced": coalesced,
        "cadence": cadence,
        "schedule_revision": row["revision"],
        "scheduled_next": row["next_occurrence_utc"],
    }


def claim_occurrence(
    store: Any,
    due: dict[str, Any],
    *,
    owner: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Claim one occurrence and advance the schedule in one transaction.

    Returns ``{"claimed": bool, ...}``. A second claim of the same occurrence
    is refused: the occurrence is already owned or already finished.
    """
    if not owner:
        return {"claimed": False, "reason": "missing_owner"}
    moment = _iso(now or _now())
    key = str(due["occurrence_key"])
    occurrence = due["occurrence_utc"]
    cadence = due.get("cadence") or {}
    with store.transaction() as conn:
        prior = conn.execute(
            "SELECT * FROM discovery_occurrences WHERE occurrence_key=?", (key,)
        ).fetchone()
        if prior is not None:
            return {"claimed": False, "reason": "already_claimed", "occurrence": dict(prior)}
        schedule = conn.execute(
            "SELECT revision, next_occurrence_utc, enabled FROM discovery_schedules WHERE schedule_id=?",
            (SCHEDULE_ID,),
        ).fetchone()
        if not schedule or not schedule["enabled"] or (
            schedule["revision"], schedule["next_occurrence_utc"]
        ) != (due["schedule_revision"], due["scheduled_next"]):
            return {"claimed": False, "reason": "schedule_changed"}
        active = conn.execute(
            "SELECT 1 FROM discovery_occurrences WHERE schedule_id=? AND status IN ('claimed','running')",
            (SCHEDULE_ID,),
        ).fetchone()
        if active:
            return {"claimed": False, "reason": "occurrence_in_progress"}
        following = next_occurrence(cadence, occurrence)
        conn.execute(
            "INSERT INTO discovery_occurrences (occurrence_key, schedule_id, occurrence_utc, status, attempts, "
            "request_key, claimed_by, claimed_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (key, SCHEDULE_ID, _iso(occurrence), "claimed", 1, key, str(owner or ""), moment, moment),
        )
        conn.execute(
            "UPDATE discovery_schedules SET next_occurrence_utc=?, last_occurrence_utc=?, last_status='claimed', updated_at=? "
            "WHERE schedule_id=?",
            (_iso(following) if following else "", _iso(occurrence), moment, SCHEDULE_ID),
        )
    return {"claimed": True, "occurrence_key": key, "occurrence_utc": _iso(occurrence), "request_key": key,
            "attempts": 1, "coalesced": int(due.get("coalesced") or 0)}


def advance_stale_schedule(store: Any, *, now: datetime) -> bool:
    """Move past out-of-window slots without claiming provider work."""
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM discovery_schedules WHERE schedule_id=?", (SCHEDULE_ID,)).fetchone()
        if not row:
            return False
        following = _parse(row["next_occurrence_utc"])
        if following is None or now - following <= CATCH_UP_WINDOW:
            return False
        upcoming = next_occurrence(schedule_cadence(dict(row)), now)
        conn.execute(
            "UPDATE discovery_schedules SET next_occurrence_utc=?, last_status='stale', updated_at=? WHERE schedule_id=?",
            (_iso(upcoming) if upcoming else "", _iso(now), SCHEDULE_ID),
        )
    return True


def renew_occurrence(store: Any, occurrence_key_value: str, *, owner: str, now: datetime) -> bool:
    with store.transaction() as conn:
        updated = conn.execute(
            "UPDATE discovery_occurrences SET updated_at=? WHERE occurrence_key=? AND claimed_by=? "
            "AND status IN ('claimed','running')",
            (_iso(now), occurrence_key_value, owner),
        )
    return bool(updated.rowcount)


def finish_occurrence(
    store: Any,
    occurrence_key_value: str,
    *,
    owner: str,
    status: str,
    run_id: str = "",
    result: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the terminal outcome of one occurrence."""
    moment = _iso(now or _now())
    with store.transaction() as conn:
        updated = conn.execute(
            "UPDATE discovery_occurrences SET status=?, run_id=?, result_json=?, finished_at=?, updated_at=? "
            "WHERE occurrence_key=? AND claimed_by=? AND status IN ('claimed','running')",
            (str(status), str(run_id or ""), json.dumps(result or {}, default=str), moment, moment,
             str(occurrence_key_value), owner),
        )
        if not updated.rowcount:
            return {}
        row = conn.execute(
            "SELECT * FROM discovery_occurrences WHERE occurrence_key=?", (str(occurrence_key_value),)
        ).fetchone()
        conn.execute(
            "UPDATE discovery_schedules SET last_status=?, updated_at=? "
            "WHERE schedule_id=? AND last_occurrence_utc=? AND last_status='claimed'",
            (str(status), moment, SCHEDULE_ID, row["occurrence_utc"]),
        )
    return dict(row) if row is not None else {}


class ScheduledClaimLost(ValueError):
    """The scheduled worker no longer owns the occurrence."""


def require_occurrence_owner(conn: Any, request_key: str, owner: str) -> None:
    if not owner or not conn.execute(
        "SELECT 1 FROM discovery_occurrences WHERE request_key=? AND claimed_by=? "
        "AND status IN ('claimed','running')",
        (request_key, owner),
    ).fetchone():
        raise ScheduledClaimLost("scheduled discovery occurrence is no longer owned")


@contextmanager
def scheduled_write(store: Any, claim: tuple[str, str] | None):
    """Check current ownership in the same transaction as scheduled writes."""
    if claim is None:
        yield store
    else:
        with store.transaction() as conn:
            require_occurrence_owner(conn, *claim)
            yield AtomicStore(store, conn)


def search_run_for_request(store: Any, request_key: str) -> dict[str, Any] | None:
    """The recorded search run for one occurrence key, if any."""
    with store._read() as conn:
        row = conn.execute(
            "SELECT * FROM discovery_search_runs WHERE request_key=?", (str(request_key),)
        ).fetchone()
    return dict(row) if row is not None else None


def _settle_occurrence(store: Any, request_key: str, owner: str, now: datetime, fallback: str, result_error: str = ""):
    search = search_run_for_request(store, request_key) or {}
    status = str(search.get("status") or "")
    terminal = status in TERMINAL_SEARCH_STATUSES
    try:
        result = json.loads(search.get("result_json") or "{}")
    except (TypeError, ValueError):
        result = {}
    if not terminal:
        status = fallback
        if result_error:
            result["error"] = result_error
        if search.get("run_id"):
            with store.transaction() as conn:
                conn.execute(
                    "UPDATE discovery_search_runs SET status=?, result_json=?, updated_at=? "
                    "WHERE run_id=? AND status='running'",
                    (status, json.dumps(result), _iso(now), search["run_id"]),
                )
                conn.execute(
                    "UPDATE discovery_runs SET finished_at=?, error=? "
                    "WHERE run_id=? AND COALESCE(finished_at,'')=''",
                    (_iso(now), result_error or "scheduled worker interrupted", search["run_id"]),
                )
    finished = finish_occurrence(
        store, request_key, status=status, owner=owner, run_id=str(search.get("run_id") or ""),
        result=result, now=now,
    )
    return finished, terminal


def fail_occurrence(store: Any, request_key: str, *, owner: str, now: datetime) -> dict[str, Any]:
    try:
        with scheduled_write(store, (request_key, owner)) as current:
            finished, _ = _settle_occurrence(current, request_key, owner, now, "failed", "run raised")
            return finished
    except ScheduledClaimLost:
        return {}


def reconcile_occurrences(
    store: Any,
    *,
    now: datetime | None = None,
    stale_after: timedelta = STALE_CLAIM_AFTER,
) -> list[dict[str, Any]]:
    """Restart recovery for occurrences that were claimed but never finished.

    Only stale ownership is reconciled: an occurrence claimed moments ago
    belongs to a live worker and is left alone. A recorded terminal search
    result is adopted first, so work that actually completed before the crash
    is never repeated. An occurrence without a terminal result is interrupted
    work and stays visibly different from a completed run that found nothing.
    """
    moment = now or _now()
    cutoff = moment - stale_after
    with store.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM discovery_occurrences WHERE status IN ('claimed','running') ORDER BY occurrence_utc"
        ).fetchall()
        atomic = AtomicStore(store, conn)
        recovered: list[dict[str, Any]] = []
        for row in rows:
            heartbeat = _parse(row["updated_at"]) or _parse(row["claimed_at"])
            if heartbeat is not None and heartbeat > cutoff:
                continue
            finished, terminal = _settle_occurrence(
                atomic, row["request_key"], row["claimed_by"], moment, "interrupted",
            )
            if finished:
                recovered.append({"occurrence_key": row["occurrence_key"], "status": finished["status"],
                                  "reason": "adopted_recorded_result" if terminal else "no_recorded_result"})
    return recovered


def occurrence_rows(store: Any, *, limit: int = 50) -> list[dict[str, Any]]:
    with store._read() as conn:
        rows = conn.execute(
            "SELECT * FROM discovery_occurrences ORDER BY occurrence_utc DESC LIMIT ?", (int(limit),)
        ).fetchall()
    return [dict(row) for row in rows]


__all__ = [
    "CATCH_UP_WINDOW",
    "SCHEDULE_ID",
    "STALE_CLAIM_AFTER",
    "TERMINAL_SEARCH_STATUSES",
    "claim_occurrence",
    "default_cadence",
    "due_occurrence",
    "ensure_schedule",
    "finish_occurrence",
    "load_schedule",
    "occurrence_rows",
    "reconcile_occurrences",
    "schedule_cadence",
    "search_run_for_request",
]
