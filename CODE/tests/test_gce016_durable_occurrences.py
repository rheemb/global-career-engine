"""GCE-016 durable occurrence claims, restart recovery, coverage and expiry.

These are the maintained controls for the Lane B batch: one intended
occurrence, bounded catch-up, restart recovery that adopts a recorded
terminal result, interrupted work that stays distinct from a run that simply
found nothing, and visible coverage/expiry evidence.

Everything here is synthetic and local: no provider, employer, account or
portal access.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow import discovery_occurrences as occurrences
from src.workflow import discovery_health as health

TZ = "America/New_York"
SCHEDULE = f"07:00 {TZ}"


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _store(tmp_path, name="state.sqlite") -> WorkflowStore:
    return WorkflowStore(tmp_path / name)


def _profile(store: WorkflowStore, profile_id: str = "synthetic-profile", hours: int = 24) -> dict:
    return store.upsert_discovery_profile({
        "profile_id": profile_id,
        "name": "Synthetic role",
        "role_query": "python engineer",
        "country_code": "US",
        "posted_within_hours": hours,
    })


def _cadence() -> dict:
    return occurrences.default_cadence(SCHEDULE)


def test_one_occurrence_is_claimed_exactly_once_across_stores(tmp_path):
    """Two store instances ticking together cannot both own one occurrence."""
    cadence = _cadence()
    now = _utc(2026, 10, 2, 12, 0)  # 08:00 in New York, after the 07:00 slot

    # Two independent store instances over the same durable database file.
    shared = tmp_path / "shared.sqlite"
    first = WorkflowStore(shared)
    second = WorkflowStore(shared)
    occurrences.ensure_schedule(first, cadence, now=now)

    due = occurrences.due_occurrence(first, now=now)
    assert due is not None
    assert due["occurrence_utc"] == _utc(2026, 10, 2, 11, 0)  # 07:00 EDT

    claim_a = occurrences.claim_occurrence(first, due, owner="worker-a", now=now)
    claim_b = occurrences.claim_occurrence(second, due, owner="worker-b", now=now)
    assert claim_a["claimed"] is True
    assert claim_b["claimed"] is False
    assert claim_b["reason"] == "already_claimed"

    # The claim advanced the schedule exactly one occurrence.
    schedule = occurrences.load_schedule(first)
    assert schedule["last_occurrence_utc"] == due["occurrence_utc"].isoformat()
    assert schedule["next_occurrence_utc"] == _utc(2026, 10, 3, 11, 0).isoformat()


def test_claiming_advances_the_schedule_and_never_skips_an_occurrence(tmp_path):
    store = _store(tmp_path)
    cadence = _cadence()
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, cadence, now=now)
    due = occurrences.due_occurrence(store, now=now)
    assert due is not None
    occurrences.claim_occurrence(store, due, owner="worker", now=now)
    following = occurrences.due_occurrence(store, now=now)
    assert following is None or following["occurrence_utc"] > due["occurrence_utc"]


def test_bounded_catch_up_coalesces_missed_occurrences(tmp_path):
    """A host that slept for days runs once, not once per missed day."""
    store = _store(tmp_path)
    cadence = _cadence()
    occurrences.ensure_schedule(store, cadence, now=_utc(2026, 10, 2, 12, 0))
    # Three days pass without a tick.
    now = _utc(2026, 10, 5, 12, 0)
    due = occurrences.due_occurrence(store, now=now)
    assert due is not None
    # The latest due occurrence wins; the earlier ones are coalesced into it.
    assert due["occurrence_utc"] == _utc(2026, 10, 5, 11, 0)
    assert due["coalesced"] >= 1


def test_restart_recovery_adopts_a_recorded_terminal_result(tmp_path):
    """Work that finished before the crash is never run a second time."""
    store = _store(tmp_path)
    cadence = _cadence()
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, cadence, now=now)
    due = occurrences.due_occurrence(store, now=now)
    claim = occurrences.claim_occurrence(store, due, owner="worker", now=now)
    assert claim["claimed"] is True

    # The provider run finished and was recorded, but the process died before
    # the occurrence itself was closed.
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO discovery_search_runs (run_id, request_key, request_digest, status, as_of, "
            "requests_json, result_json, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("run-synthetic", claim["request_key"], "digest", "completed", now.isoformat(), "[]",
             json.dumps({"found": 3, "new": 2}), now.isoformat()),
        )

    recovered = occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=20))
    assert len(recovered) == 1
    assert recovered[0]["status"] == "completed"
    assert recovered[0]["reason"] == "adopted_recorded_result"
    row = occurrences.occurrence_rows(store)[0]
    assert row["status"] == "completed"
    assert row["run_id"] == "run-synthetic"


def test_recovery_leaves_a_live_claim_alone(tmp_path):
    """A claim that is not stale belongs to a worker that is still running."""
    store = _store(tmp_path)
    cadence = _cadence()
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, cadence, now=now)
    due = occurrences.due_occurrence(store, now=now)
    claim = occurrences.claim_occurrence(store, due, owner="worker", now=now)
    assert claim["claimed"] is True

    # Two minutes later the claim is still live and must not be reconciled.
    assert occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=2)) == []
    assert occurrences.occurrence_rows(store)[0]["status"] == "claimed"


def test_interrupted_work_stays_distinct_from_a_run_that_found_nothing(tmp_path):
    """Interrupted work and zero hits are different, visible outcomes."""
    from src.workflow.discovery_scheduler import _occurrence_status

    store = _store(tmp_path)
    cadence = _cadence()
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, cadence, now=now)
    due = occurrences.due_occurrence(store, now=now)
    claim = occurrences.claim_occurrence(store, due, owner="worker", now=now)

    # The provider run started and never finished.
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO discovery_search_runs (run_id, request_key, request_digest, status, as_of, "
            "requests_json, result_json, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("run-interrupted", claim["request_key"], "digest", "running", now.isoformat(), "[]", "{}", now.isoformat()),
        )
    recovered = occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=20))
    assert recovered[0]["status"] == "interrupted"
    assert occurrences.occurrence_rows(store)[0]["status"] == "interrupted"

    # Zero hits are a successful empty scan with their own recorded outcome.
    assert _occurrence_status({"status": "empty", "found": 0}) == "empty"
    assert _occurrence_status({"status": "completed", "found": 0}) == "completed"
    assert _occurrence_status({"status": "failed"}) == "failed"
    assert _occurrence_status({"status": "partial"}) == "partial"
    assert _occurrence_status({"status": "running"}) == "interrupted"


def test_coverage_and_expiry_evidence_is_visible(tmp_path):
    """A scope whose observation aged out is reported as expired coverage."""
    from src.etl.discovery.scopes import criteria_revision

    store = _store(tmp_path)
    _profile(store, "fresh-scope", hours=24)
    _profile(store, "stale-scope", hours=24)
    now = _utc(2026, 10, 2, 12, 0)
    revisions = {p["profile_id"]: criteria_revision(p) for p in store.list_discovery_profiles()}
    with store.transaction() as conn:
        for url, profile_id, seen in (
            ("https://example.invalid/fresh", "fresh-scope", (now - timedelta(hours=2)).isoformat()),
            ("https://example.invalid/stale", "stale-scope", (now - timedelta(hours=48)).isoformat()),
        ):
            conn.execute(
                "INSERT INTO discovery_sightings (run_id, profile_id, canonical_apply_url, source, "
                "listing_url, criteria_revision, observed_at, evidence_json) VALUES (?,?,?,?,?,?,?,?)",
                ("run-synthetic", profile_id, url, "fixture", url, revisions[profile_id], seen, "{}"),
            )

    scopes = {scope["profile_id"]: scope for scope in health.coverage_by_scope(store, now=now)}
    assert scopes["fresh-scope"]["expired"] is False
    assert scopes["fresh-scope"]["observations"] == 1
    assert scopes["stale-scope"]["expired"] is True
    assert scopes["stale-scope"]["age_hours"] >= 48

    evidence = health.expiry_evidence(store, now=now)
    expired_ids = {scope["profile_id"] for scope in evidence["expired"]}
    assert "stale-scope" in expired_ids
    assert "fresh-scope" not in expired_ids
    assert evidence["checked_scopes"] >= 2

    profile = store.get_discovery_profile("fresh-scope")
    store.upsert_discovery_profile({**profile, "role_query": "different search"})
    scope = next(scope for scope in health.coverage_by_scope(store, now=now) if scope["profile_id"] == "fresh-scope")
    assert scope["expired"] and not scope["observed"] and scope["observations"] == 0


def test_weekday_and_custom_skips_ineligible_local_dates():
    from src.workflow.discovery_cadence import next_occurrence, parse_cadence, previous_occurrence

    weekday = parse_cadence("weekdays 07:00 America/New_York")
    friday = _utc(2026, 10, 2, 11, 0)
    saturday = _utc(2026, 10, 3, 12, 0)
    monday = _utc(2026, 10, 5, 11, 0)
    assert next_occurrence(weekday, friday) == monday
    assert previous_occurrence(weekday, saturday) == friday
    custom = parse_cadence("custom mon,wed 07:00 America/New_York")
    assert next_occurrence(custom, friday) == monday
    assert next_occurrence(custom, monday) == _utc(2026, 10, 7, 11, 0)


def test_stale_due_cannot_claim_against_changed_schedule(tmp_path):
    from src.workflow.discovery_cadence import parse_cadence

    store = _store(tmp_path)
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, _cadence(), now=now)
    old_due = occurrences.due_occurrence(store, now=now)
    desired = parse_cadence("interval 30m")
    updated = occurrences.ensure_schedule(store, desired, now=now)
    assert updated["revision"] == 2
    result = occurrences.claim_occurrence(store, old_due, owner="stale-worker", now=now)
    assert not result["claimed"] and result["reason"] == "schedule_changed"
    assert occurrences.load_schedule(store)["next_occurrence_utc"] == updated["next_occurrence_utc"]


def test_late_or_wrong_worker_cannot_rewrite_terminal_result(tmp_path):
    store = _store(tmp_path)
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, _cadence(), now=now)
    claim = occurrences.claim_occurrence(store, occurrences.due_occurrence(store, now=now), owner="first", now=now)
    key = claim["occurrence_key"]
    assert not occurrences.renew_occurrence(store, key, owner="other", now=now)
    assert not occurrences.finish_occurrence(store, key, owner="other", status="empty", now=now)
    assert occurrences.renew_occurrence(store, key, owner="first", now=now + timedelta(minutes=10))
    assert not occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=20))
    assert occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=26))[0]["status"] == "interrupted"
    assert not occurrences.finish_occurrence(store, key, owner="first", status="completed", now=now + timedelta(minutes=27))
    assert occurrences.occurrence_rows(store)[0]["status"] == "interrupted"


def test_minute_cadence_five_days_late_only_claims_latest(tmp_path):
    from src.workflow.discovery_cadence import parse_cadence

    store = _store(tmp_path)
    start = _utc(2026, 10, 2, 12, 0)
    current = start + timedelta(days=5)
    occurrences.ensure_schedule(store, parse_cadence("interval 1m"), now=start)
    due = occurrences.due_occurrence(store, now=current)
    assert due["occurrence_utc"] == current and due["coalesced"] > 7000
    assert occurrences.claim_occurrence(store, due, owner="owner", now=current)["claimed"]
    assert occurrences.due_occurrence(store, now=current) is None


def test_stale_schedule_advances_without_running_expired_slots(tmp_path, monkeypatch):
    from src.workflow.discovery_scheduler import DiscoveryScheduler

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    store = _store(tmp_path)
    start = _utc(2026, 10, 2, 12, 0)
    current = start + timedelta(days=8)
    occurrences.ensure_schedule(store, _cadence(), now=start)
    scheduler = DiscoveryScheduler(store, schedule=SCHEDULE, now_fn=lambda: current,
                                   settings_loader=lambda: {"enabled": True},
                                   run_occurrence_fn=lambda _: pytest.fail("stale slot contacted a provider"))
    assert scheduler.tick() == "stale"
    assert occurrences.load_schedule(store)["last_status"] == "stale"
    assert occurrences.due_occurrence(store, now=current) is None


def test_manual_request_cannot_reserve_scheduled_request_key(tmp_path):
    from src.etl.discovery.scopes import claim_run

    store = _store(tmp_path)
    anchor = _utc(2026, 10, 2, 12, 0).isoformat()
    key = occurrences.SCHEDULE_REQUEST_PREFIX + anchor
    with pytest.raises(ValueError, match="reserved for scheduled discovery"):
        claim_run(store, [], "manual", "free", [], anchor, key)
    with pytest.raises(occurrences.ScheduledClaimLost, match="no longer owned"):
        claim_run(store, [], "cron", "free", [], anchor, key, scheduled_owner="worker")


def test_scope_without_any_observation_is_expired_not_covered(tmp_path):
    store = _store(tmp_path)
    _profile(store, "unseen-scope", hours=24)
    now = _utc(2026, 10, 2, 12, 0)
    scopes = {scope["profile_id"]: scope for scope in health.coverage_by_scope(store, now=now)}
    assert scopes["unseen-scope"]["observed"] is False
    assert scopes["unseen-scope"]["expired"] is True
    assert scopes["unseen-scope"]["last_seen_at"] == ""


def test_health_digest_is_deduplicated_and_stable(tmp_path):
    store = _store(tmp_path)
    _profile(store, "synthetic-scope", hours=24)
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, _cadence(), now=now)
    first = health.health_digest(store, now=now)
    second = health.health_digest(store, now=now)
    assert first == second
    assert first["expired_scopes"] >= 1
    assert len(first["scopes"]) == len(set(first["scopes"]))
    assert "synthetic-scope:expired" in first["scopes"]


@pytest.mark.parametrize("cadence_text,expected", [
    ("daily 07:00 America/New_York", "daily"),
    ("weekdays 09:00 Europe/Paris", "weekdays"),
    ("interval 30m", "interval"),
    ("manual", "manual"),
])
def test_cadence_parsing_is_explicit(cadence_text, expected):
    from src.workflow.discovery_cadence import parse_cadence

    assert parse_cadence(cadence_text)["cadence"] == expected


def test_cadence_parsing_refuses_an_unknown_cadence():
    from src.workflow.discovery_cadence import parse_cadence

    for bad in ("", "hourly 07:00 UTC", "daily 25:00 UTC", "daily 07:00 Not/AZone", "interval 0m"):
        with pytest.raises(ValueError):
            parse_cadence(bad)


def test_next_occurrence_is_dst_safe_and_unique():
    from src.workflow.discovery_cadence import next_occurrence, parse_cadence

    daily = parse_cadence("daily 07:00 America/New_York")
    # The spring-forward day keeps its 07:00 slot (03:00 local gap only moves
    # slots that fall inside the gap).
    assert next_occurrence(daily, _utc(2026, 3, 7, 12, 0)) == _utc(2026, 3, 8, 11, 0)
    # The fall-back day has exactly one occurrence: 07:00 local is 12:00 UTC
    # (the clock has already fallen back to EST by then).
    assert next_occurrence(daily, _utc(2026, 11, 1, 4, 0)) == _utc(2026, 11, 1, 12, 0)
    interval = parse_cadence("interval 30m")
    assert next_occurrence(interval, _utc(2026, 10, 2, 12, 0)) == _utc(2026, 10, 2, 12, 30)
    assert next_occurrence(parse_cadence("manual"), _utc(2026, 10, 2, 12, 0)) is None


def test_the_health_surface_reports_the_durable_schedule(tmp_path, monkeypatch):
    """The operator-facing surface carries the health and the digest."""
    from src.workflow import discovery_settings, ui_server

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    monkeypatch.setattr(discovery_settings, "load_discovery_settings",
                        lambda: {"enabled": True, "schedule": SCHEDULE})
    store = _store(tmp_path)
    _profile(store, "surface-scope", hours=24)
    now = _utc(2026, 10, 2, 12, 0)
    occurrences.ensure_schedule(store, _cadence(), now=now)
    payload = ui_server.discovery_health_payload(store)
    assert payload["schedule_health"]["schedule_id"] == occurrences.SCHEDULE_ID
    assert payload["schedule_health"]["next_occurrence_utc"]
    assert "surface-scope:expired" in payload["health_digest"]["scopes"]


def test_occurrence_key_is_stable_for_one_occurrence():
    from src.workflow.discovery_cadence import occurrence_key

    moment = _utc(2026, 10, 2, 11, 0)
    assert occurrence_key("discovery", moment) == occurrence_key("discovery", moment)
    assert occurrence_key("discovery", moment) != occurrence_key("other", moment)


def test_two_ticks_of_the_durable_scheduler_run_one_occurrence(tmp_path, monkeypatch):
    """The durable tick claims the occurrence, so a second tick does not run it."""
    from src.workflow import discovery_scheduler as scheduler_module

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    store = _store(tmp_path)
    _profile(store)
    runs: list[str] = []

    def fake_run(request_key: str):
        runs.append(request_key)
        return {"status": "completed", "found": 2, "new": 1, "run_id": "run-synthetic"}

    monkeypatch.setattr(scheduler_module, "_run_discovery_now",
                        lambda store, *, trigger="cron", request_id="", scheduled_owner="": fake_run(request_id))
    now = _utc(2026, 10, 2, 12, 0)
    scheduler = scheduler_module.DiscoveryScheduler(
        store,
        schedule=SCHEDULE,
        now_fn=lambda: now,
        last_run_fn=lambda: None,
        settings_loader=lambda: {"enabled": True, "schedule": SCHEDULE},
        owner="worker-a",
    )
    assert scheduler.tick() == "ran"
    assert len(runs) == 1
    assert runs[0].startswith("discovery@")
    # The occurrence is finished and the schedule advanced.
    rows = occurrences.occurrence_rows(store)
    assert len(rows) == 1
    assert rows[0]["status"] == "completed"
    # A second tick finds nothing due and does not run the provider again.
    assert scheduler.tick() == "not_due"
    assert len(runs) == 1


def test_a_second_worker_cannot_run_an_owned_occurrence(tmp_path, monkeypatch):
    """Two workers over one database cannot both run the same occurrence."""
    from src.workflow import discovery_scheduler as scheduler_module

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    store = _store(tmp_path)
    _profile(store)
    runs: list[str] = []

    def fake_run(request_key: str):
        runs.append(request_key)
        return {"status": "completed", "found": 1, "new": 1}

    monkeypatch.setattr(scheduler_module, "_run_discovery_now",
                        lambda store, *, trigger="cron", request_id="", scheduled_owner="": fake_run(request_id))
    now = _utc(2026, 10, 2, 12, 0)
    cadence = _cadence()
    occurrences.ensure_schedule(store, cadence, now=now)
    due = occurrences.due_occurrence(store, now=now)
    assert due is not None
    # The first worker owns the occurrence.
    assert occurrences.claim_occurrence(store, due, owner="worker-a", now=now)["claimed"] is True

    scheduler = scheduler_module.DiscoveryScheduler(
        store,
        schedule=SCHEDULE,
        now_fn=lambda: now,
        last_run_fn=lambda: None,
        settings_loader=lambda: {"enabled": True, "schedule": SCHEDULE},
        owner="worker-b",
    )
    # The second worker sees the slot as already advanced, so nothing runs.
    assert scheduler.tick() != "ran"
    assert runs == []


def test_a_manual_run_settles_the_slot_instead_of_repeating_it(tmp_path, monkeypatch):
    """A successful run on the same local day settles that day's slot."""
    from src.workflow import discovery_scheduler as scheduler_module

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    store = _store(tmp_path)
    _profile(store)
    runs: list[str] = []

    def fake_run(request_key: str):
        runs.append(request_key)
        return {"status": "completed", "found": 1, "new": 1}

    monkeypatch.setattr(scheduler_module, "_run_discovery_now",
                        lambda store, *, trigger="cron", request_id="", scheduled_owner="": fake_run(request_id))
    now = _utc(2026, 10, 2, 12, 0)
    scheduler = scheduler_module.DiscoveryScheduler(
        store,
        schedule=SCHEDULE,
        now_fn=lambda: now,
        # A successful manual run already happened today, at 06:30 local.
        last_run_fn=lambda: _utc(2026, 10, 2, 10, 30),
        settings_loader=lambda: {"enabled": True, "schedule": SCHEDULE},
        owner="worker-a",
    )
    assert scheduler.tick() == "not_due"
    assert runs == []
    rows = occurrences.occurrence_rows(store)
    assert len(rows) == 1
    assert rows[0]["status"] == "satisfied"

