"""SerpApi Google Jobs + web X-ray provider (stage-5 §2.3; fills the stub).

Two engines behind one metered budget (200/mo default):

- ``engine=google_jobs`` — structured results (title/company/location/via/
  apply links) → ``source='serpapi-google-jobs'``; ``apply_options[0].link``
  is preferred as ``apply_url_hint`` (and as ``listing_url`` when present,
  falling back to ``share_link``).
- ``engine=google`` — the ``site:`` X-ray from the shared composer
  (:func:`src.etl.discovery.xray.compose_xray_query``) → ``source='serpapi-xray'``
  with ``tbs=qdr:*`` freshness per Q5.2 (≤24h ``qdr:d`` · ≤168h ``qdr:w`` ·
  else ``qdr:m``). Only issued when the profile has X-ray chips.

Key hygiene (stage-5 §2.3): ``GCE_SERPAPI_KEY`` rides in the query string, so
every exception message is scrubbed through :func:`scrub_secret` before it
can surface — the key is never logged, never echoed in payloads. Missing key
→ ``skip_reason = "no key"``, returns ``[]``, never raises.

Budget guard runs BEFORE each metered call (``registry.budget_allows``);
usage is written back per successful call via ``record_discovery_usage``.
If the budget expires between the two engine calls, the first engine's hits
are returned as-is (the run keeps partial results; no skip marker).
"""

from __future__ import annotations

import os
from typing import Any, Callable

from src.etl.discovery.providers.base import (
    DiscoveryHit,
    default_json_fetcher,
    freshness_for_days,
    scrub_secret,
)
from src.etl.discovery.xray import query_for_request
from src.etl.job_boards import JobBoardSearchRequest

SERPAPI_SEARCH_URL = "https://serpapi.com/search.json"
SERPAPI_API_KEY_ENV = "GCE_SERPAPI_KEY"


def parse_jobs_results(payload: Any) -> list[DiscoveryHit]:
    """``jobs_results`` → hits (``source='serpapi-google-jobs'``)."""
    if not isinstance(payload, dict):
        return []
    jobs = payload.get("jobs_results")
    hits: list[DiscoveryHit] = []
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        apply_hint = ""
        options = job.get("apply_options")
        if isinstance(options, list) and options:
            first = options[0]
            if isinstance(first, dict):
                apply_hint = str(first.get("link") or "").strip()
        listing_url = apply_hint or str(job.get("share_link") or "").strip()
        if not listing_url:
            continue  # nothing to dedupe or import without a URL
        hits.append(
            DiscoveryHit(
                title=str(job.get("title") or ""),
                company=str(job.get("company_name") or ""),
                location=str(job.get("location") or ""),
                listing_url=listing_url,
                source="serpapi-google-jobs",
                posted_age_hours=None,  # spec mapping keeps age out; scoring treats as unknown
                apply_url_hint=apply_hint,
            )
        )
    return hits


def parse_organic_results(payload: Any) -> list[DiscoveryHit]:
    """``organic_results`` (web X-ray) → hits (``source='serpapi-xray'``)."""
    if not isinstance(payload, dict):
        return []
    results = payload.get("organic_results")
    hits: list[DiscoveryHit] = []
    for result in results or []:
        if not isinstance(result, dict):
            continue
        url = str(result.get("link") or "").strip()
        if not url:
            continue
        hits.append(
            DiscoveryHit(
                title=str(result.get("title") or ""),
                company="",
                location="",
                listing_url=url,
                source="serpapi-xray",
                posted_age_hours=None,
            )
        )
    return hits


