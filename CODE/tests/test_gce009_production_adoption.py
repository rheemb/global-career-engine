"""GCE-009 M3 production-caller adoption controls.

These exercise the real production caller path
``ApplicationPreparationService._application_check(resolve_draft_entry=True)``
with a synthetic bridge, proving the shared ``account_bound_draft_clearance``
seam — not the old bare ``verified_draft_entry_url`` call — decides draft
clearance. No browser, credential, employer, provider or network access is
used; all page evidence is constructed locally and every decision is
fail-closed.
"""
import pytest

from src.workflow.application_preparation import ApplicationPreparationService

EMAIL = "applicant@acme.invalid"
TARGET = "https://acme.wd1.myworkdayjobs.com/en-US/ACME_Careers/job/Data-Engineer_R-102283"
OTHER_TENANT = "https://other.wd1.myworkdayjobs.com/en-US/Other_Careers/job/Data-Engineer_R-102283"
USER_HOME = "https://acme.wd1.myworkdayjobs.com/en-US/ACME_Careers/userHome"


def snap(account=EMAIL, *, verified=True, row_id="R-102283", status="Not Submitted"):
    return {
        "authenticated": True,
        "ready": True,
        "complete": True,
        "account_identity": account,
        "account_verified": verified,
        "target_row_id": row_id,
        "draft_row_id": row_id if status == "Not Submitted" else "",
        "tab_stale": False,
        "rows": [{"requisition_id": "R-102283", "status": status}],
    }


def ent(*, url=TARGET, row_id="R-102283", verified=True, stale=False):
    return {
        "entry_verified": verified,
        "draft_entry_url": url,
        "account_identity": EMAIL,
        "account_verified": True,
        "target_row_id": row_id,
        "draft_row_id": row_id,
        "tab_stale": stale,
    }


class AdoptionBridge:
    """Synthetic bridge emitting the identity fields the real Node bridge emits."""

    def __init__(self, snapshot, entry):
        self._snapshot = snapshot
        self._entry = entry
        self.entry_calls = 0
        self.closed = 0

    def open(self, *a, **k):
        return None

    def close(self):
        self.closed += 1
        return {}

    def current_url(self):
        return USER_HOME

    def session_info(self):
        return {"storage_state": None}

    def workday_applications_snapshot(self, url, **kwargs):
        return dict(self._snapshot)

    def workday_draft_entry(self, url, **kwargs):
        self.entry_calls += 1
        return dict(self._entry)


@pytest.fixture
def service_factory(monkeypatch):
    import src.workflow.apply_session as sessions

    monkeypatch.setattr(sessions, "load_storage_state", lambda _: None)
    monkeypatch.setattr(sessions, "persist_storage_state", lambda *a, **k: True)
    # Account-memory recording is a durable side effect, not the clearance
    # decision under test; keep the control hermetic.
    monkeypatch.setattr(
        ApplicationPreparationService, "_remember_verified_account", lambda self, url: None
    )

    def make(bridge):
        return ApplicationPreparationService(
            store=None,
            bridge_factory=lambda _: bridge,
            portal_credentials={"email": EMAIL},
            check_duplicates=True,
        )

    return make


def test_production_caller_clears_identity_bound_draft(service_factory):
    bridge = AdoptionBridge(snap(), ent())
    check = service_factory(bridge)._application_check(None, "wf", TARGET, resolve_draft_entry=True)
    assert check.action == "resume_draft"
    assert check.authenticated is True
    assert check.resume_url == TARGET
    assert bridge.entry_calls == 1
    assert bridge.closed == 1


def test_production_path_invokes_the_shared_seam(service_factory, monkeypatch):
    import src.agents.ats_flow.workday as seam

    calls = []
    original = seam.account_bound_draft_clearance

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(seam, "account_bound_draft_clearance", spy)
    bridge = AdoptionBridge(snap(), ent())
    check = service_factory(bridge)._application_check(None, "wf", TARGET, resolve_draft_entry=True)
    assert check.resume_url == TARGET
    assert len(calls) == 1
    assert calls[0]["expected_account"] == EMAIL


@pytest.mark.parametrize("mutate,reason", [
    (lambda s, e: s.update(account_identity="other@acme.invalid"), "account"),
    (lambda s, e: s.update(account_verified=False), "freshly verified"),
    (lambda s, e: e.update(tab_stale=True), "stale tab"),
    (lambda s, e: e.update(draft_row_id=""), "row identity"),
    (lambda s, e: e.update(draft_entry_url=OTHER_TENANT), "exact requisition/site"),
    (lambda s, e: s.update(target_row_id="R-999"), "different row"),
])
def test_production_caller_blocks_unbound_evidence(service_factory, mutate, reason):
    observed, proof = snap(), ent()
    mutate(observed, proof)
    bridge = AdoptionBridge(observed, proof)
    check = service_factory(bridge)._application_check(None, "wf", TARGET, resolve_draft_entry=True)
    assert check.action == "unknown"
    assert check.resume_url == ""
    assert reason in check.reason


def test_legacy_bridge_without_identity_evidence_blocks(service_factory):
    # A bridge that omits the account/row/tab identity fields cannot clear a
    # draft: the adopted seam is fail-closed where the old path was permissive.
    observed = {"authenticated": True, "ready": True, "complete": True,
                "rows": [{"requisition_id": "R-102283", "status": "Not Submitted"}]}
    proof = {"entry_verified": True, "draft_entry_url": TARGET}
    bridge = AdoptionBridge(observed, proof)
    check = service_factory(bridge)._application_check(None, "wf", TARGET, resolve_draft_entry=True)
    assert check.action == "unknown"
    assert check.resume_url == ""


def test_non_draft_status_never_invokes_entry(service_factory):
    bridge = AdoptionBridge(snap(status="Submitted"), ent())
    check = service_factory(bridge)._application_check(None, "wf", TARGET, resolve_draft_entry=True)
    assert check.action == "submitted"
    assert check.resume_url == ""
    assert bridge.entry_calls == 0


def test_resolve_disabled_never_invokes_entry(service_factory):
    bridge = AdoptionBridge(snap(), ent())
    check = service_factory(bridge)._application_check(None, "wf", TARGET, resolve_draft_entry=False)
    assert check.action == "resume_draft"
    assert check.resume_url == ""
    assert bridge.entry_calls == 0