@pytest.mark.parametrize(
    "covers_all,manual_status,expected_tick",
    [(True, "empty", "not_due"), (False, "empty", "ran"), (True, "partial", "ran")],
)
def test_only_a_successful_manual_run_covering_current_scopes_settles_daily_slot(
    tmp_path, monkeypatch, covers_all, manual_status, expected_tick,
):
    from src.etl.discovery.registry import provider_chain
    from src.etl.discovery.scopes import claim_run
    from src.workflow import discovery_scheduler as scheduler_module

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    store = _store(tmp_path)
    _profile(store, "synthetic-one")
    _profile(store, "synthetic-two")
    profiles = store.list_discovery_profiles()
    settings = {"enabled": True, "mode": "free", "schedule": SCHEDULE}
    manual_time = _utc(2026, 10, 2, 10, 30).isoformat()
    run, _ = claim_run(
        store, profiles if covers_all else profiles[:1], "manual", "free",
        provider_chain("free", settings.get("providers")), manual_time,
    )
    with store.transaction() as conn:
        conn.execute("UPDATE discovery_runs SET finished_at=? WHERE run_id=?", (manual_time, run["run_id"]))
        conn.execute("UPDATE discovery_search_runs SET status=? WHERE run_id=?", (manual_status, run["run_id"]))
    calls = []

    def run_occurrence(key):
        calls.append(key)
        return {"status": "empty", "found": 0, "new": 0}

    scheduler = scheduler_module.DiscoveryScheduler(
        store, schedule=SCHEDULE, now_fn=lambda: _utc(2026, 10, 2, 12),
        settings_loader=lambda: settings, run_occurrence_fn=run_occurrence,
    )
    assert scheduler.tick() == expected_tick
    rows = occurrences.occurrence_rows(store)
    assert len(rows) == 1
    if expected_tick == "ran":
        assert calls == [rows[0]["request_key"]]
        assert rows[0]["status"] == "empty"
    else:
        assert calls == []
        assert rows[0]["status"] == "satisfied"


