"""Phase 2 tests for the vendored JobSpy adapter (injected scraper, offline).

Port of career-voyage/tests/test_vendored_jobspy_adapter.py with imports
retargeted to the new namespace. No network: ``scrape_jobs_func`` is injected.
"""

from __future__ import annotations

from datetime import datetime, timezone

from etl.job_boards import JobBoardSearchRequest
from etl.jobspy_adapter import VendoredJobSpyAdapter
from etl.normalizer import normalize_jobspy_row


SCORING_CONFIG = {
    "scores": {
        "job_board_7d": 25,
        "visa_sponsorship_phrase": 30,
        "relocation_phrase": 25,
        "work_permit_phrase": 20,
        "high_demand_role": 15,
    },
    "priority": {"high": 80, "good": 50, "possible": 30},
}

# Fixed clock so freshness is deterministic regardless of the real date.
REFERENCE = datetime(2026, 7, 15, tzinfo=timezone.utc)


def test_normalize_jobspy_row_to_job_record() -> None:
    row = {
        "site": "linkedin",
        "title": "Data Engineer",
        "company": "Example Co",
        "location": "Dublin, Ireland",
        "date_posted": "2026-07-10",
        "job_url": "https://linkedin.com/jobs/view/1",
        "description": "We offer visa sponsorship and relocation support.",
    }

    job = normalize_jobspy_row(
        row=row,
        country="Ireland",
        role_keyword="data engineer",
        days=30,
        country_terms=["Critical Skills Employment Permit"],
        scoring_config=SCORING_CONFIG,
        role_keywords=["data engineer"],
        reference=REFERENCE,
    )

    assert job is not None
    assert job.company_name == "Example Co"
    assert job.source_provider == "vendored_jobspy"
    assert job.source_site == "linkedin"
    assert job.immigration_signals.visa_sponsorship is True
    assert job.scores.priority in {"good", "high"}
    assert job.provenance.provider == "vendored_jobspy"
    assert job.provenance.site == "linkedin"


def test_adapter_uses_injected_scrape_function() -> None:
    calls = []

    def fake_scrape_jobs(**kwargs):
        calls.append(kwargs)
        return [
            {
                "site": kwargs["site_name"][0],
                "title": "Data Engineer",
                "company": "Example Co",
                "location": "Toronto, Canada",
                "date_posted": "2026-07-10",
                "job_url": "https://example.com/jobs/1",
                "description": "Global Talent Stream visa sponsorship available.",
            }
        ]

    adapter = VendoredJobSpyAdapter(
        scoring_config=SCORING_CONFIG,
        role_keywords=["data engineer"],
        scrape_jobs_func=fake_scrape_jobs,
        reference=REFERENCE,
    )
    jobs = adapter.search(
        JobBoardSearchRequest(
            country_key="canada",
            country_name="Canada",
            location="Canada",
            indeed_country="Canada",
            role_keyword="data engineer",
            days=30,
            sites=["indeed"],
            results_wanted=10,
            country_terms=["Global Talent Stream"],
        )
    )

    assert len(jobs) == 1
    assert calls[0]["site_name"] == ["indeed"]
    assert calls[0]["country_indeed"] == "Canada"
    assert jobs[0].country == "Canada"


def test_adapter_limit_zero_skips_import_and_network() -> None:
    adapter = VendoredJobSpyAdapter(scoring_config=SCORING_CONFIG, role_keywords=["data engineer"])

    jobs = adapter.search(
        JobBoardSearchRequest(
            country_key="canada",
            country_name="Canada",
            location="Canada",
            indeed_country="Canada",
            role_keyword="data engineer",
            days=30,
            sites=["indeed"],
            results_wanted=10,
            limit=0,
        )
    )

    assert jobs == []


def test_bounded_detail_enrichment_preserves_every_source_and_does_not_verify():
    from dataclasses import replace
    from src.etl.discovery.providers.jobspy_p import build_jobspy_request
    from src.etl.discovery.providers.base import hits_from_job_records
    from src.etl.discovery.resolution import DestinationResolver
    request = build_jobspy_request({'sites':['linkedin'], 'role_query':'data engineer', 'country_code':'US'})
    for mode in ('disabled','returned','absent','login','failure'):
        calls=[];search_calls=[]
        def search(**kwargs):
            search_calls.append(kwargs)
            return [dict(id='li-'+str(i),site='linkedin',title='Data Engineer',company='Acme',
                job_url='https://www.linkedin.com/jobs/view/'+str(i),description='Requirements: Python SQL data engineer') for i in range(4)]
        def detail(url, *, timeout):
            calls.append((url,timeout))
            if mode=='failure':raise TimeoutError('synthetic provider failure')
            return {'status':'login' if mode=='login' else 'returned',
                    'job_url_direct':'https://jobs.lever.co/acme/req-1' if mode=='returned' else ''}
        adapter=VendoredJobSpyAdapter(SCORING_CONFIG,['data engineer'],scrape_jobs_func=search,
                                      detail_fetcher=detail,detail_request_budget=2,detail_timeout=3)
        records=adapter.search(replace(request,linkedin_fetch_description=mode!='disabled'))
        assert len(records)==4 and all(r.job_url==r.source_url and r.provider_id for r in records)
        assert search_calls[0]['linkedin_fetch_description'] is False
        assert len(calls)==(0 if mode=='disabled' else 2)
        assert all(timeout==3 for _,timeout in calls)
        # Enrichment never overwrites raw job_url_direct; a returned candidate is diagnostics only.
        assert records[0].job_url_direct==''
        if mode=='returned':assert records[0].detail_status=='returned'
        if mode=='login':assert records[0].detail_status=='login'
        if mode=='failure':assert records[0].detail_status=='failure'
        for hit in hits_from_job_records(records):
            from src.etl.opportunity_identity import source_sighting
            obs=source_sighting(provider=hit.provider,source_url=hit.listing_url,job_url=hit.job_url,
                job_url_direct=hit.job_url_direct,provider_id=hit.provider_id,jd_refs=hit.jd_refs)
            assert not DestinationResolver().resolve(obs).application_verified
