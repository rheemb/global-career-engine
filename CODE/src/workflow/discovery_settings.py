"""Discovery configuration: load, validate, save (plan doc 04 §1.2).

Owner-facing configuration for the job-discovery feature. All discovery
*configuration* lives in ``data/settings.json`` under the ``discovery`` key —
the same human-editable file the portal already uses for ``ats_mode`` /
``agent_paused`` — so the operator can inspect or hand-edit toggles on disk
and the next run reads them fresh (no caching). API keys never live here;
they stay in the environment (``.env``) and are surfaced only as presence
booleans, never values.

Precedence: defaults < settings.json ``discovery`` block < env overrides
(``GCE_DISCOVERY_MODE``, ``GCE_DISCOVERY_PROVIDERS``). Invalid env values are
ignored (the file value wins) so a typo can never take the UI server down.
"""

from __future__ import annotations

import copy
import os
import re
from datetime import datetime
from typing import Any

from src.workflow import ui_data

VALID_MODES = ("free", "paid", "hybrid")
VALID_PROVIDERS = ("jobspy", "brave", "serpapi", "greenhouse", "lever", "ashby")

DEFAULTS: dict[str, Any] = {
    "mode": "free",
    # stage-6: operator kill-switch for the daily scheduler. The env master
    # switch (GCE_ENABLE_DISCOVERY) and this flag must BOTH be on.
    "enabled": True,
    "providers": {"jobspy": True, "brave": True, "serpapi": False, "greenhouse": False, "lever": False, "ashby": False},
    "budgets": {"brave_monthly": 900, "serpapi_monthly": 200, "greenhouse_monthly": 200, "lever_monthly": 200, "ashby_monthly": 200},
    "employer_watchlists": [],
    "schedule": "07:00 America/New_York",
    # GCE-016: the durable cadence. Empty means "use the legacy schedule
    # string", so an existing configuration keeps its meaning unchanged.
    "cadence": "",
    "batch_import_cap": 10,
    # stage-2: a clean US board hit scores ~55 with config/scoring.yaml; the
    # earlier 60 default routed every legitimate job to Skipped.
    "score_threshold": 50,
}

_SCHEDULE_RE = re.compile(r"^\d{1,2}:\d{2}\s+\S.{0,60}$")
_BUDGET_KEYS = {"brave_monthly", "serpapi_monthly", "greenhouse_monthly", "lever_monthly", "ashby_monthly"}


def _read_file_block() -> dict[str, Any]:
    data = ui_data.load_ui_settings()
    block = data.get("discovery")
    return dict(block) if isinstance(block, dict) else {}


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def _env_overrides() -> tuple[dict[str, Any], list[str]]:
    """Effective env overrides + the names that actually applied (UI locks these)."""
    overrides: dict[str, Any] = {}
    applied: list[str] = []
    mode = os.environ.get("GCE_DISCOVERY_MODE", "").strip().lower()
    if mode in VALID_MODES:
        overrides["mode"] = mode
        applied.append("mode")
    raw_providers = os.environ.get("GCE_DISCOVERY_PROVIDERS", "").strip()
    if raw_providers:
        names = [part.strip().lower() for part in raw_providers.split(",") if part.strip()]
        known = [name for name in names if name in VALID_PROVIDERS]
        if known:
            overrides["providers"] = {name: (name in known) for name in VALID_PROVIDERS}
            applied.append("providers")
    return overrides, applied


def load_discovery_settings() -> dict[str, Any]:
    merged = copy.deepcopy(DEFAULTS)
    _deep_merge(merged, _read_file_block())
    env, _ = _env_overrides()
    _deep_merge(merged, env)
    return merged


