"""Discovery schedule health, coverage and expiry evidence (GCE-016).

The evidence here is read-only and derived from the durable records that
already exist: the persisted schedule and its occurrences, the discovery
profiles and the observations recorded against them. A scope whose newest
observation is older than the scope's own recency horizon has *expired*
coverage, and that is reported as evidence rather than silently treated as
"nothing found".

No provider is contacted here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any


def _now(now: datetime | None = None) -> datetime:
    if now is not None:
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _parse(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def coverage_by_scope(store: Any, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Per discovery profile: newest observation, its age and whether it expired.

    ``expired`` is true when the scope has no observation inside its own
    recency horizon. A scope with no observation at all is expired too, and
    says so (``observed`` is false) rather than pretending the scope is
    covered.
    """
    moment = _now(now)
    from src.etl.discovery.scopes import criteria_revision

    profiles = store.list_discovery_profiles()
    with store._read() as conn:
        observed = {
            (row["profile_id"], row["criteria_revision"]): dict(row)
            for row in conn.execute(
                "SELECT profile_id, criteria_revision, MAX(observed_at) AS last_seen_at, COUNT(*) AS observations "
                "FROM discovery_sightings WHERE run_id NOT LIKE 'destination:%' "
                "GROUP BY profile_id, criteria_revision"
            ).fetchall()
        }
    scopes: list[dict[str, Any]] = []
    for raw in profiles:
        profile = dict(raw)
        profile_id = str(profile.get("profile_id") or "")
        horizon_hours = int(profile.get("posted_within_hours") or 24)
        row = observed.get((profile_id, criteria_revision(profile))) or {}
        last_seen = _parse(row.get("last_seen_at"))
        age_hours = None if last_seen is None else round((moment - last_seen).total_seconds() / 3600.0, 3)
        expired = last_seen is None or (moment - last_seen) > timedelta(hours=horizon_hours)
        scopes.append({
            "profile_id": profile_id,
            "name": str(profile.get("name") or ""),
            "enabled": bool(int(profile.get("enabled") or 0)),
            "horizon_hours": horizon_hours,
            "observed": last_seen is not None,
            "observations": int(row.get("observations") or 0),
            "last_seen_at": last_seen.isoformat() if last_seen else "",
            "age_hours": age_hours,
            "expires_at": (last_seen + timedelta(hours=horizon_hours)).isoformat() if last_seen else "",
            "expired": bool(expired),
        })
    return scopes


