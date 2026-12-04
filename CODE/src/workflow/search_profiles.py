from __future__ import annotations

import json
import re
from typing import Any, Mapping

SEARCH_PROFILE_FIELDS = (
    "profile_id",
    "name",
    "role_query",
    "title",
    "title_alternatives",
    "aliases",
    "curated_synonyms",
    "skills",
    "seniority",
    "experience",
    "sector",
    "mode",
    "country",
    "country_name",
    "country_code",
    "authorization",
    "location_text",
    "remote_only",
    "posted_within_hours",
    "sites",
    "xray_sites",
    "salary_min",
    "salary_max",
    "salary_currency",
    "salary_type",
    "employment_types",
    "exclusions",
    "salary_hard_filter",
    "country_hard_filter",
    "mode_hard_filter",
)
QUERY_VERSION = "gce014-profile-query-v1"


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                parsed = None
            value = parsed if isinstance(parsed, list) else [value]
        else:
            value = [value]
    if not isinstance(value, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            out.append(text)
    return out


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _json_list(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            parsed = []
        value = parsed
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    return []


def _normalize_mode(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text == "unspecified":
        return ""
    if text in {"remote", "onsite", "hybrid", "in-person", "on-site"}:
        if text in {"onsite", "in-person", "on-site"}:
            return "onsite"
        if text == "hybrid":
            return "hybrid"
        return "remote"
    return text


def normalize_search_profile(profile: Mapping[str, Any] | None) -> dict[str, Any]:
    raw = dict(profile or {})
    title = str(raw.get("title") or raw.get("role_query") or "").strip()
    country_name = str(raw.get("country_name") or raw.get("country") or "").strip().lower()
    country_code = str(raw.get("country_code") or raw.get("country_code_override") or "").strip().upper()
    if not country_code and country_name:
        country_code = country_name.upper() if len(country_name) == 2 else ""
    raw_mode = str(raw.get("mode") or "").strip().lower()
    mode = _normalize_mode(raw_mode)
    salary = raw.get("salary") if isinstance(raw.get("salary"), dict) else {}
    salary_min = _as_int(raw.get("salary_min") if raw.get("salary_min") is not None else salary.get("minimum"), 0)
    salary_max = _as_int(raw.get("salary_max") if raw.get("salary_max") is not None else salary.get("maximum"), 0)
    salary_currency = str(raw.get("salary_currency") or salary.get("currency") or "").strip().upper()
    salary_type = str(raw.get("salary_type") or raw.get("salaryType") or "").strip().lower()
    raw_hours = raw.get("posted_within_hours")
    if raw_hours is None or raw_hours == "":
        raw_hours = raw.get("posted_within")
    if raw_hours is None or raw_hours == "":
        raw_hours = 24
    from src.etl.discovery.recency import exact_hours

    posted_within_hours = exact_hours(raw_hours)
    normalized = {
        "profile_id": str(raw.get("profile_id") or "").strip(),
        "name": str(raw.get("name") or "").strip(),
        "role_query": str(raw.get("role_query") or title or "").strip(),
        "title": title,
        "title_alternatives": _as_list(raw.get("title_alternatives") or raw.get("alternatives")),
        "aliases": _as_list(raw.get("aliases")),
        "curated_synonyms": _as_list(raw.get("curated_synonyms") or raw.get("curated_synonym_relation")),
        "skills": _as_list(raw.get("skills") or raw.get("stack") or raw.get("keywords")),
        "seniority": str(raw.get("seniority") or "").strip().lower(),
        "experience": str(raw.get("experience") or "").strip().lower(),
        "sector": str(raw.get("sector") or "").strip().lower(),
        "mode": mode,
        "country": str(raw.get("country") or country_name or "").strip(),
        "country_name": country_name,
        "country_code": country_code,
        "authorization": str(raw.get("authorization") or "").strip().lower(),
        "location_text": str(raw.get("location_text") or raw.get("location") or "").strip(),
        "remote_only": mode == "remote" or (raw_mode != "unspecified" and _as_bool(raw.get("remote_only"))),
        "posted_within_hours": posted_within_hours,
        "sites": _json_list(raw.get("sites")) or ["linkedin", "indeed"],
        "xray_sites": _json_list(raw.get("xray_sites")),
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_currency": salary_currency,
        "salary_type": salary_type,
        "employment_types": _as_list(raw.get("employment_types") or raw.get("employment_type") or raw.get("work_mode")),
        "exclusions": _as_list(raw.get("exclusions") or raw.get("exclude")),
        "salary_hard_filter": _as_bool(raw.get("salary_hard_filter", raw.get("salary is a hard filter", raw.get("salary_is_hard_filter")))),
        "country_hard_filter": _as_bool(raw.get("country_hard_filter", raw.get("country is a hard filter", raw.get("country_is_hard_filter")))),
        "mode_hard_filter": _as_bool(raw.get("mode_hard_filter", raw.get("mode is a hard filter", raw.get("mode_is_hard_filter")))),
    }
    normalized["title_alternatives"] = list(dict.fromkeys(normalized["title_alternatives"]))
    normalized["aliases"] = list(dict.fromkeys(normalized["aliases"]))
    normalized["curated_synonyms"] = list(dict.fromkeys(normalized["curated_synonyms"]))
    normalized["skills"] = list(dict.fromkeys(normalized["skills"]))
    normalized["employment_types"] = [str(item).strip().lower() for item in normalized["employment_types"] if str(item).strip()]
    normalized["exclusions"] = list(dict.fromkeys(normalized["exclusions"]))
    return normalized


def _query_literal(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    return re.sub(r"[\r\n]+", " ", value).replace("\\", "").replace('"', "").strip()


def compile_search_profile(profile: Mapping[str, Any] | None, *, provider: str = "xray") -> dict[str, Any]:
    p = normalize_search_profile(profile)
    title_terms = [p.get("title") or p.get("role_query") or ""]
    title_terms.extend(p.get("title_alternatives") or [])
    title_terms.extend(p.get("aliases") or [])
    title_terms.extend(p.get("curated_synonyms") or [])
    title_terms = [term for term in title_terms if term]
    skills = [term for term in p.get("skills") or [] if term]
    hard_filters = active_hard_filters(profile)
    query_bits: list[str] = []
    if provider == "xray":
        xray_sites = p.get("xray_sites") or []
        if xray_sites:
            from src.etl.discovery.xray import normalize_xray_sites

            normalized_sites = ["site:" + site for site in normalize_xray_sites(xray_sites)]
            if normalized_sites:
                query_bits.append("(" + " OR ".join(dict.fromkeys(normalized_sites)) + ")" if len(normalized_sites) > 1 else normalized_sites[0])
        quoted_titles = [f'"{_query_literal(term)}"' for term in title_terms if _query_literal(term)]
        if quoted_titles:
            query_bits.append(quoted_titles[0] if len(quoted_titles) == 1 else "(" + " OR ".join(quoted_titles) + ")")
        if skills:
            query_bits.append("(" + " OR ".join(f'"{_query_literal(term)}"' for term in skills[:5] if _query_literal(term)) + ")")
        for field in ("seniority", "experience", "sector", "employment_types"):
            values = p.get(field) or []
            if isinstance(values, str):
                values = [values]
            terms = [str(value).strip() for value in values if str(value).strip()]
            if terms:
                query_bits.append("(" + " OR ".join(f'"{_query_literal(term)}"' for term in terms) + ")")
        if p.get("mode") == "remote":
            query_bits.append('("remote" OR "work from home" OR "work remotely")')
        if p.get("location_text"):
            query_bits.append(f'"{_query_literal(p["location_text"])}"')
        country_term = p.get("country_name") or p.get("country") or p.get("country_code")
        if country_term and str(country_term).strip().lower() not in {"worldwide", "ww"}:
            query_bits.append(f'"{_query_literal(country_term)}"')
        if p.get("authorization"):
            query_bits.append(f'"{_query_literal(p["authorization"])}"')
        exclusions = [f'"{_query_literal(term)}"' for term in p.get("exclusions") or [] if _query_literal(term)]
        if exclusions:
            query_bits.append("-(" + " OR ".join(exclusions) + ")")
    else:
        query_bits.append(str(p.get("role_query") or p.get("title") or "").strip())
        if skills:
            query_bits.extend([str(s).strip() for s in skills[:5] if str(s).strip()])
    return {
        "profile": p,
        "title_terms": title_terms,
        "skills": skills,
        "hard_filters": hard_filters,
        "query_only_fields": [key for key in ("skills", "seniority", "experience", "sector", "employment_types") if p.get(key)],
        "query_version": QUERY_VERSION,
        "search_query": " ".join(part for part in query_bits if part).strip(),
    }


def active_hard_filters(profile: Mapping[str, Any] | None) -> dict[str, bool]:
    raw = dict(profile or {})
    p = normalize_search_profile(raw)
    return {
        "title": bool(str(raw.get("title") or "").strip() or p["title_alternatives"] or p["aliases"] or p["curated_synonyms"]),
        "mode": bool(p.get("remote_only") or (p.get("mode") and p.get("mode_hard_filter"))),
        "country": bool((p.get("country") or p.get("country_code")) and p.get("country_hard_filter")),
        "salary": bool(p.get("salary_hard_filter")),
        "exclusions": bool(p.get("exclusions")),
        "authorization": bool(p.get("authorization")),
    }


def build_profile_filter_summary(profile: Mapping[str, Any] | None) -> dict[str, Any]:
    compiled = compile_search_profile(profile)
    return {
        "title_terms": compiled["title_terms"],
        "skills": compiled["skills"],
        "hard_filters": compiled["hard_filters"],
        "query_only_fields": compiled["query_only_fields"],
        "search_query": compiled["search_query"],
    }


def _title_tokens(value: Any) -> tuple[str, ...]:
    return tuple(token for token in re.split(r"[^\w]+", str(value or "").casefold()) if token)


def _contains_title_phrase(title: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
    if not phrase or len(phrase) > len(title):
        return False
    return any(title[index:index + len(phrase)] == phrase for index in range(len(title) - len(phrase) + 1))


def evaluate_hard_filters(profile: Mapping[str, Any] | None, evidence: Mapping[str, Any] | None) -> tuple[str, str]:
    """Return (status, reason) where status is eligible/exclude/unknown."""
    raw_profile = dict(profile or {})
    p = normalize_search_profile(raw_profile)
    evidence_map = dict(evidence or {})
    unknown: list[str] = []
    # A legacy role_query is a search/scoring term, not an eligibility rule.
    # The profile editor sends an explicit title for new title criteria; older
    # saved searches must keep their pre-GCE-014 behavior when no title filter
    # or approved alternative was configured.
    title_filter_configured = active_hard_filters(raw_profile)["title"]
    title_terms = ([
        p.get("title") or p.get("role_query"),
        *(p.get("title_alternatives") or []),
        *(p.get("aliases") or []),
        *(p.get("curated_synonyms") or []),
    ] if title_filter_configured else [])
    title_terms = [term for term in title_terms if str(term or "").strip()]
    if title_terms:
        title_values: list[str] = []
        for key in ("title", "title_candidates"):
            raw_title = evidence_map.get(key)
            if isinstance(raw_title, (list, tuple, set)):
                title_values.extend(str(value).strip() for value in raw_title if str(value).strip())
            elif raw_title:
                title_values.append(str(raw_title).strip())
        title_identities = [_title_tokens(value) for value in title_values]
        if not title_identities:
            unknown.append("title evidence missing")
        elif any(not identity for identity in title_identities) or len(set(title_identities)) != 1:
            unknown.append("title evidence conflicting or ambiguous")
        else:
            observed_title = title_identities[0]
            accepted_titles = [_title_tokens(term) for term in title_terms]
            if not any(_contains_title_phrase(observed_title, term) for term in accepted_titles):
                return "exclude", f"title mismatch: profile={title_terms[0]} evidence={title_values[0]}"

    raw_modes = [evidence_map.get(key) for key in ("mode", "work_mode") if evidence_map.get(key)]
    modes = {_normalize_mode(value) for value in raw_modes}
    required_mode = "remote" if p.get("remote_only") else p.get("mode") if p.get("mode_hard_filter") else ""
    if required_mode:
        if required_mode not in {"remote", "onsite", "hybrid"}:
            unknown.append("profile mode is unsupported")
        elif len(modes) != 1 or not modes.issubset({"remote", "onsite", "hybrid"}):
            unknown.append("mode evidence missing")
        elif next(iter(modes)) != required_mode:
            return "exclude", f"mode mismatch: profile={required_mode}, evidence={next(iter(modes))}"

    if (p.get("country") or p.get("country_code")) and p.get("country_hard_filter"):
        values: list[Any] = []
        for key in ("country", "country_name", "country_code", "country_candidates"):
            raw_country = evidence_map.get(key)
            if isinstance(raw_country, (list, tuple, set)):
                values.extend(raw_country)
            elif raw_country:
                values.append(raw_country)
        identities = [_country_identity(value) for value in values if str(value or "").strip()]
        countries = set(identities)
        if not identities:
            unknown.append("country evidence missing")
        elif "" in countries or len(countries) != 1:
            unknown.append("country evidence conflicting or ambiguous")
        else:
            wanted = _country_identity(p.get("country_code") or p.get("country") or p.get("country_name"))
            actual = next(iter(countries))
            if not wanted:
                unknown.append("profile country is not normalized")
            elif actual != wanted:
                return "exclude", f"country mismatch: profile={p.get('country_code') or p.get('country')} evidence={actual}"

    if p.get("salary_hard_filter"):
        salary = evidence_map.get("salary") if isinstance(evidence_map.get("salary"), Mapping) else {}
        candidate_min = _as_number(salary.get("minimum", salary.get("amount")))
        candidate_max = _as_number(salary.get("maximum", salary.get("amount")))
        salary_type = str(evidence_map.get("salary_type") or evidence_map.get("salaryType") or salary.get("type") or "").strip().lower()
        candidate_currency = str(evidence_map.get("salary_currency") or salary.get("currency") or "").strip().upper()
        wanted_currency = str(p.get("salary_currency") or "").strip().upper()
        if not salary and not salary_type:
            unknown.append("salary evidence missing")
        else:
            floor = _as_number(p.get("salary_min")) or None
            ceiling = _as_number(p.get("salary_max")) or None
            if wanted_currency and candidate_currency and candidate_currency != wanted_currency:
                unknown.append(f"salary currency conflict: profile={wanted_currency} evidence={candidate_currency}")
            elif wanted_currency and not candidate_currency and (floor is not None or ceiling is not None):
                unknown.append("salary currency evidence missing")
            else:
                if floor is not None:
                    if candidate_max is not None and candidate_max < floor:
                        return "exclude", "salary below minimum"
                    if candidate_min is None or candidate_min < floor:
                        unknown.append("salary lower-bound evidence incomplete")
                if ceiling is not None:
                    if candidate_min is not None and candidate_min > ceiling:
                        return "exclude", "salary above maximum"
                    if candidate_max is None or candidate_max > ceiling:
                        unknown.append("salary upper-bound evidence incomplete")
            if p.get("salary_type"):
                if not salary_type:
                    unknown.append("salary type evidence missing")
                elif salary_type != p["salary_type"]:
                    return "exclude", "salary type mismatch"

    authorization = str(p.get("authorization") or "").strip().lower()
    if authorization:
        observed_authorization = str(evidence_map.get("authorization") or "").strip().lower()
        if not observed_authorization:
            unknown.append("work authorization evidence missing")
        elif observed_authorization != authorization:
            return "exclude", f"work authorization mismatch: profile={authorization} evidence={observed_authorization}"

    exclusions = [str(item).strip().lower() for item in p.get("exclusions") or [] if str(item).strip()]
    if exclusions:
        text = str(evidence_map.get("text") or "").strip().lower()
        for exclusion in exclusions:
            if exclusion in text:
                return "exclude", f"excluded value present: {exclusion}"
        if not text or not evidence_map.get("text_complete"):
            unknown.append("exclusion evidence incomplete")

    if unknown:
        return "unknown", "; ".join(dict.fromkeys(unknown))
    return "eligible", ""


def _as_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _country_identity(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    from src.etl.discovery.catalogs import country_by_code, country_by_name, jobspy_countries

    entry = country_by_code(text.upper()) if len(text) == 2 else country_by_name(text.lower())
    if entry is None:
        entry = next((item for item in jobspy_countries()
                      if item["display"].casefold() == text.casefold()), None)
    return str(entry["code"]).upper() if entry else ""


__all__ = [
    "SEARCH_PROFILE_FIELDS",
    "QUERY_VERSION",
    "normalize_search_profile",
    "compile_search_profile",
    "active_hard_filters",
    "build_profile_filter_summary",
    "evaluate_hard_filters",
    "_query_literal",
]
