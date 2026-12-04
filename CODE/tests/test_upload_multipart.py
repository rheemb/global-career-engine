"""W0 upload-path tests: explicit multipart parsing (replaces ``cgi.FieldStorage``).

Exercises the HTTP layer end-to-end — real ``multipart/form-data`` bodies over a
loopback ``ThreadingHTTPServer`` — for both upload endpoints:

- ``POST /api/jobs/import-file`` with **xlsx** and **csv** files (the CSV is the
  golden round-trip control; openpyxl builds the xlsx fixture in-memory);
- ``POST /api/resumes/upload`` with a **docx** file (python-docx fixture),
  exercising filename preservation, parsing, and registry persistence through
  an isolated registry root.

The parser must keep the ``cgi.FieldStorage`` contract: blank text fields are
kept, the first occurrence of a repeated field wins, and file parts carry
``{"filename", "content_type", "content": bytes}`` with the client's filename
passed through unchanged. Hermetic: no network beyond 127.0.0.1, no real LLM,
and the base-resume registry root is redirected into a temp directory.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import workflow.ui_server as ui
from db.workflow_store import WorkflowStore
from workflow.approval_service import ApprovalService

CSV_BYTES = (
    b"Company,Job Title,URL\n"
    b"MultipartCo,Upload Engineer,https://jobs.example.com/1\n"
    b"UploadCorp,Multipart Analyst,\n"
)


def _xlsx_bytes() -> bytes:
    """Build a one-sheet xlsx job import in memory (openpyxl, no disk fixture)."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "jobs"
    ws.append(["Company", "Job Title", "URL"])
    ws.append(["ExcelCorp", "Upload Engineer", "https://jobs.example.com/x1"])
    ws.append(["ExcelCorp2", "Pipelines Analyst", ""])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _docx_bytes(text: str = "Multipart upload resume") -> bytes:
    """Build a minimal one-paragraph docx in memory (python-docx)."""
    import docx

    document = docx.Document()
    document.add_paragraph(text)
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def _multipart_body(fields: list[tuple[str, str | bytes, str | None]]) -> tuple[bytes, str]:
    """Encode ``(name, value, filename)`` parts into a multipart/form-data body.

    A ``filename`` of ``None`` encodes a plain text field; otherwise the part is
    a file upload carrying the given client filename.
    """
    boundary = "testboundary1234567890"
    chunks: list[bytes] = []
    for name, value, filename in fields:
        headers = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            headers += f'; filename="{filename}"'
            headers += "\r\nContent-Type: application/octet-stream"
        chunks.append(f"--{boundary}\r\n{headers}\r\n\r\n".encode("utf-8") + (value if isinstance(value, bytes) else value.encode("utf-8")) + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.registry_root = Path(self._tmp.name) / "base_resumes"
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.service = ApprovalService(self.store)
        self.router = object()  # UI uploads never route through Telegram

        def service_factory(_job: Any) -> Any:
            raise AssertionError("uploads must never start a workflow")

        def job_lookup(job_id: str) -> Any:
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": "https://example.com/job"} if job_id else None

        self.context = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.service,
            router=self.router,
            service_factory=service_factory,
            job_lookup=job_lookup,
        )
        self._original_registry_root = ui.BASE_RESUME_ROOT
        ui.BASE_RESUME_ROOT = self.registry_root
        self.addCleanup(self._restore_registry_root)
        self.server = ui.make_server("127.0.0.1", 0, context=self.context)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)

    def _restore_registry_root(self) -> None:
        ui.BASE_RESUME_ROOT = self._original_registry_root

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _post_multipart(self, path: str, fields: list[tuple[str, str | bytes, str | None]]) -> tuple[int, dict]:
        body, content_type = _multipart_body(fields)
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class MultipartUploadTests(_Base):
    def test_import_file_xlsx_round_trips_over_http(self) -> None:
        status, payload = self._post_multipart(
            "/api/jobs/import-file",
            [("file", _xlsx_bytes(), "jobs-upload.xlsx")],
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["filename"], "jobs-upload.xlsx")
        self.assertEqual(payload["parsed"]["valid"], 2)
        self.assertEqual(payload["intake"]["created"], 2)

    def test_import_file_csv_control_round_trips_over_http(self) -> None:
        status, payload = self._post_multipart(
            "/api/jobs/import-file",
            [("file", CSV_BYTES, "jobs-upload.csv")],
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["filename"], "jobs-upload.csv")
        self.assertEqual(payload["parsed"]["valid"], 2)

    def test_import_file_blank_text_fields_survive_alongside_files(self) -> None:
        status, payload = self._post_multipart(
            "/api/jobs/import-file",
            [
                ("note", "", None),  # blank field must survive (keep_blank_values)
                ("file", CSV_BYTES, "jobs-upload.csv"),
            ],
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["filename"], "jobs-upload.csv")

    def test_resume_upload_docx_registers_profile_with_client_filename(self) -> None:
        docx = _docx_bytes()
        status, payload = self._post_multipart(
            "/api/resumes/upload",
            [
                ("file", docx, "Rahim_Resume_US_DataEngineer.docx"),
                ("target_country", "US", None),
                ("target_domain", "data engineer", None),
            ],
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["status"], "registered")
        self.assertTrue(payload["profile_id"])

        stored = list(self.registry_root.glob("US_*_Rahim_Resume_US_DataEngineer.docx"))
        self.assertEqual(len(stored), 1, "the uploaded docx bytes must be stored under the registry root")
        self.assertEqual(stored[0].read_bytes(), docx)

        index = json.loads((self.registry_root / "_registry.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index), 1)
        self.assertEqual(index[0]["country_code"], "US")

    def test_malformed_multipart_is_a_client_error_not_a_crash(self) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/jobs/import-file",
            data=b"--realBoundary\r\n\r\n",
            headers={"Content-Type": "multipart/form-data; boundary=realBoundary"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                status, body = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])


class MultipartParserUnitTests(unittest.TestCase):
    """Direct contract tests for the cgi.FieldStorage replacement."""

    @staticmethod
    def _handler_for(content_type: str) -> Any:
        handler_cls = ui.make_handler()
        instance = object.__new__(handler_cls)  # skip __init__: no live socket needed
        instance.headers = {"Content-Type": content_type}
        return instance

    def test_file_and_field_contract(self) -> None:
        body, content_type = _multipart_body(
            [
                ("file", b"\x00\x01binary\xff", "report.xlsx"),
                ("title", "Data Engineer", None),
                ("blank", "", None),
            ]
        )
        parsed = self._handler_for(content_type)._parse_multipart(body)
        self.assertEqual(parsed["file"]["filename"], "report.xlsx")
        self.assertEqual(parsed["file"]["content_type"], "application/octet-stream")
        self.assertEqual(parsed["file"]["content"], b"\x00\x01binary\xff")
        self.assertEqual(parsed["title"], "Data Engineer")
        self.assertEqual(parsed["blank"], "")

    def test_duplicate_fields_first_wins(self) -> None:
        body, content_type = _multipart_body(
            [
                ("choice", "first", None),
                ("choice", "second", None),
            ]
        )
        parsed = self._handler_for(content_type)._parse_multipart(body)
        self.assertEqual(parsed["choice"], "first")

    def test_missing_boundary_is_rejected(self) -> None:
        with self.assertRaises(ui.BadRequest):
            self._handler_for("multipart/form-data")._parse_multipart(b"--x\r\n\r\n")
