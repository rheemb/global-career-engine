"""Browser tests for grid multi-select and separated application tracking controls."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

import src.workflow.ui_server as ui
from src.db.workflow_store import WorkflowStore
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import (
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
)
from src.workflow.human_interaction import HumanInteractionRouter

try:
    from playwright.sync_api import sync_playwright

    _PLAYWRIGHT = True
except Exception:  # pragma: no cover - optional dependency
    _PLAYWRIGHT = False


@unittest.skipUnless(_PLAYWRIGHT, "playwright not installed")
class StatusUITests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")
        self.ap = ApprovalService(self.store)
        for index in range(2):
            wf = WorkflowState(
                workflow_id=f"wf_{index}",
                execution_mode=ExecutionMode.UI,
                target_country=TargetCountry.US,
                destination_country_code="US",
                initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
            )
            self.store.ensure_case(wf)
            self.store.save_checkpoint(wf.workflow_id, wf.workflow_id, {"workflow": wf, "node_trace": []})
            self.store.set_workflow_status(wf.workflow_id, WorkflowStatus.PDF_GENERATED)
        self.ctx = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.ap,
            router=HumanInteractionRouter(self.store, telegram_enabled=False),
        )
        ui.set_ui_workflow_context(self.ctx)
        self.server = ui.make_server("127.0.0.1", 0, context=self.ctx)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        ui.set_ui_workflow_context(None)

    def _status(self, workflow_id: str) -> str:
        return next(c for c in self.store.list_cases() if c["workflow_id"] == workflow_id)["status"]

    def _page(self, browser):
        page = browser.new_page(viewport={"width": 1500, "height": 900})
        page.goto(f"http://127.0.0.1:{self.port}/#jobs", wait_until="networkidle")
        page.wait_for_selector("#rows tr[data-id]")
        return page

    def test_grid_has_select_checkbox_base_resume_and_no_inline_workflow_status(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = self._page(browser)
            self.assertEqual(page.locator("#rows .row-select").count(), 2)
            self.assertEqual(page.locator("#rows .row-status").count(), 0)
            self.assertEqual(page.locator("#rows .badge.pdf_generated").count(), 2)
            self.assertEqual(page.locator("th:has-text('Base Resume Used')").count(), 1)
            self.assertEqual(page.locator("#select-all").count(), 1)
            browser.close()

    def test_select_all_shows_bulk_bar_and_bulk_apply(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = self._page(browser)
            self.assertTrue(page.locator("#bulk-bar").is_hidden())
            page.locator("#select-all").check()
            self.assertTrue(page.locator("#bulk-bar").is_visible())
            self.assertIn("2", page.locator("#bulk-count").text_content())
            page.locator("#bulk-status").select_option("APPLIED")
            page.locator("#bulk-apply").click()
            page.wait_for_timeout(900)
            self.assertEqual(self._status("wf_0"), "APPLIED")
            self.assertEqual(self._status("wf_1"), "APPLIED")
            self.assertTrue(page.locator("#bulk-bar").is_hidden())
            browser.close()

    def test_inline_row_status_control_is_not_present(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = self._page(browser)
            self.assertEqual(page.locator('#rows .row-status[data-id="wf_0"]').count(), 0)
            self.assertEqual(self._status("wf_0"), "PDF_GENERATED")
            browser.close()

    def test_side_pane_status_control_is_not_present(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = self._page(browser)
            page.evaluate("openDrawer('wf_0')")
            page.wait_for_selector("#drawer[open]")
            self.assertEqual(page.locator("#drawer-status-select").count(), 0)
            self.assertEqual(self._status("wf_0"), "PDF_GENERATED")
            browser.close()

    def test_desktop_navigation_does_not_wrap(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for width in (1366, 1440, 1920):
                page = browser.new_page(viewport={"width": width, "height": 900})
                page.goto(f"http://127.0.0.1:{self.port}/#jobs", wait_until="networkidle")
                page.wait_for_selector("#rows tr[data-id]")
                heights = page.eval_on_selector_all(
                    "[data-nav]",
                    "els => els.map(e => e.getBoundingClientRect().height)",
                )
                self.assertTrue(heights, f"no nav links at {width}px")
                self.assertTrue(
                    all(h < 44 for h in heights),
                    f"nav wrapped at {width}px: {heights}",
                )
                # Primary role/company column keeps a readable width.
                primary = page.eval_on_selector(".primary-col", "e => e.getBoundingClientRect().width")
                self.assertGreater(primary, 280, f"primary column too narrow at {width}px")
                page.close()
            browser.close()

    def test_approvals_are_split_pending_and_history(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(f"http://127.0.0.1:{self.port}/#approvals", wait_until="networkidle")
            page.wait_for_selector("#approvals-body .panel")
            headings = page.eval_on_selector_all("#approvals-body h2", "els => els.map(e => e.textContent)")
            self.assertEqual(headings, ["Pending", "History"])
            browser.close()


if __name__ == "__main__":
    unittest.main()

