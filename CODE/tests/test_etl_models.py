"""Phase 1 tests for ETL discovery records, provenance, and matrix contracts.

Port of career-voyage/tests/test_models.py with imports retargeted to the new
namespace, plus coverage for the new EtlProvenance envelope and the
ingestion.contracts base-matrix / canonicalization rules. Hermetic: no network,
no filesystem writes, no parsers, no database.
"""

from __future__ import annotations

import pytest

from etl.models import (
    CompanyRecord,
    ContactCandidateRecord,
    EtlProvenance,
    JobCandidateRecord,
    JobRecord,
    SourceRecord,
)
from ingestion.contracts import (
    BaseProfileKey,
    BaseResumeVersion,
    DomainId,
    ParseDiagnostic,
    ParsedDocument,
    SourceLocator,
    base_profile_id,
    canonical_country_code,
    template_region_for,
)


# ---------------------------------------------------------------------------
# Discovery records (ported)
# ---------------------------------------------------------------------------


def test_job_record_requires_core_fields() -> None:
    record = JobRecord(
        job_id="job-1",
        country="Canada",
        company_name="Example Co",
        job_title="Data Engineer",
        source_type="job_board",
    )

    assert record.freshness == "unknown"
    assert record.immigration_signals.visa_sponsorship is False


def test_job_record_rejects_missing_title() -> None:
    with pytest.raises(ValueError):
        JobRecord(
            job_id="job-1",
            country="Canada",
            company_name="Example Co",
            job_title="",
            source_type="job_board",
        )


def test_company_record_defaults() -> None:
    source = SourceRecord(source_type="search", source_name="serpapi")
    record = CompanyRecord(
        company_id="example-co",
        company_name="Example Co",
        countries=["Canada"],
        source_records=[source],
    )

    assert record.scoring.priority == "low"
    assert record.source_records[0].source_name == "serpapi"


def test_job_candidate_defaults_to_generated_state() -> None:
    record = JobCandidateRecord(
        candidate_id="cand-1",
        country="Canada",
        company_name="Example Co",
        job_title="Data Engineer",
    )

    assert record.state == "generated"


def test_contact_candidate_defaults_to_generated_state() -> None:
    record = ContactCandidateRecord(
        candidate_id="contactcand-1",
        company_name="Example Co",
        name="Jane Doe",
    )

    assert record.state == "generated"


# ---------------------------------------------------------------------------
# ETL provenance (new in Phase 1)
# ---------------------------------------------------------------------------


def test_job_record_has_empty_provenance_by_default() -> None:
    record = JobRecord(
        job_id="job-2",
        country="Germany",
        company_name="Example GmbH",
        job_title="Analytics Engineer",
        source_type="job_board",
    )
    assert isinstance(record.provenance, EtlProvenance)
    assert record.provenance.batch_id == ""
    assert record.provenance.raw_hash == ""


def test_job_record_provenance_round_trips() -> None:
    record = JobRecord(
        job_id="job-3",
        country="United Kingdom",
        company_name="Example Ltd",
        job_title="Data Engineer",
        source_type="job_board",
        provenance=EtlProvenance(
            batch_id="ETL-0042",
            source_snapshot_id="JD-3",
            source_locator="https://example.com/jobs/3",
            raw_hash="sha256:raw",
            normalized_hash="sha256:norm",
            provider="vendored_jobspy",
            site="linkedin",
            query="data engineer",
            captured_at="2026-09-27T08:00:12Z",
        ),
    )
    restored = JobRecord.model_validate_json(record.model_dump_json())
    assert restored.provenance.batch_id == "ETL-0042"
    assert restored.provenance.raw_hash == "sha256:raw"
    assert restored.provenance.normalized_hash == "sha256:norm"
    assert restored.provenance != EtlProvenance()


# ---------------------------------------------------------------------------
# Base-matrix contracts (new in Phase 1)
# ---------------------------------------------------------------------------


def test_canonical_country_code_maps_uk_to_gb() -> None:
    for value in ("UK", "uk", "GB", "gb", "United Kingdom", "Great Britain"):
        assert canonical_country_code(value) == "GB"
    assert canonical_country_code("USA") == "US"
    assert canonical_country_code("germany") == "DE"


