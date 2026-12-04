"""GCE-012 synthetic controls for the Ashby hosted-form decision seam.

Hermetic: no browser, network, credential, employer action or submission. The
tests pin the pure fail-closed contract before the implementation exists.
"""
from types import SimpleNamespace

import pytest

from src.agents.ats_flow.ashby import (
    ASHBY_HANDOFF,
    ashby_country_decision,
    ashby_conditional_decision,
    ashby_confirmation_decision,
    ashby_field_binding,
    ashby_field_capability,
    ashby_preparation_decision,
    ashby_route,
    is_ashby_plan,
    valid_ashby_review,
)
from src.workflow.browser_models import BrowserField, OptionItem, PageState

BOARD = "acme"
POSTING = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
URL = f"https://jobs.ashbyhq.com/{BOARD}/{POSTING}"
FINGERPRINT = "b" * 64
RESUME_DIGEST = "c" * 64


def page(*headings, buttons=(), active_headings=None, url=URL):
    kwargs = dict(url=url, headings=list(headings), buttons=list(buttons))
    if active_headings is not None:
        kwargs["active_headings"] = list(active_headings)
    return PageState(**kwargs)


def field(field_id="f1", label="Full name", control="textbox", **kwargs):
    kwargs.setdefault("visible", True)
    return BrowserField(field_id=field_id, label=label, control=control, **kwargs)


def choice(field_id="q1", label="Country", control="select", complete=True, options=None, **kwargs):
    return BrowserField(
        field_id=field_id, label=label, control=control, visible=True,
        options=options if options is not None else [OptionItem(value="US", label="United States")],
        options_complete=complete, **kwargs,
    )


def upload(filename=""):
    return BrowserField(field_id="resume", label="Resume", control="file_upload",
                        visible=True, value=filename)


def review_plan(*, review=None, observation=None, apply_url=URL, ats="ashby",
                resume_digest=RESUME_DIGEST):
    base_review = {
        "version": 1, "url": f"{URL}/apply", "fingerprint": FINGERPRINT,
        "attachment_digest": RESUME_DIGEST, "save_capability": "none_observed",
    }
    base_observation = {"review_verified": True, "fingerprint": FINGERPRINT}
    return SimpleNamespace(
        ats=ats, apply_url=apply_url, resume_digest=resume_digest,
        browser_context={
            "ashby_review": base_review if review is None else review,
            "final_observation": base_observation if observation is None else observation,
        },
    )


# --- exact hosted route ----------------------------------------------------


def test_route_maps_board_posting_and_stages():
    assert ashby_route(URL) == (BOARD, POSTING, "posting")
    assert ashby_route(URL + "/") == (BOARD, POSTING, "posting")
    assert ashby_route(URL + "/apply") == (BOARD, POSTING, "apply")
    assert ashby_route(URL + "/review") == (BOARD, POSTING, "apply")
    assert ashby_route(URL + "/confirmation") == (BOARD, POSTING, "confirmation")


@pytest.mark.parametrize("url", [
    "http://jobs.ashbyhq.com/acme/" + POSTING,
    "https://www.jobs.ashbyhq.com/acme/" + POSTING,
    "https://jobs.ashbyhq.com./acme/" + POSTING,
    "https://jobs.ashbyhq.com:8443/acme/" + POSTING,
    "https://user@jobs.ashbyhq.com/acme/" + POSTING,
    "https://jobs.ashbyhq.com.evil.test/acme/" + POSTING,
    "https://jobs-ashbyhq.com/acme/" + POSTING,
    "https://jobs.ashbyhq.соm/acme/" + POSTING,  # homoglyph 'о'
    "https://jobs.ashbyhq.com\\acme\\" + POSTING,
    "https://jobs.ashbyhq.com/acme/" + POSTING + " extra",
    "https://jobs.ashbyhq.com/acme/" + POSTING + "/extra",
    "https://jobs.ashbyhq.com/acme",
    "https://jobs.ashbyhq.com//" + POSTING,
    "https://jobs.ashbyhq.com/acme/" + POSTING + ";x=1",
    "https://jobs.ashbyhq.com/acme%2F" + POSTING,
    " https://jobs.ashbyhq.com/acme/" + POSTING,
    "",
    None,
    42,
])
def test_route_rejects_lookalikes_and_suspicious_authority(url):
    assert ashby_route(url) is None


