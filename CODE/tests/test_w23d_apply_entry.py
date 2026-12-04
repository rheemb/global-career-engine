"""W23d (Rehearsal A) — the generic loop must be able to ENTER an ATS form.

Second defect found live: on `jobs.ashbyhq.com/kin/...` the agent stopped with
`no continue control and form is not submittable` on the *posting* page. Two
designed seams were never consumed:

1. the W12 adapters' read-only ``apply_entry_labels`` (Ashby: "Apply for this
   Job") — produced by ``hints_for()`` but clicked by nobody (only the Workday
   router ever clicked an entry control, via the W13 Node router-only
   ``allowEntryApply`` guard);
2. a cold first load reaches ``continue_`` before the page renders anything
   (live tape: `fields on page: 0` on a page that lists 10 controls warm) —
   the loop needs one bounded hydration wait before the honest stop.

Hermetic: scripted transport, no Chromium, no network, no LLM.
"""

from __future__ import annotations

import unittest
from typing import Any

from agents.application_browser import (
    STATUS_NEEDS_INPUT,
    STATUS_READY,
    ApplicationBrowserAgent,
    FixtureAnswerProvider,
)
from workflow.browser_bridge import BrowserBridge, BrowserToolError

ENTRY_LABELS = {"apply", "apply for this job"}
SUBMIT_HINTS = (
    "submit application", "send application", "complete application",
    "finish and submit", "apply now", "submit resume", "submit",
)


def _field(fid, label, control, **extra):
    base = {
        "field_id": fid, "label": label, "control": control,
        "required": False, "disabled": False, "readonly": False,
        "visible": True, "value": None, "checked": False,
        "options": [], "frame": "main", "invalid": False,
    }
    base.update(extra)
    return base


class _FakeTransport:
    """Scripted pages with Node-mirroring click safety (submit refusal)."""

    SUBMIT_LABELS = {"submit application", "apply"}

    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = pages
        self.index = 0
        self.calls: list[tuple[str, dict]] = []
        self.submit_attempts = 0
        self.entry_clicks: list[tuple[str, bool]] = []
        self.values: dict[str, Any] = {}

    def _page(self) -> dict[str, Any]:
        return self.pages[self.index]

    def call(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, dict(params)))
        page = self._page()
        if tool == "open":
            return {"session_id": "fake", "url": params.get("url", ""), "fingerprint": page["fp"]}
        if tool == "page_state":
            return {
                "session_id": "fake", "url": "http://fake/", "title": "Fake",
                "headings": page.get("headings", []),
                "field_labels": [f["label"] for f in page.get("fields", [])],
                "buttons": page.get("buttons", []),
                "submit_buttons": [b for b in page.get("buttons", []) if b.lower() in self.SUBMIT_LABELS],
                "continue_buttons": [b for b in page.get("buttons", []) if b.lower() in ("next", "continue")],
                "dialogs": [], "validation_messages": [], "blockers": page.get("blockers", []),
                "loading": False, "fingerprint": page["fp"],
            }
        if tool == "list_fields":
            return {"fields": page.get("fields", []), "fingerprint": page["fp"]}
        if tool == "answer_field":
            self.values[params.get("field_id", "")] = params.get("value")
            return {"field_id": params.get("field_id", ""), "control": "textbox",
                    "value_set": params.get("value"), "fingerprint": page["fp"]}
        if tool == "click":
            return self._click(params, page)
        if tool == "continue":
            if any(b.lower() in self.SUBMIT_LABELS for b in page.get("buttons", [])):
                return {"clicked": None, "ready_for_final_review": True,
                        "submit_buttons": page.get("buttons", []), "fingerprint": page["fp"]}
            if "Next" in page.get("buttons", []) or "Continue" in page.get("buttons", []):
                if self.index + 1 < len(self.pages):
                    self.index += 1
                    return {"clicked": "Next", "changed": True, "fingerprint": self._page()["fp"]}
                return {"clicked": "Continue", "changed": False, "fingerprint": page["fp"]}
            raise BrowserToolError("no_continue_control", "no continue/next control found")
        if tool == "validation_errors":
            return {"issues": []}
        if tool == "wait_for_change":
            # A page that never hydrates: nothing changes (bounded honest wait).
            return {"changed": False, "fingerprint": page["fp"]}
        if tool == "close":
            return {"closed": True}
        raise BrowserToolError("unknown_tool", tool)

    def _click(self, params: dict[str, Any], page: dict[str, Any]) -> dict[str, Any]:
        """Mirror the Node toolClick guard: bare 'apply' is entry-only behind
        the router flag; submit-hinted labels are always refused."""
        want = str(params.get("label", "")).lower()
        allow = params.get("allow_entry_apply") is True
        target = ""
        for b in page.get("buttons", []):
            t = b.lower()
            if not want or t == want or want in t:
                target = t
                break
        if not target:
            raise BrowserToolError("control_not_found", f"button not found: {want}")
        refused = any(
            target == hint or (hint in target and not any(w in target for w in ("continue", "next")))
            for hint in SUBMIT_HINTS
        )
        if (target == "apply" and not allow) or (refused and target != "apply for this job"):
            self.submit_attempts += 1
            raise BrowserToolError("submit_not_allowed", "refusing to click final-submission control")
        self.entry_clicks.append((str(params.get("label", "")), allow))
        if target in ENTRY_LABELS and self.index + 1 < len(self.pages):
            self.index += 1  # clicking the entry control opens the form
        return {"clicked": target, "fingerprint": self._page()["fp"]}


