"""Resume render helpers (Phase 10).

The destination renders final PDFs through the Node Playwright script
(``src/document-processor/render-pdf.mjs``). This module keeps the small,
deterministic helpers the tailoring pipeline and tests need, and enforces the
no-silent-fallback contract for template regions.

- :func:`_build_skills_html` renders only skills present in the parsed sections;
  it never injects external (JD) skills.
- :func:`generate_pdf` returns a status code: an unmapped template region is a
  non-zero failure (never a silent US fallback).
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence


def _build_skills_html(sections: Mapping[str, Any], extra_skills: Sequence[str] | None = None) -> str:
    """Build a skills block from section text only (extra skills are ignored)."""
    blocks: list[str] = []
    for name, value in (sections or {}).items():
        if "SKILL" in str(name).upper() and str(value).strip():
            blocks.append(f'<div class="skills-grid"><span>{value}</span></div>')
    return "".join(blocks)


def generate_pdf(
    company: str,
    title: str,
    jd_text: str,
    *,
    output_name: str = "resume",
    target_country: str = "US",
) -> int:
    """Validate the template region; return 0 when mapped, non-zero otherwise.

    Actual PDF rendering is delegated to the Node bridge; this function exists so
    callers get an explicit no-fallback status. It never invents content.
    """
    from src.ingestion.country_templates import MissingCountryTemplateError, resolve_region

    try:
        resolve_region(target_country)
    except MissingCountryTemplateError:
        return 2
    return 0


__all__ = ["_build_skills_html", "generate_pdf"]
