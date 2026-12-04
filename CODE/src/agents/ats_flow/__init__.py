"""W12 ATS flow adapters — progressive enhancement over the generic loop.

Adapters answer *what is this page* and *which control means what*. They NEVER
supply answer values, never click submit, and never touch the safety spine.
``detect`` keys on the ATS host (already normalized at intake by
``src/etl/ats_adapters.py``); ``page_hints`` requires at least one DOM marker
from the recorded fixtures — if the marker is absent the adapter abstains and
the generic loop runs unchanged (abstain-on-drift, plan 10 §6).

W13 adds the Workday tenant adapter: host detection on ``*.myworkdayjobs.com``,
an evidence classifier for the plan-10-§4 page states (W1–W10), and the
``WorkdayAdapter`` that exposes submit labels / confirmation markers through
the same ``page_hints`` contract. The agent's Workday router consumes
``classify_workday_page`` directly; everything else here stays read-only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol
from urllib.parse import urlparse

from src.etl.url_trust import is_trusted_ats_url


@dataclass(frozen=True)
class AtsHints:
    """What an adapter knows about the current page (read-only facts)."""

    adapter: str
    is_application_form: bool = False
    apply_entry_labels: tuple[str, ...] = field(default_factory=tuple)
    submit_labels: tuple[str, ...] = field(default_factory=tuple)
    confirmation_markers: tuple[str, ...] = field(default_factory=tuple)
    #: Labels the generic loop should treat as informative-only this page.
    skip_field_labels: tuple[str, ...] = field(default_factory=tuple)


class AtsFlowAdapter(Protocol):
    """One adapter per ATS family. Pure functions of URL + page facts."""

    name: str

    def detect(self, url: str) -> bool:
        """True when this URL belongs to this ATS family."""
        ...

    def page_hints(self, page_state: Any, fields: list[Any]) -> AtsHints | None:
        """Hints for the current page, or ``None`` to abstain (drift floor)."""
        ...


def _texts(page_state: Any, fields: list[Any]) -> list[str]:
    headings = [str(h or "") for h in getattr(page_state, "headings", []) or []]
    buttons = [str(b or "") for b in getattr(page_state, "buttons", []) or []]
    labels = [str(f.label or "") for f in fields or []]
    return headings + buttons + labels


def _has_exact_button(page_state: Any, *labels: str) -> bool:
    """Exact case-insensitive button-text match (Lever posting page)."""
    wanted = {label.lower() for label in labels}
    return any(
        str(button or "").strip().lower() in wanted
        for button in (getattr(page_state, "buttons", []) or [])
    )


def _has_marker(texts: list[str], *markers: str) -> bool:
    joined = " ".join(texts).lower()
    return any(marker in joined for marker in markers)


class AshbyAdapter:
    name = "ashby"

    def detect(self, url: str) -> bool:
        return is_trusted_ats_url(url, self.name)

    def page_hints(self, page_state: Any, fields: list[Any]) -> AtsHints | None:
        texts = _texts(page_state, fields)
        # Abstain-on-drift: the recorded-fixture marker must be present.
        if not _has_marker(texts, "submit application", "application form", "apply for this job"):
            return None
        return AtsHints(
            adapter=self.name,
            is_application_form=True,
            apply_entry_labels=("Apply", "Apply for this job"),
            submit_labels=("Submit application",),
            confirmation_markers=(r"application\s+(was\s+)?submitted", r"thank you", r"thanks for applying"),
        )


class LeverAdapter:
    name = "lever"

    def detect(self, url: str) -> bool:
        return is_trusted_ats_url(url, self.name)

    def page_hints(self, page_state: Any, fields: list[Any]) -> AtsHints | None:
        texts = _texts(page_state, fields)
        # G4 session 2 (TRI live, 2026-10-11): the posting page's own entry
        # control IS "Apply for this job" — abstaining without the old
        # marker phrases left the W23d allowEntryApply click dead on every
        # Lever first paint. The entry label itself is now a valid marker.
        # Palantir live (2026-10-11 14:15 walk): some Lever tenants render
        # the entry as a bare "APPLY" button and carry no "apply for this
        # job" anchor at all, so a case-insensitive apply-entry marker is
        # required too — otherwise hints_for abstains and the walker stops
        # NEEDS_INPUT on the posting page instead of entering the form.
        if not _has_marker(texts, "submit application", "apply for this job", "application form") \
                and not _has_exact_button(page_state, "apply", "apply for this job"):
            return None
        return AtsHints(
            adapter=self.name,
            is_application_form=True,
            apply_entry_labels=("Apply", "Apply for this role", "Apply for this job"),
            submit_labels=("Submit application",),
            confirmation_markers=(r"application\s+received", r"thank you"),
        )


class GreenhouseAdapter:
    name = "greenhouse"

    def detect(self, url: str) -> bool:
        return is_trusted_ats_url(url, self.name)

    def page_hints(self, page_state: Any, fields: list[Any]) -> AtsHints | None:
        texts = _texts(page_state, fields)
        if not _has_marker(texts, "submit application", "apply for this job", "application form"):
            return None
        # Greenhouse forms commonly carry file uploads (resume/cover letter) and
        # custom questions; surface those as skip-safe hints so the generic loop
        # never treats an upload control as a free-text field. Abstain-on-drift
        # keeps the marker requirement above as the drift floor.
        has_upload = any(getattr(f, "control", "") == "file_upload" for f in (fields or []))
        has_custom = any("custom" in str(getattr(f, "label", "") or "").lower() for f in (fields or []))
        return AtsHints(
            adapter=self.name,
            is_application_form=True,
            apply_entry_labels=("Apply", "Apply for this job"),
            submit_labels=("Submit Application", "Submit application"),
            confirmation_markers=(r"application\s+submitted", r"thank you", r"we received"),
            skip_field_labels=("resume", "cover letter") if has_upload else (),
        )


# ---------------------------------------------------------------------------
# W13: Workday evidence classification + adapter (plan 10 §4, states W1–W10)
# ---------------------------------------------------------------------------


class WorkdayPage(str, Enum):
    """Evidence-classified Workday page states (plan 10 §4).

    ``UNKNOWN`` is the drift floor: it always falls back to the generic loop.
    """

    UNKNOWN = "unknown"
    JOB_DESCRIPTION = "job_description"  # W1
    APPLY_MODAL = "apply_modal"  # W2 (+ W7 resume-where-left)
    SIGN_IN = "sign_in"  # W3 (+ W6 post-verification)
    CREATE_ACCOUNT = "create_account"  # W4
    OTP_WAIT = "otp_wait"  # W5
    FORM = "form"  # W8
    REVIEW = "review"  # W9


WORKDAY_SIGNIN_BUTTON_MARKERS = ("sign in", "sign-in", "log in", "login")
WORKDAY_CREATE_BUTTON_MARKERS = ("create account", "create workday account", "register", "new user")
_WORKDAY_APPLY_MARKERS = ("apply", "apply now", "apply for this job", "continue application")
_WORKDAY_CHOICE_MARKERS = (
    "apply with resume", "apply with my resume", "apply using my resume",
    "apply with my existing resume", "upload a resume", "upload resume",
    "autofill with resume",
    "apply manually",
)
_WORKDAY_VERIFICATION_MARKERS = (
    "verification code", "enter the code", "one-time passcode", "one time passcode",
    "check your email", "verify your email", "we sent you a code", "email code",
)
_WORKDAY_CODE_FIELD_MARKERS = (
    "verification code", "one-time", "one time code", "one-time passcode",
    "security code", "enter the code", "email code", "otp",
)
_WORKDAY_REVIEW_MARKERS = (
    "review your application", "review application", "review and submit",
    "confirm your application", "review your details",
)
_WORKDAY_CONFIRMATION_MARKERS = (
    r"application\s+(was\s+)?submitted", r"thank you", r"your application has been", r"reference number",
)
_WORKDAY_SUBMIT_LABELS = ("Submit", "Submit Application", "Save and submit")

_EDITABLE_CONTROLS = frozenset({
    "textbox", "textarea", "select", "multiselect", "combobox", "listbox",
    "radio", "checkbox", "toggle", "file_upload",
})


def is_workday_submit_label(label: str, *, allow_entry_apply: bool = False) -> bool:
    """Mirror of the Node submit guard for Workday labels (browser_models style).

    Node stays authoritative; the router uses this to never even *ask* for a
    final-submit click (the tool would refuse with ``submit_not_allowed``).
    The bare "Apply" entry control is clickable when the router passes the
    explicit ``allow_entry_apply`` flag (W1, plan 10 §4).
    """
    from src.workflow.browser_models import is_submit_label

    try:
        if allow_entry_apply and _wd_text(label) == "apply":
            return False
        return is_submit_label(str(label or ""))
    except Exception:  # noqa: BLE001 - a label that cannot be checked is never clicked
        return True


def workday_manual_route_matches(expected_url: str, actual_url: str) -> bool:
    """Accept only the exact manual route or its same-job canonical /apply.

    Workday may canonicalize /apply/applyManually after authentication. This is
    navigation evidence only: callers still re-observe the page/authentication
    state before filling. A different origin, career site, job or auth route
    never passes through a broad path-prefix or requisition-substring match.
    """
    try:
        expected, actual = urlparse(expected_url), urlparse(actual_url)
        if (expected.scheme != 'https' or actual.scheme != 'https'
                or expected.netloc.lower() != actual.netloc.lower()):
            return False
        from src.workflow.workday_duplicate import same_workday_posting, workday_posting_identity
        expected_id,actual_id=workday_posting_identity(expected_url),workday_posting_identity(actual_url)
        return bool(expected_id and actual_id and expected_id[-1]=='apply/applymanually'
                    and actual_id[-1] in {'apply','apply/applymanually'}
                    and same_workday_posting(expected_url,actual_url))
    except (TypeError, ValueError):
        return False


def _wd_text(value: Any) -> str:
    return " ".join(str(value or "").lower().split())


def _wd_field_texts(fields: list[Any]) -> list[str]:
    texts: list[str] = []
    for fld in fields or []:
        texts.append(_wd_text(" ".join([
            getattr(fld, "label", "") or "",
            getattr(fld, "group_label", "") or "",
            getattr(fld, "name", "") or "",
            getattr(fld, "placeholder", "") or "",
        ])))
    return texts


def _wd_page_text(page_state: Any) -> str:
    parts = [
        getattr(page_state, "title", ""),
        *list(getattr(page_state, "headings", []) or []),
        *list(getattr(page_state, "buttons", []) or []),
        *list(getattr(page_state, "dialogs", []) or []),
    ]
    return _wd_text(" ".join(str(part or "") for part in parts))


def _wd_button_texts(page_state: Any) -> list[str]:
    return [_wd_text(button) for button in list(getattr(page_state, "buttons", []) or [])]


def classify_workday_page(page_state: Any, fields: list[Any]) -> WorkdayPage:
    """Map collected DOM evidence to a Workday state (plan 10 §4).

    Pure function over page facts, with no URL-only guesses and no answer
    values. Verification/auth evidence wins first; unknown pages remain on the
    generic, honest floor.
    """
    visible = [
        fld for fld in list(fields or [])
        if getattr(fld, "visible", True) and not getattr(fld, "disabled", False)
    ]
    page_text = _wd_page_text(page_state)
    field_texts = _wd_field_texts(visible)
    buttons = _wd_button_texts(page_state)
    headings = [_wd_text(h) for h in (getattr(page_state, "headings", []) or [])]

    verification = any(
        any(marker in text for marker in _WORKDAY_CODE_FIELD_MARKERS)
        for text in field_texts
    ) or any(marker in page_text for marker in _WORKDAY_VERIFICATION_MARKERS)
    if verification:
        return WorkdayPage.OTP_WAIT

    has_signin_button = any(
        any(marker in button for marker in WORKDAY_SIGNIN_BUTTON_MARKERS)
        for button in buttons
    )
    has_create_button = any(
        any(marker in button for marker in WORKDAY_CREATE_BUTTON_MARKERS)
        for button in buttons
    )
    modal_fields = [fld for fld in visible if getattr(fld, "active_dialog", False)]
    auth_fields = modal_fields if any(str(getattr(fld, "input_type", "") or "").lower() == "password" for fld in modal_fields) else visible
    password_fields = [
        fld for fld in auth_fields
        if str(getattr(fld, "input_type", "") or "").lower() == "password"
    ]
    password_texts = _wd_field_texts(password_fields)
    active_heads = [_wd_text(h) for h in (getattr(page_state, 'active_headings', []) or [])]
    if ('sign in' in active_heads
            and 'sign in with email' in buttons):
        # An owned account-method dialog obscures the public posting. Its
        # background Apply is not the next action and must not win routing.
        return WorkdayPage.SIGN_IN
    has_password_confirmation = any(
        marker in text
        for text in password_texts
        for marker in ("verify new password", "confirm password", "re-enter password", "repeat password")
    )

    # Parsons-style first-time signup exposes an alternate Sign In link next to
    # the Create Account action. A signup heading/copy or confirmation-password
    # control distinguishes it from an existing account's sign-in form.
    signup_evidence = (
        ("create account" in page_text and has_create_button)
        or ("applying for the first time" in page_text and "please create an account" in page_text)
    )
    if password_fields:
        if has_create_button and (not has_signin_button or has_password_confirmation):
            return WorkdayPage.CREATE_ACCOUNT
        return WorkdayPage.SIGN_IN
    if signup_evidence:
        return WorkdayPage.CREATE_ACCOUNT

    # A posting-entry Apply button or the apply-choice modal belongs to the
    # application path, even when the global header also contains Sign In.
    if any(any(marker in button for marker in _WORKDAY_CHOICE_MARKERS) for button in buttons):
        return WorkdayPage.APPLY_MODAL
    if any(button in _WORKDAY_APPLY_MARKERS for button in buttons):
        return WorkdayPage.JOB_DESCRIPTION

    # In-flow wizard/review markers outrank global navbar authentication links.
    if any(marker in page_text for marker in _WORKDAY_REVIEW_MARKERS):
        return WorkdayPage.REVIEW
    if any(marker in page_text for marker in ("my information", "my experience", "application questions", "voluntary disclosures")):
        return WorkdayPage.FORM

    editable = [fld for fld in visible if getattr(fld, "control", "") in _EDITABLE_CONTROLS]
    if editable:
        return WorkdayPage.FORM

    # A heading-less in-flow shell is still hydrating; do not follow its global
    # Sign In navbar link away from the guest apply wizard.
    from urllib.parse import urlparse

    path = (urlparse(str(getattr(page_state, "url", "") or "")).path or "").lower()
    in_flow = any(seg in path for seg in ("/job/", "/apply/", "/en-us/"))
    headed = any(str(h or "").strip() for h in (getattr(page_state, "headings", []) or []))
    if in_flow and not headed:
        return WorkdayPage.UNKNOWN

    # A headed sign-in wall remains Sign In even if it offers Create Account
    # as an alternate action; signup pages were handled above.
    if has_signin_button and any(marker in page_text for marker in ("sign in", "already have an account")):
        return WorkdayPage.SIGN_IN
    if has_create_button and (not in_flow or headed):
        return WorkdayPage.CREATE_ACCOUNT
    return WorkdayPage.UNKNOWN


class WorkdayAdapter:
    """W13: Workday tenant adapter — host detect + evidence-classified hints.

    The W1–W10 state machine lives in the agent's router, which calls
    :func:`classify_workday_page`; this adapter exposes the same ``page_hints``
    contract as the W12 adapters so submit labels and confirmation markers
    refine the READY report. Anything but a confirmed form/review page
    abstains (drift floor).
    """

    name = "workday"

    def detect(self, url: str) -> bool:
        return is_trusted_ats_url(url, self.name)

    def page_hints(self, page_state: Any, fields: list[Any]) -> AtsHints | None:
        page = classify_workday_page(page_state, fields)
        if page in {WorkdayPage.FORM, WorkdayPage.REVIEW}:
            return AtsHints(
                adapter=self.name,
                is_application_form=page is WorkdayPage.FORM,
                submit_labels=_WORKDAY_SUBMIT_LABELS,
                confirmation_markers=_WORKDAY_CONFIRMATION_MARKERS,
            )
        return None


# W13: Workday first — its tenant host is the most specific pattern in the
# registry, so it wins before the generic Ashby/Lever/Greenhouse checks.
ADAPTERS: tuple[AtsFlowAdapter, ...] = (WorkdayAdapter(), AshbyAdapter(), LeverAdapter(), GreenhouseAdapter())


def detect_adapter(url: str) -> AtsFlowAdapter | None:
    """The adapter that owns this URL, or ``None`` (generic floor)."""
    for adapter in ADAPTERS:
        try:
            if adapter.detect(url):
                return adapter
        except Exception:  # noqa: BLE001 - a broken adapter is a skip
            continue
    return None


# S8-B07/C01: headings that belong to the disclosure / self-identification
# sections of Phase 8C. Matching is exact-equality or a leading-phrase match,
# never a substring anywhere in a question — an Application Questions page
# that merely ASKS about veteran/disability topics must not trip this stop.
PHASE_8C_HEADING_EXACT = {
    "voluntary disclosures",
    "voluntary self-identification",
    "voluntary self identification",
    "voluntary self-identification questionnaire",
    "voluntary self identification questionnaire",
    "self-identification questionnaire",
    "self-identification",
    "self-identification",
    "diversity self-identification",
    "diversity self identification",
    "diversity questionnaire",
    "equal opportunity",
    "equal opportunity questionnaire",
}

# S8-C01/C04: full-phrase Review titles observed on an ACTIVE review page.
# A bare "Review" step in a sidebar/nav is not sufficient proof — nav
# labels never carry these phrases, so they discriminate the real page.
REVIEW_HEADING_PHRASES = (
    "review your application",
    "review application",
    "review and submit",
    "confirm your application",
    "review your details",
)


def _is_disclosure_heading(heading: str) -> bool:
    return heading in PHASE_8C_HEADING_EXACT or heading.startswith("voluntary disclosures")


def _is_self_id_heading(heading: str) -> bool:
    if not _is_disclosure_heading(heading):
        return False
    return any(token in heading for token in ("self-identification", "self identification", "diversity", "equal opportunity"))


def classify_application_section(
    headings: list[str] | None,
    *,
    buttons: list[str] | None = None,
    fields: list[Any] | None = None,
) -> str:
    """Active-section classification from observed page evidence (S8-C01/C04).

    One of ``application_questions`` | ``disclosures`` | ``self_identification``
    | ``review`` | ``unknown``. Sections may be reordered, repeated or absent;
    no URL, title, counter or page-sequence assumption is made.

    A nav/sidebar label mentioning another section is never sufficient proof
    that it is active: a full-phrase Review title is required for ``review``
    (nav steps say just "Review"), and among form sections the FIRST
    section-titled heading in DOM order wins, so trailing nav mentions cannot
    override the active section title. A bare "Review" token additionally
    requires that NO other section be titled on the page — a sidebar Review
    step beside an active Application Questions title is a nav label,
    however complete the questionnaire is. ``review`` additionally requires
    a submit-like control and no required fillable field — a page still
    asking required questions is not Review, however it is titled.
    """
    heads = [" ".join(str(h or "").lower().split()) for h in (headings or [])]
    # Strong Review phrases never appear as nav labels — any heading carries it.
    if any(any(phrase in heading for phrase in REVIEW_HEADING_PHRASES) for heading in heads):
        return "review"
    submit_present = any(is_workday_submit_label(str(b or "")) for b in (buttons or []))
    # Defect 2: the live Review page keeps read-only summary headings (My
    # Information, My Experience, Application Questions N of M, Voluntary
    # Disclosures) and a bare Review step. A submit control with NO editable
    # field left is positive Review evidence. A sidebar Review beside an
    # editable questionnaire is still a nav label (no change there).
    summary_titled = any(
        h.startswith(("my information", "my experience", "application questions", "voluntary disclosures"))
        for h in heads
    )
    editable_present = any(
        not bool(getattr(f, "disabled", False)) and str(getattr(f, "control", "") or "") in _EDITABLE_CONTROLS
        for f in (fields or [])
    )
    if (summary_titled and submit_present and not editable_present
            and any("review" in h.split() for h in heads)):
        return "review"
    required_fillable = any(
        bool(getattr(f, "required", False)) and not bool(getattr(f, "disabled", False))
        and not bool(getattr(f, "readonly", False))
        and str(getattr(f, "control", "") or "") in _EDITABLE_CONTROLS
        for f in (fields or [])
    )
    bare_review_seen = False
    for heading in heads:
        if _is_disclosure_heading(heading):
            return "self_identification" if _is_self_id_heading(heading) else "disclosures"
        if heading == "application questions":
            return "application_questions"
        if "application questions" in heading:
            return "application_questions"
        if "review" in heading.split():
            # F3 (Phase 8C review): a bare "Review" beside an active
            # section title is the sidebar step, not the page. Record it
            # and let titled sections win; only an untitled page (submit
            # control, nothing required left to ask) still qualifies.
            bare_review_seen = True
    if bare_review_seen and submit_present and not required_fillable:
        return "review"
    return "unknown"


def phase_8c_boundary(headings: list[str] | None) -> bool:
    """True when the ACTIVE page is a Phase 8C disclosure/self-ID section.

    Used by the 8B question walk as a bounded, honest stop: the Application
    Questions phase is complete, the next section is observed, and nothing in
    it is filled. 'Review' is deliberately NOT in this set — reaching Review
    is the generic walk's own existing bounded stop. Sidebar mentions of
    disclosures on an Application Questions page do not trip this stop.
    """
    return classify_application_section(headings) in {"disclosures", "self_identification"}


def hints_for(url: str, page_state: Any, fields: list[Any]) -> AtsHints | None:
    """Hints for this page, or ``None`` when no adapter owns/confirms it."""
    adapter = detect_adapter(url)
    if adapter is None:
        return None
    try:
        return adapter.page_hints(page_state, fields)
    except Exception:  # noqa: BLE001 - abstain-on-drift, never break the loop
        return None


__all__ = [
    "ADAPTERS",
    "AtsHints",
    "AtsFlowAdapter",
    "AshbyAdapter",
    "GreenhouseAdapter",
    "LeverAdapter",
    "WORKDAY_CREATE_BUTTON_MARKERS",
    "WORKDAY_SIGNIN_BUTTON_MARKERS",
    "WorkdayAdapter",
    "WorkdayPage",
    "classify_application_section",
    "classify_workday_page",
    "detect_adapter",
    "hints_for",
    "is_workday_submit_label",
    "phase_8c_boundary",
    "workday_manual_route_matches",
]
