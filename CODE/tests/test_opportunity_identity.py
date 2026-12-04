"""Persisted identity, destination history and reversible decisions."""
from pathlib import Path
from unittest.mock import patch

import pytest

from destination_test_support import synthetic_proof
from src.db.migrate import MIGRATIONS_DIR, run_migrations
from src.db.workflow_store import WorkflowStore
from src.etl.discovery.ledger import merge_hits
from src.etl.discovery.providers.base import DiscoveryHit
from src.etl.opportunity_identity import url_requisition
from src.etl.url_import import URLJobAnalysis
from src.workflow import ui_server


SOURCE = "https://www.linkedin.com/jobs/view/9001"
OTHER = "https://www.indeed.com/viewjob?jk=source2"
POSTING = "https://jobs.lever.co/acme/req-1"
APPLY = POSTING + "/apply"


def hit(source=SOURCE, provider="source-a", provider_id="a1"):
    return DiscoveryHit("Data Engineer", "Acme", "", source, provider,
                        provider=provider, provider_id=provider_id, jd_refs=("jd:synthetic",))


def record(store, hits, targets, *, run="r", seen=None, delta=False):
    return merge_hits(hits, store=store, profile_id="data-engineer-us", run_id=run, country="US",
        threshold=-100, scoring_config={"scores": {}, "priority": {}}, role_keywords=["Data Engineer"],
        delta_seen=seen, delta_only=delta,
        destination_resolver=lambda obs: synthetic_proof(targets[obs.source_url], source=obs.source_url, observation=obs))


def test_proven_cross_provider_delta_and_changed_destination_keep_history(tmp_path):
    db = tmp_path / "workflow.sqlite"
    store = WorkflowStore(db)
    seen = set()
    first = record(store, [hit()], {SOURCE: POSTING}, seen=seen)
    second = record(store, [hit(OTHER, "source-b", "b2")], {OTHER: POSTING}, seen=seen, delta=True)
    before = store.get_discovery_job(SOURCE)
    assert first["new"] == second["delta_filtered"] == 1
    assert len(store.list_discovery_jobs("all")) == 1
    assert before["listing_urls"] == [SOURCE, OTHER]
    record(store, [hit()], {SOURCE: APPLY}, run="r2")
    saved = WorkflowStore(db).get_discovery_job(SOURCE)
    assert saved["opportunity_id"] == before["opportunity_id"]
    resolutions = saved["destination_resolutions"]
    assert [proof["apply_url"] for proof in resolutions] == [APPLY, POSTING, POSTING]
    assert [proof["source_url"] for proof in resolutions] == [SOURCE, OTHER, SOURCE]
    assert [proof["observation"]["provider_id"] for proof in resolutions] == ["a1", "b2", "a1"]
    assert all(proof["observation"]["jd_refs"] == ["jd:synthetic"] for proof in resolutions)