def test_reconciled_owner_cannot_start_the_runner(tmp_path):
    from src.etl.discovery.runner import run_discovery

    store = _store(tmp_path)
    now = _utc(2026, 10, 2, 12)
    occurrences.ensure_schedule(store, _cadence(), now=now)
    due = occurrences.due_occurrence(store, now=now)
    claim = occurrences.claim_occurrence(store, due, owner="old", now=now)
    occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=16))
    with pytest.raises(occurrences.ScheduledClaimLost, match="no longer owned"):
        run_discovery([], "cron", store, as_of=now, request_id=claim["request_key"], scheduled_owner="old")
    assert occurrences.search_run_for_request(store, claim["request_key"]) is None


def test_provider_return_after_lease_loss_cannot_publish_a_success(tmp_path, monkeypatch):
    from src.etl.discovery import registry
    from src.etl.discovery.runner import run_discovery

    store = _store(tmp_path)
    profile = _profile(store)
    now = _utc(2026, 10, 2, 12)
    occurrences.ensure_schedule(store, _cadence(), now=now)
    due = occurrences.due_occurrence(store, now=now)
    claim = occurrences.claim_occurrence(store, due, owner="old", now=now)
    monkeypatch.setattr(registry, "provider_chain", lambda *_: ["fixture"])

    def provider(_):
        assert occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=16))[0]["status"] == "interrupted"
        return []

    result = run_discovery([profile], "cron", store, as_of=now, request_id=claim["request_key"],
                           scheduled_owner="old", provider_overrides={"fixture": provider})
    assert result["status"] == "interrupted"
    assert occurrences.search_run_for_request(store, claim["request_key"])["status"] == "interrupted"
    assert health.scan_coverage(store, [profile], now=now)[profile["profile_id"]] == {}


