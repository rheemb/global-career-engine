"""Discovery runner (stage-2 §2.7, plan doc 04 §2.4/2.7).

``run_discovery`` executes the provider chain per profile, merges hits into
the seen-ledger, and records the full lifecycle in ``discovery_runs``. It is
ETL — never a workflow command — so it is called directly by the Stage 6
scheduler and the Stage 4 "Search now" endpoint. All network is behind
injectables (``scrape_jobs_func`` / ``fetcher``); tests run fully offline.
"""

from __future__ import annotations

import time
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any, Callable

from src.etl.discovery import ledger, registry
from src.etl.discovery.providers.jobspy_p import build_jobspy_request
from src.workflow.discovery_settings import DEFAULTS, load_discovery_settings


def _country_for_profile(profile: dict[str, Any]) -> str:
    from src.workflow.search_profiles import normalize_search_profile

    normalized = normalize_search_profile(profile)
    code = str(normalized.get("country_code") or "").strip().upper()
    if code:
        return code
    from src.etl.discovery.catalogs import country_by_name

    entry = country_by_name(str(normalized.get("country_name") or normalized.get("country") or ""))
    return str(entry["code"]) if entry else ""


def run_discovery(
    profiles: list[dict[str, Any]],
    trigger: str,
    store: Any,
    *,
    mode: str | None = None,
    providers_cfg: dict[str, Any] | None = None,
    scrape_jobs_func: Callable | None = None,
    fetcher: Callable[[str], str | None] | None = None,
    provider_overrides: dict[str, Callable[[Any], list]] | None = None,
    threshold: int | None = None,
    as_of: datetime | str | None = None,
    request_id: str | None = None,
    destination_resolver: Callable | None = None,
    scheduled_owner: str = "",
) -> dict[str, Any]:
    """Run the chain over ``profiles``; returns the summary payload.

    ``provider_overrides`` lets tests inject fake providers per name
    (``fake -> callable(request) -> list[DiscoveryHit]``) while everything
    else — settings, request mapping, merge semantics, run bookkeeping —
    stays production code.
    """
    from src.etl.discovery.recency import utc_anchor, provider_precision
    anchor = utc_anchor(as_of).isoformat()
    settings = dict(load_discovery_settings())
    eff_mode = str(mode or settings.get("mode") or "free").strip().lower()
    prov_cfg = providers_cfg if providers_cfg is not None else settings.get("providers")
    # stage-7 §2.4: a valid threshold of 0 must not be falsy-coerced to 60.
    _raw_threshold = settings.get("score_threshold")
    threshold = int(threshold if threshold is not None else (DEFAULTS["score_threshold"] if _raw_threshold is None else _raw_threshold))
    results_wanted = int(settings.get("results_wanted") or 60)  # Q2.2

    from src.etl.discovery.scopes import checkpoint_run, claim_run, finish_run, criteria_revision
    from src.etl.discovery.providers.brave_p import BraveXrayProvider
    from src.etl.discovery.providers.official_feeds import OfficialFeedProvider
    from src.etl.discovery.providers.serpapi_p import SerpApiProvider
    from src.workflow.search_profiles import QUERY_VERSION
    from src.workflow.discovery_occurrences import ScheduledClaimLost, scheduled_write

    scheduled_claim = (request_id, scheduled_owner) if request_id and scheduled_owner else None
    run,claimed = claim_run(
        store, profiles, trigger, eff_mode, registry.provider_chain(eff_mode, prov_cfg), anchor,
        request_id, scheduled_owner=scheduled_owner,
    )
    if not claimed:
        import json
        return {**json.loads(run['result_json']),'run_id':run['run_id'],'status':run['status'],'replayed':True}
    run_id = run["run_id"]

    def check_owner() -> None:
        with scheduled_write(store, scheduled_claim):
            pass

    def checkpoint(kind: str, evidence: dict[str, Any]) -> None:
        with scheduled_write(store, scheduled_claim) as current:
            checkpoint_run(current, run_id, kind, evidence)

    per_provider: dict[str, Any] = {}
    totals = {"found": 0, "new": 0, "skipped": 0, "merged_duplicates": 0, "delta_filtered": 0,
              'age_verified':0,'age_unverified':0,'stale_filtered':0}
    requests = []
    cost_est = 0.0

    # one shared cache + delta set for the whole run (Q2.5)
    canonical_cache: dict[str, str] = {}
    delta_seen: set[str] = set()

    chain_names = registry.provider_chain(eff_mode, prov_cfg)
    overrides = provider_overrides or {}
    providers: dict[str, Any] = {}
    for name in chain_names:
        if name in overrides:
            providers[name] = _OverrideProvider(name, overrides[name])
        else:
            built = registry.build_providers([name], scrape_jobs_func=scrape_jobs_func)
            if built:
                providers[name] = built[0]

    try:
        for profile in profiles:
            if not bool(profile.get("enabled", True)):
                continue
            request = replace(build_jobspy_request(profile, results_wanted=results_wanted), as_of=anchor)
            revision = criteria_revision(profile)
            snapshot = {
                'profile_id':str(profile.get('profile_id') or ''),
                'criteria':dict(profile),
                'criteria_revision':revision,
                'query_version':QUERY_VERSION,
                'query':request.search_query,
                'provider_queries':dict(request.provider_queries),
                'request':asdict(request),
            }
            requests.append(snapshot)
            country = _country_for_profile(profile)
            # Hybrid dedupe is per saved search, never across independent searches.
            delta_seen = set()
            for name in chain_names:
                provider = providers.get(name)
                if provider is None:
                    continue
                started = time.perf_counter()
                entry: dict[str, Any] = {}
                entry['query_version'] = QUERY_VERSION
                entry['query'] = request.provider_queries.get(name, request.search_query)
                entry['capabilities'] = registry.provider_capabilities(name, profile)
                streamed_pages = scheduled_claim is not None and isinstance(provider, OfficialFeedProvider)
                try:
                    check_owner()

                    def merge_hits(hits):
                        return ledger.merge_hits(
                            hits,
                            store=store,
                            profile_id=str(profile.get("profile_id") or ""),
                            run_id=run_id,
                            country=country,
                            threshold=threshold,
                            fetcher=fetcher,
                            canonical_cache=canonical_cache,
                            delta_seen=delta_seen,
                            delta_only=(eff_mode == "hybrid" and name in registry.DELTA_ONLY_IN_HYBRID),
                            as_of=anchor,
                            posted_within_hours=request.effective_hours,
                            criteria_revision=revision,
                            destination_resolver=destination_resolver,
                            profile=profile,
                            scheduled_claim=scheduled_claim,
                        )
                    if streamed_pages:
                        def checkpoint_page(evidence, page_hits):
                            merged = merge_hits(page_hits)
                            checkpoint("page_checkpoints", {
                                "profile_id": snapshot["profile_id"],
                                "criteria_revision": revision,
                                "provider": name,
                                "watchlist_digest": provider.watchlist_digest,
                                "counts": merged,
                                **evidence,
                            })
                            for key, value in merged.items():
                                entry[key] = _accumulate(entry.get(key), value)

                        hits = provider.search(request, checkpoint_page=checkpoint_page, before_dispatch=check_owner)
                    elif scheduled_claim is not None and isinstance(provider, (BraveXrayProvider, SerpApiProvider)):
                        hits = provider.search(request, before_dispatch=check_owner)
                    else:
                        hits = provider.search(request)
                    marker = str(getattr(provider, "skip_reason", "") or "")
                    coverage = getattr(provider, "coverage", None)
                    completed_pages = bool(coverage and coverage.get("pages"))
                    if marker and not hits and not completed_pages:
                        entry["skipped"] = marker
                    elif not streamed_pages:
                        entry.update(merge_hits(hits))
                    if coverage:
                        entry["coverage"] = coverage
                    partial_error = getattr(provider, "partial_error", "")
                    if partial_error or (completed_pages and coverage and not coverage.get("complete")):
                        entry["partial_error"] = partial_error or marker or "incomplete feed coverage"
                except ScheduledClaimLost:
                    raise
                except Exception as exc:  # noqa: BLE001 - fail isolation (04 §2)
                    entry["error"] = f"{type(exc).__name__}: {exc}"
                entry["elapsed_s"] = round(time.perf_counter() - started, 2)
                prior = per_provider.get(name) or {"found": 0, "new": 0, "skipped": 0, "merged_duplicates": 0}
                for counter,condition in [('successful_calls',not entry.get('error') and not isinstance(entry.get('skipped'),str)),('failed_calls',bool(entry.get('error'))),('blocked_calls',isinstance(entry.get('skipped'),str))]:
                    prior[counter]=int(prior.get(counter,0))+int(condition)
                for key in totals:
                    prior[key] = _accumulate(prior.get(key), entry.get(key))
                if entry.get("error"):
                    prior["error"] = entry["error"]
                if entry.get('partial_error'):prior['partial_error']=entry['partial_error']
                coverage = entry.get('coverage')
                if isinstance(coverage, dict):
                    aggregate = prior.setdefault('coverage', {'complete': True, 'pages': 0, 'items': 0, 'profiles': []})
                    aggregate['complete'] = bool(aggregate.get('complete', True) and coverage.get('complete', False))
                    aggregate['pages'] = int(aggregate.get('pages', 0)) + int(coverage.get('pages', 0))
                    aggregate['items'] = int(aggregate.get('items', 0)) + int(coverage.get('items', 0))
                    aggregate['profiles'].append({
                        'profile_id': str(profile.get('profile_id') or ''),
                        'complete': bool(coverage.get('complete', False)),
                        'pages': int(coverage.get('pages', 0)),
                        'items': int(coverage.get('items', 0)),
                        'boards': list(coverage.get('boards') or []),
                    })
                if entry.get("error"):
                    provider_status = "failed"
                elif isinstance(entry.get("skipped"), str):
                    provider_status = "blocked"
                elif entry.get("partial_error") or (coverage and not coverage.get("complete")):
                    provider_status = "partial"
                else:
                    provider_status = "completed"
                if scheduled_claim:
                    checkpoint("provider_checkpoints", {
                        "profile_id": snapshot["profile_id"],
                        "criteria_revision": revision,
                        "provider": name,
                        "outcome": provider_status,
                        "found": int(entry.get("found") or 0),
                        "coverage": coverage,
                        "watchlist_digest": getattr(provider, "watchlist_digest", ""),
                    })
                provider_snapshot = {
                    **snapshot,
                    "outcome": provider_status,
                    "watchlist_digest": getattr(provider, "watchlist_digest", ""),
                    'provider': name,
                    'provider_query': entry['query'],
                    'capabilities': entry['capabilities'],
                }
                prior.setdefault('requests', []).append(provider_snapshot)
                provider_queries = [item['provider_query'] for item in prior['requests']]
                if all(query == provider_queries[0] for query in provider_queries):
                    prior['query'] = provider_queries[0]
                else:
                    prior.pop('query', None)
                provider_capabilities = [item['capabilities'] for item in prior['requests']]
                if all(capability == provider_capabilities[0] for capability in provider_capabilities):
                    prior['capabilities'] = provider_capabilities[0]
                else:
                    prior.pop('capabilities', None)
                prior['precision'] = provider_precision(name, request.effective_hours)
                prior["elapsed_s"] = round(float(prior.get("elapsed_s") or 0) + entry.get("elapsed_s", 0), 2)
                per_provider[name] = prior
    except ScheduledClaimLost:
        return {"run_id": run_id, "status": "interrupted"}
    except Exception:
        try:
            with scheduled_write(store, scheduled_claim) as current:
                current.finish_discovery_run(run_id, per_provider=per_provider, error="discovery run interrupted")
        except ScheduledClaimLost:
            return {"run_id": run_id, "status": "interrupted"}
        raise

    for key in totals:
        totals[key] = sum(_as_int((pp or {}).get(key)) for pp in per_provider.values())
    try:
        with scheduled_write(store, scheduled_claim) as current:
            summary = current.finish_discovery_run(
                run_id,
                found=totals["found"],
                new=totals["new"],
                skipped=totals["skipped"],
                merged_duplicates=totals["merged_duplicates"],
                per_provider=per_provider,
                cost_est=cost_est,
            )
            return finish_run(current, {
                "run_id": run_id,
                "mode": eff_mode,
                "trigger": trigger,
                "found": totals["found"],
                "new": totals["new"],
                "skipped": totals["skipped"],
                "merged_duplicates": totals["merged_duplicates"],
                "delta_filtered": totals["delta_filtered"],
                "per_provider": per_provider,
                "cost_est": cost_est,
                "error": (summary or {}).get("error", ""),
                "as_of": anchor,
                "requests": requests,
                "age_verified": totals["age_verified"],
                "age_unverified": totals["age_unverified"],
                "stale_filtered": totals["stale_filtered"],
            })
    except ScheduledClaimLost:
        return {"run_id": run_id, "status": "interrupted"}


class _OverrideProvider:
    """Test double wrapper keeping the DiscoveryProvider shape."""

    def __init__(self, name: str, fn: Callable[[Any], list]) -> None:
        self.name = name
        self._fn = fn
        self.coverage = getattr(fn, "coverage", {})
        self.partial_error = getattr(fn, "partial_error", "")

    def search(self, request: Any) -> list:
        return self._fn(request)


def _accumulate(current: Any, incoming: Any) -> Any:
    """Sum per-provider counts across profiles; a provider-level skip marker
    (string, e.g. ``"no key"``) wins over the numeric ``skipped`` count so
    ``per_provider_json`` keeps the reason (stage-5 §2.2)."""
    if isinstance(incoming, str) and incoming:
        return incoming
    if isinstance(current, str) and current:
        return current
    return _as_int(current) + _as_int(incoming)


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0  # skip markers are not counts; totals stay numeric


__all__ = ["run_discovery"]
