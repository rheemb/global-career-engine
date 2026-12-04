"""Stage-6 scheduler tests: parsing, due logic, backfill, overlap, gates.

Fully hermetic: every clock/runner/last-run is injected; the env flag is
patched; the settings file is only touched through a temp path (house rules).
Covers stage-6 §3: schedule parsing (valid / invalid → disabled + logged),
is_due across a fake clock, backfill once after a 30h gap (never twice the
same day), overlap skip with no partial state, and env/settings-off → the
thread never starts.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from src.workflow.bootstrap import start_discovery_scheduler_if_enabled
from src.workflow.discovery_cadence import local_occurrence
from src.workflow.discovery_scheduler import DiscoveryScheduler, env_enabled, parse_schedule, scheduler_enabled
from src.workflow import discovery_settings as disc
from src.workflow import ui_data

TZ = "America/New_York"
SCHEDULE = f"07:00 {TZ}"


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


class CadenceTests(unittest.TestCase):
    def test_spring_gap_moves_to_the_first_valid_minute(self) -> None:
        occurrence = local_occurrence(date(2026, 3, 8), time(2, 30), ZoneInfo(TZ))
        self.assertEqual(occurrence, _utc(2026, 3, 8, 7))

    def test_fall_fold_counts_only_the_first_occurrence(self) -> None:
        zone = ZoneInfo(TZ)
        self.assertEqual(local_occurrence(date(2026, 11, 1), time(1, 30), zone), _utc(2026, 11, 1, 5, 30))

    def test_skipped_civil_date_has_no_occurrence(self) -> None:
        self.assertIsNone(local_occurrence(date(2011, 12, 30), time(7), ZoneInfo("Pacific/Apia")))

    def test_clock_must_be_local_and_have_minute_precision(self) -> None:
        for clock in (time(7, tzinfo=timezone.utc), time(7, 0, 1)):
            with self.subTest(clock=clock), self.assertRaisesRegex(ValueError, "minute precision"):
                local_occurrence(date(2026, 1, 1), clock, ZoneInfo(TZ))

    def test_legacy_due_comparison_stays_due_after_the_clock_folds_back(self) -> None:
        scheduler = DiscoveryScheduler(object(), schedule=f"01:30 {TZ}", last_run_fn=lambda: None)
        self.assertFalse(scheduler.is_due(_utc(2026, 11, 1, 5, 29)))
        self.assertTrue(scheduler.is_due(_utc(2026, 11, 1, 6, 10)))


class ScheduleParsingTests(unittest.TestCase):
    def test_valid_schedule_parses(self) -> None:
        self.assertEqual(parse_schedule("07:00 America/New_York"), (7, 0, "America/New_York"))
        self.assertEqual(parse_schedule("  23:59  Europe/Paris  "), (23, 59, "Europe/Paris"))

    def test_invalid_schedules_log_and_return_none(self) -> None:
        for bad in ("", "07:00", "0700 America/New_York", "25:00 America/New_York", "07:60 UTC", "07:00 Not/AZone", "7am"):
            with self.subTest(schedule=bad):
                with self.assertLogs("workflow.discovery_scheduler", level="WARNING") as cm:
                    self.assertIsNone(parse_schedule(bad))
                self.assertIn("invalid schedule", cm.output[0])

    def test_invalid_schedule_disables_the_scheduler(self) -> None:
        with self.assertLogs("workflow.discovery_scheduler", level="WARNING"):
            sched = DiscoveryScheduler(object(), schedule="banana", settings_loader=lambda: {"enabled": True})
        self.assertFalse(sched.enabled)
        self.assertEqual(sched.schedule_label, "disabled")
        with mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": "1"}):
            self.assertEqual(sched.tick(), "disabled")


class IsDueTests(unittest.TestCase):
    def _sched(self, last_run: datetime | None) -> DiscoveryScheduler:
        return DiscoveryScheduler(
            object(),
            schedule=SCHEDULE,
            now_fn=lambda: _utc(2026, 10, 2, 12, 0),  # 08:00 in New York (EDT)
            last_run_fn=lambda: last_run,
            run_fn=lambda: {"found": 0, "new": 0},
            settings_loader=lambda: {"enabled": True, "schedule": SCHEDULE},
        )

    def test_due_now(self) -> None:
        # past today's 07:00 local, last success was yesterday → due
        self.assertTrue(self._sched(_utc(2026, 10, 1, 15, 0)).is_due())

    def test_not_due_before_schedule_time(self) -> None:
        sched = DiscoveryScheduler(
            object(),
            schedule=SCHEDULE,
            now_fn=lambda: _utc(2026, 10, 2, 9, 0),  # 05:00 local — before 07:00
            last_run_fn=lambda: _utc(2026, 10, 1, 15, 0),
            run_fn=lambda: {"found": 0, "new": 0},
            settings_loader=lambda: {"enabled": True, "schedule": SCHEDULE},
        )
        self.assertFalse(sched.is_due())

    def test_already_run_today_is_not_due(self) -> None:
        # a manual Search now at 06:30 local counts as today's run (Q6.1)
        self.assertFalse(self._sched(_utc(2026, 10, 2, 10, 30)).is_due())

    def test_never_ran_is_due_after_schedule_time(self) -> None:
        self.assertTrue(self._sched(None).is_due())

    def test_naive_timestamps_treated_as_utc(self) -> None:
        sched = self._sched(None)
        sched._last_run = lambda: datetime(2026, 10, 1, 15, 0)  # naive → assumed UTC
        self.assertTrue(sched.is_due())


class BackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": "1"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.now = _utc(2026, 10, 2, 12, 0)
        self.holder: dict[str, datetime | None] = {"last": self.now - timedelta(hours=30)}
        self.runs: list[str] = []

    def _sched(self) -> DiscoveryScheduler:
        def run() -> dict:
            self.runs.append("ran")
            self.holder["last"] = self.now  # a finished run refreshes last-run
            return {"found": 3, "new": 1}

        return DiscoveryScheduler(
            object(),
            schedule=SCHEDULE,
            now_fn=lambda: self.now,
            last_run_fn=lambda: self.holder["last"],
            run_fn=run,
            settings_loader=lambda: {"enabled": True, "schedule": SCHEDULE},
        )

    def test_backfill_triggers_once_after_a_30h_gap(self) -> None:
        sched = self._sched()
        self.assertTrue(sched.backfill_due())
        self.assertEqual(sched.tick(), "backfill")
        self.assertEqual(self.runs, ["ran"])
        # immediate second tick: fresh last-run → nothing to do
        self.assertEqual(sched.tick(), "not_due")
        # second boot the same day (new instance, same store state) → still nothing
        self.assertEqual(self._sched().tick(), "not_due")
        self.assertEqual(self.runs, ["ran"])  # never twice

    def test_no_backfill_within_24h(self) -> None:
        self.holder["last"] = self.now - timedelta(hours=23)
        sched = self._sched()
        self.assertFalse(sched.backfill_due())
        # past today's 07:00 local with no run today → normal cron fire instead
        self.assertEqual(sched.tick(), "ran")
        self.assertEqual(self.runs, ["ran"])

    def test_due_tick_runs_the_cron_path(self) -> None:
        self.holder["last"] = _utc(2026, 10, 1, 15, 0)  # yesterday, <24h? no: 21h → not backfill
        sched = self._sched()
        self.assertEqual(sched.tick(), "ran")
        self.assertEqual(self.runs, ["ran"])


class OverlapAndFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": "1"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.now = _utc(2026, 10, 2, 12, 0)
        self.runs: list[str] = []
        self.holder: dict[str, datetime | None] = {"last": self.now - timedelta(hours=30)}

    def _sched(self, run_fn) -> DiscoveryScheduler:
        return DiscoveryScheduler(
            object(),
            schedule=SCHEDULE,
            now_fn=lambda: self.now,
            last_run_fn=lambda: self.holder["last"],
            run_fn=run_fn,
            settings_loader=lambda: {"enabled": True, "schedule": SCHEDULE},
        )

    def test_tick_skipped_while_a_run_is_in_progress(self) -> None:
        sched = self._sched(lambda: self.runs.append("ran") or {"found": 0, "new": 0})
        self.assertTrue(sched._lock.acquire(blocking=False))
        try:
            with self.assertLogs("workflow.discovery_scheduler", level="WARNING") as cm:
                self.assertEqual(sched.tick(), "in_progress")
        finally:
            sched._lock.release()
        self.assertIn("run already in progress", cm.output[0])
        self.assertEqual(self.runs, [])  # skipped → no partial state

    def test_failed_run_is_logged_and_releases_the_lock(self) -> None:
        calls: list[int] = []

        def flaky() -> dict:
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("store exploded")
            return {"found": 1, "new": 1}

        sched = self._sched(flaky)
        with self.assertLogs("workflow.discovery_scheduler", level="ERROR") as cm:
            self.assertEqual(sched.tick(), "failed")
        self.assertIn("scheduled run failed", cm.output[0])
        self.assertEqual(sched.tick(), "backfill")  # lock released; retried
        self.assertEqual(len(calls), 2)


class GateTests(unittest.TestCase):
    """env + settings agreement → the thread starts or it does not (§2.2)."""

    def test_env_flag_parsing(self) -> None:
        for value, expected in (("1", True), ("true", True), ("YES", True), ("", False), ("0", False), ("no", False)):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": value}):
                self.assertEqual(env_enabled(), expected)

    def test_env_off_thread_never_starts(self) -> None:
        factories: list[object] = []
        with mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": ""}):
            started = start_discovery_scheduler_if_enabled(
                object(), scheduler_factory=lambda store: factories.append(store)
            )
        self.assertFalse(started)
        self.assertEqual(factories, [])  # factory never even built

    def test_settings_off_thread_never_starts(self) -> None:
        factories: list[object] = []
        with mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": "1"}), mock.patch.object(
            disc, "load_discovery_settings", return_value={"enabled": False, "schedule": SCHEDULE}
        ):
            started = start_discovery_scheduler_if_enabled(
                object(), scheduler_factory=lambda store: factories.append(store)
            )
        self.assertFalse(started)
        self.assertEqual(factories, [])

    def test_both_on_starts_and_logs_the_startup_line(self) -> None:
        created: dict[str, object] = {}

        class FakeScheduler:
            enabled = True
            schedule_label = "daily 07:00"

            def __init__(self, store):
                self.store = store
                self.started = False

            def backfill_due(self) -> bool:
                return False

            def start_background(self) -> None:
                self.started = True

        def factory(store):
            sched = FakeScheduler(store)
            created["sched"] = sched
            return sched

        marker = object()
        with mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": "1"}):
            with self.assertLogs("workflow.bootstrap", level="INFO") as cm:
                started = start_discovery_scheduler_if_enabled(marker, scheduler_factory=factory)
        self.assertTrue(started)
        self.assertIs(created["sched"].store, marker)
        self.assertTrue(created["sched"].started)
        self.assertIn("[discovery] scheduler enabled · daily 07:00 · backfill=False", cm.output[0])

    def test_invalid_schedule_does_not_start_a_thread(self) -> None:
        created: dict[str, object] = {}

        class FakeScheduler:
            enabled = False
            schedule_label = "disabled"

            def __init__(self, store):
                created["sched"] = self

            def start_background(self):  # pragma: no cover - must not run
                raise AssertionError("thread must not start for an invalid schedule")

        with mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": "1"}):
            with self.assertLogs("workflow.bootstrap", level="INFO") as cm:
                started = start_discovery_scheduler_if_enabled(object(), scheduler_factory=FakeScheduler)
        self.assertFalse(started)
        self.assertIn("not started", cm.output[0])

    def test_scheduler_enabled_requires_env_and_settings(self) -> None:
        with mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": ""}):
            self.assertFalse(scheduler_enabled(settings={"enabled": True}))
        with mock.patch.dict(os.environ, {"GCE_ENABLE_DISCOVERY": "1"}):
            self.assertTrue(scheduler_enabled(settings={"enabled": True}))
            self.assertFalse(scheduler_enabled(settings={"enabled": False}))


class SettingsEnabledTests(unittest.TestCase):
    """discovery.enabled is operator-facing, validated, defaults on (§2.2)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_is_enabled(self) -> None:
        self.assertIs(disc.DEFAULTS["enabled"], True)

    def test_enabled_round_trips_through_save(self) -> None:
        disc.save_discovery_settings({"enabled": False})
        on_disk = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertIs(on_disk["discovery"]["enabled"], False)
        self.assertIs(disc.load_discovery_settings()["enabled"], False)

    def test_enabled_rejects_non_booleans(self) -> None:
        with self.assertRaises(ValueError):
            disc.save_discovery_settings({"enabled": "yes"})


if __name__ == "__main__":
    unittest.main()