# --- owned question identity + option catalog ------------------------------


def test_field_binding_is_stable_and_option_sensitive():
    as_dict = {
        "label": "Full name", "name": "fullName", "control": "textbox",
        "input_type": "text", "group_label": None, "section": None,
        "placeholder": None, "required": True, "options": [],
    }
    as_model = BrowserField(field_id="f1", label="Full name", name="fullName",
                            control="textbox", input_type="text", required=True)
    assert ashby_field_binding(as_dict) == ashby_field_binding(as_model)
    changed = dict(as_dict, options=[{"label": "United States", "value": "US"}])
    assert ashby_field_binding(changed) != ashby_field_binding(as_dict)
    reordered = dict(changed, options=[
        {"label": "Other", "value": "other"}, {"label": "United States", "value": "US"},
    ])
    assert ashby_field_binding(reordered) != ashby_field_binding(as_dict)


# --- field capability ------------------------------------------------------


@pytest.mark.parametrize("control", ["textbox", "textarea", "radio", "checkbox", "select"])
def test_supported_controls(control):
    kwargs = {}
    if control in {"radio", "checkbox", "select"}:
        kwargs = dict(options=[OptionItem(value="a", label="A")], options_complete=True)
    assert ashby_field_capability(field(label="Question", control=control, **kwargs)) == (True, "supported")


def test_hidden_by_condition_is_refused_with_exact_reason():
    hidden = field("f1", "Full name", visible=False)
    assert ashby_field_capability(hidden) == (
        False, "field is hidden by a condition; re-observe before use",
    )


def test_searchable_select_with_incomplete_catalog_is_refused():
    searchable = choice(options=[OptionItem(value="US", label="United States")],
                        complete=False, role="combobox", label="Country (search)")
    assert ashby_field_capability(searchable)[0] is False
    assert ashby_field_capability(searchable)[1] != "supported"
    assert ashby_field_capability(choice(complete=False))[0] is False
    assert ashby_field_capability(choice(options=[], complete=True))[0] is False


@pytest.mark.parametrize("label,expected", [
    ("I agree to the terms", "consent or signature requires its own decision surface"),
    ("Electronic signature", "consent or signature requires its own decision surface"),
    ("Consent to background check", "consent or signature requires its own decision surface"),
    ("Resume upload", "attachment requires exact upload proof"),
    ("Mystery widget", "unsupported control"),
])
def test_consent_signature_upload_and_unknown_controls_are_refused(label, expected):
    control = "file_upload" if label == "Resume upload" else (
        "unknown_widget" if label == "Mystery widget" else "textbox"
    )
    assert ashby_field_capability(field(label=label, control=control)) == (False, expected)


@pytest.mark.parametrize("kwargs", [{"disabled": True}, {"readonly": True}, {}])
def test_noninteractable_and_missing_identity_are_refused(kwargs):
    if kwargs:
        assert ashby_field_capability(field(**kwargs)) == (False, "field is not interactable")
    else:
        bare = SimpleNamespace(label="Name", control="textbox", visible=True, field_id="")
        assert ashby_field_capability(bare) == (False, "field identity is missing")


# --- country null is never defaulted ---------------------------------------


@pytest.mark.parametrize("value", ["", None, "EU", "ZZ", "N/A", "unknown",
                                   "Canada", "United Kingdom", 42, "maybe US"])
def test_country_never_defaults_to_us(value):
    assert ashby_country_decision(value) == "unknown"


@pytest.mark.parametrize("value", ["US", "us", "United States", "USA", "U.S.", " U.S.A. "])
def test_only_explicit_known_us_country_is_us(value):
    assert ashby_country_decision(value) == "US"


# --- conditional reveal / hide / stale writes ------------------------------


def test_conditional_decision_stable_when_nothing_changes():
    before = [field(), choice()]
    result = ashby_conditional_decision(before, [field(), choice()])
    assert result.action == "stable"
    assert result.newly_visible == () and result.newly_hidden == ()
    assert result.writable_field_ids == ("f1", "q1")


