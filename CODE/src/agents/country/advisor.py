"""CountryAdvisor — country intelligence as data, injected at two points (W2.5, G24).

Implements 09-multi-country-capability §9.1: one advisor, one YAML profile per
destination country (``config/country_agents/*.yaml``), merged with the
immigration vocabulary already present in ``config/countries.yaml``. No new
graph topology — the existing analyzer, matcher, and tailor nodes *consult*
the advisor:

1. **JD analysis** — immigration/permit terms in the JD flag requirements
   (``immigration_relevant``); English-priority notes surface for NL/DE.
2. **Tailoring** — per-country ``conventions`` (photo/dob never, British
   spelling for GB) become hard constraints the tailor applies and records.
3. **Portal answers (consumed fully in W5)** — ``application_answers`` are the
   per-country vault seeds; they may pre-declare work authorization but never
   invent it (§9.6: advisors advise, never fabricate).

Adding a country = two data files (a ``countries.yaml`` entry + one agent
YAML). Zero pipeline code — the acceptance bar is proven by test.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from src.paths import CONFIG_DIR

COUNTRY_AGENT_VERSION = "country-agent/v1"
COUNTRY_AGENTS_DIRNAME = "country_agents"

#: Destination code → ``countries.yaml`` key (for the shared immigration
#: vocabulary) and → agent-file stem (``{stem}.yaml`` under country_agents/).
_DESTINATION_FILES: dict[str, str] = {
    "US": "united_states",
    "NL": "netherlands",
    "DE": "germany",
    "GB": "united_kingdom",
    "IE": "ireland",
}
_DESTINATION_COUNTRY_KEYS: dict[str, str] = {
    "US": "united_states",
    "NL": "netherlands",
    "DE": "germany",
    "GB": "united_kingdom",
    "IE": "ireland",
}


class CountryAgentError(RuntimeError):
    """Raised when a country agent file is malformed or unknown-keyed."""


class ResumeConventions(BaseModel):
    """Hard layout/content constraints fed to the tailor (doc 09 §9.1)."""

    model_config = ConfigDict(extra="forbid")

    photo: str = "never"
    dob: str = "never"
    marital_status: str = "never"
    languages_section: str = "optional"
    #: ``british`` localizes resume vocabulary (optimise/analyse…) — empty = none.
    spelling: str = ""


class ResumePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    region: str = ""
    language: str = "en"
    conventions: ResumeConventions = Field(default_factory=ResumeConventions)
    ats_notes: str = ""


class JDPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Immigration/permit vocabulary THIS agent adds on top of countries.yaml.
    immigration_signals: list[str] = Field(default_factory=list)
    english_ok: bool = True


class CountryAgentProfile(BaseModel):
    """One destination's country profile (09 §9.1 schema; unknown keys rejected)."""

    model_config = ConfigDict(extra="forbid")

    version: int = 1
    country: str
    display: str = ""
    resume: ResumePolicy = Field(default_factory=ResumePolicy)
    jd_analysis: JDPolicy = Field(default_factory=JDPolicy)
    application_answers: dict[str, str] = Field(default_factory=dict)
    portal_notes: list[str] = Field(default_factory=list)
    #: Immigration terms merged in from ``countries.yaml`` (not authored here).
    immigration_terms: list[str] = Field(default_factory=list)

    @property
    def conventions(self) -> ResumeConventions:
        return self.resume.conventions


def country_agents_dir(config_dir: str | Path | None = None) -> Path:
    base = Path(config_dir) if config_dir else CONFIG_DIR
    return base / COUNTRY_AGENTS_DIRNAME


