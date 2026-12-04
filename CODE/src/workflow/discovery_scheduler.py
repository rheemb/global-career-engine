"""Daily discovery scheduler (stage-6 §2.1).

Mirrors :mod:`src.workflow.cron_watcher` mechanics — parse an explicit
``HH:MM IANA/Zone`` schedule, ``is_due`` against a fake-able clock, backfill
on boot (Q6.1) — but the tick calls :func:`src.etl.discovery.runner.run_discovery`
directly: discovery is ETL, **not** a workflow command, so the worker and the
approval gates are untouched.

Gate (stage-6 §2.2): the thread starts only when the env flag
``GCE_ENABLE_DISCOVERY`` **and** the ``discovery.enabled`` setting both say
on (env is the master switch — unset means nothing starts, so tests and the
default deployment are unaffected; settings.enabled is the operator
kill-switch that works without restarting).

Semantics (Q6.1 + stage-6 §3):
- **backfill**: on boot and on every tick, a gap since the last *successful*
  run older than 24h (or no successful run ever) runs once immediately;
  because the run refreshes the last-run timestamp, a second boot the same
  day never backfills twice.
- **is_due**: the day's schedule time has passed in the schedule's timezone
  AND there is no successful run yet today (a manual "Search now" counts as
  the day's run — the operator already searched, no duplicate cron run).
- **overlap**: one in-process lock; a tick while a run is in progress is
  skipped with a log line and leaves no partial state (``run_discovery``
  finishes its own run row in a ``finally``).

The daemon thread is registered by
:func:`src.workflow.bootstrap.start_discovery_scheduler_if_enabled`.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, time as wall_time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from src.workflow.discovery_cadence import local_occurrence

logger = logging.getLogger("workflow.discovery_scheduler")

ENV_FLAG = "GCE_ENABLE_DISCOVERY"
ENV_TRUE = {"1", "true", "yes", "on"}
BACKFILL_GAP = timedelta(hours=24)
DEFAULT_TICK_SECONDS = 60.0


def env_enabled() -> bool:
    """The owner's master switch: ``GCE_ENABLE_DISCOVERY`` in ``.env``."""
    import os

    return str(os.environ.get(ENV_FLAG, "")).strip().lower() in ENV_TRUE


def parse_schedule(text: Any) -> tuple[int, int, str] | None:
    """``"07:00 America/New_York"`` → ``(7, 0, "America/New_York")``.

    Invalid input logs a warning and returns ``None`` (the scheduler then
    stays disabled — schedule problems never crash a boot).
    """
    raw = str(text or "").strip()
    parts = raw.split()
    if len(parts) != 2:
        logger.warning("[discovery] invalid schedule %r (expected 'HH:MM Area/City'); scheduler disabled", raw)
        return None
    time_part, tzname = parts
    hour_text, sep, minute_text = time_part.partition(":")
    if not sep or not (hour_text.isdigit() and minute_text.isdigit()):
        logger.warning("[discovery] invalid schedule %r (expected 'HH:MM Area/City'); scheduler disabled", raw)
        return None
    hour, minute = int(hour_text), int(minute_text)
    if not (0 <= hour < 24 and 0 <= minute < 60):
        logger.warning("[discovery] invalid schedule %r (time out of range); scheduler disabled", raw)
        return None
    try:
        ZoneInfo(tzname)
    except Exception:  # noqa: BLE001 - any tzdata failure means "unknown zone"
        logger.warning("[discovery] invalid schedule %r (unknown IANA timezone %r); scheduler disabled", raw, tzname)
        return None
    return hour, minute, tzname