def _validate(updates: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    if "mode" in updates:
        mode = str(updates["mode"] or "").strip().lower()
        if mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {', '.join(VALID_MODES)}")
        clean["mode"] = mode
    if "enabled" in updates:
        raw_enabled = updates["enabled"]
        if not isinstance(raw_enabled, bool):
            raise ValueError("enabled must be a boolean")
        clean["enabled"] = raw_enabled
    if "providers" in updates:
        raw = updates["providers"]
        if not isinstance(raw, dict):
            raise ValueError("providers must be an object of booleans")
        if any(not isinstance(value,bool) for name,value in raw.items() if name in VALID_PROVIDERS):
            raise ValueError('providers must contain booleans')
        clean["providers"] = {name:raw[name] for name in VALID_PROVIDERS if name in raw}
    if "budgets" in updates:
        raw = updates["budgets"]
        if not isinstance(raw, dict):
            raise ValueError("budgets must be an object")
        budgets: dict[str, int] = {}
        for key in _BUDGET_KEYS:
            if key not in raw:
                continue
            try:
                value = int(raw[key])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"budgets.{key} must be an integer") from exc
            if not 0 <= value <= 5000:
                raise ValueError(f"budgets.{key} must be between 0 and 5000")
            budgets[key] = value
        if budgets:
            clean["budgets"] = budgets
    if "employer_watchlists" in updates:
        rows = updates["employer_watchlists"]
        if not isinstance(rows, list) or len(rows) > 250:
            raise ValueError("employer_watchlists must be a list of at most 250 boards")
        token = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
        boards = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("each watchlist row must be an object")
            provider = str(row.get("provider") or "").strip().lower()
            board_id = str(row.get("board_id") or "").strip()
            employer = str(row.get("employer") or "").strip()[:120]
            enabled = row.get("enabled", True)
            if provider not in {"greenhouse", "lever", "ashby"} or not token.fullmatch(board_id):
                raise ValueError("watchlists require a supported provider and valid board_id")
            if not employer or not isinstance(enabled, bool):
                raise ValueError("watchlists require employer text and boolean enabled")
            key = (provider, board_id.lower())
            if key in seen:
                raise ValueError("duplicate employer board in watchlists")
            seen.add(key)
            boards.append({"provider": provider, "board_id": board_id, "employer": employer, "enabled": enabled})
        clean["employer_watchlists"] = boards
    if "schedule" in updates:
        schedule = str(updates["schedule"] or "").strip()
        if not _SCHEDULE_RE.match(schedule):
            raise ValueError("schedule must look like '07:00 America/New_York'")
        clean["schedule"] = schedule
    if "cadence" in updates:
        from src.workflow.discovery_cadence import parse_cadence

        raw = str(updates["cadence"] or "").strip()
        if raw:
            try:
                parse_cadence(raw)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
        clean["cadence"] = raw
    if "batch_import_cap" in updates:
        try:
            cap = int(updates["batch_import_cap"])
        except (TypeError, ValueError) as exc:
            raise ValueError("batch_import_cap must be an integer") from exc
        if not 1 <= cap <= 100:
            raise ValueError("batch_import_cap must be between 1 and 100")
        clean["batch_import_cap"] = cap
    if "score_threshold" in updates:
        try:
            threshold = int(updates["score_threshold"])
        except (TypeError, ValueError) as exc:
            raise ValueError("score_threshold must be an integer") from exc
        if not 0 <= threshold <= 100:
            raise ValueError("score_threshold must be between 0 and 100")
        clean["score_threshold"] = threshold
    return clean


def save_discovery_settings(updates: dict[str, Any], *, enforce_locks: bool = False) -> dict[str, Any]:
    """Validate + merge into the settings.json ``discovery`` block (file-visible
    values only — env overrides are never baked into the file)."""
    clean = _validate(dict(updates or {}))
    _,applied=_env_overrides()
    if enforce_locks and set(clean)&set(applied):
        raise ValueError('Environment-locked fields: '+', '.join(sorted(set(clean)&set(applied))))
    return mutate_discovery(lambda block:_deep_merge(block,clean), revision=updates.get('revision'), changes_config=True)


def mutate_discovery(mutate, *, revision=None, changes_config=False):
    from src.workflow.settings_store import update
    def apply(settings):
        block=settings.setdefault('discovery',{})
        if not isinstance(block,dict):raise ValueError('Discovery settings must be an object')
        current=settings.get('discovery_revision',0)
        if not isinstance(current,int) or isinstance(current,bool) or current<0:raise ValueError('Discovery revision is invalid')
        if revision is not None and (not isinstance(revision,int) or isinstance(revision,bool) or revision!=current):
            from src.workflow.settings_store import SettingsConflict
            raise SettingsConflict('Discovery settings changed; review your edits and refresh before retrying')
        result=mutate(block)
        if changes_config:settings['discovery_revision']=current+1
        return result
    return update(ui_data._settings_path(),apply)


def _usage_line(settings: dict[str, Any], file_block: dict[str, Any]) -> str:
    from src.etl.discovery.registry import usage_entry
    usage = {name:usage_entry(settings,name) for name in ('brave','serpapi','greenhouse','lever','ashby')}
    budgets = settings.get("budgets", {})
    brave_month = str((usage.get("brave") or {}).get("month") or "")
    serp_month = str((usage.get("serpapi") or {}).get("month") or "")
    brave_count = int((usage.get("brave") or {}).get("count") or 0)
    serp_count = int((usage.get("serpapi") or {}).get("count") or 0)
    return (
        f"this month: brave {brave_count}/{budgets.get('brave_monthly', 0)} queries"
        f" · serpapi {serp_count}/{budgets.get('serpapi_monthly', 0)} searches"
        + " · ATS feeds " + ", ".join(
            f"{name} {int((usage.get(name) or {}).get('count') or 0)}/{budgets.get(name + '_monthly', 0)}"
            for name in ('greenhouse', 'lever', 'ashby'))
        + (f" (month {brave_month})" if brave_month else "")
        + (f" (month {serp_month})" if serp_month and serp_month != brave_month else "")
    )


def current_usage_month(now: datetime | None = None) -> str:
    """Budget window label ``YYYY-MM`` (local time); monthly caps reset here."""
    return (now or datetime.now()).strftime("%Y-%m")


