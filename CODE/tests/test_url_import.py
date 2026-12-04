"""Phase 3 tests for the deterministic URL import adapter.

Refactored from layoff-pilot/tests/test_url_import_agent.py. The LangGraph mini-
graph assertion is intentionally dropped because the destination replaced it with
a single deterministic adapter (the shared Phase 5 graph orchestrates). No
network, no LLM, no browser.
"""

from __future__ import annotations

import json
import unittest

from etl.jd_extraction import ExtractionOptions
from etl.url_import import UrlImporter, guess_company_from_url

NO_BROWSER = ExtractionOptions(allow_browser=False)


class UrlImporterTests(unittest.TestCase):
    def test_analyzes_workday_cxs(self) -> None:
        def fetcher(url: str) -> str:
            self.assertIn("/wday/cxs/visa/Visa/job/", url)
            return json.dumps(
                {
                    "jobPostingInfo": {
                        "title": "Sr. Data Engineer",
                        "jobDescription": "<p>Build data pipeline platforms with Python, SQL, and Spark.</p>",
                    },
                    "hiringOrganization": {"name": "731 CyberSource Corporation"},
                }
            )

        analysis = UrlImporter(fetcher=fetcher, options=NO_BROWSER).analyze(
            "https://visa.wd5.myworkdayjobs.com/en-US/Visa/job/US---Bellevue-WA/Sr-Data-Engineer_REF088349W"
        )

        self.assertEqual(analysis.company, "Visa")
        self.assertEqual(analysis.title, "Sr. Data Engineer")
        self.assertEqual(analysis.source, "workday_cxs")
        self.assertIn("python", analysis.skills)

    def test_analyzes_jobposting_jsonld(self) -> None:
        html = """
        <html><head><script type="application/ld+json">
        {"@context":"http://schema.org","@type":"JobPosting","title":"Associate, Data Sciences II","hiringOrganization":{"name":"AbbVie"},"description":"<p>Use data science, analytics, and SQL to support research.</p>"}
        </script></head><body></body></html>
        """
        analysis = UrlImporter(fetcher=lambda url: html, options=NO_BROWSER).analyze(
            "https://careers.abbvie.com/en/job/associate-data-sciences-ii-in-florham-park-nj-jid-33336"
        )

        self.assertEqual(analysis.company, "AbbVie")
        self.assertEqual(analysis.title, "Associate, Data Sciences II")
        self.assertEqual(analysis.source, "jobposting_jsonld")
        self.assertIn("data science", analysis.skills)

    def test_deterministic_engine_and_nodes(self) -> None:
        html = "<html><body><h1>Data Engineer</h1><p>Use python and sql pipelines.</p></body></html>"
        analysis = UrlImporter(fetcher=lambda url: html, options=NO_BROWSER).analyze("https://careers.acme.com/en/job/x")

        self.assertEqual(analysis.engine, "deterministic")
        self.assertEqual(analysis.nodes, ("fetch", "parse"))
        self.assertEqual(analysis.company, "Acme")
        self.assertEqual(analysis.title, "Data Engineer")

    def test_as_job_has_no_fabricated_priority_score(self) -> None:
        analysis = UrlImporter(
            fetcher=lambda url: "<html><body><h1>Data Engineer</h1><p>python sql pipelines</p></body></html>",
            options=NO_BROWSER,
        ).analyze("https://careers.acme.com/en/job/x")
        job = analysis.as_job()
        # Discovery priority must come from the ETL scorer, never invented here.
        self.assertEqual(job["score"], "")
        self.assertEqual(job["source"], "manual_url")

    def test_blocked_url_yields_no_jd_text(self) -> None:
        analysis = UrlImporter(fetcher=lambda url: "<html></html>", options=NO_BROWSER).analyze("http://127.0.0.1/secret")
        self.assertEqual(analysis.extraction_status, "BLOCKED")
        self.assertEqual(analysis.jd_text, "")


class GuessCompanyTests(unittest.TestCase):
    def test_workday_tenant_is_used(self) -> None:
        self.assertEqual(
            guess_company_from_url("https://visa.wd5.myworkdayjobs.com/en-US/Visa/job/X"), "Visa"
        )

    def test_registrable_label_is_used(self) -> None:
        self.assertEqual(guess_company_from_url("https://careers.acme.com/en/job/x"), "Acme")
        self.assertEqual(guess_company_from_url("https://www.abbvie.com/jobs/1"), "Abbvie")

    def test_empty_host(self) -> None:
        self.assertEqual(guess_company_from_url(""), "")


if __name__ == "__main__":
    unittest.main()
