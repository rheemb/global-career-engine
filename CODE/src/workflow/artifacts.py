"""Final resume-PDF artifact generation (worker finalization).

This module is the bridge between the durable workflow and the **existing**
rendering stack: it never re-implements parsing or PDF layout. It:

- resolves the pinned base resume through :class:`ingestion.registry.BaseResumeRegistry`;
- parses it with the Node document bridge (:class:`ingestion.document_bridge.DocumentBridge`);
- renders the resume HTML to PDF with the existing Node Playwright script
  (``src/document-processor/render-pdf.mjs``);
- records the immutable ``resume_pdf`` artifact (path + digest + bullet diff) in
  the workflow store's ``artifact_manifest``.

Missing base resume is an explicit, honest failure (never a silent fallback), so
the worker can mark the workflow ``FAILED`` with a clear reason.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from src.paths import CONFIG_DIR, PROJECT_ROOT

from src.paths import DATA_ROOT, BROWSER_ROOT
ARTIFACT_ROOT = DATA_ROOT / "artifacts"
RENDER_SCRIPT = BROWSER_ROOT / "render-pdf.mjs"
DATA_REGISTRY_ROOT = DATA_ROOT / "base_resumes"
from src.paths import RUNTIME_ROOT
CONFIG_REGISTRY_ROOT = RUNTIME_ROOT / "config" / "base_resumes"

# --- Server-owned, versioned résumé render specification --------------------
# The render spec is layout only. It never injects, rewrites or infers a fact.
# It is derived from the persisted draft and the published template config, so
# the exact same inputs always produce the same specification and bytes.
RENDER_SPEC_SCHEMA = "resume-render-spec/v1"
PDF_METADATA_SCHEMA = "pdf-metadata/v1"
ALLOWED_FONT_FAMILIES = frozenset({
    "Calibri", "Arial", "Segoe UI", "Helvetica", "Helvetica Neue", "Georgia",
    "Times New Roman", "Verdana",
})
FONT_POINT_BOUNDS = {
    "body_pt": (7.0, 12.0),
    "section_pt": (8.0, 14.0),
    "entry_pt": (7.0, 12.0),
    "name_pt": (12.0, 24.0),
}
DEFAULT_RENDER_FONTS = {
    "family": "Calibri", "name_pt": 22.0, "section_pt": 11.0,
    "entry_pt": 9.5, "body_pt": 9.5,
}


class RenderSpecError(ValueError):
    """An owner-supplied render specification is unsupported or unsafe."""


def normalize_fonts(value: Any) -> dict[str, Any]:
    """Allowlist and bound-check owner font choices; reject anything else."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise RenderSpecError("font settings must be an object")
    cleaned = dict(DEFAULT_RENDER_FONTS)
    for key, raw in value.items():
        if key == "family":
            family = str(raw or "").strip()
            if family not in ALLOWED_FONT_FAMILIES:
                raise RenderSpecError("unsupported font family")
            cleaned["family"] = family
        elif key in FONT_POINT_BOUNDS:
            try:
                number = float(raw)
            except (TypeError, ValueError):
                raise RenderSpecError(f"invalid {key}") from None
            low, high = FONT_POINT_BOUNDS[key]
            if not low <= number <= high or number != number:
                raise RenderSpecError(f"{key} must be between {low:g} and {high:g} pt")
            cleaned[key] = number
        else:
            raise RenderSpecError(f"unknown font setting: {key}")
    return {key: cleaned[key] for key in
            ("family", "name_pt", "section_pt", "entry_pt", "body_pt")}


def _raw_template_config() -> dict[str, Any]:
    import yaml

    path = CONFIG_DIR / "country_templates.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def render_spec_from_draft(draft: dict[str, Any] | None) -> dict[str, Any]:
    """The immutable render specification implied by a draft and published config."""
    draft = draft or {}
    region = str(draft.get("country") or "").strip().upper()
    templates = _raw_template_config().get("templates") or {}
    entry = templates.get(region) if isinstance(templates, dict) else {}
    entry = entry if isinstance(entry, dict) else {}
    try:
        fonts = normalize_fonts(draft.get("fonts") or {})
        substitution = False
    except RenderSpecError:
        # A legacy/unsupported saved choice is substituted, never promoted.
        fonts = dict(DEFAULT_RENDER_FONTS)
        substitution = True
    return {
        "schema": RENDER_SPEC_SCHEMA,
        "region": region,
        "template_version": str(draft.get("template_version") or ""),
        "template_revision": str(entry.get("template_revision") or ""),
        "fonts": fonts,
        "font_substitution": substitution,
    }


def render_spec_digest(spec: dict[str, Any]) -> str:
    payload = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_pdf_metadata(data: bytes) -> bytes:
    """Replace volatile Chromium dates/IDs with fixed bytes of equal length.

    Byte length is preserved so the PDF xref offsets remain valid. This runs
    after the renderer's text/width QA and before any digest is computed.
    """
    fixed_date = b"D:20000101000000+00'00'"

    def _date(match: re.Match[bytes]) -> bytes:
        raw = match.group(0)
        return (fixed_date + b"0" * len(raw))[:len(raw)]

    out = re.sub(rb"D:\d{14}(?:[+-]\d{2}'\d{2}')?", _date, data)

    def _id(match: re.Match[bytes]) -> bytes:
        first, second = match.group(1), match.group(2)
        return (b"/ID [<" + b"0" * len(first) + b"> <" + b"0" * len(second) + b">]")

    return re.sub(rb"/ID\s*\[\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\]", _id, out)


def render_spec_css(fonts: dict[str, Any]) -> str:
    """CSS override applying a validated render spec to a canonical template."""
    cleaned = normalize_fonts(fonts)
    family = cleaned["family"]
    return (
        f"body,.resume{{font-family:'{family}',Calibri,'Segoe UI',Arial,sans-serif;}}"
        f"body,.summary,li,.skills-grid td,.contact-row,.links-row,.contact{{font-size:{cleaned['body_pt']:g}pt;}}"
        f".name{{font-size:{cleaned['name_pt']:g}pt;}}"
        f".section-title{{font-size:{cleaned['section_pt']:g}pt;}}"
        f".entry-title,.entry-date,.entry-subtitle{{font-size:{cleaned['entry_pt']:g}pt;}}"
    )


def artifact_pdf_path(workflow_id: str) -> Path:
    return ARTIFACT_ROOT / f"{workflow_id}.pdf"


def _safe_html(text: str) -> str:
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _registry_roots() -> list[Path]:
    roots = [DATA_REGISTRY_ROOT, CONFIG_REGISTRY_ROOT]
    return [root for root in roots if root.exists()]


def _selected_domain(workflow: Any) -> str:
    """The persisted profile domain for a workflow, or the sole available domain.

    Never silently defaults to ``data_engineering`` unless it is actually the
    only registered domain (backward-compatible with existing runs).
    """
    from src.agents.profile_selection import selected_domain_from_workflow

    domain = selected_domain_from_workflow(workflow)
    if domain:
        return domain
    try:
        from src.agents.profile_selection import available_base_resume_domains

        domains = available_base_resume_domains()
        if len(domains) == 1:
            return domains[0]
    except Exception:  # noqa: BLE001
        pass
    return "data_engineering"


def _path_for_version(root: Path, version: Any) -> Path | None:
    filename = str(getattr(version, "filename", "") or "")
    if not filename:
        return None
    candidate = Path(filename)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    direct = root / candidate
    if direct.exists():
        return direct
    key = getattr(version, "key", None)
    country = str(getattr(key, "country_code", "") or "")
    domain = getattr(getattr(key, "domain_id", None), "value", "") or ""
    patterns = [f"{country}_{domain}_*", f"*{candidate.name}"]
    for pattern in patterns:
        matches = sorted(path for path in root.glob(pattern) if path.suffix.lower() in {".docx", ".pdf"})
        if matches:
            return matches[-1]
    return None


def resolve_base_resume(country: str, domain: str = "") -> Path | None:
    """Resolve the pinned base resume file for ``(country, domain)`` or ``None``."""
    from src.ingestion.registry import BaseResumeRegistry
    from src.workflow.domain import _canonical_destination

    country = _canonical_destination(str(country or "").strip().upper())
    if country == "UK":
        country = "GB"
    domain = str(domain or "").strip()
    if not country:
        return None
    for root in _registry_roots():
        try:
            registry = BaseResumeRegistry(root)
            resolved = registry.resolve(country, domain) if domain else None
            if resolved is None:
                versions = registry.list_versions(country_code=country)
                resolved = max(versions, key=lambda item: item.version) if versions else None
        except Exception:  # noqa: BLE001 - registry drift must not crash the worker
            resolved = None
        if resolved is not None:
            path = _path_for_version(root, resolved)
            if path is not None and path.exists():
                return path
    return None


def _base_text(base_path: Path) -> str:
    from src.ingestion.document_bridge import DocumentBridge

    try:
        document = DocumentBridge().parse(base_path, request_id=f"render:{base_path.name}")
    except Exception:  # noqa: BLE001 - fall back to no text; caller reports honestly
        return ""
    return document.plain_text or ""


