"""Deterministic base-resume bullet length tracker (Phase 10 enhancement).

This service records the exact visual footprint (character count and word count)
of every bullet in the candidate's **base resume**, so the Resume Tailor can
rewrite each bullet to match the original length instead of a hardcoded limit.
Matching the original footprint keeps the generated PDF layout stable (no
wrapping to a second line, no shifting).

Design rules:

- 100% deterministic: string parsing only. **No LLM is ever called here.**
- The parsed bullet constraints are cached in a JSON "track file" keyed by the
  base resume SHA-256 hash and modification time. When the base resume changes,
  the constraints are recalculated; when it is unchanged, the cache is reused.
- Every function is tolerant: a missing/unreadable resume yields an explicit
  ``ok: False`` result instead of raising or inventing data.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

TRACKER_VERSION = "base-resume-tracker/v2"
LAYOUT_VERSION = "base-resume-layout/v1"

#: Rewrites must match the original length within this fractional margin
#: (0.10 -> 90%-110% of the original character/word count).
DEFAULT_LENGTH_MARGIN = 0.10

_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*\u2022\u00b7\u25cf\u25aa]|\d+[.)])\s+")
_HEADING_RE = re.compile(r"^[A-Z][A-Z0-9 &/.,#()'-]{2,}$")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9#+./'-]*")
_ACTION_VERB_RE = re.compile(
    r"^(?:led|engineered|designed|built|developed|implemented|optimized|orchestrated|"
    r"spearheaded|collaborated|supported|resolved|analyzed|analysed|created|managed|"
    r"delivered|architected|automated|improved|reduced|increased|migrated|deployed|"
    r"launched|established|drove|streamlined|enhanced|maintained|partnered|conducted|"
    r"designed|modeled|modelled|owned|founded|scaled|directed|transformed|operated|"
    r"monitored|tuned|refactored|integrated|migrated|mentored|shipped|drove)\b",
    re.IGNORECASE,
)

_BULLET_SECTIONS = ("WORK EXPERIENCE", "EXPERIENCE", "PROJECTS", "PROJECT", "EDUCATION")
_LIST_STYLE_HINTS = ("list", "bullet")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _count_words(text: str) -> int:
    return len(str(text or "").split())


def _round_half_up(value: float) -> int:
    return int(math.floor(float(value) + 0.5))


def _strip_bullet(line: str) -> str | None:
    """Return the bullet text when ``line`` starts with a bullet marker, else None."""
    if _BULLET_PREFIX_RE.match(line):
        return _BULLET_PREFIX_RE.sub("", line).strip()
    return None


def _is_bullet_section(name: str) -> bool:
    upper = str(name or "").upper()
    return any(section in upper for section in _BULLET_SECTIONS)


def _is_heading(line: str) -> bool:
    stripped = str(line or "").strip()
    if not stripped or len(stripped) > 60:
        return False
    return bool(_HEADING_RE.match(stripped))


def _looks_like_job_header(text: str, *, raw: str = "") -> bool:
    """Heuristic: is this line a job/entry header rather than a bullet?"""
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if _ACTION_VERB_RE.match(stripped):
        return False
    if _YEAR_RE.search(stripped):
        return True
    if "  " in str(raw or "") or "\t" in str(raw or ""):
        return True
    if "|" in stripped:
        return True
    words = stripped.split()
    if "," in stripped and len(words) <= 8:
        return True
    return False


def _entry(bullet_id: str, text: str, section: str, group: str) -> dict[str, Any]:
    chars = len(text)
    words = _count_words(text)
    margin = DEFAULT_LENGTH_MARGIN
    return {
        "bullet_id": bullet_id,
        "text": text,
        "chars": chars,
        "words": words,
        "target_chars_min": max(1, _round_half_up(chars * (1.0 - margin))),
        "target_chars_max": _round_half_up(chars * (1.0 + margin)),
        "target_words_min": max(1, _round_half_up(words * (1.0 - margin))),
        "target_words_max": _round_half_up(words * (1.0 + margin)),
        "section": section,
        "group": group,
    }


def _bullet_entries(lines: Iterable[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """Build ordered bullet entries.

    ``lines`` yields ``(stripped_text, raw_text, section_name)`` tuples in
    document order. Job headers (non-bullet lines inside a bullet section)
    advance the job index and become the bullet's group label.
    """
    entries: list[dict[str, Any]] = []
    job_index = 0
    bullet_index = 0
    current_group = ""
    for text, raw, section in lines:
        marker_text = _strip_bullet(text)
        if marker_text is not None:
            if job_index == 0:
                job_index = 1
            bullet_index += 1
            entries.append(_entry(f"job_{job_index}_bullet_{bullet_index}", marker_text, section, current_group))
            continue
        if _looks_like_job_header(text, raw=raw):
            job_index += 1
            bullet_index = 0
            current_group = text
            continue
        if len(text) >= 20:
            # Unmarked paragraph inside a bullet section (common in DOCX exports).
            if job_index == 0:
                job_index = 1
            bullet_index += 1
            entries.append(_entry(f"job_{job_index}_bullet_{bullet_index}", text, section, current_group))
    return entries


def _docs_lines_from_text(text: str) -> list[tuple[str, str, str]]:
    lines: list[tuple[str, str, str]] = []
    current_section = ""
    in_bullet_section = False
    seen_heading = False
    for raw in str(text or "").splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        if _is_heading(stripped):
            current_section = stripped
            in_bullet_section = _is_bullet_section(stripped)
            seen_heading = True
            continue
        if not in_bullet_section and not seen_heading:
            # No headings at all: treat the entire document as bullet content.
            in_bullet_section = True
        if not in_bullet_section:
            continue
        lines.append((stripped, raw, current_section))
    return lines


def _html_to_text(html: str) -> str:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(str(html or ""), "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        parts: list[str] = []
        for heading in soup.find_all(re.compile(r"^h[1-6]$", re.IGNORECASE)):
            parts.append(heading.get_text(" ", strip=True))
        for item in soup.find_all("li"):
            parts.append(f"- {item.get_text(' ', strip=True)}")
        return "\n".join(parts)
    except Exception:
        return re.sub(r"<[^>]+>", " ", str(html or ""))


def parse_resume_bullets(base_resume_path: str | Path) -> list[dict[str, Any]]:
    """Deterministically parse every bullet from a base resume file.

    Supports ``.docx`` (python-docx), ``.html/.htm`` and plain text/markdown.
    Returns an ordered list of bullet entries; never calls a model.
    """
    path = Path(base_resume_path)
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return _parse_docx_bullets(path)
    text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    if suffix in {".html", ".htm"}:
        text = _html_to_text(text)
    return _bullet_entries(_docs_lines_from_text(text))


def _heading_level(style: str) -> int:
    """Return the numeric level of a ``Heading N`` style, else 0."""
    match = re.match(r"^Heading\s+(\d+)$", str(style or "").strip(), re.IGNORECASE)
    return int(match.group(1)) if match else 0


def _parse_docx_bullets(path: Path) -> list[dict[str, Any]]:
    from docx import Document
    from src.workflow.artifacts import MaterialFormatError, _canonical_content

    try:
        layout = _canonical_content(path, ("Summary", "Education", "Experience", "Projects", "Skills"))
    except MaterialFormatError:
        layout = None
    if layout is not None:
        entries = []
        job_index = 0
        for label, rows in layout["sections"].items():
            if label not in {"Experience", "Projects"}:
                continue
            group = ""
            bullet_index = 0
            job_index += 1
            for row in rows:
                if row["style"] == "Heading 3":
                    if group or bullet_index:
                        job_index += 1
                    group = row["owner"]
                    bullet_index = 0
                elif row["style"] == "List Bullet":
                    bullet_index += 1
                    entries.append(_entry(f"job_{job_index}_bullet_{bullet_index}", row["text"],
                                          layout["titles"][label], group))
        return entries

    doc = Document(str(path))
    lines: list[tuple[str, str, str]] = []
    current_section = ""
    in_bullet_section = False
    for para in doc.paragraphs:
        text = (para.text or "").strip()
        if not text:
            continue
        style = (para.style.name if para.style else "") or ""
        if style == "Title":
            continue
        level = _heading_level(style)
        if level:
            # Only top-level section headings (H1/H2) redefine the bullet region.
            # Sub-headings (H3+, e.g. company/role headers) stay *inside* the
            # current section so their bullets are still captured.
            if level <= 2:
                current_section = text
                in_bullet_section = _is_bullet_section(text)
            elif in_bullet_section:
                lines.append((text, para.text or text, current_section))
            continue
        if not in_bullet_section:
            continue
        is_list_style = any(hint in style.lower() for hint in _LIST_STYLE_HINTS)
        if _strip_bullet(text) is not None or is_list_style:
            lines.append((text, para.text or text, current_section))
            continue
        if _looks_like_job_header(text, raw=para.text or ""):
            lines.append((text, para.text or text, current_section))
            continue
        # Unmarked paragraph inside a bullet section: treat as bullet content.
        lines.append((f"- {text}", para.text or text, current_section))
    return _bullet_entries(lines)


def _inches(value: Any, default: float) -> float:
    try:
        return round(float(value.inches), 4)
    except Exception:  # noqa: BLE001 - EMU/None/unsupported types fall back
        return default


def _style_pt(doc: Any, name: str, default: float) -> float:
    try:
        size = doc.styles[name].font.size
        return round(float(size.pt), 2) if size is not None else default
    except Exception:  # noqa: BLE001
        return default


def extract_resume_layout(path: str | Path) -> dict[str, Any]:
    """Extract the base resume's own page/layout footprint (deterministic).

    Returns page size, margins, font sizes and section order so a generated
    resume can reproduce the *uploaded* document's geometry instead of a
    hardcoded template. Non-DOCX files (PDF/text) return an empty mapping and
    the caller falls back to defaults.
    """
    path = Path(path)
    if path.suffix.lower() != ".docx" or not path.exists():
        return {}
    try:
        from docx import Document as _DocxDocument
    except Exception:  # noqa: BLE001
        return {}
    try:
        doc = _DocxDocument(str(path))
        section = doc.sections[0]
    except Exception:  # noqa: BLE001
        return {}

    family = "Arial"
    try:
        normal_font = doc.styles["Normal"].font.name
        family = normal_font or family
    except Exception:  # noqa: BLE001
        pass

    page = {
        "width_in": _inches(getattr(section, "page_width", None), 8.27),
        "height_in": _inches(getattr(section, "page_height", None), 11.69),
        "orientation": str(getattr(section, "orientation", "") or ""),
    }
    margins = {
        "top_in": _inches(getattr(section, "top_margin", None), 0.5),
        "right_in": _inches(getattr(section, "right_margin", None), 0.5),
        "bottom_in": _inches(getattr(section, "bottom_margin", None), 0.5),
        "left_in": _inches(getattr(section, "left_margin", None), 0.5),
    }
    body_pt = _style_pt(doc, "Body Text", _style_pt(doc, "Normal", 10.0))
    fonts = {
        "family": family,
        "name_pt": _style_pt(doc, "Title", _style_pt(doc, "Heading 1", 15.0)),
        "section_pt": _style_pt(doc, "Heading 2", 9.0),
        "entry_pt": _style_pt(doc, "Heading 3", max(body_pt, 9.0)),
        "body_pt": body_pt,
    }

    sections: list[str] = []
    for para in doc.paragraphs:
        style = (para.style.name if para.style else "") or ""
        text = (para.text or "").strip()
        if style == "Heading 2" and text:
            sections.append(text)
    return {
        "page": page,
        "margins": margins,
        "fonts": fonts,
        "sections": sections,
        "layout_version": LAYOUT_VERSION,
    }


def derive_constraints_from_sections(
    existing_resume: str,
    existing_sections: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Derive bullet constraints from in-memory resume text/sections (no cache).

    Used by the tailor when no base resume *path* is available. Deterministic.
    """
    text = str(existing_resume or "")
    if not text and existing_sections:
        parts: list[str] = []
        for name, value in existing_sections.items():
            parts.append(str(name))
            parts.append(str(value))
        text = "\n".join(parts)
    entries = _bullet_entries(_docs_lines_from_text(text))
    if entries:
        return entries
    # Fall back to section text lines when no bullet markers/headings exist.
    for name, value in (existing_sections or {}).items():
        if not _is_bullet_section(str(name)):
            continue
        for line in str(value or "").splitlines():
            cleaned = (_strip_bullet(line) or line.strip()).strip()
            if len(cleaned) >= 20:
                entries.append(_entry(f"job_1_bullet_{len(entries) + 1}", cleaned, str(name), ""))
    return entries


