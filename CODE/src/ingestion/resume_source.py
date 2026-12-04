"""Base resume resolution via the Base Resume Matrix (Phase 10).

Provenance: refactored from ``layoff-pilot/src/layoff_pilot/resume_source.py``.
Deliberate changes:
- there is **no** silent ``us.docx`` fallback: an unregistered/unresolvable base
  returns ``None``/empty and the caller must handle it explicitly;
- DOCX/PDF text comes from the Node document bridge
  (:mod:`ingestion.document_bridge`). Styled DOCX files can supply their
  Word section boundaries when the bridge omits its section map.
- resolution is pinned to an exact ``(country, domain, version)`` via
  :class:`ingestion.registry.BaseResumeRegistry`.
"""

from __future__ import annotations

from pathlib import Path

import src.paths as paths
from src.ingestion.contracts import DomainId
from src.ingestion.document_bridge import DocumentBridge
from src.ingestion.registry import BaseResumeRegistry

DEFAULT_COUNTRY = "US"
DEFAULT_DOMAIN = DomainId.DATA_ENGINEERING
REGISTRY_DIRNAME = "base_resumes"


def default_registry_root() -> Path:
    return paths.DATA_ROOT / REGISTRY_DIRNAME


def resume_docx_path(
    country: str = DEFAULT_COUNTRY,
    domain: DomainId | str = DEFAULT_DOMAIN,
    *,
    registry_root: str | Path | None = None,
    version: int | None = None,
) -> Path | None:
    """Return the pinned base-resume file for ``(country, domain, version)``.

    Returns ``None`` when no base version is registered — never a silent fallback.
    """
    registry = BaseResumeRegistry(registry_root or default_registry_root())
    resolved = registry.resolve(country, domain, version)
    if resolved is None:
        return None
    candidate = Path(resolved.filename)
    return candidate if candidate.is_absolute() else registry.root / candidate


def load_resume_sections(
    country: str = DEFAULT_COUNTRY,
    *,
    domain: DomainId | str = DEFAULT_DOMAIN,
    resume_path: str | Path | None = None,
    registry_root: str | Path | None = None,
    version: int | None = None,
    bridge: DocumentBridge | None = None,
) -> tuple[dict[str, str], str, Path | None]:
    """Return ``(sections, text, path)`` for the pinned base resume.

    A missing/unresolvable base yields ``({}, "", None)`` — nothing is fabricated
    and no other country's resume is substituted.
    """
    path = Path(resume_path) if resume_path else resume_docx_path(country, domain, registry_root=registry_root, version=version)
    if path is None or not path.exists():
        return {}, "", None
    document = (bridge or DocumentBridge()).parse(path)
    sections = dict(document.sections)
    text = document.plain_text or "\n".join(value for value in sections.values() if value)
    if not sections and path.suffix.lower() == ".docx":
        from src.workflow.artifacts import MaterialFormatError, _canonical_content

        try:
            layout = _canonical_content(path, ("Summary", "Education", "Experience", "Projects", "Skills"))
        except MaterialFormatError:
            pass
        else:
            sections = {key.upper(): "\n".join(row["text"] for row in rows)
                        for key, rows in layout["sections"].items()}
    return sections, text, path


def base_resume_text(country: str = DEFAULT_COUNTRY, domain: DomainId | str = DEFAULT_DOMAIN, **kwargs: object) -> str:
    _sections, text, _path = load_resume_sections(country, domain=domain, **kwargs)  # type: ignore[arg-type]
    return text


__all__ = [
    "DEFAULT_COUNTRY",
    "DEFAULT_DOMAIN",
    "REGISTRY_DIRNAME",
    "default_registry_root",
    "resume_docx_path",
    "load_resume_sections",
    "base_resume_text",
]
