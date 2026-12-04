"""Validated JD extraction service (Phase 3).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/jd_extraction.py``. One deterministic entry
point, :func:`extract_jd`, turns a job URL into a
:class:`workflow.domain.JDExtractionResult`. It:

- validates the URL and every redirect hop against private/loopback hosts;
- detects the ATS and resolves custom-domain Ashby embeds to their hosted
  ``jobs.ashbyhq.com/<board>/<id>`` URL using evidence in the page (never
  guessing a board slug);
- parses matching JSON-LD (arrays and ``@graph``), allowlisted Ashby embedded
  data, or Workday CXS JSON before falling back to main page content;
- preserves the full extracted text (no 2k/3k truncation);
- rejects landing pages / navigation noise instead of inventing a JD;
- records every attempt as a diagnostic;
- optionally uses a bounded browser fallback.

No LLM is ever used to produce or repair content.
"""

from __future__ import annotations

from src.etl.content_boundary import SourceRole, as_data, label_untrusted

import hashlib
import html
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from src.etl.ats_adapters import (
    ashby_board_and_id,
    detect_ats,
    html_to_text,
    iter_jobposting_jsonld,
    jsonld_external_id,
    jsonld_location,
    main_content_text,
    organization_name,
    page_title,
    parse_ashby_posting,
    resolve_ashby_hosted_url,
    workday_cxs_url,
)
from src.workflow.domain import (
    JDExtractionContent,
    JDExtractionDiagnostic,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
)

FetchText = Callable[[str], str]

_JOB_SIGNAL_TERMS = (
    "responsibilities",
    "requirements",
    "qualifications",
    "what you'll do",
    "what you will do",
    "what you'll bring",
    "preferred",
    "about the role",
    "experience",
    "skills",
    "you will",
    "you'll",
    "familiarity",
    "proficiency",
    "proficient",
)

_LANDING_HINTS = (
    "explore open roles",
    "view all jobs",
    "all open positions",
    "open roles at",
    "browse jobs",
    "see all openings",
    "search jobs",
    "job board",
    "filter by",
    "we're hiring",
)

_PLACEHOLDER_HINTS = (
    "enable javascript",
    "you need to enable javascript",
    "javascript to run this app",
)

# Deterministic bot-challenge markers. Any one of these is conclusive evidence
# that the fetched body is an anti-bot interstitial, not a job description.
_BOT_CHALLENGE_MARKERS = (
    "cf-chl-bypass",
    "cf-chl-widget",
    "cf_chl_opt",
    "__cf_chl",
    "cf-browser-verification",
    "bot_challenge_detected",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "attention required! | cloudflare",
    "ddos protection by cloudflare",
    "you have been blocked",
    "error 1020",
    "error 1015",
    "verify you are human",
    "just a moment...",
)

# Weaker single words that only indicate a challenge when co-occurring with an
# unambiguous challenge term, to avoid blocking legitimate pages that merely
# reference Cloudflare as a provider.
_BOT_CHALLENGE_COMBOS = (
    ("cloudflare", "challenge"),
    ("cloudflare", "ray id"),
    ("cloudflare", "captcha"),
    ("cloudflare", "blocked"),
    ("captcha", "verify"),
)


class BotChallengeError(RuntimeError):
    """Raised by a fetcher when the transport returns an anti-bot block."""

    def __init__(self, *, status_code: int | None = None, reason: str = "") -> None:
        self.status_code = status_code
        self.reason = reason or "bot challenge detected"
        super().__init__(self.reason)


def looks_like_bot_challenge(text: str) -> str:
    """Return a reason when ``text`` is a bot-challenge/interstitial page, else ''."""
    lower = (text or "").lower()
    if not lower:
        return ""
    for marker in _BOT_CHALLENGE_MARKERS:
        if marker in lower:
            return f"bot challenge detected: {marker}"
    for first, second in _BOT_CHALLENGE_COMBOS:
        if first in lower and second in lower:
            return f"bot challenge detected: {first}/{second}"
    return ""


