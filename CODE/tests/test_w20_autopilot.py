"""W20 — v0.6 rung 1: autopilot engine, settings, preview & CLI (plan doc 12).

Hermetic: temporary database, patched ``ui_data._settings_path`` (house
pattern), env vars cleaned between tests. The selection engine is pure; the
preview is asserted read-only against a real ``WorkflowStore``.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from src.db.workflow_store import WorkflowStore
from src.workflow import autopilot, ui_data


def _row(url: str, *, score: float | None = 70.0, title: str = "Data Engineer", company: str = "Acme", seen: str = "") -> dict:
    return {
        "canonical_apply_url": url,
        "title": title,
        "company": company,
        "location": "Austin, TX",
        "sources": ["jobspy"],
        "listing_urls": [],
        "score": score,
        "posted_age_hours": 24,
        "meta": {},
    }


class _AutopilotCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in (autopilot.ENV_FLAG, autopilot.ENV_MAX_NIGHTLY):
            os.environ.pop(key, None)
        self.addCleanup(self._clean_env)
        self.store = WorkflowStore(Path(self.tmp.name) / "state.sqlite")

    def _clean_env(self) -> None:
        for key in (autopilot.ENV_FLAG, autopilot.ENV_MAX_NIGHTLY):
            os.environ.pop(key, None)

    def _write(self, block: dict) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps(block), encoding="utf-8")

    def _read(self) -> dict:
        return json.loads(self.settings_path.read_text(encoding="utf-8"))

    def _seed(self, *rows: dict) -> None:
        for row in rows:
            self.store.upsert_discovery_job(row)


class AutopilotSettingsTests(_AutopilotCase):
    def test_defaults_are_off_and_dry(self) -> None:
        settings = autopilot.load_autopilot_settings()
        self.assertEqual(
            settings,
            {
                "enabled": False,
                "dry_run": True,
                "max_nightly": 5,
                "min_score": None,
                "schedule": "02:00 America/New_York",
                "digest": True,
            },
        )
        self.assertFalse(autopilot.autopilot_enabled(settings))

    def test_two_key_gate_requires_env_and_settings(self) -> None:
        os.environ[autopilot.ENV_FLAG] = "1"
        self.assertFalse(autopilot.autopilot_enabled())  # settings still off
        autopilot.save_autopilot_settings({"enabled": True})
        self.assertTrue(autopilot.autopilot_enabled())
        os.environ.pop(autopilot.ENV_FLAG)
        self.assertFalse(autopilot.autopilot_enabled())  # file on, env off

    def test_save_validates_and_preserves_sibling_keys(self) -> None:
        self._write({"ats_mode": True, "discovery": {"mode": "paid"}})
        autopilot.save_autopilot_settings({"enabled": True, "max_nightly": 8})
        on_disk = self._read()
        self.assertTrue(on_disk["ats_mode"])
        self.assertEqual(on_disk["discovery"]["mode"], "paid")
        self.assertEqual(on_disk["autopilot"]["max_nightly"], 8)

    def test_save_rejects_bad_values(self) -> None:
        for bad in (
            {"enabled": "yes"},
            {"dry_run": 1},
            {"max_nightly": 0},
            {"max_nightly": 26},
            {"max_nightly": "lots"},
            {"min_score": 101},
            {"min_score": "high"},
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                autopilot.save_autopilot_settings(bad)
        self.assertFalse(self.settings_path.exists())  # nothing written on failure

    def test_min_score_null_clears_to_inherit(self) -> None:
        autopilot.save_autopilot_settings({"min_score": 80})
        self.assertEqual(autopilot.load_autopilot_settings()["min_score"], 80)
        autopilot.save_autopilot_settings({"min_score": None})
        self.assertIsNone(autopilot.load_autopilot_settings()["min_score"])

    def test_env_max_nightly_override_and_invalid_ignored(self) -> None:
        os.environ[autopilot.ENV_MAX_NIGHTLY] = "7"
        self.assertEqual(autopilot.load_autopilot_settings()["max_nightly"], 7)
        os.environ[autopilot.ENV_MAX_NIGHTLY] = "not-a-number"
        self.assertEqual(autopilot.load_autopilot_settings()["max_nightly"], 5)
        os.environ[autopilot.ENV_MAX_NIGHTLY] = "999"
        self.assertEqual(autopilot.load_autopilot_settings()["max_nightly"], 5)

    def test_payload_shape(self) -> None:
        payload = autopilot.autopilot_settings_payload()
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["autopilot"]["enabled"])
        self.assertFalse(payload["master_switch"])
        self.assertEqual(payload["effective_min_score"], 50)  # discovery default
        self.assertEqual(payload["min_score_source"], "discovery")
        self.assertEqual(payload["last_run"], {})
        self.assertEqual(payload["history"], [])
        self.assertEqual(payload["settings_file"], "data/settings.json")


class SelectionEngineTests(_AutopilotCase):
    def test_threshold_filter_and_missing_scores(self) -> None:
        rows = [
            _row("https://a.example/1", score=90),
            _row("https://a.example/2", score=50),   # below floor
            _row("https://a.example/3", score=None),  # no score
        ]
        result = autopilot.select_autopilot_jobs(rows, max_nightly=5, min_score=60)
        self.assertEqual([r["canonical_apply_url"] for r in result["picked"]], ["https://a.example/1"])
        self.assertEqual(result["considered"], 1)
        self.assertEqual(result["below_threshold"], 1)
        self.assertEqual(result["missing_score"], 1)

    def test_ordering_score_desc_then_recency_then_url(self) -> None:
        rows = [
            _row("https://a.example/b", score=70),
            _row("https://a.example/a", score=70),
            _row("https://a.example/c", score=95),
            _row("https://a.example/d", score=70),  # same score/url tier, seen earlier
        ]
        rows[3]["last_seen_at"] = "2026-10-01T00:00:00Z"
        rows[0]["last_seen_at"] = "2026-10-02T00:00:00Z"
        rows[1]["last_seen_at"] = "2026-10-02T00:00:00Z"
        result = autopilot.select_autopilot_jobs(rows, max_nightly=10, min_score=0)
        urls = [r["canonical_apply_url"] for r in result["picked"]]
        self.assertEqual(urls, ["https://a.example/c", "https://a.example/a", "https://a.example/b", "https://a.example/d"])

    def test_cap_and_exclusions(self) -> None:
        rows = [_row(f"https://a.example/{i}", score=80 + i) for i in range(6)]
        result = autopilot.select_autopilot_jobs(rows, max_nightly=2, min_score=0)
        self.assertEqual(len(result["picked"]), 2)
        self.assertEqual(result["considered"], 6)
        again = autopilot.select_autopilot_jobs(
            rows, max_nightly=5, min_score=0,
            exclude_urls={r["canonical_apply_url"] for r in result["picked"]},
        )
        self.assertEqual(again["excluded_recent"], 2)
        self.assertNotIn(result["picked"][0]["canonical_apply_url"], [r["canonical_apply_url"] for r in again["picked"]])

    def test_cap_hard_limits_at_25_and_bad_input_yields_none(self) -> None:
        rows = [_row(f"https://a.example/{i}", score=50) for i in range(40)]
        result = autopilot.select_autopilot_jobs(rows, max_nightly=999, min_score=0)
        self.assertEqual(len(result["picked"]), autopilot.PICK_LIMIT_MAX)
        self.assertEqual(autopilot.select_autopilot_jobs(rows, max_nightly="x", min_score=0)["picked"], [])


class PreviewRunTests(_AutopilotCase):
    def test_preview_inherits_discovery_threshold_and_is_read_only(self) -> None:
        self._write({"discovery": {"score_threshold": 65}})
        self._seed(
            _row("https://a.example/hi", score=90),
            _row("https://a.example/lo", score=60),
            _row("https://a.example/none", score=None),
        )
        before_verdicts = self.store.count_discovery_jobs_by_verdict()
        report = autopilot.preview_run(self.store)
        self.assertTrue(report["ok"])
        self.assertEqual(report["mode"], "preview")
        self.assertEqual(report["min_score"], 65)
        self.assertEqual(report["min_score_source"], "discovery")
        self.assertEqual([p["canonical_apply_url"] for p in report["picked"]], ["https://a.example/hi"])
        self.assertEqual((report["considered"], report["below_threshold"], report["missing_score"]), (1, 1, 1))
        # read-only: verdicts untouched, nothing imported, no autopilot block written
        self.assertEqual(self.store.count_discovery_jobs_by_verdict(), before_verdicts)
        for row in self.store.list_discovery_jobs(tab="all", imported=None, limit=200):
            self.assertFalse(str(row.get("imported_workflow_id") or "").strip())
        self.assertNotIn("autopilot", self._read())

    def test_preview_explicit_floor_overrides_and_history_excludes(self) -> None:
        os.environ[autopilot.ENV_FLAG] = "1"  # two-key gate: env + file
        autopilot.save_autopilot_settings({"min_score": 85, "enabled": True, "max_nightly": 1})
        self._seed(_row("https://a.example/1", score=90), _row("https://a.example/2", score=88))
        report = autopilot.preview_run(self.store)
        self.assertEqual((report["min_score"], report["min_score_source"]), (85, "autopilot"))
        self.assertTrue(report["enabled"])
        autopilot.record_autopilot_run(report)  # simulate last night
        again = autopilot.preview_run(self.store)
        self.assertEqual([p["canonical_apply_url"] for p in again["picked"]], ["https://a.example/2"])
        self.assertEqual(again["excluded_recent"], 1)

    def test_preview_tolerates_broken_store(self) -> None:
        class _Broken:
            def list_discovery_jobs(self, *a: object, **k: object) -> None:
                raise RuntimeError("db gone")

        report = autopilot.preview_run(_Broken())
        self.assertEqual(report["picked"], [])
        self.assertEqual(report["considered"], 0)


class HistoryRecordTests(_AutopilotCase):
    def test_record_normalizes_dict_picks_and_stamps_last_run(self) -> None:
        report = {
            "generated_at": "2026-10-02T03:00:00Z",
            "picked": [{"canonical_apply_url": "https://a.example/1"}, {"canonical_apply_url": "https://a.example/2"}],
        }
        entry = autopilot.record_autopilot_run(report)
        self.assertEqual(entry["picked"], ["https://a.example/1", "https://a.example/2"])
        self.assertEqual(entry["count"], 2)
        self.assertEqual(entry["mode"], "record")
        on_disk = self._read()["autopilot"]
        self.assertEqual(on_disk["last_run"], {"ts": "2026-10-02T03:00:00Z", "mode": "record", "count": 2})
        # sibling keys survive the machine write
        self._write({"autopilot": on_disk, "ats_mode": True})
        autopilot.record_autopilot_run({"picked": [], "generated_at": "2026-10-02T04:00:00Z"})
        self.assertTrue(self._read()["ats_mode"])

    def test_record_accepts_plain_urls_and_is_bounded(self) -> None:
        with mock.patch.object(autopilot, "HISTORY_MAX", 3):
            for i in range(5):
                autopilot.record_autopilot_run({"picked": [f"https://a.example/{i}"], "generated_at": f"2026-10-0{i + 1}T00:00:00Z"})
        history = self._read()["autopilot"]["history"]
        self.assertEqual(len(history), 3)
        self.assertEqual(history[0]["picked"], ["https://a.example/4"])
        self.assertEqual(history[0]["mode"], "record")


class AutopilotCliTests(_AutopilotCase):
    def test_cli_dry_run_prints_report_without_recording(self) -> None:
        self._seed(_row("https://a.example/1", score=90, title="Sr Data Engineer", company="Globex"))
        with mock.patch("src.paths.state_db_path", return_value=self.store.db_path), \
                mock.patch("src.db.workflow_store.WorkflowStore", return_value=self.store), \
                redirect_stdout(io.StringIO()) as out:
            code = autopilot.main(["--limit", "3"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Autopilot preview", text)
        self.assertIn("Sr Data Engineer — Globex", text)
        self.assertIn("https://a.example/1", text)
        self.assertFalse(self.settings_path.exists())  # dry-run: nothing recorded

    def test_cli_record_writes_history_and_json_output(self) -> None:
        self._seed(_row("https://a.example/1", score=90))
        with mock.patch("src.paths.state_db_path", return_value=self.store.db_path), \
                mock.patch("src.db.workflow_store.WorkflowStore", return_value=self.store), \
                redirect_stdout(io.StringIO()) as out:
            code = autopilot.main(["--record", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(len(payload["picked"]), 1)
        history = self._read()["autopilot"]["history"]
        self.assertEqual(history[0]["picked"], ["https://a.example/1"])
        self.assertEqual(history[0]["mode"], "record")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