def _norm_term(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def parse_country_agent(data: Any, *, path_label: str = "") -> CountryAgentProfile:
    """Parse raw YAML into a :class:`CountryAgentProfile` (unknown keys rejected)."""
    if not isinstance(data, dict):
        raise CountryAgentError(f"{path_label}country agent must be a mapping at the top level")
    unknown = sorted(
        set(data) - {"version", "country", "display", "resume", "jd_analysis", "application_answers", "portal_notes"}
    )
    if unknown:
        raise CountryAgentError(f"{path_label}country agent has unknown key(s): {', '.join(unknown)}")
    where = f"{path_label}" or "country agent: "

    resume = data.get("resume") or {}
    if not isinstance(resume, dict):
        raise CountryAgentError(f"{where}resume must be a mapping")
    resume_unknown = sorted(set(resume) - {"region", "language", "conventions", "ats_notes"})
    if resume_unknown:
        raise CountryAgentError(f"{where}resume has unknown key(s): {', '.join(resume_unknown)}")
    conventions = resume.get("conventions") or {}
    if not isinstance(conventions, dict):
        raise CountryAgentError(f"{where}resume.conventions must be a mapping")
    conv_unknown = sorted(set(conventions) - {"photo", "dob", "marital_status", "languages_section", "spelling"})
    if conv_unknown:
        raise CountryAgentError(f"{where}resume.conventions has unknown key(s): {', '.join(conv_unknown)}")

    jd = data.get("jd_analysis") or {}
    if not isinstance(jd, dict):
        raise CountryAgentError(f"{where}jd_analysis must be a mapping")
    jd_unknown = sorted(set(jd) - {"immigration_signals", "english_ok"})
    if jd_unknown:
        raise CountryAgentError(f"{where}jd_analysis has unknown key(s): {', '.join(jd_unknown)}")

    answers = data.get("application_answers") or {}
    if not isinstance(answers, dict):
        raise CountryAgentError(f"{where}application_answers must be a mapping")
    portal_notes = data.get("portal_notes") or []
    if not isinstance(portal_notes, list):
        raise CountryAgentError(f"{where}portal_notes must be a list")

    country = str(data.get("country") or "").strip().upper()
    if not country:
        raise CountryAgentError(f"{where}country code is required")

    signals = [_norm_term(v) for v in (jd.get("immigration_signals") or []) if _norm_term(v)]
    return CountryAgentProfile(
        version=int(data.get("version", 1)),
        country=country,
        display=str(data.get("display") or "").strip(),
        resume=ResumePolicy(
            region=str(resume.get("region") or "").strip(),
            language=str(resume.get("language") or "en").strip(),
            conventions=ResumeConventions(
                photo=str(conventions.get("photo") or "never").strip(),
                dob=str(conventions.get("dob") or "never").strip(),
                marital_status=str(conventions.get("marital_status") or "never").strip(),
                languages_section=str(conventions.get("languages_section") or "optional").strip(),
                spelling=str(conventions.get("spelling") or "").strip().lower(),
            ),
            ats_notes=str(resume.get("ats_notes") or "").strip(),
        ),
        jd_analysis=JDPolicy(immigration_signals=signals, english_ok=bool(jd.get("english_ok", True))),
        application_answers={str(k): _norm_term(v) for k, v in answers.items()},
        portal_notes=[_norm_term(note) for note in portal_notes if _norm_term(note)],
    )


def load_countries_yaml_terms(config_dir: str | Path | None = None) -> dict[str, list[str]]:
    """Shared immigration vocabulary from ``countries.yaml`` (keyed by yaml key)."""
    base = Path(config_dir) if config_dir else CONFIG_DIR
    path = base / "countries.yaml"
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return {}
    countries = data.get("countries") if isinstance(data, dict) else None
    if not isinstance(countries, dict):
        return {}
    terms: dict[str, list[str]] = {}
    for key, row in countries.items():
        if not isinstance(row, dict):
            continue
        values = row.get("immigration_terms") or []
        if isinstance(values, list):
            terms[str(key)] = [_norm_term(v) for v in values if _norm_term(v)]
    return terms


def load_country_agent(path: str | Path) -> CountryAgentProfile:
    """Load one country agent file (raises on malformed/unknown keys)."""
    file_path = Path(path)
    if not file_path.exists():
        raise CountryAgentError(f"country agent file not found: {file_path}")
    try:
        data = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise CountryAgentError(f"invalid YAML in {file_path.name}: {exc}") from exc
    profile = parse_country_agent(data, path_label=f"{file_path.name}: ")
    return _merge_shared_terms(profile, file_path.parents[1])


def _merge_shared_terms(profile: CountryAgentProfile, config_dir: Path) -> CountryAgentProfile:
    """Merge ``countries.yaml`` immigration terms for this destination (dedupe).

    The shared-vocabulary key resolves from the explicit code map first, then
    from the agent's own ``display`` name normalized ("France" → ``france``) —
    so a NEW country needs no code change anywhere: its agent file's display
    name matches its ``countries.yaml`` key (the two-data-files recipe).
    """
    key = _DESTINATION_COUNTRY_KEYS.get(profile.country)
    if not key:
        key = _norm_term(profile.display).lower().replace(" ", "_")
    if not key:
        return profile
    shared = load_countries_yaml_terms(config_dir).get(key, [])
    merged = list(dict.fromkeys([*profile.jd_analysis.immigration_signals, *shared]))
    if merged == profile.immigration_terms:
        return profile
    return profile.model_copy(update={"immigration_terms": merged})


class CountryAdvisor:
    """Read-only per-destination lookup over ``config/country_agents/*.yaml``.

    Unknown destinations resolve to ``None`` — the pipeline runs exactly as
    before (no silent fallback to another country's conventions).
    """

    def __init__(self, config_dir: str | Path | None = None, *, profiles: dict[str, CountryAgentProfile] | None = None) -> None:
        self.config_dir = Path(config_dir) if config_dir else CONFIG_DIR
        self.profiles: dict[str, CountryAgentProfile] = profiles or {}
        if not self.profiles:
            self._load_all()

    def _load_all(self) -> None:
        directory = country_agents_dir(self.config_dir)
        if not directory.exists():
            return
        for file_path in sorted(directory.glob("*.yaml")):
            profile = load_country_agent(file_path)
            self.profiles[profile.country] = profile

    def for_destination(self, destination: str) -> CountryAgentProfile | None:
        """The profile for a destination code (``NL``), or ``None`` if unmapped."""
        code = str(destination or "").strip().upper()
        if not code:
            return None
        profile = self.profiles.get(code)
        if profile is not None:
            return profile
        # Extensible path: a ``{code}.yaml`` added later loads without code
        # changes (the two-data-files recipe, proven by benchmark test).
        by_code = country_agents_dir(self.config_dir) / f"{code.lower()}.yaml"
        if by_code.exists():
            profile = load_country_agent(by_code)
            self.profiles[code] = profile
            return profile
        stem = _DESTINATION_FILES.get(code)
        if stem:
            named = country_agents_dir(self.config_dir) / f"{stem}.yaml"
            if named.exists():
                profile = load_country_agent(named)
                self.profiles[code] = profile
                return profile
        return None

    def conventions_for(self, destination: str) -> ResumeConventions | None:
        profile = self.for_destination(destination)
        return profile.conventions if profile else None

    def immigration_terms_for(self, destination: str) -> list[str]:
        profile = self.for_destination(destination)
        return list(profile.immigration_terms) if profile else []

    def answer_seeds_for(self, destination: str) -> dict[str, str]:
        """Per-country vault seeds (W5 consumes the caching dimension)."""
        profile = self.for_destination(destination)
        return dict(profile.application_answers) if profile else {}

    def known_destinations(self) -> list[str]:
        return sorted(self.profiles)


def advisor_for_destination(destination: str, *, config_dir: str | Path | None = None) -> CountryAgentProfile | None:
    """Convenience: one-shot profile lookup (None when destination is unmapped)."""
    return CountryAdvisor(config_dir=config_dir).for_destination(destination)


def merge_answer_seeds(
    template_answers: dict[str, str] | None,
    profile: CountryAgentProfile | None,
) -> dict[str, str]:
    """Merge the owner's ``answers_seed`` with the country's answer defaults.

    Owner-authored values win (the profile is ground truth; the country agent
    only fills country-specific gaps). Neither source invents eligibility —
    both are owner- or doc-09-authored data.
    """
    merged: dict[str, str] = dict(profile.application_answers) if profile else {}
    merged.update({str(k): str(v) for k, v in (template_answers or {}).items() if str(v).strip()})
    return merged


__all__ = [
    "COUNTRY_AGENT_VERSION",
    "COUNTRY_AGENTS_DIRNAME",
    "CountryAgentError",
    "CountryAgentProfile",
    "CountryAdvisor",
    "ResumeConventions",
    "ResumePolicy",
    "JDPolicy",
    "advisor_for_destination",
    "country_agents_dir",
    "load_countries_yaml_terms",
    "load_country_agent",
    "merge_answer_seeds",
    "parse_country_agent",
]
