"""Synthetic discovery-to-import-to-resumed-preparation regression."""
from datetime import datetime, timezone
import pytest

from src.db.workflow_store import WorkflowStore
from src.etl.discovery.ledger import merge_hits
from src.etl.discovery.providers.base import hits_from_job_records
from src.etl.discovery.providers.jobspy_p import build_jobspy_request
from src.etl.discovery.ledger import load_discovery_scoring
from src.etl.jobspy_adapter import VendoredJobSpyAdapter
from src.etl.discovery.resolution import DestinationResolver, ResolutionResult
from src.workflow import ui_server as ui
from src.workflow.application_preparation import ApplicationPreparationService
from test_destination_resolution import SOURCE, POSTING, APPLY, IDENTITY, page, proof_pages
from test_discovery_import import _fake_analysis
from test_w19_session_resume import _RecordingBridge, _state


class _LeverHandoffBridge:
    """Record the dedicated bridge calls for a verified destination with a drifted form."""

    def __init__(self):
        self.calls = []

    def open(self, url, *, session_id, lever_preparation, storage_state=None):
        assert lever_preparation is True
        assert storage_state is None
        self.calls.append(("open", url))
        return {"url": url, "session_id": session_id}

    def lever_observe(self):
        self.calls.append(("lever_observe",))
        return {"url": APPLY, "kind": "unknown"}

    def session_info(self):
        self.calls.append(("session_info",))
        return {"storage_state": _state("synthetic")}

    def close(self):
        self.calls.append(("close",))