@pytest.mark.parametrize("interrupt", [True, False])
def test_nonempty_page_survives_lease_loss_or_later_budget_denial(tmp_path, monkeypatch, interrupt):
    from src.etl.discovery import budget, registry
    from src.etl.discovery.providers import official_feeds
    from src.etl.discovery.runner import run_discovery
    from src.workflow import discovery_settings

    store = _store(tmp_path)
    profile = _profile(store)
    profile_id = profile["profile_id"]
    now = _utc(2026, 10, 2, 12)
    occurrences.ensure_schedule(store, _cadence(), now=now)
    due = occurrences.due_occurrence(store, now=now)
    claim = occurrences.claim_occurrence(store, due, owner="old", now=now)
    board = {"provider": "greenhouse", "board_id": "synthetic-board", "employer": "Fixture", "enabled": True}
    settings = {"employer_watchlists": [board]}
    monkeypatch.setattr(discovery_settings, "load_discovery_settings", lambda: settings)
    monkeypatch.setattr(registry, "provider_chain", lambda *_: ["greenhouse"])
    monkeypatch.setattr(official_feeds, "_CACHE", {})
    monkeypatch.setattr(official_feeds, "_LAST_CALL", {})
    dispatched, reservations, settlements = [], [], []

    def fetch(_url, *, params, timeout):
        dispatched.append(params["page"])
        return {"jobs": [{"id": "1", "title": "Synthetic Engineer"}], "meta": {"next_page": 2}}

    def reserve(name):
        reservations.append(name)
        if len(reservations) == 2:
            if not interrupt:
                return {"allowed": False, "reason": "synthetic budget exhausted"}
            assert occurrences.reconcile_occurrences(store, now=now + timedelta(minutes=16))
        return {"allowed": True, "token": f"fixture-{len(reservations)}"}

    monkeypatch.setattr(budget, "reserve", reserve)
    monkeypatch.setattr(budget, "settle", lambda token, status: settlements.append((token, status)))
    provider = official_feeds.OfficialFeedProvider("greenhouse", boards=[board], fetcher=fetch,
                                                    clock=lambda: 100.0, sleeper=lambda _: None)
    monkeypatch.setattr(registry, "build_providers", lambda *_args, **_kwargs: [provider])
    result = run_discovery([profile], "cron", store, as_of=now, request_id=claim["request_key"],
                           scheduled_owner="old")
    assert dispatched == [1]
    assert reservations == ["greenhouse", "greenhouse"]
    expected_settlements = [("fixture-1", "committed")]
    if interrupt:
        expected_settlements.append(("fixture-2", "not_sent"))
    assert settlements == expected_settlements
    search = occurrences.search_run_for_request(store, claim["request_key"])
    with store._read() as conn:
        sighting = conn.execute(
            "SELECT source, listing_url FROM discovery_sightings WHERE profile_id=? AND run_id=?",
            (profile_id, search["run_id"]),
        ).fetchall()
    assert [(row["source"], row["listing_url"]) for row in sighting] == [
        ("greenhouse-official", "https://boards.greenhouse.io/synthetic-board/jobs/1"),
    ]
    saved = json.loads(search["result_json"])
    assert [page["page"] for page in saved["page_checkpoints"]] == [1]
    assert saved["page_checkpoints"][0]["counts"]["found"] == 1
    scan = health.scan_coverage(store, [profile], now=now)[profile_id]["greenhouse"]
    if interrupt:
        assert result["status"] == search["status"] == scan["outcome"] == "interrupted"
        assert saved.get("provider_checkpoints", []) == []
        assert health.occurrence_health(store)[0]["status"] == "interrupted"
    else:
        assert result["status"] == search["status"] == scan["outcome"] == "partial"
        assert result["per_provider"]["greenhouse"]["partial_error"] == "synthetic budget exhausted"
    settings["employer_watchlists"] = [{**board, "board_id": "other-fixture-board"}]
    assert health.scan_coverage(store, [profile], now=now)[profile_id] == {}


