"""Application-review projections for the side pane (Resume Diff, Alignment,
Agent Audit Trail).

Everything here is derived from the **parsed base resume** and the persisted
tailored draft, never from a hardcoded section list:

- :func:`build_resume_diff` walks the base resume's own sections/entities/bullets
  and pairs each original item with its tailored counterpart.
- :func:`build_alignment_breakdown` exposes the exact math from the explainable
  alignment report (matched counts + missing required skills).
- :func:`semantic_audit_entries` turns the workflow artifacts into human-readable
  agent summaries (stored durably as workflow events by the worker).

These functions are read-only and safe to call from the UI projection layer.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any


def _selected_domain(workflow: Any) -> str:
    from src.workflow.artifacts import _selected_domain as _impl

    return _impl(workflow)

# Structural section kinds. These are inferred from the *shape* of the parsed
# base-resume section, not from a fixed list of section names.
_KIND_ENTITIES = "entities"
_KIND_TERMS = "terms"
_KIND_BULLETS = "bullets"
_KIND_TEXT = "text"

_TERM_LINE_RE = re.compile(r"^[^:]{2,48}:\s*\S")


def _split_two(text: str) -> tuple[str, str]:
    from src.workflow.artifacts import _split_header

    return _split_header(text)


def _safe(text: Any) -> str:
    return str(text or "").strip()


def _entities_from_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group an experience-like section into entities (company + role + bullets)."""
    entities: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for block in blocks:
        style = str(block.get("style") or "")
        text = _safe(block.get("text"))
        if not text:
            continue
        if style == "Heading 3":
            name, location = _split_two(text)
            current = {
                "entity_name": name or text,
                "entity_location": location,
                "entity_title": "",
                "entity_dates": "",
                "bullets": [],
            }
            entities.append(current)
        elif current is not None:
            # The first Normal/paragraph line after the company header is the
            # role/dates row; every following paragraph is a bullet. This also
            # tolerates DOCX exports where bullets carry the Normal style.
            has_header = bool(current["entity_title"] or current["entity_dates"])
            if not has_header and style in {"Normal", "Body Text"}:
                title, dates = _split_two(text)
                current["entity_title"] = title
                current["entity_dates"] = dates
            else:
                current["bullets"].append(text)
    return entities


def _looks_like_terms(blocks: list[dict[str, Any]]) -> bool:
    lines = [_safe(b.get("text")) for b in blocks if _safe(b.get("text"))]
    if not lines:
        return False
    matched = sum(1 for line in lines if _TERM_LINE_RE.match(line))
    return matched >= max(1, len(lines) - 1)


def _flatten_terms(lines: list[str]) -> list[str]:
    terms: list[str] = []
    for line in lines:
        value = line.split(":", 1)[1] if ":" in line else line
        for term in value.split(","):
            cleaned = term.strip()
            if cleaned:
                terms.append(cleaned)
    return terms


def _draft_index(draft: dict[str, Any] | None) -> dict[str, Any]:
    """Index the persisted draft by structural kind (summary/skills/others)."""
    index: dict[str, Any] = {
        "summary": "",
        "skills_terms": [],
        "experience": [],  # [{"text","group"}]
        "by_key": {},  # key -> [text]
    }
    for section in (draft or {}).get("sections") or []:
        if not isinstance(section, dict):
            continue
        name = str(section.get("name") or "").strip().lower()
        bullets = [b for b in (section.get("bullets") or []) if isinstance(b, dict)]
        texts = [_safe(b.get("text")) for b in bullets if _safe(b.get("text"))]
        if "summary" in name or "profile" in name:
            index["summary"] = _safe(section.get("text"))
        elif "skill" in name:
            index["skills_terms"] = _flatten_terms(texts)
        elif "experience" in name or "employment" in name:
            index["experience"] = [
                {"text": _safe(b.get("text")), "group": _safe(b.get("group"))}
                for b in bullets
                if _safe(b.get("text"))
            ]
        index["by_key"].setdefault(name, []).extend(texts)
    return index


def _section_kind(title: str, blocks: list[dict[str, Any]]) -> str:
    if any(str(b.get("style") or "") == "Heading 3" for b in blocks):
        return _KIND_ENTITIES
    if _looks_like_terms(blocks):
        return _KIND_TERMS
    body_count = sum(1 for b in blocks if _body_bullet(b))
    # A single paragraph (summary) reads as text; multiple body rows (education
    # or a bullet list) read as bullet rows.
    if body_count >= 2:
        return _KIND_BULLETS
    return _KIND_TEXT