def _http_status_from_exception(exc: BaseException) -> int | None:
    if isinstance(exc, BotChallengeError) and exc.status_code is not None:
        return int(exc.status_code)
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    return None


@dataclass(frozen=True)
class ExtractionOptions:
    allow_browser: bool = True
    max_browser_attempts: int = 1
    min_content_chars: int = 200
    http_timeout: float = 25.0
    max_redirects: int = 5
    browser_timeout_ms: int = 30000
    browser_max_frames: int = 4


@dataclass
class _Parsed:
    title: str = ""
    company: str = ""
    location: str = ""
    plain_text: str = ""
    method: JDExtractionMethod = JDExtractionMethod.HTML
    external_id: str = ""
    structured: bool = False


# ---------------------------------------------------------------------------
# URL safety and transport
# ---------------------------------------------------------------------------

_PRIVATE_HOST_PATTERNS = (
    r"^127\.",
    r"^10\.",
    r"^192\.168\.",
    r"^172\.(1[6-9]|2\d|3[01])\.",
    r"^169\.254\.",
    r"^0\.0\.0\.0$",
    r"^::1$",
    r"^::$",
    r"^fc[0-9a-f]{2}:",
    r"^fe80:",
)


def is_safe_public_url(url: str) -> bool:
    """Reject non-http(s), single-label, and private/loopback hosts."""
    from src.etl.url_trust import validate_public_url
    return validate_public_url(url) is not None


def default_http_fetcher(url: str, *, timeout: float | None = None, max_redirects: int | None = None) -> str:
    """Fetch text over HTTP, validating every redirect hop, without following
    redirects blindly (bounded hops, private-host guard on each hop)."""
    import requests
    from src.etl.url_trust import validate_redirect_hop, public_addresses

    timeout = timeout if timeout is not None else 25.0
    max_redirects = max_redirects if max_redirects is not None else 5
    headers = {"User-Agent": "Mozilla/5.0 (compatible; LayoffPilot/1.0)"}
    current = url
    from src.etl.browser_egress import pinned_browser_proxy
    # The HTTP transport also connects via the pinned proxy. A DNS pre-check
    # followed by a second hostname resolution would permit DNS rebinding.
    with pinned_browser_proxy() as proxy, requests.Session() as session:
        session.trust_env = False
        session.proxies.update({"http": proxy["server"], "https": proxy["server"]})
        for _ in range(max_redirects + 1):
            if not is_safe_public_url(current):
                raise ValueError(f"blocked or invalid hop: {current}")
            public_addresses(current)
            response = session.get(current, timeout=timeout, headers=headers, allow_redirects=False)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location:
                    response.raise_for_status()
                    return response.text
                target = validate_redirect_hop(current, location)
                if not target:
                    raise ValueError('blocked or invalid redirect hop')
                current = target
                continue
            if response.status_code in {401, 403}:
                raise BotChallengeError(
                    status_code=response.status_code,
                    reason=f"http {response.status_code} blocked",
                )
            response.raise_for_status()
            return response.text
    raise ValueError("too many redirects")


def browser_observation(url: str, *, timeout_ms: int = 30000, max_frames: int = 4,
                        greenhouse_form: bool = False) -> dict:
    """Read a bounded browser observation using the connection-pinning proxy."""
    from src.paths import BROWSER_ROOT
    from src.etl.url_trust import validate_public_url
    # Shared trust contract gates the initial URL before any browser launches.
    if validate_public_url(url) is None:
        return {"error": "unsafe_posting_url"}
    script = BROWSER_ROOT / "fetch-jd.mjs"
    if not script.exists():
        return {"error": "browser_script_unavailable"}
    node_bin = os.environ.get("GCE_NODE_BIN", "node")
    from src.etl.browser_egress import pinned_browser_proxy
    # Chromium must use the loopback proxy: it resolves and validates every
    # outbound target and connects to the exact approved IP address.
    mode = ["--greenhouse-form"] if greenhouse_form else []
    with pinned_browser_proxy() as proxy:
        child_env = os.environ.copy()
        child_env["GCE_FETCH_PROXY"] = json.dumps(proxy)
        process = subprocess.run(
            [node_bin, str(script), url, f"--timeout={int(timeout_ms)}", f"--max-frames={int(max_frames)}", "--headless", *mode],
            capture_output=True,
            text=True,
            encoding="utf-8",  # node emits UTF-8
            errors="replace",
            timeout=(timeout_ms / 1000.0) + 20.0,
            cwd=str(script.parent),
            env=child_env,
        )
    stdout = (process.stdout or "").strip()
    if not stdout:
        return {"error": "browser_produced_no_observation"}
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return {"error": "invalid_browser_observation"}
    return data if isinstance(data, dict) else {"error": "invalid_browser_observation"}


