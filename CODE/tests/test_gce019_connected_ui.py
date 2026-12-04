"""Local route controls for the connected workflow pages."""

import json
from http.client import HTTPConnection
from threading import Thread

import pytest
from playwright.sync_api import expect, sync_playwright

from src.db.workflow_store import WorkflowStore
from src.workflow import ui_server
from src.workflow.domain import ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState


@pytest.fixture
def connected(tmp_path):
    store = WorkflowStore(tmp_path / "state.sqlite")
    workflow = WorkflowState(workflow_id="local-synthetic", execution_mode=ExecutionMode.UI,
                             target_country=TargetCountry.US,
                             initiator=WorkflowInitiator(source=InitiatorSource.UI))
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow})
    ui_server.set_ui_workflow_context(ui_server.build_ui_workflow_context(store=store))
    try:
        yield store, workflow
    finally:
        ui_server.set_ui_workflow_context(None)


@pytest.mark.parametrize("page", ["tracking", "receipts", "match", "health"])
def test_connected_page_and_script_are_served(connected, page):
    status, content_type, html = ui_server.route_get("/" + page)
    assert status == 200 and "text/html" in content_type
    assert f'/static/pages/{page}.js'.encode() in html
    assert ui_server.route_get(f"/static/pages/{page}.js")[0] == 200
    assert ui_server.route_get("/static/styles/pages.css")[0] == 200


def test_tracking_rejects_stale_edit_and_receipts_use_same_projection(connected):
    store, workflow = connected
    path = f"/api/workflows/{workflow.workflow_id}/tracking"
    current = json.loads(ui_server.route_get(path)[2])
    update = {"kind": "outcome", "outcome": "interview", "expected_revision": "stale"}
    assert ui_server.route_post(path, update)[0] == 409
    assert not store.list_events(workflow_id=workflow.workflow_id)
    response = ui_server.route_post(path, {**update, "expected_revision": current["tracking_revision"]})
    assert response[0] == 200
    assert json.loads(response[2])["tracking_revision"] != current["tracking_revision"]
    assert ui_server.route_post(path, {**update, "outcome": "offer",
                                     "expected_revision": current["tracking_revision"]})[0] == 409
    receipt_path = f"/api/workflows/{workflow.workflow_id}/receipts"
    receipts = json.loads(ui_server.route_get(receipt_path)[2])
    assert receipts["outcomes"]["state"] == "interview"
    assert receipts["receipts"] == [] and receipts["submission_claim"] is None
    assert ui_server.route_get("/api/workflows/unknown/receipts")[0] == 404


def test_health_and_missing_assessment_are_honest(connected):
    _, workflow = connected
    status, _, raw = ui_server.route_get("/api/health/components")
    assert status == 200
    health = json.loads(raw)
    assert health["components"]["ui"]["state"] == "ok"
    assert "path" not in health["components"]["database"]
    assert ui_server.route_get(f"/api/workflows/{workflow.workflow_id}/match")[0] == 404


@pytest.fixture
def connected_http(connected):
    with ui_server.make_server() as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def _http(port, method, path, *, headers=None, payload=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    headers = dict(headers or {})
    if payload is not None:
        headers["Content-Type"] = "application/json"
    try:
        connection.request(method, path, json.dumps(payload) if payload is not None else None, headers)
        response = connection.getresponse()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("view,expected", [("tracking", 200), ("receipts", 200), ("match", 404)])
def test_private_workflow_http_reads_and_preflights_require_local_same_origin(connected, connected_http, view, expected):
    _, workflow = connected
    path = f"/api/workflows/{workflow.workflow_id}/{view}"
    port = connected_http
    origin = f"http://127.0.0.1:{port}"
    for method in ("GET", "OPTIONS", "POST", "PATCH"):
        for headers in ({"Origin": "https://other.example.invalid"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Host": "other.example.invalid"}):
            status, response_headers, body = _http(port, method, path, headers=headers)
            assert status == 403
            assert b"local same-origin session" in body
            assert response_headers["cache-control"] == "private, no-store"
            assert not any(name.startswith("access-control-allow-") for name in response_headers)
    for headers in ({}, {"Origin": origin, "Sec-Fetch-Site": "same-origin"}):
        status, response_headers, _ = _http(port, "GET", path, headers=headers)
        assert status == expected
        assert response_headers["cache-control"] == "private, no-store"
        assert not any(name.startswith("access-control-allow-") for name in response_headers)


def test_tracking_http_cross_origin_write_has_no_effect(connected, connected_http):
    store, workflow = connected
    port = connected_http
    path = f"/api/workflows/{workflow.workflow_id}/tracking"
    origin = f"http://127.0.0.1:{port}"
    status, _, body = _http(port, "GET", path, headers={"Origin": origin})
    assert status == 200
    payload = {"kind": "note", "text": "Synthetic private note",
               "expected_revision": json.loads(body)["tracking_revision"]}
    before = store.list_events(workflow_id=workflow.workflow_id)
    status, headers, _ = _http(port, "POST", path, headers={"Origin": "https://other.example.invalid"}, payload=payload)
    assert status == 403
    assert "access-control-allow-origin" not in headers
    assert store.list_events(workflow_id=workflow.workflow_id) == before
    status, headers, body = _http(port, "POST", path, headers={"Origin": origin}, payload=payload)
    assert status == 200
    assert json.loads(body)["projection"]["notes"][0]["text"] == payload["text"]
    assert headers["cache-control"] == "private, no-store"
    assert "access-control-allow-origin" not in headers


def test_chromium_keeps_draft_on_stale_write_and_reuses_saved_state(connected):
    store, workflow = connected
    with ui_server.make_server() as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                page = browser.new_page()
                root = f"http://127.0.0.1:{server.server_port}"
                page.goto(root + "/tracking")
                expect(page.locator("#note-submit")).to_be_disabled()
                page.locator("#workflow-id").fill(workflow.workflow_id)
                page.locator("#lookup-submit").click()
                expect(page.locator("#note-submit")).to_be_enabled()
                note = page.locator("[name=note_text]")
                note.fill("Synthetic follow-up note")
                current = store.load_graph_state(workflow.workflow_id)["workflow"]
                changed = current.model_copy(update={"updated_at": "2026-11-20T23:01:00+00:00"})
                store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": changed})
                page.locator("#note-submit").focus()
                page.keyboard.press("Enter")
                expect(page.locator("#tracking-alert")).to_contain_text("Workflow changed")
                expect(page.locator("#tracking-alert")).to_be_focused()
                expect(note).to_have_value("Synthetic follow-up note")
                assert not store.list_events(workflow_id=workflow.workflow_id)
                page.reload()
                expect(note).to_have_value("Synthetic follow-up note")
                page.locator("#lookup-submit").click()
                expect(page.locator("#note-submit")).to_be_enabled()
                page.locator("#note-submit").click()
                expect(page.locator("#tracking-status")).to_have_text("Note recorded.")
                expect(page.locator("#tracking-panel")).to_contain_text("Synthetic follow-up note")
                browser.close()
        finally:
            server.shutdown()
            thread.join()