def test_canonical_country_code_rejects_empty_and_unknown() -> None:
    with pytest.raises(ValueError):
        canonical_country_code("")
    with pytest.raises(ValueError):
        canonical_country_code("not-a-country")


def test_template_region_does_not_treat_gb_as_eu() -> None:
    assert template_region_for("US") == "US"
    assert template_region_for("DE") == "EU"
    assert template_region_for("GB") is None


def test_base_profile_key_canonicalizes_and_slugs() -> None:
    key = BaseProfileKey(country_code="uk", domain_id=DomainId.DATA_ENGINEERING)
    assert key.country_code == "GB"
    assert key.profile_slug == "GB_DataEng"

    analytics = BaseProfileKey(country_code="US", domain_id=DomainId.ANALYTICS)
    assert analytics.profile_slug == "US_Analyst"


def test_base_profile_id_is_deterministic() -> None:
    assert base_profile_id("DE", DomainId.DATA_ENGINEERING, 2) == "DE_DataEng_v2"
    assert base_profile_id("uk", "analytics", 1) == "GB_Analyst_v1"


def test_base_resume_version_requires_version_at_least_one() -> None:
    with pytest.raises(ValueError):
        BaseResumeVersion(
            profile_id="DE_DataEng_v0",
            key=BaseProfileKey(country_code="DE", domain_id=DomainId.DATA_ENGINEERING),
            version=0,
        )


def test_base_resume_version_pins_digest_and_parser() -> None:
    version = BaseResumeVersion(
        profile_id="DE_DataEng_v2",
        key=BaseProfileKey(country_code="DE", domain_id=DomainId.DATA_ENGINEERING),
        version=2,
        document_digest="sha256:abc",
        evidence_version="evidence/v1",
        parser_version="document-bridge/v1",
        filename="DE_DataEng_v2.pdf",
        source_locator=SourceLocator(document="DE_DataEng_v2.pdf", page=2),
    )
    restored = BaseResumeVersion.model_validate_json(version.model_dump_json())
    assert restored.document_digest == "sha256:abc"
    assert restored.source_locator is not None
    assert restored.source_locator.page == 2


def test_source_locator_allows_null_page_without_invention() -> None:
    locator = SourceLocator(document="resume.docx", paragraph=3, section="Experience")
    assert locator.page is None
    assert locator.paragraph == 3


def test_parsed_document_diagnostics_round_trip() -> None:
    document = ParsedDocument(
        document_id="doc-1",
        source_filename="resume.pdf",
        source_format="pdf",
        document_digest="sha256:doc",
        sections={"SUMMARY": "Data engineer"},
        plain_text="Data engineer",
        diagnostics=[ParseDiagnostic(attempt=1, method="pdf_parse", ok=True)],
    )
    restored = ParsedDocument.model_validate_json(document.model_dump_json())
    assert restored.source_format == "pdf"
    assert restored.diagnostics[0].method == "pdf_parse"
    assert restored.diagnostics[0].ok is True

def test_ats_trust_rejects_ambiguous_urls_and_redirect_hops():
    from src.etl.ats_adapters import detect_ats, ashby_board_and_id
    from src.etl.intake import ats_identity
    from src.etl.url_trust import validate_public_url, validate_redirect_hop
    for url in ('https://notashbyhq.com/acme/123',
                'https://jobs.ashbyhq.com./acme/123',
                'https://u@jobs.ashbyhq.com/acme/123',
                'https://jobs.Ð°shbyhq.com/acme/123',
                'https://127.1/req', 'https://2130706433/req',
                'https://[::1]/req', 'https://jobs.lever.co.attacker.com/req'):
        assert detect_ats(url) is None
        assert ats_identity(url) is None
        assert ashby_board_and_id(url)[0] is None
        assert validate_redirect_hop('https://jobs.lever.co/acme/1', url) is None
    assert validate_public_url('https://careers.acme.com/job/1')
    assert validate_redirect_hop('https://careers.acme.com/job/1', '/job/1/apply')
    assert validate_redirect_hop('https://careers.acme.com/job/1', 'http://careers.acme.com/job/1') is None

