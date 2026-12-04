"""Bounded Node document bridge (Phase 10).

Python orchestrates one-shot Node parsing of PDF/DOCX into a normalized
:class:`~ingestion.contracts.ParsedDocument`. The Node side
(``src/document-processor/parse-document.mjs``) uses ``pdf-parse`` / ``mammoth``;
this module never parses documents itself.

The runner is injectable so tests are hermetic (no Node, no files read): inject a
``runner`` returning a :class:`~ingestion.contracts.DocumentBridgeResponse`.

Properties: schema-versioned request/response, bounded timeout, ``shell=False``,
JSON on stdout, non-zero exit / bad JSON becomes a typed ``DocumentBridgeError``.
No page number is invented: PDF page is ``None`` unless the parser reports one.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

from src.ingestion.contracts import (
    DocumentBridgeRequest,
    DocumentBridgeResponse,
    ParsedDocument,
)

from src.paths import BROWSER_ROOT
DEFAULT_SCRIPT = BROWSER_ROOT / "parse-document.mjs"

Runner = Callable[[DocumentBridgeRequest], "DocumentBridgeResponse | dict[str, Any]"]


class DocumentBridgeError(RuntimeError):
    """Raised when the Node document bridge cannot produce a valid result."""


class DocumentBridge:
    def __init__(
        self,
        script_path: str | Path | None = None,
        *,
        node_bin: str | None = None,
        timeout: float = 30.0,
        runner: Runner | None = None,
    ) -> None:
        self.script_path = Path(script_path) if script_path else DEFAULT_SCRIPT
        self.node_bin = node_bin or os.environ.get("GCE_NODE_BIN", "node")
        self.timeout = float(timeout)
        self.runner = runner or self._subprocess_runner

    def parse(self, path: str | Path, *, request_id: str = "") -> ParsedDocument:
        source = Path(path)
        request = DocumentBridgeRequest(
            request_id=request_id or f"parse:{source.name}",
            operation="parse_document",
            source_path=str(source),
            target_format="",
        )
        response = self.runner(request)
        if isinstance(response, dict):
            try:
                response = DocumentBridgeResponse.model_validate(response)
            except Exception as exc:  # noqa: BLE001
                raise DocumentBridgeError(f"invalid bridge response: {exc}") from exc
        if not response.ok or response.document is None:
            raise DocumentBridgeError(response.error or "document bridge failed")
        return response.document

    def _subprocess_runner(self, request: DocumentBridgeRequest) -> DocumentBridgeResponse:
        if not self.script_path.exists():
            return DocumentBridgeResponse(request_id=request.request_id, ok=False, error=f"script not found: {self.script_path}")
        command = [self.node_bin, str(self.script_path), "--path", request.source_path, "--request", request.request_id]
        try:
            # Node emits UTF-8 JSON. Windows' default ANSI code page can both
            # corrupt source quotes and fail on multilingual/control characters.
            proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                  timeout=self.timeout, shell=False, cwd=str(self.script_path.parent))
        except Exception as exc:  # noqa: BLE001
            return DocumentBridgeResponse(request_id=request.request_id, ok=False, error=f"bridge subprocess failed: {exc}")
        line = (proc.stdout or "").strip().splitlines()
        if not line:
            return DocumentBridgeResponse(request_id=request.request_id, ok=False, error=(proc.stderr or "no output").strip()[:300])
        try:
            payload = json.loads(line[-1])
        except json.JSONDecodeError:
            return DocumentBridgeResponse(request_id=request.request_id, ok=False, error="invalid bridge output")
        try:
            return DocumentBridgeResponse.model_validate(payload)
        except Exception as exc:  # noqa: BLE001
            return DocumentBridgeResponse(request_id=request.request_id, ok=False, error=f"schema error: {exc}")


__all__ = ["DEFAULT_SCRIPT", "DocumentBridgeError", "DocumentBridge", "Runner"]
