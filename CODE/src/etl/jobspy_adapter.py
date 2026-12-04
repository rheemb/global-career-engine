"""Adapter for the locally vendored JobSpy snapshot (Phase 2).

Provenance: copied from career-voyage
``job_boards/vendored_jobspy_adapter.py`` with two deliberate changes:

- the vendored package is imported from :mod:`etl.vendor.jobspy` (a packaged,
  local dependency), never via a ``sys.path`` insert into a source repository;
- the adapter accepts plain rows/DataFrames and normalizes them through
  :mod:`etl.normalizer`, so no source-repo constant is referenced.

The scraper callable is injectable: tests pass a fake ``scrape_jobs_func`` so no
network access occurs. Live scraping is never triggered by this module on
import.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from src.etl.job_boards import JobBoardProvider, JobBoardSearchRequest
from src.etl.models import JobRecord
from src.etl.normalizer import dataframe_to_rows, normalize_jobspy_rows


class VendoredJobSpyUnavailable(RuntimeError):
    """Raised when the local vendored JobSpy snapshot cannot be imported."""


class VendoredJobSpyAdapter(JobBoardProvider):
    def __init__(
        self,
        scoring_config: dict,
        role_keywords: list[str],
        scrape_jobs_func: Callable | None = None,
        *,
        reference: datetime | None = None,
        detail_fetcher: Callable | None = None,
        detail_request_budget: int = 3,
        detail_timeout: float = 5.0,
    ):
        self.scoring_config = scoring_config
        self.role_keywords = role_keywords
        self._scrape_jobs_func = scrape_jobs_func
        # Inject a fixed reference time for deterministic freshness in tests.
        self.reference = reference
        self.detail_fetcher = detail_fetcher
        self.detail_request_budget = max(0, min(10, int(detail_request_budget)))
        self.detail_timeout = max(0.1, min(10.0, float(detail_timeout)))

    def search(self, request: JobBoardSearchRequest) -> list[JobRecord]:
        self.site_errors = []
        self.detail_events = []
        if request.limit == 0:
            return []
        scrape_jobs = self._scrape_jobs_func or _load_scrape_jobs()
        rows = []
        for site in request.sites:
            try:
                dataframe = scrape_jobs(
                    site_name=[site],
                    search_term=request.provider_queries.get("jobspy") or _search_term(request.role_keyword),
                    google_search_term=_google_search_term(request.role_keyword, request.country_name, request.days),
                    location=request.location,
                    results_wanted=_results_wanted(request),
                    hours_old=request.effective_hours,
                    country_indeed=request.indeed_country,
                    # Never blanket-enable the vendor's unbudgeted per-row fetch.
                    linkedin_fetch_description=False,
                    verbose=0,
                )
            except Exception as exc:  # noqa: BLE001 - one site failing must not abort the batch
                self.site_errors.append({'site':site,'error_type':type(exc).__name__})
                print(f"job_board_warning site={site} role='{request.role_keyword}' country={request.country_key}: {exc}")
                continue
            rows.extend(dataframe_to_rows(dataframe))
            if request.limit is not None and len(rows) >= request.limit:
                rows = rows[: request.limit]
                break
        if request.linkedin_fetch_description:
            from src.etl.url_trust import validate_public_url
            requests_used = 0
            for row in rows:
                if str(row.get('site') or '').lower() != 'linkedin':
                    continue
                source = str(row.get('job_url') or '')
                event = {'source_url': source, 'status': 'unavailable'}
                if self.detail_fetcher is not None and requests_used < self.detail_request_budget and validate_public_url(source):
                    requests_used += 1
                    try:
                        # Transport must enforce this timeout and return status;
                        # redirects/content are still unverified candidates.
                        detail = self.detail_fetcher(source, timeout=self.detail_timeout)
                        if not isinstance(detail, dict):
                            raise ValueError('invalid_detail_response')
                        event['status'] = str(detail.get('status') or 'returned')
                        if event['status'] not in {'login', 'failure', 'unavailable'}:
                            # Diagnostics only: enrichment never overwrites the raw
                            # job_url_direct/description fields and is not proof.
                            direct = str(detail.get('job_url_direct') or '')
                            if direct and validate_public_url(direct):
                                event['candidate_url'] = direct
                    except Exception as exc:
                        event.update(status='failure', error_type=type(exc).__name__)
                elif requests_used >= self.detail_request_budget:
                    event['status'] = 'budget_exhausted'
                row['detail_status'] = event['status']
                self.detail_events.append(event)
        return normalize_jobspy_rows(
            rows=rows,
            country=request.country_name,
            role_keyword=request.role_keyword,
            days=request.days,
            country_terms=request.country_terms,
            scoring_config=self.scoring_config,
            role_keywords=self.role_keywords,
            reference=self.reference,
        )


def _load_scrape_jobs():
    try:
        from src.etl.vendor.jobspy import scrape_jobs  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise VendoredJobSpyUnavailable(f"Unable to import local vendored JobSpy snapshot: {exc}") from exc
    return scrape_jobs


def _search_term(role_keyword: str) -> str:
    return f'"{role_keyword}"'


def _google_search_term(role_keyword: str, country: str, days: int) -> str:
    window = "last week" if days <= 7 else "last month"
    return f"{role_keyword} jobs {country} visa sponsorship relocation {window}"


def _results_wanted(request: JobBoardSearchRequest) -> int:
    if request.limit is None:
        return request.results_wanted
    return max(1, min(request.results_wanted, request.limit))


__all__ = ["VendoredJobSpyAdapter", "VendoredJobSpyUnavailable"]
