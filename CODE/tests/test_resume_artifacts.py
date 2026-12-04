from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow.artifacts import _publish_immutable, generate_resume_pdf
from src.workflow.domain import ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, WorkflowState


class ResumeArtifactTests(unittest.TestCase):
    def _fake_render(self, html: str, output_pdf: Path, **_kwargs) -> None:
        Path(output_pdf).write_bytes(b"%PDF-1.4 review-only")

    def test_publish_immutable_replays_identical_bytes_and_rejects_collision(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "staged.pdf"
            destination = root / "published.pdf"
            original = b"%PDF-1.4 approved"
            source.write_bytes(original)
            digest = "sha256:" + hashlib.sha256(original).hexdigest()
            _publish_immutable(source, destination, digest)
            source.unlink()
            source.write_bytes(original)
            _publish_immutable(source, destination, digest)
            changed = b"%PDF-1.4 different"
            source.write_bytes(changed)
            with self.assertRaisesRegex(RuntimeError, "artifact collision"):
                _publish_immutable(source, destination, "sha256:" + hashlib.sha256(changed).hexdigest())
            self.assertEqual(destination.read_bytes(), original)

    def test_review_only_pdf_records_distinct_artifact_kind(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            base = root / "base.docx"
            base.write_bytes(b"not parsed in this test")
            store = WorkflowStore(root / "workflow.db")
            workflow = WorkflowState(
                workflow_id="wf-review",
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                destination_country_code="US",
                initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
            )
            store.ensure_case(workflow)
            store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow, "node_trace": []})
            draft = {"draft_id": "review", "workflow_id": workflow.workflow_id, "job_revision_id": workflow.job_revision_id,
                     "sections": [{"name": "Experience", "bullets": [{"text": "Built Python pipelines"}]}]}

            published = root / "published"

            def render(html: str, path: Path) -> None:
                self.assertNotIn(published, path.parents)
                self.assertEqual(path.parent.parent, published.parent)
                self._fake_render(html, path)

            with patch("src.workflow.artifacts.ARTIFACT_ROOT", published), patch(
                "src.workflow.artifacts.resolve_base_resume", return_value=base
            ), patch(
                "src.workflow.artifacts._base_text", return_value="- Built Python pipelines"
            ), patch("src.workflow.artifacts._tracked_layout", return_value={}), patch(
                "src.workflow.artifacts._build_template_resume_html", return_value="<html></html>"
            ), patch.object(WorkflowStore, "latest_resume_draft", return_value=draft), patch(
                "src.workflow.artifacts.render_pdf", side_effect=render
            ):
                result = generate_resume_pdf(store, workflow.workflow_id, review_only=True)

            self.assertTrue(result["ok"])
            self.assertTrue(result["review_only"])
            self.assertTrue(result["pdf_path"].endswith(".review.pdf"))
            self.assertEqual(Path(result["pdf_path"]).parent, published)
            kinds = [row["kind"] for row in store.list_artifacts(workflow_id=workflow.workflow_id)]
            self.assertIn("resume_review_pdf", kinds)
            self.assertNotIn("resume_pdf", kinds)

    def test_generate_resume_pdf_fails_without_tailored_draft(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            base = root / "base.docx"
            base.write_bytes(b"not parsed in this test")
            store = WorkflowStore(root / "workflow.db")
            workflow = WorkflowState(
                workflow_id="wf-no-draft",
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                destination_country_code="US",
                initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
            )
            store.ensure_case(workflow)
            store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow, "node_trace": []})

            with patch("src.workflow.artifacts.resolve_base_resume", return_value=base), patch(
                "src.workflow.artifacts._base_text", return_value="- Built Python pipelines"
            ):
                result = generate_resume_pdf(store, workflow.workflow_id)

            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "Tailored resume draft was not generated")

    def test_experience_bullets_land_under_matching_employer(self) -> None:
        from src.workflow.artifacts import _render_experience_blocks

        blocks = [
            {"style": "Heading 3", "text": "Acme Corp\tRemote\t2020 - 2023"},
            {"style": "List Bullet", "text": "acme base one"},
            {"style": "List Bullet", "text": "acme base two"},
            {"style": "Heading 3", "text": "Beta Inc\tNew York\t2018 - 2020"},
            {"style": "List Bullet", "text": "beta base one"},
            {"style": "List Bullet", "text": "beta base two"},
        ]
        # Draft bullets arrive in relevance order, not document order: the
        # renderer must place each rewrite under its own employer.
        replacements = [("Beta Inc", "beta tailored"), ("Acme Corp", "acme tailored")]
        html = "\n".join(_render_experience_blocks(blocks, replacements))
        acme_pos = html.index("Acme Corp")
        beta_pos = html.index("Beta Inc")
        self.assertTrue(acme_pos < html.index("<li>acme tailored</li>") < beta_pos)
        self.assertTrue(beta_pos < html.index("<li>beta tailored</li>"))
        # Slots without a matching rewrite keep the base bullet.
        self.assertIn("<li>acme base two</li>", html)
        self.assertIn("<li>beta base two</li>", html)

    def test_experience_fallback_is_sequential_when_no_group_matches(self) -> None:
        from src.workflow.artifacts import _render_experience_blocks

        blocks = [
            {"style": "Heading 3", "text": "Acme Corp\tRemote"},
            {"style": "List Bullet", "text": "acme base one"},
            {"style": "List Bullet", "text": "acme base two"},
        ]
        # Groups that match no header must not drop tailored content.
        html = "\n".join(_render_experience_blocks(blocks, [("Unknown Co", "first rewrite"), ("Other Co", "second rewrite")]))
        self.assertIn("<li>first rewrite</li>", html)
        self.assertIn("<li>second rewrite</li>", html)

    def test_summary_uses_draft_text_not_base_blocks(self) -> None:
        from src.workflow.artifacts import _render_section

        section = {"title": "Summary", "blocks": [{"style": "Normal", "text": "base resume summary text"}]}
        draft = {"sections": [{"name": "Summary", "text": "operator summary kept verbatim"}]}
        html = _render_section(section, draft)
        self.assertIn("operator summary kept verbatim", html)
        self.assertNotIn("base resume summary text", html)

    def test_draft_section_bullets_match_partial_section_names(self) -> None:
        from src.workflow.artifacts import _draft_section_bullets

        draft = {
            "sections": [
                {"name": "Work Experience", "bullets": [{"text": "rewritten", "group": "Acme"}]},
                {"name": "Skills", "bullets": [{"text": "ignored"}]},
            ]
        }
        self.assertEqual(_draft_section_bullets(draft, "experience"), [("Acme", "rewritten")])
        self.assertEqual(_draft_section_bullets(draft, "project"), [])


