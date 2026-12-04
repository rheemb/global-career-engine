"""ATS detection, URL resolution, and structured parsing (Phase 3).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/ats_adapters.py``. It holds the deterministic,
provider-specific helpers used by :mod:`etl.jd_extraction`:

- detecting which ATS (if any) a URL belongs to;
- resolving a custom-domain Ashby embed page to its hosted
  ``jobs.ashbyhq.com/<board>/<id>`` URL using *evidence* found in the page
  (never guessing a board slug from a company name);
- building a Workday CXS JSON URL;
- extracting ``JobPosting`` JSON-LD (including arrays and ``@graph``) and
  allowlisted Ashby ``window.__appData`` embedded data;
- small HTML/text utilities.

Nothing here calls an LLM, a browser, or the network directly. The caller
injects a text fetcher.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlsplit

from bs4 import BeautifulSoup

from src.etl import intake

ASHBY_HOST = "jobs.ashbyhq.com"
_ASHBY_EMBED_RE = re.compile(
    r"""https?://jobs\.ashbyhq\.com/(?P<slug>[A-Za-z0-9][A-Za-z0-9\-]*)(?:/embed|/[0-9a-fA-F\-]{8,}|\?|["'/\s])"""
)


def detect_ats(url: str) -> str | None:
    """Return the ATS provider name for a URL, or ``None``.

    Enforces GCE-004 exact host / dot-delimited subdomain trust.
    """
    from src.etl.url_trust import classify_trusted_ats_host
    trusted = classify_trusted_ats_host(url)
    if trusted:
        return trusted
    identity = intake.ats_identity(url)
    if identity:
        return identity[0]
    return None


def ashby_board_and_id(url: str) -> tuple[str | None, str | None]:
    """Return ``(board_slug, external_job_id)`` for an Ashby URL.

    ``board_slug`` is only returned when it is present in the URL path (a
    hosted URL). Custom-domain pages carry ``ashby_jid`` but no board, so it is
    returned as ``None`` and must be resolved from page evidence.
    """
    parts = urlsplit(str(url or "").strip())
    host = parts.netloc.lower().split(":")[0]
    path_parts = [segment for segment in parts.path.split("/") if segment]
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    jid = query.get("ashby_jid") or None
    from src.etl.url_trust import classify_trusted_ats_host
    if classify_trusted_ats_host(url) == 'ashby' and path_parts:
        board = path_parts[0]
        if len(path_parts) >= 2 and path_parts[1] != "embed":
            return board, path_parts[1]
        return board, jid
    return None, jid


def ashby_slug_from_evidence(page_html: str) -> str | None:
    """Extract the Ashby board slug from page evidence, or ``None``.

    Evidence sources (in order): ``window.__ashbyBaseJobBoardUrl``, an
    ``ashby_embed`` script ``src``, or an iframe ``src`` pointing at
    ``jobs.ashbyhq.com``. Never derived from the company name.
    """
    html = page_html or ""
    patterns = (
        re.compile(
            r"""__ashbyBaseJobBoardUrl\s*=\s*["']https?://jobs\.ashbyhq\.com/(?P<slug>[A-Za-z0-9][A-Za-z0-9\-]*)/?["']"""
        ),
        re.compile(
            r"""["']https?://jobs\.ashbyhq\.com/(?P<slug>[A-Za-z0-9][A-Za-z0-9\-]*)/embed\b"""
        ),
        re.compile(
            r"""<iframe[^>]+src=["']https?://jobs\.ashbyhq\.com/(?P<slug>[A-Za-z0-9][A-Za-z0-9\-]*)/"""
        ),
        _ASHBY_EMBED_RE,
    )
    for pattern in patterns:
        match = pattern.search(html)
        if match:
            slug = match.group("slug").strip()
            if slug and slug.lower() not in {"embed", "jobs"}:
                return slug
    return None


def resolve_ashby_hosted_url(url: str, page_html: str) -> str | None:
    """Return the hosted Ashby job URL for a custom-domain embed, or ``None``.

    Requires both an ``ashby_jid`` and page evidence for the board slug.
    """
    _board, jid = ashby_board_and_id(url)
    if not jid:
        return None
    slug = ashby_slug_from_evidence(page_html)
    if not slug:
        return None
    return f"https://{ASHBY_HOST}/{slug}/{jid}"


def workday_cxs_url(url: str) -> str:
    """Convert a Workday job URL to its CXS JSON endpoint (reused helper)."""
    parsed = urlsplit(str(url or "").strip())
    parts = [part for part in parsed.path.split("/") if part]
    site = parts[1] if len(parts) > 2 and re.match(r"^[a-z]{2}-", parts[0], re.I) else parts[0]
    job_tail = "/".join(parts[2:] if len(parts) > 2 and parts[1] == site else parts[1:])
    tenant = parsed.netloc.split(".")[0].lower()
    return f"{parsed.scheme}://{parsed.netloc}/wday/cxs/{tenant}/{site}/{job_tail}"


