"""Phase 2 tests for deterministic dedupe.

Merged port of career-voyage tests/test_dedupe.py and test_dedupe_improved.py
with imports retargeted to the new namespace, plus a case-preservation test for
the deliberate URL-normalization change.
"""

from __future__ import annotations

from etl.dedupe import (
    _normalize_company_name,
    company_key,
    dedupe_companies,
    dedupe_jobs,
    job_key,
)
from etl.models import (
    CompanyRecord,
    ImmigrationSignals,
    JobRecord,
    JobScore,
    RecentHiringStats,
    SourceRecord,
)


def test_dedupe_jobs_prefers_higher_score() -> None:
    low = JobRecord(
        job_id="job-1",
        country="Canada",
        company_name="Example Co",
        job_title="Data Engineer",
        apply_url="https://example.com/jobs/1",
        source_type="job_board",
        scores=JobScore(total_score=10),
    )
    high = JobRecord(
        job_id="job-1-copy",
        country="Canada",
        company_name="Example Co",
        job_title="Data Engineer",
        apply_url="https://example.com/jobs/1/",
        source_type="job_board",
        scores=JobScore(total_score=25),
    )

    result = dedupe_jobs([low, high])

    assert len(result) == 1
    assert result[0].job_id == "job-1-copy"


def test_dedupe_jobs_does_not_lowercase_url_path_case() -> None:
    # Deliberate change: URL path/query case is preserved because it can identify
    # genuinely different postings. Only the host is lowercased.
    upper = JobRecord(
        job_id="a", country="US", company_name="Acme", job_title="Data Engineer",
        apply_url="https://example.com/Jobs/ABC", source_type="job_board",
    )
    lower = JobRecord(
        job_id="b", country="US", company_name="Acme", job_title="Data Engineer",
        apply_url="https://example.com/jobs/abc", source_type="job_board",
    )
    assert job_key(upper) != job_key(lower)


def test_dedupe_jobs_collapses_trivial_trailing_slash_and_tracking_host_case() -> None:
    a = JobRecord(
        job_id="a", country="US", company_name="Acme", job_title="Data Engineer",
        apply_url="https://Example.com/jobs/1", source_type="job_board",
    )
    b = JobRecord(
        job_id="b", country="US", company_name="Acme", job_title="Data Engineer",
        apply_url="https://example.com/jobs/1/", source_type="job_board",
    )
    assert job_key(a) == job_key(b)


def test_dedupe_companies_merges_countries_and_tags() -> None:
    first = CompanyRecord(company_id="example-co", company_name="Example Co", countries=["Canada"], tags=["fresh_30d"])
    second = CompanyRecord(company_id="example-co-2", company_name="Example Co", countries=["Ireland"], tags=["english_country"])

    result = dedupe_companies([first, second])

    assert len(result) == 1
    assert result[0].countries == ["Canada", "Ireland"]
    assert result[0].tags == ["english_country", "fresh_30d"]


def test_dedupe_companies_merges_multi_country_tags() -> None:
    c1 = CompanyRecord(company_id="acme", company_name="Acme Corp", countries=["Canada"], tags=["tag1"])
    c2 = CompanyRecord(company_id="acme", company_name="Acme Corp", countries=["Ireland"], tags=["tag2"])
    result = dedupe_companies([c1, c2])
    assert len(result) == 1
    assert result[0].countries == ["Canada", "Ireland"]
    assert "tag1" in result[0].tags
    assert "tag2" in result[0].tags


def test_dedupe_companies_merges_hiring_stats() -> None:
    c1 = CompanyRecord(
        company_id="acme", company_name="Acme Corp", countries=["Canada"],
        recent_hiring=RecentHiringStats(recent_job_count_7d=2, recent_job_count_30d=5, matching_roles_count=1),
    )
    c2 = CompanyRecord(
        company_id="acme", company_name="Acme Corp", countries=["Canada"],
        recent_hiring=RecentHiringStats(recent_job_count_7d=5, recent_job_count_30d=10, matching_roles_count=3),
    )
    result = dedupe_companies([c1, c2])
    assert len(result) == 1
    assert result[0].recent_hiring.recent_job_count_7d == 5
    assert result[0].recent_hiring.recent_job_count_30d == 10
    assert result[0].recent_hiring.matching_roles_count == 3


def test_dedupe_companies_merges_immigration_signals() -> None:
    c1 = CompanyRecord(
        company_id="acme", company_name="Acme Corp", countries=["Canada"],
        immigration_signals=ImmigrationSignals(visa_sponsorship=True, signal_phrases=["visa"]),
    )
    c2 = CompanyRecord(
        company_id="acme", company_name="Acme Corp", countries=["Canada"],
        immigration_signals=ImmigrationSignals(relocation_support=True, signal_phrases=["relocation"]),
    )
    result = dedupe_companies([c1, c2])
    assert len(result) == 1
    assert result[0].immigration_signals.visa_sponsorship is True
    assert result[0].immigration_signals.relocation_support is True
    assert "visa" in result[0].immigration_signals.signal_phrases
    assert "relocation" in result[0].immigration_signals.signal_phrases


def test_dedupe_companies_merges_source_records() -> None:
    c1 = CompanyRecord(
        company_id="acme", company_name="Acme Corp", countries=["Canada"],
        source_records=[SourceRecord(source_type="job_board", source_name="indeed", source_url="https://indeed.com/1")],
    )
    c2 = CompanyRecord(
        company_id="acme", company_name="Acme Corp", countries=["Canada"],
        source_records=[SourceRecord(source_type="search", source_name="serpapi", source_url="https://serpapi.com/1")],
    )
    result = dedupe_companies([c1, c2])
    assert len(result) == 1
    assert len(result[0].source_records) == 2


def test_company_key_normalizes_name() -> None:
    c1 = CompanyRecord(company_id="a", company_name="Acme Inc.", countries=["Canada"])
    c2 = CompanyRecord(company_id="b", company_name="Acme Inc", countries=["Canada"])
    assert company_key(c1) == company_key(c2)


def test_company_key_prefers_website() -> None:
    c1 = CompanyRecord(company_id="a", company_name="Acme", countries=["Canada"], company_website="https://acme.com")
    c2 = CompanyRecord(company_id="a", company_name="Acme", countries=["Canada"])
    assert company_key(c1) != company_key(c2)
    assert "domain:" in company_key(c1)


def test_normalize_company_name_removes_suffixes() -> None:
    assert _normalize_company_name("Acme Inc.") == "acme"
    assert _normalize_company_name("Foo Bar Ltd") == "foobar"
    assert _normalize_company_name("Baz Corp") == "baz"