def test_empty_scan_is_complete_without_fabricating_a_sighting(tmp_path, monkeypatch):
    from src.etl.discovery import registry
    from src.etl.discovery.runner import run_discovery

    store = _store(tmp_path)
    profile = _profile(store)
    now = _utc(2026, 10, 2, 12)
    monkeypatch.setattr(registry, "provider_chain", lambda *_: ["fixture"])
    result = run_discovery([profile], "manual", store, as_of=now, provider_overrides={"fixture": lambda _: []})
    assert result["status"] == "empty"
    evidence = health.schedule_health(store, now=now)["expiry"]
    scope = next(row for row in evidence["expired"] if row["profile_id"] == profile["profile_id"])
    assert scope["observed"] is False
    assert scope["scan_status"] == "complete"
    assert scope["source_scans"]["fixture"]["run_id"] == result["run_id"]


def test_manual_cadence_is_visible_in_the_digest(tmp_path, monkeypatch):
    from src.workflow import discovery_settings

    store = _store(tmp_path)
    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    monkeypatch.setattr(discovery_settings, "load_discovery_settings",
                        lambda: {"enabled": True, "schedule": SCHEDULE, "cadence": "manual"})
    state = health.schedule_health(store)
    assert state["enabled"] is False
    assert state["schedule_state"] == "manual"
    assert state["next_occurrence_utc"] == ""
    assert health.health_digest(store)["cadence"]["cadence"] == "manual"


