"""Synthetic caller controls for the GCE-012 Ashby dedicated adapter."""
import copy
import hashlib
from pathlib import Path

import pytest

from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
from src.workflow.application_executor import ApplicationExecutor, ApplicationPlan, STATUS_BLOCKED
from src.workflow.browser_models import BrowserField, PageState

TARGET = 'https://jobs.ashbyhq.com/synthetic/req-202/apply'
ANSWERS = {'Full name': 'Synthetic Candidate', 'Why Ashby?': 'Synthetic reply.'}


class ApprovedAnswers(FixtureAnswerProvider):
    def __init__(self, tmp_path, *, answers=None):
        super().__init__(ANSWERS if answers is None else answers)
        content = (Path(__file__).resolve().parent / 'fixtures' / 'ats' / 'upload_fixture.pdf').read_bytes()
        path = tmp_path / 'synthetic-resume.pdf'
        path.write_bytes(content)
        self.resume_path = str(path)
        self.resume_digest = 'sha256:' + hashlib.sha256(content).hexdigest()
        self.authority_calls = []
        self.needs = []

    def resume_upload_authority(self, *, bytes_changed=False):
        self.authority_calls.append(bytes_changed)
        return not bytes_changed, 'Resume bytes changed after approval' if bytes_changed else ''

    def record_needs_for(self, field, reason, **kwargs):
        self.needs.append((field.name, reason))


def _field(field_id, name, label, control, **extra):
    base = {
        'field_id': field_id, 'name': name, 'label': label, 'control': control,
        'value': '', 'options': [], 'options_complete': True, 'required': True,
        'visible': True, 'group_label': '', 'section': '', 'attachment_digest': '',
    }
    base.update(extra)
    return base


class MockAshbyBridge:
    def __init__(self, *, snapshot=None, mode='happy'):
        self.mode = mode
        self.calls = []
        self.snapshot = snapshot or {
            'url': TARGET, 'kind': 'form', 'form_id': 'form-1', 'country': 'unknown',
            'save_observed': False, 'resume_field_id': 'resume', 'validation': [],
            'fields': [
                _field('name', 'name', 'Full name', 'textbox'),
                _field('why', 'why', 'Why Ashby?', 'textarea'),
                _field('resume', 'resume', 'Resume', 'file_upload'),
            ],
        }

    def open(self, url, **kwargs):
        self.calls.append('open')
        return {'retained': False}

    def ashby_observe(self):
        self.calls.append('ashby_observe')
        if self.mode == 'confirmation':
            return {'url': 'https://jobs.ashbyhq.com/synthetic/req-202/confirmation', 'kind': 'confirmation'}
        if self.mode == 'drift':
            return {'url': TARGET, 'kind': 'unknown'}
        return copy.deepcopy(self.snapshot)

    def ashby_fill(self, snapshot, raw, expected):
        self.calls.append('ashby_fill')
        if self.mode == 'conditional_hidden':
            from src.workflow.browser_bridge import BrowserToolError
            raise BrowserToolError('ashby_conditional_hidden', 'field hidden by condition')
        raw['value'] = expected
        for field in self.snapshot['fields']:
            if field['field_id'] == raw['field_id']:
                field['value'] = expected

    def ashby_attach(self, snapshot, raw, path, digest):
        self.calls.append('ashby_attach')
        name = Path(path).name
        raw['value'] = name
        raw['attachment_digest'] = digest
        for field in self.snapshot['fields']:
            if field['field_id'] == raw['field_id']:
                field['value'] = name
                field['attachment_digest'] = digest
        return {'attached_digest': digest, 'filename': name}

    def ashby_enter(self, snapshot):
        self.calls.append('ashby_enter')

    def answer_field(self, *args, **kwargs):
        self.calls.append('generic_fill')
        raise AssertionError('Ashby must never be filled through the generic loop')

    def page_state(self):
        return PageState(url=TARGET, active_headings=['Apply for this job'], buttons=['Submit application'])

    def list_fields(self):
        return [BrowserField(field_id='name', label='Name', control='textbox', required=True)]

    def validation_errors(self):
        return []

    def session_info(self):
        return {}

    def close(self):
        self.calls.append('close')


def test_normal_preparation_routes_ashby_drift_to_capability_handoff():
    bridge = MockAshbyBridge(mode='drift')
    result = ApplicationBrowserAgent(bridge, FixtureAnswerProvider({'Name': 'Synthetic'})).prepare(TARGET)
    assert bridge.calls == ['open', 'ashby_observe', 'close']
    assert 'generic_fill' not in bridge.calls
    assert result.status == 'NEEDS_INPUT'
    assert 'Ashby' in result.reason and not result.submitted


def test_owned_confirmation_blocks_before_any_action():
    bridge = MockAshbyBridge(mode='confirmation')
    result = ApplicationBrowserAgent(bridge, FixtureAnswerProvider({})).prepare(TARGET)
    assert result.status == 'BLOCKED', result.reason
    assert 'Reconcile' in result.reason and not result.submitted
    assert 'ashby_fill' not in bridge.calls


def test_happy_path_review_binds_country_unknown_and_no_save(tmp_path):
    bridge = MockAshbyBridge()
    answers = ApprovedAnswers(tmp_path)
    result = ApplicationBrowserAgent(bridge, answers).prepare(TARGET)
    assert result.status == 'READY_FOR_FINAL_REVIEW', result.reason
    assert result.review_verified and not result.submitted
    assert result.ashby_review['version'] == 1
    assert result.ashby_review['country'] == 'unknown'
    assert result.ashby_review['save_capability'] == 'none_observed'
    assert result.ashby_review['attachment_digest'] == answers.resume_digest
    assert 'browser-session only' in result.reason and 'not defaulted' in result.reason
    assert answers.authority_calls == [False]


def test_conditional_hidden_write_blocks_without_generic_fallback(tmp_path):
    bridge = MockAshbyBridge(mode='conditional_hidden')
    result = ApplicationBrowserAgent(bridge, ApprovedAnswers(tmp_path)).prepare(TARGET)
    assert result.status == 'BLOCKED', result.reason
    assert 'hidden by a condition' in result.reason and not result.submitted
    assert 'generic_fill' not in bridge.calls


def test_executor_rejects_legacy_ashby_replay_without_dedicated_review():
    plan = ApplicationPlan(plan_id='synthetic-plan', workflow_id='synthetic-workflow',
                           apply_url=TARGET, resume_digest='sha256:synthetic')
    result = ApplicationExecutor().execute(plan)
    assert result.status == STATUS_BLOCKED
    assert not result.browser_called
    assert 'Ashby' in result.reason


def test_final_review_projection_and_approval_request_require_manual_ashby_handoff():
    from src.workflow.approval_readiness import final_readiness
    from src.workflow.previews import application_plan_review

    plan = ApplicationPlan(plan_id='synthetic-plan', workflow_id='synthetic-workflow',
                           apply_url=TARGET, resume_digest='sha256:synthetic')
    blockers = final_readiness(None, plan)
    assert any('Ashby' in blocker for blocker in blockers)
    view = application_plan_review(plan)
    assert view['submission_ready'] is False
    assert 'Ashby' in view['manual_handoff']
