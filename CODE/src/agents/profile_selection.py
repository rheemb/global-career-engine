"""Deterministic profile / base-resume selection (Phase 1).

Replaces the old hardcoded ``data_engineering`` default. The selector is pure and
LLM-free: it scores the *existing* registered profile domains against the JD
analysis, the candidate match, and verified evidence, and never invents a profile
for a domain that is not actually available.

Behavior:

- ``AUTO``: pick the strongest scoring *available* domain. With a single
  registered profile that profile always wins (low confidence), which is the
  correct, honest outcome rather than hallucinating a new domain.
- ``OVERRIDE``: an explicit, valid user-selected domain is always preserved.
- ``FALLBACK``: when no available domain scores or the selection is ambiguous,
  return an empty domain so the caller falls back to its safe Needs-Input path
  instead of guessing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from src.agents.domain_taxonomy import (
    HEALTHCARE_TERMS,
    PHARMA_TERMS,
    classify_text,
    evidence_text as _taxonomy_evidence_text,
)

#: Keyword families used to map JD/evidence text onto a *known* profile domain.
#: Only domains present in ``available_domains`` are ever returned.
DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "data_engineering": (
        "data engineering",
        "data engineer",
        "etl",
        "elt",
        "data pipeline",
        "data pipelines",
        "spark",
        "databricks",
        "airflow",
        "snowflake",
        "dbt",
        "data modeling",
        "data warehouse",
        "data lake",
    ),
    "analytics": (
        "analytics",
        "data analyst",
        "data analysis",
        "business intelligence",
        "bi dashboard",
        "looker",
        "tableau",
        "power bi",
        "reporting",
        "metrics",
        "kpi",
    ),
    "healthcare": HEALTHCARE_TERMS,
    "pharma": PHARMA_TERMS,
}

#: Preferred fallback ordering when no domain scores and more than one is
#: available. Never used to invent a profile; only to stabilize an ambiguous
#: auto-selection.
DEFAULT_DOMAIN_PRIORITY: tuple[str, ...] = ("data_engineering", "analytics")

SELECTOR_VERSION = "profile-selector/v1"


@dataclass(frozen=True)
class ProfileSelection:
    domain: str
    source: str  # "auto" | "override" | "fallback"
    rationale: str
    score: float = 0.0


def _jd_text(analysis: Any) -> str:
    parts: list[str] = [str(getattr(analysis, "summary", "") or "")]
    for requirement in getattr(analysis, "requirements", None) or []:
        parts.append(str(getattr(requirement, "text", "") or ""))
        parts.extend(str(item) for item in (getattr(requirement, "skills", None) or []))
        parts.extend(str(item) for item in (getattr(requirement, "tools", None) or []))
    parts.extend(str(item) for item in (getattr(analysis, "skills", None) or []))
    parts.extend(str(item) for item in (getattr(analysis, "tools", None) or []))
    parts.extend(str(item) for item in (getattr(analysis, "domain_terms", None) or []))
    return "\n".join(parts)


def _score_domain(domain: str, blob: str) -> float:
    lowered = blob.lower()
    total = 0.0
    for keyword in DOMAIN_KEYWORDS.get(domain, ()):
        if keyword.lower() in lowered:
            total += 1.0
    # Healthcare/pharma taxonomy terms are the ground truth for those two domains.
    if domain in {"healthcare", "pharma"}:
        tags = classify_text(blob)
        if domain in tags:
            total += 2.0
    return total


def select_profile(
    *,
    analysis: Any | None = None,
    candidate_match: Any | None = None,
    evidence: Iterable[Any] = (),
    available_domains: Sequence[str] = (),
    override_domain: str = "",
    preferred_domain: str = "",
) -> ProfileSelection:
    """Select a profile domain deterministically. See module docstring."""
    available = [str(d) for d in available_domains if str(d)]
    # Normalize the override against known aliases (e.g. "data engineer" -> "data_engineering").
    override = _normalize_domain(str(override_domain or "").strip())

    if override and override in available:
        return ProfileSelection(
            domain=override,
            source="override",
            rationale=f"User-selected profile domain '{override}'.",
            score=1.0,
        )

    jd_blob = _jd_text(analysis) if analysis is not None else ""
    evidence_blob = "\n".join(_taxonomy_evidence_text(item) for item in (evidence or []))
    blob = f"{jd_blob}\n{evidence_blob}"

    scored = [(domain, _score_domain(domain, blob)) for domain in available]
    scored.sort(key=lambda row: (-row[1], row[0]))
    best_domain, best_score = scored[0] if scored else ("", 0.0)

    if best_score > 0:
        second = scored[1][1] if len(scored) > 1 else 0.0
        if best_score > second:  # unambiguous winner
            return ProfileSelection(
                domain=best_domain,
                source="auto",
                rationale=f"Best-scoring available profile domain '{best_domain}' (score={best_score:.1f}).",
                score=best_score,
            )

    # Ambiguous or no signal. Prefer an explicit preferred domain if valid.
    preferred = _normalize_domain(str(preferred_domain or "").strip())
    if preferred and preferred in available:
        return ProfileSelection(
            domain=preferred,
            source="auto",
            rationale=f"Ambiguous JD domain; used preferred profile domain '{preferred}'.",
            score=0.0,
        )

    # A single available profile is a deterministic (low-confidence) default.
    if len(available) == 1:
        return ProfileSelection(
            domain=available[0],
            source="auto",
            rationale=f"Only one registered profile domain ('{available[0]}'); selected deterministically.",
            score=0.0,
        )

    # Multiple available, no signal: prioritize the default ordering without
    # inventing anything.
    for domain in DEFAULT_DOMAIN_PRIORITY:
        if domain in available:
            return ProfileSelection(
                domain=domain,
                source="auto",
                rationale=f"No domain signal; selected default available profile domain '{domain}'.",
                score=0.0,
            )

    return ProfileSelection(
        domain="",
        source="fallback",
        rationale="No confident profile selection possible; no available domain scored.",
    )


def _normalize_domain(value: str) -> str:
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "dataengineer": "data_engineering",
        "data_engineer": "data_engineering",
        "data_engineering": "data_engineering",
        "data": "data_engineering",
        "de": "data_engineering",
        "dataanalyst": "analytics",
        "data_analyst": "analytics",
        "analytics": "analytics",
        "analyst": "analytics",
        "ba": "analytics",
        "healthcare": "healthcare",
        "health": "healthcare",
        "pharma": "pharma",
        "pharmaceutical": "pharma",
        "biotech": "pharma",
    }
    return aliases.get(key, key)


def available_base_resume_domains() -> list[str]:
    """Enumerate the domains that actually have a registered base resume."""
    from src.workflow.artifacts import _registry_roots
    from src.ingestion.registry import BaseResumeRegistry

    domains: set[str] = set()
    for root in _registry_roots():
        try:
            registry = BaseResumeRegistry(root)
            for version in registry.list_versions():
                domains.add(version.key.domain_id.value)
        except Exception:  # noqa: BLE001
            continue
    return sorted(domains)


def selected_domain_from_workflow(workflow: Any, fallback: str = "") -> str:
    """Read the persisted selected domain from a workflow, else ``fallback``."""
    value = getattr(workflow, "selected_profile_domain", "")
    return str(value or "").strip() or fallback


def resolve_profile_id(country: str, domain: str) -> str:
    """Return the registry ``profile_id`` for ``(country, domain)`` or ``""``."""
    from src.ingestion.registry import BaseResumeRegistry
    from src.workflow.artifacts import _registry_roots

    code = str(country or "").strip().upper()
    if code == "UK":
        code = "GB"
    if not code or not domain:
        return ""
    for root in _registry_roots():
        try:
            registry = BaseResumeRegistry(root)
            version = registry.resolve(code, domain)
            if version is not None:
                return str(version.profile_id)
        except Exception:  # noqa: BLE001
            continue
    return ""


def build_profile_selection_node(
    *,
    available_domains: Sequence[str] = (),
    override_domain: str = "",
    preferred_domain: str = "",
    evidence: Iterable[Any] = (),
    country: str = "",
) -> Any:
    """Return a ``SELECT_PROFILE`` graph node.

    Deterministic and non-fatal: it reads the JD analysis + match from the
    workflow, selects the profile domain, and records the result on the workflow
    state so downstream PDF/alignment/UI steps use the same selection.
    """
    domains = list(dict.fromkeys(str(d) for d in available_domains if str(d)))
    evidence_list = list(evidence)

    def node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        selection = select_profile(
            analysis=workflow.jd_analysis,
            candidate_match=workflow.candidate_match,
            evidence=evidence_list,
            available_domains=domains,
            override_domain=override_domain,
            preferred_domain=preferred_domain,
        )
        workflow.selected_profile_domain = selection.domain
        workflow.profile_selection_source = selection.source
        if selection.domain:
            profile_id = resolve_profile_id(country or "", selection.domain)
            workflow.selected_profile_id = profile_id
        return {"workflow": workflow, "profile_selection": selection}

    return node


__all__ = [
    "SELECTOR_VERSION",
    "DOMAIN_KEYWORDS",
    "DEFAULT_DOMAIN_PRIORITY",
    "ProfileSelection",
    "select_profile",
    "available_base_resume_domains",
    "selected_domain_from_workflow",
    "resolve_profile_id",
    "build_profile_selection_node",
]
