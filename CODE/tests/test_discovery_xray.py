"""Stage-5 X-ray provider tests: Brave + SerpApi, budget guard, key hygiene.

Fully hermetic per house rules: fixture JSON loaders stand in for the HTTP
fetcher (``tests/fixtures/brave_search.json`` · ``serpapi_jobs.json`` ·
``serpapi_xray.json``), settings point at a temp file, env keys are patched —
no network, no writes to the owner's real files.

Covers stage-5 §3: composer cases, Brave parse + freshness spy (Q5.2),
SerpApi two-engine parse + apply hint, budget guard (skip before fetch +
usage write-back), missing-key behavior for both providers, and the
runner-level ``{"skipped": "<reason>"}`` marker in ``per_provider_json``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.db.workflow_store import WorkflowStore
from src.etl.discovery import registry
from src.etl.discovery.providers.base import freshness_for_days
from src.etl.discovery.providers.brave_p import BraveXrayProvider
from src.etl.discovery.providers.jobspy_p import build_jobspy_request
from src.etl.discovery.providers.serpapi_p import SerpApiProvider
from src.etl.discovery.runner import _accumulate, run_discovery
from src.etl.discovery.xray import compose_xray_query, profile_xray_preview
from src.workflow import discovery_settings as disc
from src.workflow import ui_data

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _request(**overrides):
    profile = {
        "role_query": "data engineer",
        "country_code": "US",
        "country_name": "usa",
        "location_text": "Boston, MA",
        "posted_within_hours": 24,
        "sites": '["linkedin","indeed"]',
        "xray_sites": '["lever.co","boards.greenhouse.io"]',
    }
    profile.update(overrides)
    return build_jobspy_request(profile)


def _settings(used: int = 0, month: str | None = None, budget: int = 900) -> dict:
    return {
        "budgets": {"brave_monthly": budget, "serpapi_monthly": 200},
        "usage": {"brave": {"month": month or disc.current_usage_month(), "count": used}},
    }


class ComposerTests(unittest.TestCase):
    def test_bare_domains_normalized_and_or_joined(self) -> None:
        self.assertEqual(
            compose_xray_query(["lever.co", "Boards.Greenhouse.io"], "data engineer", "Boston, MA"),
            '(site:lever.co OR site:boards.greenhouse.io) ("data engineer") (Boston, MA)',
        )

    def test_scheme_www_path_stripped_and_deduped(self) -> None:
        self.assertEqual(
            compose_xray_query(["https://www.Site.COM/jobs?ref=x", "site:site.com"], "de"),
            'site:site.com ("de")',
        )

    def test_role_quoting_and_empty_location_omitted(self) -> None:
        self.assertEqual(
            compose_xray_query(["lever.co"], 'data "engineer"', "   "),
            'site:lever.co ("data engineer")',
        )


class RequestMappingTests(unittest.TestCase):
    def test_build_jobspy_request_carries_xray_sites(self) -> None:
        self.assertEqual(_request().xray_sites, ["lever.co", "boards.greenhouse.io"])
        self.assertEqual(_request(xray_sites="[]").xray_sites, [])
        self.assertEqual(_request().sites, ["linkedin", "indeed"])  # jobspy boards untouched


class _RecordingFetcher:
    """Fetcher stand-in capturing every call and replaying fixtures."""

    def __init__(self, fixture_by_engine: dict | None = None, default: dict | None = None) -> None:
        self.calls: list[dict] = []
        self._by_engine = fixture_by_engine or {}
        self._default = default

    def __call__(self, url, *, params=None, headers=None):
        params = dict(params or {})
        self.calls.append({"url": url, "params": params, "headers": dict(headers or {})})
        engine = params.get("engine")
        if engine is not None and engine in self._by_engine:
            return self._by_engine[engine]
        if self._default is not None:
            return self._default
        raise AssertionError(f"unexpected fetch: {url}")


class BraveProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fetcher = _RecordingFetcher(default=_fixture("brave_search.json"))
        self.usage: list[str] = []
        self.settings = _settings(used=41)

    def _provider(self, api_key: str | None = "test-brave-key") -> BraveXrayProvider:
        return BraveXrayProvider(
            fetcher=self.fetcher,
            settings_loader=lambda: self.settings,
            usage_recorder=self.usage.append,
            api_key=api_key,
        )

    def test_parses_fixture_into_brave_xray_hits(self) -> None:
        hits = self._provider().search(_request())
        self.assertEqual(len(hits), 3)  # the URL-less result is dropped
        self.assertEqual({hit.source for hit in hits}, {"brave-xray"})
        self.assertEqual(hits[0].listing_url, "https://www.linkedin.com/jobs/view/4472630886")
        self.assertEqual(hits[0].title, "Senior Data Engineer - Amgen")
        self.assertEqual(hits[0].company, "")  # spec mapping keeps company/location empty
        self.assertIsNone(hits[0].posted_age_hours)

    def test_request_params_q_count_freshness_and_token_header(self) -> None:
        self._provider().search(_request())
        call = self.fetcher.calls[0]
        self.assertEqual(call["url"], "https://api.search.brave.com/res/v1/web/search")
        self.assertEqual(
            call["params"]["q"],
            '(site:lever.co OR site:boards.greenhouse.io) "data engineer" "Boston, MA" "usa"',
        )
        self.assertEqual(call["params"]["count"], 10)
        self.assertEqual(call["params"]["freshness"], "pd")  # 24h window
        self.assertEqual(call["headers"]["X-Subscription-Token"], "test-brave-key")

    def test_work_mode_clause_matches_explicit_remote_selection(self) -> None:
        base_query = 'site:myworkdayjobs.com "data engineer"'
        remote_query = base_query + ' ("remote" OR "work from home" OR "work remotely")'
        cases = (
            ("unspecified", True, base_query),
            ("", True, base_query),  # Old remote-only flag is a downstream filter.
            ("", "0", base_query),
            ("hybrid", False, base_query),
            ("onsite", False, base_query),
            ("remote", False, remote_query),
        )
        for mode, remote_only, expected in cases:
            with self.subTest(mode=mode, remote_only=remote_only):
                profile = {"role_query": "data engineer", "mode": mode, "remote_only": remote_only,
                           "xray_sites": ["site:myworkdayjobs.com"]}
                self.assertEqual(profile_xray_preview(profile)["query"], expected)
                with self.assertLogs("src.etl.discovery.providers.brave_p", level="INFO") as logs:
                    self._provider().search(build_jobspy_request(profile))
                self.assertEqual(self.fetcher.calls[-1]["params"]["q"], expected)
                self.assertIn(expected, logs.output[0])
                self.assertNotIn("test-brave-key", logs.output[0])

    def test_freshness_mapping_per_q52(self) -> None:
        for hours, expected in ((24, "pd"), (168, "pw"), (720, "pm")):
            self.fetcher.calls.clear()
            self._provider().search(_request(posted_within_hours=hours))
            self.assertEqual(self.fetcher.calls[0]["params"]["freshness"], expected, f"{hours}h window")
        self.assertEqual(freshness_for_days(1), ("pd", "qdr:d"))
        self.assertEqual(freshness_for_days(7), ("pw", "qdr:w"))
        self.assertEqual(freshness_for_days(30), ("pm", "qdr:m"))

    def test_missing_key_skips_without_fetch(self) -> None:
        with mock.patch.dict(os.environ, {"GCE_BRAVE_API_KEY": ""}):
            provider = BraveXrayProvider(
                fetcher=self.fetcher, settings_loader=lambda: self.settings, usage_recorder=self.usage.append
            )
            hits = provider.search(_request())
        self.assertEqual(hits, [])
        self.assertEqual(provider.skip_reason, "no key")
        self.assertEqual(self.fetcher.calls, [])

    def test_budget_exhausted_skips_before_fetch(self) -> None:
        self.settings = _settings(used=900, budget=900)
        provider = self._provider()
        hits = provider.search(_request())
        self.assertEqual(hits, [])
        self.assertTrue(provider.skip_reason.startswith("budget exhausted"), provider.skip_reason)
        self.assertEqual(self.fetcher.calls, [])
        self.assertEqual(self.usage, [])  # no metered call → no write-back

    def test_stale_month_reads_as_zero_used(self) -> None:
        self.settings = _settings(used=900, month="2020-01", budget=900)
        hits = self._provider().search(_request())
        self.assertEqual(len(hits), 3)  # rollover frees the budget
        self.assertEqual(self.usage, ["brave"])

    def test_under_limit_fetches_and_records_usage(self) -> None:
        hits = self._provider().search(_request())
        self.assertEqual(len(hits), 3)
        self.assertEqual(self.usage, ["brave"])
        self.assertEqual(self._provider().skip_reason, "")

    def test_profile_without_xray_chips_skips(self) -> None:
        provider = self._provider()
        hits = provider.search(_request(xray_sites="[]"))
        self.assertEqual(hits, [])
        self.assertEqual(provider.skip_reason, "no xray sites")
        self.assertEqual(self.fetcher.calls, [])  # never burn budget on a siteless query


class SerpApiProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fetcher = _RecordingFetcher(
            fixture_by_engine={
                "google_jobs": _fixture("serpapi_jobs.json"),
                "google": _fixture("serpapi_xray.json"),
            }
        )
        self.usage: list[str] = []
        self.settings = _settings(used=100)
        self.settings["usage"]["serpapi"] = {"month": disc.current_usage_month(), "count": 100}

    def _provider(self, api_key: str | None = "test-serpapi-key") -> SerpApiProvider:
        return SerpApiProvider(
            fetcher=self.fetcher,
            settings_loader=lambda: self.settings,
            usage_recorder=self.usage.append,
            api_key=api_key,
        )

    def test_two_engines_parse_fixture_hits(self) -> None:
        hits = self._provider().search(_request())
        self.assertEqual(len(self.fetcher.calls), 2)  # google_jobs + google xray
        jobs = [hit for hit in hits if hit.source == "serpapi-google-jobs"]
        xray = [hit for hit in hits if hit.source == "serpapi-xray"]
        self.assertEqual(len(jobs), 2)
        self.assertEqual(len(xray), 2)  # linkless organic result dropped
        # apply_options[0].link preferred as hint AND listing url
        self.assertEqual(jobs[0].apply_url_hint, "https://www.linkedin.com/jobs/view/4472630886")
        self.assertEqual(jobs[0].listing_url, "https://www.linkedin.com/jobs/view/4472630886")
        self.assertEqual(jobs[0].company, "Amgen")
        # no apply options → share_link fallback, empty hint
        self.assertEqual(jobs[1].apply_url_hint, "")
        self.assertEqual(jobs[1].listing_url, "https://www.google.com/search?q=Data+Engineer+II+Acme+Corp")
        self.assertEqual(xray[0].listing_url, "https://jobs.lever.co/acmecorp/8f2c1d90-aaaa-bbbb-cccc-0123456789ab")

    def test_engine_params_and_usage_per_call(self) -> None:
        self._provider().search(_request())
        jobs_call, xray_call = self.fetcher.calls
        self.assertEqual(jobs_call["params"]["engine"], "google_jobs")
        self.assertEqual(jobs_call["params"]["q"], "data engineer")
        self.assertEqual(jobs_call["params"]["location"], "Boston, MA")
        self.assertEqual(jobs_call["params"]["api_key"], "test-serpapi-key")
        self.assertEqual(xray_call["params"]["engine"], "google")
        self.assertEqual(xray_call["params"]["tbs"], "qdr:d")  # Q5.2: ≤24h
        self.assertEqual(
            xray_call["params"]["q"],
            '(site:lever.co OR site:boards.greenhouse.io) "data engineer" "Boston, MA" "usa"',
        )
        self.assertEqual(self.usage, ["serpapi", "serpapi"])  # one write-back per metered call

    def test_tbs_freshness_mapping_per_q52(self) -> None:
        for hours, expected in ((24, "qdr:d"), (168, "qdr:w"), (720, "qdr:m")):
            self.fetcher.calls.clear()
            self._provider().search(_request(posted_within_hours=hours))
            self.assertEqual(self.fetcher.calls[1]["params"]["tbs"], expected, f"{hours}h window")

    def test_without_xray_chips_only_jobs_engine_runs(self) -> None:
        hits = self._provider().search(_request(xray_sites="[]"))
        self.assertEqual(len(self.fetcher.calls), 1)
        self.assertEqual({hit.source for hit in hits}, {"serpapi-google-jobs"})
        self.assertEqual(self.usage, ["serpapi"])

    def test_missing_key_skips_without_fetch(self) -> None:
        with mock.patch.dict(os.environ, {"GCE_SERPAPI_KEY": ""}):
            provider = SerpApiProvider(
                fetcher=self.fetcher, settings_loader=lambda: self.settings, usage_recorder=self.usage.append
            )
            hits = provider.search(_request())
        self.assertEqual(hits, [])
        self.assertEqual(provider.skip_reason, "no key")
        self.assertEqual(self.fetcher.calls, [])

    def test_budget_exhausted_skips_before_fetch(self) -> None:
        self.settings["usage"]["serpapi"] = {"month": disc.current_usage_month(), "count": 200}
        provider = self._provider()
        hits = provider.search(_request())
        self.assertEqual(hits, [])
        self.assertTrue(provider.skip_reason.startswith("budget exhausted"), provider.skip_reason)
        self.assertEqual(self.fetcher.calls, [])

    def test_budget_exhausted_between_engines_keeps_first_hits(self) -> None:
        # engine 1 spends the last credit → engine 2 must not fire, but the
        # google_jobs hits still surface (no skip marker: the provider ran).
        def spend_last_credit(_name: str) -> None:
            self.settings["usage"]["serpapi"] = {"month": disc.current_usage_month(), "count": 200}

        provider = SerpApiProvider(
            fetcher=self.fetcher,
            settings_loader=lambda: self.settings,
            usage_recorder=spend_last_credit,
            api_key="test-serpapi-key",
        )
        hits = provider.search(_request())
        self.assertEqual(len(self.fetcher.calls), 1)
        self.assertEqual(len(hits), 2)
        self.assertEqual(provider.skip_reason, "")

    def test_api_key_never_appears_in_error_or_captured_output(self) -> None:
        secret = "SERPSECRET123-fake-key"

        def exploding(url, *, params=None, headers=None):
            raise RuntimeError(f"401 Client Error for url: {url}?engine=google_jobs&api_key={secret}")

        provider = SerpApiProvider(fetcher=exploding, settings_loader=lambda: self.settings, api_key=secret)
        captured_out, captured_err = io.StringIO(), io.StringIO()
        with self.assertRaises(RuntimeError) as ctx, contextlib.redirect_stdout(captured_out), contextlib.redirect_stderr(captured_err):
            provider.search(_request())
        surface = str(ctx.exception) + captured_out.getvalue() + captured_err.getvalue()
        self.assertNotIn(secret, surface)
        self.assertIn("***", str(ctx.exception))  # scrubbed, not just absent-by-luck

    def test_api_key_scrubbed_from_error_payload(self) -> None:
        secret = "SERPSECRET123-fake-key"
        fetcher = _RecordingFetcher(default={"error": f"Invalid API key: {secret}"})
        provider = SerpApiProvider(fetcher=fetcher, settings_loader=lambda: self.settings, api_key=secret)
        with self.assertRaises(RuntimeError) as ctx:
            provider.search(_request())
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("***", str(ctx.exception))


class BudgetGuardTests(unittest.TestCase):
    def test_usage_entry_rolls_over_by_month(self) -> None:
        stale = registry.usage_entry({"usage": {"brave": {"month": "2020-01", "count": 41}}}, "brave")
        self.assertEqual(stale["count"], 0)
        fresh = registry.usage_entry({"usage": {"brave": {"month": disc.current_usage_month(), "count": 41}}}, "brave")
        self.assertEqual(fresh["count"], 41)
        # a hand-edited counter without a month keeps its raw count
        self.assertEqual(registry.usage_entry({"usage": {"brave": {"count": 41}}}, "brave")["count"], 41)

    def test_budget_allows_under_and_refuses_at_limit(self) -> None:
        self.assertEqual(registry.budget_allows("brave", _settings(used=899, budget=900))[0], True)
        allowed, reason = registry.budget_allows("brave", _settings(used=900, budget=900))
        self.assertFalse(allowed)
        self.assertIn("budget exhausted (900/900)", reason)
        # a zero budget disables the provider outright
        self.assertFalse(registry.budget_allows("brave", _settings(used=0, budget=0))[0])

    def test_budget_snapshot_is_month_aware(self) -> None:
        snap = registry.budget_snapshot({"budgets": {"brave_monthly": 900}, "usage": {"brave": {"count": 41}}})
        self.assertEqual(snap["brave"], {"budget": 900, "used": 41})  # no month → raw (stage-2 test shape)
        stale = registry.budget_snapshot(
            {"budgets": {"brave_monthly": 900}, "usage": {"brave": {"month": "2020-01", "count": 41}}}
        )
        self.assertEqual(stale["brave"]["used"], 0)


class UsageWriteBackTests(unittest.TestCase):
    """record_discovery_usage against a temp settings file (no owner writes)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, block: dict) -> None:
        self.settings_path.write_text(json.dumps(block), encoding="utf-8")

    def _read(self) -> dict:
        return json.loads(self.settings_path.read_text(encoding="utf-8"))

    def test_counter_increments_and_month_rolls_over(self) -> None:
        self._write({"agent_paused": False, "discovery": {"mode": "free", "usage": {"brave": {"month": "2020-01", "count": 41}}}})
        entry = disc.record_discovery_usage("brave")
        self.assertEqual(entry, {"month": disc.current_usage_month(), "count": 1})  # stale month reset
        entry = disc.record_discovery_usage("brave")
        self.assertEqual(entry["count"], 2)
        on_disk = self._read()
        self.assertEqual(on_disk["discovery"]["mode"], "free")  # block merged, siblings preserved
        self.assertFalse(on_disk["agent_paused"])  # unrelated owner keys untouched
        self.assertEqual(on_disk["discovery"]["usage"]["brave"]["count"], 2)

    def test_usage_is_not_in_the_validation_surface(self) -> None:
        self._write({"discovery": {"usage": {"brave": {"month": disc.current_usage_month(), "count": 7}}}})
        disc.save_discovery_settings({"mode": "free", "usage": {"brave": {"count": 99999}}})
        self.assertEqual(self._read()["discovery"]["usage"]["brave"]["count"], 7)  # ignored, not validated

    def test_unknown_provider_rejected(self) -> None:
        self._write({"discovery": {}})
        with self.assertRaises(ValueError):
            disc.record_discovery_usage("google")  # not a known provider
        self.assertEqual(self._read(), {"discovery": {}})  # nothing written


