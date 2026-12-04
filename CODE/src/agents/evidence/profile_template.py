"""my_profile.yaml — the owner-authored profile template (W2, gap G7).

Implements 03-agent-system-spec §3.4: the owner declares identity, weighted
industries, skills, tools, achievements, explicit pivots, and an optional
``answers_seed`` in one reviewable file. The loader is pydantic-validated and
rejects unknown keys (typos fail loudly instead of being silently ignored).

The profile **never** auto-creates resume claims — it only enriches matching
and flag rationale; resume text remains the only source for resume bullets
(03 §3.4). Template facts are quoted verbatim from the file's own lines, so
every :class:`~agents.evidence.builder.ExperienceFact` stays span-grounded.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.paths import CONFIG_DIR

PROFILE_TEMPLATE_VERSION = "profile-template/v1"
PROFILE_FILENAME = "my_profile.yaml"

#: Extra keys accepted inside ``links`` (03 §3.4 shows linkedin/github; the
#: owner may add personal sites). Everything else outside the schema errors.
_KNOWN_LINK_KEYS = {"linkedin", "github", "portfolio", "website"}

_WHITESPACE_RE = re.compile(r"\s+")


class ProfileError(RuntimeError):
    """Raised when ``my_profile.yaml`` is missing, malformed, or has unknown keys."""


class ProfileIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = ""
    locations: list[str] = Field(default_factory=list)
    links: dict[str, str] = Field(default_factory=dict)


class ProfileIndustry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    years: float = 0
    systems: list[str] = Field(default_factory=list)
    note: str = ""


class ProfileSkill(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    level: str = ""
    years: float = 0
    evidence: str = ""


class ProfilePivot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_industry: str
    to_industry: str
    rationale: str = ""


class ProfileTemplate(BaseModel):
    """Validated ``my_profile.yaml`` (03 §3.4 schema; unknown keys rejected)."""

    model_config = ConfigDict(extra="forbid")

    version: int = 1
    identity: ProfileIdentity = Field(default_factory=ProfileIdentity)
    industries: list[ProfileIndustry] = Field(default_factory=list)
    skills: list[ProfileSkill] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    achievements: list[str] = Field(default_factory=list)
    pivots: list[ProfilePivot] = Field(default_factory=list)
    answers_seed: dict[str, str] = Field(default_factory=dict)

    @property
    def industry_names(self) -> list[str]:
        """Owner-declared industries, ordered by weight (list order)."""
        return [item.name for item in self.industries if item.name]


def profile_path(config_dir: str | Path | None = None) -> Path:
    """Path of ``my_profile.yaml`` (``config/`` by default)."""
    base = Path(config_dir) if config_dir else CONFIG_DIR
    return base / PROFILE_FILENAME


def _norm(value: Any) -> str:
    return _WHITESPACE_RE.sub(" ", str(value or "").strip())


def _clean_str_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        raise ProfileError("expected a list of strings")
    return [_norm(item) for item in values if _norm(item)]


def _normalize(data: Any) -> dict[str, Any]:
    """Normalize raw YAML into the pydantic schema (aliases + noise removal)."""
    if not isinstance(data, dict):
        raise ProfileError("my_profile.yaml must be a mapping at the top level")

    # Unknown keys fail loudly (03 §3.4): typos must never be silently ignored.
    known = {"version", "identity", "industries", "skills", "tools", "achievements", "pivots", "answers_seed"}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ProfileError(f"my_profile.yaml has unknown key(s): {', '.join(unknown)}")

    cleaned: dict[str, Any] = {}
    version = data.get("version", 1)
    try:
        cleaned["version"] = int(version)
    except (TypeError, ValueError) as exc:
        raise ProfileError(f"version must be an integer, got {version!r}") from exc

    identity = data.get("identity") or {}
    if not isinstance(identity, dict):
        raise ProfileError("identity must be a mapping")
    links = identity.get("links") or {}
    if not isinstance(links, dict):
        raise ProfileError("identity.links must be a mapping")
    unknown_links = sorted(set(links) - _KNOWN_LINK_KEYS)
    if unknown_links:
        raise ProfileError(f"identity.links has unknown key(s): {', '.join(unknown_links)}")
    cleaned["identity"] = {
        "name": _norm(identity.get("name", "")),
        "locations": _clean_str_list(identity.get("locations", [])),
        "links": {str(key): _norm(value) for key, value in links.items()},
    }

    industries: list[dict[str, Any]] = []
    for raw in data.get("industries", []) or []:
        if not isinstance(raw, dict) or not _norm(raw.get("name", "")):
            raise ProfileError("each industries[] entry needs a name")
        years_raw = raw.get("years", 0)
        try:
            years = float(years_raw)
        except (TypeError, ValueError) as exc:
            raise ProfileError(f"industries[].years must be a number, got {years_raw!r}") from exc
        industries.append(
            {
                "name": _norm(raw.get("name")),
                "years": years,
                "systems": _clean_str_list(raw.get("systems", [])),
                "note": _norm(raw.get("note", "")),
            }
        )
    cleaned["industries"] = industries

    skills: list[dict[str, Any]] = []
    for raw in data.get("skills", []) or []:
        if isinstance(raw, str):
            # Shorthand: ``- Python`` is a valid skill line.
            skills.append({"name": _norm(raw), "level": "", "years": 0, "evidence": ""})
            continue
        if not isinstance(raw, dict) or not _norm(raw.get("name", "")):
            raise ProfileError("each skills[] entry needs a name")
        years_raw = raw.get("years", 0)
        try:
            years = float(years_raw)
        except (TypeError, ValueError) as exc:
            raise ProfileError(f"skills[].years must be a number, got {years_raw!r}") from exc
        skills.append(
            {
                "name": _norm(raw.get("name")),
                "level": _norm(raw.get("level", "")),
                "years": years,
                "evidence": _norm(raw.get("evidence", "")),
            }
        )
    cleaned["skills"] = skills

    cleaned["tools"] = _clean_str_list(data.get("tools", []))
    cleaned["achievements"] = _clean_str_list(data.get("achievements", []))

    pivots: list[dict[str, Any]] = []
    for raw in data.get("pivots", []) or []:
        if not isinstance(raw, dict):
            raise ProfileError("each pivots[] entry must be a mapping")
        source = _norm(raw.get("from", raw.get("from_industry", "")))
        target = _norm(raw.get("to", raw.get("to_industry", "")))
        if not source or not target:
            raise ProfileError("each pivots[] entry needs from + to industries")
        pivots.append({"from_industry": source, "to_industry": target, "rationale": _norm(raw.get("rationale", ""))})
    cleaned["pivots"] = pivots

    answers = data.get("answers_seed", {}) or {}
    if not isinstance(answers, dict):
        raise ProfileError("answers_seed must be a mapping of key -> answer")
    cleaned["answers_seed"] = {str(key): _norm(value) for key, value in answers.items()}
    return cleaned


def load_profile_template(path: str | Path | None = None) -> ProfileTemplate:
    """Load and validate ``my_profile.yaml`` (missing file → empty template).

    Raises :class:`ProfileError` for malformed YAML or unknown keys — typos in
    the owner's file must fail loudly, never silently vanish (03 §3.4).
    """
    file_path = Path(path) if path else profile_path()
    if not file_path.exists():
        return ProfileTemplate(version=1)
    try:
        data = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ProfileError(f"invalid YAML in {file_path.name}: {exc}") from exc
    try:
        return ProfileTemplate.model_validate(_normalize(data))
    except ValidationError as exc:
        raise ProfileError(f"my_profile.yaml failed validation: {exc}") from exc


__all__ = [
    "PROFILE_FILENAME",
    "PROFILE_TEMPLATE_VERSION",
    "ProfileError",
    "ProfileIdentity",
    "ProfileIndustry",
    "ProfilePivot",
    "ProfileSkill",
    "ProfileTemplate",
    "load_profile_template",
    "profile_path",
]