def _draft_bullets(draft: dict[str, Any]) -> list[str]:
    bullets: list[str] = []
    for section in draft.get("sections") or []:
        if not isinstance(section, dict):
            continue
        for bullet in section.get("bullets") or []:
            text = ""
            if isinstance(bullet, dict):
                text = str(bullet.get("text") or "").strip()
            elif isinstance(bullet, str):
                text = bullet.strip()
            if text:
                bullets.append(text)
    return bullets


def _normalized_bullets(bullets: list[str]) -> list[str]:
    return [" ".join(str(bullet or "").lower().split()) for bullet in bullets if str(bullet or "").strip()]


def _original_bullets(base_path: Path, text: str) -> list[str]:
    try:
        from src.ingestion.base_resume_tracker import parse_resume_bullets

        parsed = parse_resume_bullets(base_path)
        bullets = [str(item.get("text") or "").strip() for item in parsed if str(item.get("text") or "").strip()]
        if bullets:
            return bullets
    except Exception:  # noqa: BLE001 - fall back to bridge text below
        pass
    return [line.strip().lstrip("-*• ").strip() for line in text.splitlines() if line.strip()]


def _draft_summary(draft: dict[str, Any]) -> str:
    for section in draft.get("sections") or []:
        if isinstance(section, dict) and str(section.get("name") or "").strip().lower() == "summary":
            return str(section.get("text") or "").strip()
    return ""


def _draft_section_bullets(draft: dict[str, Any], name_fragment: str) -> list[tuple[str, str]]:
    return [(group, text) for group, text, _source in _draft_section_placements(draft, name_fragment)]


def _draft_section_placements(draft: dict[str, Any], name_fragment: str) -> list[tuple[str, str, str]]:
    """Return the declared owner, rendered text and optional exact source quote."""
    wanted = str(name_fragment or "").strip().lower()
    placements = []
    for section in draft.get("sections") or []:
        if not isinstance(section, dict):
            continue
        name = str(section.get("name") or "").strip().lower()
        if not wanted or wanted not in name:
            continue
        for bullet in section.get("bullets") or []:
            if isinstance(bullet, dict):
                text = str(bullet.get("text") or "").strip()
                group = str(bullet.get("group") or "").strip()
                source = str(bullet.get("source_text") or "").strip()
            else:
                text = str(bullet or "").strip()
                group = ""
                source = ""
            if text:
                placements.append((group, text, source))
    return placements


def _parse_docx_resume_layout(base_path: Path) -> dict[str, Any]:
    """Read the selected DOCX in its authored paragraph and section order."""
    try:
        from docx import Document as DocxDocument
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("python-docx is required for base-template rendering") from exc

    doc = DocxDocument(str(base_path))
    if doc.element.body.xpath(".//w:tbl"):
        raise MaterialFormatError("Move résumé content out of Word tables into styled paragraphs before publishing.")
    links: dict[str, str] = {}
    for rel in doc.part.rels.values():
        if "hyperlink" not in str(rel.reltype):
            continue
        target = str(rel.target_ref or "")
        lower = target.lower()
        if lower.startswith("mailto:"):
            links["email"] = target.replace("mailto:", "")
        elif "linkedin.com/in/" in lower:
            links["linkedin"] = target
        elif "github.com/" in lower:
            links.setdefault("github", target)

    sections: list[dict[str, Any]] = []
    header: list[dict[str, Any]] = []
    found_name = False
    pending_breaks = 0
    for paragraph in doc.paragraphs:
        block, pending_breaks = _docx_block(paragraph, pending_breaks)
        if not block:
            continue
        if block["page_break"] and not (header or sections):
            raise MaterialFormatError("The base résumé begins with a Word page break. Remove the leading blank page before publishing.")
        if block["style"] == "Heading 2":
            sections.append({"title": block["text"], "heading": block, "blocks": []})
        elif sections:
            sections[-1]["blocks"].append(block)
        else:
            block["is_name"] = not found_name and block["style"] in {"Title", "Heading 1"}
            found_name = found_name or block["is_name"]
            header.append(block)

    if pending_breaks:
        raise MaterialFormatError("The base résumé ends with a Word page break. Remove the trailing blank page before publishing.")
    for section in sections:
        if _section_key(section["title"]) in {"experience", "projects"}:
            _classify_entry_rows(section["blocks"], strict=False)
    if not found_name:
        header.insert(0, {"text": base_path.stem.replace("_", " "), "is_name": True})
    return {"header": header, "links": links, "sections": sections}


def _docx_block(paragraph, pending_breaks: int) -> tuple[dict[str, Any] | None, int]:
    from docx.oxml.ns import qn

    fmt = paragraph.paragraph_format
    style = paragraph.style
    default = style.paragraph_format if style is not None else None

    def setting(attribute):
        direct = getattr(fmt, attribute)
        return direct if direct is not None else getattr(default, attribute, None)

    breaks_before = pending_breaks + int(bool(setting("page_break_before")))
    text = paragraph.text.strip()
    seen_text = False
    breaks_after = 0
    for element in paragraph._p.iter():
        if element.tag == qn("w:br") and element.get(qn("w:type")) == "page":
            if seen_text:
                breaks_after += 1
            else:
                breaks_before += 1
        elif element.tag == qn("w:t") and (element.text or "").strip():
            if breaks_after:
                raise MaterialFormatError("Move the Word page break between paragraphs before publishing.")
            seen_text = True
    if not text:
        return None, breaks_before
    if breaks_before > 1:
        raise MaterialFormatError("The base résumé has consecutive Word page breaks. Remove the blank pages between sections before publishing.")

    css = []
    for word_name, css_name in (("space_before", "margin-top"), ("space_after", "margin-bottom")):
        value = setting(word_name)
        if value is not None:
            css.append(f"{css_name}:{value.pt:g}pt")
    line_spacing = setting("line_spacing")
    if line_spacing is not None:
        css.append(f"line-height:{line_spacing.pt:g}pt" if hasattr(line_spacing, "pt") else f"line-height:{line_spacing:g}")
    alignment = setting("alignment")
    if alignment is not None and int(alignment) in {0, 1, 2, 3}:
        css.append(f"text-align:{('left', 'center', 'right', 'justify')[int(alignment)]}")
    return {**_docx_row(paragraph, text), "css": ";".join(css),
            "page_break": bool(breaks_before)}, breaks_after


def _docx_row(paragraph, text: str) -> dict[str, Any]:
    """Read list semantics and leading emphasis separately from the Word style."""
    from docx.oxml.ns import qn

    style = paragraph.style
    name = style.name if style else ""
    numbering = paragraph._p.xpath("./w:pPr/w:numPr/w:numId")
    while not numbering and style is not None:
        numbering = style.element.xpath("./w:pPr/w:numPr/w:numId")
        style = style.base_style
    marker = re.match(r"^[•·▪◦]\s+|^[-*]\s+", text)
    is_bullet = (bool(numbering and numbering[0].get(qn("w:val")) not in {None, "0"})
                 or bool(marker))
    leading_bold = ""
    for run in paragraph.runs:
        if run.text.strip() and not (run.bold or (run.bold is None and run.style and run.style.font.bold)):
            break
        leading_bold += run.text
    return {"text": text, "bullet_text": text[marker.end():].strip() if marker else text,
            "style": name, "is_bullet": is_bullet, "leading_bold": leading_bold.strip()}


def _classify_entry_rows(rows: list[dict[str, Any]], *, strict: bool) -> None:
    """Classify source order once for both evidence extraction and rendering."""
    styles = {"Normal", "Body Text", "Subtitle"}
    paired_detail = -1
    for index, row in enumerate(rows):
        style = row["style"]
        if style == "Heading 3":
            row["owner"] = _entry_fields(row["text"])[0]
            continue
        if row["is_bullet"]:
            row["style"] = "List Bullet"
            row["text"] = row["bullet_text"]
            continue
        if style not in styles:
            if strict:
                raise MaterialFormatError("Use Word numbering for bullets and styled paragraphs for fixed entry details.")
            continue
        next_row = rows[index + 1] if index + 1 < len(rows) else {}
        after_detail = rows[index + 2] if index + 2 < len(rows) else {}
        before_bullets = next_row.get("is_bullet")
        before_dated_detail = (
            re.search(r"\b(?:19|20)\d{2}\b", next_row.get("text", ""))
            and not next_row.get("is_bullet") and after_detail.get("is_bullet")
        )
        if row["leading_bold"] and index != paired_detail and (before_bullets or before_dated_detail):
            row["style"] = "Heading 3"
            row["owner"] = row["leading_bold"]
            if before_dated_detail:
                paired_detail = index + 1
        else:
            row["style"] = "Normal"


def _block_attrs(block: dict[str, Any]) -> str:
    css = block.get("css") or ""
    values = f' style="{_safe_html(css)}"' if css else ""
    if block.get("page_break"):
        values += ' data-resume-page-break="true"'
    return values


