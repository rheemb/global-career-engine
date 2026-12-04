"""GCE-011 synthetic controls for the Lever hosted-form capability seam.

Hermetic: no browser, network, credential, employer action or submission.
"""
import pytest

from src.agents.ats_flow.lever import (
    lever_field_capability,
    lever_form_identity,
    lever_preparation_decision,
)
from src.workflow.browser_models import BrowserField, OptionItem, PageState

POSTING = "8f1c2d3e-4b5a-4c6d-8e9f-0a1b2c3d4e5f"
URL = f"https://jobs.lever.co/acme/{POSTING}"


def page(*headings, buttons=()):
    return PageState(url=URL, headings=list(headings), buttons=list(buttons))


def field(field_id="f1", label="Full name", control="textbox", **kwargs):
    kwargs.setdefault("visible", True)
    return BrowserField(field_id=field_id, label=label, control=control, **kwargs)


def select(field_id="q1", label="Country", complete=True):
    return BrowserField(field_id=field_id, label=label, control="select", visible=True,
                        options=[OptionItem(value="US", label="United States")], options_complete=complete)


def upload(filename=""):
    return BrowserField(field_id="resume", label="Resume", control="file_upload", visible=True, value=filename)


def test_exact_trusted_lever_posting_identity():
    assert lever_form_identity(URL, POSTING) == POSTING
    assert lever_form_identity(f"https://jobs.lever.co/acme/other/{POSTING}", POSTING) == ""
    assert lever_form_identity(URL, "other") == ""
    assert lever_form_identity(URL, "") == ""
    for url in (
        "http://jobs.lever.co/acme/" + POSTING,
        "https://user@jobs.lever.co/acme/" + POSTING,
        "https://jobs.lever.co:8443/acme/" + POSTING,
        "https://notlever.co/acme/" + POSTING,
        "https://jobs.lever.co.example.org/acme/" + POSTING,
        "https://jobs.lever.co./acme/" + POSTING,
        "https://jobs.levеr.co/acme/" + POSTING,
    ):
        assert lever_form_identity(url, POSTING) == ""


def test_supported_and_unsupported_field_capabilities():
    assert lever_field_capability(field()) == (True, "supported")
    assert lever_field_capability(field(control="textarea", label="Why this role"))[0] is True
    assert lever_field_capability(select())[0] is True
    assert lever_field_capability(select(complete=False))[0] is False
    assert lever_field_capability(field(control="radio", options=[]))[0] is False
    for label in ("I agree to terms", "Electronic signature", "Consent to background check"):
        assert lever_field_capability(field(label=label))[1] == "consent or signature requires its own decision surface"
    assert lever_field_capability(upload())[1] == "attachment requires exact upload proof"
    assert lever_field_capability(field(control="unknown_widget"))[0] is False
    assert lever_field_capability(field(visible=False))[0] is False
    assert lever_field_capability(field(disabled=True))[0] is False
    assert lever_field_capability(field(readonly=True))[0] is False
    from types import SimpleNamespace
    assert lever_field_capability(SimpleNamespace(label="Name", control="textbox", visible=True, field_id=""))[0] is False


def test_happy_path_prepares_with_readback_and_no_saved_claim():
    result = lever_preparation_decision(
        URL, expected_posting_id=POSTING,
        page_state=page("Apply for this job", buttons=("Submit application",)),
        fields=[field(), field("q1", "Why this role", "textarea"), select(field_id="q2")],
    )
    assert result.permitted and result.posting_id == POSTING
    assert result.supported_field_ids == ("f1", "q1", "q2")
    assert result.needs_readback == result.supported_field_ids
    assert result.save_capability == "none_observed"
    assert result.unsupported == ()


def test_real_save_control_is_reported_not_invented():
    result = lever_preparation_decision(
        URL, expected_posting_id=POSTING,
        page_state=page("Apply for this job", buttons=("Save", "Submit application")),
        fields=[field()], save_observed=True,
    )
    assert result.save_capability == "observed"
    assert lever_preparation_decision(
        URL, expected_posting_id=POSTING,
        page_state=page("Apply for this job", buttons=("Submit application",)),
        fields=[field()],
    ).save_capability == "none_observed"


@pytest.mark.parametrize("page_state", [
    page("Completely new design", buttons=("Send it",)),
    page(),
])
def test_abstains_on_form_drift(page_state):
    result = lever_preparation_decision(
        URL, expected_posting_id=POSTING, page_state=page_state, fields=[field()],
    )
    assert not result.permitted and "abstains" in result.reason


@pytest.mark.parametrize("url,expected", [
    ("http://jobs.lever.co/acme/" + POSTING, POSTING),
    (URL, "other"),
    ("https://notlever.co/acme/" + POSTING, POSTING),
])
def test_wrong_identity_or_host_never_prepares(url, expected):
    result = lever_preparation_decision(
        url, expected_posting_id=expected,
        page_state=page("Apply for this job"), fields=[field()],
    )
    assert not result.permitted and "identity" in result.reason


@pytest.mark.parametrize("kwargs", [
    {},
    {"attachment_verified": True},
    {"attachment_filename": "resume.pdf"},
    {"attachment_verified": True, "attachment_filename": "wrong.pdf"},
])
def test_attachment_without_exact_proof_never_prepares(kwargs):
    result = lever_preparation_decision(
        URL, expected_posting_id=POSTING,
        page_state=page("Apply for this job"),
        fields=[field(), upload("resume.pdf")], **kwargs,
    )
    assert not result.permitted and "attachment" in result.reason


def test_exact_verified_attachment_prepares():
    result = lever_preparation_decision(
        URL, expected_posting_id=POSTING,
        page_state=page("Apply for this job"),
        fields=[field(), upload("resume.pdf")],
        attachment_verified=True, attachment_filename="resume.pdf",
    )
    assert result.permitted


@pytest.mark.parametrize("fields", [
    [],
    [field(control="unknown_widget")],
    [field(label="I agree to the terms")],
    [select(complete=False)],
])
def test_no_supported_fields_never_prepares(fields):
    result = lever_preparation_decision(
        URL, expected_posting_id=POSTING,
        page_state=page("Apply for this job"), fields=fields,
    )
    assert not result.permitted