def test_manual_success_does_not_suppress_an_interval_slot(tmp_path, monkeypatch):
    from src.workflow import discovery_scheduler as scheduler_module

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    store = _store(tmp_path)
    settings = {"enabled": True, "cadence": "interval 30m"}
    called = []

    def run(key):
        called.append(key)
        return {"status": "empty"}

    scheduler = scheduler_module.DiscoveryScheduler(
        store, schedule=SCHEDULE, settings_loader=lambda: settings,
        now_fn=lambda: _utc(2026, 10, 2, 12, 0),
        last_run_fn=lambda: _utc(2026, 10, 2, 11, 50),
        run_occurrence_fn=run,
    )
    assert scheduler.tick() == "ran"
    assert len(called) == 1
    assert occurrences.occurrence_rows(store)[0]["status"] == "empty"


def test_catch_up_uses_manual_coverage_on_the_occurrence_day(tmp_path, monkeypatch):
    from src.etl.discovery import registry
    from src.etl.discovery.scopes import claim_run
    from src.workflow import discovery_scheduler as scheduler_module

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    monkeypatch.setattr(registry, "provider_chain", lambda *_: ["fixture"])
    store = _store(tmp_path)
    _profile(store)
    profiles = store.list_discovery_profiles(enabled_only=True)
    yesterday = _utc(2026, 10, 2, 12)
    today_before_slot = _utc(2026, 10, 3, 10)
    occurrences.ensure_schedule(store, _cadence(), now=yesterday)
    for now in (yesterday, today_before_slot):
        stamp = now.isoformat()
        run, _ = claim_run(store, profiles, "manual", "free", ["fixture"], stamp)
        with store.transaction() as conn:
            conn.execute("UPDATE discovery_runs SET finished_at=? WHERE run_id=?", (stamp, run["run_id"]))
            conn.execute("UPDATE discovery_search_runs SET status='empty' WHERE run_id=?", (run["run_id"],))
    scheduler = scheduler_module.DiscoveryScheduler(
        store, schedule=SCHEDULE, now_fn=lambda: today_before_slot,
        settings_loader=lambda: {"enabled": True},
        run_occurrence_fn=lambda _: pytest.fail("covered catch-up called a provider"),
    )
    assert scheduler.tick() == "not_due"
    assert occurrences.occurrence_rows(store)[0]["status"] == "satisfied"