class RunnerSkipMarkerTests(unittest.TestCase):
    """A real (unconfigured) provider must surface as a run-log skip marker."""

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
            "sites": '["linkedin"]',
            "xray_sites": '["lever.co"]',
            "enabled": 1,
        }

    def test_brave_without_key_records_skip_marker(self) -> None:
        def fake_jobspy(request):
            from src.etl.discovery.providers.base import DiscoveryHit

            return [
                DiscoveryHit(
                    title="Senior Data Engineer",
                    company="Amgen",
                    location="Boston, MA",
                    listing_url="https://www.linkedin.com/jobs/view/1",
                    source="linkedin",
                    posted_age_hours=2,
                )
            ]

        with mock.patch.dict(os.environ, {"GCE_BRAVE_API_KEY": ""}):
            summary = run_discovery(
                [self.profile],
                "manual",
                self.store,
                mode="free",
                threshold=50,
                providers_cfg={"jobspy": True, "brave": True},
                provider_overrides={"jobspy": fake_jobspy},
                fetcher=lambda url: None,
            )
        self.assertEqual(summary["per_provider"]["brave"]["skipped"], "no key")
        self.assertEqual(summary["per_provider"]["jobspy"]["new"], 1)
        self.assertEqual(summary["skipped"], 0)  # markers never corrupt the numeric totals
        run = self.store.get_discovery_run(summary["run_id"])
        assert run is not None
        stored = json.loads(run["per_provider_json"])
        self.assertEqual(stored["brave"]["skipped"], "no key")

    def test_accumulate_prefers_marker_and_totals_stay_int(self) -> None:
        self.assertEqual(_accumulate(3, "no key"), "no key")  # reason wins over the count
        self.assertEqual(_accumulate("no key", 3), "no key")  # marker is sticky
        self.assertEqual(_accumulate(3, 2), 5)


if __name__ == "__main__":
    unittest.main()
