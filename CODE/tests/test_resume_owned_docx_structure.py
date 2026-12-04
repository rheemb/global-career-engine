from collections import Counter

import pytest
from bs4 import BeautifulSoup
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from src.agents.resume_tailoring import persist_tailoring, tailor_resume
from src.ingestion.base_resume_tracker import parse_resume_bullets
from src.ingestion.candidate_evidence import extract_candidate_evidence, profile_and_evidence_from_resume
from src.ingestion.country_templates import get_country_template
from src.ingestion.resume_source import load_resume_sections
from src.workflow import artifacts
from src.workflow.domain import (EvidenceVerificationStatus, ExecutionMode, InitiatorSource, JDAnalysis, JDRequirement,
                                 RequirementKind, TargetCountry, WorkflowInitiator, WorkflowState)
from src.workflow.material_fact_scope import check_material_facts


EMPLOYERS = ("Aster Analytics", "Birch Labs", "Cedar Research")
PROJECT = "Forecasting Workload | SQL | Public Datasets"


def _numbered(document, text):
    paragraph = document.add_paragraph(text, "Normal")
    numbering = OxmlElement("w:numPr")
    xml_id = OxmlElement("w:numId")
    xml_id.set(qn("w:val"), "1")
    numbering.append(xml_id)
    paragraph._p.get_or_add_pPr().append(numbering)


@pytest.fixture
def owned_docx(tmp_path):
    path = tmp_path / "owned.docx"
    document = Document()
    document.add_heading("Synthetic Candidate", 1)
    document.add_heading("Technical Skills", 2)
    paragraph = document.add_paragraph(style="Body Text")
    paragraph.add_run("Languages: ").bold = True
    paragraph.add_run("SQL and Python\n")
    paragraph.add_run("Platforms: ").bold = True
    paragraph.add_run("Synthetic data warehouse")
    document.add_heading("Professional Experience", 2)
    for index, employer in enumerate(EMPLOYERS):
        paragraph = document.add_paragraph()
        paragraph.add_run(employer).bold = True
        paragraph.add_run("\tSynthetic City")
        detail = document.add_paragraph()
        detail.add_run("Analytics Engineer").bold = True
        detail.add_run(f"\tJan 202{index} – Dec 202{index}")
        for bullet in range(6):
            _numbered(document, f"Built SQL reporting pipeline {bullet + 1} for {employer}.")
    document.add_heading("Education", 2)
    document.add_paragraph("Synthetic University\t2019")
    document.add_heading("Projects", 2)
    document.add_paragraph().add_run(PROJECT).bold = True
    _numbered(document, "Built SQL forecasts for synthetic workload monitoring.")
    document.save(path)
    return path


def _draft(path, region):
    source_sections, text, _ = load_resume_sections(region, resume_path=path)
    profile, evidence = profile_and_evidence_from_resume(region, resume_path=path, verify=True)
    analysis = JDAnalysis(job_revision_id="synthetic-revision", requirements=[
        JDRequirement(requirement_id="sql", text="Build SQL reporting pipelines", kind=RequirementKind.REQUIRED)
    ])
    draft, claims = tailor_resume(
        analysis=analysis, evidence=evidence, profile=profile, template=get_country_template(region),
        existing_resume=text, existing_sections=source_sections, workflow_id="synthetic-structure",
        job_revision_id=analysis.job_revision_id,
    )
    assert not claims.blocks_approval
    return draft, evidence, profile, claims