class SerpApiProvider:
    name = "serpapi"

    def __init__(
        self,
        *,
        fetcher: Callable[..., Any] | None = None,
        settings_loader: Callable[[], dict[str, Any]] | None = None,
        usage_recorder: Callable[[str], Any] | None = None,
        api_key: str | None = None,
    ) -> None:
        self._fetch = fetcher or default_json_fetcher
        self._settings_loader = settings_loader
        self._usage_recorder = usage_recorder
        self._api_key = api_key
        # See brave_p: the runner turns this into {"skipped": "<reason>"}.
        self.skip_reason = ""

    def _key(self) -> str:
        if self._api_key is not None:
            return str(self._api_key).strip()
        return os.environ.get(SERPAPI_API_KEY_ENV, "").strip()

    def _settings(self) -> dict[str, Any]:
        if self._settings_loader is not None:
            return dict(self._settings_loader())
        from src.workflow.discovery_settings import load_discovery_settings

        return dict(load_discovery_settings())

    def _record_usage(self) -> None:
        if self._settings_loader is None and self._usage_recorder is None:
            return  # Production calls already commit their atomic reservation.
        recorder = self._usage_recorder
        if recorder is None:
            from src.workflow.discovery_settings import record_discovery_usage

            recorder = record_discovery_usage
        try:
            recorder(self.name)
        except Exception:  # noqa: BLE001 - best-effort counter; never lose hits
            pass

    def _call(self, params: dict[str, Any], key: str, *, before_dispatch: Callable[[], None] | None = None) -> Any:
        """One metered request; transport/API errors surface scrubbed (§2.3)."""
        from src.workflow.discovery_occurrences import ScheduledClaimLost

        sent = dict(params)
        sent["api_key"] = key
        def fetch():
            payload=self._fetch(SERPAPI_SEARCH_URL,params=sent,headers={"Accept":"application/json"})
            if isinstance(payload,dict) and payload.get('error'):
                raise RuntimeError('serpapi error: '+scrub_secret(payload['error'],key))
            return payload
        try:
            if self._settings_loader is None and self._usage_recorder is None:
                from src.etl.discovery.budget import metered_call
                dispatch = {"before_send": before_dispatch} if before_dispatch is not None else {}
                payload, self.skip_reason = metered_call(self.name, fetch, **dispatch)
            else:
                if before_dispatch is not None:
                    before_dispatch()
                payload = fetch()
        except ScheduledClaimLost:
            raise
        except Exception as exc:  # noqa: BLE001 - re-raised scrubbed below
            engine = str(params.get("engine") or "search")
            raise RuntimeError(f"serpapi {engine} request failed: {scrub_secret(exc, key)}") from None
        if isinstance(payload, dict) and payload.get("error"):
            raise RuntimeError(f"serpapi error: {scrub_secret(payload['error'], key)}")
        return payload

    def search(
        self, request: JobBoardSearchRequest, *, before_dispatch: Callable[[], None] | None = None,
    ) -> list[DiscoveryHit]:
        from src.etl.discovery import registry

        self.skip_reason = ""
        self.partial_error = ''
        key = self._key()
        if not key:
            self.skip_reason = "no key"
            return []

        settings = self._settings()
        allowed, reason = registry.budget_allows(self.name, settings)
        if not allowed:
            self.skip_reason = reason
            return []

        hits: list[DiscoveryHit] = []

        # Engine 1 — structured Google Jobs (primary, needs no site: chips).
        jobs_params: dict[str, Any] = {
            "engine": "google_jobs",
            "q": (request.provider_queries.get("serpapi") or {}).get("google_jobs") or str(request.role_keyword or "").strip(),
        }
        location = str(request.location or "").strip()
        if location:
            jobs_params["location"] = location
        hits.extend(parse_jobs_results(self._call(jobs_params, key, before_dispatch=before_dispatch)))
        self._record_usage()  # metered call succeeded → count it (§2.4)

        # Engine 2 — site: X-ray, only when the profile has builder chips and
        # the budget still allows another metered call (§2.4 guard before call).
        sites = list(getattr(request, "xray_sites", None) or [])
        if sites:
            # fresh settings read: engine 1 just consumed a credit, so the
            # guard must see the write-back (injected loaders in tests mutate).
            allowed, _reason = registry.budget_allows(self.name, self._settings())
            if allowed:
                from src.etl.discovery.recency import provider_precision
                google_tbs = provider_precision('serpapi-xray', request.effective_hours)['request_parameters']['tbs']
                query = query_for_request(request)
                try:
                    hits.extend(parse_organic_results(self._call({"engine": "google", "q": query, "tbs": google_tbs}, key, before_dispatch=before_dispatch)))
                    self._record_usage()
                except RuntimeError as exc:
                    if not hits:raise
                    self.partial_error=str(exc)
            # else: budget just expired — keep the google_jobs hits, no marker
            # (the provider DID run; counts above must survive).
        return hits


__all__ = ["SerpApiProvider", "SERPAPI_SEARCH_URL", "parse_jobs_results", "parse_organic_results"]
