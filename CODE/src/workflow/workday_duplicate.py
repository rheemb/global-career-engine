"""Workday duplicate check: is this requisition already in My Applications?

Pure functions only. The caller supplies the My Applications page text; this
module never opens a browser, never logs in, and never decides on missing data.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse, unquote

from src.etl.url_trust import is_trusted_ats_url

# Workday job URLs end in the requisition (``_R-<digits>`` or ``_<digits>``),
# optionally followed by ``-<n>`` (a repost suffix that is not part of the
# requisition identity).
_REQUISITION_TAIL = re.compile(r"_((?:JR-?|R-)?\d+)(?:-\d+)?$", re.IGNORECASE)
_WORKDAY_HOST_SUFFIX = ".myworkdayjobs.com"


def workday_posting_identity(url: str) -> tuple[str, str, str, str, str] | None:
    """Exact posting identity with bounded locale/location presentation aliases.

    Preserve the whole job slug, site and optional location. Only an optional
    locale, case, percent encoding and the importer's stripped location commas
    are presentation differences; a requisition substring never grants ownership.
    """
    try:
        parsed=urlparse(str(url or ''))
        if (parsed.scheme != 'https' or not is_trusted_ats_url(url, 'workday')
                or not (parsed.hostname or '').endswith(_WORKDAY_HOST_SUFFIX)):
            return None
        if re.search(r'%2f|%5c|%2e',parsed.path,re.I):
            return None
        path=unquote(parsed.path)
        if '\\' in path or re.search(r'%2f|%5c|%2e',path,re.I):
            return None
        parts=path.strip('/').split('/')
        if any(p in {'','.','..'} for p in parts):
            return None
        indices=[i for i,p in enumerate(parts) if p.casefold()=='job']
        if len(indices)!=1:
            return None
        at=indices[0]
        prefix=parts[:at]
        if len(prefix)==2 and re.fullmatch(r'[a-z]{2}-[a-z]{2}',prefix[0],re.I):
            site=prefix[1]
        elif len(prefix)==1:
            site=prefix[0]
        else:
            return None
        tail=parts[at+1:]
        stage=''
        if any(p.casefold()=='apply' for p in tail):
            apply_at=next(i for i,p in enumerate(tail) if p.casefold()=='apply')
            suffix=tail[apply_at:]
            if len(suffix)>2 or (len(suffix)==2 and suffix[1].casefold() not in {
                    'applymanually','myinformation','myexperience','applicationquestions',
                    'voluntarydisclosures','selfidentification','review'}):
                return None
            stage='/'.join(suffix).casefold()
            tail=tail[:apply_at]
        if len(tail) not in {1,2} or not tail[-1]:
            return None
        location=tail[0].replace(',','').casefold() if len(tail)==2 else ''
        return parsed.netloc.casefold(),site.casefold(),tail[-1].casefold(),location,stage
    except (ValueError,TypeError):
        return None


def same_workday_posting(expected_url: str, actual_url: str) -> bool:
    expected,actual=workday_posting_identity(expected_url),workday_posting_identity(actual_url)
    return bool(expected and actual and expected[:3]==actual[:3]
                and (not expected[3] or not actual[3] or expected[3]==actual[3]))


def workday_application_matches(expected_url: str, observed_url: str) -> bool:
    observed = workday_posting_identity(observed_url)
    return bool(observed and observed[4].startswith('apply')
                and same_workday_posting(expected_url, observed_url))


@dataclass(frozen=True)
class ApplicationCheck:
    action: str  # resume_draft | new_application | submitted | unknown | auth_required | not_applicable
    requisition: str = ''
    reason: str = ''
    authenticated: bool = False
    resume_url: str = ''


def _normalized_requisition(value: str) -> str:
    match = re.fullmatch(r'(JR-?|R-?)?0*(\d+)(?:-\d+)?', str(value or '').strip(), re.I)
    if not match:
        return ''
    number = match[2].lstrip('0') or '0'
    prefix = 'JR' if (match[1] or '').upper().startswith('JR') else ('R-' if match[1] else '')
    return prefix + number


def assess_applications(url: str, snapshot: dict) -> ApplicationCheck:
    """Decide from target-row evidence, never page-wide status substrings."""
    if not my_applications_url(url):
        return ApplicationCheck('not_applicable')
    req = requisition_id(url)
    authenticated = snapshot.get('authenticated') is True
    if not authenticated:
        return ApplicationCheck('auth_required', req, 'authenticated My Applications evidence is required')
    if snapshot.get('ready') is False:
        return ApplicationCheck('unknown', req, 'applications view is still loading or unstable', True)
    if not req:
        return ApplicationCheck('unknown', reason='target requisition could not be established', authenticated=True)
    matching = [row for row in snapshot.get('rows', [])
                if _normalized_requisition(row.get('requisition_id', '')) == _normalized_requisition(req)]
    if len(matching) > 1:
        return ApplicationCheck('unknown', req, 'multiple target application rows require review', True)
    if matching:
        status = re.sub(r'[^a-z]', '', str(matching[0].get('status') or '').lower())
        if status in {'notsubmitted', 'draft', 'draftapplication'}:
            return ApplicationCheck('resume_draft', req, 'target row is an existing Not Submitted draft', True)
        if status in {'submitted', 'applicationreceived', 'underreview', 'interview', 'inactive', 'withdrawn', 'notselected'}:
            return ApplicationCheck('submitted', req, 'target row is already submitted or closed', True)
        return ApplicationCheck('unknown', req, 'target application status is not unambiguously a draft', True)
    if snapshot.get('complete') is True:
        return ApplicationCheck('new_application', req, 'complete authenticated view does not list target', True)
    return ApplicationCheck('unknown', req, 'target absence is inconclusive in an incomplete applications view', True)


def requisition_id(url: str) -> str:
    """Return the requisition ID from a Workday job URL, or ''.

    ``R-102384`` style IDs keep their prefix; plain numeric IDs (``4964442``)
    are returned as digits.
    """
    path = urlparse(str(url or "")).path.rstrip("/")
    path = re.sub(r'/apply(?:/applymanually)?$', '', path, flags=re.I)
    match = _REQUISITION_TAIL.search(path)
    if not match:
        return ""
    token = match.group(1)
    return token.upper() if token.upper().startswith(("R-", "JR")) else token


def my_applications_url(url: str) -> str:
    """Return the tenant's My Applications page (``.../userHome``) for a job URL.

    The page sits at the tenant's site root: ``/<locale>/<site>/userHome`` or
    ``/<site>/userHome`` when the URL has no locale segment. Non-Workday URLs
    and URLs without a ``job`` segment yield ''.
    """
    parsed = urlparse(str(url or ""))
    host = (parsed.netloc or "").lower()
    if not host.endswith(_WORKDAY_HOST_SUFFIX):
        return ""
    segments = [part for part in parsed.path.split("/") if part]
    if segments and segments[-1].lower() == "userhome":
        return f"https://{host}/{'/'.join(segments)}"
    if "job" not in segments:
        return ""
    prefix = segments[: segments.index("job")]
    if not prefix:
        return ""
    return f"https://{host}/{'/'.join(prefix)}/userHome"


def find_existing_application(url: str, page_text: str) -> str:
    """Return the requisition ID if My Applications text lists this job, else ''.

    Leading zeros are ignored on both sides (``R-3161`` matches ``R-003161``) and
    the number must be a whole token, so ``R-13161`` never matches ``R-3161``.
    An unknown requisition (no ID in the URL) yields '' and makes no decision.
    """
    req = requisition_id(url)
    if not req or not page_text:
        return ""
    if req.upper().startswith('JR'):
        digits = req[2:].lstrip('-0') or '0'
        pattern = re.compile(rf"(?<![A-Za-z0-9])JR-?0*{re.escape(digits)}(?!\d)", re.IGNORECASE)
    elif req.upper().startswith("R-"):
        digits = req[2:].lstrip("0") or "0"
        pattern = re.compile(rf"(?<![A-Za-z0-9])R-?0*{re.escape(digits)}(?!\d)", re.IGNORECASE)
    else:
        digits = req.lstrip("0") or "0"
        pattern = re.compile(rf"(?<![A-Za-z0-9])0*{re.escape(digits)}(?!\d)")
    return req if pattern.search(page_text) else ""


def verified_draft_entry_url(target_url: str, evidence: dict) -> str:
    """Permit a changed posting slug only from an owned exact-draft Continue."""
    actual=str(evidence.get('draft_entry_url') or '')
    target,entry=workday_posting_identity(target_url),workday_posting_identity(actual)
    if (evidence.get('entry_verified') is not True or not target or not entry
            or target[:2]!=entry[:2]
            or not _normalized_requisition(requisition_id(target_url))
            or _normalized_requisition(requisition_id(target_url))!=_normalized_requisition(requisition_id(actual))):
        return ''
    return actual