@pytest.mark.parametrize("region", ["US", "EU"])
def test_owned_sections_citations_and_pdf(owned_docx, tmp_path, region):
    from src.db.workflow_store import WorkflowStore

    draft, evidence, profile, claims = _draft(owned_docx, region)
    index = {record.evidence_id: record for record in evidence}
    sections = {section.name: section for section in draft.sections}
    assert Counter(bullet.group for bullet in sections["Experience"].bullets) == dict(zip(EMPLOYERS, (5, 3, 2)))
    assert [bullet.group for bullet in sections["Projects"].bullets] == [PROJECT]
    for label, owner in (("Experience", "employer"), ("Projects", "project")):
        for bullet in sections[label].bullets:
            assert len(bullet.evidence_ids) == 1
            assert getattr(index[bullet.evidence_ids[0]], owner) == bullet.group
            assert index[bullet.evidence_ids[0]].source_quote == bullet.source_text
            assert any(claim.section == label and claim.text == bullet.text and claim.evidence_ids == bullet.evidence_ids
                       for claim in draft.claims)
    assert [entry["group"] for entry in parse_resume_bullets(owned_docx)] == [
        *[employer for employer in EMPLOYERS for _ in range(6)], PROJECT,
    ]
    store = WorkflowStore(tmp_path / "evidence.sqlite")
    store.ensure_case(WorkflowState(workflow_id=draft.workflow_id, job_id="synthetic-job",
                                    job_revision_id=draft.job_revision_id, execution_mode=ExecutionMode.UI,
                                    target_country=TargetCountry(region),
                                    initiator=WorkflowInitiator(source=InitiatorSource.UI)))
    persist_tailoring(store, draft=draft, evidence=evidence, profile=profile, claim_report=claims)
    assert check_material_facts(store, draft)
    html = artifacts._build_template_resume_html(owned_docx, draft.model_dump())
    document = BeautifulSoup(html, "html.parser")
    assert [node.get_text() for node in document.select(".section-title")] == [
        "Technical Skills", "Professional Experience", "Education", "Projects",
    ]
    skills, experience, education, projects = document.select(".resume > .section")
    assert [row.get_text() for row in skills.select("tr")] == [
        "Languages:SQL and Python", "Platforms:Synthetic data warehouse",
    ]
    assert "Synthetic data warehouse" not in experience.get_text()
    assert "forecasts" not in experience.get_text()
    assert [title.get_text() for title in experience.select(".entry-header strong")] == list(EMPLOYERS)
    assert [date.get_text() for date in experience.select(".entry-subtitle .entry-date")] == [
        f"Jan 202{i} – Dec 202{i}" for i in range(3)
    ]
    assert ".entry-subtitle{display:flex;justify-content:space-between" in document.select("style")[-1].get_text()
    assert [len(entry.select("li")) for entry in experience.select(".entry")] == [6, 6, 6]
    for employer, entry in zip(EMPLOYERS, experience.select(".entry")):
        originals = [f"Built SQL reporting pipeline {i} for {employer}." for i in range(1, 7)]
        replacements = {bullet.source_text: bullet.text for bullet in sections["Experience"].bullets
                        if bullet.group == employer}
        assert [item.get_text() for item in entry.select("li")] == [replacements.get(original, original)
                                                                    for original in originals]
    assert [entry.get_text() for entry in projects.select("li")] == ["Built SQL forecasts for synthetic workload monitoring."]
    assert "2019" in education.get_text()
    pdf = tmp_path / f"{region}.pdf"
    report = artifacts.render_pdf(html, pdf)
    assert report["text_match"] and report["width_checked"] and pdf.read_bytes().startswith(b"%PDF")


@pytest.mark.parametrize("damage", ["date", "move", "skill"])
def test_canonical_format_verifier_rejects_loss_or_reassignment(owned_docx, damage):
    template = get_country_template("US")
    content = artifacts._canonical_content(owned_docx, template.allowed_sections)
    draft = {"country": "US", "template_version": template.template_version}
    document = BeautifulSoup(artifacts._build_template_resume_html(owned_docx, draft), "html.parser")
    if damage == "date":
        document.select_one(".entry-subtitle .entry-date").decompose()
    elif damage == "move":
        first, second, *_ = document.select(".entry ul")
        second.append(first.select_one("li").extract())
    else:
        document.select_one(".skills-grid tr").decompose()
    skills = [{"text": line} for row in content["sections"]["Skills"] for line in row["text"].splitlines()]
    with pytest.raises(artifacts.MaterialFormatError):
        artifacts._verify_canonical_rows(document, content["sections"], content["titles"], list(content["sections"]), skills)


def test_flat_section_refuses_unmatched_named_or_rewritten_generic_bullet(tmp_path):
    path = tmp_path / "flat.docx"
    document = Document()
    document.add_paragraph("Synthetic Candidate", "Title")
    document.add_heading("Experience", 2)
    document.add_paragraph("Fixed introductory text")
    _numbered(document, "Built SQL reports for synthetic operations.")
    document.save(path)
    template = get_country_template("US")
    for group in ("Aster Analytics", ""):
        draft = {"country": "US", "template_version": template.template_version, "sections": [
            {"name": "Experience", "bullets": [{"group": group, "text": "Rewritten SQL reports."}]},
        ]}
        with pytest.raises(artifacts.MaterialAttributionError):
            artifacts._build_template_resume_html(path, draft)


def test_changed_docx_evidence_identity_still_respects_legacy_passport_claim(owned_docx, monkeypatch):
    from src.workflow import passport

    _, text, _ = load_resume_sections("US", resume_path=owned_docx)
    legacy = extract_candidate_evidence(text, source_document=owned_docx.name)
    _, evidence = profile_and_evidence_from_resume("US", resume_path=owned_docx, verify=True)
    previous = next(item for item in legacy if item.source_quote.startswith("Built SQL reporting pipeline"))
    current = next(item for item in evidence if item.source_quote == previous.source_quote)
    assert current.evidence_id != previous.evidence_id
    monkeypatch.setattr(passport, "claimed_evidence_ids", lambda _: {previous.evidence_id})
    revised = passport.guard_implicit_verification(None, [current], legacy_evidence=legacy)
    assert revised[0].verification_status is EvidenceVerificationStatus.UNVERIFIED