def _html_contact(contact: str, links: dict[str, str]) -> str:
    value = _safe_html(contact)
    email = links.get("email", "")
    if email and email in value:
        value = value.replace(_safe_html(email), f'<a href="mailto:{_safe_html(email)}">{_safe_html(email)}</a>')
    if links.get("linkedin"):
        value = re.sub(r"\bLinkedIn\b", f'<a href="{_safe_html(links["linkedin"])}">LinkedIn</a>', value, count=1)
    if links.get("github"):
        value = re.sub(r"\bGitHub\b", f'<a href="{_safe_html(links["github"])}">GitHub</a>', value, count=1)
    return value.replace("\t", " ")


def _skills_row_formats(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    previous_after = 0.0
    for index, block in enumerate(blocks):
        styles = dict(part.split(":", 1) for part in (block.get("css") or "").split(";") if part)
        before = float(styles.pop("margin-top", "0pt").removesuffix("pt"))
        after = float(styles.pop("margin-bottom", "0pt").removesuffix("pt"))
        # Word uses the larger of adjacent paragraph gaps. Table cells cannot
        # collapse margins, so place that gap once as padding on the next row.
        gap = before if block.get("page_break") else max(previous_after, before)
        if gap:
            styles["--skills-before"] = f"{gap:g}pt"
        if after and (index == len(blocks) - 1 or blocks[index + 1].get("page_break")):
            styles["--skills-after"] = f"{after:g}pt"
        rows.append({**block, "css": ";".join(f"{key}:{value}" for key, value in styles.items())})
        previous_after = after
    return rows


def _render_skills_lines(blocks: list[dict[str, Any]]) -> str:
    rows = []
    for block in _skills_row_formats(blocks):
        line = block["text"]
        attrs = _block_attrs(block)
        if ":" in line:
            label, value = line.split(":", 1)
            rows.append(f'<tr{attrs}><td class="skills-label">{_safe_html(label.strip())}:</td><td>{_safe_html(value.strip())}</td></tr>')
        else:
            rows.append(f'<tr{attrs}><td colspan="2">{_safe_html(line)}</td></tr>')
    return '<table class="skills-grid">' + "".join(rows) + "</table>" if rows else ""


def _entry_fields(text: str) -> list[str]:
    raw = str(text or "").strip()
    if "\t" in raw:
        return [field.strip() for field in raw.split("\t") if field.strip()]
    matches = list(re.finditer(r" {2,}", raw))
    if matches:
        last = matches[-1]
        return [raw[:last.start()].strip(), raw[last.end():].strip()]
    return [raw]


def _split_header(text: str) -> tuple[str, str]:
    """Project an ordered entry row into a label and right-hand detail."""
    fields = _entry_fields(text)
    return (" ".join(fields[:-1]), fields[-1]) if len(fields) > 1 else (fields[0], "")


def _right_aligned_row(text: str, *, strong: bool = False, cls: str = "entry-header", attrs: str = "") -> str:
    first, *details = _entry_fields(text)
    title = f"<strong>{_safe_html(first)}</strong>" if strong else _safe_html(first)
    left = " ".join([title, *(_safe_html(field) for field in details[:-1])])
    right = f'<span class="entry-date">{_safe_html(details[-1])}</span>' if details else ""
    return f'<div class="{cls}"{attrs}><span class="entry-title">{left}</span>{right}</div>'


def _section_key(title: str) -> str:
    normalized = re.sub(r"\s+", " ", str(title or "").strip().lower())
    if "summary" in normalized or "profile" in normalized:
        return "summary"
    if "skill" in normalized or "technical" in normalized:
        return "skills"
    if "experience" in normalized or "employment" in normalized:
        return "experience"
    if "project" in normalized:
        return "projects"
    if "education" in normalized:
        return "education"
    return normalized


def _norm_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


class MaterialFormatError(ValueError):
    """The rendered document lost structure required by the selected base."""


class MaterialAttributionError(ValueError):
    """A draft claim cannot be placed under one proven employer or project."""


def _owned_assignments(
    blocks: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    replacements: list,
) -> dict[int, str]:
    assignment = {}
    generic = {"", "experience", "workexperience", "professionalexperience", "project", "projects"}
    for group, text, *source in replacements:
        key = " ".join(group.casefold().split())
        if _norm_key(key) in generic:
            # With no owner, only a uniquely identifiable original slot may be retained.
            positions = [
                position for entry in entries for position in entry["slots"]
                if str(blocks[position].get("text") or "").strip() == text
            ]
            if len(positions) != 1 or positions[0] in assignment:
                raise MaterialAttributionError("An unscoped material bullet could not be tied to its original slot.")
            assignment[positions[0]] = text
            continue
        owners = [entry for entry in entries if " ".join(entry["header"].casefold().split()) == key]
        if len(owners) != 1:
            raise MaterialAttributionError("A material bullet has no unique exact employer or project heading.")
        available = [slot for slot in owners[0]["slots"] if slot not in assignment]
        if source and source[0]:
            available = [slot for slot in available if blocks[slot]["text"] == source[0]]
            if len(available) != 1:
                raise MaterialAttributionError("A tailored bullet needs a unique matching source slot under its owner.")
        position = next(iter(available), None)
        if position is None:
            raise MaterialAttributionError("A material bullet has no remaining slot under its employer or project.")
        assignment[position] = text
    return assignment


def _experience_entries(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for position, block in enumerate(blocks):
        style = str(block.get("style") or "")
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if style == "Heading 3":
            current = {"header": block.get("owner") or _entry_fields(text)[0], "position": position, "slots": []}
            entries.append(current)
        elif style != "Normal":
            if current is None:
                current = {"header": "", "position": None, "slots": []}
                entries.append(current)
            current["slots"].append(position)
    return entries


def _render_experience_blocks(
    blocks: list[dict[str, Any]], replacements: list, *, require_owner: bool = False,
) -> list[str]:
    """Place tailored bullets in experience/project entries."""
    entries = _experience_entries(blocks)
    assignment = (
        _owned_assignments(blocks, entries, replacements)
        if require_owner else _legacy_assignments(entries, [item[:2] for item in replacements])
    )
    rendered_parts: list[str] = []
    in_list = False
    entry_open = False
    for position, block in enumerate(blocks):
        style = str(block.get("style") or "")
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if style == "Heading 3":
            if in_list:
                rendered_parts.append("</ul>")
                in_list = False
            if entry_open:
                rendered_parts.append("</div>")
            rendered_parts.append('<div class="entry avoid-break">')
            entry_open = True
            rendered_parts.append(_right_aligned_row(text, strong=True, attrs=_block_attrs(block)))
        elif style == "Normal":
            if in_list:
                rendered_parts.append("</ul>")
                in_list = False
            rendered_parts.append(_right_aligned_row(text, cls="entry-subtitle", attrs=_block_attrs(block)))
        else:
            if not in_list:
                rendered_parts.append("<ul>")
                in_list = True
            rendered_parts.append(f"<li{_block_attrs(block)}>{_safe_html(assignment.get(position, text))}</li>")
    if in_list:
        rendered_parts.append("</ul>")
    if entry_open:
        rendered_parts.append("</div>")
    return rendered_parts


def _legacy_assignments(entries: list[dict[str, Any]], replacements: list[tuple[str, str]]) -> dict[int, str]:
    # Section-level group names are not employer names; treat them as groupless.
    generic_names = {"experience", "work experience", "project", "projects"}
    named: list[tuple[str, str]] = []
    generic: list[str] = []
    for group, text in replacements:
        if group and group.strip().lower() not in generic_names:
            named.append((group, text))
        else:
            generic.append(text)
    assignment: dict[int, str] = {}
    used: set[int] = set()
    matched = 0
    for entry in entries:
        header_key = _norm_key(entry["header"])
        if not header_key:
            continue
        for position in entry["slots"]:
            hit = None
            for index, (group, _text) in enumerate(named):
                if index in used:
                    continue
                group_key = _norm_key(group)
                if group_key and (group_key in header_key or header_key in group_key):
                    hit = index
                    break
            if hit is not None:
                used.add(hit)
                assignment[position] = named[hit][1]
                matched += 1
    if named and matched == 0:
        # Fallback: no employer matched; fill slots sequentially in draft order.
        ordered = [text for _group, text in replacements]
        slot_index = 0
        for entry in entries:
            for position in entry["slots"]:
                if slot_index < len(ordered):
                    assignment[position] = ordered[slot_index]
                    slot_index += 1
    else:
        generic_index = 0
        for entry in entries:
            for position in entry["slots"]:
                if position in assignment:
                    continue
                if generic_index < len(generic):
                    assignment[position] = generic[generic_index]
                    generic_index += 1

    return assignment


def _render_section(section: dict[str, Any], draft: dict[str, Any]) -> str:
    key = _section_key(str(section.get("title") or ""))
    blocks = list(section.get("blocks") or [])
    attrs = _block_attrs(section.get("heading", {}))
    parts = [f'<div class="section"><div class="section-title"{attrs}>{_safe_html(section["title"])}</div>']
    if key == "summary":
        summary = _draft_summary(draft) if len(blocks) == 1 else ""
        for block in blocks:
            body = summary or block["text"]
            parts.append(f'<div class="summary"{_block_attrs(block)}>{_safe_html(body)}</div>')
    elif key == "skills":
        parts.append(_render_skills_lines(blocks))
    elif key in {"experience", "projects"}:
        replacements = _draft_section_placements(draft, "experience" if key == "experience" else "project")
        parts.extend(_render_experience_blocks(blocks, replacements, require_owner=True))
    elif key == "education":
        for block in blocks:
            text = str(block.get("text") or "").strip()
            if text:
                row = _right_aligned_row(text, strong=True, attrs=_block_attrs(block))
                parts.append(f'<div class="entry">{row}</div>')
    else:
        for block in blocks:
            text = str(block.get("text") or "").strip()
            if text:
                parts.append(f'<p{_block_attrs(block)}>{_safe_html(text)}</p>')
    parts.append("</div>")
    return "\n".join(parts)


def _tracked_layout(base_path: Path) -> dict[str, Any]:
    """Read the cached/refreshed base-resume layout from the deterministic track file.

    The track file is keyed by the base document hash + mtime: unchanged base ->
    cached layout reused; changed base (e.g. a new 2-page resume with different
    page size/margins/fonts) -> the track is recomputed and the new geometry is
    used to render the PDF.
    """
    try:
        from src.ingestion.base_resume_tracker import get_resume_layout

        return dict(get_resume_layout(base_path).get("layout") or {})
    except Exception:  # noqa: BLE001 - fall back to defaults, never break rendering
        return {}


def _resume_css(geometry: dict[str, Any] | None) -> str:
    # Canonical shells provide their own paper geometry and typography. Both
    # rendering paths apply the same pagination and line-wrapping rules.
    entry_layout = (
        ".entry-subtitle{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:0 .7em;}"
        ".entry-header,.entry-subtitle{min-width:0;flex-wrap:wrap;}"
        ".entry-title,.entry-date{min-width:0;white-space:normal;overflow-wrap:anywhere;}"
        ".entry-date{margin-inline-start:auto;text-align:right;}"
        ".resume li{max-width:none;white-space:normal;overflow:visible;overflow-wrap:anywhere;word-break:normal;}"
        "@media print{"
        ".resume .entry{page-break-inside:avoid;break-inside:avoid-page;}"
        ".resume .section-title{page-break-after:avoid;break-after:avoid-page;}"
        ".resume .entry-header,.resume .entry-subtitle{"
        "page-break-inside:avoid;break-inside:avoid-page;page-break-after:avoid;break-after:avoid-page;}"
        ".resume li{page-break-inside:avoid;break-inside:avoid-page;}"
        "}"
    )
    if geometry is None:
        return entry_layout

    page = dict(geometry.get("page") or {})
    margins = dict(geometry.get("margins") or {})
    fonts = dict(geometry.get("fonts") or {})
    width_in = float(page.get("width_in") or 8.27)
    height_in = float(page.get("height_in") or 11.69)
    top = float(margins.get("top_in", 0.5))
    right = float(margins.get("right_in", 0.5))
    bottom = float(margins.get("bottom_in", 0.5))
    left = float(margins.get("left_in", 0.5))
    family = re.sub(r'["\\<>\x00-\x1f]', lambda match: rf"\{ord(match[0]):x} ", str(fonts.get("family") or "Arial"))
    name_pt = float(fonts.get("name_pt") or 15.0)
    section_pt = float(fonts.get("section_pt") or 8.5)
    entry_pt = float(fonts.get("entry_pt") or 8.0)
    body_pt = float(fonts.get("body_pt") or 8.0)
    return (
        f"@page{{size:{width_in}in {height_in}in;margin:{top}in {right}in {bottom}in {left}in;}}"
        "*{box-sizing:border-box;margin:0;padding:0;}"
        f"body{{background:#fff;color:#000;font-family:\"{family}\",Calibri,'Segoe UI',sans-serif;font-size:{body_pt}pt;line-height:1.12;}}"
        f".resume{{width:{width_in - left - right:g}in;}}"
        '[data-resume-page-break="true"]{break-before:page;}'
        ".header{margin-bottom:4px;text-align:center;}"
        f".name{{font-size:{name_pt}pt;font-weight:700;line-height:1.05;margin-bottom:1px;}}"
        f".contact{{font-size:{body_pt}pt;line-height:1.1;}}"
        ".contact.split{display:flex;justify-content:space-between;flex-wrap:wrap;gap:0 8px;}"
        "a,a:visited{color:#0563C1;text-decoration:underline;}"
        ".section{margin-top:3px;margin-bottom:2px;}"
        f".section-title{{font-size:{section_pt}pt;font-weight:700;text-transform:uppercase;border-bottom:0.75px solid #000;letter-spacing:.2px;margin-bottom:2px;padding-bottom:1px;}}"
        f".summary{{font-size:{body_pt}pt;line-height:1.12;text-align:justify;margin-bottom:1px;}}"
        ".entry{margin-bottom:2px;}"
        f".entry-header{{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-weight:700;font-size:{entry_pt}pt;line-height:1.1;margin-top:2px;}}"
        f".entry-subtitle{{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-size:{entry_pt}pt;line-height:1.1;margin-bottom:1px;}}"
        ".entry-date{font-weight:400;font-style:italic;}"
        f"ul{{margin:0 0 1px 13px;padding-left:0;}}li{{font-size:{body_pt}pt;line-height:1.1;margin-bottom:.7px;padding-left:1px;text-align:justify;}}"
        ".skills-grid{width:100%;border-collapse:collapse;margin-top:1px;line-height:1.1;}"
        f".skills-grid td{{font-size:{body_pt}pt;vertical-align:top;"
        "padding-block:var(--skills-before,0) var(--skills-after,0);}"
        ".skills-label{font-weight:700;width:118px;white-space:nowrap;}"
        + entry_layout
    )


def _resume_template_geometry(geometry: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
    if geometry.get("page") and geometry.get("margins"):
        return geometry
    country = draft.get("country")
    if not country:
        return geometry
    from src.ingestion.country_templates import get_country_template

    template = get_country_template(country)
    width, height = (8.5, 11.0) if template.page_size == "Letter" else (8.27, 11.69)
    vertical, horizontal = [float(value.removesuffix("in")) for value in template.margins.split()]
    fonts = dict(geometry.get("fonts") or {})
    draft_fonts = draft.get("fonts") or {}
    if draft_fonts:
        fonts = {
            "family": draft_fonts.get("family") or fonts.get("family") or "Calibri",
            "name_pt": float(draft_fonts.get("name_pt") or fonts.get("name_pt") or 15.0),
            "section_pt": float(draft_fonts.get("section_pt") or fonts.get("section_pt") or 8.5),
            "entry_pt": float(draft_fonts.get("entry_pt") or fonts.get("entry_pt") or 8.0),
            "body_pt": float(draft_fonts.get("body_pt") or fonts.get("body_pt") or 8.0),
        }
    return {
        **geometry,
        "page": geometry.get("page") or {"width_in": width, "height_in": height},
        "margins": geometry.get("margins") or {"top_in": vertical, "bottom_in": vertical,
                                                "left_in": horizontal, "right_in": horizontal},
        "fonts": fonts,
    }


def _canonical_template(draft: dict[str, Any]):
    from src.ingestion.country_templates import MissingCountryTemplateError, get_country_template

    version = draft.get("template_version") or ""
    if version in {"", "cv-us/v1", "cv-eu/v1"}:
        return None
    try:
        template = get_country_template(draft.get("country"))
    except MissingCountryTemplateError as exc:
        raise MaterialFormatError(str(exc)) from exc
    if version != template.template_version or version not in {"cv-us/v2", "cv-eu/v2"}:
        raise MaterialFormatError("The selected résumé template version is unavailable. Request a fresh draft.")
    return template


def _canonical_content(base_path: Path, section_names: tuple[str, ...]) -> dict[str, Any]:
    """Read source text, ownership and header links without importing Word geometry."""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.opc.exceptions import PackageNotFoundError
    from zipfile import BadZipFile
    from urllib.parse import urlsplit

    if base_path.suffix.lower() != ".docx":
        raise MaterialFormatError("Register a styled DOCX to generate a canonical résumé.")
    try:
        doc = Document(base_path)
    except (ValueError, KeyError, PackageNotFoundError, BadZipFile) as exc:
        raise MaterialFormatError("The selected DOCX cannot be read. Register a valid Word document.") from exc
    body = doc.element.body
    if body.xpath(".//w:sym"):
        raise MaterialFormatError("Replace Word symbol runs with their Unicode text before rendering.")
    # Decorative drawings/pictures carry no résumé text. Real base résumés
    # routinely contain logos and icons, so they are ignored rather than
    # treated as unsupported material. Word structures that can hide, duplicate
    # or reassign authored text still fail closed.
    if body.xpath(".//w:tbl | .//w:altChunk | .//w:sdt | .//w:ins | .//w:del"
                  " | .//w:footnoteReference | .//w:endnoteReference | .//w:fldSimple | .//w:fldChar"
                  " | .//w:object | .//w:delText | .//w:moveFrom | .//w:moveTo"):
        raise MaterialFormatError("Move résumé content into styled body paragraphs and accept outstanding Word revisions.")
    if body.xpath(".//w:cols[@w:num and @w:num!='1'] | .//w:cols[count(w:col)>1]"):
        raise MaterialFormatError("Use a single-column DOCX so each bullet can be tied to its employer or project.")
    for rel in doc.part.rels.values():
        if rel.reltype.rsplit("/", 1)[-1] in {"header", "footer"} and rel.target_part.element.xpath(".//w:t | .//w:drawing | .//w:pict"):
            raise MaterialFormatError("Move résumé text from the Word header or footer into the document body.")
    if len(body.xpath(".//w:p")) != len(doc.paragraphs):
        raise MaterialFormatError("Some Word paragraphs have no readable position in the résumé body.")

    def contains_hidden_format(element):
        return any(node.get(qn("w:val"), "true").lower() not in {"0", "off", "false"}
                   for node in element.iter(qn("w:vanish"), qn("w:webHidden"), qn("w:specVanish")))

    if contains_hidden_format(body) or any(contains_hidden_format(node) for node in doc.styles.element.xpath("./w:docDefaults")):
        raise MaterialFormatError("Remove hidden Word text or formatting before preparing a résumé for review.")
    hidden_styles = {style.style_id for style in doc.styles if contains_hidden_format(style.element)}
    if hidden_styles:
        styles = {style.style_id: style for style in doc.styles}
        applied = {paragraph.style.style_id for paragraph in doc.paragraphs}
        applied.update(node.get(qn("w:val")) for node in body.xpath(".//w:rStyle"))
        applied.update(node.get(qn("w:styleId")) for node in doc.styles.element.xpath(
            "./w:style[@w:default='1' and (@w:type='character' or @w:type='paragraph')]"))
        visited = set()
        while applied:
            style_id = applied.pop()
            if style_id in hidden_styles:
                raise MaterialFormatError("Remove hidden Word styles before preparing a résumé for review.")
            style = styles.get(style_id)
            if style_id not in visited and style is not None and style.base_style is not None:
                applied.add(style.base_style.style_id)
            visited.add(style_id)

    labels = {name.casefold(): name for name in section_names}
    name = headline = ""
    contact = []
    sections = {}
    titles = {}
    blocks = None
    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        xml_text = "".join(node.text or "" for node in paragraph._p.xpath(".//w:t"))
        if "".join(xml_text.split()) != "".join(text.split()):
            raise MaterialFormatError("Some Word text could not be read in its source paragraph.")
        if not text:
            continue
        style = paragraph.style.name
        if paragraph.hyperlinks and (blocks is not None or style in {"Title", "Heading 1", "Heading 2", "Subtitle"}):
            raise MaterialFormatError("Use contact-row links or visible URL text in the résumé body.")
        # python-docx's default `add_heading()` emits Heading 1. Accept a
        # subsequent Heading 1 as a section heading once the single candidate
        # name is established, while Title remains the unambiguous name style.
        if style == "Heading 2" or (style == "Heading 1" and bool(name)):
            label = labels.get(_section_key(text))
            if not label or label in sections:
                raise MaterialFormatError(f"Map the section ‘{text}’ to a unique supported résumé section.")
            blocks = sections[label] = []
            titles[label] = text
        elif blocks is not None:
            blocks.append(_docx_row(paragraph, text))
        elif style in {"Heading 1", "Title"}:
            if name:
                raise MaterialFormatError("Identify exactly one candidate name with the Word Title style.")
            name = text
        elif style == "Subtitle" and not headline:
            headline = text
        else:
            parts = []
            for item in paragraph.iter_inner_content():
                value = _safe_html(item.text)
                if item._element.tag == qn("w:hyperlink"):
                    url = item.url
                    if urlsplit(url).scheme.lower() not in {"https", "http", "mailto", "tel"}:
                        raise MaterialFormatError("Replace the unsupported contact link with a visible URL.")
                    value = f'<a href="{_safe_html(url)}">{value}</a>'
                parts.append(value)
            contact.append("".join(parts))
    if not name or not any(sections.values()):
        raise MaterialFormatError("Identify the candidate with Title and résumé sections with Heading 2 in the DOCX.")
    for label in ("Experience", "Projects"):
        _classify_entry_rows(sections.get(label, []), strict=True)
    return {"name": name, "headline": headline, "contact": contact, "sections": sections,
            "titles": titles}


def _canonical_entry_text(text: str, date_style: str) -> str:
    """Localize only unambiguous ISO dates in a delimited detail field."""
    from datetime import date

    fields = _entry_fields(text)
    if len(fields) < 2:
        return text

    def replace_date(match):
        try:
            value = date.fromisoformat(match[0])
        except ValueError:
            return match[0]
        if date_style == "DD/MM/YYYY":
            return value.strftime("%d/%m/%Y")
        # Keep day-level source precision even when the preferred style is month/year.
        months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
        return f"{months[value.month - 1]} {value.day}, {value.year}"

    last = fields[-1]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:\s+(?:to|[-–—])\s+(?:\d{4}-\d{2}-\d{2}|Present))?", last, re.I):
        fields[-1] = re.sub(r"\d{4}-\d{2}-\d{2}", replace_date, last)
        return "\t".join(fields)
    return text


CANONICAL_TEMPLATE_SLOTS = frozenset({
    "NAME", "ROLE_TARGET", "CONTACT_LINE1", "CONTACT_LINE2", "LOCALE",
    "PAGE_SIZE", "MARGINS", "SUMMARY_TEXT", "SKILLS", "EDUCATION",
    "EXPERIENCE", "PROJECTS",
})
TEMPLATE_SECTION_SLOTS = (
    ("Summary", "SUMMARY_TEXT"), ("Education", "EDUCATION"),
    ("Experience", "EXPERIENCE"), ("Projects", "PROJECTS"), ("Skills", "SKILLS"),
)
SAMPLE_TEMPLATE_VALUES = {
    "NAME": "Sample Candidate", "ROLE_TARGET": "Sample Data Engineer",
    "CONTACT_LINE1": "sample@example.invalid | +1 555 0100",
    "CONTACT_LINE2": "https://example.invalid/sample", "LOCALE": "en-US",
    "PAGE_SIZE": "Letter", "MARGINS": "0.45in 0.6in",
    "SUMMARY_TEXT": "Synthetic sample summary used only for template preview.",
    "EDUCATION": '<div class="entry"><div class="entry-header"><span class="entry-title">Sample University</span></div></div>',
    "EXPERIENCE": '<div class="entry"><div class="entry-header"><span class="entry-title">Sample Employer</span></div><ul><li>Synthetic sample bullet.</li></ul></div>',
    "PROJECTS": '<div class="entry"><div class="entry-header"><span class="entry-title">Sample Project</span></div></div>',
    "SKILLS": '<tr><td class="skills-label">Sample:</td><td>synthetic skill</td></tr>',
}


def template_slots(shell: str) -> list[str]:
    return re.findall(r"\{\{([^{}]+)\}\}", shell or "")


_RESOURCE_TAGS = frozenset({
    "script", "iframe", "object", "embed", "link", "base", "form", "input",
    "button", "select", "textarea", "img", "a", "svg", "video", "audio",
    "source", "track", "picture", "canvas", "map", "area",
})
_RESOURCE_ATTRIBUTES = frozenset({
    "src", "srcset", "href", "poster", "background", "cite", "longdesc",
    "formaction", "action", "http-equiv", "data",
})
_RESOURCE_VALUE = re.compile(r"(?:[a-z][a-z0-9+.\-]*:)?//|url\s*\(|javascript\s*:|@import", re.I)


def validate_template_html(html: Any) -> str:
    """Validate an admin-authored layout shell without executing or fetching it.

    A shell is layout only: it may contain the canonical slot placeholders,
    the fixed section labels and CSS, but no authored prose and no reference
    that could cause a network request or load another resource.
    """
    from bs4 import BeautifulSoup, Comment, Doctype

    if not isinstance(html, str) or not html.strip():
        raise RenderSpecError("template content is required")
    if len(html.encode("utf-8")) > 64 * 1024 or "\x00" in html:
        raise RenderSpecError("template content is too large or contains invalid bytes")
    if sorted(template_slots(html)) != sorted(CANONICAL_TEMPLATE_SLOTS):
        raise RenderSpecError("template must define every supported content slot exactly once")
    document = BeautifulSoup(html, "html.parser")
    for tag in document.find_all(True):
        name = str(tag.name).casefold()
        if name in _RESOURCE_TAGS:
            raise RenderSpecError("the template may not contain resource-bearing or interactive tags")
        for attribute, value in tag.attrs.items():
            lowered_name = str(attribute).casefold()
            if lowered_name.startswith("on") or lowered_name in _RESOURCE_ATTRIBUTES or "href" in lowered_name:
                raise RenderSpecError("event handlers and external-resource attributes are not allowed")
            joined = " ".join(value) if isinstance(value, (list, tuple)) else str(value)
            if _RESOURCE_VALUE.search(joined):
                raise RenderSpecError("external or scripted resources are not allowed in a template")
    allowed_text = {f"{{{{{slot}}}}}" for slot in CANONICAL_TEMPLATE_SLOTS}
    allowed_text.update(label for label, _slot in TEMPLATE_SECTION_SLOTS)
    for node in document.find_all(string=True):
        if isinstance(node, (Comment, Doctype)):
            continue
        parent_name = str(getattr(node.parent, "name", "") or "").casefold()
        if parent_name in {"style", "script"}:
            continue
        text = str(node).strip()
        title_boilerplate = parent_name == "title" and text in {"Curriculum Vitae", "Resume", "Résumé"}
        if text and text not in allowed_text and not title_boilerplate:
            raise RenderSpecError("the template contains authored text outside the supported slots and labels")
    wrapper = document.select_one(".resume")
    if wrapper is None:
        raise RenderSpecError("template has no .resume wrapper")
    header = wrapper.select_one(":scope > .header")
    if header is None:
        raise RenderSpecError("template has no .resume > .header")
    for selector, slot in ((".name", "NAME"), (".title", "ROLE_TARGET"),
                           (".contact-row", "CONTACT_LINE1"), (".links-row", "CONTACT_LINE2")):
        nodes = header.select(selector)
        if len(nodes) != 1 or nodes[0].get_text(strip=True) != "{{" + slot + "}}":
            raise RenderSpecError("template header field is misplaced")
    sections = wrapper.select(":scope > .section")
    if len(sections) != len(TEMPLATE_SECTION_SLOTS):
        raise RenderSpecError("template has the wrong number of sections")
    for section, (label, slot) in zip(sections, TEMPLATE_SECTION_SLOTS):
        heading = section.select_one(".section-title")
        title = heading.get_text(strip=True) if heading else ""
        if title != label or template_slots(section.get_text()) != [slot]:
            raise RenderSpecError("template section labels or slots do not match the configuration")
    styles = " ".join(node.get_text() for node in document.select("style"))
    if _RESOURCE_VALUE.search(styles):
        raise RenderSpecError("external or scripted resources are not allowed in a template")
    if "{{PAGE_SIZE}}" not in styles or "{{MARGINS}}" not in styles or "@page" not in styles:
        raise RenderSpecError("template must use the configured @page size and margins")
    return html.strip() + "\n"


def render_template_sample(shell: str, *, region: str = "US") -> str:
    """Fill a validated shell with synthetic-only sample material."""
    from bs4 import BeautifulSoup

    values = dict(SAMPLE_TEMPLATE_VALUES)
    values["LOCALE"] = "en-GB" if region == "EU" else "en-US"
    values["PAGE_SIZE"] = "A4" if region == "EU" else "Letter"
    values["MARGINS"] = "0.5in 0.6in" if region == "EU" else "0.45in 0.6in"
    slots = template_slots(shell)
    if sorted(slots) != sorted(CANONICAL_TEMPLATE_SLOTS):
        raise RenderSpecError("the template is not a validated canonical shell")
    document = BeautifulSoup(
        re.sub(r"\{\{([^{}]+)\}\}", lambda match: values[match.group(1)], shell),
        "html.parser",
    )
    if document.select_one(".resume") is None:
        raise RenderSpecError("the rendered sample lost its document wrapper")
    return str(document)


def _canonical_resume_html(base_path: Path, draft: dict[str, Any], template) -> str:
    from bs4 import BeautifulSoup
    from src.ingestion.country_templates import MissingCountryTemplateError

    try:
        shell = template.require_template_file().read_text(encoding="utf-8")
    except (MissingCountryTemplateError, OSError) as exc:
        raise MaterialFormatError("The selected résumé template file is unavailable.") from exc
    try:
        shell = validate_template_html(shell)
    except RenderSpecError as exc:
        raise MaterialFormatError(f"The selected résumé template is invalid: {exc}") from exc
    spec = render_spec_from_draft(draft)
    if "</head>" not in shell:
        raise MaterialFormatError("The résumé template has no document head for typography.")
    shell = shell.replace(
        "</head>", f"<style>{render_spec_css(spec['fonts'])}{_resume_css(None)}</style></head>", 1,
    )
    content = _canonical_content(base_path, template.allowed_sections)
    sections = content["sections"]
    for label in ("Education", "Experience", "Projects"):
        for row in sections.get(label, []):
            if label == "Education" or row["style"] in {"Heading 3", "Normal"}:
                row["text"] = _canonical_entry_text(row["text"], template.layout["date_style"])
    summary_rows = [block["text"] for block in sections.get("Summary", [])]
    summary = _draft_summary(draft)
    if len(summary_rows) > 1 and summary and " ".join(summary.split()) != " ".join(" ".join(summary_rows).split()):
        raise MaterialFormatError("Consolidate the source Summary before replacing its multiple paragraphs.")
    skills_rows = [{**row, "text": line.strip()} for row in sections.get("Skills", [])
                   for line in row["text"].splitlines() if line.strip()]
    skills = _render_skills_lines(skills_rows)
    values = {
        "NAME": _safe_html(content["name"]), "ROLE_TARGET": _safe_html(content["headline"]),
        "CONTACT_LINE1": next(iter(content["contact"]), ""), "CONTACT_LINE2": "<br>".join(content["contact"][1:]),
        "LOCALE": _safe_html(template.locale), "PAGE_SIZE": template.page_size, "MARGINS": template.margins,
        "SUMMARY_TEXT": _safe_html(summary) if summary else "<br>".join(map(_safe_html, summary_rows)),
        "SKILLS": skills.removeprefix('<table class="skills-grid">').removesuffix("</table>"),
        "EDUCATION": "".join(_right_aligned_row(row["text"], strong=True) for row in sections.get("Education", [])),
    }
    for label, fragment in (("Experience", "experience"), ("Projects", "project")):
        rows = sections.get(label, [])
        replacements = _draft_section_placements(draft, fragment)
        values[label.upper()] = "".join(_render_experience_blocks(rows, replacements, require_owner=True))

    slots = re.findall(r"\{\{([^{}]+)\}\}", shell)
    if sorted(slots) != sorted(values):
        raise MaterialFormatError("The résumé template is missing, repeating or using an unknown content slot.")
    skeleton = BeautifulSoup(shell, "html.parser")
    expected_slots = {".name": "NAME", ".title": "ROLE_TARGET", ".contact-row": "CONTACT_LINE1",
                      ".links-row": "CONTACT_LINE2"}
    for selector, slot in expected_slots.items():
        nodes = skeleton.select(".resume > .header " + selector)
        if len(nodes) != 1 or nodes[0].get_text(strip=True) != "{{" + slot + "}}":
            raise MaterialFormatError("The résumé template has a misplaced header field.")
    section_slots = {"Summary": "SUMMARY_TEXT", "Education": "EDUCATION", "Experience": "EXPERIENCE",
                     "Projects": "PROJECTS", "Skills": "SKILLS"}
    for section in skeleton.select(".resume > .section"):
        heading = section.select_one(".section-title")
        label = heading.get_text(strip=True) if heading else ""
        if label not in section_slots or re.findall(r"\{\{([^{}]+)\}\}", section.get_text()) != [section_slots[label]]:
            raise MaterialFormatError("The résumé template has a misplaced section field.")
    document = BeautifulSoup(re.sub(r"\{\{([^{}]+)\}\}", lambda match: values[match[1]], shell), "html.parser")
    wrappers = document.select(".resume > .section")
    titles = [section.select_one(".section-title") for section in wrappers]
    if [node.get_text(strip=True) if node else None for node in titles] != list(template.allowed_sections):
        raise MaterialFormatError("The résumé template has a different section order from its configuration.")
    active = dict(zip(template.allowed_sections, wrappers))
    for label, wrapper in tuple(active.items()):
        if label not in sections:
            wrapper.decompose()
            del active[label]
    order = list(sections)
    container = document.select_one(".resume")
    for label in order:
        wrapper = active[label]
        wrapper.select_one(".section-title").string = content["titles"].get(label, label)
        container.append(wrapper.extract())
    _verify_canonical_rows(document, sections, content["titles"], order, skills_rows)
    return str(document)


def _verify_canonical_rows(document, sections, titles, order, skills_rows) -> None:
    """Check fixed values, entry boundaries, and slot counts in the final DOM."""
    wrappers = document.select(".resume > .section")
    headings = [wrapper.select_one(".section-title") for wrapper in wrappers]
    if [heading.get_text() if heading else "" for heading in headings] != [titles.get(label, label) for label in order]:
        raise MaterialFormatError("The tailored résumé changed the original section headings or order.")

    def fields(value):
        return " ".join(value.split())

    for label, wrapper in zip(order, wrappers):
        if label == "Summary":
            continue
        if label == "Skills":
            expected = [fields(row["text"]) for row in skills_rows]
            actual = [fields(row.get_text()) for row in wrapper.select(".skills-grid tr")]
            expected = [re.sub(r"\s*:\s*", ":", value, count=1) for value in expected]
            actual = [re.sub(r"\s*:\s*", ":", value, count=1) for value in actual]
        else:
            expected = []
            owner_index = 0
            for row in sections[label]:
                if label != "Education" and row["style"] == "Heading 3":
                    owner_index += 1
                bullet = label != "Education" and row["style"] == "List Bullet"
                expected.append((owner_index, "bullet" if bullet else fields(" ".join(_entry_fields(row["text"])))))
            entries = {id(entry): index for index, entry in enumerate(wrapper.select(".entry"), start=1)}
            actual = [(entries.get(id(row.find_parent(class_="entry")), 0),
                       "bullet" if row.name == "li" else fields(row.get_text(" ")))
                      for row in wrapper.select(".entry-header, .entry-subtitle, li")]
        if actual != expected:
            raise MaterialFormatError(f"The tailored résumé changed fixed fields or bullet placement in {label}.")


def _build_template_resume_html(base_path: Path, draft: dict[str, Any], geometry: dict[str, Any] | None = None) -> str:
    template = _canonical_template(draft)
    if template is not None:
        return _canonical_resume_html(base_path, draft, template)
    layout = _parse_docx_resume_layout(base_path)
    if geometry is None:
        geometry = _tracked_layout(base_path)
    geometry = _resume_template_geometry(geometry, draft)
    sections_html = "\n".join(_render_section(section, draft) for section in layout["sections"])
    header_lines = []
    for line in layout["header"]:
        fragments = line["text"].split("\t")
        if line["is_name"]:
            header_lines.append(f'<div class="name"{_block_attrs(line)}>{_safe_html(line["text"])}</div>')
        elif len(fragments) > 1:
            contents = "".join(f'<span>{_html_contact(fragment, layout["links"])}</span>' for fragment in fragments)
            header_lines.append(f'<div class="contact split"{_block_attrs(line)}>{contents}</div>')
        else:
            header_lines.append(f'<div class="contact"{_block_attrs(line)}>{_html_contact(line["text"], layout["links"])}</div>')
    html = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<style>{_resume_css(geometry)}</style></head><body>"
        '<div class="resume"><div class="header">'
        f'{"".join(header_lines)}</div>'
        f"{sections_html}</div></body></html>"
    )
    _verify_resume_format(layout, html)
    return html


def _verify_resume_format(layout: dict[str, Any], html: str) -> None:
    from bs4 import BeautifulSoup

    document = BeautifulSoup(html, "html.parser")
    wrapper = document.select_one(".resume")
    if wrapper is None:
        raise MaterialFormatError("The tailored résumé lost its document wrapper.")

    def normalized(value):
        return " ".join(value.split())

    def verify_rows(actual, expected, location, *, text_separator=""):
        if len(actual) != len(expected):
            raise MaterialFormatError(f"The tailored résumé changed the number of {location}.")
        for node, (block, fixed_text) in zip(actual, expected):
            if fixed_text is not None and normalized(node.get_text(text_separator)) != normalized(fixed_text):
                raise MaterialFormatError(f"The tailored résumé changed an original {location} value.")
            if bool(node.get("data-resume-page-break")) != bool(block.get("page_break")):
                raise MaterialFormatError(f"The tailored résumé lost a page break in {location}.")
            if (node.get("style") or "") != (block.get("css") or ""):
                raise MaterialFormatError(f"The tailored résumé changed the original spacing in {location}.")

    expected_header = [(block, block["text"] if block["is_name"] else block["text"].replace("\t", ""))
                       for block in layout["header"]]
    rendered_header = wrapper.select(".header > .name, .header > .contact")
    verify_rows(rendered_header, expected_header, "header rows")
    if [("name" in row.get("class", [])) for row in rendered_header] != [row["is_name"] for row in layout["header"]]:
        raise MaterialFormatError("The tailored résumé changed the position of the name in the header.")
    sections = wrapper.select(":scope > .section")
    if len(sections) != len(layout["sections"]):
        raise MaterialFormatError("The tailored résumé changed the number of original sections.")
    for rendered, section in zip(sections, layout["sections"]):
        verify_rows(rendered.select(":scope > .section-title"), [(section["heading"], section["title"])], "section headings")
        key = _section_key(section["title"])
        blocks = section["blocks"]
        if key in {"experience", "projects", "education"}:
            rows = []
            for block in blocks:
                if key == "education" or block["style"] in {"Heading 3", "Normal"}:
                    rows.append((block, block["text"]))
                else:
                    rows.append((block, None))
            actual = rendered.select(".entry-header, .entry-subtitle, li")
            verify_rows(actual, rows, "entry and bullet rows", text_separator=" ")
            for node, (block, fixed) in zip(actual, rows):
                if fixed is None:
                    if node.name != "li":
                        raise MaterialFormatError("The tailored résumé changed a bullet slot.")
                else:
                    css_class = "entry-subtitle" if block["style"] == "Normal" and key != "education" else "entry-header"
                    if css_class not in node.get("class", []):
                        raise MaterialFormatError("The tailored résumé changed an entry heading.")
        elif key == "skills":
            rows = [(block, re.sub(r"\s*:\s*", ":", block["text"], count=1)) for block in _skills_row_formats(blocks)]
            verify_rows(rendered.select("tr"), rows, "skills rows")
        elif key == "summary":
            verify_rows(rendered.select(".summary"), [(block, None) for block in blocks], "summary paragraphs")
        else:
            verify_rows(rendered.select(":scope > p"), [(block, block["text"]) for block in blocks], "section paragraphs")



def render_pdf(html: str, output_pdf: Path, *, timeout: float = 120.0) -> dict[str, Any]:
    """Render ``html`` to ``output_pdf`` using the existing Node Playwright script.

    Chromium writes to a temporary file first; the result is then moved into
    place. This keeps rendering working when the previous artifact is momentarily
    locked (an open preview or a cloud-sync agent), and never leaves a partial
    PDF at the final path.
    """
    if not RENDER_SCRIPT.exists():
        raise RuntimeError(f"render script not found: {RENDER_SCRIPT}")
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    node_bin = os.environ.get("GCE_NODE_BIN", "node")
    with tempfile.TemporaryDirectory(dir=output_pdf.parent) as tmp:
        html_path = Path(tmp) / "resume.html"
        html_path.write_text(html, encoding="utf-8")
        staged_pdf = Path(tmp) / "resume.pdf"
        proc = subprocess.run(
            [node_bin, str(RENDER_SCRIPT), str(html_path), str(staged_pdf), "--qa"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            cwd=str(RENDER_SCRIPT.parent),
        )
        if proc.returncode != 0 or not staged_pdf.exists():
            detail = (proc.stderr or proc.stdout or "render failed").strip().replace("\n", " ")[:500]
            raise RuntimeError(detail or "render failed")
        report = next(
            (line.removeprefix("MATERIAL_QA ") for line in proc.stdout.splitlines() if line.startswith("MATERIAL_QA ")),
            "",
        )
        if not report:
            raise RuntimeError("Material renderer did not return its QA report")
        qa = json.loads(report)
        if (
            not isinstance(qa, dict) or qa.get("schema") != 1 or qa.get("text_match") is not True
            or qa.get("width_checked") is not True or type(qa.get("pages")) is not int or qa["pages"] < 1
        ):
            raise RuntimeError("Material renderer returned an invalid QA report")
        # Chromium embeds creation/modification dates and an ID in the PDF.
        # Normalize them to fixed equal-length bytes after QA, before publication
        # and digesting, so repeated renders of the same inputs are byte-identical.
        staged_pdf.write_bytes(normalize_pdf_metadata(staged_pdf.read_bytes()))
        _replace_with_retry(staged_pdf, output_pdf)
        return qa


def _replace_with_retry(source: Path, destination: Path, *, attempts: int = 5) -> None:
    """Move ``source`` onto ``destination``, retrying brief file locks."""
    import time as _time

    for attempt in range(1, attempts + 1):
        try:
            os.replace(source, destination)
            return
        except OSError:
            if attempt >= attempts:
                raise
            _time.sleep(0.5 * attempt)


def _publish_immutable(source: Path, destination: Path, expected_digest: str) -> None:
    """Publish a complete staged file without replacing an existing artifact."""
    from src.workflow.approval_readiness import file_digest

    try:
        os.link(source, destination)
    except FileExistsError:
        if file_digest(destination) != expected_digest:
            raise RuntimeError("content-addressed resume artifact collision")


def generate_resume_pdf(store: Any, workflow_id: str, *, review_only: bool = False, workflow_override: Any = None, review_identity: dict[str, Any] | None = None) -> dict[str, Any]:
    """Generate and record the resume PDF for a workflow.

    Returns ``{"ok": bool, ...}``. On success the payload carries ``pdf_path``,
    ``pdf_url``, ``original_bullets`` and ``tailored_bullets``. The caller decides
    how to reflect the outcome in the workflow status.
    """
    state = store.load_graph_state(workflow_id) or {}
    workflow = workflow_override or state.get("workflow")
    if workflow is None:
        return {"ok": False, "error": f"no workflow state for {workflow_id}"}
    if getattr(state.get("claim_report"), "blocks_approval", False):
        return {"ok": False, "error": "Fabricated-content safety blocks must be resolved before material publication."}

    draft = store.latest_resume_draft(workflow_id) or {}
    if not _draft_bullets(draft):
        return {"ok": False, "error": "Tailored resume draft was not generated"}
    if not review_only:
        from src.workflow.approval_readiness import (MATERIAL_AUTHORITY_CHANGED, MATERIAL_REVIEW_REQUIRED, context,
                                                     material_review_artifact, readiness)
        from src.workflow.resume_provenance import (CHANGED_PACKAGE_BYTES, approved_approval_row,
                                                   resume_binding, retire_changed_material)

        binding = resume_binding(store, workflow, draft)
        if binding.get("status") != "bound":
            reason = str(binding.get("reason") or "")
            error = reason if reason in {MATERIAL_REVIEW_REQUIRED, MATERIAL_AUTHORITY_CHANGED} else MATERIAL_REVIEW_REQUIRED
            return {"ok": False, "error": error}
        # The actuation boundary re-verifies the exact approval that was bound.
        # A row superseded between the binding read and this read is no longer
        # APPROVED and must not promote bytes.
        row = approved_approval_row(store, workflow_id, binding["tailored_digest"],
                                    approval_id=binding["approval_id"])
        if row is None:
            return {"ok": False, "error": MATERIAL_AUTHORITY_CHANGED}
        if int(row.get("request_revision") or 1) != int(binding.get("approval_revision") or 1):
            return {"ok": False, "error": MATERIAL_AUTHORITY_CHANGED}
        check = readiness(store, row)
        if not check["ready"]:
            if CHANGED_PACKAGE_BYTES.intersection(check["blockers"]):
                retire_changed_material(store, workflow_id, binding)
            return {"ok": False, "error": "; ".join(check["blockers"])}
        package = context(row)["extra"]["package"]
        source = material_review_artifact(store, workflow_id, package)
        if source is None:
            return {"ok": False, "error": MATERIAL_REVIEW_REQUIRED}
        metadata = json.loads(source["metadata_json"])
        metadata.update(resume_binding=binding, review_only=False, package_approval_id=row["approval_id"])
        store.record_artifact(workflow_id, "resume_pdf", digest=package["pdf_digest"], ref=package["ref"], metadata=metadata)
        return {"ok": True, "pdf_path": package["ref"], "pdf_url": "/api/artifacts/" + Path(package["ref"]).name,
                "digest": package["pdf_digest"], "review_only": False, "reused_approved_bytes": True}

    from src.workflow.domain import resume_country_code

    country = resume_country_code(workflow)
    domain = _selected_domain(workflow)

    base_path = __import__("src.workflow.intake_profiles",fromlist=["workflow_base"]).workflow_base(workflow,country,domain) if getattr(workflow,"intake_profile_binding",{}) else resolve_base_resume(country, domain)
    if base_path is None:
        return {"ok": False, "error": f"No base resume found for {country}_{domain}", "country": country, "domain": domain}

    source_digest_before="sha256:"+hashlib.sha256(base_path.read_bytes()).hexdigest()
    text = _base_text(base_path)
    original_bullets = _original_bullets(base_path, text)
    tailored_bullets = _draft_bullets(draft)
    # A draft identical to the base resume is an honest outcome: the model found
    # no supported JD-aligned rewrite. We still render a PDF from the base layout
    # so the operator has a deliverable, and record the zero-change flag instead
    # of failing the workflow.
    no_meaningful_changes = _normalized_bullets(tailored_bullets) == _normalized_bullets(original_bullets)
    claim_sources = [
        {"section": section.get("name", ""), "employer_or_project": bullet.get("group", ""),
         "text": bullet["text"], "evidence_ids": bullet.get("evidence_ids", []),
         "requirement_ids": bullet.get("requirement_ids", [])}
        for section in draft.get("sections") or [] if isinstance(section, dict)
        for bullet in section.get("bullets") or [] if isinstance(bullet, dict) and bullet.get("text")
    ]

    from src.workflow.material_fact_scope import check_material_facts
    output_pdf = ARTIFACT_ROOT / f"{workflow_id}.review.pdf"
    try:
        fact_scope_digest = check_material_facts(store, draft)
        template = _canonical_template(draft)
        if template is not None:
            from src.workflow.domain import workflow_region

            if template.region != workflow_region(workflow):
                raise MaterialFormatError("The workflow region differs from the résumé draft. Request a fresh review.")
            geometry = {"template_version": template.template_version, "region": template.region,
                        "page_size": template.page_size, "margins": template.margins,
                        "fonts": dict(draft.get("fonts") or {})}
        else:
            geometry = _tracked_layout(base_path)
        html = _build_template_resume_html(base_path, draft, geometry)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    from src.workflow.approval_readiness import file_digest, package_identity

    # A sibling keeps staging on the publication volume and outside the
    # directory served by the artifact route.
    with tempfile.TemporaryDirectory(dir=output_pdf.parent.parent, prefix=".resume-render-") as staging:
        staged_pdf = Path(staging) / "resume.pdf"
        staged_html = Path(staging) / "resume.html"
        staged_html.write_text(html, encoding="utf-8")
        try:
            qa = render_pdf(html, staged_pdf)
            authored_breaks = html.count(' data-resume-page-break="true"')
            if authored_breaks and qa["pages"] <= authored_breaks:
                raise MaterialFormatError("The PDF did not preserve the authored Word page breaks.")
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            return {"ok": False, "error": f"Material PDF QA did not pass: {exc}"}
        digest = file_digest(staged_pdf)
        html_digest = file_digest(staged_html)
        try:
            base_digest = file_digest(base_path)
        except OSError:
            base_digest = ""
        if base_digest != source_digest_before:
            return {"ok": False, "error": "Base source changed while rendering; request a fresh package review"}
        try:
            if check_material_facts(store, draft) != fact_scope_digest:
                return {"ok": False, "error": "Material fact evidence changed while rendering. Request a fresh review."}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        spec = render_spec_from_draft(draft)
        render_identity = {
            "package": package_identity(workflow, draft),
            "render_spec": spec,
            "render_spec_digest": render_spec_digest(spec),
            "base_ref": str(base_path),
            "base_digest": base_digest,
            "html_digest": html_digest,
            "fact_scope_digest": fact_scope_digest,
            "review_request": review_identity or {},
        }
        binding_key = hashlib.sha256(json.dumps(render_identity, sort_keys=True).encode("utf-8")).hexdigest()[:12]
        output_pdf = output_pdf.parent / f"{workflow_id}.{binding_key}.{digest[7:23]}.review.pdf"
        output_html = output_pdf.with_suffix(".html")
        _publish_immutable(staged_html, output_html, html_digest)
        _publish_immutable(staged_pdf, output_pdf, digest)
    store.record_artifact(
        workflow_id,
        "resume_review_pdf" if review_only else "resume_pdf",
        digest=digest,
        ref=str(output_pdf),
        metadata={
            "original_bullets": original_bullets,
            "tailored_bullets": tailored_bullets,
            "country": country,
            "domain": domain,
            "base_resume": str(base_path),
            "base_resume_digest": base_digest,
            "html_artifact": str(output_html),
            "html_digest": html_digest,
            "material_qa": {**qa, "pdf_digest": digest, "html_digest": html_digest,
                            "fact_scope_digest": fact_scope_digest} if isinstance(qa, dict) else {},
            "claim_sources": claim_sources,
            "layout": geometry,
            "render_spec": spec,
            "render_spec_digest": render_spec_digest(spec),
            "retained_original": bool(draft.get("retained_original")),
            "no_meaningful_changes": no_meaningful_changes,
            "review_only": review_only,
            "review_request": review_identity or {},
        },
    )
    return {
        "ok": True,
        "pdf_path": str(output_pdf),
        "pdf_url": f"/api/artifacts/{output_pdf.name}",
        "review_only": review_only,
        "original_bullets": original_bullets,
        "tailored_bullets": tailored_bullets,
        "digest": digest,
        "no_meaningful_changes": no_meaningful_changes,
    }


__all__ = [
    "ARTIFACT_ROOT",
    "RENDER_SCRIPT",
    "artifact_pdf_path",
    "resolve_base_resume",
    "render_pdf",
    "generate_resume_pdf",
    "RenderSpecError",
    "normalize_fonts",
    "render_spec_from_draft",
    "render_spec_digest",
    "render_spec_css",
    "normalize_pdf_metadata",
    "validate_template_html",
    "render_template_sample",
]
