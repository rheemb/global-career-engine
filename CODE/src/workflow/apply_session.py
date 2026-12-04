"""W11 apply-session vocabulary — durable session-state events + storage-state helper.

Session states (APPLY_QUEUED → APPLY_RUNNING → WAITING_OTP → TAKEOVER →
NEEDS_INPUT → READY_FOR_FINAL_REVIEW → BLOCKED/FAILED) are *session states*,
recorded as durable workflow events with actor ``APPLY_SESSION``. They never
replace the canonical :class:`WorkflowStatus`; the UI projects them into the
drawer's session tape and the grid chip text. The safety spine is untouched:
submission still requires the digest-bound ``APPLICATION_SUBMIT`` approval.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.paths import default_operational_dir

EVENT_TYPE = "APPLY_SESSION_EVENT"

SESSION_QUEUED = "APPLY_QUEUED"
SESSION_RUNNING = "APPLY_RUNNING"
SESSION_WAITING_OTP = "WAITING_OTP"
SESSION_TAKEOVER = "TAKEOVER"
SESSION_NEEDS_INPUT = "NEEDS_INPUT"
SESSION_READY = "READY_FOR_FINAL_REVIEW"
SESSION_BLOCKED = "BLOCKED"
SESSION_FAILED = "FAILED"

#: Map a terminal preparation status to the session state it records.
STATE_BY_RESULT_STATUS = {
    "NEEDS_INPUT": SESSION_NEEDS_INPUT,
    "READY_FOR_FINAL_REVIEW": SESSION_READY,
    "BLOCKED": SESSION_TAKEOVER,
    "FAILED": SESSION_FAILED,
}


def host_of(url: str) -> str:
    """Lowercased host of an application URL (per-host singleton key)."""
    try:
        return urlparse(str(url or "")).netloc.lower()
    except Exception:  # noqa: BLE001 - a malformed URL is a skip, not a crash
        return ""


def _url_suffix(agent_event: dict[str, Any]) -> str:
    """W23g: page path on the tape line — which page an event happened on.

    Tape messages are globally deduped, so identical "fields on page: 23"
    lines from different pages were indistinguishable when diagnosing the
    workday navigation loop (GE live: which page fed back to the posting?).
    """
    url = str(agent_event.get("url") or "")
    if not url:
        return ""
    try:
        path = urlparse(url).path or "/"
    except Exception:  # noqa: BLE001
        return ""
    return f" @ {path[:90]}"


def _flatten(agent_event: dict[str, Any]) -> str:
    """Metadata-only tape: portal text can embed a committed private value."""
    name = str(agent_event.get("event") or "")
    messages = {
        "validation_failed": "validation errors on page",
        "blocker_detected": "page blocker: agent stops for human",
        "page_changed": "page changed",
        "next_step": "no page change",
        "fields_discovered": "fields discovered on page",
        "page_opened": "page opened",
        "page_snapshotted": "",
        "field_filled": "field filled",
        "field_action_completed": "field action completed",
        "browser_error": "browser action failed; review required",
        "upload_failed": "upload failed; review required",
        "field_resolved": "field resolved",
        "question_recorded": "question needs your answer",
        "browser_session_started": "browser session started",
        "ready_for_final_review": "reached final review; submit control not actuated",
        "stall_stopped": "stopped: page is not changing",
        "apply_entry_click": "clicked apply entry",
        "sign_in_attempt": "sign-in wall: filling locally stored credentials",
        "sign_in_entry_click": "opening the sign-in form",
        "sign_in_submitted": "sign-in submitted",
        "create_account_attempt": "create-account: filling locally stored credentials",
        "create_account_entry_click": "opening the create-account form",
        "create_account_submitted": "create-account submitted",
        "takeover_required": "takeover: human review required",
        "router_render_waited": "waiting for the page to finish rendering",
    }
    if name == "workday_state":
        state = str(agent_event.get("state") or "")
        allowed = {"sign_in", "create_account", "apply_choice", "application", "review",
                   "verification", "posting", "unknown", "blocked"}
        return "workday state: " + (state if state in allowed else "review required")
    if name in {"apply_choice_recorded", "apply_choice_replayed"}:
        choice = str(agent_event.get("choice") or "")
        choices = {"Apply with my resume", "Apply manually", "Use my last application"}
        verb = "replayed" if name.endswith("replayed") else "recorded"
        return f"apply choice {verb}: " + (choice if choice in choices else "selection observed")
    return messages.get(name, "agent event observed")


def _session_projection(message: str) -> str:
    """Fail closed for free-form notes; retain states and known progress metadata."""
    for state in (SESSION_QUEUED, SESSION_RUNNING, SESSION_WAITING_OTP, SESSION_TAKEOVER,
                  SESSION_NEEDS_INPUT, SESSION_READY, SESSION_BLOCKED, SESSION_FAILED):
        if message == state or message.startswith(state + " — "):
            return state + (" — waiting_state_lost" if "waiting_state_lost" in message else "")
    if message.startswith("session_resumed:"):
        return "session_resumed: " + storage_state_note()
    if message.startswith("session_saved:"):
        return "session_saved: the next Go Apply run on this employer re-enters signed-in"
    readiness = re.fullmatch(
        r"review readiness: (Review independently verified|questionnaire complete, Review title not observed); "
        r"plan v([1-9][0-9]*) ready for final review; submit not actuated", message,
    )
    if readiness:
        # These are internal state/version fields, never portal answer text.
        return (f"review readiness: {readiness[1]}; plan v{int(readiness[2])} "
                "ready for final review; submit not actuated")
    for prefix in ("tenant router:", "tenant router skipped:", "duplicate check skipped:",
                   "application preflight:", "phase boundary stop:", "review readiness:"):
        if message.startswith(prefix):
            return prefix + " event recorded; review private application details"
    static = {
        "plan built — request APPLICATION_SUBMIT approval when ready",
        "phase scope: 8C disclosures authorized (explicit-answer policy to verified Review)",
        "phase scope: 8B-only (disclosures/self-identification deferred at boundary)",
    }
    return message if message in static else "session update; review private application details"


def record_session_event(store: Any, workflow_id: str, message: str, *, dedupe_part: str = "", _projected: bool = False) -> bool:
    """Append one APPLY_SESSION_EVENT row (idempotent via deterministic event_id)."""
    message = str(message or "").strip()
    if not message:
        return False
    message = message if _projected else _session_projection(message)
    entry: dict[str, Any] = {"event_type": EVENT_TYPE, "actor": "APPLY_SESSION", "message": message[:500]}
    if dedupe_part:
        # Retain only a validated execution UUID; free-form notes are private.
        run_id = dedupe_part.rsplit(":", 1)[-1]
        if len(run_id) != 32 or not all(c in "0123456789abcdef" for c in run_id):
            run_id = ""
        entry["dedupe"] = message + (":" + run_id if run_id else "")
    try:
        written = store.record_workflow_events(workflow_id, [entry])
    except Exception:  # noqa: BLE001 - the tape must never break preparation
        return False
    return written > 0


def record_state(store: Any, workflow_id: str, state: str, *, note: str = "", run_token: str = "") -> bool:
    """Record one session-state transition (e.g. APPLY_RUNNING — headed run)."""
    suffix = f" — {note}" if note else ""
    token = f":{run_token}" if run_token else ""
    return record_session_event(store, workflow_id, f"{state}{suffix}", dedupe_part=f"state:{state}{token}")


def record_agent_event(store: Any, workflow_id: str, agent_event: dict[str, Any]) -> None:
    """Persist one agent-loop event into the durable tape (best effort)."""
    try:
        record_session_event(store, workflow_id, _flatten(agent_event), _projected=True)
    except Exception:  # noqa: BLE001 - observability never breaks the run
        pass


def record_preparation_result(store: Any, workflow_id: str, preparation: Any) -> None:
    """Record agent events + the terminal session state for one preparation run."""
    for agent_event in list(getattr(preparation, "events", None) or []):
        record_agent_event(store, workflow_id, agent_event)
    status = str(getattr(preparation, "status", "") or "")
    state = STATE_BY_RESULT_STATUS.get(status, "")
    # W11: a verification wall is the OTP wait, not a generic takeover — the
    # Gmail OTP reader / activation-link flow resumes it automatically.
    if status == "BLOCKED" and str(getattr(preparation, "blocker", "") or "") == "VERIFICATION_REQUIRED":
        state = SESSION_WAITING_OTP
    if state:
        note = str(getattr(preparation, "reason", "") or "")[:180]
        # Distinct browser executions can finish with the same blocker text.
        # A new APPLY_QUEUED must never become the latest session state just
        # because the repeated terminal event was deduplicated away.
        record_state(store, workflow_id, state, note=note, run_token=uuid.uuid4().hex)
        if state == SESSION_READY:
            record_session_event(
                store,
                workflow_id,
                "plan built — request APPLICATION_SUBMIT approval when ready",
                dedupe_part=f"plan:{getattr(preparation, 'plan_id', '')}",
            )


# ---------------------------------------------------------------------------
# W16: liveness heartbeat + staleness watchdog (plan 11 §4.2)
# ---------------------------------------------------------------------------

HEARTBEAT_EVENT_TYPE = "APPLY_SESSION_HEARTBEAT"
HEARTBEAT_INTERVAL_SECONDS = 30.0
STALE_SESSION_SECONDS = 180.0

#: States where the MACHINE is expected to make progress; only these go stale.
LIVE_MACHINE_STATES = (SESSION_RUNNING, SESSION_WAITING_OTP)

_KNOWN_STATES = (
    SESSION_QUEUED,
    SESSION_RUNNING,
    SESSION_WAITING_OTP,
    SESSION_TAKEOVER,
    SESSION_NEEDS_INPUT,
    SESSION_READY,
    SESSION_BLOCKED,
    SESSION_FAILED,
)

_logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _age_seconds(now_iso: str, then_iso: str) -> float:
    """Seconds between two ISO stamps (negative/garbage input reads as fresh)."""
    try:
        now_dt = datetime.fromisoformat(str(now_iso))
        then_dt = datetime.fromisoformat(str(then_iso))
    except (TypeError, ValueError):
        return 0.0
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    if then_dt.tzinfo is None:
        then_dt = then_dt.replace(tzinfo=timezone.utc)
    return (now_dt - then_dt).total_seconds()


def _storage_persistence_opt_out() -> bool:
    """W19: session persistence is default-on; the operator opts out with 0."""
    return str(os.environ.get("GCE_APPLY_PERSIST_SESSIONS", "")).strip().lower() in {"0", "false", "no", "off"}


class SessionHeartbeat:
    """Durable liveness signal while a Go Apply session is driven by the machine.

    Emits ``APPLY_SESSION_HEARTBEAT`` events (a separate event type on
    purpose: the tape and health projections filter ``APPLY_SESSION_EVENT``
    and must never render plumbing). The event payload is minute-bucketed so
    ``record_workflow_events``' deterministic id keeps at most one row per
    minute per workflow — even across process restarts.

    ``GCE_APPLY_HEARTBEAT_SECONDS`` tunes the cadence; ``0`` disables. The
    heartbeat thread is daemon-owned and always stopped in the caller's
    ``finally`` — a crashed preparation leaves no live thread behind.
    """

    def __init__(
        self,
        store: Any,
        workflow_id: str,
        *,
        interval_seconds: float | None = None,
        now: Any = None,
    ) -> None:
        self._store = store
        self._workflow_id = str(workflow_id)
        if interval_seconds is not None:
            interval = float(interval_seconds)
        else:
            raw = str(os.environ.get("GCE_APPLY_HEARTBEAT_SECONDS", "") or "").strip()
            try:
                interval = float(raw) if raw else HEARTBEAT_INTERVAL_SECONDS
            except ValueError:
                interval = HEARTBEAT_INTERVAL_SECONDS
        self._interval = interval
        self._now = now or _utc_now_iso
        self._last_bucket = ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self._interval > 0

    def emit(self) -> bool:
        """Write one heartbeat row (minute-deduped). Returns True when written."""
        if not self.enabled:
            return False
        ts = str(self._now())
        bucket = ts[:16]  # YYYY-MM-DDTHH:MM — the dedupe granularity
        if bucket == self._last_bucket:
            return False
        self._last_bucket = bucket
        entry = {
            "event_type": HEARTBEAT_EVENT_TYPE,
            "actor": "APPLY_SESSION",
            "message": f"heartbeat {bucket}",
            "occurred_at": ts,
        }
        try:
            return self._store.record_workflow_events(self._workflow_id, [entry]) > 0
        except Exception:  # noqa: BLE001 - observability never breaks the run
            return False

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            self.emit()

    def start(self) -> "SessionHeartbeat":
        if not self.enabled:
            return self
        self.emit()
        self._thread = threading.Thread(target=self._loop, name=f"apply-heartbeat-{self._workflow_id}", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)


def _fail_canonical_if_running(store: Any, workflow_id: str) -> None:
    """Flip the canonical status RUNNING → FAILED (and nothing else).

    The session tape records the watchdog call regardless; the canonical
    workflow is only touched when it is still ``RUNNING`` — a workflow already
    waiting for approval, ready for review, or reconciling is never disturbed
    (safety officer rule: the watchdog must not invent state).
    """
    try:
        state = store.load_graph_state(workflow_id) or {}
        workflow = state.get("workflow")
        if workflow is None:
            return
        from src.workflow.domain import ErrorCategory, WorkflowError, WorkflowStatus

        status_value = getattr(getattr(workflow, "status", None), "value", getattr(workflow, "status", None))
        if str(status_value) != "RUNNING":
            return
        workflow = workflow.model_copy(deep=True)
        workflow.status = WorkflowStatus.FAILED
        workflow.updated_at = _utc_now_iso()
        prior_errors = list(getattr(workflow, "errors", []) or [])
        workflow.errors = [
            *prior_errors,
            WorkflowError(
                stage="PREPARE_APPLICATION",
                category=ErrorCategory.EXECUTION,
                retryable=False,
                safe_message="waiting_state_lost: the apply session stopped sending heartbeats; resume the application to continue",
            ),
        ]
        store.save_checkpoint(workflow.workflow_id, workflow.thread_id or workflow.workflow_id, {**state, "workflow": workflow}, command_id="apply-session-watchdog")
    except Exception:  # noqa: BLE001 - the watchdog never takes the worker down
        _logger.warning("apply-session watchdog: canonical status flip failed for %s", workflow_id)


def sweep_stale_apply_sessions(store: Any, *, now: str = "", stale_seconds: float | None = None) -> int:
    """Fail live machine-paced sessions whose heartbeat went silent (W16).

    A session whose latest state is ``APPLY_RUNNING`` / ``WAITING_OTP`` and
    whose last heartbeat or state event is older than ``stale_seconds``
    (default 180s; ``GCE_APPLY_STALE_SECONDS`` overrides) is marked
    ``FAILED — waiting_state_lost`` on the tape, and the canonical workflow
    flips ``RUNNING → FAILED`` so the /failures card shows it. ``TAKEOVER``
    and ``NEEDS_INPUT`` are human-paced and never go stale; queued, ready,
    and terminal states are exempt by definition. Returns the number of
    sessions acted on. Idempotent: the FAILED state it records exempts the
    session from every later sweep.
    """
    if stale_seconds is None:
        raw = str(os.environ.get("GCE_APPLY_STALE_SECONDS", "") or "").strip()
        try:
            stale_seconds = float(raw) if raw else STALE_SESSION_SECONDS
        except ValueError:
            stale_seconds = STALE_SESSION_SECONDS
    now_iso = str(now) if now else _utc_now_iso()
    try:
        rows = store.list_events()
    except Exception:  # noqa: BLE001 - a broken read must not kill the worker
        return 0

    latest: dict[str, dict[str, str]] = {}
    for row in rows:
        event_type = str(row.get("event_type") or "")
        if event_type not in (EVENT_TYPE, HEARTBEAT_EVENT_TYPE):
            continue
        workflow_id = str(row.get("workflow_id") or "")
        occurred = str(row.get("occurred_at") or "")
        slot = latest.setdefault(workflow_id, {"state": "", "state_ts": "", "hb_ts": ""})
        if event_type == HEARTBEAT_EVENT_TYPE:
            if occurred > slot["hb_ts"]:
                slot["hb_ts"] = occurred
            continue
        try:
            import json as _json

            payload = _json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        message = str(payload.get("message") or "")
        state = next((known for known in _KNOWN_STATES if message.startswith(known)), "")
        if not state:
            continue
        if occurred > slot["state_ts"]:
            slot["state"] = state
            slot["state_ts"] = occurred

    acted = 0
    for workflow_id, slot in latest.items():
        if slot["state"] not in LIVE_MACHINE_STATES:
            continue
        last_activity = max(slot["state_ts"], slot["hb_ts"])
        silent_for = _age_seconds(now_iso, last_activity) if last_activity else float("inf")
        if silent_for <= stale_seconds:
            continue
        note = f"{SESSION_FAILED} — waiting_state_lost (no heartbeat for {int(max(0.0, silent_for))}s)"
        record_session_event(store, workflow_id, note, dedupe_part=f"state:{SESSION_FAILED}:waiting_state_lost:{last_activity}")
        _fail_canonical_if_running(store, workflow_id)
        acted += 1
    return acted


# ---------------------------------------------------------------------------
# Storage-state persistence (per ATS host; sessions survive process restarts)
# ---------------------------------------------------------------------------


def _persistence_enabled() -> bool:
    # W19 ('continue tomorrow'): persistence is now default-on — resume is the
    # everyday path, not a flag hunt. Opt-out only (GCE_APPLY_PERSIST_SESSIONS=0).
    # The legacy opt-in value "1" keeps its meaning (persistence on).
    return not _storage_persistence_opt_out()


def sessions_dir() -> Path:
    override = str(os.environ.get("GCE_APPLY_SESSION_DIR", "") or "").strip()
    if override:
        return Path(override)
    return Path(default_operational_dir()) / "apply_sessions"


def _safe_host(host: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "-.") else "_" for ch in host)[:120]


def tenant_key(url: str) -> str:
    """W19: the per-tenant session key — host + first URL path segment.

    Ashby hosts are shared across employers (``jobs.ashbyhq.com/<company>``),
    so a bare host would leak one employer's session cookies into another
    employer's run (plan 11 §1.3 "per-tenant session isolation"). Workday
    tenants are already unique by host. Greenhouse embeds share one slot,
    which is safe: a fresh session always wins and saves over the shared
    file, and embeds carry no durable tenant session.
    """
    host = host_of(url)
    if not host:
        return ""
    if (urlparse(str(url or '')).hostname or '').lower().endswith('.myworkdayjobs.com'):
        return _safe_host(host)
    path = str(urlparse(str(url or "")).path or "").strip("/")
    first_segment = path.split("/", 1)[0] if path else ""
    slug = "".join(ch if (ch.isalnum() or ch in "-._") else "_" for ch in first_segment)[:60]
    return f"{_safe_host(host)}::{slug}" if slug else _safe_host(host)


def _legacy_session_path(host: str) -> Path:
    return sessions_dir() / f"{_safe_host(host)}.json"


def _tenant_session_path(key: str) -> Path:
    """Filesystem-safe file name for a tenant key (``host::slug``)."""
    safe = "".join(ch if (ch.isalnum() or ch in "-._") else "_" for ch in key)[:180]
    return sessions_dir() / f"{safe}.json"


def persist_storage_state(url: str, storage_state: Any) -> str:
    """Save the browser storage state for this ATS tenant. Returns the path or ''.

    W19: keyed per tenant (host + first path segment) so Ashby sessions stay
    isolated per employer. Best effort by construction: a failed save returns
    '' and the next run starts cold — never an error.
    """
    if not _persistence_enabled():
        return ""
    key = tenant_key(url)
    if not key:
        return ""
    if not isinstance(storage_state, dict) or not storage_state:
        return ""
    try:
        directory = sessions_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = _tenant_session_path(key)
        path.write_text(
            json.dumps(
                {"host": key, "saved_at": datetime.now(timezone.utc).isoformat(), "storage_state": storage_state},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return str(path)
    except Exception:  # noqa: BLE001 - persistence is best effort, never load-bearing
        return ""


def load_storage_state(url: str) -> dict[str, Any] | None:
    """Load the persisted storage state for this ATS tenant, or ``None``.

    W19: reads the tenant-keyed file first, falling back to the W15 per-host
    file so sessions saved before this stage still resume.
    """
    if not _persistence_enabled():
        return None
    host = host_of(url)
    if not host:
        return None
    if (urlparse(str(url or '')).hostname or '').lower().endswith('.myworkdayjobs.com'):
        # Workday accounts are host-owned. Locale/site presentation must not
        # split a freshly authenticated session into unrelated cookie files.
        paths={_tenant_session_path(tenant_key(url)),_legacy_session_path(host)}
        directory=sessions_dir()
        if directory.is_dir():
            aliases=list(directory.glob(_safe_host(host)+'__*.json'))
            if len(aliases)<=64:paths.update(aliases)
        candidates=[]
        for path in paths:
            try:
                data=json.loads(path.read_text(encoding='utf8'))
                owner=str(data.get('host') or '')
                if owner and owner.split('::',1)[0].casefold()!=host.casefold():continue
                state=data.get('storage_state')
                if not isinstance(state,dict) or not state:continue
                try:
                    saved=datetime.fromisoformat(str(data.get('saved_at') or ''))
                    stamp=(saved if saved.tzinfo is not None else saved.replace(tzinfo=timezone.utc)).timestamp()
                except (ValueError,TypeError):stamp=path.stat().st_mtime
                candidates.append((stamp,state))
            except (OSError,UnicodeError,ValueError,TypeError,AttributeError):
                continue
        return max(candidates,key=lambda item:item[0])[1] if candidates else None
    for path in (_tenant_session_path(tenant_key(url)), _legacy_session_path(host)):
        try:
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt session file is a cold start
            continue
        if isinstance(data, dict) and isinstance(data.get("storage_state"), dict) and data["storage_state"]:
            return data["storage_state"]
    return None


def session_age_days(path: str | Path) -> float:
    """Age of a saved session file in days (readable mtime), -1.0 if unknown."""
    try:
        return max(0.0, (datetime.now(timezone.utc).timestamp() - Path(path).stat().st_mtime) / 86400.0)
    except Exception:  # noqa: BLE001 - an unreadable file simply reports unknown age
        return -1.0


def saved_sessions_health() -> list[dict[str, Any]]:
    """W19: projection of saved tenant sessions for Settings health.

    One row per ``*.json`` file in the sessions directory — tenant key, path,
    age in days. Metadata only: cookie and localStorage values are never read
    into the projection, and a missing directory simply means no sessions yet.
    """
    rows: list[dict[str, Any]] = []
    try:
        directory = sessions_dir()
        if not directory.exists():
            return rows
        for path in sorted(directory.glob("*.json")):
            # The tenant key is stored inside the file (Windows forbids ':' in
            # file names, so the stem is only a safe slug). Metadata only: the
            # storage-state values themselves are never read into the row.
            key = path.stem
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("host"):
                    key = str(data["host"])
            except Exception:  # noqa: BLE001 - an unreadable file still lists
                pass
            host = key.split("::", 1)[0]
            rows.append(
                {
                    "tenant": key,
                    "host": host,
                    "path": str(path),
                    "age_days": round(session_age_days(path), 2),
                }
            )
    except Exception:  # noqa: BLE001 - health must never fail on storage read
        return rows
    return rows


def session_info(preparation: Any, *, url: str) -> dict[str, Any]:
    """W19: resume support projection for a finished preparation (booleans only).

    ``resumed`` — this run re-entered with a persisted tenant session;
    ``saved`` — this run captured and saved a session for the next one.
    The storage-state values themselves never appear here or in any payload.
    """
    resumed = False
    saved = False
    saved_path = ""
    try:
        resumed = bool(getattr(preparation, "resumed_session", False))
        state = getattr(preparation, "storage_state", None)
        saved = bool(isinstance(state, dict) and state) and _persistence_enabled()
        if saved:
            saved_path = _tenant_session_path(tenant_key(url)).as_posix()
    except Exception:  # noqa: BLE001 - visibility is best effort
        return {"resumed": False, "saved": False, "saved_path": ""}
    return {"resumed": bool(resumed), "saved": bool(saved), "saved_path": saved_path}


def storage_state_note() -> str:
    return (
        "storage_state restores cookies/localStorage only; page position, uploads, "
        "and in-flight form state are NOT restored after process death."
    )


__all__ = [
    "EVENT_TYPE",
    "SESSION_QUEUED",
    "SESSION_RUNNING",
    "SESSION_WAITING_OTP",
    "SESSION_TAKEOVER",
    "SESSION_NEEDS_INPUT",
    "SESSION_READY",
    "SESSION_BLOCKED",
    "SESSION_FAILED",
    "STATE_BY_RESULT_STATUS",
    "host_of",
    "record_session_event",
    "record_state",
    "record_agent_event",
    "record_preparation_result",
    "HEARTBEAT_EVENT_TYPE",
    "LIVE_MACHINE_STATES",
    "SessionHeartbeat",
    "sweep_stale_apply_sessions",
    "persist_storage_state",
    "load_storage_state",
    "sessions_dir",
    "storage_state_note",
    "tenant_key",
    "session_age_days",
    "saved_sessions_health",
    "session_info",
]
