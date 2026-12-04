"""Python side of the MCP-style browser-tool boundary (Phase 2).

:class:`BrowserBridge` spawns ``src/document-processor/browser-tools.mjs`` as a
persistent subprocess and speaks typed NDJSON tool calls (one JSON line per
call, one JSON line per result). Python never holds ATS selectors and never
executes page JavaScript; the Node process owns all DOM facts.

The transport is injectable so agent tests are hermetic (no Chromium): inject a
``transport`` implementing ``call(tool, params) -> dict``. Subprocess failures
surface as structured :class:`BrowserToolError` (never raw tracebacks).
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Protocol

from src.workflow.browser_models import (
    Blocker,
    BrowserField,
    BrowserToolErrorModel,
    PageState,
    ValidationIssue,
)

from src.paths import BROWSER_ROOT
from src.etl.content_boundary import SourceRole, as_data, label_untrusted
DEFAULT_SCRIPT = BROWSER_ROOT / "browser-tools.mjs"


class BrowserToolError(RuntimeError):
    """Structured browser-tool failure (typed code, no raw traceback)."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        first_line = str(message or "").splitlines()[0] if str(message or "").strip() else "browser tool failed"
        super().__init__(f"[{code}] {first_line[:500]}")
        self.code = code
        self.details = dict(details or {})