def test_runner_setup_exception_closes_the_search_and_occurrence(tmp_path, monkeypatch):
    from src.etl.discovery import registry
    from src.workflow import discovery_scheduler as scheduler_module

    def setup_fails(*args, **kwargs):
        raise RuntimeError("synthetic provider setup error")

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    monkeypatch.setattr(registry, "provider_chain", lambda *_: ["fixture"])
    monkeypatch.setattr(registry, "build_providers", setup_fails)
    store = _store(tmp_path)
    _profile(store)
    scheduler = scheduler_module.DiscoveryScheduler(
        store, schedule=SCHEDULE, now_fn=lambda: _utc(2026, 10, 2, 12),
        settings_loader=lambda: {"enabled": True},
    )
    assert scheduler.tick() == "failed"
    row = occurrences.occurrence_rows(store)[0]
    search = occurrences.search_run_for_request(store, row["request_key"])
    assert search["status"] == row["status"] == "failed"
    assert search["run_id"] == row["run_id"]
    assert json.loads(search["result_json"])["error"] == "run raised"

def test_real_scheduled_runner_records_empty_and_finishes_both_ledgers(tmp_path, monkeypatch):
    from src.etl.discovery import registry
    from src.workflow import discovery_scheduler as scheduler_module

    class FixtureProvider:
        def search(self, _):
            return []

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    monkeypatch.setattr(registry, "provider_chain", lambda *_: ["fixture"])
    monkeypatch.setattr(registry, "build_providers", lambda *_args, **_kwargs: [FixtureProvider()])
    store = _store(tmp_path)
    _profile(store)
    scheduler = scheduler_module.DiscoveryScheduler(
        store, schedule=SCHEDULE, now_fn=lambda: _utc(2026, 10, 2, 12),
        settings_loader=lambda: {"enabled": True},
    )
    assert scheduler.tick() == "ran"
    row = occurrences.occurrence_rows(store)[0]
    search = occurrences.search_run_for_request(store, row["request_key"])
    assert row["status"] == search["status"] == "empty"
    assert row["run_id"] == search["run_id"]
    assert store.get_discovery_run(row["run_id"])["finished_at"]


