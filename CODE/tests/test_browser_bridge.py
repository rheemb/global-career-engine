"""Phase 2 bridge tests: structured errors over the tool boundary.

Hermetic: scripted transports only, no Chromium. Proves transport death,
malformed output, and Node-side refusals surface as typed BrowserToolError
instead of opaque tracebacks.
"""

from __future__ import annotations

import unittest

from workflow.browser_bridge import BrowserBridge, BrowserToolError


class ExplodingTransport:
    def call(self, tool, params):
        raise ConnectionError("browser process gone")


class GarbageTransport:
    def call(self, tool, params):
        raise ValueError("not json {{{")


class RefusingTransport:
    def __init__(self, code="submit_not_allowed", details=None):
        self.code = code
        self.details = details or {}
        self.calls = []

    def call(self, tool, params):
        self.calls.append((tool, params))
        raise BrowserToolError(self.code, "refusing to click final-submission control", details=self.details)


class BridgeErrorTests(unittest.TestCase):
    def test_dead_transport_is_structured(self) -> None:
        bridge = BrowserBridge(transport=ExplodingTransport())
        with self.assertRaises(BrowserToolError) as ctx:
            bridge.page_state()
        self.assertEqual(ctx.exception.code, "bridge_failed")

    def test_malformed_transport_is_structured(self) -> None:
        bridge = BrowserBridge(transport=GarbageTransport())
        with self.assertRaises(BrowserToolError) as ctx:
            bridge.list_fields()
        self.assertEqual(ctx.exception.code, "bridge_failed")

    def test_submit_refusal_propagates_with_details(self) -> None:
        bridge = BrowserBridge(transport=RefusingTransport(details={"ready_for_final_review": True}))
        with self.assertRaises(BrowserToolError) as ctx:
            bridge.click(label="Submit application")
        self.assertEqual(ctx.exception.code, "submit_not_allowed")
        self.assertTrue(ctx.exception.details.get("ready_for_final_review"))
        self.assertEqual(bridge.error_model(ctx.exception).code, "submit_not_allowed")

    def test_error_message_is_single_line(self) -> None:
        error = BrowserToolError("browser_error", "line one\nline two\ntraceback here")
        self.assertNotIn("\n", str(error))


if __name__ == "__main__":
    unittest.main()