def default_browser_fetcher(url: str, *, timeout_ms: int = 30000, max_frames: int = 4) -> str:
    """Run bounded browser JD extraction and return its body text."""
    data = browser_observation(url, timeout_ms=timeout_ms, max_frames=max_frames)
    if data.get("error"):
        return ""
    body = str(data.get("body") or "")
    title = str(data.get("title") or "").strip()
    if title:
        return f"<html><head><title>{html.escape(title)}</title></head><body><main>{html.escape(body)}</main></body></html>"
    return body


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def extract_jd(
    url: str,
    *,
    fetcher: FetchText | None = None,
    browser_fetcher: FetchText | None = None,
    options: ExtractionOptions | None = None,
) -> JDExtractionResult:
    options = options or ExtractionOptions()
    fetch = fetcher or default_http_fetcher
    original = str(url or "").strip()
    source_original = original or "unknown"
    diagnostics: list[JDExtractionDiagnostic] = []

    if not is_safe_public_url(original):
        diagnostics.append(
            _diag(1, JDExtractionMethod.HTML, reason="unsafe or invalid url", retryable=False)
        )
        return _build(
            source_original, original, None, None, None,
            JDExtractionStatus.BLOCKED, JDExtractionMethod.HTML, _Parsed(), 0.0, diagnostics, "",
        )

    ats = detect_ats(original)
    board_slug: str | None = None
    external_id: str | None = None
    resolved_url = original

    if ats == "ashby":
        board_slug, external_id = ashby_board_and_id(original)
        if not board_slug:
            page, page_blocked = _fetch_text(fetch, original, diagnostics, attempt=1, method=JDExtractionMethod.HTML)
            if page_blocked:
                return _build(
                    source_original, resolved_url, ats, board_slug, external_id,
                    JDExtractionStatus.BLOCKED, _method_for(ats), _Parsed(), 0.0, diagnostics, "",
                )
            hosted = resolve_ashby_hosted_url(original, page)
            if hosted:
                resolved_url = hosted
                hosted_board, hosted_id = ashby_board_and_id(hosted)
                board_slug = hosted_board or board_slug
                external_id = hosted_id or external_id
    elif ats == "workday":
        resolved_url = workday_cxs_url(original)

    text, blocked_reason = _fetch_text(
        fetch, resolved_url, diagnostics, attempt=len(diagnostics) + 1, method=_method_for(ats)
    )
    if blocked_reason and blocked_reason.startswith("http 4"):
        # An explicit HTTP auth/permission block (401/403) is terminal: the site
        # refuses this client outright, and no render path changes that.
        return _build(
            source_original, resolved_url, ats, board_slug, external_id,
            JDExtractionStatus.BLOCKED, _method_for(ats), _Parsed(), 0.0, diagnostics, "",
        )
    if blocked_reason:
        # Bot-challenge interstitial on the plain-HTTP path: the served page is
        # JavaScript-gated, not absent. A real Chromium render frequently passes
        # the check, so fall through to the browser attempt below instead of
        # blocking outright. If the browser also returns a challenge (or nothing
        # usable), the BLOCKED status is preserved below. Never parse the block
        # page itself.
        parsed = _Parsed()
        status, confidence = JDExtractionStatus.FAILED, 0.0
    else:
        parsed = _parse(ats, resolved_url, text, fallback_title="")
        external_id = external_id or (parsed.external_id or None)
        status, confidence, reason = validate_parsed(parsed, options)
        if reason:
            diagnostics.append(
                _diag(len(diagnostics) + 1, parsed.method, reason=reason, retryable=status in {JDExtractionStatus.FAILED, JDExtractionStatus.NOT_FOUND})
            )

    method = parsed.method
    used_browser = False
    browser_eligible = status in {JDExtractionStatus.NOT_FOUND, JDExtractionStatus.FAILED, JDExtractionStatus.BLOCKED}
    if browser_eligible and browser_fetcher is not None and options.allow_browser:
        for _attempt in range(max(0, options.max_browser_attempts)):
            browser_text = _fetch_browser(browser_fetcher, resolved_url, diagnostics)
            if not browser_text:
                break
            browser_challenge = looks_like_bot_challenge(browser_text)
            if browser_challenge:
                diagnostics.append(
                    _diag(len(diagnostics) + 1, JDExtractionMethod.BROWSER, reason=browser_challenge, retryable=False)
                )
                break
            browser_parsed = _parse(ats, resolved_url, browser_text, fallback_title=parsed.title)
            browser_status, browser_confidence, browser_reason = validate_parsed(browser_parsed, options)
            if browser_reason:
                diagnostics.append(
                    _diag(len(diagnostics) + 1, JDExtractionMethod.BROWSER, reason=browser_reason, retryable=False)
                )
            if _usable(browser_status) and _rank(browser_status) <= _rank(status):
                parsed, status, confidence = browser_parsed, browser_status, browser_confidence
                used_browser = True
                method = JDExtractionMethod.BROWSER
                break
    if used_browser:
        method = JDExtractionMethod.BROWSER
    elif status in {JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL}:
        method = parsed.method
    elif blocked_reason:
        # Browser could not beat the block either: keep the honest BLOCKED
        # status (never the intermediate FAILED) with the original diagnostics.
        return _build(
            source_original, resolved_url, ats, board_slug, external_id,
            JDExtractionStatus.BLOCKED, _method_for(ats), _Parsed(), 0.0, diagnostics, "",
        )

    if status in {JDExtractionStatus.NOT_FOUND, JDExtractionStatus.FAILED}:
        diagnostics.append(
            _diag(
                len(diagnostics) + 1,
                method,
                reason="Unable to extract a usable job description from this URL.",
                retryable=False,
            )
        )
    content_text = parsed.plain_text if status in {JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL} else ""
    return _build(
        source_original, resolved_url, ats, board_slug, external_id,
        status, method, parsed, confidence, diagnostics, content_text,
    )


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _parse(ats: str | None, resolved_url: str, text: str, *, fallback_title: str = "") -> _Parsed:
    # The fetched page is untrusted data (GCE-026): label its role and read it
    # only as data. The text is unchanged, so parsing behaves exactly as before.
    text = as_data(label_untrusted(SourceRole.JOB_DESCRIPTION, text))
    if not text:
        return _Parsed(title=fallback_title, method=_method_for(ats))
    for node in iter_jobposting_jsonld(text):
        title = str(node.get("title") or "")
        description = html_to_text(str(node.get("description") or ""))
        if title or description:
            return _Parsed(
                title=title or fallback_title,
                company=organization_name(node),
                location=jsonld_location(node),
                plain_text=description,
                method=JDExtractionMethod.JSON_LD,
                external_id=jsonld_external_id(node),
                structured=True,
            )
    if ats == "ashby":
        posting = parse_ashby_posting(text)
        if posting and (posting.get("title") or posting.get("description_html")):
            return _Parsed(
                title=str(posting.get("title") or "") or fallback_title,
                company=str(posting.get("company") or ""),
                location=str(posting.get("location") or ""),
                plain_text=html_to_text(str(posting.get("description_html") or "")),
                method=JDExtractionMethod.EMBEDDED_DATA,
                external_id=str(posting.get("external_id") or ""),
                structured=True,
            )
    if ats == "workday":
        workday = _parse_workday(text, fallback_title)
        if workday is not None:
            return workday
    soup = BeautifulSoup(text, "html.parser")
    title = page_title(soup) or fallback_title
    company = _company_from_html(soup, title)
    body = main_content_text(text)
    return _Parsed(title=title, company=company, location="", plain_text=body, method=JDExtractionMethod.HTML)


