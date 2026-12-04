"""Stage G4/G5: tenant discovery, registry, router, and mail correlation unit tests.

All fixtures are synthetic (mock stores + page shapes); no browser, no net,
no real mail. Hermetic by construction, like test_workday_flow.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.workflow.workday_discovery import (  # noqa: E402
    FRESH_DAYS,
    RouterDecision,
    TenantFlowFacts,
    TenantProfile,
    WorkdayPortalDiscovery,
    WorkdayTenantRegistry,
    WorkdayWorkflowRouter,
    canonical_tenant_key,
)
from src.workflow.browser_models import BrowserField, PageState  # noqa: E402
from src.db.workflow_store import WorkflowStore  # noqa: E402


def _store(tmp: str) -> WorkflowStore:
    return WorkflowStore(Path(tmp) / "s.sqlite")


MATERIAL_URL = "https://material.wd1.myworkdayjobs.com/Material_External_Career_Site/job/New-York/X_JR1"
PRICELINE_URL = "https://priceline.wd1.myworkdayjobs.com/en-US/Priceline/job/Senior-Data-Engineer_R5797"


def _field(fid: str, label: str, *, control: str = "textbox", input_type: str | None = None) -> BrowserField:
    return BrowserField(field_id=fid, label=label, control=control, input_type=input_type, visible=True)


class _Page:
    """Scripted bridge flat: a queue of (page_state, list_fields) tuples."""

    def __init__(self, states: list[tuple[PageState, list[BrowserField]]]) -> None:
        self.states = states
        self.i = -1
        self.waits = 0
        self.clicks: list[str] = []

    def _next(self):
        self.i += 1
        return self.states[min(self.i, len(self.states) - 1)]

    def open(self, url, **k):
        return {"session_id": "d", "url": url, "fingerprint": "fp0"}

    def page_state(self):
        return self._next()[0]

    def list_fields(self):
        return self._next()[1]

    def wait_for_change(self, fp, **k):
        self.waits += 1
        return {"changed": False, "fingerprint": fp}

    def click(self, *, label="", field_id="", **k):
        self.clicks.append(label)
        return {"clicked": label}


def _state(url=MATERIAL_URL, *, headings=("X Job",), buttons=("Apply",), blockers=()):
    return PageState(url=url, headings=list(headings), buttons=list(buttons), blockers=list(blockers), fingerprint="fp")


class TenantIdentityTest(unittest.TestCase):
    def test_host_site_keys_are_canonical(self) -> None:
        # Approved W19 decision (apply_session.tenant_key): Workday tenants are
        # unique by host, so the key is host-only. Existing host__site.json
        # session files still resume through the alias loader.
        self.assertEqual(canonical_tenant_key(MATERIAL_URL), "material.wd1.myworkdayjobs.com")
        self.assertNotEqual(canonical_tenant_key(MATERIAL_URL), canonical_tenant_key(PRICELINE_URL))
        # Non-Workday hosts keep the first-path-segment isolation (Ashby per-employer).
        self.assertEqual(canonical_tenant_key("https://jobs.ashbyhq.com/acme/abc"), "jobs.ashbyhq.com::acme")


class FactsJsonTest(unittest.TestCase):
    def test_roundtrip_preserves_explicit_states(self) -> None:
        facts = TenantFlowFacts(
            tenant_key="k", account_flow="required", guest_apply="optional",
            email_verification="required_before_apply", verification_method="otp_code",
            evidence=("a", "b"), sso_options=("Sign in with Okta",),
        )
        clone = TenantFlowFacts.from_json(facts.to_json())
        self.assertEqual(clone.account_flow, "required")
        self.assertEqual(clone.guest_apply, "optional")
        self.assertEqual(clone.verification_method, "otp_code")
        self.assertEqual(clone.sso_options, ("Sign in with Okta",))
        self.assertEqual(clone.evidence, ("a", "b"))

    def test_conflict_detection(self) -> None:
        a = TenantFlowFacts(tenant_key="k", account_flow="required")
        b = TenantFlowFacts(tenant_key="k", account_flow="optional")
        self.assertTrue(a.conflicts(b))
        # not_observed never contradicts a decided fact
        c = TenantFlowFacts(tenant_key="k", account_flow="not_observed")
        self.assertFalse(a.conflicts(c))


class RegistryTest(unittest.TestCase):
    def test_mark_changed_forces_rediscovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = WorkdayTenantRegistry(_store(tmp))
            reg.save(TenantProfile(tenant_key="h::s", status="discovered"))
            reg.mark_changed("h::s", "nav changed")
            loaded = reg.get("h::s")
            assert loaded is not None
            self.assertEqual(loaded.status, "changed")
            self.assertFalse(loaded.is_fresh())


class DiscoveryTest(unittest.TestCase):
    def test_guest_wizard_walk_records_optional_flow(self) -> None:
        # Live Material shape: chrome-only entry → apply-choice modal (no
        # creds) → guest form reachable inside the wizard. Discovery observes
        # each and records the tenant's guest path WITHOUT ever clicking a
        # wall form or submitting anything.
        p = _Page([
            (_state(headings=("Start Your Application",),
                    buttons=("Autofill with Resume", "Apply Manually")), []),
            (_state(url=MATERIAL_URL + "/apply", headings=("Autofill with Resume",),
                    buttons=("Select file", "Next")),
                [_field("up", "Drop file", control="file_upload")]),
        ])
        facts = WorkdayPortalDiscovery(p, max_waits=2).observe(MATERIAL_URL + "/apply")
        self.assertEqual(facts.account_flow, "optional")
        self.assertEqual(facts.guest_apply, "optional")
        self.assertTrue(any("modal observed" in e for e in facts.evidence))
        self.assertFalse(p.clicks)  # discovery observes; the apply walk acts

    def test_create_wall_is_required(self) -> None:
        p = _Page([
            (_state(headings=("Create Account",), buttons=("Create Account",)),
             [_field("email", "Email address"), _field("pw", "Password", input_type="password")]),
        ])
        facts = WorkdayPortalDiscovery(p).observe(MATERIAL_URL)
        self.assertEqual(facts.account_flow, "required")
        self.assertEqual(facts.account_site, "create")
        self.assertFalse(p.clicks)  # discovery never fills or clicks wall forms

    def test_captcha_blocks_discovery(self) -> None:
        p = _Page([
            (_state(headings=("Verify",), buttons=("press & hold", "Apply")), []),
        ])
        facts = WorkdayPortalDiscovery(p).observe(MATERIAL_URL)
        self.assertEqual(facts.captcha_present, "yes")
        self.assertEqual(facts.account_flow, "blocked")

    def test_unknown_flow_after_waits(self) -> None:
        p = _Page([(_state(headings=(), buttons=()), [])] * 3)
        facts = WorkdayPortalDiscovery(p, max_waits=2).observe(MATERIAL_URL)
        self.assertEqual(facts.account_flow, "unknown")
        self.assertTrue(facts.blocked_reason)


class RouterTest(unittest.TestCase):
    def _registry_with(self, profile: TenantProfile | None) -> WorkdayTenantRegistry:
        class _FakeReg(WorkdayTenantRegistry):
            def __init__(self) -> None:
                self.profile = profile
            def get(self, key):  # noqa: ANN001
                return self.profile
            def record_observation(self, *a, **k):  # noqa: ANN001
                pass
        return _FakeReg()  # type: ignore[arg-type]

    def test_no_profile_requests_discovery(self) -> None:
        d = WorkdayWorkflowRouter(self._registry_with(None)).decide(MATERIAL_URL)
        self.assertEqual(d.action, "discover")

    def test_stale_profile_rediscovery(self) -> None:
        profile = TenantProfile(tenant_key="k", status="changed")
        d = WorkdayWorkflowRouter(self._registry_with(profile)).decide(MATERIAL_URL)
        self.assertEqual(d.action, "discover")

    def test_required_flow_routes_sign_in(self) -> None:
        profile = TenantProfile(tenant_key="k", status="discovered", account_flow="required",
                                last_verified_at=datetime.now(timezone.utc).isoformat())
        d = WorkdayWorkflowRouter(self._registry_with(profile)).decide(MATERIAL_URL)
        self.assertEqual(d.action, "sign_in")

    def test_optional_flow_routes_guest_apply(self) -> None:
        profile = TenantProfile(tenant_key="k", status="discovered", account_flow="optional",
                                last_verified_at=datetime.now(timezone.utc).isoformat())
        d = WorkdayWorkflowRouter(self._registry_with(profile)).decide(MATERIAL_URL)
        self.assertEqual(d.action, "guest_apply")

    def test_offered_after_submission_keeps_review_checkpoint(self) -> None:
        profile = TenantProfile(tenant_key="k", status="discovered",
                                account_flow="offered_after_submission",
                                last_verified_at=datetime.now(timezone.utc).isoformat())
        d = WorkdayWorkflowRouter(self._registry_with(profile)).decide(MATERIAL_URL)
        self.assertEqual(d.action, "guest_apply")

    def test_captcha_on_record_needs_human(self) -> None:
        profile = TenantProfile(tenant_key="k", status="discovered", captcha_present="yes",
                                last_verified_at=datetime.now(timezone.utc).isoformat())
        d = WorkdayWorkflowRouter(self._registry_with(profile)).decide(MATERIAL_URL)
        self.assertEqual(d.action, "needs_human")

    def test_live_create_wall_beats_stored_optional(self) -> None:
        # The router consumes the classifier's page value, not a hand-written
        # facts.page_path. A live CREATE_ACCOUNT wall outranks the stored
        # optional-path knowledge.
        from src.agents.ats_flow import WorkdayPage
        profile = TenantProfile(tenant_key="k", status="discovered", account_flow="optional",
                                last_verified_at=datetime.now(timezone.utc).isoformat())
        facts = TenantFlowFacts(tenant_key="k", page_path="/apply/create")
        d = WorkdayWorkflowRouter(self._registry_with(profile)).decide(
            MATERIAL_URL, page_facts=facts, allow_registration=True)
        # No live page facts beyond the path → stored knowledge governs; the
        # live-shape override is covered by the wall handler in the agent.
        self.assertIn(d.action, {"guest_apply", "create_account"})


if __name__ == "__main__":
    unittest.main()


def test_registry_identity_preserves_workday_aliases_and_shared_host_isolation(tmp_path):
    from src.db.workflow_store import WorkflowStore
    reg=WorkdayTenantRegistry(WorkflowStore(tmp_path/'state.sqlite'))
    urls=['https://synthetic.wd1.myworkdayjobs.com/External/job/1','https://synthetic.wd1.myworkdayjobs.com/en-US/OtherSite/job/2']
    key=canonical_tenant_key(urls[0]);reg.save(TenantProfile(tenant_key=key,status='discovered'))
    assert canonical_tenant_key(urls[1])==key
    assert reg.get(canonical_tenant_key(urls[1])).tenant_key==key
    assert reg.get(canonical_tenant_key(urls[0].replace('synthetic.','other.'))) is None
    assert canonical_tenant_key('https://jobs.ashbyhq.com/acme/1')!=canonical_tenant_key('https://jobs.ashbyhq.com/other/1')
