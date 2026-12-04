"""Provider chain registry (stage-2 §2.6, plan doc 04 §2).

Order per mode:
- ``free``   → [jobspy, brave]
- ``paid``   → [serpapi]
- ``hybrid`` → [jobspy, serpapi (delta-only), brave]

Disabled providers are filtered by the settings toggle map. Each provider call
is isolated: a raising provider is recorded in the run's ``per_provider``
payload and the chain continues. Budget guards (``budget_allows``) read the
``discovery.usage`` / ``discovery.budgets`` counters before each metered call;
the providers write usage back through ``discovery_settings``
``record_discovery_usage`` (stage 5).
"""

from __future__ import annotations

from typing import Any, Callable

MODE_CHAINS: dict[str, list[str]] = {
    "free": ["jobspy", "brave"],
    "paid": ["serpapi"],
    "hybrid": ["jobspy", "serpapi", "brave"],
}

# Providers whose hits are delta-filtered in hybrid mode (paid runs after the
# free tier; only URLs unseen this run reach the ledger).
DELTA_ONLY_IN_HYBRID = {"serpapi"}


def provider_chain(mode: str, providers_cfg: dict[str, Any] | None = None) -> list[str]:
    """Enabled provider names in execution order for ``mode``."""
    chain = MODE_CHAINS.get(str(mode or "free").strip().lower(), MODE_CHAINS["free"])
    cfg = providers_cfg or {}
    enabled = [name for name in chain if bool(cfg.get(name, True))]
    # Official board feeds run only when the owner enabled the provider and
    # explicitly registered at least one board. They are not added to every
    # search implicitly.
    from src.workflow.discovery_settings import load_discovery_settings
    settings = load_discovery_settings()
    boards = settings.get("employer_watchlists") or []
    for name in ("greenhouse", "lever", "ashby"):
        if bool(cfg.get(name, settings.get("providers", {}).get(name, False))) and any(
            isinstance(row, dict) and row.get("provider") == name and row.get("enabled") is True
            for row in boards
        ):
            enabled.append(name)
    return enabled


def build_providers(names: list[str], *, scrape_jobs_func: Callable | None = None) -> list[Any]:
    """Instantiate providers by name (unknown names are skipped)."""
    from src.etl.discovery.providers.brave_p import BraveXrayProvider
    from src.etl.discovery.providers.jobspy_p import JobSpyDiscoveryProvider
    from src.etl.discovery.providers.serpapi_p import SerpApiProvider
    from src.etl.discovery.providers.official_feeds import greenhouse_provider, lever_provider, ashby_provider

    builders: dict[str, Callable[[], Any]] = {
        "jobspy": lambda: JobSpyDiscoveryProvider(scrape_jobs_func=scrape_jobs_func),
        "brave": BraveXrayProvider,
        "serpapi": SerpApiProvider,
        "greenhouse": greenhouse_provider,
        "lever": lever_provider,
        "ashby": ashby_provider,
    }
    return [builders[name]() for name in names if name in builders]


def provider_capabilities(name: str, profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Disclose query scope separately from downstream eligibility guarantees."""
    from src.workflow.search_profiles import active_hard_filters, normalize_search_profile

    normalized = normalize_search_profile(profile)
    if name == "jobspy":
        query_fields = ["primary title", "skills", "country market", "location", "recency"]
        query_kind = "JobSpy search term and source parameters"
    elif name == "brave":
        query_fields = ["compiled X-ray Boolean query", "recency"]
        query_kind = "compiled web search query"
    elif name == "serpapi":
        query_fields = ["Google Jobs title/location", "compiled X-ray Boolean query", "recency"]
        query_kind = "Google Jobs and compiled web search queries"
    elif name in {"greenhouse", "lever", "ashby"}:
        query_fields = ["registered employer board"]
        query_kind = "public employer board feed"
    else:
        query_fields = []
        query_kind = "unknown provider"
    downstream = [key for key, enabled in active_hard_filters(profile).items() if enabled]
    return {
        "query_kind": query_kind,
        "query_fields": query_fields,
        "provider_hard_filter_guarantees": [],
        "downstream_hard_filters": downstream,
        "query_only_fields": [key for key in ("skills", "seniority", "experience", "sector", "employment_types") if normalized.get(key)],
        "candidate_evidence_required": True,
    }


def usage_entry(settings: dict[str, Any], provider: str) -> dict[str, Any]:
    """Month-aware usage view: ``{"month": str, "count": int}``.

    A stored ``count`` from a previous month reads as 0 (the window rolled
    over even before the next write-back). A missing ``month`` keeps the raw
    count so hand-edited counters still work.
    """
    from src.workflow.discovery_settings import current_usage_month

    usage = settings.get("usage") if isinstance(settings.get("usage"), dict) else {}
    raw = usage.get(provider)
    entry = raw if isinstance(raw, dict) else {}
    month = str(entry.get("month") or "")
    try:
        count = int(entry.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if month and month != current_usage_month():
        count = 0
    return {"month": month, "count": max(0, count)}


def budget_allows(provider: str, settings: dict[str, Any]) -> tuple[bool, str]:
    """Pre-call budget guard (stage-5 §2.4): ``(allowed, skip_reason)``.

    Budgets come from ``discovery.budgets.<provider>_monthly`` (defaults
    900 brave / 200 serpapi). A budget of 0 disables the provider —
    ``used >= budget`` is exhausted at 0 used.
    """
    budgets = settings.get("budgets") if isinstance(settings.get("budgets"), dict) else {}
    try:
        limit = int(budgets.get(f"{provider}_monthly") or 0)
    except (TypeError, ValueError):
        limit = 0
    used = usage_entry(settings, provider)["count"]
    from src.workflow.discovery_settings import current_usage_month
    used += sum(r.get('provider')==provider and r.get('month')==current_usage_month() and r.get('status') in {'reserved','uncertain'} for r in (settings.get('reservations') or {}).values())
    if used >= limit:
        return False, f"budget exhausted ({used}/{limit})"
    return True, ""


def budget_snapshot(settings: dict[str, Any]) -> dict[str, Any]:
    """Budget/usage view for the run log (month-aware via usage_entry)."""
    budgets = settings.get("budgets") or {}
    providers = ("brave", "serpapi", "greenhouse", "lever", "ashby")
    return {name: {"budget": int(budgets.get(f"{name}_monthly") or 0),
                   "used": usage_entry(settings, name)["count"]}
            for name in providers}


__all__ = [
    "MODE_CHAINS",
    "DELTA_ONLY_IN_HYBRID",
    "provider_chain",
    "build_providers",
    "provider_capabilities",
    "budget_snapshot",
    "usage_entry",
    "budget_allows",
]