def build_constraints_result(
    bullets: list[dict[str, Any]],
    *,
    source_hash: str = "",
    source_mtime: float = 0.0,
    source_path: str = "",
    cached: bool = False,
    layout: dict[str, Any] | None = None,
) -> dict[str, Any]:
    constraints = {
        bullet["bullet_id"]: {
            "chars": bullet["chars"],
            "words": bullet["words"],
            "target_chars_min": bullet["target_chars_min"],
            "target_chars_max": bullet["target_chars_max"],
            "target_words_min": bullet["target_words_min"],
            "target_words_max": bullet["target_words_max"],
        }
        for bullet in bullets
    }
    return {
        "ok": True,
        "tracker_version": TRACKER_VERSION,
        "source_path": source_path,
        "source_hash": source_hash,
        "source_mtime": source_mtime,
        "bullet_count": len(bullets),
        "cached": cached,
        "bullets": bullets,
        "constraints": constraints,
        "layout": dict(layout or {}),
        "generated_at": _utc_now(),
    }


def _default_track_path(base_resume_path: Path) -> Path:
    return base_resume_path.with_name(f"{base_resume_path.name}.track.json")


def _file_fingerprint(path: Path) -> tuple[str, float]:
    data = path.read_bytes()
    return "sha256:" + hashlib.sha256(data).hexdigest(), float(path.stat().st_mtime)


