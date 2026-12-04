"""Maintained controls for the server-owned résumé render specification.

All inputs are synthetic and local. No approval, submission, provider or
employer action is performed. No existing assertion, skip or timeout is
weakened here.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.workflow import artifacts, ui_server
from src.workflow.approval_readiness import RENDER_SPEC_CHANGED, package_identity, readiness
from src.workflow.artifacts import (
    RenderSpecError,
    normalize_fonts,
    normalize_pdf_metadata,
    render_spec_digest,
    render_spec_from_draft,
    render_template_sample,
    validate_template_html,
)


TEMPLATE_ROOT = Path(__file__).resolve().parents[2] / "config" / "templates"


def _shipped(region: str) -> str:
    name = "cv-template-eu.html" if region == "EU" else "cv-template.html"
    return (TEMPLATE_ROOT / name).read_text(encoding="utf-8")


def test_font_settings_allowlist_bounds_and_defaults() -> None:
    cleaned = normalize_fonts({"family": "Arial", "body_pt": "10", "name_pt": 20})
    assert cleaned["family"] == "Arial"
    assert cleaned["body_pt"] == 10.0
    assert cleaned["name_pt"] == 20.0
    assert cleaned["entry_pt"] == artifacts.DEFAULT_RENDER_FONTS["entry_pt"]
    with pytest.raises(RenderSpecError, match="unsupported font family"):
        normalize_fonts({"family": "Comic Sans MS"})
    with pytest.raises(RenderSpecError, match="body_pt"):
        normalize_fonts({"body_pt": 99})
    with pytest.raises(RenderSpecError, match="unknown font setting"):
        normalize_fonts({"color": "red"})


def test_shipped_templates_validate_and_sample_is_synthetic_only() -> None:
    for region in ("US", "EU"):
        shell = validate_template_html(_shipped(region))
        sample = render_template_sample(shell, region=region)
        assert "Sample Candidate" in sample
        assert "{{" not in sample
        assert "Sample University" in sample
        assert "example.invalid" in sample


def test_template_validation_refuses_script_and_unknown_slots() -> None:
    shell = _shipped("US")
    with pytest.raises(RenderSpecError, match="resource-bearing|interactive"):
        validate_template_html(shell.replace("</head>", "<script>alert(1)</script></head>"))
    with pytest.raises(RenderSpecError, match="slot"):
        validate_template_html(shell.replace("{{SUMMARY_TEXT}}", "{{MADE_UP_SLOT}}"))
    with pytest.raises(RenderSpecError, match="external"):
        validate_template_html(shell.replace("</head>", "<style>@import url(http://example.invalid/x.css);</style></head>"))


def test_template_validation_refuses_external_resources_and_authored_prose() -> None:
    shell = _shipped("US")
    hostile = [
        shell.replace("</head>", '<img src="https://example.invalid/x.png"></head>'),
        shell.replace("</head>", '<a href="//example.invalid/x">external</a></head>'),
        shell.replace("</head>", '<meta http-equiv="refresh" content="0;url=http://example.invalid/"></head>'),
        shell.replace("</head>", "<style>body{background:url(//example.invalid/x)}</style></head>"),
        shell.replace("</head>", '<div style="background:url(data:image/png;base64,AAAA)"></div></head>'),
    ]
    for candidate in hostile:
        with pytest.raises(RenderSpecError, match="resource|external"):
            validate_template_html(candidate)
    injected = shell.replace("{{SUMMARY_TEXT}}", "<p>INJECTED_STATIC_FACT</p>{{SUMMARY_TEXT}}")
    with pytest.raises(RenderSpecError, match="authored text"):
        validate_template_html(injected)


def test_preview_and_publish_reject_hostile_or_static_templates(tmp_path, monkeypatch) -> None:
    from src.ingestion import country_templates

    key = "q" * 40
    monkeypatch.setenv(ui_server.TEMPLATE_ADMIN_KEY_ENV, key)
    root = tmp_path / "repo"
    config = root / "config"
    (config / "templates").mkdir(parents=True)
    (config / "templates" / "cv-template.html").write_text(_shipped("US"), encoding="utf-8")
    (config / "country_templates.yaml").write_text(
        "version: 1\ntemplates:\n  US:\n    locale: en-US\n    template_version: cv-us/v2\n"
        "    template_ref: config/templates/cv-template.html\n    page_size: Letter\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ui_server, "PROJECT_ROOT", root)
    monkeypatch.setattr(country_templates, "CONFIG_PATH", config / "country_templates.yaml")
    monkeypatch.setattr(artifacts, "CONFIG_DIR", config)
    headers = {ui_server.TEMPLATE_ADMIN_HEADER: key}
    hostile = _shipped("US").replace("</head>", '<img src="https://example.invalid/x.png"></head>')
    static = _shipped("US").replace("{{SUMMARY_TEXT}}", "<p>INJECTED_STATIC_FACT</p>{{SUMMARY_TEXT}}")
    for candidate in (hostile, static):
        for path in ("/api/admin/templates/preview", "/api/admin/templates/publish"):
            status, _, body = ui_server.route_post(
                path, {"region": "US", "html": candidate}, headers=headers,
            )
            assert status == 400 and json.loads(body)["ok"] is False
    assert list((config / "templates").glob("cv-template-us.*.html")) == []


def test_pdf_metadata_normalization_is_equal_length_and_deterministic() -> None:
    first = b"%PDF-1.4\n/CreationDate (D:20261129123456+00'00') /ModDate (D:20261129123456+00'00') /ID [<aabb> <ccdd>]\n"
    second = first.replace(b"20261129123456", b"20261130010203").replace(b"<aabb>", b"<1234>")
    normalized_first = normalize_pdf_metadata(first)
    normalized_second = normalize_pdf_metadata(second)
    assert len(normalized_first) == len(first)
    assert len(normalized_second) == len(second)
    assert normalized_first == normalized_second
    assert b"20261129" not in normalized_first
    assert b"D:20000101000000+00'00'" in normalized_first


def test_render_spec_digest_tracks_font_and_published_revision(tmp_path, monkeypatch) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "country_templates.yaml").write_text(
        "version: 1\ntemplates:\n  US:\n    locale: en-US\n    template_version: cv-us/v2\n"
        "    template_ref: config/templates/cv-template.html\n    template_revision: rev-001\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(artifacts, "CONFIG_DIR", config)
    draft = {"country": "US", "template_version": "cv-us/v2", "fonts": {"family": "Calibri"}}
    first = render_spec_from_draft(draft)
    assert first["template_revision"] == "rev-001"
    assert first["font_substitution"] is False
    changed_font = render_spec_from_draft({**draft, "fonts": {"family": "Georgia"}})
    assert render_spec_digest(first) != render_spec_digest(changed_font)
    legacy = render_spec_from_draft({**draft, "fonts": {"family": "Comic Sans MS"}})
    assert legacy["font_substitution"] is True


def test_package_identity_changes_when_only_the_render_spec_changes() -> None:
    workflow = SimpleNamespace(
        workflow_id="wf-spec", job_revision_id="rev-1", selected_profile_id="profile-1",
        candidate_profile_version=1, candidate_evidence_version="", intake_profile_binding={},
        resume_versions=[],
    )
    draft = {"draft_id": "draft-1", "digest": "sha256:same-facts",
             "country": "US", "template_version": "cv-us/v2", "fonts": {"family": "Calibri"}}
    before = package_identity(workflow, draft)
    after = package_identity(workflow, {**draft, "fonts": {"family": "Georgia"}})
    assert before["tailored_digest"] == after["tailored_digest"]
    assert before["render_spec"]["fonts"]["family"] == "Calibri"
    assert after["render_spec"]["fonts"]["family"] == "Georgia"
    assert before["render_spec_digest"] != after["render_spec_digest"]
    assert before != after


def test_existing_approval_is_not_ready_after_a_font_change(tmp_path, monkeypatch) -> None:
    from s5_test_support import package_case

    store, workflow, draft, approvals, request = package_case(tmp_path, monkeypatch)
    approvals.resolve(request.approval_id, "APPROVE")
    with store._read() as conn:
        row = dict(conn.execute(
            "SELECT * FROM approvals WHERE workflow_id=? AND status='APPROVED' LIMIT 1",
            (workflow.workflow_id,),
        ).fetchone())
    assert readiness(store, row)["ready"] is True
    current = store.latest_resume_draft(workflow.workflow_id) or {}
    store.save_resume_draft(workflow.workflow_id, {**current, "fonts": {"family": "Georgia"}})
    check = readiness(store, row)
    assert check["ready"] is False
    assert RENDER_SPEC_CHANGED in check["blockers"]


def test_template_admin_is_fail_closed_and_key_authorized(tmp_path, monkeypatch) -> None:
    key = "x" * 40
    monkeypatch.delenv(ui_server.TEMPLATE_ADMIN_KEY_ENV, raising=False)
    assert ui_server._template_admin_authorized({}) is False
    monkeypatch.setenv(ui_server.TEMPLATE_ADMIN_KEY_ENV, key)
    assert ui_server._template_admin_authorized({}) is False
    assert ui_server._template_admin_authorized({ui_server.TEMPLATE_ADMIN_HEADER: key}) is True
    status, _, body = ui_server.route_get("/api/admin/templates", headers={ui_server.TEMPLATE_ADMIN_HEADER: key})
    assert status == 200 and json.loads(body)["ok"] is True
    status, _, _ = ui_server.route_post("/api/admin/templates/publish", {"region": "US", "html": _shipped("US")})
    assert status == 403


def test_publish_creates_immutable_revisions_and_updates_only_the_pointer(tmp_path, monkeypatch) -> None:
    from src.ingestion import country_templates

    key = "y" * 40
    monkeypatch.setenv(ui_server.TEMPLATE_ADMIN_KEY_ENV, key)
    root = tmp_path / "repo"
    config = root / "config"
    (config / "templates").mkdir(parents=True)
    original = _shipped("US")
    (config / "templates" / "cv-template.html").write_text(original, encoding="utf-8")
    yaml_text = (
        "version: 1\ntemplates:\n  US:\n    locale: en-US\n    template_version: cv-us/v2\n"
        "    template_ref: config/templates/cv-template.html\n    page_size: Letter\n"
        "    margins: \"0.45in 0.6in\"\n    allowed_sections: [Summary, Education, Experience, Projects, Skills]\n"
        "  EU:\n    locale: en-GB\n    template_version: cv-eu/v2\n"
        "    template_ref: config/templates/cv-template-eu.html\n    page_size: A4\n"
        "    margins: \"0.5in 0.6in\"\n    allowed_sections: [Summary, Education, Experience, Projects, Skills]\n"
    )
    (config / "country_templates.yaml").write_text(yaml_text, encoding="utf-8")
    monkeypatch.setattr(ui_server, "PROJECT_ROOT", root)
    monkeypatch.setattr(country_templates, "CONFIG_PATH", config / "country_templates.yaml")
    monkeypatch.setattr(artifacts, "CONFIG_DIR", config)
    headers = {ui_server.TEMPLATE_ADMIN_HEADER: key}

    revised = original.replace("font-size: 9.5pt;", "font-size: 10pt;", 1)
    status, _, payload = ui_server.route_post(
        "/api/admin/templates/publish", {"region": "US", "html": revised}, headers=headers,
    )
    assert status == 200, payload
    published = json.loads(payload)
    first_path = config / "templates" / Path(published["template_ref"]).name
    assert first_path.read_text(encoding="utf-8") == validate_template_html(revised)
    assert (config / "templates" / "cv-template.html").read_text(encoding="utf-8") == original
    assert "template_revision: " + published["template_revision"] in (config / "country_templates.yaml").read_text(encoding="utf-8")
    assert "cv-template-eu.html" in (config / "country_templates.yaml").read_text(encoding="utf-8")

    status, _, replay = ui_server.route_post(
        "/api/admin/templates/publish", {"region": "US", "html": revised}, headers=headers,
    )
    assert status == 200 and json.loads(replay)["template_revision"] == published["template_revision"]
    status, _, second = ui_server.route_post(
        "/api/admin/templates/publish", {"region": "US", "html": revised.replace("font-size: 10pt;", "font-size: 10.5pt;", 1)},
        headers=headers,
    )
    assert status == 200
    assert json.loads(second)["template_revision"] != published["template_revision"]
    assert len(list((config / "templates").glob("cv-template-us.*.html"))) == 2


def test_template_preview_does_not_publish(tmp_path, monkeypatch) -> None:
    from src.ingestion import country_templates

    key = "z" * 40
    monkeypatch.setenv(ui_server.TEMPLATE_ADMIN_KEY_ENV, key)
    root = tmp_path / "repo"
    config = root / "config"
    (config / "templates").mkdir(parents=True)
    (config / "templates" / "cv-template.html").write_text(_shipped("US"), encoding="utf-8")
    (config / "country_templates.yaml").write_text(
        "version: 1\ntemplates:\n  US:\n    locale: en-US\n    template_version: cv-us/v2\n"
        "    template_ref: config/templates/cv-template.html\n    page_size: Letter\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ui_server, "PROJECT_ROOT", root)
    monkeypatch.setattr(country_templates, "CONFIG_PATH", config / "country_templates.yaml")
    monkeypatch.setattr(artifacts, "CONFIG_DIR", config)
    status, _, body = ui_server.route_post(
        "/api/admin/templates/preview", {"region": "US", "html": _shipped("US")},
        headers={ui_server.TEMPLATE_ADMIN_HEADER: key},
    )
    assert status == 200
    result = json.loads(body)
    assert result["published"] is False and "Sample Candidate" in result["html"]
    assert list((config / "templates").glob("cv-template-us.*.html")) == []


@pytest.mark.parametrize("pin_status", ["present", "missing", "changed", "legacy"])
def test_workflow_preview_uses_the_exact_registered_base(tmp_path, monkeypatch, pin_status) -> None:
    from docx import Document
    from src.ingestion.registry import BaseResumeRegistry
    from src.workflow import intake_profiles
    from src.workflow.domain import TargetCountry

    monkeypatch.setattr(artifacts, "_registry_roots", lambda: [tmp_path])
    registry = BaseResumeRegistry(tmp_path)
    for filename, name in [("first.docx", "Pinned Fixture"), ("second.docx", "Newer Fixture")]:
        document = Document()
        document.add_paragraph(name, style="Title")
        document.add_heading("Experience", 1)
        document.add_paragraph("Fixture Employer", style="Heading 3")
        document.add_paragraph("Built test data pipelines.", style="List Bullet")
        path = tmp_path / filename
        document.save(path)
        registry.register(path, country_code="US", domain_id="data_engineering")

    binding = intake_profiles.binding_for({"base_profile_id": "US_DataEng_v1"}, "US")
    workflow = SimpleNamespace(
        target_country=TargetCountry.US,
        destination_country_code="US",
        intake_profile_binding={} if pin_status == "legacy" else binding,
    )
    store = SimpleNamespace(
        load_graph_state=lambda _: {"workflow": workflow},
        latest_resume_draft=lambda _: {"country": "US", "domain": "data_engineering"},
    )
    monkeypatch.setattr(ui_server, "get_ui_workflow_context", lambda: SimpleNamespace(store=store))
    if pin_status == "missing":
        (tmp_path / "first.docx").unlink()
    elif pin_status == "changed":
        (tmp_path / "first.docx").write_bytes((tmp_path / "second.docx").read_bytes())

    status, _, body = ui_server.route_get("/api/templates/sample", "region=US&workflow_id=wf-fixture")
    payload = json.loads(body)
    if pin_status in {"missing", "changed"}:
        assert status == 409
        assert "pinned base résumé" in payload["error"]
        assert "html" not in payload
    else:
        assert status == 200, payload
        assert payload["actual"] is True
        expected_name = "Newer Fixture" if pin_status == "legacy" else "Pinned Fixture"
        assert expected_name in payload["html"]
        assert payload["base_filename"] == ("second.docx" if pin_status == "legacy" else "first.docx")
        assert payload["base_profile_id"] == ("" if pin_status == "legacy" else "US_DataEng_v1")


def test_render_spec_route_keeps_destination_country_independent(tmp_path, monkeypatch) -> None:
    from src.db.workflow_store import WorkflowStore
    from src.workflow.domain import (ExecutionMode, InitiatorSource, TargetCountry,
                                     WorkflowInitiator, WorkflowState)

    store = WorkflowStore(tmp_path / "workflow.sqlite")
    workflow = WorkflowState(
        workflow_id="wf-independent", target_country=TargetCountry.US,
        destination_country_code="DE", execution_mode=ExecutionMode.UI,
        initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
    )
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow})
    store.save_resume_draft(workflow.workflow_id, {
        "draft_id": "draft-independent", "workflow_id": workflow.workflow_id,
        "job_revision_id": workflow.job_revision_id, "country": "US",
        "template_version": "cv-us/v2", "digest": "sha256:synthetic",
    })
    monkeypatch.setattr(ui_server, "_CONTEXT", ui_server.UIWorkflowContext(
        store=store, approval_service=None, router=None, service_factory=lambda *_: None,
    ))
    status, _, body = ui_server.route_post(
        "/api/workflows/wf-independent/font", {"fonts": {"family": "Verdana", "body_pt": 10}},
    )
    assert status == 200 and json.loads(body)["approval_invalidated"] is True
    assert store.latest_resume_draft("wf-independent")["fonts"]["family"] == "Verdana"
    state = store.load_graph_state("wf-independent")
    assert state["workflow"].destination_country_code == "DE"
    assert state["workflow"].target_country == TargetCountry.US
    status, _, body = ui_server.route_post(
        "/api/workflows/wf-independent/render-spec", {"region": "EU", "fonts": {"family": "Arial"}},
    )
    assert status == 409 and "independent" in json.loads(body)["error"]
    status, _, body = ui_server.route_post(
        "/api/workflows/wf-independent/font", {"fonts": {"family": "Comic Sans MS"}},
    )
    assert status == 400


def test_repeated_real_renders_are_byte_identical(tmp_path) -> None:
    html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>@page{size:Letter;margin:0.5in;}</style></head>"
        "<body><div class='resume'><p>Synthetic repeat-render probe</p></div></body></html>"
    )
    outputs = []
    for index in (1, 2):
        target = tmp_path / f"render-{index}.pdf"
        artifacts.render_pdf(html, target)
        outputs.append(target.read_bytes())
    assert outputs[0] == outputs[1]
    assert outputs[0].startswith(b"%PDF")
    assert artifacts.normalize_pdf_metadata(outputs[0]) == outputs[0]