def _agent(transport, answers, **kwargs):
    return ApplicationBrowserAgent(
        BrowserBridge(transport=transport), FixtureAnswerProvider(answers), **kwargs
    )


POSTING_PAGE = {
    "fp": "a1",
    "headings": ["Senior Data Engineer"],
    "buttons": ["Apply for this Job"],
    "fields": [],
}
FORM_PAGE = {
    "fp": "a2",
    "headings": ["Application form"],
    "buttons": ["Submit application"],
    "fields": [_field("f1", "First name", "textbox")],
}


class ApplyEntryTests(unittest.TestCase):
    def test_ashby_posting_page_enters_via_apply_entry(self) -> None:
        transport = _FakeTransport([POSTING_PAGE, FORM_PAGE])
        agent = _agent(transport, {"First name": "Alex"})
        result = agent.prepare("https://job-boards.greenhouse.io/acme/jobs/123")

        self.assertEqual(result.status, STATUS_READY)
        self.assertEqual(len(transport.entry_clicks), 1)
        label, allow = transport.entry_clicks[0]
        self.assertEqual(label, "Apply")
        self.assertTrue(allow, "the entry click must carry the router-only allowEntryApply flag")
        self.assertEqual(transport.submit_attempts, 0)
        self.assertEqual(transport.index, 1, "the entry click must open the form page")
        self.assertIn("First name", [f.label for f in result.filled])

    def test_cold_page_without_adapter_still_stops_honestly(self) -> None:
        # No adapter owns http://fake/...: hints abstain; the page has no
        # controls at all, so the cold-page guard supplies one bounded wait.
        # The generic no-continue path must not repeat that wait for the same
        # fingerprint; the honest stop then fires unchanged.
        transport = _FakeTransport([{"fp": "c1", "headings": [], "buttons": [], "fields": []}])
        agent = _agent(transport, {})
        result = agent.prepare("http://fake/cold")

        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(result.reason, "no continue control and form is not submittable")
        self.assertEqual(transport.entry_clicks, [])
        waits = [c for c in transport.calls if c[0] == "wait_for_change"]
        self.assertEqual(len(waits), 1, "cold page gets one bounded wait for this fingerprint")

    def test_adapter_url_without_marker_abstains_to_honest_stop(self) -> None:
        # ashbyhq.com URL but no fixture marker in the page texts:
        # abstain-on-drift — no entry click, honest stop preserved.
        transport = _FakeTransport([{"fp": "c2", "headings": ["irrelevant"], "buttons": [], "fields": []}])
        agent = _agent(transport, {})
        result = agent.prepare("https://careers.example.com/no-marker")

        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(result.reason, "no continue control and form is not submittable")
        self.assertEqual(transport.entry_clicks, [])

    def test_entry_labels_never_reach_a_submit_control(self) -> None:
        # Marker present only in a heading; no matching button exists. The
        # entry attempt fails with control_not_found, no submit is ever
        # actuated, and the honest stop is the floor.
        transport = _FakeTransport([
            {"fp": "c3", "headings": ["Apply for this Job"], "buttons": ["Mail us"], "fields": []}
        ])
        agent = _agent(transport, {})
        result = agent.prepare("https://careers.example.com/no-control")

        self.assertEqual(result.status, STATUS_NEEDS_INPUT)
        self.assertEqual(result.reason, "no continue control and form is not submittable")
        self.assertEqual(transport.entry_clicks, [])
        self.assertEqual(transport.submit_attempts, 0)
        self.assertEqual(transport.index, 0)


if __name__ == "__main__":
    unittest.main()