def get_base_bullet_constraints(
    base_resume_path: str | Path,
    track_file_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return (and cache) the per-bullet length constraints for a base resume.

    The result is recalculated when the base resume hash **or** modification time
    changes; otherwise the cached track file is returned with ``cached: True``.
    """
    path = Path(base_resume_path)
    if not path.exists() or not path.is_file():
        return {
            "ok": False,
            "reason": f"base resume not found: {path}",
            "source_path": str(path),
            "bullet_count": 0,
            "cached": False,
            "bullets": [],
            "constraints": {},
            "tracker_version": TRACKER_VERSION,
        }

    source_hash, source_mtime = _file_fingerprint(path)
    track_path = Path(track_file_path) if track_file_path is not None else _default_track_path(path)

    if track_path.exists():
        try:
            cached = json.loads(track_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, ValueError):
            cached = None
        if (
            isinstance(cached, dict)
            and cached.get("tracker_version") == TRACKER_VERSION
            and cached.get("source_hash") == source_hash
            and float(cached.get("source_mtime") or 0.0) == source_mtime
            and isinstance(cached.get("bullets"), list)
            and isinstance(cached.get("layout"), dict)
        ):
            result = dict(cached)
            result["cached"] = True
            result["ok"] = True
            return result

    bullets = parse_resume_bullets(path)
    result = build_constraints_result(
        bullets,
        source_hash=source_hash,
        source_mtime=source_mtime,
        source_path=str(path),
        cached=False,
        layout=extract_resume_layout(path),
    )
    try:
        track_path.parent.mkdir(parents=True, exist_ok=True)
        track_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        # A read-only cache location must never break tailoring.
        pass
    return result


def get_resume_layout(
    base_resume_path: str | Path,
    track_file_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return the cached/refreshed base-resume layout (page size, margins, fonts).

    Reuses the same track file as :func:`get_base_bullet_constraints`, so a
    changed base resume refreshes both the bullet constraints and the layout in
    one deterministic pass. Returns ``{"ok": bool, "layout": {...}, ...}``.
    """
    result = get_base_bullet_constraints(base_resume_path, track_file_path)
    layout = result.get("layout") if isinstance(result, dict) else None
    return {
        "ok": bool(result.get("ok")) if isinstance(result, dict) else False,
        "reason": str(result.get("reason") or "") if isinstance(result, dict) else "",
        "layout": dict(layout or {}) if isinstance(layout, dict) else {},
        "cached": bool(result.get("cached")) if isinstance(result, dict) else False,
        "source_hash": str(result.get("source_hash") or "") if isinstance(result, dict) else "",
    }


def bullet_constraint_lookup(constraints: Any) -> dict[str, dict[str, Any]]:
    """Normalize a constraints payload (tracker result or bullet list) to a map."""
    if isinstance(constraints, dict):
        if isinstance(constraints.get("constraints"), dict):
            return constraints["constraints"]
        bullets = constraints.get("bullets")
        if isinstance(bullets, list):
            return {str(item.get("bullet_id", "")): item for item in bullets if isinstance(item, dict)}
    if isinstance(constraints, (list, tuple)):
        return {str(item.get("bullet_id", "")): item for item in constraints if isinstance(item, dict)}
    return {}


def bullet_list(constraints: Any) -> list[dict[str, Any]]:
    """Normalize a constraints payload to an ordered list of bullet entries."""
    if isinstance(constraints, dict):
        bullets = constraints.get("bullets")
        if isinstance(bullets, list):
            return [item for item in bullets if isinstance(item, dict)]
    if isinstance(constraints, (list, tuple)):
        return [item for item in constraints if isinstance(item, dict)]
    return []


__all__ = [
    "TRACKER_VERSION",
    "LAYOUT_VERSION",
    "DEFAULT_LENGTH_MARGIN",
    "parse_resume_bullets",
    "extract_resume_layout",
    "derive_constraints_from_sections",
    "build_constraints_result",
    "get_base_bullet_constraints",
    "get_resume_layout",
    "bullet_constraint_lookup",
    "bullet_list",
]