def test_conditional_decision_reobserves_when_field_is_revealed():
    before = [field(), choice("q1", "US citizen?", "radio",
                              options=[OptionItem(value="yes", label="Yes")], value="no")]
    revealed = field("q2", "Work authorization", "select",
                     options=[OptionItem(value="yes", label="Yes")], options_complete=True)
    result = ashby_conditional_decision(before, before + [revealed])
    assert result.action == "reobserve"
    assert result.newly_visible == ("q2",)
    assert "q2" in result.writable_field_ids


def test_conditional_decision_blocks_when_written_field_becomes_hidden():
    before = [field(), choice()]
    after = [field(visible=False), choice()]
    result = ashby_conditional_decision(before, after)
    assert result.action == "blocked"
    assert result.newly_hidden == ("f1",)
    assert "hidden" in result.reason
    assert "f1" not in result.writable_field_ids


def test_conditional_decision_blocks_when_previously_written_field_disappears():
    before = [field(), choice()]
    result = ashby_conditional_decision(before, [choice()])
    assert result.action == "blocked"
    assert result.disappeared == ("f1",)


def test_conditional_decision_blocks_when_binding_or_options_change():
    before = [field(), choice()]
    after = [field(), choice(options=[OptionItem(value="CA", label="Canada")])]
    result = ashby_conditional_decision(before, after)
    assert result.action == "blocked"
    assert result.changed_bindings == ("q1",)


def test_hidden_field_is_never_writable():
    after = [field(), field("secret", "Conditional", "textbox", visible=False)]
    result = ashby_conditional_decision([field()], after)
    assert "secret" not in result.writable_field_ids
    assert result.writable_field_ids == ("f1",)


# --- active-content confirmation -------------------------------------------


@pytest.mark.parametrize("marker", [
    "Application submitted", "Thanks for applying", "Thank you for applying",
])
def test_confirmation_requires_active_content(marker):
    assert ashby_confirmation_decision(page(active_headings=[marker])) is True


def test_confirmation_ignores_inactive_headings_and_buttons():
    stale = page("Application submitted", buttons=["Thanks for applying"], active_headings=[])
    assert ashby_confirmation_decision(stale) is False
    other_active = page("Application submitted", active_headings=["Application Questions"])
    assert ashby_confirmation_decision(other_active) is False


def test_confirmation_never_inferred_from_url_alone():
    assert ashby_confirmation_decision(page(active_headings=[], url=URL + "/confirmation")) is False
    assert ashby_confirmation_decision(PageState(url=URL + "/confirmation")) is False


def test_confirmation_legacy_transport_uses_headings_and_buttons():
    assert ashby_confirmation_decision(PageState(headings=["Application submitted"])) is True


# --- preparation gate -------------------------------------------------------


def test_happy_path_prepares_with_readback_and_no_save():
    result = ashby_preparation_decision(
        URL, POSTING, page("Application form", buttons=["Submit application"]),
        [field(), field("q1", "Why this role", "textarea"), choice("q2")],
    )
    assert result.action == "prepare" and result.permitted
    assert (result.board, result.posting) == (BOARD, POSTING)
    assert result.supported_field_ids == ("f1", "q1", "q2")
    assert result.needs_readback == result.supported_field_ids
    assert result.unsupported == ()
    assert result.save_capability == "none_observed"
    assert result.country == "unknown"


def test_save_control_is_reported_not_invented():
    result = ashby_preparation_decision(
        URL, POSTING, page("Application form", buttons=["Save", "Submit application"]),
        [field()], save_observed=True,
    )
    assert result.save_capability == "observed"
    assert ashby_preparation_decision(
        URL, POSTING, page("Application form"), [field()],
    ).save_capability == "none_observed"


@pytest.mark.parametrize("url,expected", [
    ("http://jobs.ashbyhq.com/acme/" + POSTING, POSTING),
    (URL, "other"),
    ("https://notashbyhq.com/acme/" + POSTING, POSTING),
    ("https://www.jobs.ashbyhq.com/acme/" + POSTING, POSTING),
    (URL + "/confirmation", POSTING),
])
def test_wrong_identity_or_host_never_prepares(url, expected):
    result = ashby_preparation_decision(
        url, expected, page("Application form"), [field()],
    )
    assert not result.permitted and "identity" in result.reason


@pytest.mark.parametrize("page_state", [
    page("Completely new design", buttons=["Send it"]),
    page(),
])
def test_preparation_abstains_on_form_drift(page_state):
    result = ashby_preparation_decision(URL, POSTING, page_state, [field()])
    assert not result.permitted and "abstains" in result.reason


