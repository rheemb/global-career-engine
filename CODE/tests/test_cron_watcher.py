"""Phase 14 tests for the deterministic 08:00 Mini-Google watcher.

Hermetic: temporary SQLite store, temporary export files, fake clock and
injected stat/reader. No network, no LLM, no Telegram, no browser.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agents import llm
from workflow.cron_watcher import (
    AutonomousConfig,
    CronWatcher,
    WatcherConfigError,
    WatcherSettings,
    WorkerSettings,
    load_autonomous_config,
)
from etl.intake import prepare_export_rows
from workflow.worker import WorkflowWorker
from db.workflow_store import WorkflowStore

# 2026-01-05 08:00 America/New_York (EST, UTC-5) and the next day.
DAY1_0800 = "2026-01-05T13:00:00+00:00"
DAY2_0800 = "2026-01-06T13:00:00+00:00"


def mini_row(title: str = "Data Engineer", url: str = "https://acme.example/jobs/1", description: str = "python sql pipelines") -> dict:
    return {
        "company_name": "Acme",
        "job_title": title,
        "apply_url": url,
        "relevance_score": 0.9,
        "job_description": description,
    }


class _FakeStat:
    def __init__(self, size: int, mtime_ns: int) -> None:
        self.st_size = size
        self.st_mtime_ns = mtime_ns


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = WorkflowStore(self.root / "workflow.db")
        self.export = self.root / "mini_export.json"
        self.write_export([mini_row()])
        self.worker = WorkflowWorker(self.store, None)
        self.config = AutonomousConfig(
            watcher=WatcherSettings(
                enabled=True,
                schedule="08:00",
                timezone="America/New_York",
                source="mini_google",
                source_path=str(self.export),
                target_country="US",
                catch_up=True,
            ),
            worker=WorkerSettings(),
        )

    def write_export(self, rows: list[dict]) -> None:
        self.export.write_text(json.dumps(rows), encoding="utf-8")

    def bump_mtime(self, delta_ns: int = 1_000_000_000) -> None:
        stat = os.stat(self.export)
        os.utime(self.export, ns=(stat.st_atime_ns, stat.st_mtime_ns + delta_ns))

    def watcher(self, *, config: AutonomousConfig | None = None, **kwargs) -> CronWatcher:
        return CronWatcher(
            self.store,
            config=config or self.config,
            worker=self.worker,
            clock=lambda: DAY1_0800,
            **kwargs,
        )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class ConfigTests(unittest.TestCase):
    def test_enabled_watcher_requires_explicit_timezone_and_path(self) -> None:
        with self.assertRaises(WatcherConfigError):
            WatcherSettings(enabled=True, timezone="", source_path="/tmp/x.json", target_country="US").validate_explicit()
        with self.assertRaises(WatcherConfigError):
            WatcherSettings(enabled=True, timezone="America/New_York", source_path="", target_country="US").validate_explicit()
        with self.assertRaises(WatcherConfigError):
            WatcherSettings(enabled=True, timezone="Not/AZone", source_path="/tmp/x.json", target_country="US").validate_explicit()

    def test_load_from_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "autonomous.yaml"
            path.write_text(
                "version: 1\nwatcher:\n  enabled: true\n  timezone: Europe/Dublin\n  source_path: /tmp/jobs.json\n  target_country: EU\n",
                encoding="utf-8",
            )
            config = load_autonomous_config(path)
            config.validate_for_run()
            self.assertTrue(config.watcher.enabled)
            self.assertEqual(config.watcher.timezone, "Europe/Dublin")

    def test_repository_default_config_is_disabled(self) -> None:
        config = load_autonomous_config()
        self.assertFalse(config.watcher.enabled)
        self.assertEqual(config.watcher.schedule, "08:00")


# ---------------------------------------------------------------------------
# Deterministic ticks
# ---------------------------------------------------------------------------


class TickTests(_Case):
    def test_disabled_watcher_stops(self) -> None:
        config = self.config.model_copy(update={"watcher": self.config.watcher.model_copy(update={"enabled": False})})
        result = self.watcher(config=config).run_once()
        self.assertEqual(result.status, "disabled")
        self.assertEqual(self.store.list_jobs(), [])
        self.assertIsNone(self.store.source_state("mini_google"))

    def test_new_row_creates_job_event_and_autonomous_start(self) -> None:
        result = self.watcher().run_once(force=True)
        self.assertEqual(result.status, "imported")
        self.assertEqual(result.created, 1)
        self.assertEqual(result.events, 1)
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(len(result.command_ids), 1)

        command = self.store.get_command(result.command_ids[0])
        self.assertEqual(command.command_type, "START_WORKFLOW")
        workflow = command.payload["workflow"]
        self.assertEqual(workflow["execution_mode"], "AUTONOMOUS")
        self.assertEqual(workflow["initiator"]["source"], "cron")
        self.assertEqual(workflow["target_country"], "US")

    def test_unchanged_metadata_stops(self) -> None:
        first = self.watcher().run_once(force=True)
        self.assertEqual(first.status, "imported")

        second = self.watcher().run_once(force=True)
        self.assertEqual(second.status, "unchanged")
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(len(self.store.list_events()), 1)
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_changed_metadata_same_hash_stops(self) -> None:
        self.watcher().run_once(force=True)
        self.bump_mtime()

        result = self.watcher().run_once(force=True)
        self.assertEqual(result.status, "unchanged_content")
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(len(self.store.list_events()), 1)
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_changed_row_creates_one_revision_and_start(self) -> None:
        first = self.watcher().run_once(force=True)
        self.assertEqual(first.created, 1)
        self.write_export([mini_row(description="python sql spark kafka streaming")])

        second = self.watcher().run_once(force=True)
        self.assertEqual(second.status, "imported")
        self.assertEqual(second.updated, 1)
        self.assertEqual(second.created, 0)
        self.assertEqual(len(second.command_ids), 1)
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(self.store.list_jobs()[0]["current_revision"], 2)
        self.assertEqual(len(self.store.list_events()), 2)
        self.assertEqual(len(self.store.list_commands()), 2)

    def test_dry_run_does_not_persist(self) -> None:
        result = self.watcher().run_once(force=True, dry_run=True)
        self.assertEqual(result.status, "dry_run")
        self.assertEqual(result.rows, 1)
        self.assertEqual(self.store.list_jobs(), [])
        self.assertEqual(self.store.list_events(), [])
        self.assertIsNone(self.store.get_command("anything"))

    def test_partial_file_does_not_consume_cursor(self) -> None:
        stat_calls = [_FakeStat(size=100, mtime_ns=111), _FakeStat(size=100, mtime_ns=222)]
        watcher = self.watcher(
            stat=lambda p: stat_calls.pop(0),
            reader=lambda p: b"x" * 100,
        )
        result = watcher.run_once(force=True)
        self.assertEqual(result.status, "incomplete")
        state = self.store.source_state("mini_google")
        self.assertTrue(state is None or state.cursor == "")
        self.assertEqual(self.store.list_jobs(), [])

    def test_failed_read_does_not_consume_cursor(self) -> None:
        def _boom(path):  # pragma: no cover - invoked via injection
            raise RuntimeError("disk read failed")

        watcher = self.watcher(reader=_boom)
        result = watcher.run_once(force=True)
        self.assertEqual(result.status, "failed")
        state = self.store.source_state("mini_google")
        self.assertTrue(state is None or state.cursor == "")
        self.assertEqual(self.store.list_jobs(), [])

    def test_missing_source_stops_without_side_effects(self) -> None:
        self.export.unlink()
        result = self.watcher().run_once(force=True)
        self.assertEqual(result.status, "no_source")
        self.assertEqual(self.store.list_jobs(), [])
        state = self.store.source_state("mini_google")
        self.assertTrue(state is None or state.cursor == "")


# ---------------------------------------------------------------------------
# Concurrency / schedule
# ---------------------------------------------------------------------------


class ScheduleTests(_Case):
    def test_lease_prevents_concurrent_ticks(self) -> None:
        self.assertTrue(self.store.acquire_source_lease("mini_google", "other", lease_seconds=900, now=DAY1_0800))
        blocked = self.watcher().run_once(force=True)
        self.assertEqual(blocked.status, "skipped_lease")
        self.assertEqual(self.store.list_jobs(), [])

        self.store.release_source_lease("mini_google", "other")
        ok = self.watcher().run_once(force=True)
        self.assertEqual(ok.status, "imported")

    def test_expired_lease_is_recoverable(self) -> None:
        self.assertTrue(self.store.acquire_source_lease("mini_google", "old", lease_seconds=1, now=DAY1_0800))
        later = "2026-01-05T13:05:00+00:00"
        result = self.watcher().run_once(now=later, force=True)
        self.assertEqual(result.status, "imported")

    def test_missed_run_catch_up(self) -> None:
        self.watcher().run_once(now=DAY1_0800, force=True)
        # No 08:00 run on day 2 yet: a later tick catches up.
        self.assertTrue(self.watcher().is_due(DAY2_0800))
        self.assertTrue(self.watcher().is_due("2026-01-06T20:00:00+00:00"))

    def test_no_catch_up_requires_grace_window(self) -> None:
        config = self.config.model_copy(update={"watcher": self.config.watcher.model_copy(update={"catch_up": False, "grace_minutes": 60})})
        watcher = self.watcher(config=config)
        watcher.run_once(now=DAY1_0800, force=True)
        self.assertTrue(watcher.is_due("2026-01-06T13:30:00+00:00"))  # within grace
        self.assertFalse(watcher.is_due("2026-01-06T18:00:00+00:00"))  # too late

    def test_not_due_after_today_run(self) -> None:
        watcher = self.watcher()
        watcher.run_once(now=DAY1_0800, force=True)
        result = watcher.run_once(now="2026-01-05T14:00:00+00:00")  # same day, later
        self.assertEqual(result.status, "not_due")

    def test_dst_spring_forward_is_deterministic(self) -> None:
        # 2026-03-08: 08:00 America/New_York is EDT (UTC-4) => 12:00Z.
        occurrence = self.watcher().scheduled_occurrence("2026-03-08T18:00:00+00:00")
        self.assertEqual(occurrence.isoformat(), "2026-03-08T12:00:00+00:00")
        self.assertEqual(occurrence, self.watcher().scheduled_occurrence("2026-03-08T18:00:00+00:00"))

    def test_dst_fall_back_is_deterministic(self) -> None:
        # 2026-11-01: 08:00 America/New_York is EST (UTC-5) => 13:00Z.
        occurrence = self.watcher().scheduled_occurrence("2026-11-01T20:00:00+00:00")
        self.assertEqual(occurrence.isoformat(), "2026-11-01T13:00:00+00:00")

    def test_next_run_at_is_tomorrow_after_today(self) -> None:
        next_run = self.watcher().scheduled_occurrence("2026-01-05T14:00:00+00:00", next_=True)
        self.assertEqual(next_run.isoformat(), "2026-01-06T13:00:00+00:00")


# ---------------------------------------------------------------------------
# Safety invariants
# ---------------------------------------------------------------------------


class SafetyTests(_Case):
    def test_submitted_case_is_not_reapplied(self) -> None:
        first = self.watcher().run_once(force=True)
        self.assertEqual(len(first.command_ids), 1)

        # Mark the case as submitted, then change the JD.
        with self.store.transaction() as conn:
            conn.execute("UPDATE application_cases SET status = 'COMPLETED'")
        self.write_export([mini_row(description="python sql spark kafka streaming")])

        second = self.watcher().run_once(force=True)
        self.assertEqual(second.status, "imported")
        self.assertEqual(second.updated, 1)  # revision/event still recorded
        self.assertEqual(second.command_ids, ())  # but no automatic reapplication
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_application_submission_also_blocks_reapplication(self) -> None:
        first = self.watcher().run_once(force=True)
        command = self.store.get_command(first.command_ids[0])
        workflow_id = command.payload["workflow"]["workflow_id"]
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO application_submissions (plan_id, workflow_id, status, receipt_id, created_at, updated_at) "
                "VALUES ('plan-1', ?, 'confirmed', 'rcpt-1', '', '')",
                (workflow_id,),
            )
        self.write_export([mini_row(description="changed")])
        second = self.watcher().run_once(force=True)
        self.assertEqual(second.command_ids, ())

    def test_watcher_never_calls_the_llm(self) -> None:
        with patch.object(llm, "build_llm") as spy:
            result = self.watcher().run_once(force=True)
        self.assertEqual(result.status, "imported")
        self.assertEqual(spy.call_count, 0)

    def test_cursor_and_event_are_transactional(self) -> None:
        from etl import intake as intake_module

        def _boom(*args, **kwargs):
            raise RuntimeError("event persistence failed")

        watcher = self.watcher()
        with patch.object(intake_module, "ingest_jobs_durable", _boom):
            result = watcher.run_once(force=True)
        self.assertEqual(result.status, "failed")
        state = self.store.source_state("mini_google")
        self.assertTrue(state is None or state.cursor == "")
        self.assertEqual(self.store.list_jobs(), [])

    def test_prepare_export_rows_is_deterministic_and_filters(self) -> None:
        rows = [mini_row(), {"company_name": "Low", "job_title": "Nope", "apply_url": "https://x/jobs/9", "relevance_score": 0.0}]
        prepared, filtered = prepare_export_rows(rows, input_path=self.export, import_batch="b1", min_score=0.1)
        self.assertEqual(len(prepared), 1)
        self.assertEqual(filtered, 1)
        self.assertEqual(prepared[0]["company"], "Acme")


if __name__ == "__main__":
    unittest.main()
