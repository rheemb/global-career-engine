"""JobSpy board + country catalogs (stage-1 §3.2, plan doc 04 §1.2).

Derived from the vendored scraper's ``Country`` enum — never hardcoded — so a
vendored-snapshot update automatically extends the market list. Pure data:
importing this module performs no I/O; the vendor import is deferred into the
function because the vendored package ``__init__`` pulls in heavier modules
(the adapter imports ``scrape_jobs`` lazily for the same reason).

Entry shape::

    {"name": "usa", "display": "United States", "code": "US",
     "indeed": "www", "glassdoor": "www.glassdoor.com"}

``name`` is JobSpy's canonical lowercase name (feeds ``JobBoardSearchRequest.
country_name`` and ``Country.from_string``); ``code`` is the display/UI code
(``US``/``GB``/``IN``...; ``WW`` for worldwide); ``indeed`` is the Indeed
subdomain (the ``country_indeed`` value the adapter passes through);
``glassdoor`` is the full Glassdoor domain where the market has one, else "".
"""

from __future__ import annotations

from typing import Any

# The 8 boards in the vendored snapshot (stage-1 §3.2; 01-provider-research §1).
BOARDS: tuple[str, ...] = (
    "linkedin",
    "indeed",
    "glassdoor",
    "google",
    "ziprecruiter",
    "bayt",
    "naukri",
    "bdjobs",
)

# Internal enum members that are not user-selectable markets.
_INTERNAL_MEMBERS = {"US_CANADA"}

# Enum names whose value[0] first alias is not the operator-facing display name.
_DISPLAY_OVERRIDES = {"USA": "United States", "UK": "United Kingdom"}


def jobspy_boards() -> tuple[str, ...]:
    """The board keys valid for ``JobBoardSearchRequest.sites``."""
    return BOARDS


def _display_for(member: Any) -> str:
    if member.name in _DISPLAY_OVERRIDES:
        return _DISPLAY_OVERRIDES[member.name]
    first_alias = str(member.value[0]).split(",")[0].strip()
    return first_alias.title() if first_alias else member.name.title()


def _country_entry(member: Any) -> dict[str, str]:
    value = member.value
    raw_sub = str(value[1])
    subdomain, _, api_code = raw_sub.partition(":")
    code = (api_code or subdomain).upper()
    if member.name == "WORLDWIDE":
        code = "WW"
    try:
        glassdoor = str(member.glassdoor_domain_value)
    except Exception:  # noqa: BLE001 - enum raises for markets without a Glassdoor tld
        glassdoor = ""
    return {
        "name": str(value[0]).split(",")[0].strip(),
        "display": _display_for(member),
        "code": code,
        "indeed": subdomain,
        "glassdoor": glassdoor,
    }


def jobspy_countries() -> list[dict[str, str]]:
    """All JobSpy-supported markets, Worldwide first, then enum order."""
    from src.etl.vendor.jobspy.model import Country  # deferred: package __init__ is heavy

    entries = [_country_entry(member) for member in Country if member.name not in _INTERNAL_MEMBERS]
    entries.sort(key=lambda entry: (entry["code"] != "WW", entry["display"].lower()))
    return entries


def country_by_code(code: str) -> dict[str, str] | None:
    """Lookup helper for profile building (``US``/``GB``/``WW``...)."""
    wanted = str(code or "").strip().upper()
    for entry in jobspy_countries():
        if entry["code"] == wanted:
            return entry
    return None


def country_by_name(name: str) -> dict[str, str] | None:
    """Lookup by JobSpy's canonical lowercase name (``usa``/``india``...)."""
    wanted = str(name or "").strip().lower()
    for entry in jobspy_countries():
        if entry["name"] == wanted:
            return entry
    return None


__all__ = ["BOARDS", "jobspy_boards", "jobspy_countries", "country_by_code", "country_by_name"]
