"""Phase 10 tests for the bounded Node document bridge.

Hermetic: an injected runner; no Node, no subprocess, no real documents.
"""

from __future__ import annotations

import unittest

from ingestion.contracts import DocumentBridgeResponse, ParseDiagnostic, ParsedDocument, SourceLocator
from ingestion.document_bridge import DocumentBridge, DocumentBridgeError


def _ok_runner(request):
    document = ParsedDocument(
        document_id="doc-1",
        source_filename="resume.pdf",
        source_format="pdf",
        document_digest="sha256:abc",
        sections={},
        plain_text="Alex Doe\n- Built Python pipelines",
        diagnostics=[ParseDiagnostic(attempt=1, method="pdf_parse", ok=True)],
    )
    return DocumentBridgeResponse(request_id=request.request_id, ok=True, document=document)


def _dict_runner(request):
    return {
        "schema_version": 1,
        "request_id": request.request_id,
        "ok": True,
        "document": {
            "document_id": "doc-2",
            "source_filename": "resume.docx",
            "source_format": "docx",
            "plain_text": "text",
        },
    }


def _error_runner(request):
    return DocumentBridgeResponse(request_id=request.request_id, ok=False, error="no text extracted")


class DocumentBridgeTests(unittest.TestCase):
    def test_parse_returns_document(self) -> None:
        bridge = DocumentBridge(runner=_ok_runner)
        document = bridge.parse("resume.pdf")
        self.assertEqual(document.source_format, "pdf")
        self.assertIn("Python", document.plain_text)
        # No page number is invented.
        self.assertIsNone(SourceLocator(document="resume.pdf").page)

    def test_dict_response_is_schema_validated(self) -> None:
        document = DocumentBridge(runner=_dict_runner).parse("resume.docx")
        self.assertEqual(document.source_format, "docx")
        self.assertEqual(document.parser_version, "document-bridge/v1")

    def test_error_response_raises(self) -> None:
        with self.assertRaises(DocumentBridgeError):
            DocumentBridge(runner=_error_runner).parse("empty.pdf")

    def test_missing_script_is_typed_failure(self) -> None:
        bridge = DocumentBridge(script_path="/nonexistent/parse-document.mjs", runner=None)
        # Subprocess runner returns a failed response; no exception leaks.
        from ingestion.contracts import DocumentBridgeRequest

        response = bridge._subprocess_runner(DocumentBridgeRequest(request_id="r", operation="parse_document", source_path="x.pdf"))
        self.assertFalse(response.ok)


if __name__ == "__main__":
    unittest.main()
