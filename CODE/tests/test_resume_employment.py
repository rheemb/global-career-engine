"""Evidence-only extraction for repeatable Workday history cards."""
from __future__ import annotations

from docx import Document

from src.ingestion.resume_employment import employment_from_docx


def test_registered_style_resume_yields_exact_titles_dates_and_bullets(tmp_path):
    doc = Document()
    for text in ('PROFESSIONAL EXPERIENCE', 'Example Employer\tArizona, USA',
                 'AVP - Software Engineer\tAug 2025 - Present',
                 'Designed data pipelines.', 'Improved reliability.',
                 'Previous Company\tRemote', 'Engineer\tDec 2019 - Aug 2021',
                 'Delivered automated reporting.', 'EDUCATION'):
        doc.add_paragraph(text)
    path = tmp_path / 'base.docx'
    doc.save(path)
    entries = employment_from_docx(path)
    assert [(e.employer, e.start_date, e.end_date) for e in entries] == [
        ('Example Employer', '08/2025', ''), ('Previous Company', '12/2019', '08/2021')]
    assert 'Designed data pipelines.' in entries[0].summary
    assert 'Improved reliability.' in entries[0].summary
    assert entries[1].summary == '• Delivered automated reporting.'


def test_unknown_layout_does_not_invent_employment(tmp_path):
    doc = Document()
    doc.add_paragraph('Profile')
    doc.add_paragraph('Engineer with 10 years at Acme')
    path = tmp_path / 'unknown.docx'
    doc.save(path)
    assert employment_from_docx(path) == []