@pytest.mark.parametrize("changed", [False, True])
def test_daily_manual_coverage_must_match_current_watchlists(tmp_path, monkeypatch, changed):
    from src.etl.discovery import registry
    from src.etl.discovery.providers.official_feeds import watchlist_digest
    from src.etl.discovery.scopes import claim_run
    from src.workflow import discovery_scheduler as scheduler_module

    monkeypatch.setenv("GCE_ENABLE_DISCOVERY", "1")
    monkeypatch.setattr(registry, "provider_chain", lambda *_: ["greenhouse"])
    store = _store(tmp_path)
    _profile(store)
    profiles = store.list_discovery_profiles(enabled_only=True)
    board = {"provider": "greenhouse", "board_id": "synthetic-board", "employer": "Fixture", "enabled": True}
    boards = [board]
    stamp = _utc(2026, 10, 2, 10, 30).isoformat()
    run, _ = claim_run(store, profiles, "manual", "free", ["greenhouse"], stamp)
    result = {"per_provider": {"greenhouse": {"requests": [
        {"watchlist_digest": watchlist_digest("greenhouse", boards)} for _ in profiles
    ]}}}
    with store.transaction() as conn:
        conn.execute("UPDATE discovery_runs SET finished_at=? WHERE run_id=?", (stamp, run["run_id"]))
        conn.execute("UPDATE discovery_search_runs SET status='empty', result_json=? WHERE run_id=?",
                     (json.dumps(result), run["run_id"]))
    if changed:
        boards = [{**board, "board_id": "other-fixture-board"}]
    scheduler = scheduler_module.DiscoveryScheduler(
        store, schedule=SCHEDULE, now_fn=lambda: _utc(2026, 10, 2, 12),
        settings_loader=lambda: {"enabled": True, "employer_watchlists": boards},
        run_occurrence_fn=lambda _: {"status": "empty"},
    )
    assert scheduler.tick() == ("ran" if changed else "not_due")
    assert occurrences.occurrence_rows(store)[0]["status"] == ("empty" if changed else "satisfied")
