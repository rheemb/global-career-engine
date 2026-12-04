"""Country agents package (W2.5, G24) — see advisor module docstring.

Adding a country = two data files: a ``config/countries.yaml`` entry (shared
immigration vocabulary) and one ``config/country_agents/{code}.yaml``. No
pipeline code changes — the benchmark test proves it end to end.
"""

from src.agents.country.advisor import (
    COUNTRY_AGENT_VERSION,
    CountryAgentError,
    CountryAgentProfile,
    CountryAdvisor,
    JDPolicy,
    ResumeConventions,
    ResumePolicy,
    advisor_for_destination,
    country_agents_dir,
    load_countries_yaml_terms,
    load_country_agent,
    merge_answer_seeds,
    parse_country_agent,
)

__all__ = [
    "COUNTRY_AGENT_VERSION",
    "CountryAgentError",
    "CountryAgentProfile",
    "CountryAdvisor",
    "JDPolicy",
    "ResumeConventions",
    "ResumePolicy",
    "advisor_for_destination",
    "country_agents_dir",
    "load_countries_yaml_terms",
    "load_country_agent",
    "merge_answer_seeds",
    "parse_country_agent",
]
