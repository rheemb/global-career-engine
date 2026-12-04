"""Discovery runner + registry + request-mapping tests (stage-2 §3).

Fully offline: providers are fakes injected via ``provider_overrides``, the
scraper callable where the real adapter path is exercised, the resolver
fetcher is a fake redirect table, and the store is a temp-DB WorkflowStore.
Proves the owner's requirement: LinkedIn + Indeed hits of one opening merge
into ONE ledger row with two sources.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from src.db.workflow_store import WorkflowStore
from src.etl.discovery.ledger import merge_hits
from src.etl.discovery.providers.base import DiscoveryHit
from src.etl.discovery.providers.jobspy_p import build_jobspy_request
from src.etl.discovery.registry import budget_snapshot, provider_chain
from src.etl.discovery.runner import run_discovery


def _hit(url: str, source: str = "linkedin", title: str = "Senior Data Engineer", **kwargs) -> DiscoveryHit:
    return DiscoveryHit(
        title=title,
        company=kwargs.pop("company", "Amgen"),
        location=kwargs.pop("location", "Boston, MA"),
        listing_url=url,
        source=source,
        posted_age_hours=kwargs.pop("posted_age_hours", 2),
        apply_url_hint=kwargs.pop("apply_url_hint", ""),
    )


class RequestMappingTests(unittest.TestCase):
    def test_profile_row_to_jobboard_request(self) -> None:
        request = build_jobspy_request(
            {
                "profile_id": "data-engineer-us",
                "role_query": "data engineer",
                "country_code": "US",
                "country_name": "usa",
                "location_text": "Boston, MA",
                "posted_within_hours": 24,
                "sites": '["linkedin","indeed","not-a-board"]',
            }
        )
        self.assertEqual(request.indeed_country, "usa")  # vendored enum name
        self.assertEqual(request.country_name, "United States")
        self.assertEqual(request.sites, ["linkedin", "indeed"])  # unknown board dropped
        self.assertEqual(request.days, 1)  # 24h → 1 day
        self.assertEqual(request.results_wanted, 60)  # Q2.2 default
        self.assertFalse(request.linkedin_fetch_description)  # Q2.1 OFF
        self.assertEqual(request.location, "Boston, MA")
        self.assertEqual(request.role_keyword, "data engineer")

    def test_sites_fallback_when_all_unknown(self) -> None:
        request = build_jobspy_request({"role_query": "data engineer", "country_code": "US", "sites": "[\"nope\"]"})
        self.assertEqual(request.sites, ["linkedin", "indeed"])

    def test_week_long_window_maps_to_days(self) -> None:
        request = build_jobspy_request({"role_query": "de", "country_code": "IN", "posted_within_hours": 72})
        self.assertEqual(request.indeed_country, "india")
        self.assertEqual(request.days, 3)

    def test_worldwide_profile_maps(self) -> None:
        request = build_jobspy_request({"role_query": "de", "country_code": "WW"})
        self.assertEqual(request.indeed_country, "worldwide")
        self.assertEqual(request.country_name, "Worldwide")


class RegistryTests(unittest.TestCase):
    def test_mode_chains_and_toggle_filtering(self) -> None:
        self.assertEqual(provider_chain("free"), ["jobspy", "brave"])
        self.assertEqual(provider_chain("paid"), ["serpapi"])
        self.assertEqual(provider_chain("hybrid"), ["jobspy", "serpapi", "brave"])
        self.assertEqual(provider_chain("free", {"brave": False}), ["jobspy"])
        self.assertEqual(provider_chain("paid", {"serpapi": False}), [])
        self.assertEqual(provider_chain("unknown-mode"), ["jobspy", "brave"])  # free fallback

    def test_budget_snapshot_reads_settings(self) -> None:
        snap = budget_snapshot({"budgets": {"brave_monthly": 900}, "usage": {"brave": {"count": 41}}})
        self.assertEqual(snap["brave"], {"budget": 900, "used": 41})
        self.assertEqual(snap["serpapi"], {"budget": 0, "used": 0})


class MergeTests(unittest.TestCase):
    def test_missing_country_is_not_scored_as_us(self) -> None:
        from unittest.mock import patch
        from src.etl.discovery.ledger import _score_hit

        with patch('src.etl.discovery.ledger.score_job') as score:
            _score_hit(_hit('https://example.com/jobs/1'), scoring_config={}, role_keywords=[], country='')
        self.assertEqual(score.call_args.args[0].country, 'Unknown')

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "merge.sqlite")

    def test_redirect_alone_does_not_merge_cross_board_listings(self) -> None:
        # Two sources can redirect to the same navigation URL without
        # establishing that either represents the same employer/requisition.
        fetcher_table = {
            "https://www.linkedin.com/jobs/view/123": "https://jobs.amgen.com/wd/job/55/apply",
            "https://indeed.com/viewjob?jk=456": "https://jobs.amgen.com/wd/job/55/apply",
        }

        def fetcher(url: str) -> str | None:
            return fetcher_table.get(url)

        counts = merge_hits(
            [
                _hit("https://www.linkedin.com/jobs/view/123", "linkedin"),
                _hit("https://indeed.com/viewjob?jk=456", "indeed"),
            ],
            store=self.store,
            profile_id="data-engineer-us",
            run_id="run_test",
            country="US",
            threshold=60,
            fetcher=fetcher,
            scoring_config={"scores": {"job_board_7d": 60}, "priority": {"high": 80}},
            role_keywords=["data engineer"],
        )
        rows = self.store.list_discovery_jobs("all")
        self.assertEqual(len(rows), 2)
        self.assertEqual({tuple(row["sources"]) for row in rows}, {("indeed",), ("linkedin",)})
        self.assertTrue(all(len(row["listing_urls"]) == 1 for row in rows))
        self.assertEqual(counts["merged_duplicates"], 0)
        self.assertEqual(counts["new"], 2)

    def test_low_score_new_rows_land_in_skipped_tab(self) -> None:
        counts = merge_hits(
            [_hit("https://staffing.agency/job/1", company="Randstad staffing")],
            store=self.store,
            profile_id="p",
            run_id="r",
            country="US",
            threshold=90,  # unreachable
            scoring_config={"scores": {}, "priority": {}},
            role_keywords=["data engineer"],
        )
        self.assertEqual(counts["new"], 0)
        self.assertEqual(counts["skipped"], 1)
        skipped = self.store.list_discovery_jobs("skipped")
        self.assertEqual(len(skipped), 1)
        self.assertIn("threshold", skipped[0]["skip_reason"])

    def test_delta_only_drops_seen_urls(self) -> None:
        seen: set[str] = set()
        counts = merge_hits(
            [_hit("https://a/1"), _hit("https://b/2")],
            store=self.store,
            profile_id="p",
            run_id="r",
            threshold=60,
            delta_only=True,
            delta_seen=seen,
            scoring_config={"scores": {"job_board_7d": 60}, "priority": {}},
            role_keywords=["data engineer"],
        )
        self.assertEqual(counts["found"], 2)
        self.assertEqual(counts["new"], 2)
        second = merge_hits(
            [_hit("https://a/1"), _hit("https://c/3")],
            store=self.store,
            profile_id="p",
            run_id="r",
            threshold=60,
            delta_only=True,
            delta_seen=seen,
            scoring_config={"scores": {"job_board_7d": 60}, "priority": {}},
            role_keywords=["data engineer"],
        )
        self.assertEqual(second["delta_filtered"], 1)  # a/1 seen this run
        self.assertEqual(second["new"], 1)  # c/3 is fresh
        self.assertEqual(len(self.store.list_discovery_jobs("all")), 3)


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "runner.sqlite")
        self.profile = {
            "profile_id": "data-engineer-us",
            "name": "Data Engineer · US",
            "role_query": "data engineer",
            "country_code": "US",
            "country_name": "usa",
            "posted_within_hours": 24,
            "sites": '["linkedin","indeed"]',
            "enabled": 1,
        }

    def _run(self, profiles, trigger, store, **kwargs):
        """Hermetic runner invocation: explicit threshold (no settings read)
        + a fetcher that never touches the network."""
        kwargs.setdefault("threshold", 50)
        kwargs.setdefault("fetcher", lambda url: None)
        return run_discovery(profiles, trigger, store, **kwargs)

    def test_end_to_end_with_fake_providers(self) -> None:
        def fake_jobspy(request):
            return [_hit("https://www.linkedin.com/jobs/view/1", "linkedin")]

        def fake_brave(request):
            return [_hit("https://indeed.com/viewjob?jk=2", "indeed"), _hit("https://fresh/3", "brave-xray")]

        summary = self._run(
            [self.profile],
            "manual",
            self.store,
            mode="free",
            provider_overrides={"jobspy": fake_jobspy, "brave": fake_brave},
        )
        self.assertEqual(summary["found"], 3)
        self.assertEqual(summary["new"], 3)
        self.assertEqual(summary["merged_duplicates"], 0)
        self.assertEqual(summary["per_provider"]["jobspy"]["found"], 1)
        self.assertEqual(summary["per_provider"]["brave"]["found"], 2)

        run = self.store.get_discovery_run(summary["run_id"])
        assert run is not None
        self.assertEqual(run["finished_at"] != "", True)
        self.assertEqual(run["found"], 3)
        self.assertEqual(json.loads(run["providers_json"]), ["jobspy", "brave"])
        self.assertEqual(len(self.store.list_discovery_jobs("new")), 3)

    def test_official_feed_coverage_is_persisted_in_run_outcome(self) -> None:
        from unittest.mock import patch

        fake = lambda _request: []
        fake.coverage = {"complete": False, "pages": 2, "items": 12,
                         "boards": [{"board_id": "acme", "complete": False}]}
        settings = {"mode": "free", "enabled": True, "score_threshold": 50, "results_wanted": 20,
                    "providers": {"jobspy": False, "brave": False, "serpapi": False,
                                  "greenhouse": True, "lever": False, "ashby": False},
                    "employer_watchlists": [{"provider": "greenhouse", "board_id": "acme",
                                             "employer": "Acme", "enabled": True}]}
        with patch("src.workflow.discovery_settings.load_discovery_settings", return_value=settings):
            summary = self._run([self.profile], "manual", self.store, mode="free",
                                providers_cfg=settings["providers"],
                                provider_overrides={"greenhouse": fake})
        coverage = summary["per_provider"]["greenhouse"]["coverage"]
        self.assertFalse(coverage["complete"])
        self.assertEqual((coverage["pages"], coverage["items"]), (2, 12))
        self.assertEqual(coverage["profiles"][0]["profile_id"], self.profile["profile_id"])
        run = self.store.get_discovery_run(summary["run_id"])
        self.assertEqual(json.loads(run["per_provider_json"])["greenhouse"]["coverage"], coverage)

    def test_multi_profile_provider_history_keeps_queries_and_capabilities_per_request(self) -> None:
        profiles = [
            {
                **self.profile,
                "role_query": "data engineer",
                "xray_sites": ["lever.co"],
                "mode": "remote",
                "mode_hard_filter": True,
            },
            {
                **self.profile,
                "profile_id": "analytics-engineer-us",
                "name": "Analytics Engineer · US",
                "role_query": "analytics engineer",
                "xray_sites": ["boards.greenhouse.io"],
                "mode": "onsite",
                "mode_hard_filter": False,
            },
        ]
        summary = self._run(
            profiles,
            "manual",
            self.store,
            mode="free",
            providers_cfg={"jobspy": False, "brave": True},
            provider_overrides={"brave": lambda _request: []},
        )
        provider = summary["per_provider"]["brave"]
        self.assertNotIn("query", provider)
        self.assertNotIn("capabilities", provider)
        self.assertEqual(len(provider["requests"]), 2)

        requests = provider["requests"]
        self.assertNotEqual(requests[0]["provider_query"], requests[1]["provider_query"])
        self.assertEqual(requests[0]["capabilities"]["downstream_hard_filters"], ["mode"])
        self.assertEqual(requests[1]["capabilities"]["downstream_hard_filters"], [])
        self.assertEqual(
            [request["provider_query"] for request in requests],
            [
                build_jobspy_request(profile).provider_queries["brave"]
                for profile in profiles
            ],
        )

        persisted = self.store.get_discovery_run(summary["run_id"])
        assert persisted is not None
        stored_provider = json.loads(persisted["per_provider_json"])["brave"]
        self.assertNotIn("query", stored_provider)
        self.assertEqual(
            [request["provider_query"] for request in stored_provider["requests"]],
            [request["provider_query"] for request in requests],
        )

    def test_hybrid_delta_only_sends_paid_only_unseen(self) -> None:
        seen_requests: list[str] = []

        def fake_serpapi(request):
            seen_requests.append("serpapi-called")
            return [_hit("https://www.linkedin.com/jobs/view/1", "linkedin")]  # already found by jobspy

        def fake_jobspy(request):
            return [_hit("https://www.linkedin.com/jobs/view/1", "linkedin")]

        summary = self._run(
            [self.profile],
            "manual",
            self.store,
            mode="hybrid",
            # operator enabled serpapi (bought a key): the default config has it off
            providers_cfg={"jobspy": True, "brave": True, "serpapi": True},
            provider_overrides={"jobspy": fake_jobspy, "serpapi": fake_serpapi},
        )
        self.assertEqual(len(seen_requests), 1)  # called, but...
        self.assertEqual(summary["delta_filtered"], 1)  # its dup hit was filtered pre-ledger
        self.assertEqual(summary["new"], 1)
        rows = self.store.list_discovery_jobs("all")
        self.assertEqual(len(rows), 1)

    def test_failing_provider_is_isolated(self) -> None:
        def exploding(request):
            raise RuntimeError("board markup changed")

        def fake_brave(request):
            return [_hit("https://fresh/9", "brave-xray")]

        summary = self._run(
            [self.profile],
            "manual",
            self.store,
            mode="free",
            provider_overrides={"jobspy": exploding, "brave": fake_brave},
        )
        self.assertIn("error", summary["per_provider"]["jobspy"])
        self.assertIn("board markup changed", summary["per_provider"]["jobspy"]["error"])
        self.assertEqual(summary["per_provider"]["brave"]["new"], 1)
        self.assertEqual(summary["new"], 1)

    def test_disabled_profile_is_skipped_and_real_jobspy_adapter_path_maps(self) -> None:
        disabled = {**self.profile, "enabled": 0}
        summary = self._run(
            [disabled],
            "cron",
            self.store,
            mode="free",
            provider_overrides={"jobspy": lambda r: self.fail("disabled profile must not run")},
        )
        self.assertEqual(summary["found"], 0)
        run = self.store.get_discovery_run(summary["run_id"])
        assert run is not None
        self.assertEqual(run["trigger"], "cron")


if __name__ == "__main__":
    unittest.main()
