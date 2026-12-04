"""JobSpy discovery provider (stage-2 §2.3).

Reuses the existing :class:`~src.etl.jobspy_adapter.VendoredJobSpyAdapter`
(never forks it) and maps its JobRecords into :class:`DiscoveryHit`s. The
scraper callable stays injectable so tests run with zero network.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from src.etl.discovery.catalogs import country_by_code, country_by_name, jobspy_boards
from src.etl.discovery.providers.base import DiscoveryHit, hits_from_job_records
from src.etl.job_boards import JobBoardSearchRequest
from src.etl.jobspy_adapter import VendoredJobSpyAdapter

DEFAULT_RESULTS_WANTED = 60


def _decode_sites(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = []
    if not isinstance(value, list):
        return []
    return [str(site).strip().lower() for site in value if str(site).strip()]


def build_jobspy_request(
    profile: dict[str, Any],
    *,
    results_wanted: int = DEFAULT_RESULTS_WANTED,
) -> JobBoardSearchRequest:
    """Map a ``discovery_profiles`` row (JSON string columns tolerated) to the
    adapter's search request.

    - ``sites`` are filtered to the vendored board set (unknown names are
      dropped, never raised); an empty selection falls back to linkedin+indeed.
    - the country resolves through the catalogs derived from the vendored
      ``Country`` enum: ``indeed_country`` is JobSpy's canonical name
      (``usa``/``india``/``worldwide``) because the vendor re-parses it with
      ``Country.from_string``; ``country_name`` is the display name used in
      the Google search term.
    - ``posted_within_hours`` is exact; ``days`` is a ceiling compatibility
      hint only. The adapter sends the exact hours to ``hours_old``.
    """
    from src.workflow.search_profiles import compile_search_profile, normalize_search_profile

    norm = normalize_search_profile(profile)
    sites = [site for site in _decode_sites(norm.get("sites")) if site in jobspy_boards()]
    if not sites:
        sites = ["linkedin", "indeed"]

    entry = country_by_code(str(norm.get("country_code") or ""))
    if entry is None:
        wanted_name = str(norm.get("country_name") or "").strip().lower()
        entry = country_by_name(wanted_name)
    from src.etl.discovery.recency import exact_hours
    posted_hours = exact_hours(norm.get("posted_within_hours", 24))
    compiled = compile_search_profile(norm, provider="xray")
    search_query = str(compiled.get("search_query") or norm.get("role_query") or "").strip()
    jobspy_query = str(compile_search_profile(norm, provider="jobspy").get("search_query") or "").strip()

    return JobBoardSearchRequest(
        country_key=str(norm.get("country_code") or (entry["code"] if entry else "")),
        country_name=entry["display"] if entry else "",
        location=str(norm.get("location_text") or ""),
        indeed_country=entry["name"] if entry else "",
        role_keyword=str(norm.get("role_query") or "").strip(),
        days=max(1, (posted_hours + 23) // 24),
        posted_within_hours=posted_hours,
        sites=sites,
        results_wanted=max(1, int(results_wanted)),
        linkedin_fetch_description=False,
        country_terms=[],
        xray_sites=_decode_sites(norm.get("xray_sites")),
        search_query=search_query,
        provider_queries={
            "jobspy": jobspy_query,
            "brave": search_query,
            "serpapi-xray": search_query,
            "serpapi": {
                "google_jobs": str(norm.get("role_query") or norm.get("title") or "").strip(),
                "xray": search_query,
            },
        },
        is_remote=bool(norm.get("remote_only") or norm.get("mode") == "remote"),
        salary_min=norm.get("salary_min") or None,
        salary_max=norm.get("salary_max") or None,
        salary_currency=str(norm.get("salary_currency") or "").upper(),
        salary_type=str(norm.get("salary_type") or "").lower(),
        employment_types=[str(item).strip().lower() for item in norm.get("employment_types") or []],
        hard_filters=compiled.get("hard_filters") or {},
    )


class JobSpyDiscoveryProvider:
    """DiscoveryProvider adapter over the vendored JobSpy snapshot."""

    name = "jobspy"

    def __init__(
        self,
        *,
        scoring_config: dict | None = None,
        role_keywords: list[str] | None = None,
        scrape_jobs_func: Callable | None = None,
        reference: Any = None,
        detail_fetcher: Callable | None = None,
        detail_request_budget: int = 3,
    ) -> None:
        # Config defaults load lazily (config/scoring.yaml + roles.yaml) so the
        # provider can be constructed cheaply in tests without touching disk.
        self._scoring_config = scoring_config
        self._role_keywords = role_keywords
        self._scrape_jobs_func = scrape_jobs_func
        self._reference = reference
        self._detail_fetcher = detail_fetcher
        self._detail_request_budget = detail_request_budget
        self.skip_reason = ""

    def search(self, request: JobBoardSearchRequest) -> list[DiscoveryHit]:
        self.skip_reason = ""
        if not request.country_key or not request.indeed_country:
            self.skip_reason = "country unspecified; JobSpy requires an explicit search country"
            return []
        from src.etl.discovery.ledger import load_discovery_scoring

        scoring_config, role_keywords = load_discovery_scoring()
        adapter = VendoredJobSpyAdapter(
            scoring_config=self._scoring_config or scoring_config,
            role_keywords=self._role_keywords or role_keywords,
            scrape_jobs_func=self._scrape_jobs_func,
            reference=self._reference,
            detail_fetcher=self._detail_fetcher,
            detail_request_budget=self._detail_request_budget,
        )
        records=adapter.search(request)
        self.detail_events = adapter.detail_events
        errors=getattr(adapter,'site_errors',[])
        self.partial_error='Some selected JobSpy boards failed' if errors else ''
        if errors and len(errors)==len(request.sites):
            raise RuntimeError('All selected JobSpy boards failed')
        return hits_from_job_records(records, retrieved_at=request.as_of)


__all__ = ["JobSpyDiscoveryProvider", "build_jobspy_request", "DEFAULT_RESULTS_WANTED"]