def scheduler_enabled(
    settings: dict[str, Any] | None = None,
    *,
    settings_loader: Callable[[], dict[str, Any]] | None = None,
) -> bool:
    """Env flag AND ``discovery.enabled`` must both be on (stage-6 §2.2)."""
    if not env_enabled():
        return False
    if settings is None:
        if settings_loader is None:
            from src.workflow.discovery_settings import load_discovery_settings

            settings_loader = load_discovery_settings
        settings = settings_loader()
    return bool((settings or {}).get("enabled", True))


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class DiscoveryScheduler:
    """One daily schedule with backfill, overlap protection, fake-able clock."""

    def __init__(
        self,
        store: Any,
        *,
        schedule: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        last_run_fn: Callable[[], datetime | None] | None = None,
        run_fn: Callable[[], Any] | None = None,
        settings_loader: Callable[[], dict[str, Any]] | None = None,
        owner: str = "",
        run_occurrence_fn: Callable[[str], Any] | None = None,
    ) -> None:
        self.store = store
        self._settings_loader = settings_loader
        self._schedule_override = schedule
        if schedule is None:
            if settings_loader is not None:
                schedule = str((settings_loader() or {}).get("schedule") or "")
            else:
                from src.workflow.discovery_settings import load_discovery_settings

                schedule = str(load_discovery_settings().get("schedule") or "")
        self._parsed = parse_schedule(schedule)
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._manual_success_override = last_run_fn
        self._last_run = last_run_fn or (lambda: _last_successful_run(self.store))
        self._run = run_fn or (lambda: _run_discovery_now(self.store))
        self._run_occurrence = run_occurrence_fn or (lambda request_id: _run_discovery_now(self.store, request_id=request_id, scheduled_owner=self._owner))
        self._owner = owner or uuid.uuid4().hex
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._tick_seconds = DEFAULT_TICK_SECONDS

    # --- gating -------------------------------------------------------------

    def _settings(self) -> dict[str, Any]:
        if self._settings_loader is not None:
            return self._settings_loader() or {}
        from src.workflow.discovery_settings import load_discovery_settings

        return load_discovery_settings()

    def _resolve_cadence(self) -> dict[str, Any]:
        """The durable cadence: an explicit setting, else the legacy schedule."""
        from src.workflow.discovery_settings import effective_cadence

        settings = dict(self._settings())
        if self._schedule_override is not None:
            settings["schedule"] = self._schedule_override
        return effective_cadence(settings)

    @property
    def cadence(self) -> dict[str, Any]:
        """The durable cadence this scheduler claims occurrences for."""
        return self._resolve_cadence()

    @property
    def enabled(self) -> bool:
        """Schedule parsed AND env+settings gates open (checked per tick)."""
        if not (self.cadence if self._durable_supported() else self._parsed):
            return False
        return scheduler_enabled(settings_loader=self._settings_loader)

    @property
    def schedule_label(self) -> str:
        if self._durable_supported():
            cadence = self.cadence
            return f"{cadence['cadence']} {cadence.get('clock_local', '')}".strip() if cadence else "disabled"
        if self._parsed is None:
            return "disabled"
        return f"{self._parsed[0]:02d}:{self._parsed[1]:02d}"

    # --- due logic ----------------------------------------------------------

    def is_due(self, now: datetime | None = None) -> bool:
        """The schedule time passed today (tz-aware) with no run yet today."""
        if self._parsed is None:
            return False
        hour, minute, tzname = self._parsed
        tz = ZoneInfo(tzname)
        current = _as_utc(now if now is not None else self._now()) or datetime.now(timezone.utc)
        local = current.astimezone(tz)
        scheduled_today = local_occurrence(local.date(), wall_time(hour, minute), tz)
        if scheduled_today is None or current < scheduled_today:
            return False  # not yet the scheduled time
        last = _as_utc(self._last_run())
        if last is None:
            return True
        return last.astimezone(tz).date() != local.date()  # already ran today → not due

    def backfill_due(self, now: datetime | None = None) -> bool:
        """Q6.1: no successful run in the last 24h (or ever)."""
        current = _as_utc(now if now is not None else self._now()) or datetime.now(timezone.utc)
        last = _as_utc(self._last_run())
        if last is None:
            return True
        return (current - last) > BACKFILL_GAP

    # --- tick ---------------------------------------------------------------

    def tick(self) -> str:
        """One scheduler decision: ``backfill``/``ran`` or a skip status."""
        if not self.enabled:
            return "disabled"
        if not self._lock.acquire(blocking=False):
            logger.warning("[discovery] run already in progress; tick skipped")
            return "in_progress"
        try:
            now = _as_utc(self._now()) or datetime.now(timezone.utc)
            durable = self._tick_occurrence(now)
            if durable is not None:
                return durable
            if self.backfill_due(now):
                return "backfill" if self._execute(now, reason="backfill") else "failed"
            if self.is_due(now):
                return "ran" if self._execute(now, reason="cron") else "failed"
            return "not_due"
        finally:
            self._lock.release()

    # --- durable occurrence claim (GCE-016) ---------------------------------

    def _durable_supported(self) -> bool:
        """True when the store can own durable schedules and occurrences."""
        return hasattr(self.store, "transaction") and hasattr(self.store, "list_discovery_profiles")

    def _day_already_served(self, occurrence_utc: datetime, cadence: dict[str, Any]) -> bool:
        """True when a successful run already covered that local day.

        The legacy rule (a manual "Search now" counts as the day's run)
        survives in the durable model: the occurrence is settled instead of
        repeated.
        """
        tzname = str(cadence.get("timezone") or "")
        if cadence.get("cadence") not in {"daily", "weekdays", "custom"} or not tzname:
            return False
        try:
            zone = ZoneInfo(tzname)
        except Exception:  # noqa: BLE001 - an unknown zone means "no local day"
            return False
        day = occurrence_utc.astimezone(zone).date()
        if self._manual_success_override is not None:
            last = _as_utc(self._manual_success_override())
            return last is not None and last.astimezone(zone).date() == day

        from src.etl.discovery.providers.official_feeds import FEEDS, watchlist_digest
        from src.etl.discovery.registry import provider_chain
        from src.etl.discovery.scopes import digest

        settings = self._settings()
        mode = str(settings.get("mode") or "free").strip().lower()
        profiles = self.store.list_discovery_profiles(enabled_only=True)
        chain = provider_chain(mode, settings.get("providers"))
        binding = digest({"profiles": profiles, "mode": mode, "chain": chain})
        start = datetime.combine(day, wall_time.min, tzinfo=zone).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), wall_time.min, tzinfo=zone).astimezone(timezone.utc)
        watchlists = settings.get("employer_watchlists") or []
        expected = {name: watchlist_digest(name, watchlists) for name in chain if name in FEEDS}
        with self.store._read() as conn:
            rows = conn.execute(
                """SELECT s.result_json FROM discovery_runs r JOIN discovery_search_runs s USING(run_id)
                   WHERE r.trigger='manual' AND s.status IN ('completed','empty') AND s.request_digest=?
                   AND julianday(r.finished_at)>=julianday(?) AND julianday(r.finished_at)<julianday(?)""",
                (binding, start.isoformat(), end.isoformat()),
            )
            for row in rows:
                result = json.loads(row["result_json"] or "{}")
                providers = result.get("per_provider") or {}
                if all(
                    len(entries := providers.get(name, {}).get("requests", [])) == len(profiles)
                    and all(entry.get("watchlist_digest") == value for entry in entries)
                    for name, value in expected.items()
                ):
                    return True
        return False

    def _tick_occurrence(self, now: datetime) -> str | None:
        """Claim and run the due UTC occurrence, exactly once.

        Returns the tick status when the durable path owns the decision, and
        ``None`` only for a legacy store without durable store methods.
        A durable store with a missing or unreadable ledger fails closed.
        """
        if not self._durable_supported():
            return None
        try:
            from src.workflow import discovery_occurrences as occurrences

            schedule = occurrences.ensure_schedule(self.store, self._resolve_cadence, now=now)
            if not schedule:
                return "disabled"
            occurrences.reconcile_occurrences(self.store, now=now)
            due = occurrences.due_occurrence(self.store, now=now)
        except Exception:  # noqa: BLE001 - the durable path must never kill the loop
            logger.exception("[discovery] durable occurrence check failed")
            return "failed"
        if due is None:
            # The durable schedule owns the decision: nothing is due, so the
            # legacy backfill/due logic must not run a second search.
            return "stale" if occurrences.advance_stale_schedule(self.store, now=now) else "not_due"
        if self._day_already_served(due["occurrence_utc"], due.get("cadence") or {}):
            # The historical rule still holds: a manual "Search now" counts as
            # the day's run. The slot is settled, never repeated.
            claim = occurrences.claim_occurrence(self.store, due, owner=self._owner, now=now)
            if claim.get("claimed"):
                occurrences.finish_occurrence(
                    self.store, str(claim["occurrence_key"]), status="satisfied", owner=self._owner,
                    result={"reason": "the local day was already served by a successful run"}, now=now,
                )
            return "not_due"
        claim = occurrences.claim_occurrence(self.store, due, owner=self._owner, now=now)
        if not claim["claimed"]:
            # Another worker owns this occurrence. The legacy path must not
            # run it a second time.
            logger.info("[discovery] occurrence %s is already claimed", claim.get("occurrence_key"))
            return "claimed_elsewhere"
        request_key = str(claim.get("request_key") or claim.get("occurrence_key") or "")
        stopped = threading.Event()

        def renew_claim() -> None:
            while not stopped.wait(60):
                try:
                    if not occurrences.renew_occurrence(self.store, request_key, owner=self._owner, now=self._now()):
                        break
                except Exception:
                    logger.exception("[discovery] occurrence lease heartbeat failed")

        heartbeat = threading.Thread(target=renew_claim, name="discovery-occurrence-heartbeat", daemon=True)
        heartbeat.start()
        try:
            result = self._run_occurrence(request_key)
        except Exception:  # noqa: BLE001 - a failed run must not kill the loop
            logger.exception("[discovery] scheduled occurrence failed")
            occurrences.fail_occurrence(self.store, request_key, owner=self._owner, now=self._now())
            return "failed"
        finally:
            stopped.set()
        status = _occurrence_status(result)
        result = result if isinstance(result, dict) else {}
        finished = occurrences.finish_occurrence(self.store, str(claim["occurrence_key"]), status=status,
                                                 owner=self._owner, run_id=str(result.get("run_id") or ""),
                                                 result=result, now=self._now())
        if not finished:
            return "interrupted"
        found = int((result or {}).get("found") or 0) if isinstance(result, dict) else 0
        new = int((result or {}).get("new") or 0) if isinstance(result, dict) else 0
        logger.info("[discovery] occurrence %s complete (%s): found=%d new=%d",
                    claim.get("occurrence_key"), status, found, new)
        return "ran" if status in {"completed", "empty", "partial"} else "failed"

    def _execute(self, now: datetime, *, reason: str) -> bool:
        try:
            result = self._run()
        except Exception:  # noqa: BLE001 - a failed run must not kill the loop
            logger.exception("[discovery] scheduled run failed (%s)", reason)
            return False
        if isinstance(result,dict) and result.get('status') in {'blocked','failed','running'}:
            logger.info('[discovery] scheduled request did not complete: %s',result['status'])
            return False
        found = int((result or {}).get("found") or 0) if isinstance(result, dict) else 0
        new = int((result or {}).get("new") or 0) if isinstance(result, dict) else 0
        logger.info("[discovery] scheduled run complete (%s): found=%d new=%d", reason, found, new)
        return True

    # --- daemon thread ------------------------------------------------------

    def start_background(self, *, tick_seconds: float = DEFAULT_TICK_SECONDS) -> None:
        """Register the daemon loop (idempotent)."""
        if self._thread is not None:
            return
        self._tick_seconds = float(tick_seconds)
        self._thread = threading.Thread(target=self._loop, name="discovery-scheduler", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the loop must outlive any tick
                logger.exception("[discovery] scheduler tick crashed")
            time.sleep(self._tick_seconds)


def _last_successful_run(store: Any) -> datetime | None:
    """``finished_at`` of the newest finished discovery run (UTC), else None."""
    try:
        row = store.last_discovery_run()
    except Exception:  # noqa: BLE001 - an unreadable store means "never ran"
        return None
    if not row:
        return None
    # S7 durable status distinguishes a blocked/failed request from a real scan.
    try:
        with store._read() as conn:
            successful=conn.execute("SELECT r.* FROM discovery_runs r LEFT JOIN discovery_search_runs s ON s.run_id=r.run_id WHERE COALESCE(r.finished_at,'')!='' AND (s.status IS NULL OR s.status IN ('completed','empty','partial')) ORDER BY r.started_at DESC,r.run_id DESC LIMIT 1").fetchone()
        if successful is None:return None
        row=dict(successful)
    except (AttributeError,KeyError):
        pass  # Legacy scheduler test doubles and pre-S7 records retain behavior.
    raw = str(row.get("finished_at") or "").strip()
    if not raw:
        return None  # started but not finished → not a successful run
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return _as_utc(parsed)


def _run_discovery_now(
    store: Any, *, trigger: str = "cron", request_id: str = "", scheduled_owner: str = "",
) -> dict[str, Any]:
    from src.etl.discovery.runner import run_discovery

    profiles = store.list_discovery_profiles()
    return run_discovery(profiles, trigger, store, request_id=request_id or None, scheduled_owner=scheduled_owner)


def _occurrence_status(result: Any) -> str:
    """Map a discovery result onto the durable occurrence outcome.

    A run that found nothing is a *completed* occurrence, not a failure; a run
    that never finished (replayed as ``running``) is *interrupted* work, which
    stays visibly different from both.
    """
    if not isinstance(result, dict):
        return "failed"
    status = str(result.get("status") or "")
    if status in {"completed", "empty"}:
        return status
    if status == "partial":
        return "partial"
    if status in {"running", "interrupted"}:
        return "interrupted"
    if status == "blocked":
        return "blocked"
    return "failed"


__all__ = [
    "ENV_FLAG",
    "BACKFILL_GAP",
    "DiscoveryScheduler",
    "env_enabled",
    "parse_schedule",
    "scheduler_enabled",
    "_occurrence_status",
    "_run_discovery_now",
    "_last_successful_run",
]