def record_discovery_usage(provider: str, *, delta: int = 1) -> dict[str, Any]:
    """Write-back after a metered provider call (stage-5 §2.4).

    Bumps ``discovery.usage.<provider> = {"month", "count"}`` in
    ``data/settings.json``, resetting the count when the month rolls over.
    Deliberately outside ``_validate``: usage is machine-written run state,
    never part of the operator-facing update surface (a POST of ``usage``
    is ignored, not validated). Returns the updated entry.
    """
    name = str(provider or "").strip()
    if name not in VALID_PROVIDERS:
        raise ValueError(f"unknown provider: {name}")
    def increment(block):
        usage=block.setdefault('usage',{});entry=usage.setdefault(name,{})
        month=current_usage_month();count=int(entry.get('count') or 0)
        if entry.get('month') and entry['month']!=month:count=0
        entry.update(month=month,count=max(0,count)+int(delta))
        return dict(entry)
    return mutate_discovery(increment)


def effective_cadence(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """The cadence the durable scheduler actually uses.

    An explicit ``cadence`` setting wins; otherwise the legacy ``schedule``
    string is read as a daily cadence, so an existing configuration keeps its
    meaning unchanged.
    """
    from src.workflow.discovery_cadence import cadence_from_schedule, parse_cadence

    current = settings if settings is not None else load_discovery_settings()
    raw = str(current.get("cadence") or "").strip()
    try:
        return parse_cadence(raw) if raw else cadence_from_schedule(current.get("schedule"))
    except ValueError:
        return {}


def settings_payload() -> dict[str, Any]:
    """API payload: effective settings + provenance + secret presence booleans."""
    _, applied = _env_overrides()
    snapshot = ui_data.load_ui_settings()
    file_block = snapshot.get('discovery') if isinstance(snapshot.get('discovery'),dict) else {}
    settings = copy.deepcopy(DEFAULTS)
    _deep_merge(settings, file_block)
    overrides, _ = _env_overrides()
    _deep_merge(settings, overrides)
    from src.etl.discovery.registry import MODE_CHAINS, provider_chain
    states=provider_states(settings)
    return {
        "ok": True,
        "discovery": settings,
        "revision": snapshot.get('discovery_revision',0),
        "env_overrides": applied,
        "settings_file": "data/settings.json",
        "serpapi_key_set": bool(os.environ.get("GCE_SERPAPI_KEY", "").strip()),
        "brave_key_set": bool(os.environ.get("GCE_BRAVE_API_KEY", "").strip()),
        "usage": file_block.get("usage") or {},
        "usage_line": _usage_line(settings, file_block),
        'provider_states':states,
        'effective_provider_order':[name for name in provider_chain(settings['mode'], settings.get('providers'))
                                    if any(item['name']==name and item['effective'] for item in states)],
        'cadence': effective_cadence(settings),
    }


def provider_states(settings=None):
    from src.etl.discovery.registry import MODE_CHAINS,usage_entry
    settings=settings or load_discovery_settings();_,locked=_env_overrides()
    chain=MODE_CHAINS.get(settings.get('mode'),MODE_CHAINS['free'])
    states=[]
    for name in VALID_PROVIDERS:
        enabled=bool(settings.get('providers',{}).get(name,True))
        available=name in {'jobspy','greenhouse','lever','ashby'} or bool(os.environ.get('GCE_BRAVE_API_KEY' if name=='brave' else 'GCE_SERPAPI_KEY','').strip())
        usage=usage_entry(settings,name)
        reservations=(settings.get('reservations') or {}).values()
        reserved=sum(r.get('provider')==name and r.get('month')==current_usage_month() and r.get('status') in {'reserved','uncertain'} for r in reservations)
        limit=int(settings.get('budgets',{}).get(name+'_monthly',0)) if name!='jobspy' else None
        exhausted=limit is not None and usage['count']+reserved>=limit
        eligible=name in chain or (name in {'greenhouse','lever','ashby'} and any(
            isinstance(row,dict) and row.get('provider')==name and row.get('enabled') is True
            for row in settings.get('employer_watchlists',[])))
        states.append({'name':name,'enabled':enabled,'eligible':eligible,'available':available,'configured':available,
          'environment_locked':'providers' in locked,'effective':enabled and eligible and available and not exhausted,
          'budget_exhausted':exhausted,'used':usage['count'],'reserved_or_uncertain':reserved,'limit':limit,
          'month':current_usage_month(),'budget_timezone':'system local calendar (legacy-compatible)',
          'reachable':None,'reason':'disabled' if not enabled else 'ineligible_mode' if not eligible else 'not_configured' if not available else 'budget_exhausted' if exhausted else 'eligible_unverified_reachability'})
    return states


__all__ = [
    "DEFAULTS",
    "VALID_MODES",
    "VALID_PROVIDERS",
    "effective_cadence",
    "load_discovery_settings",
    "save_discovery_settings",
    "settings_payload",
    "current_usage_month",
    "record_discovery_usage",
]
