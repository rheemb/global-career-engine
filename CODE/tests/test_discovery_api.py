"""Stage 4 tests: Discovery view API + routing-drift guards (stage-4 §3).

Covers the routes the Discovery view calls — summary, jobs (feed), run,
profiles (GET/upsert with validation), xray preview — plus the pure
``compose_xray_query`` composer and static guards that index.html/app.js keep
their discovery nav + view wiring (routing drift).

Hermetic: temporary database, patched ``ui_data._settings_path`` (never the
owner's files), the runner seam patched (no network), no writes outside the
temp dir.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import src.workflow.ui_server as ui
from src.etl.discovery.xray import compose_xray_query
from src.workflow import ui_data
from src.workflow.ui_server import build_ui_workflow_context, set_ui_workflow_context

UI_ROOT = Path(__file__).resolve().parents[2] / "UI"

URL_A = "https://jobs.amgen.com/wd/1/apply"
URL_B = "https://boards.greenhouse.io/stripe/jobs/2"
URL_C = "https://www.linkedin.com/jobs/view/3"
URL_D = "https://jobs.figma.com/careers/4"


class DiscoveryApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self._settings_path = Path(self._tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self._settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)

        from src.db.workflow_store import WorkflowStore
        from src.workflow.approval_service import ApprovalService

        self.store = WorkflowStore(Path(self._tmp.name) / "discovery.sqlite")
        self.ctx = build_ui_workflow_context(store=self.store, approval_service=ApprovalService(self.store))
        set_ui_workflow_context(self.ctx)
        self.addCleanup(set_ui_workflow_context, None)

    # -- helpers ------------------------------------------------------------

    def _seed(self, url: str, *, verdict: str = "new", sources: list[str] | None = None,
              company: str = "Amgen", title: str = "Data Engineer", location: str = "Boston, MA") -> None:
        self.store.upsert_discovery_job(
            {
                "canonical_apply_url": url,
                "profile_id": "data-engineer-us",
                "title": title,
                "company": company,
                "location": location,
                "sources": sources or ["linkedin"],
                "listing_urls": [url.replace("/wd/", "/listing/")],
                "score": 55,
                "posted_age_hours": 12,
                "verdict": verdict,
            }
        )

    def _get(self, path: str, query: str = "") -> tuple[int, dict]:
        status, _ct, body = ui.route_get(path, query)
        return status, json.loads(body.decode("utf-8"))

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        status, _ct, payload = ui.route_post(path, body)
        return status, json.loads(payload.decode("utf-8"))

    def _seed_feed(self) -> None:
        self._seed(URL_A, sources=["linkedin", "indeed"])  # merged across boards
        self._seed(URL_B, company="Stripe", title="Analytics Engineer")
        self._seed(URL_C, verdict="skipped", company="BDG")
        self._seed(URL_D, company="Figma", title="Data Engineer, Platform")
        self.store.mark_discovery_job_imported(URL_D, "wf-discovered")  # verdict -> matched

    # -- summary ------------------------------------------------------------

    def test_summary_reports_counts_last_run_and_boards(self) -> None:
        self._seed_feed()
        run = self.store.record_discovery_run("manual", "free", providers=["jobspy", "brave"])
        self.store.finish_discovery_run(
            run["run_id"], found=3, new=2, skipped=1, merged_duplicates=1,
            per_provider={"jobspy": {"found": 3, "new": 2, "elapsed_s": 1.5}},
        )
        status, payload = self._get("/api/discovery/summary")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(
            payload["counts"],
            {"new": 2, "all": 3, "skipped": 1, "merged": 1},
        )
        last_run = payload["last_run"]
        self.assertEqual(last_run["run_id"], run["run_id"])
        self.assertEqual(last_run["providers"], ["jobspy", "brave"])  # decoded, not JSON text
        self.assertEqual(last_run["per_provider"]["jobspy"]["found"], 3)
        # boards = union of sites across enabled profiles (seeded default profile)
        self.assertEqual(payload["boards"], ["linkedin", "indeed"])
        self.assertIsInstance(payload["usage_line"], str)

    def test_summary_on_empty_store_is_honest(self) -> None:
        status, payload = self._get("/api/discovery/summary")
        self.assertEqual(status, 200)
        self.assertEqual(payload["counts"], {"new": 0, "all": 0, "skipped": 0, "merged": 0})
        self.assertIsNone(payload["last_run"])

    def test_summary_exposes_official_feed_coverage_for_active_s7(self) -> None:
        from src.etl.discovery.runner import run_discovery

        profile = {"profile_id": "coverage-profile", "name": "Coverage", "role_query": "engineer",
                   "country_code": "US", "enabled": True}
        settings = {"mode": "free", "enabled": True, "score_threshold": 0, "results_wanted": 10,
                    "providers": {"jobspy": False, "brave": False, "serpapi": False,
                                  "greenhouse": True, "lever": False, "ashby": False},
                    "employer_watchlists": [{"provider": "greenhouse", "board_id": "acme",
                                             "employer": "Acme", "enabled": True}]}
        fake = lambda _request: []
        fake.coverage = {"complete": False, "pages": 2, "items": 7,
                         "boards": [{"board_id": "acme", "complete": False}]}
        with mock.patch("src.workflow.discovery_settings.load_discovery_settings", return_value=settings):
            result = run_discovery([profile], "manual", self.store, mode="free", providers_cfg=settings["providers"],
                                   provider_overrides={"greenhouse": fake}, threshold=0, fetcher=lambda _url: None)
        self.assertEqual(result["per_provider"]["greenhouse"]["coverage"]["items"], 7)
        status, payload = self._get("/api/discovery/summary")
        self.assertEqual(status, 200)
        self.assertFalse(payload["last_scan"]["per_provider"]["greenhouse"]["coverage"]["complete"])
        self.assertEqual(payload["last_scan"]["per_provider"]["greenhouse"]["coverage"]["pages"], 2)
        html = (UI_ROOT / "discovery-s7.js").read_text(encoding="utf-8")
        self.assertIn("Official feed coverage", html)
        self.assertIn("renderEmployerWatchlistsS7", html)

    # -- jobs feed ----------------------------------------------------------

    def test_jobs_tabs_search_and_meta_decode(self) -> None:
        self._seed_feed()
        status, fresh = self._get("/api/discovery/jobs", "tab=new")
        self.assertEqual(status, 200)
        self.assertEqual({row["canonical_apply_url"] for row in fresh["rows"]}, {URL_A, URL_B})
        self.assertEqual(fresh["counts"], {"new": 2, "all": 3, "skipped": 1, "merged": 1})

        status, all_rows = self._get("/api/discovery/jobs", "tab=all")
        self.assertEqual(status, 200)
        self.assertEqual({row["canonical_apply_url"] for row in all_rows["rows"]}, {URL_A, URL_B, URL_D})

        status, skipped = self._get("/api/discovery/jobs", "tab=skipped")
        self.assertEqual(status, 200)
        self.assertEqual([row["canonical_apply_url"] for row in skipped["rows"]], [URL_C])

        status, searched = self._get("/api/discovery/jobs", "tab=all&q=Stripe")
        self.assertEqual(status, 200)
        self.assertEqual([row["canonical_apply_url"] for row in searched["rows"]], [URL_B])

        # meta_json is decoded for the UI, not shipped as a string blob
        for row in fresh["rows"]:
            self.assertNotIn("meta_json", row)
            self.assertIsInstance(row["meta"], dict)
            self.assertIsInstance(row["sources"], list)

    def test_jobs_bad_tab_and_pagination(self) -> None:
        self._seed_feed()
        status, payload = self._get("/api/discovery/jobs", "tab=bogus")
        self.assertEqual(status, 400)
        self.assertIn("tab", payload["error"])

        status, bad_page = self._get("/api/discovery/jobs", "page=abc")
        self.assertEqual(status, 400)

        status, p1 = self._get("/api/discovery/jobs", "tab=new&page=1&page_size=1")
        status, p2 = self._get("/api/discovery/jobs", "tab=new&page=2&page_size=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(p1["rows"]), 1)
        self.assertEqual(len(p2["rows"]), 1)
        self.assertNotEqual(p1["rows"][0]["canonical_apply_url"], p2["rows"][0]["canonical_apply_url"])
        self.assertEqual(
            {p1["rows"][0]["canonical_apply_url"], p2["rows"][0]["canonical_apply_url"]},
            {URL_A, URL_B},
        )

    def test_jobs_imported_filter(self) -> None:
        self._seed_feed()
        status, imported = self._get("/api/discovery/jobs", "tab=all&imported=1")
        self.assertEqual(status, 200)
        self.assertEqual([row["canonical_apply_url"] for row in imported["rows"]], [URL_D])
        self.assertEqual(imported["rows"][0]["imported_workflow_id"], "wf-discovered")

        status, pending = self._get("/api/discovery/jobs", "tab=all&imported=0")
        self.assertEqual(status, 200)
        self.assertEqual({row["canonical_apply_url"] for row in pending["rows"]}, {URL_A, URL_B})

        status, payload = self._get("/api/discovery/jobs", "imported=maybe")
        self.assertEqual(status, 400)
        self.assertIn("imported", payload["error"])

    # -- run ---------------------------------------------------------------

    def test_run_delegates_to_runner_with_enabled_profiles(self) -> None:
        calls: list[tuple[list, str, object]] = []

        def fake_run(profiles, trigger, store, **kwargs):
            calls.append((profiles, trigger, store))
            return {
                "run_id": "run_fake", "mode": "free", "trigger": trigger,
                "found": 2, "new": 2, "skipped": 0, "merged_duplicates": 0,
                "delta_filtered": 0, "per_provider": {"jobspy": {"found": 2, "new": 2}},
                "cost_est": 0.0, "error": "",
            }

        with mock.patch("src.etl.discovery.runner.run_discovery", side_effect=fake_run):
            status, payload = self._post("/api/discovery/run", {})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["run"]["run_id"], "run_fake")
        self.assertIn("counts", payload)

        self.assertEqual(len(calls), 1)
        profiles, trigger, store = calls[0]
        self.assertEqual(trigger, "manual")
        self.assertIs(store, self.store)
        self.assertEqual([p["profile_id"] for p in profiles], ["data-engineer-us"])
        self.assertTrue(all(p.get("enabled") for p in profiles))

    def test_run_rejects_preview_revision_changed_in_another_session(self) -> None:
        from src.etl.discovery.scopes import criteria_revision

        profile_id = "data-engineer-us"
        status, preview = self._get("/api/discovery/xray/preview", f"profile_id={profile_id}")
        self.assertEqual(status, 200)
        expected_revision = preview["saved_criteria_revision"]
        self.assertEqual(expected_revision, criteria_revision(self.store.get_discovery_profile(profile_id)))

        updated = ui._decode_discovery_profile(self.store.get_discovery_profile(profile_id))
        updated["role_query"] = "data platform engineer"
        updated["title"] = "data platform engineer"
        updated["expected_criteria_revision"] = expected_revision
        status, saved = self._post("/api/discovery/profiles", updated)
        self.assertEqual(status, 200)
        current_revision = saved["profile"]["criteria_revision"]
        self.assertNotEqual(current_revision, expected_revision)

        with mock.patch("src.etl.discovery.runner.run_discovery") as runner:
            status, payload = self._post("/api/discovery/run", {"profile_id": profile_id})
        self.assertEqual(status, 409)
        self.assertIn("revision is required", payload["error"])
        runner.assert_not_called()

        with mock.patch("src.etl.discovery.runner.run_discovery") as runner:
            status, payload = self._post("/api/discovery/run", {
                "profile_id": profile_id,
                "expected_criteria_revision": expected_revision,
            })
        self.assertEqual(status, 409)
        self.assertIn("changed since its preview", payload["error"])
        runner.assert_not_called()

        def fake_run(profiles, trigger, store, **kwargs):
            return {
                "run_id": "run_current", "mode": "free", "trigger": trigger,
                "found": 0, "new": 0, "skipped": 0, "merged_duplicates": 0,
                "delta_filtered": 0, "per_provider": {}, "cost_est": 0.0, "error": "",
            }

        with mock.patch("src.etl.discovery.runner.run_discovery", side_effect=fake_run):
            status, payload = self._post("/api/discovery/run", {
                "profile_id": profile_id,
                "expected_criteria_revision": current_revision,
            })
        self.assertEqual(status, 200)
        self.assertEqual(payload["run"]["run_id"], "run_current")

    def test_run_unknown_profile_is_404(self) -> None:
        with mock.patch("src.etl.discovery.runner.run_discovery") as runner:
            status, payload = self._post("/api/discovery/run", {"profile_id": "nope"})
        self.assertEqual(status, 404)
        self.assertIn("nope", payload["error"])
        runner.assert_not_called()

    def test_run_requires_an_enabled_profile(self) -> None:
        row = ui._decode_discovery_profile(self.store.get_discovery_profile("data-engineer-us"))
        row["enabled"] = False
        self.store.upsert_discovery_profile(row)

        with mock.patch("src.etl.discovery.runner.run_discovery") as runner:
            status, payload = self._post("/api/discovery/run", {"profile_id": "data-engineer-us"})
        self.assertEqual(status, 400)
        self.assertIn("disabled", payload["error"])
        runner.assert_not_called()

    # -- profiles -----------------------------------------------------------

    def test_profiles_get_returns_decoded_rows_and_board_catalog(self) -> None:
        status, payload = self._get("/api/discovery/profiles")
        self.assertEqual(status, 200)
        self.assertEqual(payload["boards"], [
            "linkedin", "indeed", "glassdoor", "google", "ziprecruiter", "bayt", "naukri", "bdjobs",
        ])
        profile = next(p for p in payload["profiles"] if p["profile_id"] == "data-engineer-us")
        self.assertEqual(profile["sites"], ["linkedin", "indeed"])
        self.assertIsInstance(profile["enabled"], bool)
        self.assertTrue(profile["enabled"])

    def test_profiles_post_validates_board_and_country(self) -> None:
        status, payload = self._post(
            "/api/discovery/profiles",
            {"profile_id": "data-engineer-us", "role_query": "data engineer", "sites": ["monster"]},
        )
        self.assertEqual(status, 400)
        self.assertIn("unknown board", payload["error"])

        status, payload = self._post(
            "/api/discovery/profiles",
            {"profile_id": "data-engineer-us", "role_query": "data engineer", "sites": "linkedin"},
        )
        self.assertEqual(status, 400)
        self.assertIn("list of board names", payload["error"])

        status, payload = self._post(
            "/api/discovery/profiles",
            {"profile_id": "data-engineer-us", "role_query": "data engineer", "country_code": "ZZ"},
        )
        self.assertEqual(status, 400)
        self.assertIn("unknown country code", payload["error"])

    def test_profiles_post_upserts_partial_and_derives_country_name(self) -> None:
        status, payload = self._post(
            "/api/discovery/profiles",
            {
                "profile_id": "data-engineer-us",
                "role_query": "senior data engineer",
                "country_code": "GB",
                "sites": ["LinkedIn", "Indeed "],
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        saved = payload["profile"]
        self.assertEqual(saved["role_query"], "senior data engineer")
        self.assertEqual(saved["sites"], ["linkedin", "indeed"])  # normalized lowercase, trimmed
        self.assertEqual(saved["country_code"], "GB")
        self.assertEqual(saved["country_name"], "uk")  # vendor-canonical name derived from the catalog
        # untouched fields survive the partial update
        self.assertEqual(saved["posted_within_hours"], 24)

        status, after = self._get("/api/discovery/profiles")
        profile = next(p for p in after["profiles"] if p["profile_id"] == "data-engineer-us")
        self.assertEqual(profile["role_query"], "senior data engineer")

    def test_profiles_post_rejects_disagreeing_country_pair(self) -> None:
        status, payload = self._post(
            "/api/discovery/profiles",
            {"profile_id": "data-engineer-us", "role_query": "x", "country_code": "US", "country_name": "india"},
        )
        self.assertEqual(status, 400)
        self.assertIn("disagrees", payload["error"])

    def test_profiles_post_seeds_default_when_table_empty(self) -> None:
        with self.store.transaction() as conn:
            conn.execute("DELETE FROM discovery_profiles")
        status, payload = self._post(
            "/api/discovery/profiles",
            {"profile_id": "custom-1", "name": "Custom", "role_query": "data engineer"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["seeded"])
        ids = {p["profile_id"] for p in payload["profiles"]}
        self.assertIn("data-engineer-us", ids)  # Q1.2 default re-seeded
        self.assertIn("custom-1", ids)

    def test_profiles_post_requires_id_when_table_has_many(self) -> None:
        self.store.upsert_discovery_profile(
            {"profile_id": "second", "name": "Second", "role_query": "analytics engineer"}
        )
        status, payload = self._post("/api/discovery/profiles", {"role_query": "data engineer"})
        self.assertEqual(status, 400)
        self.assertIn("profile_id", payload["error"])

    def test_profiles_reject_invalid_posting_hours_without_coercion(self) -> None:
        for value in (0, -1, 8.5, True, "8.5"):
            with self.subTest(value=value):
                status, payload = self._post("/api/discovery/profiles", {
                    "profile_id": "invalid-hours",
                    "name": "Invalid hours",
                    "role_query": "data engineer",
                    "posted_within_hours": value,
                })
                self.assertEqual(status, 400)
                self.assertIn("posted_within_hours", payload["error"])

    # -- xray preview -------------------------------------------------------

    def test_xray_preview_composes_query(self) -> None:
        status, payload = self._get(
            "/api/discovery/xray/preview",
            "sites=site%3Alever.co%2Cboards.greenhouse.io&role=data+engineer&location=remote",
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["query"],
            '(site:lever.co OR site:boards.greenhouse.io) ("data engineer") (remote)',
        )
        self.assertEqual(payload["sites"], ["site:lever.co", "boards.greenhouse.io"])

    def test_saved_profile_preview_matches_provider_and_run_snapshot(self) -> None:
        from src.etl.discovery.runner import run_discovery

        status, saved = self._post("/api/discovery/profiles", {
            "profile_id": "gce014-preview",
            "name": "Versioned preview",
            "role_query": "data engineer",
            "country_code": "US",
            "location_text": "Boston, MA",
            "xray_sites": ["lever.co", "boards.greenhouse.io"],
            "title_alternatives": ["analytics engineer"],
            "skills": ["Python", "SQL"],
            "exclusions": ["staffing agency"],
            "mode": "remote",
            "mode_hard_filter": True,
        })
        self.assertEqual(status, 200)
        profile = self.store.get_discovery_profile("gce014-preview")
        status, preview = self._get("/api/discovery/xray/preview", "profile_id=gce014-preview")
        self.assertEqual(status, 200)
        self.assertEqual(saved["profile"]["criteria_revision"], preview["saved_criteria_revision"])
        self.assertTrue(preview["preview_matches_saved_profile"])

        run = run_discovery(
            [profile],
            "manual",
            self.store,
            mode="free",
            providers_cfg={"jobspy": True, "brave": True},
            provider_overrides={"jobspy": lambda _request: [], "brave": lambda _request: []},
            fetcher=lambda _url: None,
        )
        request = run["requests"][0]
        self.assertEqual(preview["criteria_revision"], request["criteria_revision"])
        self.assertEqual(preview["query_version"], request["query_version"])
        self.assertEqual(preview["query"], request["query"])
        self.assertEqual(run["per_provider"]["brave"]["query"], preview["query"])
        self.assertEqual(run["per_provider"]["brave"]["capabilities"]["provider_hard_filter_guarantees"], [])

    def test_compose_xray_query_is_pure_and_normalizes(self) -> None:
        self.assertEqual(
            compose_xray_query(["HTTPS://Www.Lever.co/jobs/1", "lever.co", "site:boards.greenhouse.io"], 'data "engineer"'),
            "(site:lever.co OR site:boards.greenhouse.io) (\"data engineer\")",
        )
        self.assertEqual(compose_xray_query("a.example, b.example", "de"), '(site:a.example OR site:b.example) ("de")')
        self.assertEqual(compose_xray_query([], "", "(remote)"), "(remote)")
        self.assertEqual(compose_xray_query([], "", ""), "")


class DiscoveryRoutingSmokeTests(unittest.TestCase):
    """Static guards: the Discovery nav/view wiring must not drift (stage-4 §3)."""

    def test_index_html_has_discovery_nav_and_view(self) -> None:
        html = (UI_ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-nav="discovery"', html)
        self.assertIn('id="view-discovery"', html)
        self.assertIn('id="discovery-feed"', html)
        self.assertIn('id="discovery-summary"', html)
        self.assertIn('id="disc-search-now"', html)
        self.assertIn('data-disc-view="new"', html)
        self.assertIn('id="drawer-origin"', html)  # drawer DISCOVERY badge mount

    def test_app_js_has_discovery_wiring(self) -> None:
        source = (UI_ROOT / "app.js").read_text(encoding="utf-8")
        self.assertIn("async function loadDiscovery()", source)
        self.assertIn("discovery: loadDiscovery", source)  # setView loader map
        self.assertIn("setDiscoveryPolling(name === 'discovery')", source)
        self.assertIn("const DISCOVERY_COUNTRIES = [", source)
        self.assertIn("loadDiscoveryFeed", source)
        self.assertIn("discoveryRowHtml", source)
        self.assertIn("workflow_source", source)  # drawer badge reads the origin
        self.assertIn("badge disc", source)  # grid DISCOVERY badge (r.source === 'discovery')
        self.assertIn("}, 30000);", source)  # Q4.2: 30s cadence while visible


if __name__ == "__main__":
    unittest.main()