def _company_from_html(soup: BeautifulSoup, title: str) -> str:
    for selector in (
        ('meta[property="og:site_name"]', "content"),
        ('meta[name="application-name"]', "content"),
        ('meta[name="author"]', "content"),
    ):
        node = soup.select_one(selector[0])
        value = str(node.get(selector[1]) or "").strip() if node is not None else ""
        if value:
            return value
    normalized = str(title or "").strip()
    if " at " in normalized.lower():
        return re.split(r"\s+at\s+", normalized, maxsplit=1, flags=re.IGNORECASE)[-1].strip()
    for sep in (" - ", " | ", " · "):
        if sep in normalized:
            tail = normalized.rsplit(sep, 1)[-1].strip()
            return re.sub(r"\s+(careers|jobs)$", "", tail, flags=re.IGNORECASE).strip()
    return ""


def _parse_workday(text: str, fallback_title: str) -> _Parsed | None:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    info = data.get("jobPostingInfo") or {}
    if not isinstance(info, dict):
        return None
    title = str(info.get("title") or "") or fallback_title
    description = html_to_text(str(info.get("jobDescription") or ""))
    if not title and not description:
        return None
    company = ""
    organization = data.get("hiringOrganization")
    if isinstance(organization, dict):
        company = str(organization.get("name") or "")
    return _Parsed(
        title=title,
        company=company,
        location=str(info.get("location") or info.get("jobLocation") or ""),
        plain_text=description,
        method=JDExtractionMethod.ATS_API,
        structured=True,
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _job_signal_count(lower_text: str) -> int:
    return sum(1 for term in _JOB_SIGNAL_TERMS if term in lower_text)


def looks_like_landing_page(text: str) -> bool:
    lower = (text or "").lower()
    return any(hint in lower for hint in _LANDING_HINTS)


def validate_parsed(parsed: _Parsed, options: ExtractionOptions) -> tuple[JDExtractionStatus, float, str]:
    text = (parsed.plain_text or "").strip()
    if not text:
        return JDExtractionStatus.FAILED, 0.0, "no content extracted"
    lower = text.lower()
    if any(hint in lower for hint in _PLACEHOLDER_HINTS) and len(text) < 500:
        return JDExtractionStatus.FAILED, 0.1, "page requires JavaScript and returned no job content"
    signals = _job_signal_count(lower)
    length = len(text)
    if parsed.structured and length >= 40:
        return JDExtractionStatus.SUCCESS, 0.9, "structured job content"
    if looks_like_landing_page(lower) and signals < 2:
        return JDExtractionStatus.NOT_FOUND, 0.2, "landing page or navigation noise, not a job description"
    if length >= options.min_content_chars and signals >= 1:
        return JDExtractionStatus.SUCCESS, 0.7, "main content"
    if length >= 60 and signals >= 2:
        return JDExtractionStatus.PARTIAL, 0.5, "short but job-like content"
    return JDExtractionStatus.FAILED, 0.2, "insufficient job content"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _method_for(ats: str | None) -> JDExtractionMethod:
    if ats == "workday":
        return JDExtractionMethod.ATS_API
    return JDExtractionMethod.HTML


def _rank(status: JDExtractionStatus) -> int:
    return {
        JDExtractionStatus.SUCCESS: 0,
        JDExtractionStatus.PARTIAL: 1,
        JDExtractionStatus.NOT_FOUND: 2,
        JDExtractionStatus.FAILED: 3,
        JDExtractionStatus.BLOCKED: 4,
    }[status]


def _usable(status: JDExtractionStatus) -> bool:
    return status in {JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL}


def _diag(attempt: int, method: JDExtractionMethod, *, http_status: int | None = None, duration_ms: int | None = None, reason: str = "", retryable: bool = False) -> JDExtractionDiagnostic:
    return JDExtractionDiagnostic(
        attempt=max(1, attempt),
        method=method,
        http_status=http_status,
        duration_ms=duration_ms,
        reason=reason,
        retryable=retryable,
    )


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _fetch_text(fetch: FetchText, url: str, diagnostics: list[JDExtractionDiagnostic], *, attempt: int, method: JDExtractionMethod) -> tuple[str, str]:
    """Fetch text and return ``(text, blocked_reason)``.

    ``blocked_reason`` is non-empty when the transport returned 401/403 or the
    body is a known bot-challenge interstitial. A blocked fetch is terminal:
    callers must not parse the body or fall back to the browser.
    """
    start = time.monotonic()
    try:
        text = fetch(url)
    except Exception as exc:  # noqa: BLE001 - diagnostics must capture any transport failure
        status = _http_status_from_exception(exc)
        duration = _elapsed_ms(start)
        if status in {401, 403}:
            reason = f"http {status} blocked"
            diagnostics.append(_diag(attempt, method, http_status=status, duration_ms=duration, reason=reason, retryable=False))
            return "", reason
        diagnostics.append(_diag(attempt, method, duration_ms=duration, reason=f"fetch failed: {type(exc).__name__}: {exc}", retryable=True))
        return "", ""
    duration = _elapsed_ms(start)
    if not text:
        diagnostics.append(_diag(attempt, method, duration_ms=duration, reason="empty response", retryable=True))
        return "", ""
    challenge = looks_like_bot_challenge(text)
    if challenge:
        diagnostics.append(_diag(attempt, method, duration_ms=duration, reason=challenge, retryable=False))
        return "", challenge
    diagnostics.append(_diag(attempt, method, duration_ms=duration, reason="ok", retryable=False))
    return text, ""


def _fetch_browser(browser_fetcher: FetchText, url: str, diagnostics: list[JDExtractionDiagnostic]) -> str:
    start = time.monotonic()
    try:
        text = browser_fetcher(url)
    except Exception as exc:  # noqa: BLE001
        diagnostics.append(_diag(len(diagnostics) + 1, JDExtractionMethod.BROWSER, duration_ms=_elapsed_ms(start), reason=f"browser failed: {type(exc).__name__}: {exc}", retryable=True))
        return ""
    if not text:
        diagnostics.append(_diag(len(diagnostics) + 1, JDExtractionMethod.BROWSER, duration_ms=_elapsed_ms(start), reason="browser returned no content", retryable=True))
        return ""
    diagnostics.append(_diag(len(diagnostics) + 1, JDExtractionMethod.BROWSER, duration_ms=_elapsed_ms(start), reason="ok", retryable=False))
    return text


def _build(
    original_url: str,
    resolved_url: str,
    ats: str | None,
    board_slug: str | None,
    external_id: str | None,
    status: JDExtractionStatus,
    method: JDExtractionMethod,
    parsed: _Parsed,
    confidence: float,
    diagnostics: list[JDExtractionDiagnostic],
    content_text: str,
) -> JDExtractionResult:
    source = JDExtractionSource(
        original_url=original_url,
        resolved_url=resolved_url or original_url,
        ats=ats or "",
        board_slug=board_slug or "",
        external_job_id=external_id or "",
    )
    content = JDExtractionContent(
        title=parsed.title,
        company=parsed.company,
        location=parsed.location,
        plain_text=content_text,
    )
    digest = hashlib.sha256(f"{source.resolved_url}\n{content_text}".encode("utf-8")).hexdigest()
    return JDExtractionResult(
        status=status,
        source=source,
        content=content,
        confidence=confidence,
        method=method,
        diagnostics=list(diagnostics),
        source_hash=digest,
    )


__all__ = [
    "ExtractionOptions",
    "FetchText",
    "BotChallengeError",
    "extract_jd",
    "is_safe_public_url",
    "looks_like_bot_challenge",
    "looks_like_landing_page",
    "validate_parsed",
    "default_http_fetcher",
    "default_browser_fetcher",
]
