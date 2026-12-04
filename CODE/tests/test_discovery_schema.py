"""Stage-1 tests: migration 012, discovery store helpers, catalogs (plan doc 04).

Hermetic: temporary databases only, no network, no owner files touched.
Covers the stage-1 done-when list: migration applies + idempotent, store
helper round-trips, the 4 KB meta cap (Q1.3), seeding idempotency (Q1.2),
and the Q1.1 evidence (no workflows table; discovery_imports instead).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.db import sqlite_manager as db_util
from src.db.migrate import run_migrations
from src.db.workflow_store import WorkflowStore
from src.etl.discovery.catalogs import country_by_code, jobspy_boards, jobspy_countries


class Migration012Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "state.sqlite"

    def _tables(self) -> set[str]:
        conn = db_util.connect_sqlite(self.db_path)
        try:
            return {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()

    def test_migration_applies_creates_tables_and_is_idempotent(self) -> None:
        result = run_migrations(self.db_path)
        self.assertIn(12, result.applied)
        tables = self._tables()
        for expected in ("discovery_profiles", "discovery_runs", "discovery_jobs", "discovery_imports"):
            self.assertIn(expected, tables)
        conn = db_util.connect_sqlite(self.db_path)
        try:
            indexes = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
        finally:
            conn.close()
        self.assertIn("idx_discovery_jobs_verdict", indexes)
        self.assertIn("idx_discovery_jobs_profile", indexes)

        again = run_migrations(self.db_path)
        self.assertEqual(again.applied, ())
        self.assertEqual(again.schema_version, 31)

    def test_q1_1_evidence_no_workflows_table_imports_table_instead(self) -> None:
        run_migrations(self.db_path)
        tables = self._tables()
        self.assertNotIn("workflows", tables)  # origin marking could never ALTER this
        self.assertIn("discovery_imports", tables)

    def test_seeding_is_idempotent_and_never_overwrites_operator_edits(self) -> None:
        store = WorkflowStore(self.db_path)
        profiles = store.list_discovery_profiles()
        self.assertEqual(len(profiles), 1)
        seeded = profiles[0]
        self.assertEqual(seeded["profile_id"], "data-engineer-us")
        self.assertEqual(seeded["country_name"], "usa")
        self.assertEqual(seeded["enabled"], 1)
        self.assertEqual(json.loads(seeded["sites"]), ["linkedin", "indeed"])

        # operator edits the seeded row
        store.upsert_discovery_profile({**seeded, "name": "My custom name", "role_query": "data platform engineer"})

        # a second store on the same DB re-runs seeding — edit survives, no dup
        WorkflowStore(self.db_path)
        profiles = store.list_discovery_profiles()
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["name"], "My custom name")
        self.assertEqual(profiles[0]["role_query"], "data platform engineer")


class DiscoveryStoreHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "helpers.sqlite")

    def test_profile_round_trip_and_validation(self) -> None:
        saved = self.store.upsert_discovery_profile(
            {
                "profile_id": "de-in",
                "name": "Data Engineer · India",
                "role_query": "data engineer",
                "country_name": "india",
                "country_code": "IN",
                "location_text": "Bengaluru",
                "remote_only": 1,
                "posted_within_hours": 72,
                "sites": ["linkedin", "indeed", "naukri"],
                "xray_sites": ["site:lever.co"],
                "enabled": True,
            }
        )
        self.assertEqual(saved["country_code"], "IN")
        self.assertEqual(json.loads(saved["sites"]), ["linkedin", "indeed", "naukri"])
        self.assertEqual(len(self.store.list_discovery_profiles(enabled_only=True)), 2)  # seed + this

        for bad in ({"name": "x", "role_query": "y"}, {"profile_id": "x", "role_query": "y"}, {"profile_id": "x", "name": "y"}):
            with self.assertRaises(ValueError):
                self.store.upsert_discovery_profile(bad)

    def test_run_record_finish_and_last(self) -> None:
        run = self.store.record_discovery_run("cron", "free", providers=["jobspy", "brave"])
        self.assertEqual(run["finished_at"], "")
        providers = json.loads(run["providers_json"])
        self.assertEqual(providers, ["jobspy", "brave"])
        finished = self.store.finish_discovery_run(
            run["run_id"], found=40, new=24, skipped=6, merged_duplicates=19,
            per_provider={"jobspy": {"found": 38, "new": 24}}, cost_est=0.0,
        )
        assert finished is not None
        self.assertNotEqual(finished["finished_at"], "")
        self.assertEqual(finished["new"], 24)
        self.assertEqual(json.loads(finished["per_provider_json"])["jobspy"]["found"], 38)
        self.assertEqual(self.store.last_discovery_run()["run_id"], run["run_id"])

    def test_job_upsert_merge_and_verdicts(self) -> None:
        url = "https://jobs.amgen.com/wd/…/apply"
        first = self.store.upsert_discovery_job(
            {
                "canonical_apply_url": url,
                "profile_id": "data-engineer-us",
                "title": "Senior Data Engineer",
                "company": "Amgen",
                "location": "Boston, MA",
                "sources": ["linkedin"],
                "listing_urls": ["https://www.linkedin.com/jobs/view/123"],
                "posted_age_hours": 2,
                "score": 71.0,
                "meta": {"redirect": "ok"},
            }
        )
        self.assertEqual(first["verdict"], "new")
        self.assertEqual(first["sources"], ["linkedin"])

        merged = self.store.upsert_discovery_job(
            {
                "canonical_apply_url": url,
                "title": "",  # empty on repeat hit → existing kept
                "company": "Amgen",
                "sources": ["indeed"],
                "listing_urls": ["https://www.linkedin.com/jobs/view/123", "https://indeed.com/viewjob?jk=456"],
                "score": 74.0,
            }
        )
        self.assertEqual(sorted(merged["sources"]), ["indeed", "linkedin"])
        self.assertEqual(len(merged["listing_urls"]), 2)
        self.assertEqual(merged["score"], 74.0)
        self.assertEqual(merged["title"], "Senior Data Engineer")

        # third sighting dedups listing urls
        self.store.upsert_discovery_job({"canonical_apply_url": url, "sources": ["indeed"], "listing_urls": ["https://indeed.com/viewjob?jk=456"]})
        self.assertEqual(len(self.store.get_discovery_job(url)["listing_urls"]), 2)

        counts = self.store.count_discovery_jobs_by_verdict()
        self.assertEqual(counts.get("new"), 1)

        stamped = self.store.mark_discovery_job_imported(url, "wf-123")
        assert stamped is not None
        self.assertEqual(stamped["imported_workflow_id"], "wf-123")
        self.assertEqual(stamped["verdict"], "matched")
        self.assertEqual(self.store.workflow_source("wf-123"), "discovery")
        self.assertEqual(self.store.workflow_source("wf-other"), "operator")
        self.assertEqual(self.store.list_discovery_import_workflow_ids(), ["wf-123"])

    def test_job_tabs_query_and_pagination(self) -> None:
        self.store.upsert_discovery_job({"canonical_apply_url": "https://a/1", "title": "Data Engineer", "company": "Amgen", "sources": ["linkedin"]})
        self.store.upsert_discovery_job({"canonical_apply_url": "https://b/2", "title": "Platform Engineer", "company": "BDG", "sources": ["indeed"]})
        self.store.set_discovery_job_verdict("https://b/2", "skipped", "below threshold")
        self.store.upsert_discovery_job({"canonical_apply_url": "https://c/3", "title": "Analytics Engineer", "company": "Stripe", "sources": ["glassdoor"]})
        self.store.set_discovery_job_verdict("https://c/3", "matched")

        self.assertEqual([j["canonical_apply_url"] for j in self.store.list_discovery_jobs("new")], ["https://a/1"])
        all_rows = self.store.list_discovery_jobs("all")
        self.assertEqual(len(all_rows), 2)  # non-skipped
        self.assertEqual([j["canonical_apply_url"] for j in self.store.list_discovery_jobs("skipped")], ["https://b/2"])
        self.assertEqual(self.store.list_discovery_jobs("all", q="stripe")[0]["company"], "Stripe")
        self.assertEqual(len(self.store.list_discovery_jobs("all", limit=1)), 1)
        self.assertEqual(len(self.store.list_discovery_jobs("all", limit=1, offset=1)), 1)

    def test_meta_json_is_capped_at_4kb_and_stays_valid(self) -> None:
        big = {"payload": "x" * 10_000, "note": "raw provider body"}
        saved = self.store.upsert_discovery_job({"canonical_apply_url": "https://big/1", "meta": big, "sources": ["linkedin"]})
        row_meta = saved["meta_json"]
        self.assertIsInstance(row_meta, str)
        self.assertLessEqual(len(row_meta.encode("utf-8")), 4096)
        parsed = json.loads(row_meta)
        self.assertTrue(parsed.get("trimmed"))
        self.assertGreater(parsed["original_bytes"], 4096)
        self.assertIn("payload", parsed["top_level_keys"])
        # small meta survives verbatim
        small = self.store.upsert_discovery_job({"canonical_apply_url": "https://small/1", "meta": {"ok": True}, "sources": ["indeed"]})
        self.assertEqual(json.loads(small["meta_json"]), {"ok": True})

    def test_upsert_requires_canonical_url(self) -> None:
        with self.assertRaises(ValueError):
            self.store.upsert_discovery_job({"title": "no url"})


class CatalogTests(unittest.TestCase):
    def test_boards_match_vendored_snapshot(self) -> None:
        self.assertEqual(
            jobspy_boards(),
            ("linkedin", "indeed", "glassdoor", "google", "ziprecruiter", "bayt", "naukri", "bdjobs"),
        )

    def test_countries_derived_from_vendor_enum(self) -> None:
        countries = jobspy_countries()
        self.assertGreaterEqual(len(countries), 60)
        by_code = {entry["code"]: entry for entry in countries}
        us = by_code["US"]
        self.assertEqual(us["name"], "usa")
        self.assertEqual(us["display"], "United States")
        self.assertEqual(us["indeed"], "www")
        self.assertTrue(us["glassdoor"])
        gb = by_code["GB"]
        self.assertEqual(gb["name"], "uk")
        self.assertEqual(gb["display"], "United Kingdom")
        self.assertEqual(gb["indeed"], "uk")
        self.assertEqual(by_code["IN"]["indeed"], "in")
        ww = by_code["WW"]
        self.assertEqual(ww["display"], "Worldwide")
        self.assertTrue(any(entry["glassdoor"] == "" for entry in countries))  # markets without a tld
        self.assertNotIn("US_CA", {entry["code"] for entry in countries})  # internal member skipped
        self.assertIsNone(country_by_code("XX"))
        self.assertEqual(country_by_code("us")["code"], "US")  # case-insensitive lookup

    def test_lookup_helper_roundtrip(self) -> None:
        expected = [entry for entry in jobspy_countries() if entry["code"] == "US"][0]
        self.assertEqual(country_by_code("US"), expected)
        self.assertEqual(country_by_code("IN")["display"], "India")


if __name__ == "__main__":
    unittest.main()