def expiry_evidence(store: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """The scopes whose coverage expired, with the reason for each."""
    scopes = coverage_by_scope(store, now=now)
    expired = [scope for scope in scopes if scope["expired"]]
    return {
        "checked_scopes": len(scopes),
        "expired_scopes": len(expired),
        "expired": expired,
        "covered": [scope for scope in scopes if not scope["expired"]],
    }


def scan_coverage(store: Any, profiles: list[dict[str, Any]], *, now: datetime) -> dict[str, dict[str, Any]]:
    """Report per-source scan evidence for the currently saved criteria."""
    from src.etl.discovery.providers.official_feeds import FEEDS, watchlist_digest
    from src.etl.discovery.scopes import criteria_revision
    from src.workflow.discovery_settings import load_discovery_settings

    watchlists = load_discovery_settings().get("employer_watchlists") or []
    watchlist_revisions = {name: watchlist_digest(name, watchlists) for name in FEEDS}
    revisions = {row["profile_id"]: criteria_revision(row) for row in profiles}
    latest: dict[str, dict[str, Any]] = {key: {} for key in revisions}
    with store._read() as conn:
        rows = conn.execute(
            "SELECT run_id, as_of, status, result_json FROM discovery_search_runs "
            "WHERE status IN ('completed','empty','partial','blocked','failed','interrupted') "
            "ORDER BY as_of DESC, updated_at DESC, run_id DESC"
        )
        for row in rows:
            result = json.loads(row["result_json"] or "{}")
            evidence = list(result.get("provider_checkpoints") or [])
            for name, provider in (result.get("per_provider") or {}).items():
                evidence.extend({**entry, "provider": name} for entry in provider.get("requests", [])
                                if entry.get("outcome"))
            for page in result.get("page_checkpoints") or []:
                evidence.append({**page, "outcome": "interrupted"})
            for item in evidence:
                profile_id = item.get("profile_id")
                provider = item.get("provider")
                if profile_id not in revisions or item.get("criteria_revision") != revisions[profile_id] or not provider:
                    continue
                if provider in watchlist_revisions and item.get("watchlist_digest") != watchlist_revisions[provider]:
                    continue
                observed = _parse(row["as_of"])
                if observed is None or observed > now:
                    continue
                latest[profile_id].setdefault(provider, {
                    "outcome": item["outcome"], "run_id": row["run_id"],
                    "scanned_at": observed.isoformat(), "run_status": row["status"],
                })
    return latest


def occurrence_health(store: Any, *, limit: int = 20) -> list[dict[str, Any]]:
    """The most recent durable occurrences with their outcome."""
    from src.workflow.discovery_occurrences import occurrence_rows

    rows = occurrence_rows(store, limit=limit)
    result = []
    for row in rows:
        try:
            summary = json.loads(row.get("result_json") or "{}")
        except (ValueError, TypeError):
            summary = {}
        result.append({
            "occurrence_key": str(row.get("occurrence_key") or ""),
            "occurrence_utc": str(row.get("occurrence_utc") or ""),
            "status": str(row.get("status") or ""),
            "attempts": int(row.get("attempts") or 1),
            "run_id": str(row.get("run_id") or ""),
            "finished_at": str(row.get("finished_at") or ""),
            "per_provider": summary.get("per_provider", {}) if isinstance(summary, dict) else {},
            "provider_checkpoints": summary.get("provider_checkpoints", []) if isinstance(summary, dict) else [],
            "page_checkpoints": summary.get("page_checkpoints", []) if isinstance(summary, dict) else [],
        })
    return result


def schedule_health(store: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """One honest projection of the durable discovery schedule state."""
    from src.etl.discovery.registry import provider_chain
    from src.workflow.discovery_occurrences import load_schedule, schedule_cadence
    from src.workflow.discovery_scheduler import scheduler_enabled
    from src.workflow.discovery_settings import effective_cadence, load_discovery_settings

    row = load_schedule(store) or {}
    settings = load_discovery_settings()
    cadence = effective_cadence(settings)
    mode = cadence.get("cadence", "")
    enabled = bool(cadence) and scheduler_enabled(settings) and mode != "manual"
    next_due = row.get("next_occurrence_utc") if enabled and schedule_cadence(row) == cadence else ""
    status = "manual" if mode == "manual" else "scheduled" if enabled else "disabled"
    moment = _now(now)
    expiry = expiry_evidence(store, now=moment)
    scans = scan_coverage(store, store.list_discovery_profiles(), now=moment)
    chain = provider_chain(settings.get("mode"), settings.get("providers"))
    for scope in expiry["covered"] + expiry["expired"]:
        providers = scans.get(scope["profile_id"], {})
        for scan in providers.values():
            scan["expired"] = moment - _parse(scan["scanned_at"]) > timedelta(hours=scope["horizon_hours"])
        active = [providers.get(name) for name in chain]
        if not scope["enabled"]:
            scan_status = "disabled"
        elif not any(active):
            scan_status = "unknown"
        elif all(scan and not scan["expired"] and scan["outcome"] == "completed" for scan in active):
            scan_status = "complete"
        elif all(scan is None or scan["expired"] for scan in active):
            scan_status = "expired"
        else:
            scan_status = "degraded"
        scope["scan_status"] = scan_status
        scope["source_scans"] = providers
    return {
        "schedule_id": str(row.get("schedule_id") or ""),
        "enabled": enabled,
        "schedule_state": status,
        "cadence": cadence,
        "revision": int(row.get("revision") or 0) if row else 0,
        "next_occurrence_utc": str(next_due or ""),
        "last_occurrence_utc": str(row.get("last_occurrence_utc") or ""),
        "last_status": str(row.get("last_status") or ""),
        "occurrences": occurrence_health(store),
        "coverage": {
            "checked_scopes": expiry["checked_scopes"],
            "expired_scopes": expiry["expired_scopes"],
        },
        "expiry": expiry,
    }


def health_digest(store: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """A deduplicated digest of the schedule health.

    The digest is stable for an unchanged schedule state, so a repeated tick
    or a repeated read produces the same value.
    """
    health = schedule_health(store, now=now)
    scope_keys = sorted(
        f"{scope['profile_id']}:{'expired' if scope['expired'] else 'covered'}"
        for scope in health["expiry"]["expired"] + health["expiry"]["covered"]
    )
    scan_keys = sorted(
        f"{scope['profile_id']}:{scope['scan_status']}"
        for scope in health["expiry"]["expired"] + health["expiry"]["covered"]
    )
    occurrence_keys = sorted(
        f"{item['occurrence_key']}:{item['status']}" for item in health["occurrences"]
    )
    return {
        "schedule_id": health["schedule_id"],
        "schedule_state": health["schedule_state"],
        "cadence": health["cadence"],
        "scan_scopes": scan_keys,
        "next_occurrence_utc": health["next_occurrence_utc"],
        "last_status": health["last_status"],
        "scopes": scope_keys,
        "occurrences": occurrence_keys,
        "expired_scopes": health["coverage"]["expired_scopes"],
        "checked_scopes": health["coverage"]["checked_scopes"],
    }


__all__ = [
    "coverage_by_scope",
    "expiry_evidence",
    "health_digest",
    "occurrence_health",
    "schedule_health",
]