def test_replacement_opens_review_and_repost_does_not_merge(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite")
    record(store, [hit()], {SOURCE: POSTING})
    original = store.get_discovery_job(SOURCE)
    record(store, [hit()], {SOURCE: POSTING.replace("req-1", "req-2")}, run="r2")
    rows = store.list_discovery_jobs("all")
    assert len(rows) == 2
    new_key = next(row["canonical_apply_url"] for row in rows if row["canonical_apply_url"] != SOURCE)
    replacement = store.get_discovery_job(new_key)
    original_id, replacement_id = original["opportunity_id"], replacement["opportunity_id"]
    assert replacement_id != original_id
    assert replacement["identity_review"][0]["related_id"] == original_id
    assert store.get_discovery_job(SOURCE)["destination_resolution"] == original["destination_resolution"]
    with pytest.raises(ValueError, match="different proven"):
        store.decide_opportunity("merge", replacement_id, original_id, actor="reviewer", reason="Review", evidence=["review:1"])
    decision = store.decide_opportunity("repost", replacement_id, original_id, actor="reviewer",
                                        reason="Employer confirmed a replacement requisition", evidence=["review:2"])
    assert store.get_opportunity(replacement_id)["members"] == [replacement_id]
    assert not store.get_discovery_job(new_key)["identity_review"]
    store.reverse_opportunity_decision(decision, actor="reviewer", reason="Reopen review")
    assert store.get_discovery_job(new_key)["identity_review"]


def test_approved_issuer_alias_merge_and_reversal_persist(tmp_path):
    db = tmp_path / "workflow.sqlite"
    store = WorkflowStore(db)
    record(store, [hit(), hit(OTHER, "source-b", "b2")],
           {SOURCE: POSTING, OTHER: POSTING.replace("jobs.lever.co", "lever.co")})
    left, right = (store.get_discovery_job(url)["opportunity_id"] for url in (SOURCE, OTHER))
    assert left != right
    decision = store.decide_opportunity("merge", left, right, actor="reviewer",
        reason="Issuer alias documented by employer", evidence=["official:alias"])
    store = WorkflowStore(db)
    assert set(store.get_opportunity(left)["ledger_keys"]) == {SOURCE, OTHER}
    assert store.get_discovery_job(OTHER)["opportunity_id"] == right
    store.reverse_opportunity_decision(decision, actor="reviewer", reason="Alias proof withdrawn")
    assert store.get_opportunity(left)["ledger_keys"] == [SOURCE]
    assert store.get_opportunity(right)["ledger_keys"] == [OTHER]
    assert len(store.get_opportunity(left)["decisions"]) == 2


def test_legacy_url_and_import_link_preserved_when_exact_source_resolves(tmp_path):
    db = tmp_path / "workflow.sqlite"
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    for file in Path(MIGRATIONS_DIR).glob("*.sql"):
        if int(file.name.split("_", 1)[0]) > 24:
            continue
        (legacy / file.name).write_bytes(file.read_bytes())
    assert run_migrations(db, migrations_dir=legacy).schema_version == 24
    store = WorkflowStore(db, auto_initialize=False)
    # Seed only the legacy shape, with no proof or manufactured observation.
    with store.transaction() as conn:
        conn.execute("""INSERT INTO discovery_jobs(canonical_apply_url,listing_urls,imported_workflow_id,first_seen_at,last_seen_at)
                      VALUES (?,?,'old-workflow','2026-09-01','2026-09-01')""", (POSTING, '["' + SOURCE + '"]'))
        conn.execute("INSERT INTO discovery_imports VALUES ('old-workflow',?,'2026-09-01')", (POSTING,))
    store = WorkflowStore(db)
    original = store.get_discovery_job(POSTING)
    assert original["destination_status"] == "UNVERIFIED"
    assert original["destination_resolutions"] == []
    record(store, [hit()], {SOURCE: APPLY})
    updated = store.get_discovery_job(POSTING)
    assert updated["opportunity_id"] == original["opportunity_id"]
    assert updated["imported_workflow_id"] == "old-workflow"
    assert updated["destination_resolution"]["apply_url"] == APPLY
    assert store.list_discovery_import_workflow_ids() == ["old-workflow"]


def test_conflicting_greenhouse_identifiers_have_no_qualified_identity():
    posting = "https://boards.greenhouse.io/acme/jobs/41"
    assert url_requisition(posting + "?gh_jid=41") == ("greenhouse:boards.greenhouse.io:acme", "41")
    assert url_requisition(posting + "?gh_jid=42") is None
    assert url_requisition(posting + "?gh_jid=41&gh_jid=42") is None


def test_same_title_different_issuer_and_missing_refs_stay_distinct(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite")
    jobs = [dict(company=company, title="Engineer", country="US",
                 url=f"https://boards.greenhouse.io/{company}/jobs/41")
            for company in ("acme", "other")]
    jobs += [dict(company="Acme", title="Engineer", country="US",
                  url="https://manual.local/acme-engineer", job_description=jd)
             for jd in ("First source", "Another source")]
    first = store.ingest_jobs_atomic(jobs, source="test")
    assert first.created == 4
    second = store.ingest_jobs_atomic(jobs, source="test")
    assert second.unchanged == 4
    assert len(store.list_jobs()) == 4


def test_import_reuse_does_not_rebind_existing_application_proof(tmp_path):
    from types import SimpleNamespace

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    ctx = SimpleNamespace(store=store)
    body = dict(country="US", start_mode="queued")
    record(store, [hit()], {SOURCE: POSTING})
    with patch.object(ui_server, "_run_url_import", side_effect=lambda url:
            URLJobAnalysis(url, "Acme", "Data Engineer", "Synthetic JD", (), "synthetic", 1)):
        code, first = ui_server._discovery_import_one_for(ctx, store.get_discovery_job(SOURCE), body)
    assert code == 200, first
    workflow_id = first["workflow_id"]
    artifacts = store.list_artifacts(workflow_id)
    code, reused = ui_server._discovery_import_one_for(ctx, store.get_discovery_job(SOURCE), body)
    assert code == 200 and reused["reused"] and reused["workflow_id"] == workflow_id
    record(store, [hit()], {SOURCE: APPLY}, run="r2")
    code, conflict = ui_server._discovery_import_one_for(ctx, store.get_discovery_job(SOURCE), body)
    assert code == 409 and conflict["error_code"] == "destination_changed_review"
    assert store.list_artifacts(workflow_id) == artifacts
    assert store.get_discovery_job(SOURCE)["imported_workflow_id"] == workflow_id
    assert len(store.list_cases()) == 1


def test_case_selection_across_merge_is_exact_and_reversible(tmp_path):
    from src.workflow.intake_coordinator import IntakeConflict, lookup_job, reserve_case

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    options = {"country": "US"}
    jobs = [
        dict(company="Acme", title="Engineer", country="US", url=url)
        for url in (SOURCE, OTHER)
    ]
    store.ingest_jobs_atomic(jobs, source="test")
    left, right = [lookup_job(store, item["job_id"]) for item in store.list_jobs()]
    left_case, _, _ = reserve_case(store, left, options)
    right_case, _, _ = reserve_case(store, right, options)
    with store._read() as conn:
        owners = [row["opportunity_id"] for row in conn.execute("SELECT opportunity_id FROM opportunity_jobs")]
    decision = store.decide_opportunity("merge", *owners, actor="reviewer",
        reason="Employer confirmed syndication", evidence=["official:syndication"])
    with pytest.raises(IntakeConflict, match="Select an exact case"):
        reserve_case(store, left, {**options, "operation_key": "fresh-case-selection"})
    matched, _, created = reserve_case(store, left, {**options, "application_case_id": right_case.application_case_id})
    assert not created and matched.workflow_id == right_case.workflow_id
    store.reverse_opportunity_decision(decision, actor="reviewer", reason="Correct association")
    with pytest.raises(IntakeConflict, match="does not belong"):
        reserve_case(store, left, {**options, "application_case_id": right_case.application_case_id,
                                   "operation_key": "fresh-selection-after-reversal"})
    assert {row["workflow_id"] for row in store.list_cases()} == {left_case.workflow_id, right_case.workflow_id}


def test_import_detects_proof_change_during_extraction(tmp_path):
    from types import SimpleNamespace

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    record(store, [hit()], {SOURCE: POSTING})

    def extract(url):
        record(store, [hit()], {SOURCE: APPLY}, run="r2")
        return URLJobAnalysis(url, "Acme", "Data Engineer", "Synthetic JD", (), "synthetic", 1)

    with patch.object(ui_server, "_run_url_import", side_effect=extract):
        code, result = ui_server._discovery_import_one_for(SimpleNamespace(store=store),
            store.get_discovery_job(SOURCE), {"country": "US", "start_mode": "queued"})
    assert code == 409 and result["error_code"] == "destination_changed_review"
    assert not store.list_cases() and not store.list_commands() and not store.list_jobs()


def test_publication_retains_normalized_provider_source(tmp_path):
    from src.etl.pipeline import job_record_to_intake_row
    import json

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    normalized = dict(company_name="Acme", job_title="Engineer", source_url=SOURCE,
                      apply_url=POSTING, job_url=SOURCE, job_url_direct=POSTING,
                      provider_id="original-id", jd_refs=["jd:1"], country="US")
    row = job_record_to_intake_row(normalized)
    store.publish_etl_batch(batch_id="batch-1", rows=[row])
    with store._read() as conn:
        sighting = conn.execute("SELECT * FROM intake_sightings").fetchone()
    assert sighting["original_url"] == SOURCE
    assert sighting["resolved_url"] == POSTING
    assert json.loads(sighting["raw_json"])["raw_source"] == normalized


def test_replay_after_merge_reversal_keeps_original_receipt_and_does_not_start(tmp_path):
    from src.workflow.intake_coordinator import IntakeConflict, lookup_job, reserve_case

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    store.ingest_jobs_atomic([dict(company="Acme", title="Engineer", country="US", url=url)
                              for url in (SOURCE, OTHER)], source="test")
    jobs = [lookup_job(store, row["job_id"]) for row in store.list_jobs()]
    with store._read() as conn:
        owners = [conn.execute("SELECT opportunity_id FROM opportunity_jobs WHERE job_id=?",
                              (job["job_id"],)).fetchone()[0] for job in jobs]
    existing, _, _ = reserve_case(store, jobs[1], {"country": "US"}, mode="queued")
    merge = store.decide_opportunity("merge", *owners, actor="reviewer",
        reason="Source equivalence", evidence=["source:evidence"])
    options = {"country": "US", "operation_key": "stable-operation"}
    reused, result, created = reserve_case(store, jobs[0], options, mode="queued")
    assert not created and reused.workflow_id == existing.workflow_id
    store.reverse_opportunity_decision(merge, actor="reviewer", reason="Correct source association")
    with pytest.raises(IntakeConflict, match="prior request"):
        reserve_case(store, jobs[0], options, mode="queued")
    assert len(store.list_cases()) == len(store.list_commands()) == 1
    with store._read() as conn:
        receipt = conn.execute("SELECT workflow_id FROM intake_operations WHERE operation_id=?",
                               (result["operation_id"],)).fetchone()
    assert receipt["workflow_id"] == existing.workflow_id


def test_shared_apply_navigation_preserves_distinct_publication_sources(tmp_path):
    from src.etl.pipeline import job_record_to_intake_row

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    navigation = "https://careers.example.org/apply"
    records = [dict(company_name="Acme", job_title="Engineer", country="Unknown",
                    source_url=url, apply_url=navigation, provider_id=str(index))
               for index, url in enumerate((SOURCE, OTHER), 1)]
    rows = [job_record_to_intake_row(record) for record in records]
    publication = store.publish_etl_batch(batch_id="publish", rows=rows)
    assert publication["created"] == 2
    with store._read() as conn:
        sightings = conn.execute("SELECT * FROM intake_sightings").fetchall()
        owners = conn.execute("SELECT opportunity_id FROM opportunity_jobs").fetchall()
    assert {row["original_url"] for row in sightings} == {SOURCE, OTHER}
    assert {row["resolved_url"] for row in sightings} == {navigation}
    assert {row["destination_country_code"] for row in sightings} == {""}
    assert len({row["opportunity_id"] for row in owners}) == 2


def test_similar_unverified_sources_stay_distinct_and_enter_review(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite")
    hits = [hit(), hit(OTHER, "source-b", "b2")]
    merge_hits(hits, store=store, profile_id="data-engineer-us", run_id="r", threshold=-100,
               scoring_config={"scores": {}, "priority": {}}, role_keywords=["Data Engineer"])
    left, right = (store.get_discovery_job(url) for url in (SOURCE, OTHER))
    assert left["opportunity_id"] != right["opportunity_id"]
    assert left["identity_review"] == right["identity_review"]
    assert len(left["identity_review"]) == 1
    assert left["destination_resolution"]["state"] != "VERIFIED_APPLICATION_DESTINATION"
    record(store, hits, {SOURCE: POSTING, OTHER: POSTING}, run="r2")
    owner = store.get_opportunity(left["opportunity_id"])
    assert set(owner["members"]) == {left["opportunity_id"], right["opportunity_id"]}
    assert set(owner["ledger_keys"]) == {SOURCE, OTHER}
    assert not owner["review"]


def test_repeated_proven_provider_alias_remains_stable_when_proof_is_unavailable(tmp_path):
    store = WorkflowStore(tmp_path / "workflow.sqlite")
    hits = [hit(provider="syndicator", provider_id="p1"),
            hit(OTHER, "syndicator", "p2")]
    record(store, hits, {SOURCE: POSTING, OTHER: POSTING})
    owner = store.get_discovery_job(SOURCE)["opportunity_id"]
    merge_hits(hits[:1], store=store, profile_id="data-engineer-us", run_id="repeat", threshold=-100,
               scoring_config={"scores": {}, "priority": {}}, role_keywords=["Data Engineer"])
    saved = store.get_discovery_job(SOURCE)
    assert saved["opportunity_id"] == owner
    assert not saved["identity_review"]
    assert len(saved["destination_resolutions"]) == 3
    assert len(store.list_discovery_jobs("all")) == 1
    conflicting = hit(provider="syndicator", provider_id="new-id")
    merge_hits([conflicting], store=store, profile_id="data-engineer-us", run_id="conflict", threshold=-100,
               scoring_config={"scores": {}, "priority": {}}, role_keywords=["Data Engineer"])
    assert len(store.list_discovery_jobs("all")) == 2
    assert store.get_discovery_job(SOURCE)["identity_review"]


@pytest.mark.parametrize("verified_first", [True, False])
def test_shared_hint_with_one_proven_identity_opens_review(tmp_path, verified_first):
    from dataclasses import replace

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    confirmed = replace(hit(), job_url_direct=POSTING)
    unresolved = replace(hit(OTHER, "source-b", "b2"), job_url_direct=POSTING)

    def add_confirmed():
        record(store, [confirmed], {SOURCE: POSTING})

    def add_unresolved():
        merge_hits([unresolved], store=store, profile_id="data-engineer-us", run_id="unproved", threshold=-100,
                   scoring_config={"scores": {}, "priority": {}}, role_keywords=["Data Engineer"])

    steps = [add_confirmed, add_unresolved]
    for step in (steps if verified_first else reversed(steps)):
        step()
    left, right = (store.get_discovery_job(url) for url in (SOURCE, OTHER))
    assert left["opportunity_id"] != right["opportunity_id"]
    assert len(left["identity_review"]) == 1 and left["identity_review"] == right["identity_review"]
    assert left["destination_resolution"]["state"] == "VERIFIED_APPLICATION_DESTINATION"
    assert right["destination_resolution"]["state"] != "VERIFIED_APPLICATION_DESTINATION"