if __name__ == "__main__":
    unittest.main()


def test_published_layout_matches_exact_employer_heading():
    from src.workflow.artifacts import _render_section

    section = {"title": "Experience", "blocks": [
        {"style": "Heading 3", "text": "Acme Labs"},
        {"style": "List Bullet", "text": "Labs original"},
        {"style": "Heading 3", "text": "Acme"},
        {"style": "List Bullet", "text": "Acme original"},
    ]}
    draft = {"sections": [{"name": "Experience", "bullets": [{"text": "Verified rewrite", "group": "Acme"}]}]}
    html = _render_section(section, draft)
    assert "Labs original" in html
    assert html.index("Labs original") < html.index(">Acme<") < html.index("Verified rewrite")


@pytest.mark.parametrize("headings, group", [
    (["Acme Labs", "Acme Research"], "Acme"),
    (["Acme", "Acme"], "Acme"),
    (["Acme"], "Experience"),
])
def test_published_layout_refuses_unowned_material(headings, group):
    from src.workflow.artifacts import MaterialAttributionError, _render_section

    blocks = []
    for name in headings:
        blocks.extend([{"style": "Heading 3", "text": name}, {"style": "List Bullet", "text": "Source claim"}])
    draft = {"sections": [{"name": "Experience", "bullets": [{"text": "Unowned rewrite", "group": group}]}]}
    with pytest.raises(MaterialAttributionError):
        _render_section({"title": "Experience", "blocks": blocks}, draft)