def _body_bullet(block: dict[str, Any]) -> bool:
    style = str(block.get("style") or "")
    return style not in {"Heading 2", "Heading 3", "Normal"} and bool(_safe(block.get("text")))


def _pair(entity_bullets: list[str], tailored: list[str]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for index in range(max(len(entity_bullets), len(tailored))):
        rows.append(
            {
                "original": entity_bullets[index] if index < len(entity_bullets) else "",
                "tailored": tailored[index] if index < len(tailored) else "",
            }
        )
    return rows


def _canonical_resume_diff(base_path: Path, draft: dict[str, Any], template: Any) -> list[dict[str, Any]]:
    from src.workflow.artifacts import (
        _canonical_content, _draft_section_placements, _draft_summary, _entry_fields,
        _experience_entries, _owned_assignments,
    )

    content = _canonical_content(base_path, template.allowed_sections)
    result = []
    for label, blocks in content["sections"].items():
        section = {"section_name": content["titles"][label], "canonical_kind": label.lower()}
        lines = [block["text"] for block in blocks]
        if label in {"Experience", "Projects"}:
            entries = _experience_entries(blocks)
            fragment = "experience" if label == "Experience" else "project"
            assignments = _owned_assignments(blocks, entries, _draft_section_placements(draft, fragment))
            entities = []
            for entry in entries:
                start = entry["position"]
                slots = entry["slots"]
                role_fields = []
                if start is not None and slots:
                    role = next((row["text"] for row in blocks[start + 1:slots[0]] if row["style"] == "Normal"), "")
                    role_fields = _entry_fields(role)
                entities.append({
                    "entity_name": entry["header"] or label,
                    "entity_title": role_fields[0] if role_fields else "",
                    "entity_dates": role_fields[-1] if len(role_fields) > 1 else "",
                    "bullets": [{"original": lines[slot], "tailored": assignments.get(slot, lines[slot])} for slot in slots],
                })
            section["entities"] = entities
        elif label == "Skills":
            terms = _flatten_terms(lines)
            section.update(original=terms, tailored=terms)
        else:
            original = "\n".join(lines)
            tailored = _draft_summary(draft) if label == "Summary" else ""
            section.update(original=original, tailored=tailored or original)
        result.append(section)
    return result


def build_resume_diff(base_path: str | Path | None, draft: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Build the nested resume diff from the parsed base resume + tailored draft.

    Section names come from the base resume itself. Never hardcodes "Skills" or
    "Professional Experience".
    """
    if not base_path:
        return []
    try:
        from src.workflow.artifacts import _canonical_template, _parse_docx_resume_layout

        template = _canonical_template(draft or {})
        if template is not None:
            return _canonical_resume_diff(Path(base_path), draft or {}, template)
        layout = _parse_docx_resume_layout(Path(base_path))
    except Exception:  # noqa: BLE001 - a broken base resume must not break the UI
        return []

    from src.workflow.artifacts import _section_key

    index = _draft_index(draft)
    # Historical drafts lack source slots and retain their legacy projection.
    sections_out: list[dict[str, Any]] = []

    for section in layout.get("sections") or []:
        title = _safe(section.get("title"))
        if not title or title.upper() == "HEADER":
            continue
        blocks = list(section.get("blocks") or [])
        kind = _section_kind(title, blocks)
        key = _section_key(title)

        if kind == _KIND_ENTITIES:
            if key == "experience":
                tailored_seq = [item["text"] for item in index["experience"]]
            else:
                tailored_seq = list(index["by_key"].get(key, [])) or list(
                    index["by_key"].get(title.lower(), [])
                )
            cursor = 0
            entity_outputs: list[dict[str, Any]] = []
            for entity in _entities_from_blocks(blocks):
                count = len(entity["bullets"])
                chunk = tailored_seq[cursor : cursor + count]
                cursor += count
                entity_out = {
                    "entity_name": entity["entity_name"],
                    "entity_title": entity["entity_title"],
                    "entity_dates": entity["entity_dates"],
                    "bullets": _pair(entity["bullets"], chunk),
                }
                if entity.get("entity_location"):
                    entity_out["entity_location"] = entity["entity_location"]
                entity_outputs.append(entity_out)
            sections_out.append({"section_name": title, "entities": entity_outputs})

        elif kind == _KIND_TERMS:
            original = _flatten_terms([_safe(b.get("text")) for b in blocks])
            sections_out.append({"section_name": title, "original": original, "tailored": list(index["skills_terms"])})

        elif kind == _KIND_BULLETS:
            original = [_safe(b.get("text")) for b in blocks if _body_bullet(b)]
            tailored = list(index["by_key"].get(key, [])) or list(index["by_key"].get(title.lower(), []))
            sections_out.append(
                {"section_name": title, "original": original, "tailored": tailored, "bullets": _pair(original, tailored)}
            )

        else:
            original = "\n".join(_safe(b.get("text")) for b in blocks if _safe(b.get("text")))
            tailored = index["summary"] if key == "summary" else ""
            sections_out.append({"section_name": title, "original": original, "tailored": tailored})

    return sections_out


def build_jd_snapshot(analysis: Any) -> dict[str, Any] | None:
    """Return the persisted technical JD snapshot from the analyzed JD.

    Derived from the workflow's stored ``jd_analysis`` (persisted in the durable
    state), so it stays available even if the original JD URL expires or changes.
    Contains only hard technical skills and technical responsibilities.
    """
    if analysis is None:
        return None
    try:
        from src.agents.jd_analysis import is_soft_skill
    except Exception:  # noqa: BLE001
        def is_soft_skill(_value: str) -> bool:  # type: ignore[no-redef]
            return False

    def add_unique(target: list[str], term: Any) -> None:
        cleaned = _safe(term)
        if cleaned and not is_soft_skill(cleaned) and cleaned.lower() not in {s.lower() for s in target}:
            target.append(cleaned)

    required_skills: list[str] = []
    preferred_skills: list[str] = []
    for req in list(getattr(analysis, "requirements", []) or []):
        kind = str(getattr(getattr(req, "kind", None), "value", getattr(req, "kind", "")) or "").upper()
        target = preferred_skills if kind == "PREFERRED" else required_skills
        for term in [*list(getattr(req, "skills", []) or []), *list(getattr(req, "tools", []) or [])]:
            add_unique(target, term)

    skills: list[str] = []
    for term in [*required_skills, *preferred_skills, *list(getattr(analysis, "skills", []) or []), *list(getattr(analysis, "tools", []) or [])]:
        add_unique(skills, term)

    responsibilities: list[str] = []
    for item in list(getattr(analysis, "responsibilities", []) or []):
        cleaned = _safe(item)
        if cleaned and not is_soft_skill(cleaned) and cleaned not in responsibilities:
            responsibilities.append(cleaned)

    return {
        "required_skills": required_skills,
        "preferred_skills": preferred_skills,
        "responsibilities": responsibilities,
        "technical_skills": skills,
        "technical_responsibilities": responsibilities,
    }


def build_alignment_breakdown(report: Any, analysis: Any) -> dict[str, Any] | None:
    """Expose the alignment report's exact math for the UI."""
    if report is None:
        return None

    try:
        from src.agents.jd_analysis import is_soft_skill
    except Exception:  # noqa: BLE001
        def is_soft_skill(_value: str) -> bool:  # type: ignore[no-redef]
            return False

    def _component(name: str) -> Any:
        for component in getattr(report, "components", []) or []:
            if getattr(component, "name", "") == name:
                return component
        return None

    def _matched(name: str) -> str:
        component = _component(name)
        if component is None or not getattr(component, "applicable", False):
            return "N/A"
        numerator = int(round(float(getattr(component, "numerator", 0.0))))
        denominator = int(round(float(getattr(component, "denominator", 0.0))))
        return f"{numerator}/{denominator}"

    aggregate = getattr(report, "aggregate_score", None)
    # ``aggregate_score`` is already on a 0-100 scale (see resume_alignment._aggregate).
    overall = int(round(float(aggregate))) if aggregate is not None else None

    requirement_labels: dict[str, str] = {}
    for requirement in getattr(analysis, "requirements", []) or []:
        req_id = str(getattr(requirement, "requirement_id", ""))
        terms = [
            *[str(t) for t in (getattr(requirement, "skills", []) or [])],
            *[str(t) for t in (getattr(requirement, "tools", []) or [])],
        ]
        label = ", ".join(term for term in terms if term) or _safe(getattr(requirement, "text", ""))
        requirement_labels[req_id] = label or req_id

    missing = []
    for req_id in getattr(report, "critical_missing_requirements", []) or []:
        label = requirement_labels.get(str(req_id), str(req_id))
        # Technical-only: skip soft-skill/boilerplate labels.
        if is_soft_skill(label):
            continue
        if label not in missing:
            missing.append(label)

    responsibility = _component("responsibility_alignment")
    resp_score = getattr(responsibility, "score", None) if responsibility is not None else None
    if resp_score is None:
        responsibility_match = "N/A"
    elif resp_score >= 0.7:
        responsibility_match = "High"
    elif resp_score >= 0.4:
        responsibility_match = "Medium"
    else:
        responsibility_match = "Low"

    return {
        "overall_score": overall,
        "required_skills_matched": _matched("required_keyword_coverage"),
        "preferred_skills_matched": _matched("preferred_keyword_coverage"),
        "missing_required_skills": missing,
        "responsibility_match": responsibility_match,
        "not_evaluable": bool(getattr(report, "not_evaluable", False)),
        "blocks_approval": bool(getattr(report, "blocks_approval", False)),
        "unsupported_claims": list(getattr(report, "unsupported_claims", []) or []),
    }


def _enhanced_keywords(draft: dict[str, Any] | None, original_text: str, jd_terms: set[str]) -> list[str]:
    if not draft:
        return []
    lowered = original_text.lower()
    found: list[str] = []
    for section in draft.get("sections") or []:
        for bullet in section.get("bullets") or []:
            text = _safe(bullet.get("text") if isinstance(bullet, dict) else bullet)
            for match in re.findall(r"[A-Za-z][A-Za-z0-9+#./-]{1,}", text):
                term = match.lower()
                if term in jd_terms and term not in lowered and term not in found:
                    found.append(term)
    return found[:8]


def semantic_audit_entries(state: dict[str, Any], draft: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Human-readable agent summaries derived from the workflow artifacts."""
    workflow = state.get("workflow")
    entries: list[dict[str, Any]] = []

    jd = getattr(workflow, "jd", None)
    if jd is not None:
        content = getattr(jd, "content", None)
        length = len(_safe(getattr(content, "plain_text", "")))
        source = getattr(getattr(jd, "source", None), "ats", "") or "source"
        entries.append(
            {
                "actor": "JD_EXTRACTOR",
                "message": f"Retrieved the job description from {source or 'source'} ({length} characters).",
            }
        )

    analysis = getattr(workflow, "jd_analysis", None)
    if analysis is not None:
        requirements = list(getattr(analysis, "requirements", []) or [])
        required = sum(1 for r in requirements if str(getattr(getattr(r, "kind", None), "value", "")) == "REQUIRED")
        preferred = sum(1 for r in requirements if str(getattr(getattr(r, "kind", None), "value", "")) == "PREFERRED")
        responsibilities = len(list(getattr(analysis, "responsibilities", []) or []))
        entries.append(
            {
                "actor": "JD_ANALYZER",
                "message": (
                    f"Extracted {len(requirements)} requirements "
                    f"({required} required, {preferred} preferred) and {responsibilities} key responsibilities."
                ),
            }
        )
        snapshot = build_jd_snapshot(analysis) or {}
        entries.append(
            {
                "actor": "JD_SNAPSHOT",
                "message": (
                    "Required Technical Skills: "
                    f"{', '.join(snapshot.get('required_skills') or []) or 'None detected'}\n"
                    "Preferred Technical Skills: "
                    f"{', '.join(snapshot.get('preferred_skills') or []) or 'None detected'}\n"
                    "Technical Responsibilities: "
                    f"{'; '.join(snapshot.get('responsibilities') or []) or 'None detected'}"
                ),
                "snapshot": snapshot,
            }
        )

    match = getattr(workflow, "candidate_match", None)
    if match is not None:
        reqs = len(requirements) if analysis is not None else 0
        statuses = [str(getattr(getattr(m, "status", None), "value", "")) for m in getattr(match, "entries", []) or []]
        strong = statuses.count("STRONG")
        partial = statuses.count("PARTIAL")
        missing = statuses.count("MISSING")
        unknown = statuses.count("UNKNOWN")
        entries.append(
            {
                "actor": "CANDIDATE_MATCHER",
                "message": f"Of {reqs} JD requirements: {strong} strong, {partial} partial, {missing} missing, {unknown} unknown against candidate evidence.",
            }
        )

    if draft:
        bullets = sum(len(section.get("bullets") or []) for section in draft.get("sections") or [])
        sections = len(draft.get("sections") or [])
        jd_terms: set[str] = set()
        if analysis is not None:
            for term in [*list(getattr(analysis, "skills", []) or []), *list(getattr(analysis, "tools", []) or [])]:
                jd_terms.add(term.lower())
        base_text = ""
        try:
            base_text = str(state.get("_base_text") or "")
        except Exception:  # noqa: BLE001
            base_text = ""
        enhanced = _enhanced_keywords(draft, base_text, jd_terms)
        tail = f" Enhanced keywords: {', '.join(enhanced)}." if enhanced else ""
        obs = draft.get("tailoring_observability") or {}
        if isinstance(obs, dict) and obs:
            message = (
                f"Considered {obs.get('bullets_considered', bullets)} bullets; "
                f"changed {obs.get('bullets_changed', 0)}; "
                f"meaningful JD-aligned changes {obs.get('meaningful_jd_aligned_changes', 0)}."
            )
        else:
            message = f"Rewrote {bullets} bullets across {sections} sections for the target role.{tail}"
        entries.append(
            {
                "actor": "RESUME_TAILOR",
                "message": message,
            }
        )

    claim_report = state.get("claim_report")
    if claim_report is not None:
        claims = list(getattr(claim_report, "claims", []) or [])
        unsupported = int(getattr(claim_report, "unsupported_count", 0) or 0)
        entries.append(
            {
                "actor": "CLAIM_VALIDATOR",
                "message": f"Verified {len(claims)} claims against base evidence. Flagged {unsupported} unsupported claims.",
            }
        )

    alignment = state.get("alignment_report")
    if alignment is not None:
        aggregate = getattr(alignment, "aggregate_score", None)
        pct = f"{int(round(float(aggregate)))}%" if aggregate is not None else "N/A"
        missing = len(list(getattr(alignment, "critical_missing_requirements", []) or []))
        entries.append(
            {
                "actor": "ALIGNMENT",
                "message": f"Scored the tailored resume at {pct} against the JD; {missing} critical requirements still missing.",
            }
        )

    return entries


def _draft_text(draft: dict[str, Any] | None) -> str:
    if not draft:
        return ""
    parts: list[str] = []
    for section in draft.get("sections") or []:
        text = _safe(section.get("text"))
        if text:
            parts.append(text)
        parts.extend(_safe(b.get("text")) for b in section.get("bullets") or [] if _safe(b.get("text")))
    return "\n".join(parts)


def _tailored_artifact_id(tailored_text: str) -> str:
    import hashlib

    return f"tailored:{hashlib.sha256(tailored_text.encode('utf-8')).hexdigest()[:16]}" if tailored_text else ""


def ensure_alignment(store: Any, workflow_id: str, state: dict[str, Any]) -> Any:
    """Return the workflow's alignment report, computing/persisting it if absent
    or if it was computed against an older tailored draft."""
    workflow = state.get("workflow") if isinstance(state, dict) else None
    analysis = getattr(workflow, "jd_analysis", None) if workflow is not None else None
    if analysis is None:
        return None
    draft = store.latest_resume_draft(workflow_id)
    if not draft:
        return None
    tailored_text = _draft_text(draft)
    cached = state.get("alignment_report") if isinstance(state, dict) else None
    if cached is not None and getattr(cached, "tailored_artifact_id", "") == _tailored_artifact_id(tailored_text):
        return cached
    try:
        from src.workflow.artifacts import _base_text, resolve_base_resume
        from src.agents.resume_alignment import evaluate_alignment, persist_alignment

        country = str(getattr(workflow, "destination_country_code", "") or "").strip().upper()
        if not country:
            region = getattr(getattr(workflow, "target_country", None), "value", "") or ""
            country = "US" if region == "US" else "DE"
        base_path = __import__("src.workflow.intake_profiles",fromlist=["workflow_base"]).workflow_base(workflow,country,_selected_domain(workflow)) if getattr(workflow,"intake_profile_binding",{}) else resolve_base_resume(country, _selected_domain(workflow))
        original_text = _base_text(base_path) if base_path else ""
        report = evaluate_alignment(
            analysis=analysis,
            original_text=original_text,
            tailored_text=tailored_text,
            evidence=(),
            # The persisted claim report can be stale after a regenerate; the
            # alignment breakdown is about JD coverage, not claim blocking.
            claim_report=None,
            workflow_id=workflow_id,
            job_revision_id=str(getattr(workflow, "job_revision_id", "") or ""),
        )
        try:
            persist_alignment(
                store, report, workflow_id=workflow_id, job_revision_id=str(getattr(workflow, "job_revision_id", "") or "")
            )
        except Exception:  # noqa: BLE001 - persistence is best-effort
            pass
        try:
            store.save_checkpoint(
                workflow_id,
                getattr(workflow, "thread_id", "") or workflow_id,
                {**state, "alignment_report": report},
                command_id="alignment-projection",
            )
        except Exception:  # noqa: BLE001
            pass
        return report
    except Exception:  # noqa: BLE001 - alignment is advisory; never break the drawer
        return None


__all__ = [
    "build_resume_diff",
    "build_alignment_breakdown",
    "build_jd_snapshot",
    "semantic_audit_entries",
    "ensure_alignment",
]