@pytest.mark.parametrize("kwargs", [
    {},
    {"attachment_verified": True},
    {"attachment_filename": "resume.pdf"},
    {"attachment_verified": True, "attachment_filename": "wrong.pdf"},
])
def test_attachment_without_exact_proof_never_prepares(kwargs):
    result = ashby_preparation_decision(
        URL, POSTING, page("Application form"), [field(), upload("resume.pdf")], **kwargs,
    )
    assert not result.permitted and "attachment" in result.reason


def test_exact_verified_attachment_prepares():
    result = ashby_preparation_decision(
        URL, POSTING, page("Application form"), [field(), upload("resume.pdf")],
        attachment_verified=True, attachment_filename="resume.pdf",
    )
    assert result.permitted


@pytest.mark.parametrize("fields", [
    [],
    [field(control="unknown_widget")],
    [field(label="I agree to the terms")],
    [choice(complete=False)],
    [field(visible=False)],
])
def test_no_supported_fields_never_prepares(fields):
    result = ashby_preparation_decision(URL, POSTING, page("Application form"), fields)
    assert not result.permitted and "supported" in result.reason


def test_country_stays_unknown_unless_explicitly_supplied():
    country_select = choice("country", "Country", value="US")
    no_arg = ashby_preparation_decision(
        URL, POSTING, page("Application form"), [field(), country_select],
    )
    assert no_arg.permitted and no_arg.country == "unknown"
    explicit = ashby_preparation_decision(
        URL, POSTING, page("Application form"), [field(), country_select],
        country="United States",
    )
    assert explicit.country == "US"
    sentinel = ashby_preparation_decision(
        URL, POSTING, page("Application form"), [field(), country_select], country="EU",
    )
    assert sentinel.country == "unknown"


def test_unsupported_fields_are_reported_without_blocking_supported_ones():
    result = ashby_preparation_decision(
        URL, POSTING, page("Application form"), [field(), field("hidden", "Conditional", visible=False)],
    )
    assert result.permitted
    assert result.supported_field_ids == ("f1",)
    assert result.unsupported == (("hidden", "field is hidden by a condition; re-observe before use"),)


# --- plan classification and review binding --------------------------------


def test_is_ashby_plan():
    assert is_ashby_plan(review_plan()) is True
    assert is_ashby_plan(review_plan(ats="lever")) is True  # trusted Ashby apply_url owns it
    assert is_ashby_plan(review_plan(ats="lever", apply_url="https://jobs.lever.co/acme/x")) is False


def test_valid_ashby_review_positive():
    assert valid_ashby_review(review_plan()) is True


@pytest.mark.parametrize("mutation", [
    "version", "fingerprint_format", "observed_route", "review_verified",
    "observation_fingerprint", "attachment_digest", "save_capability",
    "missing_review", "wrong_target_stage", "missing_observation",
])
def test_valid_ashby_review_negatives(mutation):
    plan = review_plan()
    review = dict(plan.browser_context["ashby_review"])
    observation = dict(plan.browser_context["final_observation"])
    if mutation == "version":
        review["version"] = 2
    elif mutation == "fingerprint_format":
        review["fingerprint"] = "short"
    elif mutation == "observed_route":
        review["url"] = f"{URL}/confirmation"
    elif mutation == "review_verified":
        observation["review_verified"] = False
    elif mutation == "observation_fingerprint":
        observation["fingerprint"] = "d" * 64
    elif mutation == "attachment_digest":
        review["attachment_digest"] = "d" * 64
    elif mutation == "save_capability":
        review["save_capability"] = "unknown"
    elif mutation == "missing_review":
        plan.browser_context.pop("ashby_review")
    elif mutation == "wrong_target_stage":
        plan.apply_url = f"{URL}/confirmation"
    elif mutation == "missing_observation":
        plan.browser_context.pop("final_observation")
    if mutation not in {"missing_review", "missing_observation"}:
        plan.browser_context["ashby_review"] = review
        plan.browser_context["final_observation"] = observation
    assert valid_ashby_review(plan) is False


def test_handoff_is_actionable_and_exact():
    assert ASHBY_HANDOFF == (
        "Open the exact Ashby application and finish review manually. "
        "Browser-only answers and conditional questions may need re-entry."
    )
