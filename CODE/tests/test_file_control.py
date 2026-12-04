"""W12 file-control tests — classifier policy, agent slot gate, attach echo, §2.8 reformat.

The Node module (ats-helpers.mjs) is exercised through node --check plus a
mirror-contract test here; the behavioral weight sits on the Python side
(agent slot policy + verification), which is hermetic by design.
"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from src.agents.application_browser import (
    ApplicationBrowserAgent,
    FixtureAnswerProvider,
    NeedsInputForField,
    _echo_matches,
)
from src.workflow.browser_models import BrowserField, PageState

ATS_HELPERS = Path(__file__).resolve().parents[1] / "browser" / "ats-helpers.mjs"


class NodeModuleTest(unittest.TestCase):
    def test_ats_helpers_module_is_valid_and_pure(self) -> None:
        result = subprocess.run(
            ["node", "--check", str(ATS_HELPERS)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_classifier_contract_matches_node_tables(self) -> None:
        """Run the real Node classifier over the policy table (no Chromium)."""
        script = """
        import { classify_file_control, echo_matches, match_confirmation } from './CODE/browser/ats-helpers.mjs';
        const cases = [
          [{ label: 'Resume/CV', accept: '' }, 'resume', true],
          [{ label: '', contextParts: ['Drop files here', 'heading:Resume / CV / Cover Letter / Other Attachments'] }, 'resume', true],
          [{ label: 'Cover letter for your CV' }, 'cover_letter', true],
          [{ label: 'Upload your CV', accept: '.pdf' }, 'resume', true],
          [{ label: 'Cover letter', accept: '.pdf,.doc' }, 'cover_letter', true],
          [{ label: 'Motivation letter (optional)', accept: '' }, 'cover_letter', true],
          [{ label: 'Portfolio', accept: '.pdf' }, 'other', true],
          [{ label: 'Upload file', accept: '.doc,.docx' }, 'other', false],
        ];
        for (const [meta, kind, pdfOk] of cases) {
          const out = classify_file_control(meta);
          if (out.kind !== kind || out.pdf_compatible !== pdfOk) {
            console.error(`FAIL ${JSON.stringify(meta)} -> ${out.kind}/${out.pdf_compatible}`);
            process.exit(1);
          }
        }
        if (echo_matches('Morgan_CV.pdf', 'C:/uploads/morgan_cv.PDF') !== true) { console.error('echo fail'); process.exit(1); }
        if (echo_matches(null, 'x.pdf') !== null) { console.error('echo null fail'); process.exit(1); }
        const m = match_confirmation(['Your application was submitted successfully.']);
        if (!m.matched) { console.error('confirm fail'); process.exit(1); }
        console.log('node-contract OK');
        """
        result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("node-contract OK", result.stdout)


class _FakeBridge:
    """Bridge double with configurable file_control + upload behavior."""

    def __init__(self, controls: dict[str, dict], upload_results: dict[str, list] | None = None) -> None:
        self.controls = controls
        self.upload_results = upload_results or {}
        self.upload_calls: list[tuple[str, str]] = []
        self.answered: list[tuple[str, object]] = []

    def file_control(self, field_id: str) -> dict:
        return self.controls[field_id]

    def upload(self, field_id: str, file_path: str) -> dict:
        self.upload_calls.append((field_id, file_path))
        seq = self.upload_results.get(field_id) or [{}]
        result = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(result, Exception):
            raise result
        return result

    def answer_field(self, field_id, value, timeout_ms=15000):
        self.answered.append((field_id, value))
        return {}

    # Minimal loop surface (one page, then stall → honest stop)
    def open(self, url, session_id="", storage_state=None, timeout_ms=30000):
        return {"url": url, "session_id": session_id, "fingerprint": "fp"}

    def page_state(self):
        return PageState(url="https://x/", fingerprint="fp", submit_buttons=[])

    def list_fields(self):
        return self._fields

    _fields: list[BrowserField] = []

    def validation_errors(self):
        return []

    def continue_(self, timeout_ms=10000):
        return {"changed": False}

    def wait_for_change(self, last_fingerprint, timeout_ms=10000):
        return {"changed": False}

    def session_info(self):
        return {}

    def close(self):
        pass

    def navigate(self, url, timeout_ms=30000):
        return {}


def _run_one_page(bridge: _FakeBridge, fields: list[BrowserField], answers: dict):
    bridge._fields = fields
    agent = ApplicationBrowserAgent(bridge, FixtureAnswerProvider(answers))
    return agent.prepare("https://x/apply")


class AgentSlotPolicyTest(unittest.TestCase):
    def test_pending_or_unverified_upload_is_not_retried_into_a_duplicate(self) -> None:
        from src.workflow.browser_bridge import BrowserToolError
        for code in ('upload_pending', 'upload_unverified'):
            with self.subTest(code=code):
                bridge = _FakeBridge(controls={'f_resume': {'kind': 'resume', 'pdf_compatible': True, 'accept': '.pdf'}},
                    upload_results={'f_resume': [BrowserToolError(code, 'existing upload item not verified')]})
                fields = [BrowserField(field_id='f_resume', label='Resume/CV', control='file_upload', visible=True)]
                preparation = _run_one_page(bridge, fields, {'resume/cv': 'C:/r/tailored.pdf'})
                self.assertEqual(len(bridge.upload_calls), 1)
                self.assertTrue(any(need.field_id == 'f_resume' for need in preparation.needs))

    def test_resume_goes_only_to_resume_slot(self) -> None:
        bridge = _FakeBridge(
            controls={
                "f_resume": {"kind": "resume", "pdf_compatible": True, "accept": ".pdf"},
                "f_cover": {"kind": "cover_letter", "pdf_compatible": True, "accept": ".pdf"},
            }
        )
        fields = [
            BrowserField(field_id="f_resume", label="Resume/CV", control="file_upload", visible=True),
            BrowserField(field_id="f_cover", label="Cover letter", control="file_upload", visible=True),
        ]
        preparation = _run_one_page(bridge, fields, {"resume/cv": "C:/r/tailored.pdf"})
        # Only the resume slot got the file.
        self.assertEqual([c[0] for c in bridge.upload_calls], ["f_resume"])
        # Cover letter became an honest Needs Input (no vault cover letter).
        self.assertTrue(any(n.field_id == "f_cover" for n in preparation.needs))

    def test_other_slot_needs_input(self) -> None:
        bridge = _FakeBridge(controls={"f_port": {"kind": "other", "pdf_compatible": True, "accept": ".pdf"}})
        fields = [BrowserField(field_id="f_port", label="Portfolio", control="file_upload", visible=True)]
        preparation = _run_one_page(bridge, fields, {})
        self.assertEqual(bridge.upload_calls, [])
        self.assertTrue(any(n.field_id == "f_port" for n in preparation.needs))
        self.assertIn("manual decision", preparation.needs[0].reason)

    def test_docx_only_form_refuses_pdf_honestly(self) -> None:
        bridge = _FakeBridge(controls={"f_resume": {"kind": "resume", "pdf_compatible": False, "accept": ".doc,.docx"}})
        fields = [BrowserField(field_id="f_resume", label="Resume/CV", control="file_upload", visible=True)]
        preparation = _run_one_page(bridge, fields, {"resume/cv": "C:/r/tailored.pdf"})
        self.assertEqual(bridge.upload_calls, [])
        self.assertTrue(any("non-PDF" in n.reason for n in preparation.needs))

    def test_attach_echo_mismatch_retries_then_stops(self) -> None:
        bridge = _FakeBridge(
            controls={"f_resume": {"kind": "resume", "pdf_compatible": True, "accept": ""}},
            upload_results={
                "f_resume": [
                    {"echoed_name": "something_else.pdf"},  # first: mismatch
                    {"echoed_name": "tailored.pdf"},        # retry: match
                ]
            },
        )
        fields = [BrowserField(field_id="f_resume", label="Resume/CV", control="file_upload", visible=True)]
        preparation = _run_one_page(bridge, fields, {"resume/cv": "C:/r/tailored.pdf"})
        self.assertEqual(len(bridge.upload_calls), 2)  # one retry
        self.assertFalse(any(n.field_id == "f_resume" for n in preparation.needs))

    def test_attach_failed_twice_becomes_needs_input(self) -> None:
        from src.workflow.browser_bridge import BrowserToolError

        bridge = _FakeBridge(
            controls={"f_resume": {"kind": "resume", "pdf_compatible": True, "accept": ""}},
            upload_results={
                "f_resume": [
                    BrowserToolError("attach_failed", "attach failed: input.files is empty"),
                    BrowserToolError("attach_failed", "attach failed: input.files is empty"),
                ]
            },
        )
        fields = [BrowserField(field_id="f_resume", label="Resume/CV", control="file_upload", visible=True)]
        preparation = _run_one_page(bridge, fields, {"resume/cv": "C:/r/tailored.pdf"})
        self.assertEqual(len(bridge.upload_calls), 2)
        self.assertTrue(any(n.field_id == "f_resume" for n in preparation.needs))

    def test_legacy_bridge_without_file_control_still_uploads(self) -> None:
        class LegacyBridge(_FakeBridge):
            def file_control(self, field_id):  # pragma: no cover - absent path
                raise BrowserToolError("unknown_tool", "no such tool")

        from src.workflow.browser_bridge import BrowserToolError

        bridge = LegacyBridge(controls={})
        fields = [BrowserField(field_id="f_resume", label="Resume/CV", control="file_upload", visible=True)]
        preparation = _run_one_page(bridge, fields, {"resume/cv": "C:/r/tailored.pdf"})
        self.assertEqual(len(bridge.upload_calls), 1)  # degrade, never break
        self.assertFalse(any(n.field_id == "f_resume" for n in preparation.needs))


class EchoMatchTest(unittest.TestCase):
    def test_python_mirror_matches_node_semantics(self) -> None:
        self.assertTrue(_echo_matches("tailored.pdf", "C:/r/tailored.PDF"))
        self.assertTrue(_echo_matches("morgan_cv(1).pdf", "C:/r/morgan_cv.pdf"))  # stem match
        self.assertFalse(_echo_matches("other.docx", "C:/r/tailored.pdf"))
        self.assertFalse(_echo_matches("", "C:/r/tailored.pdf"))  # no echo shown → False (mismatch ⇒ retry path)


class ReformatTest(unittest.TestCase):
    """§2.8: one deterministic phone reformat when validation complains."""

    def test_phone_country_code_is_stripped_once(self) -> None:
        class ValidatingBridge(_FakeBridge):
            def __init__(self) -> None:
                super().__init__(controls={})
                self.rounds = 0
                self.phone_values: list[str] = []
                self.fields = [
                    BrowserField(field_id="f_phone", label="Phone Number", control="textbox", visible=True),
                    BrowserField(field_id="f_code", label="Country Phone Code", control="combobox", value="+1", visible=True),
                ]

            def list_fields(self):
                return self.fields

            def validation_errors(self):
                # First sweep complains (page wants 10 digits), then clears.
                self.rounds += 1

                class Issue:
                    message = "Enter a 10-digit telephone number"

                return [] if self.rounds > 1 else [Issue()]

            def answer_field(self, field_id, value, timeout_ms=15000):
                if field_id == "f_phone":
                    self.phone_values.append(str(value))
                return {}

        bridge = ValidatingBridge()
        agent = ApplicationBrowserAgent(bridge, FixtureAnswerProvider({"phone number": "+202-555-0101"}))
        preparation = agent.prepare("https://x/apply")
        # First fill used the approved answer verbatim; the separately observed
        # country-code control supplies evidence to strip +1, leaving national digits.
        self.assertEqual(bridge.phone_values, ["+202-555-0101", "5258789850"])
        # Sweep runs: initial + post-reformat verification (+ the loop's final
        # check) — the contract that matters: validation CLEARED after the one
        # reformat, and the stop reason is the fake's no-advance stall, NOT a
        # validation failure (no second retry, no validation-persist stop).
        self.assertGreaterEqual(bridge.rounds, 2)
        self.assertNotIn("validation errors persist", preparation.reason or "")
        self.assertNotIn("validation", (preparation.reason or "").lower())

    def test_sensitive_fields_are_never_refromatted(self) -> None:
        class ValidatingBridge(_FakeBridge):
            def __init__(self) -> None:
                super().__init__(controls={})
                self.rounds = 0
                self.refills = 0

            def list_fields(self):
                return [BrowserField(field_id="f_ssn", label="Social Security Number", control="textbox", visible=True)]

            def validation_errors(self):
                self.rounds += 1

                class Issue:
                    message = "Invalid format"

                return [Issue()]

            def answer_field(self, field_id, value, timeout_ms=15000):
                self.refills += 1
                return {}

        bridge = ValidatingBridge()
        preparation = ApplicationBrowserAgent(bridge, FixtureAnswerProvider({"social security number": "123-45-6789"})).prepare("https://x/apply")
        self.assertEqual(bridge.refills, 1)  # the original fill only — no reformat
        self.assertEqual(preparation.status, "NEEDS_INPUT")  # honest two-round stop


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
