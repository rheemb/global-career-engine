"""Browser-independent controls for the manual Lever JD intake path."""

from unittest.mock import Mock

import pytest

from src.etl import jd_extraction
from src.etl.content_boundary import LIMITS, SourceRole
from src.workflow.ui_server import _prepare_manual_url


POSTING = "https://jobs.lever.co/day-1/bf2b1b68-3203-441d-b38b-538f654208c7"
JD = "Responsibilities include maintaining reliable data pipelines and owning production monitoring. " * 4
POSTING_HTML = f"<main><h1>Data Engineer</h1><p>{JD}</p></main>"
CAP = LIMITS[SourceRole.JOB_DESCRIPTION]
BOUNDARY_ERROR = "untrusted content exceeds the bounded limit for job_description"


def prepare(url):
    return _prepare_manual_url(None, {"job_url": url, "destination_country_code": "US"})


def test_manual_apply_url_fetches_public_jd_and_retains_application_destination(monkeypatch):
    apply_url = POSTING + "/apply?source=board#candidate"
    pages = {apply_url: "<main><form>" + "x" * CAP + "</form></main>", POSTING: POSTING_HTML}
    fetch = Mock(side_effect=pages.__getitem__)
    monkeypatch.setattr(jd_extraction, "default_http_fetcher", fetch)

    job = prepare(apply_url)

    fetch.assert_called_once_with(POSTING)
    assert job["job_description"] == f"Data Engineer {JD.strip()}"
    assert job["original_url"] == job["resolved_url"] == job["apply_url"] == job["url"] == apply_url
    assert job["extraction_resolved_url"] == POSTING


def test_manual_apply_url_rejects_an_oversized_public_posting(monkeypatch):
    fetch = Mock(return_value=f"<main>{JD}{'x' * CAP}</main>")
    monkeypatch.setattr(jd_extraction, "default_http_fetcher", fetch)

    with pytest.raises(ValueError, match=BOUNDARY_ERROR):
        prepare(POSTING + "/apply")

    fetch.assert_called_once_with(POSTING)


def test_manual_apply_url_browser_fallback_uses_public_posting(monkeypatch):
    fetch = Mock(return_value="")
    browser = Mock(return_value=POSTING_HTML)
    monkeypatch.setattr(jd_extraction, "default_http_fetcher", fetch)
    monkeypatch.setattr(jd_extraction, "default_browser_fetcher", browser)

    job = prepare(POSTING + "/apply/")

    fetch.assert_called_once_with(POSTING)
    browser.assert_called_once_with(POSTING)
    assert job["job_description"] == f"Data Engineer {JD.strip()}"


def test_blocked_public_posting_does_not_read_application_form(monkeypatch):
    fetch = Mock(side_effect=jd_extraction.BotChallengeError(status_code=403, reason="http 403 blocked"))
    browser = Mock()
    monkeypatch.setattr(jd_extraction, "default_http_fetcher", fetch)
    monkeypatch.setattr(jd_extraction, "default_browser_fetcher", browser)

    with pytest.raises(ValueError, match="Unable to extract a usable job description"):
        prepare(POSTING + "/apply")

    fetch.assert_called_once_with(POSTING)
    browser.assert_not_called()


@pytest.mark.parametrize("url", [POSTING, POSTING + "/thanks", "https://example.org/day-1/job/apply"])
def test_other_routes_keep_existing_extraction_target(monkeypatch, url):
    fetch = Mock(return_value=POSTING_HTML)
    monkeypatch.setattr(jd_extraction, "default_http_fetcher", fetch)

    job = prepare(url)

    fetch.assert_called_once_with(url)
    assert job["original_url"] == job["resolved_url"] == url
    assert "extraction_resolved_url" not in job