# ---------------------------------------------------------------------------
# Structured parsing
# ---------------------------------------------------------------------------


def iter_jobposting_jsonld(html: str) -> Iterator[dict[str, Any]]:
    """Yield every ``JobPosting`` found in JSON-LD, including ``@graph``."""
    soup = BeautifulSoup(html or "", "html.parser")
    for script in soup.find_all("script", {"type": "application/ld+json"}):
        payload = script.get_text(strip=True)
        if not payload:
            continue
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            continue
        yield from _walk_jobposting(data)


def _walk_jobposting(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, list):
        for item in node:
            yield from _walk_jobposting(item)
        return
    if not isinstance(node, dict):
        return
    node_type = node.get("@type", "")
    types = node_type if isinstance(node_type, list) else [node_type]
    if any(str(entry).lower() == "jobposting" for entry in types):
        yield node
    graph = node.get("@graph")
    if graph is not None:
        yield from _walk_jobposting(graph)


def extract_js_object(html: str, marker: str) -> dict[str, Any] | None:
    """Safely extract a ``marker = { ... }`` JS object literal.

    Uses a balanced-brace scan that respects string literals. This is an
    allowlisted structural parse, not ``eval``.
    """
    index = (html or "").find(marker)
    if index < 0:
        return None
    start = html.find("{", index + len(marker))
    if start < 0:
        return None
    depth = 0
    in_string: str | None = None
    escaped = False
    for position in range(start, len(html)):
        char = html[position]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == in_string:
                in_string = None
            continue
        if char in {'"', "'"}:
            in_string = char
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                candidate = html[start : position + 1]
                try:
                    parsed = json.loads(candidate)
                except (json.JSONDecodeError, TypeError):
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None


def parse_ashby_posting(html: str) -> dict[str, Any] | None:
    """Return normalized posting fields from Ashby ``window.__appData``."""
    app_data = extract_js_object(html or "", "window.__appData")
    if not app_data:
        return None
    posting = app_data.get("posting") or {}
    organization = app_data.get("organization") or {}
    if not isinstance(posting, dict):
        return None
    return {
        "title": posting.get("title") or "",
        "company": organization.get("name") or "",
        "location": posting.get("locationName") or "",
        "description_html": posting.get("descriptionHtml") or "",
        "department": posting.get("departmentName") or "",
        "external_id": posting.get("id") or "",
    }


def organization_name(node: dict[str, Any]) -> str:
    organization = node.get("hiringOrganization") or node.get("organization") or {}
    if isinstance(organization, dict):
        return str(organization.get("name") or "").strip()
    return ""


def jsonld_location(node: dict[str, Any]) -> str:
    location = node.get("jobLocation")
    if isinstance(location, list):
        location = location[0] if location else None
    if not isinstance(location, dict):
        return ""
    address = location.get("address")
    if not isinstance(address, dict):
        return ""
    parts = [address.get("addressLocality"), address.get("addressRegion"), address.get("addressCountry")]
    return ", ".join(str(part) for part in parts if part)


def jsonld_external_id(node: dict[str, Any]) -> str:
    identifier = node.get("identifier")
    if isinstance(identifier, dict):
        return str(identifier.get("value") or "")
    if isinstance(identifier, str):
        return identifier
    return str(node.get("identifier") or "")


# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------


def html_to_text(value: str) -> str:
    """Convert an HTML fragment to normalized, full-length plain text."""
    soup = BeautifulSoup(value or "", "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer", "noscript"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def first_text(soup: BeautifulSoup, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        found = soup.select_one(selector)
        if found:
            text = found.get_text(" ", strip=True)
            if text:
                return text
    return ""


def page_title(soup: BeautifulSoup) -> str:
    return first_text(soup, ("h1", "title"))


def main_content_text(html: str) -> str:
    """Extract the densest main-content text, stripping chrome."""
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    for selector in ("nav", "header", "footer", "[aria-hidden='true']"):
        for tag in soup.select(selector):
            tag.decompose()
    candidate_selectors = (
        "[data-automation-id='jobPostingDescription']",
        "article",
        "main",
        "[role='main']",
        "[class*='job-description']",
        "[class*='jobDescription']",
    )
    best = ""
    for selector in candidate_selectors:
        for node in soup.select(selector):
            text = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
            if len(text) > len(best):
                best = text
    if len(best) >= 200:
        return best
    body = soup.body or soup
    fallback = re.sub(r"\s+", " ", body.get_text(" ", strip=True)).strip()
    return fallback if len(fallback) > len(best) else best
