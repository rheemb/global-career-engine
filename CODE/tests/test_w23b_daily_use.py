"""W23b — daily-use tracker for the v0.7 four-week gate (plan 11 §5, plan 13 §6.1).

Hermetic: temporary database + patched ``ui_data._settings_path`` (the same
isolation the W22 suite uses), no network, no browser. UI-route and Telegram
hook tests prove the two operator-presence seams record (or refuse to record)
a day without ever breaking the request path.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from src.db.workflow_store import WorkflowStore
from src.notifications.telegram_commands import TelegramBot
from src.workflow import daily_use, ui_data
from src.workflow import ui_server


class _W23bCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _seed(self, days: list[str], first: str | None = None) -> None:
        ui_data.save_ui_settings({"daily_use": {"days": days, "first": first}})

    def _days(self) -> list[str]:
        block = ui_data.load_ui_settings().get("daily_use")
        return list(block.get("days", [])) if isinstance(block, dict) else []

    @staticmethod
    def _today() -> str:
        return date.today().isoformat()


class RecordUseTests(_W23bCase):
    def test_record_use_is_idempotent_per_day(self) -> None:
        self.assertTrue(daily_use.record_use())
        self.assertEqual(self._days(), [self._today()])
        self.assertFalse(daily_use.record_use())
        self.assertEqual(self._days(), [self._today()])

    def test_record_use_rejects_future_and_junk(self) -> None:
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        for bad in (tomorrow, "02-10-2026", "2026-13-40", "not-a-day"):
            with self.assertRaises(ValueError):
                daily_use.record_use(today=bad)
        self.assertEqual(self._days(), [])

    def test_day_list_is_bounded_and_first_anchor_survives(self) -> None:
        start = date.today() - timedelta(days=420)  # 420 days ending yesterday
        days = [(start + timedelta(days=i)).isoformat() for i in range(420)]
        self._seed(days, first="2020-01-01")
        self.assertTrue(daily_use.record_use())
        stored = self._days()
        self.assertEqual(len(stored), daily_use.MAX_DAYS)
        self.assertEqual(stored, sorted(set(stored)))
        self.assertIn(self._today(), stored)
        # the anchor is older than any bounded day and must not be lost
        self.assertEqual(ui_data.load_ui_settings()["daily_use"]["first"], "2020-01-01")

    def test_block_sanitizes_junk_and_sorts(self) -> None:
        self._seed(["2026-10-02", "bogus", "2026-10-02", "2026-13-99", "2026-10-01"], first="nope")
        summary = daily_use.usage_summary()
        self.assertEqual(summary["days"], ["2026-10-01", "2026-10-02"])
        # junk anchor is re-derived from the earliest valid day
        self.assertEqual(summary["first"], "2026-10-01")


class SummaryTests(_W23bCase):
    def test_empty_state(self) -> None:
        s = daily_use.usage_summary()
        self.assertEqual(s["days_used"], 0)
        self.assertEqual(s["days_needed"], 28)
        self.assertEqual(s["target_days"], 28)
        self.assertFalse(s["gate_met"])
        self.assertIsNone(s["first"])
        self.assertIsNone(s["last"])
        self.assertEqual(s["window_days"], 0)
        self.assertEqual((s["current_streak"], s["longest_streak"]), (0, 0))
        self.assertIsNone(s["earliest_met_if_daily"])

    def test_gate_math_counts_distinct_days(self) -> None:
        today = date.today()
        prior = [(today - timedelta(days=i)).isoformat() for i in range(1, 28)]  # 27 days ending yesterday
        self._seed(sorted(prior))
        s = daily_use.usage_summary()
        self.assertEqual(s["days_used"], 27)
        self.assertFalse(s["gate_met"])
        self.assertEqual(s["days_needed"], 1)
        # first + 27 days = today when used daily from first
        self.assertEqual(s["earliest_met_if_daily"], self._today())

        self.assertTrue(daily_use.record_use())
        s = daily_use.usage_summary()
        self.assertTrue(s["gate_met"])
        self.assertEqual(s["days_needed"], 0)
        self.assertIsNone(s["earliest_met_if_daily"])

    def test_streaks_current_and_longest(self) -> None:
        today = date.today()
        run = [(today - timedelta(days=i)).isoformat() for i in range(6, 10)]  # 4-day run, then a gap
        tail = [(today - timedelta(days=i)).isoformat() for i in range(0, 2)]  # yesterday + today
        self._seed(sorted(set(run + tail)))
        s = daily_use.usage_summary()
        self.assertEqual(s["current_streak"], 2)
        self.assertEqual(s["longest_streak"], 4)

    def test_current_streak_is_zero_when_today_not_recorded(self) -> None:
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self._seed([yesterday])
        s = daily_use.usage_summary()
        self.assertEqual(s["current_streak"], 0)
        self.assertEqual(s["longest_streak"], 1)
        self.assertEqual(s["days_used"], 1)

    def test_summary_is_read_only(self) -> None:
        daily_use.usage_summary()
        daily_use.usage_summary()
        self.assertFalse(self.settings_path.exists())


class SafeHookTests(_W23bCase):
    def test_record_use_safe_never_raises(self) -> None:
        with mock.patch.object(daily_use, "record_use", side_effect=OSError("disk full")):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertFalse(daily_use.record_use_safe())
        self.assertIn("[daily_use] record failed", out.getvalue())

    def test_record_use_safe_records_normally(self) -> None:
        self.assertTrue(daily_use.record_use_safe())
        self.assertEqual(self._days(), [self._today()])


class CliTests(_W23bCase):
    def test_human_summary_output(self) -> None:
        self._seed([(date.today() - timedelta(days=1)).isoformat()])
        out = io.StringIO()
        with redirect_stdout(out):
            rc = daily_use.main([])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("1 / 28 days recorded", text)
        self.assertIn("NOT MET", text)
        self.assertIn("27 more day(s)", text)

    def test_human_summary_empty_state(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(daily_use.main([]), 0)
        self.assertIn("0 / 28 days recorded", out.getvalue())
        self.assertIn("no days recorded yet", out.getvalue())

    def test_json_summary_output(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = daily_use.main(["--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["target_days"], 28)
        self.assertIn("gate_met", payload)

    def test_mark_attests_a_past_day_and_is_idempotent(self) -> None:
        attested = (date.today() - timedelta(days=3)).isoformat()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(daily_use.main(["--mark", attested]), 0)
        self.assertIn(f"recorded {attested}", out.getvalue())
        s = daily_use.usage_summary()
        self.assertEqual(s["first"], attested)
        self.assertEqual(s["days_used"], 1)

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(daily_use.main(["--mark", attested]), 0)
        self.assertIn("already recorded", out.getvalue())
        self.assertEqual(daily_use.usage_summary()["days_used"], 1)

    def test_mark_rejects_future_and_junk_with_error_code(self) -> None:
        future = (date.today() + timedelta(days=1)).isoformat()
        for bad in (future, "someday"):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(daily_use.main(["--mark", bad]), 2)
            self.assertIn("error:", out.getvalue())
        self.assertEqual(self._days(), [])

    def test_mark_defaults_to_today(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(daily_use.main(["--mark"]), 0)
        self.assertIn(f"recorded {self._today()}", out.getvalue())


class UiRouteTests(_W23bCase):
    def test_index_load_records_a_day_and_payload_serves(self) -> None:
        status, _, body = ui_server.route_get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"<!doctype html", body[:200].lower())
        self.assertEqual(self._days(), [self._today()])

        status, _, payload = ui_server.route_get("/api/daily-use")
        self.assertEqual(status, 200)
        data = json.loads(payload)
        self.assertEqual(data["days_used"], 1)
        self.assertEqual(data["target_days"], 28)
        self.assertFalse(data["gate_met"])

    def test_api_polls_do_not_record(self) -> None:
        # /api/* paths are what the open UI polls; only document loads count.
        ui_server.route_get("/api/daily-use")
        self.assertFalse(self.settings_path.exists())


class _FakeTransport:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.callbacks: list[dict] = []

    def send_message(self, chat_id, text, reply_markup=None):
        message = {"message_id": len(self.sent) + 1, "chat": {"id": chat_id}, "text": text, "reply_markup": reply_markup}
        self.sent.append(message)
        return message

    def answer_callback_query(self, callback_query_id, text=""):
        entry = {"callback_query_id": callback_query_id, "text": text}
        self.callbacks.append(entry)
        return entry


class TelegramHookTests(_W23bCase):
    def _bot(self) -> TelegramBot:
        store = WorkflowStore(Path(self.tmp.name) / "state.sqlite")
        return TelegramBot(_FakeTransport(), store=store, allowed_chat_id="555", allowed_user_ids=("999",),
                           allowed_workflow_ids=("*",))

    @staticmethod
    def _message(chat_id: str, text: str = "hello there") -> dict:
        return {"chat": {"id": chat_id}, "from": {"id": "999"}, "text": text}

    def test_unauthorized_message_does_not_count(self) -> None:
        bot = self._bot()
        outcome = bot.handle_message(self._message("777"))
        self.assertEqual(outcome.status, "unauthorized")
        self.assertEqual(self._days(), [])

    def test_authorized_message_counts_even_when_not_a_command(self) -> None:
        bot = self._bot()
        outcome = bot.handle_message(self._message("555"))
        self.assertEqual(outcome.status, "ignored")
        self.assertEqual(self._days(), [self._today()])

    def test_authorized_callback_counts_unauthorized_does_not(self) -> None:
        bot = self._bot()
        outcome = bot.handle_callback_query({"from": {"id": "999"}, "message": {"chat": {"id": "777"}}, "id": "cb1", "data": "junk"})
        self.assertEqual(outcome.status, "unauthorized")
        self.assertEqual(self._days(), [])

        outcome = bot.handle_callback_query({"from": {"id": "999"}, "message": {"chat": {"id": "555"}}, "id": "cb2", "data": "junk"})
        self.assertEqual(outcome.status, "invalid_callback")  # auth passed, record ran, data rejected
        self.assertEqual(self._days(), [self._today()])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
