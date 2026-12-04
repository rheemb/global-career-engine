"""Hermetic tests for the deterministic base-resume bullet length tracker.

No network, no LLM, no browser. Temporary files only.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ingestion import base_resume_tracker as tracker
from ingestion.base_resume_tracker import (
    derive_constraints_from_sections,
    get_base_bullet_constraints,
    parse_resume_bullets,
)


TEXT_RESUME = """\
SUMMARY
Senior Data Engineer with 8 years of experience.

WORK EXPERIENCE
Acme Corp 2020 - Present
- Led unification of credit risk data platforms across twelve business units.
- Engineered scalable pipelines on Databricks with Delta Lake for analytics.
Globex 2016 - 2020
- Built Python and SQL data pipelines reducing processing time significantly.

PROJECTS
- Open-source data quality toolkit used by several teams.
"""


class ParseResumeBulletsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_parses_text_bullets_with_counts_and_targets(self) -> None:
        path = self.root / "base.txt"
        path.write_text(TEXT_RESUME, encoding="utf-8")

        bullets = parse_resume_bullets(path)

        self.assertEqual(len(bullets), 4)
        first = bullets[0]
        self.assertEqual(first["bullet_id"], "job_1_bullet_1")
        self.assertEqual(first["text"], "Led unification of credit risk data platforms across twelve business units.")
        self.assertEqual(first["chars"], len(first["text"]))
        self.assertEqual(first["words"], len(first["text"].split()))
        self.assertEqual(first["group"], "Acme Corp 2020 - Present")
        # Target window is +/- 10% of the original footprint.
        self.assertLessEqual(first["target_chars_min"], first["chars"])
        self.assertGreaterEqual(first["target_chars_max"], first["chars"])

    def test_target_window_matches_documented_examples(self) -> None:
        path = self.root / "base.txt"
        bullet = "x" * 85
        path.write_text(
            "WORK EXPERIENCE\nSenior Engineer, Acme 2020 - Present\n- " + bullet + "\n",
            encoding="utf-8",
        )
        result = get_base_bullet_constraints(path)
        entry = result["bullets"][0]
        # 85 chars -> 77..94 per the task's documented example.
        self.assertEqual(entry["chars"], 85)
        self.assertEqual(entry["target_chars_min"], 77)
        self.assertEqual(entry["target_chars_max"], 94)
        # 140 chars -> 126..154.
        self.assertEqual(tracker._round_half_up(140 * 0.9), 126)
        self.assertEqual(tracker._round_half_up(140 * 1.1), 154)

    def test_docx_bullets_are_parsed(self) -> None:
        from docx import Document

        path = self.root / "base.docx"
        doc = Document()
        doc.add_heading("WORK EXPERIENCE", level=1)
        doc.add_paragraph("Senior Data Engineer, Acme Corp 2020 - Present")
        doc.add_paragraph("Led unification of credit risk data platforms across twelve teams")
        doc.add_paragraph("Engineered scalable pipelines on Databricks with Delta Lake")
        doc.save(path)

        bullets = parse_resume_bullets(path)

        self.assertEqual(len(bullets), 2)
        self.assertTrue(bullets[0]["text"].startswith("Led "))
        self.assertEqual(bullets[0]["group"], "Senior Data Engineer, Acme Corp 2020 - Present")

    def test_docx_company_headers_do_not_disable_bullet_capture(self) -> None:
        from docx import Document

        path = self.root / "base_h3.docx"
        doc = Document()
        doc.add_heading("PROFESSIONAL EXPERIENCE", level=2)
        doc.add_heading("Acme Corp, Arizona, USA", level=3)
        doc.add_paragraph("AVP - Senior Software Engineer, Big Data & AI    Aug 2025 - Present")
        doc.add_paragraph("Drove legacy-to-lakehouse migration for commercial credit datasets")
        doc.add_paragraph("Reduced targeted ETL runtime by tuning Spark jobs with broadcast joins")
        doc.save(path)

        bullets = parse_resume_bullets(path)

        self.assertEqual(len(bullets), 2)
        self.assertTrue(bullets[0]["text"].startswith("Drove "))
        self.assertEqual(bullets[0]["group"].startswith("AVP"), True)

    def test_extract_resume_layout_reads_page_and_margins(self) -> None:
        from docx import Document

        path = self.root / "layout.docx"
        doc = Document()
        section = doc.sections[0]
        section.top_margin = section.top_margin  # keep default object
        doc.add_heading("PROFESSIONAL SUMMARY", level=2)
        doc.add_paragraph("Senior engineer with measurable impact across platforms.")
        doc.save(path)

        layout = tracker.extract_resume_layout(path)

        self.assertIn("page", layout)
        self.assertGreater(layout["page"]["width_in"], 0)
        self.assertGreater(layout["page"]["height_in"], 0)
        self.assertIn("margins", layout)
        self.assertIn("fonts", layout)
        self.assertIn("PROFESSIONAL SUMMARY", layout["sections"])

    def test_track_file_records_layout_and_refreshes_on_change(self) -> None:
        from docx import Document

        path = self.root / "tracked.docx"
        track = self.root / "tracked.track.json"
        doc = Document()
        doc.add_heading("WORK EXPERIENCE", level=2)
        doc.add_paragraph("Built Python and SQL pipelines for analytics workloads")
        doc.save(path)

        first = get_base_bullet_constraints(path, track)
        saved = json.loads(track.read_text(encoding="utf-8"))
        self.assertIn("layout", saved)
        self.assertIn("page", saved["layout"])

        cached = get_base_bullet_constraints(path, track)
        self.assertTrue(cached["cached"])

        time.sleep(0.01)
        doc2 = Document()
        doc2.add_heading("WORK EXPERIENCE", level=2)
        doc2.add_paragraph("Built Python and SQL pipelines for analytics workloads")
        doc2.add_paragraph("Migrated reporting systems to a governed cloud warehouse")
        doc2.save(path)

        refreshed = get_base_bullet_constraints(path, track)
        self.assertFalse(refreshed["cached"])
        self.assertEqual(refreshed["bullet_count"], 2)
        self.assertIn("layout", refreshed)

    def test_html_bullets_are_parsed(self) -> None:
        path = self.root / "base.html"
        path.write_text(
            "<html><body><h1>WORK EXPERIENCE</h1><ul>"
            "<li>Built Python and SQL data pipelines</li>"
            "<li>Improved data governance and compliance reporting</li>"
            "</ul></body></html>",
            encoding="utf-8",
        )
        bullets = parse_resume_bullets(path)
        self.assertEqual(len(bullets), 2)

    def test_derive_constraints_from_sections(self) -> None:
        sections = {
            "WORK EXPERIENCE": "- Built Python and SQL data pipelines\n- Improved data governance",
        }
        bullets = derive_constraints_from_sections("", sections)
        self.assertEqual(len(bullets), 2)


class CacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.base = self.root / "base.txt"
        self.track = self.root / "track.json"
        self.base.write_text(TEXT_RESUME, encoding="utf-8")

    def test_first_call_parses_and_persists_track_file(self) -> None:
        result = get_base_bullet_constraints(self.base, self.track)

        self.assertTrue(result["ok"])
        self.assertFalse(result["cached"])
        self.assertEqual(result["bullet_count"], 4)
        self.assertTrue(self.track.exists())
        saved = json.loads(self.track.read_text(encoding="utf-8"))
        self.assertEqual(saved["source_hash"], result["source_hash"])
        self.assertIn("constraints", saved)

    def test_unchanged_resume_reads_from_cache_without_reparsing(self) -> None:
        get_base_bullet_constraints(self.base, self.track)

        calls = {"count": 0}
        original = tracker.parse_resume_bullets

        def counting(path):
            calls["count"] += 1
            return original(path)

        tracker.parse_resume_bullets = counting  # type: ignore[assignment]
        self.addCleanup(setattr, tracker, "parse_resume_bullets", original)
        second = get_base_bullet_constraints(self.base, self.track)

        self.assertTrue(second["cached"])
        self.assertEqual(calls["count"], 0)
        self.assertEqual(second["bullet_count"], 4)

    def test_content_change_recalculates(self) -> None:
        first = get_base_bullet_constraints(self.base, self.track)
        time.sleep(0.01)
        self.base.write_text(TEXT_RESUME + "- A brand new bullet of reasonable length here.\n", encoding="utf-8")

        second = get_base_bullet_constraints(self.base, self.track)

        self.assertFalse(second["cached"])
        self.assertNotEqual(second["source_hash"], first["source_hash"])
        self.assertEqual(second["bullet_count"], 5)

    def test_timestamp_change_recalculates(self) -> None:
        get_base_bullet_constraints(self.base, self.track)
        future = time.time() + 10
        os.utime(self.base, (future, future))

        second = get_base_bullet_constraints(self.base, self.track)

        self.assertFalse(second["cached"])

    def test_missing_resume_is_explicit(self) -> None:
        result = get_base_bullet_constraints(self.root / "missing.docx", self.track)
        self.assertFalse(result["ok"])
        self.assertEqual(result["bullet_count"], 0)
        self.assertIn("not found", result["reason"])


class RealResumeTests(unittest.TestCase):
    def test_real_resume_tracks_bullets(self) -> None:
        from ingestion.resume_source import resume_docx_path

        path = resume_docx_path("us")
        if path is None or not path.exists():
            self.skipTest("no base resume registered (personal data is not shipped)")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            result = get_base_bullet_constraints(path, Path(td) / "track.json")
        self.assertTrue(result["ok"])
        self.assertGreater(result["bullet_count"], 0)
        for bullet in result["bullets"]:
            self.assertGreaterEqual(bullet["chars"], bullet["target_chars_min"])
            self.assertLessEqual(bullet["chars"], bullet["target_chars_max"])


if __name__ == "__main__":
    unittest.main()
