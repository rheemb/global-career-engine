"""W22 — v0.6 rung 3: morning digest + pause-on-failures guard (plan doc 12).

Hermetic: temporary database, patched ``ui_data._settings_path``, env vars
cleaned, fake Telegram transport. The pause/digest paths run through the real
``run_nightly_batch`` with stubbed importers (failures injected per call), so
no network and no browser.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from src.db.workflow_store import WorkflowStore
from src.notifications.telegram_cards import format_autopilot_digest
from src.notifications.telegram_commands import TelegramBot
from src.workflow import autopilot, ui_data

URL_A = "https://jobs.amgen.com/wd/12345/apply"
URL_B = "https://boards.greenhouse.io/stripe/jobs/99"
URL_C = "https://www.linkedin.com/jobs/view/1"
URL_D = "https://www.indeed.com/viewjob?jk=4"


class _DigestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._clean_env)
        for key in (autopilot.ENV_FLAG, autopilot.ENV_MAX_NIGHTLY):
            os.environ.pop(key, None)
        self.store = WorkflowStore(Path(self.tmp.name) / "state.sqlite")

    def _clean_env(self) -> None:
        for key in (autopilot.ENV_FLAG, autopilot.ENV_MAX_NIGHTLY):
            os.environ.pop(key, None)

    def _read(self) -> dict:
        if not self.settings_path.exists():
            return {}
        return json.loads(self.settings_path.read_text(encoding="utf-8"))

    def _block(self) -> dict:
        return self._read().get("autopilot") or {}

    def _seed(self, url: str, *, score: float = 90.0) -> None:
        self.store.upsert_discovery_job(
            {
                "canonical_apply_url": url,
                "profile_id": "data-engineer-us",
                "title": "Data Engineer",
                "company": "Amgen",
                "location": "Thousand Oaks, CA",
                "sources": ["linkedin"],
                "listing_urls": [url + "/listing"],
                "score": score,
                "posted_age_hours": 12,
                "verdict": "new",
            }
        )

    def _failing_importer(self, message: str = "site blocked the extraction"):
        def importer(store, job, body):
            return 502, {"ok": False, "error": message, "canonical_apply_url": job.get("canonical_apply_url")}

        return importer

    def _run(self, **kwargs):
        return autopilot.run_nightly_batch(self.store, settings=autopilot.load_autopilot_settings(), **kwargs)

    def _outbox(self) -> list[dict]:
        rows = self.store.list_outbox()
        for row in rows:
            row["payload"] = json.loads(row.get("payload_json") or "{}")
        return rows


class PauseGuardTests(_DigestCase):
    def test_live_trip_at_half_or_more_disables_autopilot(self) -> None:
        for url in (URL_A, URL_B, URL_C, URL_D):
            self._seed(url)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False, "max_nightly": 4})
        outcome = self._run(importer=self._failing_importer())
        self.assertIsNotNone(outcome["paused"])
        self.assertEqual(outcome["results"]["failed"], 4)
        self.assertFalse(self._block()["enabled"])  # two-key gate now closed
        pause = self._block()["pause"]
        self.assertEqual((pause["failed"], pause["picked"], pause["mode"]), (4, 4, "live"))
        self.assertIn("4 of 4", pause["reason"])
        # the next scheduler tick dies at the gate before selecting anything
        scheduler = autopilot.AutopilotScheduler(self.store, now_fn=lambda: datetime.now(timezone.utc))
        self.assertEqual(scheduler.tick(), "disabled")

    def test_no_trip_below_threshold(self) -> None:
        for url in (URL_A, URL_B, URL_C, URL_D):
            self._seed(url)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False, "max_nightly": 4})
        outcomes = {"n": 0}

        def flaky(store, job, body):
            outcomes["n"] += 1
            if outcomes["n"] == 1:
                return 502, {"ok": False, "error": "one-off failure"}
            return 200, {"ok": True, "workflow_id": "wf-x", "reused": False}

        class _W:
            def enqueue_go_apply(self, workflow_id):
                return None

        outcome = self._run(importer=flaky, worker=_W())
        self.assertIsNone(outcome["paused"])
        self.assertEqual(outcome["results"]["failed"], 1)  # 1 of 4 < half
        self.assertTrue(self._block().get("enabled", False))

    def test_single_pick_failure_never_trips(self) -> None:
        self._seed(URL_A, score=88)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False})
        outcome = self._run(importer=self._failing_importer())
        self.assertEqual(outcome["results"]["failed"], 1)  # below PAUSE_MIN_FAILED
        self.assertIsNone(outcome["paused"])
        self.assertTrue(self._block().get("enabled", False))

    def test_live_import_preserves_the_saved_search_profile_scope(self) -> None:
        os.environ[autopilot.ENV_FLAG] = "1"
        self._seed(URL_A)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False})
        calls = []

        def importer(store, job, body):
            calls.append((job, body))
            return 502, {"ok": False, "error": "synthetic failure"}

        outcome = self._run(importer=importer)
        self.assertEqual(outcome["results"]["failed"], 1)
        self.assertEqual(len(calls), 1)
        job, body = calls[0]
        self.assertEqual(job["profile_id"], "data-engineer-us")
        self.assertEqual(body["discovery_profile_id"], "data-engineer-us")

    def test_dry_run_never_trips(self) -> None:
        self._seed(URL_A)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True})
        outcome = self._run()
        self.assertEqual(outcome["mode"], "dry-run")
        self.assertIsNone(outcome["paused"])
        self.assertTrue(self._block().get("enabled", False))

    def test_pause_record_surfaces_in_payload(self) -> None:
        self._seed(URL_A)
        self._seed(URL_B)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False})
        self._run(importer=self._failing_importer())
        payload = autopilot.autopilot_settings_payload()
        self.assertEqual(payload["pause"]["failed"], 2)
        self.assertFalse(payload["autopilot"]["enabled"])


class DigestQueueTests(_DigestCase):
    def test_quiet_night_sends_nothing(self) -> None:
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True})
        outcome = self._run()
        self.assertFalse(outcome["digest_queued"])
        self.assertEqual(self._outbox(), [])
        self.assertTrue(outcome["ok"])  # silence is a success, not a failure

    def test_dry_run_with_picks_queues_structured_digest(self) -> None:
        self._seed(URL_A, score=91)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True})
        outcome = self._run()
        self.assertTrue(outcome["digest_queued"])
        rows = self._outbox()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["channel"], "telegram")
        self.assertEqual(row["status"], "pending")
        payload = row["payload"]
        self.assertEqual(payload["kind"], "digest")
        self.assertEqual(payload["mode"], "dry-run")
        self.assertEqual(payload["counts"]["picked"], 1)
        self.assertEqual(payload["picks"][0]["canonical_apply_url"], URL_A)
        self.assertTrue(str(row["dedupe_key"]).startswith("autopilot-digest:"))
        self.assertEqual(payload["pause"], None)

    def test_digest_false_silences_even_with_picks(self) -> None:
        self._seed(URL_A)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True, "digest": False})
        outcome = self._run()
        self.assertTrue(outcome["ok"])
        self.assertFalse(outcome["digest_queued"])
        self.assertEqual(self._outbox(), [])

    def test_failure_only_night_queues_digest_without_pause(self) -> None:
        self._seed(URL_A, score=87)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False})
        outcome = self._run(importer=self._failing_importer("boom"))
        self.assertTrue(outcome["digest_queued"])
        payload = self._outbox()[0]["payload"]
        self.assertEqual(payload["counts"]["failed"], 1)
        self.assertIn("boom", payload["errors"][0]["error"])
        self.assertIsNone(payload["pause"])

    def test_digest_setting_validates_as_boolean(self) -> None:
        with self.assertRaises(ValueError):
            autopilot.save_autopilot_settings({"digest": "loud"})
        autopilot.save_autopilot_settings({"digest": True})
        self.assertIs(self._block()["digest"], True)


class FormatterTests(unittest.TestCase):
    def test_formatter_includes_counts_picks_errors_and_pause(self) -> None:
        text = format_autopilot_digest(
            {
                "kind": "digest",
                "mode": "live",
                "ts": "2026-10-02T06:00:00Z",
                "counts": {"picked": 5, "imported": 2, "reused": 1, "prepared": 3, "failed": 2},
                "picks": [{"title": "Data Engineer", "company": "Acme", "score": 88, "canonical_apply_url": URL_A}],
                "errors": [{"canonical_apply_url": URL_B, "error": "extraction failed"}],
                "pause": {"reason": "2 of 5 picks failed in the live night"},
            }
        )
        self.assertIn("LIVE", text)
        self.assertIn("picked 5 · imported 2 · reused 1 · prepared 3 · failed 2", text)
        self.assertIn("88 · Data Engineer — Acme", text)
        self.assertIn("✗", text)
        self.assertIn("extraction failed", text)
        self.assertIn("PAUSED", text)
        self.assertIn("2 of 5", text)

    def test_formatter_caps_pick_lines_at_eight(self) -> None:
        picks = [{"title": f"Role {i}", "company": "C", "score": 70, "canonical_apply_url": URL_A} for i in range(20)]
        text = format_autopilot_digest({"mode": "dry-run", "ts": "", "counts": {"picked": 20}, "picks": picks, "errors": []})
        pick_lines = [line for line in text.splitlines() if line.startswith("  ") and "Role" in line]
        self.assertEqual(len(pick_lines), 8)
        self.assertNotIn("PAUSED", text)

    def test_formatter_quiet_payload_has_no_pause_section(self) -> None:
        text = format_autopilot_digest({"mode": "dry-run", "ts": "", "counts": {"picked": 1}, "picks": [], "errors": []})
        self.assertIn("DRY-RUN", text)
        self.assertNotIn("PAUSED", text)


class _FakeTransport:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send_message(self, chat_id, text, reply_markup=None):
        message = {"message_id": len(self.sent) + 1, "chat": {"id": chat_id}, "text": text, "reply_markup": reply_markup}
        self.sent.append(message)
        return message


class DeliveryTests(_DigestCase):
    def setUp(self) -> None:
        super().setUp()
        from unittest.mock import patch
        notifications = patch.dict('os.environ', {'GCE_TELEGRAM_NOTIFICATIONS_ENABLED': '1'})
        notifications.start()
        self.addCleanup(notifications.stop)

    def _bot(self, *, chat_id: str = "555") -> TelegramBot:
        return TelegramBot(_FakeTransport(), store=self.store, allowed_chat_id=chat_id, allowed_user_ids=("999",),
                           allowed_workflow_ids=("*",))

    def test_digest_delivers_as_plain_message(self) -> None:
        self.store.enqueue_outbox(
            "telegram",
            {"kind": "digest", "mode": "live", "ts": "2026-10-02T06:00:00Z", "counts": {"picked": 1, "failed": 0}, "picks": [], "errors": [], "pause": None},
            dedupe_key="autopilot-digest:2026-10-02T06:00:00Z:live",
        )
        bot = self._bot()
        results = bot.deliver_outbox()
        self.assertEqual(results[0]["status"], "sent")
        self.assertEqual(len(bot.transport.sent), 1)
        self.assertIn("Autopilot night — LIVE", bot.transport.sent[0]["text"])
        self.assertEqual(self.store.list_outbox(status="sent")[0]["channel"], "telegram")

    def test_no_chat_skips_without_sending(self) -> None:
        self.store.enqueue_outbox(
            "telegram",
            {"kind": "digest", "mode": "dry-run", "ts": "", "counts": {"picked": 1}, "picks": [], "errors": []},
            dedupe_key="k1",
        )
        bot = self._bot(chat_id="")
        results = bot.deliver_outbox()
        self.assertEqual(results, [])
        self.assertEqual(bot.transport.sent, [])
        self.assertEqual(len(self.store.list_outbox(status="pending")), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
