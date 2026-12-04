"""Workday duplicate check: requisition ID from a job URL, matched against My Applications text."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from src.workflow.application_preparation import STATUS_BLOCKED, ApplicationPreparationService
from src.workflow.workday_duplicate import find_existing_application, my_applications_url, requisition_id

PAX8 = "https://pax8inc.wd12.myworkdayjobs.com/en-US/pax8careers/job/Remote---US/Senior-Data-Engineer-II--Data-Platforms-_R-102384"
INGRAM = "https://ingrammicro.wd5.myworkdayjobs.com/IngramMicro/job/Irvine-CA-United-States-of-America/Data-Engineer---Financial-Intelligence_R-117481"
DTN = "https://dtn.wd1.myworkdayjobs.com/en-US/DTN_Careers/job/Platform-Engineer_R-003161-1"
PFIZER = "https://pfizer.wd1.myworkdayjobs.com/en-US/PfizerCareers/job/Data-Integration-Systems-DIS-Team-Lead_4964442-1"


class RequisitionIdTests(unittest.TestCase):
    def test_jr_identity_keeps_prefix_and_exact_row_status(self):
        from src.workflow.workday_duplicate import assess_applications
        url = 'https://acme.wd5.myworkdayjobs.com/Careers/job/Remote/Engineer_jr2027678'
        for suffix in ('', '/apply', '/apply/applyManually'):
            self.assertEqual(requisition_id(url + suffix), 'JR2027678')
        snapshot = {'authenticated': True, 'ready': True, 'complete': True, 'rows': [
            {'requisition_id': 'R-2027678', 'status': 'Submitted'},
            {'requisition_id': '2027678', 'status': 'Submitted'},
            {'requisition_id': 'jr02027678', 'status': 'Not Submitted'}]}
        self.assertEqual(assess_applications(url, snapshot).action, 'resume_draft')
        snapshot['rows'][-1]['status'] = 'Submitted'
        self.assertEqual(assess_applications(url, snapshot).action, 'submitted')
        self.assertEqual(find_existing_application(url, 'JR2027678 Not Submitted'), 'JR2027678')
        self.assertEqual(find_existing_application(url, 'R-2027678 or 2027678'), '')

    def test_extracts_the_requisition_from_each_tenant_url(self) -> None:
        self.assertEqual(requisition_id(PAX8), "R-102384")
        self.assertEqual(requisition_id(INGRAM), "R-117481")
        self.assertEqual(requisition_id(DTN), "R-003161")  # trailing -1 is a suffix, not part of the ID

    def test_url_without_a_requisition_yields_empty(self) -> None:
        self.assertEqual(requisition_id("https://example.wd1.myworkdayjobs.com/en-US/site/job/Some-Role"), "")
        self.assertEqual(requisition_id(""), "")


class NumericRequisitionTests(unittest.TestCase):
    def test_numeric_requisition_without_r_prefix_is_extracted(self) -> None:
        self.assertEqual(requisition_id(PFIZER), "4964442")

    def test_numeric_requisition_is_found_in_my_applications_text(self) -> None:
        page = "Data, Integration & Systems (DIS) Team Lead\n4964442\nApplication Received\nOctober 16, 2026"
        self.assertEqual(find_existing_application(PFIZER, page), "4964442")

    def test_numeric_requisition_inside_a_longer_number_is_not_a_match(self) -> None:
        self.assertEqual(find_existing_application(PFIZER, "Job Req 14964442 Submitted"), "")


class MyApplicationsUrlTests(unittest.TestCase):
    def test_locale_and_site_are_kept(self) -> None:
        self.assertEqual(
            my_applications_url(PFIZER),
            "https://pfizer.wd1.myworkdayjobs.com/en-US/PfizerCareers/userHome",
        )

    def test_site_without_locale_segment(self) -> None:
        self.assertEqual(
            my_applications_url(INGRAM),
            "https://ingrammicro.wd5.myworkdayjobs.com/IngramMicro/userHome",
        )

    def test_my_applications_url_is_accepted_as_is(self) -> None:
        user_home = "https://pfizer.wd1.myworkdayjobs.com/en-US/PfizerCareers/userHome"
        self.assertEqual(my_applications_url(user_home), user_home)

    def test_non_workday_url_yields_empty(self) -> None:
        self.assertEqual(my_applications_url("https://boards.greenhouse.io/acme/jobs/123"), "")
        self.assertEqual(my_applications_url("https://boards.greenhouse.io/acme/userHome"), "")


class ExistingApplicationTests(unittest.TestCase):
    def test_listed_requisition_is_found(self) -> None:
        page = "Senior Data Engineer II\nApplied 2026-10-01\nR-102384\nStatus: Submitted"
        self.assertEqual(find_existing_application(PAX8, page), "R-102384")

    def test_leading_zeros_do_not_matter(self) -> None:
        self.assertEqual(find_existing_application(DTN, "Platform Engineer\nR-3161\nSubmitted"), "R-003161")
        self.assertEqual(find_existing_application(DTN, "Platform Engineer\nR-003161\nSubmitted"), "R-003161")

    def test_different_requisition_is_not_a_match(self) -> None:
        page = "Data Engineer\nR-1023845\nR-102385\nSubmitted"
        self.assertEqual(find_existing_application(PAX8, page), "")

    def test_partial_number_inside_a_longer_id_is_not_a_match(self) -> None:
        self.assertEqual(find_existing_application(DTN, "Ref 13161 and R-13161"), "")

    def test_no_requisition_in_url_means_no_decision(self) -> None:
        self.assertEqual(find_existing_application("https://x.wd1.myworkdayjobs.com/en-US/s/job/Role", "R-102384"), "")

    def test_empty_page_text_is_no_match(self) -> None:
        self.assertEqual(find_existing_application(PAX8, ""), "")


class FakeBridge:
    def __init__(self, text: str = "", current: str = "", fail: bool = False) -> None:
        self.text = text
        self.current = current
        self.fail = fail
        self.opened: list[str] = []
        self.closed = 0

    def open(self, url, *, storage_state=None, session_id="", timeout_ms=30000):
        if self.fail:
            raise RuntimeError("browser down")
        self.opened.append(url)
        self.current = self.current or url
        return {"url": url}

    def current_url(self) -> str:
        return self.current

    def page_text(self) -> str:
        return self.text

    def close(self):
        self.closed += 1
        return {}


USER_HOME = "https://pfizer.wd1.myworkdayjobs.com/en-US/PfizerCareers/userHome"
MY_APPS_TEXT = "Data, Integration & Systems (DIS) Team Lead\n4964442\nApplication Received"


def _mock_store() -> mock.MagicMock:
    store = mock.MagicMock()
    store.record_workflow_events.return_value = 1  # the session tape reports rows written
    return store


def _service(bridge: FakeBridge, store: mock.MagicMock | None = None) -> ApplicationPreparationService:
    return ApplicationPreparationService(
        store or _mock_store(),
        bridge_factory=lambda _workflow: bridge,
        check_duplicates=True,
    )


class LateRenderBridge(FakeBridge):
    """Returns empty text for the first reads, like a Workday page still rendering."""

    def __init__(self, empty_reads: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self.empty_reads = empty_reads
        self.reads = 0

    def page_text(self) -> str:
        self.reads += 1
        return "" if self.reads <= self.empty_reads else self.text


class PartialRenderBridge(FakeBridge):
    """Shows only the page header for the first reads, then the full list."""

    def __init__(self, header_reads: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self.header_reads = header_reads
        self.reads = 0

    def page_text(self) -> str:
        self.reads += 1
        return "Welcome, Morgan Example\nMy Applications" if self.reads <= self.header_reads else self.text


class DuplicateHookTests(unittest.TestCase):
    def test_structured_not_submitted_target_is_resumable_even_with_other_submitted_rows(self) -> None:
        class SnapshotBridge(FakeBridge):
            def workday_applications_snapshot(self, job_url, **kwargs):
                return {'authenticated': True, 'complete': False, 'rows': [
                    {'requisition_id': '4964442', 'status': 'Not Submitted'},
                    {'requisition_id': '5000001', 'status': 'Submitted'}]}
        bridge = SnapshotBridge(text=MY_APPS_TEXT, current=USER_HOME)
        self.assertEqual(_service(bridge)._duplicate_requisition(None, 'wf-1', PFIZER), '')
        self.assertEqual(bridge.closed, 1)

    def test_header_rendered_before_the_list_is_not_taken_as_final(self) -> None:
        bridge = PartialRenderBridge(header_reads=2, text=MY_APPS_TEXT, current=USER_HOME)
        with mock.patch("src.workflow.application_preparation.time.sleep"):
            found = _service(bridge)._duplicate_requisition(None, "wf-1", PFIZER)
        self.assertEqual(found, "4964442")

    def test_text_that_renders_late_is_still_read(self) -> None:
        bridge = LateRenderBridge(empty_reads=3, text=MY_APPS_TEXT, current=USER_HOME)
        with mock.patch("src.workflow.application_preparation.time.sleep"):
            found = _service(bridge)._duplicate_requisition(None, "wf-1", PFIZER)
        self.assertEqual(found, "4964442")
        self.assertGreaterEqual(bridge.reads, 4)

    def test_listed_requisition_is_reported_and_bridge_is_closed(self) -> None:
        bridge = FakeBridge(text=MY_APPS_TEXT, current=USER_HOME)
        found = _service(bridge)._duplicate_requisition(None, "wf-1", PFIZER)
        self.assertEqual(found, "4964442")
        self.assertEqual(bridge.opened, [USER_HOME])
        self.assertEqual(bridge.closed, 1)

    def test_unlisted_requisition_proceeds(self) -> None:
        bridge = FakeBridge(text="Some other job\n5000001", current=USER_HOME)
        self.assertEqual(_service(bridge)._duplicate_requisition(None, "wf-1", PFIZER), "")

    def test_login_redirect_makes_no_decision(self) -> None:
        login = "https://pfizer.wd1.myworkdayjobs.com/en-US/PfizerCareers/login?redirect=x"
        bridge = FakeBridge(text=MY_APPS_TEXT, current=login)
        self.assertEqual(_service(bridge)._duplicate_requisition(None, "wf-1", PFIZER), "")

    def test_browser_failure_makes_no_decision(self) -> None:
        bridge = FakeBridge(fail=True)
        self.assertEqual(_service(bridge)._duplicate_requisition(None, "wf-1", PFIZER), "")
        self.assertEqual(bridge.closed, 1)

    def test_non_workday_url_never_opens_the_browser(self) -> None:
        bridge = FakeBridge(text=MY_APPS_TEXT)
        url = "https://boards.greenhouse.io/acme/jobs/123"
        self.assertEqual(_service(bridge)._duplicate_requisition(None, "wf-1", url), "")
        self.assertEqual(bridge.opened, [])

    def test_prepare_stops_before_the_agent_when_listed(self) -> None:
        bridge = FakeBridge(text=MY_APPS_TEXT, current=USER_HOME)
        store = _mock_store()
        store.load_graph_state.return_value = {"workflow": SimpleNamespace(jd=None, job_id="", execution_mode=None)}
        service = _service(bridge, store)
        # Destination proof has its own fixtures; this test isolates the duplicate
        # guard that must stop preparation before the browser agent runs.
        from destination_test_support import synthetic_proof
        service.job_lookup = lambda job_id: {'destination_resolution': synthetic_proof(PFIZER), 'job_revision_id': None}
        with mock.patch.object(service, "_set_status") as set_status, \
                mock.patch("src.agents.application_browser.ApplicationBrowserAgent.prepare") as agent_prepare:
            result = service.prepare("wf-1", apply_url=PFIZER)
        agent_prepare.assert_not_called()
        self.assertEqual(result.status, STATUS_BLOCKED)
        self.assertIn("4964442", result.reason)
        self.assertIn("4964442", set_status.call_args.kwargs["note"])
        self.assertEqual(bridge.opened, [USER_HOME])  # the job page itself was never opened


if __name__ == "__main__":
    unittest.main()
