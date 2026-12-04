"""Seen-ledger merge (stage-2 §2.5, plan doc 04 §2.3).

Responsibilities:
- resolve every hit to its canonical apply URL (shared per-run cache so each
  URL is resolved at most once per run — Q2.3);
- score hits through the existing :func:`src.etl.scoring.score_job` with the
  operator's ``config/scoring.yaml`` + ``config/roles.yaml`` (safe fallbacks
  so tests never touch disk);
- merge into the durable ledger via ``WorkflowStore.upsert_discovery_job``
  (the store unions sources / listing-URLs and keeps the max score); only
  NEW rows get a verdict (`new` vs `skipped` at ``discovery.score_threshold``);
- hybrid delta counts suppress repeat opportunities from the new-result count
  while retaining the source observation and its proof history.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable

import yaml

from src.etl.discovery.canonical import resolve_canonical_apply_url
from src.etl.discovery.providers.base import DiscoveryHit
from src.etl.models import JobRecord
from src.etl.scoring import score_job
from src.paths import PROJECT_ROOT

_FALLBACK_SCORING = {
    "scores": {
        "job_board_7d": 25,
        "job_board_30d": 15,
        "visa_sponsorship_phrase": 30,
        "relocation_phrase": 25,
        "work_permit_phrase": 20,
        "high_demand_role": 15,
        "search_result_7d": 20,
        "search_result_30d": 10,
        "staffing_penalty": -40,
        "unknown_date_penalty": -30,
        "missing_apply_link_penalty": -20,
    },
    "priority": {"high": 80, "good": 50, "possible": 30},
}
_FALLBACK_ROLES = ["data engineer", "analytics engineer"]


def _load_yaml(path: Path) -> dict:
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001 - config drift must not kill a run
        return {}
    return payload if isinstance(payload, dict) else {}


def load_discovery_scoring() -> tuple[dict, list[str]]:
    """`(scoring_config, role_keywords)` from config/, with safe fallbacks."""
    scoring = _load_yaml(PROJECT_ROOT / "config" / "scoring.yaml")
    if "scores" not in scoring:
        scoring = _FALLBACK_SCORING
    roles = _load_yaml(PROJECT_ROOT / "config" / "roles.yaml")
    keywords = []
    roles_block = roles.get("roles")
    if isinstance(roles_block, dict):
        raw = roles_block.get("keywords")
        if isinstance(raw, list):
            keywords = [str(k).strip() for k in raw if str(k).strip()]
    return scoring, keywords or _FALLBACK_ROLES


def _freshness_for(posted_age_hours: int | None) -> str:
    if posted_age_hours is None:
        return "unknown"
    if posted_age_hours <= 7 * 24:
        return "fresh_7d"
    if posted_age_hours <= 30 * 24:
        return "fresh_30d"
    return "older"


def _score_hit(
    hit: DiscoveryHit,
    *,
    scoring_config: dict,
    role_keywords: list[str],
    country: str,
) -> float:
    record = JobRecord(
        job_id="disc:" + hashlib.sha1(str(hit.listing_url).encode("utf-8")).hexdigest()[:16],
        country=(country or "Unknown"),
        company_name=hit.company.strip() or "Unknown company",
        job_title=hit.title.strip() or "Untitled role",
        location=hit.location,
        freshness=_freshness_for(hit.posted_age_hours),
        apply_url=hit.apply_url_hint or hit.listing_url,
        source_url=hit.listing_url,
        source_type="job_board",  # discovery scoring bucket (scoring.score_source)
        source_provider="discovery",
        source_site=hit.source,
    )
    score_job(record, role_keywords, scoring_config)
    return float(record.scores.total_score)


def merge_hits(
    hits: list[DiscoveryHit],
    *,
    store: Any,
    profile_id: str,
    run_id: str,
    country: str = "",
    scoring_config: dict | None = None,
    role_keywords: list[str] | None = None,
    threshold: int | None = None,
    fetcher: Callable[[str], str | None] | None = None,
    canonical_cache: dict[str, str] | None = None,
    delta_seen: set[str] | None = None,
    delta_only: bool = False,
    as_of: str = '',
    posted_within_hours: int | None = None,
    criteria_revision: str = '',
    destination_resolver: Callable | None = None,
    profile: dict[str, Any] | None = None,
    scheduled_claim: tuple[str, str] | None = None,
) -> dict[str, int]:
    """Merge a provider batch into the ledger; returns per-provider counts.

    ``canonical_cache`` and ``delta_seen`` are shared across providers of one
    run (pass the same objects from the runner). Delta counts use persisted
    opportunity identity and retain every sighting.
    """
    from src.workflow.discovery_settings import DEFAULTS, load_discovery_settings
    from src.workflow.discovery_occurrences import scheduled_write

    # An omitted revision belongs to the original run, never to whatever
    # profile happens to be saved when a delayed/legacy hit is ingested.
    if not criteria_revision and profile is None and run_id:
        import json
        from src.etl.discovery.scopes import criteria_revision as revision_for_profile

        with store._read() as conn:
            captured = conn.execute('SELECT requests_json FROM discovery_search_runs WHERE run_id=?',
                                    (run_id,)).fetchone()
        if captured:
            snapshots = json.loads(captured['requests_json'])
            original = next((item for item in snapshots if str(item.get('profile_id') or '') == profile_id), None)
            if original:
                profile = original.get('criteria', original)
                criteria_revision = original.get('criteria_revision') or revision_for_profile(profile)

    if scoring_config is None or role_keywords is None:
        loaded_config, loaded_roles = load_discovery_scoring()
        scoring_config = scoring_config or loaded_config
        role_keywords = role_keywords or loaded_roles
    if threshold is None:
        # stage-7 §2.4: honor any validator-legal value — `or 60` silently
        # turned a valid operator threshold of 0 into 60 (and disagreed
        # with DEFAULTS, which is 50).
        raw_threshold = load_discovery_settings().get("score_threshold")
        threshold = int(DEFAULTS["score_threshold"] if raw_threshold is None else raw_threshold)

    cache = canonical_cache if canonical_cache is not None else {}
    seen = delta_seen if delta_seen is not None else set()
    counts = {"found": len(hits), "new": 0, "skipped": 0, "merged_duplicates": 0, "delta_filtered": 0,
              'age_verified':0,'age_unverified':0,'stale_filtered':0}

    for hit in hits:
        listing = str(hit.listing_url or "").strip()
        if not listing:
            continue
        evidence = {}
        if posted_within_hours is not None:
            from src.etl.discovery.recency import assess_timestamp
            evidence = assess_timestamp(hit.posted_at, precision=hit.timestamp_precision,
                                        source=hit.timestamp_source, as_of=as_of, hours=posted_within_hours)
            evidence['retrieved_at'] = hit.retrieved_at or as_of
            if evidence['age_status'] == 'stale':
                counts['stale_filtered'] += 1
                continue
            counts['age_verified' if evidence['age_status']=='verified' else 'age_unverified'] += 1

        if listing in cache:
            canonical = cache[listing]
        else:
            canonical = resolve_canonical_apply_url(listing, hit.apply_url_hint, fetcher=fetcher)
            cache[listing] = canonical

        # The canonical string remains a compatibility navigation key, never
        # destination authority. Preserve full raw sightings outside capped meta.
        from datetime import datetime, timezone
        from src.etl.opportunity_identity import source_sighting
        from src.etl.discovery.resolution import DestinationResolver, ResolutionResult, validate_resolution
        observation = source_sighting(provider=hit.provider or hit.source, provider_id=hit.provider_id,
            source_url=listing, job_url=hit.job_url or listing, job_url_direct=hit.job_url_direct,
            jd_refs=hit.jd_refs, country=country or None,
            observed_at=datetime.fromisoformat(as_of.replace('Z', '+00:00')) if as_of else datetime.now(timezone.utc))
        resolution = (destination_resolver(observation) if destination_resolver else
            DestinationResolver(fetcher=fetcher).resolve(observation,
                candidate_urls=[hit.apply_url_hint] if hit.apply_url_hint else []))
        resolution = ResolutionResult.model_validate(resolution.model_dump())
        if resolution.observation != observation:
            raise ValueError('destination resolution is bound to another source sighting')
        if resolution.posting_verified:
            validate_resolution(resolution, require_application=resolution.application_verified)

        # An unproved redirect is navigation metadata, not a grouping key.
        from src.etl.intake import canonicalize_url
        ledger_key = canonicalize_url(listing) or listing
        score = _score_hit(hit, scoring_config=scoring_config, role_keywords=role_keywords, country=country)
        from src.workflow.search_profiles import evaluate_hard_filters
        filter_evidence = dict(getattr(hit, "filter_evidence", {}) or {})
        title_values = []
        for key in ("title", "title_candidates"):
            raw_title = filter_evidence.get(key)
            if isinstance(raw_title, (list, tuple, set)):
                title_values.extend(str(value).strip() for value in raw_title if str(value).strip())
            elif raw_title:
                title_values.append(str(raw_title).strip())
        if hit.title:
            title_values.append(str(hit.title).strip())
        if title_values:
            filter_evidence["title_candidates"] = list(dict.fromkeys(title_values))
        filter_status, filter_reason = evaluate_hard_filters(profile, filter_evidence)
        hard_filter_blocked = filter_status != "eligible"
        meta = {'navigation_candidate': canonical, 'resolution_state': resolution.state.value,
                'application_verified': resolution.application_verified, 'recency': evidence,
                'detail_status': hit.detail_status,
                'hard_filter': {'status': filter_status, 'reason': filter_reason,
                                'evidence': filter_evidence}}
        below_threshold = score < threshold
        skip_reasons = []
        if hard_filter_blocked:
            skip_reasons.append(f"hard-filter: {filter_status}: {filter_reason}")
        if below_threshold:
            skip_reasons.append(f"score {score:.0f} < threshold {threshold}")
        skipped = bool(skip_reasons)
        job = {
            "canonical_apply_url": ledger_key,
            "profile_id": profile_id,
            "run_id": run_id,
            "title": hit.title,
            "company": hit.company,
            "location": hit.location,
            "sources": [hit.source],
            "listing_urls": [listing],
            "posted_age_hours": hit.posted_age_hours,
            "score": score,
            "verdict": "skipped" if skipped else "new",
            "skip_reason": "; ".join(skip_reasons),
            "meta": meta,
            'destination_resolution': resolution.model_dump(mode='json'),
            'criteria_revision':criteria_revision,
            'provenance_required': True,
            'evaluated_profile': profile,
            'scope_verdict':'skipped' if skipped else 'new',
        }
        with scheduled_write(store, scheduled_claim) as current:
            saved = current.upsert_discovery_job(job)
        workspace_skip_reason = str(saved.get("workspace_skip_reason") or "").strip()
        if workspace_skip_reason:
            skipped = True
        owner = saved['opportunity_id']
        already_this_run = owner in seen
        seen.add(owner)
        if delta_only and already_this_run:
            counts["delta_filtered"] += 1
        elif saved['new_ledger_row']:
            if skipped:
                counts["skipped"] += 1
            else:
                counts["new"] += 1
        else:
            counts["merged_duplicates"] += 1
    return counts


__all__ = ["load_discovery_scoring", "merge_hits"]
