"""Brave Search API X-ray provider (stage-5 §2.2; fills the stage-2 stub).

``GET https://api.search.brave.com/res/v1/web/search`` with the query from the
shared composer (:func:`src.etl.discovery.xray.compose_xray_query` — same
string the Discovery preview renders), ``count=10`` and ``freshness`` per
Q5.2 (≤24h ``pd`` · ≤168h ``pw`` · else ``pm``).

Behavior contract (stage-5 §2.2/§3):
- fetcher injectable — tests pass recorded fixtures, never network;
- missing ``GCE_BRAVE_API_KEY`` → ``skip_reason = "no key"``, returns ``[]``,
  never raises;
- budget guard checked BEFORE the call (900/mo default, registry helper);
  exhausted → ``skip_reason = "budget exhausted (used/limit)"``, no fetch;
- a profile without X-ray chips cannot compose a ``site:`` query →
  ``skip_reason = "no xray sites"`` (burning the budget on a plain web
  search would not be an X-ray — see open question Q5.3);
- after a successful (metered) call usage is written back through
  ``discovery_settings.record_discovery_usage`` — best-effort, a failed
  counter write never discards fetched hits.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable

from src.etl.discovery.providers.base import (
    DiscoveryHit,
    default_json_fetcher,
    freshness_for_days,
)
from src.etl.discovery.xray import query_for_request
from src.etl.job_boards import JobBoardSearchRequest

BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
BRAVE_API_KEY_ENV = "GCE_BRAVE_API_KEY"
DEFAULT_COUNT = 10
logger = logging.getLogger(__name__)


def parse_web_results(payload: Any) -> list[DiscoveryHit]:
    """Brave ``web.results`` → hits (``source='brave-xray'``, stage-5 §2.2)."""
    if not isinstance(payload, dict):
        return []
    web = payload.get("web")
    results = web.get("results") if isinstance(web, dict) else None
    hits: list[DiscoveryHit] = []
    for result in results or []:
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "").strip()
        if not url:
            continue  # a hit without a URL can never dedupe or import
        hits.append(
            DiscoveryHit(
                title=str(result.get("title") or ""),
                company="",
                location="",
                listing_url=url,
                source="brave-xray",
                posted_age_hours=None,
            )
        )
    return hits


class BraveXrayProvider:
    name = "brave"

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
        # Set by search() when the provider deliberately did not run; the
        # runner records it as {"skipped": "<reason>"} in per_provider_json.
        self.skip_reason = ""

    def _key(self) -> str:
        if self._api_key is not None:
            return str(self._api_key).strip()
        return os.environ.get(BRAVE_API_KEY_ENV, "").strip()

    def _settings(self) -> dict[str, Any]:
        if self._settings_loader is not None:
            return dict(self._settings_loader())
        from src.workflow.discovery_settings import load_discovery_settings

        return dict(load_discovery_settings())

    def _record_usage(self) -> None:
        recorder = self._usage_recorder
        if recorder is None:
            from src.workflow.discovery_settings import record_discovery_usage

            recorder = record_discovery_usage
        try:
            recorder(self.name)
        except Exception:  # noqa: BLE001 - best-effort counter; never lose hits
            pass

    def search(
        self, request: JobBoardSearchRequest, *, before_dispatch: Callable[[], None] | None = None,
    ) -> list[DiscoveryHit]:
        self.skip_reason = ""
        key = self._key()
        if not key:
            self.skip_reason = "no key"
            return []

        from src.etl.discovery import registry

        allowed, reason = registry.budget_allows(self.name, self._settings())
        if not allowed:
            self.skip_reason = reason
            return []

        sites = list(getattr(request, "xray_sites", None) or [])
        if not sites:
            self.skip_reason = "no xray sites"
            return []

        query = query_for_request(request)
        from src.etl.discovery.recency import provider_precision
        freshness_params = provider_precision('brave', request.effective_hours)['request_parameters']
        def fetch():
            logger.info("Brave X-ray request q=%s count=%d freshness=%s", query, DEFAULT_COUNT, freshness_params.get("freshness", "none"))
            try:
                return self._fetch(BRAVE_SEARCH_URL,params={"q":query,"count":DEFAULT_COUNT,**freshness_params},
                                   headers={"X-Subscription-Token":key,"Accept":"application/json"})
            except Exception as exc:
                from src.etl.discovery.providers.base import scrub_secret
                raise RuntimeError('brave request failed: '+scrub_secret(exc,key)) from None
        if self._settings_loader is None and self._usage_recorder is None:
            from src.etl.discovery.budget import metered_call
            dispatch = {"before_send": before_dispatch} if before_dispatch is not None else {}
            payload, self.skip_reason = metered_call(self.name, fetch, **dispatch)
        else:
            # Explicit injected accounting owns the isolated test/custom ledger.
            if before_dispatch is not None:
                before_dispatch()
            payload=fetch();self._record_usage()
        return parse_web_results(payload)


__all__ = ["BraveXrayProvider", "BRAVE_SEARCH_URL", "parse_web_results"]
