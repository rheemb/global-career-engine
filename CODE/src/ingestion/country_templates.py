"""Explicit US/EU country resume templates (Phase 10).

A :class:`CountryTemplate` binds a template *region* (``US`` or ``EU``) to a
locale, layout/page constraints, an allowlisted set of resume sections and a
layout-only HTML file. Selection is always explicit:

- There is **no silent fallback** to the US template.
- An unmapped destination (e.g. ``gb``, ``ch``) or a region missing from
  ``config/country_templates.yaml`` raises :class:`MissingCountryTemplateError`.
- A template is layout only; it never supplies country-specific biography facts.

Existing DOCX parsing / HTML / PDF assets are reused: the template file is still
rendered by :mod:`layoff_pilot.core.career.pdf`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from src.workflow.domain import TargetCountry, target_country_for_destination
from src.paths import PROJECT_ROOT

CONFIG_PATH = PROJECT_ROOT / "config" / "country_templates.yaml"
TEMPLATE_CONFIG_VERSION = "country-templates/v1"

# Direct region aliases accepted from an explicit caller.
_REGION_ALIASES = {
    "us": "US",
    "usa": "US",
    "united states": "US",
    "eu": "EU",
    "europe": "EU",
    "european union": "EU",
}


class MissingCountryTemplateError(RuntimeError):
    """Raised when no explicit template is configured for a region."""


@dataclass(frozen=True)
class CountryTemplate:
    region: str
    locale: str
    template_version: str
    template_ref: str
    page_size: str = ""
    margins: str = ""
    allowed_sections: tuple[str, ...] = ()
    layout: dict[str, Any] = field(default_factory=dict)

    def resolve_template_path(self, root: Path = PROJECT_ROOT) -> Path:
        """Resolve ``template_ref`` to an absolute path (relative to repo root)."""
        candidate = Path(self.template_ref)
        if candidate.is_absolute():
            return candidate
        return root / candidate

    def require_template_file(self, root: Path = PROJECT_ROOT) -> Path:
        path = self.resolve_template_path(root)
        if not path.exists():
            raise MissingCountryTemplateError(
                f"template file for region {self.region} not found: {path}"
            )
        return path


def resolve_region(value: str | TargetCountry | None) -> str:
    """Return ``US``/``EU`` for an explicit region or destination code."""
    if isinstance(value, TargetCountry):
        return value.value
    text = str(value or "").strip()
    if not text:
        raise MissingCountryTemplateError("a template region (US/EU) is required; nothing was provided")
    alias = _REGION_ALIASES.get(text.lower())
    if alias:
        return alias
    mapped = target_country_for_destination(text)
    if mapped is None:
        raise MissingCountryTemplateError(
            f"destination {text!r} does not map to an explicit template region; choose US or EU explicitly"
        )
    return mapped.value


def load_country_templates(path: str | Path | None = None) -> dict[str, CountryTemplate]:
    config_path = Path(path) if path is not None else CONFIG_PATH
    if not config_path.exists():
        raise MissingCountryTemplateError(f"country template config not found: {config_path}")
    payload = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    raw_templates = payload.get("templates") if isinstance(payload, dict) else None
    if not isinstance(raw_templates, dict):
        raise MissingCountryTemplateError(f"{config_path} has no 'templates' mapping")

    templates: dict[str, CountryTemplate] = {}
    for region, data in raw_templates.items():
        if not isinstance(data, dict):
            continue
        sections = data.get("allowed_sections") or []
        templates[str(region).upper()] = CountryTemplate(
            region=str(region).upper(),
            locale=str(data.get("locale") or ""),
            template_version=str(data.get("template_version") or ""),
            template_ref=str(data.get("template_ref") or ""),
            page_size=str(data.get("page_size") or ""),
            margins=str(data.get("margins") or ""),
            allowed_sections=tuple(str(item) for item in sections),
            layout=dict(data.get("layout") or {}),
        )
    return templates


def get_country_template(region: str | TargetCountry | None, path: str | Path | None = None) -> CountryTemplate:
    """Return the explicit template for a region; raise when it is not configured."""
    resolved = resolve_region(region)
    templates = load_country_templates(path)
    template = templates.get(resolved)
    if template is None:
        raise MissingCountryTemplateError(
            f"no template configured for region {resolved}; add it to config/country_templates.yaml"
        )
    return template


def template_regions(path: str | Path | None = None) -> list[str]:
    return sorted(load_country_templates(path))


__all__ = [
    "CONFIG_PATH",
    "TEMPLATE_CONFIG_VERSION",
    "MissingCountryTemplateError",
    "CountryTemplate",
    "resolve_region",
    "load_country_templates",
    "get_country_template",
    "template_regions",
]
