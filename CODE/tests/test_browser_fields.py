"""Phase 2 unit tests: normalized field models, page fingerprints, label guards.

Pure Python, hermetic, no browser.
"""

from __future__ import annotations

import unittest

from workflow.browser_models import (
    Blocker,
    BrowserField,
    PageState,
    ValidationIssue,
    is_continue_label,
    is_submit_label,
    page_fingerprint,
)


def _payload(url="http://x/a", labels=("First name",), buttons=("Next",)):
    return {
        "url": url,
        "headings": ["Apply"],
        "frames": [
            {
                "id": "main",
                "fields": [
                    {"label": label, "control": "textbox", "name": "f", "tag": "input", "visible": True, "options": []}
                    for label in labels
                ],
            }
        ],
        "buttons": list(buttons),
        "dialogs": [],
        "validation": [],
    }


class FingerprintTests(unittest.TestCase):
    def test_deterministic(self) -> None:
        self.assertEqual(page_fingerprint(_payload()), page_fingerprint(_payload()))

    def test_changes_with_label(self) -> None:
        self.assertNotEqual(page_fingerprint(_payload()), page_fingerprint(_payload(labels=("Last name",))))

    def test_changes_with_new_field(self) -> None:
        self.assertNotEqual(
            page_fingerprint(_payload(labels=("A",))),
            page_fingerprint(_payload(labels=("A", "B"))),
        )

    def test_changes_with_button(self) -> None:
        self.assertNotEqual(page_fingerprint(_payload()), page_fingerprint(_payload(buttons=("Submit application",))))

    def test_changes_with_validation(self) -> None:
        base = _payload()
        changed = _payload()
        changed["validation"] = ["Email is required."]
        self.assertNotEqual(page_fingerprint(base), page_fingerprint(changed))

    def test_ignores_hidden_fields(self) -> None:
        base = _payload(labels=("A",))
        other = _payload(labels=("A",))
        other["frames"][0]["fields"].append(
            {"label": "Hidden", "control": "textbox", "name": "h", "tag": "input", "visible": False, "options": []}
        )
        self.assertEqual(page_fingerprint(base), page_fingerprint(other))

    def test_hex16(self) -> None:
        fp = page_fingerprint(_payload())
        self.assertEqual(len(fp), 16)
        int(fp, 16)


class LabelGuardTests(unittest.TestCase):
    def test_submit_labels(self) -> None:
        for label in ("Submit application", "Submit", "Apply", "Send application", "Complete application", "Finish and submit"):
            self.assertTrue(is_submit_label(label), label)

    def test_apply_now_is_submit_but_entry_anchors_are_not(self) -> None:
        # G4 session 2 (TRI/Lever live, 2026-10-11): the Lever entry anchor
        # text reads "Apply for this Job" — it must NOT read as a final
        # submission, or the allowEntryApply click path is dead. "Apply now"
        # stays a submit-class control (submit-hint list, no entry escape).
        self.assertTrue(is_submit_label("Apply now"), "bare apply-now stays in the submit class")
        for label in ("Apply for this job", "Apply for this role", "Apply for this position"):
            self.assertFalse(is_submit_label(label), label)

    def test_non_submit_labels(self) -> None:
        for label in ("Next", "Continue", "Save and continue", "Review application", "Back", "Upload resume"):
            self.assertFalse(is_submit_label(label), label)

    def test_continue_labels(self) -> None:
        for label in ("Next", "Continue", "Save and continue", "Review application"):
            self.assertTrue(is_continue_label(label), label)
        self.assertFalse(is_continue_label("Submit application"))

    def test_signup_labels_are_never_continue_labels(self) -> None:
        # The generic loop must never click an account-creation control, even when
        # the label also reads as a continue action.
        for label in ("Create account", "Create an account", "Register and continue",
                       "Continue to create account", "Sign up", "Next: create your account", "New user"):
            self.assertFalse(is_continue_label(label), label)


class SignInContinueLabelTests(unittest.TestCase):
    def test_sign_in_labels_are_never_continue_labels(self) -> None:
        # Mirror of the Node rule: a sign-in control that also says "continue" is not a continue control.
        for label in ("Sign In", "Sign In to continue", "Log in and continue", "Login to continue", "Sign in & continue"):
            self.assertFalse(is_continue_label(label), label)
        self.assertTrue(is_continue_label("Save and Continue"))


class ModelTests(unittest.TestCase):
    def test_field_requires_id(self) -> None:
        with self.assertRaises(Exception):
            BrowserField.model_validate({"label": "x"})

    def test_field_defaults(self) -> None:
        field = BrowserField.model_validate({"field_id": "f1"})
        self.assertEqual(field.control, "unknown")
        self.assertTrue(field.visible)
        self.assertEqual(field.frame, "main")

    def test_page_state_ignores_unknown(self) -> None:
        state = PageState.model_validate({"url": "http://x", "_raw": {"huge": True}})
        self.assertEqual(state.url, "http://x")

    def test_blocker_and_issue_models(self) -> None:
        blocker = Blocker.model_validate({"kind": "CAPTCHA_REQUIRED", "hint": "recaptcha"})
        self.assertEqual(blocker.kind, "CAPTCHA_REQUIRED")
        issue = ValidationIssue.model_validate({"message": "Email is required."})
        self.assertEqual(issue.message, "Email is required.")


if __name__ == "__main__":
    unittest.main()
