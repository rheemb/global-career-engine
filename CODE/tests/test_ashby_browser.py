"""GCE-012 maintained Chromium controls on the synthetic Ashby corpus.

No live provider, employer, account, network write or submission is used.
"""
import hashlib
from pathlib import Path

import pytest

from src.agents.application_browser import ApplicationBrowserAgent
from src.workflow.browser_bridge import BrowserBridge, StdioTransport
from test_ashby_preparation import ApprovedAnswers

TARGET = 'https://jobs.ashbyhq.com/acme/req-101/apply'
CORPUS = Path(__file__).resolve().parent / 'fixtures' / 'ashby'
ANSWERS = {
    'Full name': 'Synthetic Candidate',
    'Why this role?': 'Synthetic reply.',
    'Country': 'United States',
    'Need sponsorship?': 'No',
    'Preferred schedule': 'Morning',
}


@pytest.fixture
def chromium_ashby(tmp_path):
    bridge = BrowserBridge(StdioTransport(env={
        'NODE_OPTIONS': f'--import={(CORPUS / "bootstrap.mjs").as_uri()}',
        'GCE_BROWSER_UPLOAD_ROOTS': str(tmp_path),
        'GCE_ASHBY_FIXTURE_AUDIT': str(tmp_path / 'browser-audit.txt'),
    }))
    yield bridge
    bridge.close()


def answers(tmp_path, *, extra=None, omit=()):
    values = {key: value for key, value in ANSWERS.items() if key not in omit}
    values.update(extra or {})
    return ApprovedAnswers(tmp_path, answers=values)


def test_chromium_ashby_posting_entry_review_and_exact_upload(chromium_ashby, tmp_path):
    provider = answers(tmp_path)
    result = ApplicationBrowserAgent(chromium_ashby, provider).prepare(TARGET.removesuffix('/apply'))
    assert result.status == 'READY_FOR_FINAL_REVIEW', result.reason
    assert result.review_verified and not result.submitted
    assert result.ashby_review['version'] == 1
    assert result.ashby_review['save_capability'] == 'none_observed'
    assert result.ashby_review['attachment_digest'] == provider.resume_digest
    by_label = {field.label: field.value for field in result.filled}
    assert by_label['Full name'] == 'Synthetic Candidate'
    assert by_label['Preferred schedule'] == 'morning'
    assert by_label['Need sponsorship?'] == 'no'
    assert 'Resume' in by_label
    assert provider.authority_calls == [False]


def test_chromium_ashby_country_null_never_defaults_to_us(chromium_ashby, tmp_path):
    result = ApplicationBrowserAgent(
        chromium_ashby, answers(tmp_path, omit=('Country',))
    ).prepare(TARGET + '?fixture=country-null')
    assert result.status == 'NEEDS_INPUT', result.reason
    assert any(need.label == 'Country' for need in result.needs)
    assert not result.submitted
    assert not any(field.label == 'Country' and field.value == 'US' for field in result.filled)


def test_chromium_ashby_conditional_hidden_field_is_never_written(chromium_ashby, tmp_path):
    provider = answers(tmp_path, extra={'Sponsorship details': 'Synthetic details'})
    result = ApplicationBrowserAgent(chromium_ashby, provider).prepare(TARGET + '?fixture=hidden')
    assert result.status == 'READY_FOR_FINAL_REVIEW', result.reason
    assert not any(field.label == 'Sponsorship details' for field in result.filled)
    assert not result.submitted


@pytest.mark.parametrize(('fixture', 'reason'), [
    ('stale-options', 'options are missing or incomplete'),
    ('validation', 'resolve the visible form validation'),
    ('unsupported', 'unsupported control'),
    ('consent', 'consent or signature'),
])
def test_chromium_ashby_actionable_stops(chromium_ashby, tmp_path, fixture, reason):
    result = ApplicationBrowserAgent(chromium_ashby, answers(tmp_path)).prepare(TARGET + f'?fixture={fixture}')
    assert result.status in {'NEEDS_INPUT', 'BLOCKED'}, result.reason
    assert reason in result.reason
    assert not result.submitted


@pytest.mark.parametrize(('fixture', 'reason'), [
    ('upload-failure', 'Resume bytes changed'),
    ('upload-replaced', 'Resume bytes changed'),
])
def test_chromium_ashby_requires_exact_upload_proof(chromium_ashby, tmp_path, fixture, reason):
    result = ApplicationBrowserAgent(chromium_ashby, answers(tmp_path)).prepare(TARGET + f'?fixture={fixture}')
    assert result.status in {'NEEDS_INPUT', 'BLOCKED'}, result.reason
    assert reason in result.reason
    assert not result.submitted


def test_chromium_ashby_reports_save_without_using_it(chromium_ashby, tmp_path):
    result = ApplicationBrowserAgent(chromium_ashby, answers(tmp_path)).prepare(TARGET + '?fixture=save')
    assert result.status == 'READY_FOR_FINAL_REVIEW', result.reason
    assert 'Save control was observed' in result.reason
    assert result.ashby_review['save_capability'] == 'observed'
    assert not result.submitted


def test_chromium_ashby_distinguishes_owned_confirmation(chromium_ashby, tmp_path):
    owned = ApplicationBrowserAgent(chromium_ashby, answers(tmp_path)).prepare(
        'https://jobs.ashbyhq.com/acme/req-101/confirmation')
    assert owned.status == 'BLOCKED', owned.reason
    assert 'Reconcile' in owned.reason
    assert not owned.submitted


def test_chromium_ashby_scoped_tools_refuse_generic_replay(chromium_ashby, tmp_path):
    provider = answers(tmp_path)
    provider.answer_field = lambda *a, **k: pytest.fail('generic fill must not run on an Ashby form')
    result = ApplicationBrowserAgent(chromium_ashby, provider).prepare(TARGET)
    assert result.status == 'READY_FOR_FINAL_REVIEW', result.reason
    assert not result.submitted


def test_chromium_ashby_session_refuses_generic_browser_tools(chromium_ashby):
    from src.workflow.browser_bridge import BrowserToolError

    chromium_ashby.open(TARGET, ashby_preparation=True)
    with pytest.raises(BrowserToolError) as exc:
        chromium_ashby.answer_field('f1', 'Synthetic answer')
    assert exc.value.code == 'ashby_scope_required'