def test_material_review_rechecks_passport_authority_after_the_draft(owned_docx, tmp_path, monkeypatch):
    from src.db.workflow_store import WorkflowStore
    from src.workflow import passport

    draft, evidence, profile, claims = _draft(owned_docx, "US")
    _, text, _ = load_resume_sections("US", resume_path=owned_docx)
    quote = next(section for section in draft.sections if section.name == "Experience").bullets[0].source_text
    previous = next(item for item in extract_candidate_evidence(text, source_document=owned_docx.name)
                    if item.source_quote == quote)
    store = WorkflowStore(tmp_path / "alias.sqlite")
    store.ensure_case(WorkflowState(workflow_id=draft.workflow_id, job_id="synthetic-job",
                                    job_revision_id=draft.job_revision_id, execution_mode=ExecutionMode.UI,
                                    target_country=TargetCountry.US,
                                    initiator=WorkflowInitiator(source=InitiatorSource.UI)))
    persist_tailoring(store, draft=draft, evidence=[*evidence, previous], profile=profile, claim_report=claims)
    assert check_material_facts(store, draft)
    monkeypatch.setattr(passport, "_claimed_evidence_ids", lambda _conn: {previous.evidence_id})
    with pytest.raises(ValueError, match="already has Passport authority"):
        check_material_facts(store, draft)


def test_model_uses_a_cited_project_owner_even_when_labeled_experience(owned_docx, monkeypatch):
    from src.agents import observability
    from src.agents.resume_tailoring import ResumeTailor, STRATEGY_MODEL

    profile, evidence = profile_and_evidence_from_resume("US", resume_path=owned_docx, verify=True)
    cited = next(item for item in evidence if item.project == PROJECT)
    monkeypatch.setattr(observability, "invoke_structured_tracked",
                        lambda _model, _prompt, schema, **kwargs: schema.model_validate({
                            "bullets": [{"section": "Experience", "text": cited.source_quote,
                                         "evidence_ids": [cited.evidence_id]}],
                        }))
    draft = ResumeTailor(model=object()).tailor(
        analysis=JDAnalysis(job_revision_id="model-jd"), evidence=evidence, profile=profile,
        template=get_country_template("US"), existing_resume="", workflow_id="synthetic-model",
        job_revision_id="model-jd", strategy=STRATEGY_MODEL,
    )
    assert [(section.name, bullet.group, bullet.source_text)
            for section in draft.sections for bullet in section.bullets] == [
        ("Projects", PROJECT, cited.source_quote),
    ]


def test_owned_docx_review_publishes_and_promotes_exact_pdf(owned_docx, tmp_path, monkeypatch):
    from pathlib import Path

    from src.agents.resume_tailoring import resume_version_from_draft
    from src.db.workflow_store import WorkflowStore
    from src.workflow.approval_readiness import request_material_review
    from src.workflow.approval_service import ApprovalService

    draft, evidence, profile, claims = _draft(owned_docx, "US")
    store = WorkflowStore(tmp_path / "workflow.sqlite")
    workflow = WorkflowState(
        workflow_id=draft.workflow_id, job_id="synthetic-job", job_revision_id=draft.job_revision_id,
        selected_profile_id=profile.profile_id, execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US, initiator=WorkflowInitiator(source=InitiatorSource.UI),
        resume_versions=[resume_version_from_draft(draft)],
    )
    store.ensure_case(workflow)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow, "claim_report": claims})
    persist_tailoring(store, draft=draft, evidence=evidence, profile=profile, claim_report=claims)
    monkeypatch.setattr(artifacts, "ARTIFACT_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(artifacts, "resolve_base_resume", lambda *_: owned_docx)
    approvals = ApprovalService(store)

    request = request_material_review(store, approvals, workflow.workflow_id)
    package = request.context.extra["package"]
    path = Path(package["ref"])
    reviewed_bytes = path.read_bytes()
    assert reviewed_bytes.startswith(b"%PDF")
    assert not artifacts.generate_resume_pdf(store, workflow.workflow_id)["ok"]
    assert approvals.resolve(request.approval_id, "APPROVE").status == "resolved"
    promoted = artifacts.generate_resume_pdf(store, workflow.workflow_id)
    assert promoted["reused_approved_bytes"] and promoted["digest"] == package["pdf_digest"]
    assert Path(promoted["pdf_path"]).read_bytes() == reviewed_bytes