@pytest.mark.parametrize("other_owner", ["Acme", "Beta"])
def test_publication_checks_owner_of_every_cited_fact(tmp_path, monkeypatch, other_owner):
    import json
    from src.workflow import artifacts
    from src.workflow.domain import CandidateEvidence
    from s5_test_support import package_case

    store, workflow, draft, _, _ = package_case(tmp_path, monkeypatch)
    original, sourced = ("Built a verified pipeline", "Built a verified pipeline")
    section = draft.sections[0].model_copy(update={"bullets": [
        draft.sections[0].bullets[0].model_copy(update={
            "group": "Acme", "text": sourced, "evidence_ids": ["acme", "second"],
        }),
    ]})
    selected = draft.model_copy(update={"sections": [section]})
    with store.transaction() as conn:
        for identifier, employer in (("acme", "Acme"), ("second", other_owner)):
            item = CandidateEvidence(evidence_id=identifier, employer=employer, source_document="synthetic",
                                     source_quote=original, verification_status="VERIFIED", approved_by="owner")
            conn.execute(
                "INSERT INTO candidate_evidence (evidence_id,employer,source_document,source_hash,"
                "verification_status,approved_by,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (identifier, employer, item.source_document, item.source_hash, "VERIFIED", item.approved_by,
                 item.model_dump_json(), item.created_at),
            )
        conn.execute("UPDATE resume_drafts SET payload_json=? WHERE draft_id=?",
                     (selected.model_dump_json(), selected.draft_id))

    def render_attributed(_, supplied, geometry):
        return artifacts._render_section({"title": "Experience", "blocks": [
            {"style": "Heading 3", "text": "Acme"}, {"style": "List Bullet", "text": original},
        ]}, supplied)

    monkeypatch.setattr(artifacts, "_build_template_resume_html", render_attributed)
    result = artifacts.generate_resume_pdf(store, workflow.workflow_id, review_only=True)
    if other_owner != "Acme":
        assert not result["ok"] and "outside its verified employer" in result["error"]
    else:
        assert result["ok"]
        published = next(row for row in store.list_artifacts(workflow.workflow_id) if row["ref"] == result["pdf_path"])
        metadata = json.loads(published["metadata_json"])
        assert metadata["material_qa"]["fact_scope_digest"]
        assert "Acme" in Path(metadata["html_artifact"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("number", range(10))
def test_material_pdf_extracts_rendered_text(tmp_path, number):
    from src.workflow.artifacts import render_pdf

    output = tmp_path / "synthetic.pdf"
    html = f'<div class="resume"><h1>Synthetic Candidate {number}</h1><p>Built a verified pipeline.</p></div>'
    assert render_pdf(html, output) == {"schema": 1, "pages": 1, "text_match": True, "width_checked": True}
    assert output.read_bytes().startswith(b"%PDF-")


def test_material_pdf_refuses_visible_text_past_the_page_edge(tmp_path):
    from src.workflow.artifacts import render_pdf

    html = '<div class="resume" style="width: 120px"><p style="margin-left: 230px">Clipped text</p></div>'
    output = tmp_path / "clipped.pdf"
    with pytest.raises(RuntimeError, match="extends beyond the printable width"):
        render_pdf(html, output)
    assert not output.exists()


def _pdf_text_pages(path):
    """Read physical pages and text positions with the renderer's PDF parser."""
    import json
    import os
    import subprocess

    from src.paths import BROWSER_ROOT

    script = """
const fs = require('node:fs');
const parse = require('pdf-parse/lib/pdf-parse.js');
const pages = [];
parse(fs.readFileSync(process.argv[1]), {pagerender: async page => {
  const content = await page.getTextContent({disableCombineTextItems: true});
  pages[page.pageNumber - 1] = {
    width: page.view[2] - page.view[0],
    items: content.items.map(({str, transform, width}) => ({
      text: str, x: transform[4], y: transform[5], width,
    })),
  };
  return '';
}}).then(() => console.log(JSON.stringify(pages))).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""
    result = subprocess.run(
        [os.environ.get("GCE_NODE_BIN", "node"), "-e", script, str(path)],
        cwd=BROWSER_ROOT, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def _compact_page_text(page):
    return "".join("".join(item["text"] for item in page["items"]).split())


def _pagination_docx(path, *, context_lines, bullet_count, long_token="", previous_entry=False):
    from docx import Document

    doc = Document()
    doc.add_paragraph("Synthetic Candidate", "Title")
    doc.add_heading("Summary", 2)
    for number in range(context_lines):
        doc.add_paragraph(f"Synthetic context paragraph {number + 1}.")
    doc.add_heading("Experience", 2)
    if previous_entry:
        doc.add_heading("PreviousEmployer", 3)
        doc.add_paragraph("PreviousRole\tJanuary 2018 to May 2019")
        doc.add_paragraph("PreviousBullet tracked results.", "List Bullet")
    doc.add_heading("EmployerSentinel\tExample City", 3)
    doc.add_paragraph("RoleSentinel Analytics Engineer\tDateSentinel January 2020 to December 2024")
    for index in range(bullet_count):
        doc.add_paragraph(f"BulletWord{index:03} tracked progress in a synthetic workstream.", "List Bullet")
    if long_token:
        doc.add_paragraph(f"WrapStart {long_token} WrapEnd", "List Bullet")
    doc.save(path)


@pytest.mark.parametrize(("context_lines", "previous_entry"), [(54, False), (51, True)])
def test_canonical_pdf_keeps_fitting_entry_together_without_a_template_keep_rule(
    tmp_path, monkeypatch, context_lines, previous_entry,
):
    from dataclasses import replace

    from src.ingestion.country_templates import get_country_template
    from src.workflow.artifacts import _build_template_resume_html, render_pdf

    template = get_country_template("US")
    source = template.require_template_file().read_text(encoding="utf-8")
    custom = tmp_path / "custom.html"
    custom.write_text(source.replace("page-break-inside: avoid;", ""), encoding="utf-8")
    monkeypatch.setattr("src.ingestion.country_templates.get_country_template",
                        lambda _region: replace(template, template_ref=str(custom)))
    base, pdf = tmp_path / "near-boundary.docx", tmp_path / "near-boundary.pdf"
    _pagination_docx(base, context_lines=context_lines, bullet_count=5, previous_entry=previous_entry)
    html = _build_template_resume_html(base, {"country": "US", "template_version": template.template_version})
    assert render_pdf(html, pdf)["pages"] == 2
    first, next_page = map(_compact_page_text, _pdf_text_pages(pdf))
    assert "Syntheticcontextparagraph1." in first
    if previous_entry:
        assert all(token in first for token in ("PreviousEmployer", "PreviousRole", "PreviousBullet"))
        assert "EXPERIENCE" in first
    else:
        assert "EXPERIENCE" not in first
        assert "EXPERIENCE" in next_page
    for token in ("EmployerSentinel", "RoleSentinel", "DateSentinel", "BulletWord000", "BulletWord004"):
        assert token not in first
        assert token in next_page


def test_canonical_pdf_starts_oversized_entry_with_its_heading_and_first_bullet(tmp_path):
    from src.workflow.artifacts import _build_template_resume_html, render_pdf

    base, pdf = tmp_path / "oversized.docx", tmp_path / "oversized.pdf"
    _pagination_docx(base, context_lines=54, bullet_count=85)
    html = _build_template_resume_html(base, {"country": "US", "template_version": "cv-us/v2"})
    assert render_pdf(html, pdf)["pages"] >= 2
    pages = list(map(_compact_page_text, _pdf_text_pages(pdf)))
    leading = next(index for index, page in enumerate(pages) if "EmployerSentinel" in page)
    assert all(token in pages[leading] for token in ("RoleSentinel", "DateSentinel", "BulletWord000"))
    assert any("BulletWord084" in page for page in pages[leading + 1:])
    assert all("".join(pages).count(f"BulletWord{index:03}") == 1 for index in range(85))


@pytest.mark.parametrize(("region", "version", "right_margin"), [
    ("US", "cv-us/v2", 0.6), ("EU", "cv-eu/v2", 0.6), ("US", "", 0.6),
])
def test_pdf_wraps_full_bullet_text_to_the_printable_margin(tmp_path, region, version, right_margin):
    from src.workflow.artifacts import _build_template_resume_html, render_pdf

    base, pdf = tmp_path / "wrapping.docx", tmp_path / "wrapping.pdf"
    _pagination_docx(base, context_lines=1, bullet_count=0, long_token="Z" * 180)
    html = _build_template_resume_html(base, {"country": region, "template_version": version}, {})
    assert render_pdf(html, pdf)["pages"] == 1
    page, = _pdf_text_pages(pdf)
    assert "WrapStart" + "Z" * 180 + "WrapEnd" in _compact_page_text(page)
    bullet_runs = [item for item in page["items"] if "Z" in item["text"]]
    assert len({round(item["y"], 1) for item in bullet_runs}) >= 2
    right_edge = page["width"] - right_margin * 72
    assert right_edge - 20 <= max(item["x"] + item["width"] for item in bullet_runs) <= right_edge + 1


@pytest.mark.parametrize("country, width, height, sheets", [
    ("US", 8.5, 11.0, 2),
    ("EU", 8.2677, 11.6929, 1),
])
def test_material_pdf_preserves_base_document_structure(tmp_path, country, width, height, sheets):
    from bs4 import BeautifulSoup
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt
    from src.ingestion.base_resume_tracker import extract_resume_layout
    from src.workflow.artifacts import _build_template_resume_html, render_pdf

    base = tmp_path / "synthetic.docx"
    doc = Document()
    page = doc.sections[0]
    page.page_width, page.page_height = Inches(width), Inches(height)
    page.top_margin = page.bottom_margin = Inches(0.55)
    page.left_margin = page.right_margin = Inches(0.65)
    doc.styles["Normal"].font.name = "Calibri"
    doc.add_paragraph("Synthetic Candidate", style="Title")
    doc.add_paragraph("Analytics Engineer\tExample City", style="Subtitle")
    doc.add_paragraph("Example City | candidate@example.invalid")
    doc.add_heading("Professional Summary", level=2)
    doc.add_paragraph("Original summary.")
    doc.add_heading("Technical Skills", level=2)
    doc.add_paragraph("Tools: SQL")
    doc.add_heading("Professional Experience", level=2)
    doc.add_heading("Example Lab\tExample City", level=3)
    doc.add_paragraph("Analytics Engineer\tJan 2022 – Dec 2025")
    bullet = doc.add_paragraph("Built reports.", style="List Bullet")
    bullet.paragraph_format.space_after = Pt(3)
    bullet.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.LEFT
    doc.add_paragraph("Wrote reporting notes.", style="List Bullet")
    if sheets == 2:
        doc.add_page_break()
    doc.add_heading("Education", level=2)
    doc.add_paragraph("Example University\t2020")
    doc.save(base)

    draft = {"country": country, "sections": [
        {"name": "Summary", "text": "Analytics engineer building SQL reports."},
        {"name": "Experience", "bullets": [{"group": "Example Lab", "text": "Built scheduled SQL reports."}]},
    ]}
    geometry = extract_resume_layout(base)
    html = _build_template_resume_html(base, draft, geometry)
    parsed = BeautifulSoup(html, "html.parser")
    assert [node.get_text() for node in parsed.select(".header > div")] == [
        "Synthetic Candidate", "Analytics EngineerExample City", "Example City | candidate@example.invalid",
    ]
    assert [node.get_text() for node in parsed.select(".section-title")] == [
        "Professional Summary", "Technical Skills", "Professional Experience", "Education",
    ]
    assert [node.get_text() for node in parsed.select(".entry-date")] == [
        "Example City", "Jan 2022 – Dec 2025", "2020",
    ]
    bullets = parsed.select("li")
    assert [node.get_text() for node in bullets] == ["Built scheduled SQL reports.", "Wrote reporting notes."]
    assert "margin-bottom:3pt" in bullets[0]["style"]
    assert "text-align:left" in bullets[0]["style"]
    assert parsed.select_one(".skills-label").get_text() == "Tools:"
    assert 'font-family:"Calibri"' in parsed.style.get_text()
    assert "margin:0.55in 0.65in 0.55in 0.65in" in parsed.style.get_text()
    assert f"size:{geometry['page']['width_in']}in {geometry['page']['height_in']}in" in parsed.style.get_text()
    assert [node.get_text() for node in parsed.select("[data-resume-page-break]")] == (
        ["Education"] if sheets == 2 else []
    )
    assert render_pdf(html, tmp_path / "format.pdf")["pages"] == sheets


@pytest.mark.parametrize("damage", ["section", "entry", "bullet", "spacing", "break"])
def test_format_check_blocks_structural_drift(tmp_path, damage):
    from bs4 import BeautifulSoup
    from docx import Document
    from docx.shared import Pt
    from src.workflow.artifacts import (
        MaterialFormatError, _build_template_resume_html, _parse_docx_resume_layout, _verify_resume_format,
    )

    base = tmp_path / "synthetic.docx"
    doc = Document()
    doc.add_heading("Synthetic Candidate", level=1)
    doc.add_heading("Experience", level=2)
    doc.add_heading("Example Lab", level=3)
    doc.add_paragraph("Example Engineer\t2025")
    bullet = doc.add_paragraph("Built reports.", style="List Bullet")
    bullet.paragraph_format.space_after = Pt(3)
    doc.add_page_break()
    doc.add_heading("Skills", level=2)
    doc.add_paragraph("Tools: SQL")
    doc.save(base)

    html = _build_template_resume_html(base, {}, {})
    parsed = BeautifulSoup(html, "html.parser")
    if damage == "section":
        parsed.select_one(".section-title").string = "Wrong heading"
    elif damage == "entry":
        parsed.select_one(".entry-header strong").string = "Different Employer"
    elif damage == "bullet":
        parsed.select_one("li").decompose()
    elif damage == "spacing":
        del parsed.select_one("li")["style"]
    else:
        del parsed.select_one("[data-resume-page-break]")["data-resume-page-break"]
    with pytest.raises(MaterialFormatError):
        _verify_resume_format(_parse_docx_resume_layout(base), str(parsed))


@pytest.mark.parametrize("country, size, margin", [
    ("US", "8.5in 11.0in", "0.45in 0.6in"),
    ("EU", "8.27in 11.69in", "0.5in 0.6in"),
])
def test_resume_geometry_falls_back_to_the_explicit_country_template(country, size, margin):
    from src.workflow.artifacts import _resume_css, _resume_template_geometry

    css = _resume_css(_resume_template_geometry({}, {"country": country}))
    assert css.startswith(f"@page{{size:{size};margin:{margin} {margin};}}")


def test_material_layout_preserves_tabbed_fields_and_exact_employer(tmp_path):
    from bs4 import BeautifulSoup
    from docx import Document
    from src.workflow.artifacts import (
        MaterialFormatError, _build_template_resume_html, _parse_docx_resume_layout, _verify_resume_format,
    )

    base = tmp_path / "tabbed.docx"
    doc = Document()
    doc.add_heading("Synthetic Candidate", level=1)
    doc.add_heading("Experience", level=2)
    doc.add_heading("Example Employer\tEngineering Division\tExample City", level=3)
    doc.add_paragraph("Example Engineer\tFull-time\t2020–2024")
    doc.add_paragraph("Built example reports.", style="List Bullet")
    doc.save(base)
    draft = {"sections": [{"name": "Experience", "bullets": [
        {"group": "Example Employer", "text": "Built example SQL reports."},
    ]}]}
    html = BeautifulSoup(_build_template_resume_html(base, draft, {}), "html.parser")
    assert html.select_one(".entry-header").get_text(" ", strip=True) == "Example Employer Engineering Division Example City"
    assert html.select_one(".entry-subtitle").get_text(" ", strip=True) == "Example Engineer Full-time 2020–2024"
    assert html.select_one(".entry li").get_text() == "Built example SQL reports."
    corrupted = str(html).replace(" Engineering Division", "")
    with pytest.raises(MaterialFormatError, match="entry and bullet rows"):
        _verify_resume_format(_parse_docx_resume_layout(base), corrupted)


def test_material_layout_refuses_to_omit_word_table_content(tmp_path):
    from docx import Document
    from src.workflow.artifacts import MaterialFormatError, _build_template_resume_html

    base = tmp_path / "table.docx"
    doc = Document()
    doc.add_heading("Synthetic Candidate", level=1)
    cell = doc.add_table(rows=1, cols=1).cell(0, 0)
    cell.paragraphs[0].text = "Experience"
    cell.paragraphs[0].style = "Heading 2"
    cell.add_paragraph("Authored synthetic employment record.")
    doc.save(base)
    with pytest.raises(MaterialFormatError, match="Word table"):
        _build_template_resume_html(base, {}, {})


def test_material_layout_preserves_header_rows_before_title(tmp_path):
    from bs4 import BeautifulSoup
    from docx import Document
    from src.workflow.artifacts import _build_template_resume_html

    base = tmp_path / "header.docx"
    doc = Document()
    doc.add_paragraph("Example contact line")
    doc.add_paragraph("Synthetic Candidate", style="Title")
    doc.add_paragraph("Example professional headline", style="Subtitle")
    doc.add_heading("Skills", level=2)
    doc.add_paragraph("Languages: SQL")
    doc.save(base)
    html = BeautifulSoup(_build_template_resume_html(base, {}, {}), "html.parser")
    assert [row.get_text() for row in html.select(".header > div")] == [
        "Example contact line", "Synthetic Candidate", "Example professional headline",
    ]
    assert html.select_one(".header .name").get_text() == "Synthetic Candidate"


def test_material_skills_spacing_reaches_the_printed_grid(tmp_path):
    from docx import Document
    from docx.shared import Pt
    from playwright.sync_api import sync_playwright
    from src.workflow.artifacts import _build_template_resume_html

    def material(after, before):
        base = tmp_path / f"spacing-{after}-{before}.docx"
        doc = Document()
        doc.add_heading("Synthetic Candidate", level=1)
        doc.add_heading("Skills", level=2)
        first = doc.add_paragraph("Languages: SQL")
        first.paragraph_format.space_after = Pt(after)
        second = doc.add_paragraph("Tools: Python")
        second.paragraph_format.space_before = Pt(before)
        doc.save(base)
        return _build_template_resume_html(base, {}, {})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(offline=True)
        page = context.new_page()
        page.emulate_media(media="print")
        gaps = []
        for after, before in ((0, 0), (30, 0), (0, 30), (30, 45), (30, 15)):
            page.set_content(material(after, before))
            gaps.append(page.locator(".skills-grid tr").evaluate_all("""rows => {
                const textTop = row => {
                    const range = document.createRange();
                    range.selectNodeContents(row.cells[0]);
                    return range.getBoundingClientRect().top;
                };
                return textTop(rows[1]) - textTop(rows[0]);
            }"""))
        assert [gap - gaps[0] for gap in gaps[1:]] == pytest.approx([40, 40, 60, 40], abs=1)
        browser.close()


@pytest.mark.parametrize("placement, message", [
    ("leading", "begins with"),
    ("consecutive", "consecutive"),
    ("trailing", "ends with"),
])
def test_material_layout_refuses_to_collapse_unrepresentable_breaks(tmp_path, placement, message):
    from docx import Document
    from src.workflow.artifacts import MaterialFormatError, _build_template_resume_html

    base = tmp_path / "breaks.docx"
    doc = Document()
    if placement == "leading":
        doc.add_page_break()
    doc.add_heading("Synthetic Candidate", level=1)
    doc.add_heading("Skills", level=2)
    doc.add_paragraph("Languages: SQL")
    if placement in {"consecutive", "trailing"}:
        doc.add_page_break()
    if placement == "consecutive":
        doc.add_page_break()
        doc.add_heading("Education", level=2)
        doc.add_paragraph("Example University")
    doc.save(base)
    with pytest.raises(MaterialFormatError, match=message):
        _build_template_resume_html(base, {}, {})
