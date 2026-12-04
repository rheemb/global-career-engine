"""Phase 3 tests for the validated JD extraction service.

Port of layoff-pilot/tests/test_jd_extraction.py with imports retargeted to the
new namespace, plus a traceability test for the snapshot/pipeline seam.
Hermetic: static fixtures and fake fetchers/browsers only. No network, no
Playwright, no model calls.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from etl.ats_adapters import (
    ashby_board_and_id,
    ashby_slug_from_evidence,
    detect_ats,
    iter_jobposting_jsonld,
    parse_ashby_posting,
    resolve_ashby_hosted_url,
    workday_cxs_url,
)
from etl.jd_extraction import ExtractionOptions, extract_jd, is_safe_public_url
from etl.pipeline import EtlPipeline, InMemoryPublicationSink
from etl.url_import import UrlImporter, snapshot_from_extraction
from db.duckdb_manager import DuckDBManager
from workflow.domain import JDExtractionMethod, JDExtractionStatus

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "jd"
CUSTOM_URL = "https://www.basepowercompany.com/open-roles?ashby_jid=e0c632cd-2375-4e0f-8a9f-11dbb820e885"
HOSTED_URL = "https://jobs.ashbyhq.com/base-power/e0c632cd-2375-4e0f-8a9f-11dbb820e885"
JID = "e0c632cd-2375-4e0f-8a9f-11dbb820e885"
NO_BROWSER = ExtractionOptions(allow_browser=False)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def base_power_fetcher(url: str) -> str:
    if url == CUSTOM_URL:
        return fixture("base_power_embed.html")
    if url == HOSTED_URL:
        return fixture("base_power_hosted.html")
    raise AssertionError(f"unexpected fetch: {url}")


class AtsAdapterTests(unittest.TestCase):
    def test_detect_ats(self) -> None:
        self.assertEqual(detect_ats(CUSTOM_URL), "ashby")
        self.assertEqual(detect_ats(HOSTED_URL), "ashby")
        self.assertEqual(detect_ats("https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/X"), "workday")
        self.assertEqual(detect_ats("https://boards.greenhouse.io/acme/jobs/1"), "greenhouse")
        self.assertEqual(detect_ats("https://jobs.lever.co/acme/abc"), "lever")
        self.assertIsNone(detect_ats("https://example.com/careers"))

    def test_ashby_board_and_id(self) -> None:
        self.assertEqual(ashby_board_and_id(HOSTED_URL), ("base-power", JID))
        self.assertEqual(ashby_board_and_id(CUSTOM_URL), (None, JID))

    def test_slug_from_evidence(self) -> None:
        self.assertEqual(ashby_slug_from_evidence(fixture("base_power_embed.html")), "base-power")
        self.assertIsNone(ashby_slug_from_evidence("<html><body>no embed</body></html>"))

    def test_resolve_ashby_hosted_url_requires_evidence(self) -> None:
        self.assertEqual(resolve_ashby_hosted_url(CUSTOM_URL, fixture("base_power_embed.html")), HOSTED_URL)
        self.assertIsNone(resolve_ashby_hosted_url(CUSTOM_URL, "<html>no evidence</html>"))

    def test_workday_cxs_url(self) -> None:
        url = "https://visa.wd5.myworkdayjobs.com/en-US/Visa/job/US---Bellevue-WA/Sr-Data-Engineer_REF088349W"
        self.assertIn("/wday/cxs/visa/Visa/job/", workday_cxs_url(url))

    def test_jsonld_graph_traversal(self) -> None:
        html = (
            '<script type="application/ld+json">'
            '{"@context":"https://schema.org/","@graph":['
            '{"@type":"WebPage","name":"x"},'
            '{"@type":"JobPosting","title":"Data Engineer"}'
            "]}</script>"
        )
        postings = list(iter_jobposting_jsonld(html))
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0]["title"], "Data Engineer")

    def test_parse_ashby_posting(self) -> None:
        posting = parse_ashby_posting(fixture("base_power_hosted.html"))
        self.assertIsNotNone(posting)
        self.assertEqual(posting["title"], "Data Engineer")
        self.assertEqual(posting["company"], "Base Power Company")


class UrlSafetyTests(unittest.TestCase):
    def test_safe_and_unsafe_urls(self) -> None:
        self.assertTrue(is_safe_public_url("https://jobs.ashbyhq.com/base-power/x"))
        self.assertFalse(is_safe_public_url("http://127.0.0.1/job"))
        self.assertFalse(is_safe_public_url("http://localhost/job"))
        self.assertFalse(is_safe_public_url("http://10.0.0.5/job"))
        self.assertFalse(is_safe_public_url("http://192.168.1.1/job"))
        self.assertFalse(is_safe_public_url("ftp://example.com/job"))
        self.assertFalse(is_safe_public_url("http://intranet/job"))
        self.assertFalse(is_safe_public_url(""))


class BasePowerExtractionTests(unittest.TestCase):
    def test_resolves_embed_and_extracts(self) -> None:
        result = extract_jd(CUSTOM_URL, fetcher=base_power_fetcher)
        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(result.content.title, "Data Engineer")
        self.assertEqual(result.content.company, "Base Power Company")
        self.assertEqual(result.source.ats, "ashby")
        self.assertEqual(result.source.board_slug, "base-power")
        self.assertEqual(result.source.external_job_id, JID)
        self.assertEqual(result.source.resolved_url, HOSTED_URL)
        self.assertIn(result.method, {JDExtractionMethod.JSON_LD, JDExtractionMethod.EMBEDDED_DATA})
        self.assertTrue(result.diagnostics)

    def test_preserves_full_content(self) -> None:
        result = extract_jd(CUSTOM_URL, fetcher=base_power_fetcher)
        self.assertIn("END-OF-DESCRIPTION-MARKER", result.content.plain_text)
        self.assertGreater(len(result.content.plain_text), 3000)

    def test_no_evidence_does_not_guess_slug(self) -> None:
        def landing_only(url: str) -> str:
            return (
                "<html><head><title>Open roles</title></head><body>"
                "<h1>Open roles</h1><p>Explore open roles at Base Power Company</p></body></html>"
            )

        result = extract_jd(CUSTOM_URL, fetcher=landing_only, options=NO_BROWSER)
        self.assertIn(result.status, {JDExtractionStatus.NOT_FOUND, JDExtractionStatus.FAILED})
        self.assertEqual(result.source.board_slug, "")
        self.assertEqual(result.content.plain_text, "")


class StructuredParsingTests(unittest.TestCase):
    def test_jsonld_graph_is_used(self) -> None:
        html = (
            '<html><head><script type="application/ld+json">'
            '{"@context":"https://schema.org/","@graph":[{"@type":"WebPage"},'
            '{"@type":"JobPosting","title":"Data Engineer",'
            '"description":"<p>Requirements: five years with Python and SQL. Responsibilities: build pipelines.</p>",'
            '"hiringOrganization":{"name":"Acme"}}]}'
            "</script></head><body></body></html>"
        )
        result = extract_jd("https://careers.acme.com/jobs/1", fetcher=lambda url: html, options=NO_BROWSER)
        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(result.content.title, "Data Engineer")
        self.assertEqual(result.content.company, "Acme")
        self.assertEqual(result.method, JDExtractionMethod.JSON_LD)

    def test_workday_full_content(self) -> None:
        description = "<p>" + ("Build pipelines with Python and SQL. " * 200) + "</p>"
        payload = {
            "jobPostingInfo": {"title": "Sr. Data Engineer", "jobDescription": description},
            "hiringOrganization": {"name": "CyberSource"},
        }
        url = "https://visa.wd5.myworkdayjobs.com/en-US/Visa/job/US---Bellevue-WA/Sr-Data-Engineer_REF088349W"
        result = extract_jd(url, fetcher=lambda u: json.dumps(payload), options=NO_BROWSER)
        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(result.source.ats, "workday")
        self.assertEqual(result.content.title, "Sr. Data Engineer")
        self.assertGreater(len(result.content.plain_text), 3000)

    def test_landing_page_is_rejected(self) -> None:
        result = extract_jd(
            "https://example.com/careers",
            fetcher=lambda url: fixture("generic_careers.html"),
            options=NO_BROWSER,
        )
        self.assertIn(result.status, {JDExtractionStatus.NOT_FOUND, JDExtractionStatus.FAILED})
        self.assertEqual(result.content.plain_text, "")
        self.assertTrue(result.diagnostics)


class BrowserFallbackTests(unittest.TestCase):
    def test_static_jd_does_not_use_browser(self) -> None:
        calls: list[str] = []

        result = extract_jd(
            "https://example.com/jobs/1",
            fetcher=lambda url: fixture("base_power_hosted.html"),
            browser_fetcher=lambda url: calls.append(url) or "",
        )

        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(calls, [])

    def test_browser_fallback_used_when_http_is_noise(self) -> None:
        result = extract_jd(
            "https://example.com/careers",
            fetcher=lambda url: fixture("generic_careers.html"),
            browser_fetcher=lambda url: fixture("base_power_hosted.html"),
        )
        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(result.method, JDExtractionMethod.BROWSER)
        self.assertTrue(any(d.method == JDExtractionMethod.BROWSER for d in result.diagnostics))

    def test_browser_fallback_used_when_http_is_empty(self) -> None:
        result = extract_jd(
            "https://example.com/careers",
            fetcher=lambda url: "",
            browser_fetcher=lambda url: fixture("base_power_hosted.html"),
        )
        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(result.method, JDExtractionMethod.BROWSER)

    def test_both_extractors_fail_with_explicit_reason(self) -> None:
        result = extract_jd(
            "https://example.com/careers",
            fetcher=lambda url: "",
            browser_fetcher=lambda url: "",
        )
        self.assertIn(result.status, {JDExtractionStatus.FAILED, JDExtractionStatus.NOT_FOUND})
        self.assertEqual(result.content.plain_text, "")
        self.assertTrue(any("Unable to extract a usable job description" in d.reason for d in result.diagnostics))

    def test_zero_character_result_is_not_successful(self) -> None:
        result = extract_jd("https://example.com/careers", fetcher=lambda url: "", browser_fetcher=lambda url: "")
        self.assertNotIn(result.status, {JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL})
        self.assertEqual(len(result.content.plain_text), 0)

    def test_rendered_title_and_company_are_used(self) -> None:
        body = "Responsibilities: build data pipelines. Requirements: Python SQL Spark experience. " * 8
        with patch("etl.jd_extraction.subprocess.run") as run:
            run.return_value.stdout = json.dumps({"status": "ok", "title": "Senior Data Engineer - RenderCo", "body": body})
            run.return_value.returncode = 0
            result = extract_jd(
                "https://example.com/careers/job/1",
                fetcher=lambda url: "<html><body><div id='root'></div></body></html>",
                browser_fetcher=None,
            )
        # Direct extract_jd only uses a browser when one is supplied; UrlImporter wires the default production bridge.
        self.assertNotEqual(result.method, JDExtractionMethod.BROWSER)

        with patch("etl.jd_extraction.subprocess.run") as run:
            run.return_value.stdout = json.dumps({"status": "ok", "title": "Senior Data Engineer - RenderCo", "body": body})
            run.return_value.returncode = 0
            result = extract_jd(
                "https://example.com/careers/job/1",
                fetcher=lambda url: "<html><body><div id='root'></div></body></html>",
                browser_fetcher=__import__("etl.jd_extraction", fromlist=["default_browser_fetcher"]).default_browser_fetcher,
            )
        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(result.method, JDExtractionMethod.BROWSER)
        self.assertEqual(result.content.title, "Senior Data Engineer - RenderCo")
        self.assertEqual(result.content.company, "RenderCo")

    def test_bot_challenge_on_http_path_falls_back_to_browser(self) -> None:
        # A JS-gated challenge page on the plain-HTTP path is not absence of
        # content: a real Chromium render frequently passes the check, so the
        # extractor must try the browser before declaring BLOCKED.
        challenge = "<html><body>Verify you are human. captcha challenge.</body></html>"
        real_jd = (
            "<html><head><title>GPU Engineer - NVIDIA</title></head><body><main>"
            "Build CUDA pipelines for accelerated computing teams. You will design "
            "high-throughput data processing systems, optimize kernel performance, and "
            "partner with research teams to ship production AI infrastructure at scale. "
            "Requirements: strong Python and C++, distributed systems experience, and a "
            "track record of delivering reliable GPU workloads."
            "</main></body></html>"
        )
        calls: list[str] = []

        def browser_fetcher(url: str) -> str:
            calls.append(url)
            return real_jd

        result = extract_jd(
            "https://jobs.nvidia.com/careers/job/893397803930",
            fetcher=lambda url: challenge,
            browser_fetcher=browser_fetcher,
        )
        self.assertEqual(calls, ["https://jobs.nvidia.com/careers/job/893397803930"])
        self.assertEqual(result.status, JDExtractionStatus.SUCCESS)
        self.assertEqual(result.method, JDExtractionMethod.BROWSER)
        self.assertIn("CUDA pipelines", result.content.plain_text)

    def test_bot_challenge_persists_through_browser_and_stays_blocked(self) -> None:
        challenge = "<html><body>Verify you are human. captcha challenge.</body></html>"

        def browser_fetcher(url: str) -> str:
            return "<html><body>cloudflare challenge captcha</body></html>"

        result = extract_jd(
            "https://example.com/careers/job/2",
            fetcher=lambda url: challenge,
            browser_fetcher=browser_fetcher,
        )
        # The browser attempt is recorded in diagnostics, but the final status
        # stays the honest BLOCKED (never a fake success, never FAILED).
        self.assertEqual(result.status, JDExtractionStatus.BLOCKED)
        self.assertTrue(any(d.method == JDExtractionMethod.BROWSER for d in result.diagnostics))

    def test_http_403_block_stays_terminal_without_browser(self) -> None:
        calls: list[str] = []

        def browser_fetcher(url: str) -> str:
            calls.append(url)
            return "<html><body>should never be reached</body></html>"

        class Http403(Exception):
            response = type("R", (), {"status_code": 403})()

        result = extract_jd(
            "https://example.com/careers/job/3",
            fetcher=lambda url: (_ for _ in ()).throw(Http403()),
            browser_fetcher=browser_fetcher,
        )
        self.assertEqual(result.status, JDExtractionStatus.BLOCKED)
        self.assertEqual(calls, [], "explicit HTTP permission block must not spend a browser attempt")

    def test_unsafe_url_blocks_without_fetching(self) -> None:
        calls: list[str] = []

        def spy(url: str) -> str:
            calls.append(url)
            return "<html></html>"

        result = extract_jd("http://127.0.0.1/secret", fetcher=spy, options=NO_BROWSER)
        self.assertEqual(result.status, JDExtractionStatus.BLOCKED)
        self.assertEqual(calls, [])


class IntegrationTests(unittest.TestCase):
    def test_url_importer_maps_base_power(self) -> None:
        analysis = UrlImporter(fetcher=base_power_fetcher).analyze(CUSTOM_URL)
        self.assertEqual(analysis.company, "Base Power Company")
        self.assertEqual(analysis.title, "Data Engineer")
        self.assertEqual(analysis.extraction_status, "SUCCESS")
        self.assertEqual(analysis.resolved_url, HOSTED_URL)
        self.assertIn(analysis.source, {"jobposting_jsonld", "ashby_appdata"})
        self.assertIn("END-OF-DESCRIPTION-MARKER", analysis.jd_text)

    def test_url_importer_reports_unusable_when_static_and_rendered_fail(self) -> None:
        # The adapter stays non-raising; the intake seam turns an unusable
        # extraction into an explicit operator-facing error (see test_grid_api).
        analysis = UrlImporter(fetcher=lambda url: "", browser_fetcher=lambda url: "").analyze(
            "https://example.com/careers/job/1"
        )
        self.assertNotIn(analysis.extraction_status, {"SUCCESS", "PARTIAL"})
        self.assertEqual(analysis.jd_text, "")


class TraceabilityTests(unittest.TestCase):
    def test_snapshot_links_urls_hashes_and_diagnostics(self) -> None:
        result = extract_jd(CUSTOM_URL, fetcher=base_power_fetcher)
        snapshot = snapshot_from_extraction(result)
        self.assertEqual(snapshot.original_url, CUSTOM_URL)
        self.assertEqual(snapshot.resolved_url, HOSTED_URL)
        self.assertEqual(snapshot.status, "SUCCESS")
        self.assertTrue(snapshot.source_hash)
        self.assertTrue(snapshot.content_hash)
        self.assertGreater(snapshot.text_length, 3000)
        self.assertGreaterEqual(snapshot.diagnostics_count, 1)

    def test_pipeline_records_extraction_snapshot(self) -> None:
        result = extract_jd(CUSTOM_URL, fetcher=base_power_fetcher)
        snapshot = snapshot_from_extraction(result)
        with tempfile.TemporaryDirectory() as td:
            manager = DuckDBManager(Path(td) / "analytics.duckdb")
            pipeline = EtlPipeline(manager, InMemoryPublicationSink())
            pipeline.record_extraction(snapshot)
            pipeline.record_extraction(snapshot)  # idempotent replay
            rows = manager.query(
                "SELECT original_url, resolved_url, status FROM jd_extractions WHERE extraction_id = ?",
                [snapshot.extraction_id],
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], CUSTOM_URL)
            self.assertEqual(rows[0][1], HOSTED_URL)
            self.assertEqual(rows[0][2], "SUCCESS")


class FixturePresenceTests(unittest.TestCase):
    def test_fixtures_exist(self) -> None:
        for name in ("base_power_embed.html", "base_power_hosted.html", "generic_careers.html"):
            self.assertTrue((FIXTURES / name).exists(), name)


if __name__ == "__main__":
    unittest.main()