@pytest.mark.parametrize("ats", ("lever", "ashby"))
def test_verified_discovery_import_resumes_preparation_with_same_proof(tmp_path, monkeypatch, ats):
    from src.etl import jd_extraction
    monkeypatch.setattr(jd_extraction, "default_http_fetcher", lambda *a, **kw: "")
    monkeypatch.setattr(jd_extraction, "default_browser_fetcher", lambda *a, **kw: "")
    monkeypatch.setattr(ui, "_run_url_import", lambda url: _fake_analysis(url))
    monkeypatch.setenv("GCE_APPLY_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.delenv("GCE_APPLY_PERSIST_SESSIONS", raising=False)
    now = datetime.now(timezone.utc)
    if ats == "lever":
        posting, apply_url, identity = POSTING, APPLY, IDENTITY
    else:
        # A recognized, non-dedicated ATS host keeps the generic session
        # round-trip this case asserts; the dedicated Ashby path is covered by
        # CODE/tests/test_ashby_*.py.
        posting = "https://job-boards.greenhouse.io/acme/jobs/123"
        apply_url = posting + "/apply"
        identity = IDENTITY.model_copy(update={
            "issuer": "greenhouse:job-boards.greenhouse.io:acme",
            "requisition_id": "123",
        })
    pages = {
        SOURCE: page(SOURCE, "unknown", identity=identity, observed_at=now),
        posting: page(posting, apply_links=(apply_url,), identity=identity, observed_at=now),
        apply_url: page(apply_url, "application", identity=identity, observed_at=now),
    }
    store = WorkflowStore(tmp_path / "state.sqlite")
    raw = {"id": "123", "site": "linkedin", "title": "Data Engineer", "company": "Acme",
        "job_url": SOURCE, "job_url_direct": posting,
        "description": "Python SQL requirements for a synthetic data engineer"}
    scoring, roles = load_discovery_scoring()
    adapter = VendoredJobSpyAdapter(scoring, roles, scrape_jobs_func=lambda **_: [raw])
    request = build_jobspy_request({"role_query": "data engineer", "country_code": "US", "sites": ["linkedin"]})
    records = adapter.search(request)
    assert len(records) == 1 and records[0].job_url == SOURCE and records[0].job_url_direct == posting
    hit = hits_from_job_records(records)[0]
    assert hit.job_url == SOURCE and hit.job_url_direct == posting and hit.provider_id == "123"
    assert hit.jd_refs
    pages = {url: page.model_copy(update={"jd_refs": tuple(hit.jd_refs)}) for url, page in pages.items()}
    resolver = DestinationResolver(fetcher=pages.get, clock=lambda: now)
    merge_hits([hit], store=store, profile_id="data-engineer-us", run_id="test", threshold=0,
        fetcher=lambda u: None, as_of=now.isoformat(),
        destination_resolver=lambda obs: resolver.resolve(obs, expected_identity=identity))
    saved = store.get_discovery_job(SOURCE)
    proof = ResolutionResult.model_validate(saved["destination_resolution"])
    assert proof.application_verified and proof.apply_url == apply_url
    assert proof.identity == identity
    assert proof.observation.job_url == SOURCE and proof.observation.job_url_direct == posting
    assert proof.observation.provider_id == "123" and proof.observation.jd_refs
    context = ui.build_ui_workflow_context(store=store)
    status, payload = ui._discovery_import_execute_for(context, saved, {})
    assert status == 200, payload
    workflow_id = payload["workflow_id"]
    wf = store.load_graph_state(workflow_id)["workflow"]
    assert any(a["kind"] == "destination_proof" for a in store.list_artifacts(workflow_id))
    storage = _state("synthetic")
    bridges = []
    def bridge_factory(_):
        bridge = _LeverHandoffBridge() if ats == "lever" else _RecordingBridge(storage)
        bridges.append(bridge)
        return bridge
    prep = ApplicationPreparationService(store, bridge_factory=bridge_factory,
        job_lookup=context.job_lookup, profile_provider=lambda _: None, notify=False)
    assert prep._resolve_destination(wf) == apply_url
    first = prep.prepare(workflow_id)
    if ats == "ashby":
        assert first.session_info.get("saved"), first
    reloaded = store.load_graph_state(workflow_id)["workflow"]
    assert prep._resolve_destination(reloaded) == apply_url
    second = prep.prepare(workflow_id)
    if ats == "ashby":
        assert second.session_info.get("resumed"), second
        assert bridges[-1].opened_storage == storage
    else:
        assert len(bridges) == 2
        for result, bridge in zip((first, second), bridges):
            assert result.status == "NEEDS_INPUT", result
            assert "owned application form is unverified" in result.reason
            assert not result.submitted
            assert result.session_info["saved"] is False
            assert result.session_info["resumed"] is False
            assert bridge.calls == [("open", apply_url), ("lever_observe",), ("close",)]
        assert not list((tmp_path / "sessions").glob("*.json"))


@pytest.mark.parametrize("provider", ["jobspy:linkedin", "serpapi-google-jobs", "official-feed", "manual"])
@pytest.mark.parametrize("verified", [False, True])
def test_provider_sightings_use_same_proof_and_import_gate(tmp_path, monkeypatch, provider, verified):
    from src.etl.discovery.providers.base import DiscoveryHit
    from src.etl import jd_extraction
    monkeypatch.setattr(jd_extraction, "default_http_fetcher", lambda *a, **kw: "")
    monkeypatch.setattr(jd_extraction, "default_browser_fetcher", lambda *a, **kw: "")
    monkeypatch.setattr(ui, "_run_url_import", lambda url: _fake_analysis(url))
    now = datetime.now(timezone.utc)
    pages = {u: p.model_copy(update={"observed_at": now}) for u, p in proof_pages().items()}
    resolver = DestinationResolver(fetcher=pages.get if verified else lambda _: None, clock=lambda: now)
    store = WorkflowStore(tmp_path / "provider.sqlite")
    hit = DiscoveryHit(title="Data Engineer", company="Acme", location="", listing_url=SOURCE,
        source=provider, provider=provider, provider_id="123", job_url=SOURCE,
        job_url_direct=POSTING, apply_url_hint=POSTING, jd_refs=("jd:source-123",))
    merge_hits([hit], store=store, profile_id="data-engineer-us", run_id="test", threshold=0,
        fetcher=lambda _: None, as_of=now.isoformat(),
        destination_resolver=lambda obs: resolver.resolve(obs, expected_identity=IDENTITY))
    saved = store.get_discovery_job(SOURCE)
    result = ResolutionResult.model_validate(saved["destination_resolution"])
    assert result.application_verified is verified
    status, payload = ui._discovery_import_execute_for(ui.build_ui_workflow_context(store=store), saved, {})
    if verified:
        assert status == 200, payload
        assert any(row["kind"] == "destination_proof" for row in store.list_artifacts(payload["workflow_id"]))
    else:
        assert status == 409 and payload["error_code"] == "destination_unverified"
        assert not store.list_cases()