class BrowserTransport(Protocol):
    def call(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        ...


class StdioTransport:
    """Persistent ``browser-tools.mjs`` child process over NDJSON stdio."""

    def __init__(
        self,
        script_path: str | Path | None = None,
        *,
        node_bin: str | None = None,
        startup_timeout: float = 60.0,
        call_timeout: float = 90.0,
        env: dict[str, str] | None = None,
    ) -> None:
        self.script_path = Path(script_path) if script_path else DEFAULT_SCRIPT
        self.node_bin = node_bin or os.environ.get("GCE_NODE_BIN", "node")
        self.startup_timeout = float(startup_timeout)
        self.call_timeout = float(call_timeout)
        self.extra_env = dict(env or {})
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._next_id = 0

    def _ensure(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if not self.script_path.exists():
            raise BrowserToolError("bridge_failed", f"browser tools script not found: {self.script_path}")
        env = dict(os.environ)
        env.update(self.extra_env)
        # G4 session 2 (live TRI): Lever's JD carries non-ASCII (® / —);
        # Windows' default cp1252 child pipe decode crashed list_fields with
        # "'charmap' codec can't decode byte 0x9d". Force UTF-8 the full way:
        # the pipe encoding (above) AND the child's stdio assumption.
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        try:
            self._proc = subprocess.Popen(
                [self.node_bin, str(self.script_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                cwd=str(self.script_path.parent),
                env=env,
            )
        except Exception as exc:  # noqa: BLE001
            raise BrowserToolError("bridge_failed", f"cannot start browser tools: {exc}") from exc

    def call(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._ensure()
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            self._next_id += 1
            call_id = self._next_id
            try:
                self._proc.stdin.write(json.dumps({"id": call_id, "tool": tool, "params": params}) + "\n")
                self._proc.stdin.flush()
            except Exception as exc:  # noqa: BLE001
                raise BrowserToolError("bridge_failed", f"browser tools unreachable: {exc}") from exc
            line = self._read_line()
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BrowserToolError("bridge_failed", f"invalid browser tools output: {line[:200]}") from exc
        if not message.get("ok", False):
            error = message.get("error") or {}
            raise BrowserToolError(
                str(error.get("code") or "browser_error"),
                str(error.get("message") or "browser tool failed")[:500],
                details={k: v for k, v in error.items() if k not in {"code", "message"}},
            )
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def _read_line(self) -> str:
        assert self._proc is not None and self._proc.stdout is not None
        # ``readline`` blocks with no timeout, so read on a watchdog thread and
        # bound it by ``call_timeout``. On timeout the child is killed so later
        # calls spawn a fresh process instead of hanging on a dead pipe.
        box: queue.Queue = queue.Queue(maxsize=1)

        def _reader() -> None:
            try:
                assert self._proc is not None and self._proc.stdout is not None
                box.put(self._proc.stdout.readline())
            except Exception as exc:  # noqa: BLE001 - surface below
                box.put(exc)

        watcher = threading.Thread(target=_reader, daemon=True)
        watcher.start()
        watcher.join(timeout=max(0.1, float(self.call_timeout)))
        if watcher.is_alive():
            proc, self._proc = self._proc, None
            try:
                if proc is not None:
                    proc.kill()
            except Exception:  # noqa: BLE001
                pass
            raise BrowserToolError("bridge_timeout", f"browser tools timed out after {self.call_timeout}s")
        item = box.get_nowait()
        if isinstance(item, Exception):
            raise BrowserToolError("bridge_failed", f"browser tools unreachable: {item}")
        if not item:
            raise BrowserToolError("bridge_failed", "browser tools process exited")
        return item

    def shutdown(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(json.dumps({"id": 0, "tool": "shutdown", "params": {}}) + "\n")
                    proc.stdin.flush()
                except Exception:  # noqa: BLE001
                    pass
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


def _fields(payload: dict[str, Any]) -> list[BrowserField]:
    return [BrowserField.model_validate_json(_external_text(SourceRole.QUESTION, json.dumps(item, ensure_ascii=False)))
            for item in payload.get("fields", []) if isinstance(item, dict)]


def _external_text(role: SourceRole, text: str) -> str:
    """Preserve observations verbatim; source labels and bounds grant no action."""
    try:
        return as_data(label_untrusted(role, text))
    except (TypeError, ValueError):
        raise BrowserToolError("untrusted_content_bound", "external browser content exceeds its bound") from None


class BrowserBridge:
    """Typed client over a :class:`BrowserTransport`."""

    def __init__(self, transport: BrowserTransport | None = None, **transport_kwargs: Any) -> None:
        self.transport: BrowserTransport = transport or StdioTransport(**transport_kwargs)

    def _call(self, tool: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.transport.call(tool, params or {})
        except BrowserToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BrowserToolError("bridge_failed", f"browser transport failed: {exc}") from exc

    def open(self, url: str, *, session_id: str = "", storage_state: dict[str, Any] | None = None,
             timeout_ms: int = 30000, lever_preparation: bool = False,
             ashby_preparation: bool = False, icims_preparation: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {"url": url, "timeout_ms": timeout_ms}
        if lever_preparation:
            params["lever_preparation"] = True
        if ashby_preparation:
            params["ashby_preparation"] = True
        if icims_preparation:
            params["icims_preparation"] = True
        if session_id:
            params["session_id"] = session_id
        if storage_state is not None:
            params["storage_state"] = storage_state
        return self._call("open", params)

    def lever_observe(self) -> dict[str, Any]:
        return self._call("lever_observe")

    def lever_enter(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        return self._call("lever_enter", {"url": snapshot["url"], "entry_url": snapshot["entry_url"]})

    def lever_fill(self, snapshot: dict[str, Any], field: dict[str, Any], value: Any) -> dict[str, Any]:
        return self._call("lever_fill", {
            "url": snapshot["url"], "form_id": snapshot["form_id"], "field": field, "value": value,
        })

    def lever_attach(self, snapshot: dict[str, Any], field: dict[str, Any], path: str, digest: str) -> dict[str, Any]:
        return self._call("lever_attach", {
            "url": snapshot["url"], "form_id": snapshot["form_id"],
            "field": field, "file_path": path, "approved_digest": digest,
        })

    def ashby_observe(self) -> dict[str, Any]:
        return self._call("ashby_observe")

    def ashby_enter(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        return self._call("ashby_enter", {"url": snapshot["url"], "entry_url": snapshot["entry_url"]})

    def ashby_fill(self, snapshot: dict[str, Any], field: dict[str, Any], value: Any) -> dict[str, Any]:
        return self._call("ashby_fill", {
            "url": snapshot["url"], "form_id": snapshot["form_id"], "field": field, "value": value,
        })

    def ashby_attach(self, snapshot: dict[str, Any], field: dict[str, Any], path: str, digest: str) -> dict[str, Any]:
        return self._call("ashby_attach", {
            "url": snapshot["url"], "form_id": snapshot["form_id"],
            "field": field, "file_path": path, "approved_digest": digest,
        })

    def icims_observe(self) -> dict[str, Any]:
        return self._call("icims_observe")

    def icims_enter(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        return self._call("icims_enter", {"url": snapshot["url"], "entry_url": snapshot["entry_url"]})

    def icims_fill(self, snapshot: dict[str, Any], field: dict[str, Any], value: Any) -> dict[str, Any]:
        return self._call("icims_fill", {
            "url": snapshot["url"], "form_id": snapshot["form_id"], "field": field, "value": value,
        })

    def icims_attach(self, snapshot: dict[str, Any], field: dict[str, Any], path: str, digest: str) -> dict[str, Any]:
        return self._call("icims_attach", {
            "url": snapshot["url"], "form_id": snapshot["form_id"],
            "field": field, "file_path": path, "approved_digest": digest,
        })

    def snapshot(self) -> dict[str, Any]:
        return self._call("snapshot")

    def page_text(self) -> str:
        """Read-only visible text of the current page (bounded by the Node tool)."""
        return _external_text(SourceRole.PAGE_OBSERVATION, str(self._call("page_text").get("text") or ""))

    def review_values(self, questions: list[dict]) -> dict:
        # Never give the observer the expected answer; it must read the DOM.
        owned = [{k: q.get(k, '') for k in ('question_id', 'question', 'section')} for q in questions]
        return self._call('review_values', {'questions': owned})

    def edit_review_question(self, question: dict) -> dict:
        return self._call('edit_review_question', {k: question.get(k, '') for k in ('question_id', 'question', 'section')})

    def workday_applications_snapshot(self, job_url: str, *, expected_email: str = '') -> dict[str, Any]:
        """Read target-row statuses without navigating the active application."""
        return self._call('workday_applications', {'job_url': job_url, 'expected_email': expected_email, 'timeout_ms': 40000})

    def list_fields(self) -> list[BrowserField]:
        return _fields(self._call("list_fields"))

    def page_state(self) -> PageState:
        payload = json.dumps(self._call("page_state"), ensure_ascii=False)
        return PageState.model_validate_json(_external_text(SourceRole.PAGE_OBSERVATION, payload))

    def current_url(self) -> str:
        return str(self._call("current_url").get("url") or "")

    def workday_draft_entry(self, job_url: str, *, expected_email: str, activate: bool = False) -> dict[str, Any]:
        """Resolve the exact owned draft's public Continue action; never submit."""
        params={'job_url':job_url,'expected_email':expected_email,'timeout_ms':70000}
        if activate:params['activate']=True
        return self._call('workday_draft_entry',params)

    def answer_field(self, field_id: str, value: Any, *, timeout_ms: int = 15000,
                     source_reset: bool = False, workday_target_url: str = '') -> dict[str, Any]:
        params={"field_id":field_id,"value":value,"timeout_ms":timeout_ms}
        if source_reset:params['source_reset']=True
        if workday_target_url:
            params['workday_target_url'] = workday_target_url
        return self._call("answer_field",params)

    def workday_source_select(self, field_id: str, preferred: str, *, workday_target_url: str = '') -> dict[str, Any]:
        params = {'field_id': field_id, 'preferred': preferred}
        if workday_target_url:
            params['workday_target_url'] = workday_target_url
        return self._call('workday_source_select', params)

    def field_options(self, field_id: str) -> list[str]:
        """Observe a custom dropdown's current options without selecting one."""
        return self.field_options_snapshot(field_id)['options']

    def field_options_snapshot(self, field_id: str, query: str = "") -> dict[str, Any]:
        """Same probe as field_options, with active-popup completeness facts.

        ``query`` is forwarded as a search string for typeahead prompts
        (read-only: the tool Escapes without selecting)."""
        params: dict[str, Any] = {"field_id": field_id}
        if query:
            params["query"] = query
        result = self._call("field_options", params)
        return {'options': [str(x) for x in result.get('options', [])],
                'complete': bool(result.get('complete', True)),
                'diag': dict(result.get('diag') or {})}

    def workday_review_employment(self) -> dict[str, Any]:
        return self._call('workday_review_employment')

    def workday_history_snapshot(self) -> dict[str, Any]:
        """Read-only: section-owned Work Experience/Education cards (Step 8 Phase 8A)."""
        return self._call("workday_history_snapshot")

    def workday_history_act(self, action: dict[str, Any]) -> dict[str, Any]:
        """One scoped, read-back-verified history action (add, set, date, current, choose, options)."""
        return self._call("workday_history_act", dict(action))

    def dismiss_overlays(self) -> dict[str, Any]:
        """Dismiss cookie/consent banners and similar overlays (bounded, consent-class labels only).

        G4 session 2 (TRI live): the Lever privacy banner overlay intercepted
        the first apply-entry click. Call this once per page fingerprint
        before any click; it never touches submit-class controls.
        """
        return self._call("dismiss_overlays", {})

    def click(self, *, field_id: str = "", label: str = "", allow_entry_apply: bool = False,
              exact: bool = False) -> dict[str, Any]:
        """Click a uniquely matched control; ``exact`` disables label substring matching.

        ``allow_entry_apply`` is reserved for the Workday router's posting-entry
        Apply control. It never bypasses final-submission protection.
        """
        params: dict[str, Any] = {}
        if field_id:
            params["field_id"] = field_id
        if label:
            params["label"] = label
        if allow_entry_apply:
            params["allow_entry_apply"] = True
        if exact:
            params["exact"] = True
        return self._call("click", params)

    def continue_(self, *, timeout_ms: int = 10000) -> dict[str, Any]:
        return self._call("continue", {"timeout_ms": timeout_ms})

    def upload(self, field_id: str, file_path: str, *, approved_digest: str = "") -> dict[str, Any]:
        params = {"field_id": field_id, "file_path": file_path}
        if approved_digest:
            params["approved_digest"] = approved_digest
        return self._call("upload", params)

    def file_control(self, field_id: str) -> dict[str, Any]:
        """W12: deterministic file-slot classification (resume/cover_letter/other)."""
        return self._call("file_control", {"field_id": field_id})

    def workday_attachments_snapshot(self) -> dict[str, Any]:
        """Observe saved attachment widgets even when their picker is absent."""
        return self._call('workday_attachments_snapshot')

    def remove_duplicate_attachment(self, widget_id: str, filename: str, *, expected_count: int) -> dict[str, Any]:
        """Explicit operator recovery only; normal preparation never invokes it."""
        return self._call('remove_duplicate_attachment', {'widget_id': widget_id, 'filename': filename,
                                                         'expected_count': expected_count, 'keep_one': True})

    def navigate(self, url: str, *, timeout_ms: int = 30000) -> dict[str, Any]:
        """W6 (G16): open an activation link in the SAME browser session."""
        return self._call("navigate", {"url": url, "timeout_ms": timeout_ms})

    def validation_errors(self) -> list[ValidationIssue]:
        payload = self._call("validation_errors")
        return [ValidationIssue.model_validate(item) for item in payload.get("issues", []) if isinstance(item, dict)]

    def wait_for_change(self, last_fingerprint: str, *, timeout_ms: int = 10000) -> dict[str, Any]:
        return self._call("wait_for_change", {"last_fingerprint": last_fingerprint, "timeout_ms": timeout_ms})

    def screenshot(self, path: str = "") -> dict[str, Any]:
        return self._call("screenshot", {"path": path} if path else {})

    def session_info(self) -> dict[str, Any]:
        return self._call("session_info")

    def blockers(self) -> list[Blocker]:
        return list(self.page_state().blockers)

    def close(self) -> dict[str, Any]:
        try:
            return self._call("close")
        finally:
            shutdown = getattr(self.transport, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown()
                except Exception:  # noqa: BLE001
                    pass

    def error_model(self, error: BrowserToolError) -> BrowserToolErrorModel:
        return BrowserToolErrorModel(code=error.code, message=str(error)[:500], details=dict(error.details))


EventSink = Callable[[str, dict[str, Any]], None]


__all__ = [
    "BrowserBridge",
    "BrowserToolError",
    "BrowserTransport",
    "EventSink",
    "StdioTransport",
    "DEFAULT_SCRIPT",
]
