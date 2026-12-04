"""W12 ATS flow adapter tests — detect, hints, abstain-on-drift.

All hermetic: PageState/BrowserField doubles, no Chromium, no network.
"""

from __future__ import annotations

import unittest

from src.agents.ats_flow import AtsHints, detect_adapter, hints_for
from src.workflow.browser_models import BrowserField, PageState


def _page(*headings: str, buttons: tuple[str, ...] = ()) -> PageState:
    return PageState(url="https://x/", headings=list(headings), buttons=list(buttons), submit_buttons=list(buttons))


def _fields(*labels: str) -> list[BrowserField]:
    return [BrowserField(field_id=f"f{i}", label=label, control="textbox", visible=True) for i, label in enumerate(labels)]


class DetectionTest(unittest.TestCase):
    def test_untrusted_authorities_never_select_adapter(self) -> None:
        for url in (
            'https://evilgreenhouse.io.example.org/jobs/1',
            'https://notlever.co/acme/1', 'https://notashbyhq.com/acme/1',
            'https://jobs.lever.co./acme/1',
            'https://user@jobs.lever.co/acme/1',
            'https://jobs.levеr.co/acme/1',
            'https://jobs.lever.co\\@attacker.com/acme/1',
            'https://jobs.lever.co:bad/acme/1',
            'ftp://jobs.lever.co/acme/1',
        ):
            with self.subTest(url=url):
                self.assertIsNone(detect_adapter(url))

    def test_each_adapter_detects_its_host(self) -> None:
        self.assertEqual(detect_adapter("https://jobs.ashbyhq.com/acme/123").name, "ashby")
        self.assertEqual(detect_adapter("https://jobs.lever.co/acme/abc").name, "lever")
        self.assertEqual(detect_adapter("https://job-boards.greenhouse.io/acme/jobs/1").name, "greenhouse")
        # W13: the Workday tenant host is now owned by WorkdayAdapter (was the
        # generic floor in W12); unknown hosts still abstain.
        self.assertEqual(detect_adapter("https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/X").name, "workday")
        self.assertEqual(detect_adapter("https://example.com/careers"), None)

    def test_ashby_hints_on_application_form(self) -> None:
        hints = hints_for(
            "https://jobs.ashbyhq.com/acme/123",
            _page("Apply for this job", buttons=("Submit application",)),
            _fields("Full name", "Email"),
        )
        self.assertIsInstance(hints, AtsHints)
        assert hints is not None
        self.assertEqual(hints.adapter, "ashby")
        self.assertTrue(hints.is_application_form)
        self.assertIn("Submit application", hints.submit_labels)
        self.assertTrue(any("thank you" in m for m in hints.confirmation_markers))

    def test_abstain_on_drift_when_marker_absent(self) -> None:
        # An Ashby URL whose page lost every marker (redesign) → adapter abstains.
        hints = hints_for(
            "https://jobs.ashbyhq.com/acme/123",
            _page("Completely new redesign", buttons=("Send it",)),
            _fields("Something else"),
        )
        self.assertIsNone(hints)

    def test_lever_and_greenhouse_hints(self) -> None:
        lever = hints_for("https://jobs.lever.co/acme/abc", _page("Apply for this job", buttons=("Submit application",)), _fields("Name"))
        self.assertIsNotNone(lever)
        assert lever is not None
        self.assertEqual(lever.adapter, "lever")
        greenhouse = hints_for("https://job-boards.greenhouse.io/acme/jobs/1", _page("Apply for this job", buttons=("Submit Application",)), _fields("Name"))
        self.assertIsNotNone(greenhouse)
        assert greenhouse is not None
        self.assertEqual(greenhouse.adapter, "greenhouse")
        self.assertIn("Submit Application", greenhouse.submit_labels)

    def test_greenhouse_hints_surface_upload_skip_labels(self) -> None:
        from src.workflow.browser_models import BrowserField

        upload_field = BrowserField(field_id="resume", label="Resume", control="file_upload", visible=True)
        page = _page("Apply for this job", buttons=("Submit Application",))
        hints = hints_for(
            "https://job-boards.greenhouse.io/acme/jobs/1",
            page,
            [upload_field, BrowserField(field_id="q1", label="Custom question", control="textbox", visible=True)],
        )
        self.assertIsNotNone(hints)
        assert hints is not None
        self.assertEqual(hints.adapter, "greenhouse")
        self.assertIn("resume", hints.skip_field_labels)
        # Unknown ATS → no hints, and the generic loop behavior is the floor.
        self.assertIsNone(hints_for("https://careers.example.com/x", _page("Apply", buttons=("Submit application",)), _fields("Name")))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
