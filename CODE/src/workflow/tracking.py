"""Append-only CRM tracking and reminder intents (GCE-020).

The durable workflow already has one authoritative event ledger
(``events``), an outbox and an immutable artifact manifest. This service
appends typed tracking records to that ledger and derives every read from a
replay of those records. There is no second CRM store and no update-in-place:
a correction is a new record that supersedes an earlier one.

Two axes are deliberately separate:

* ``workflow`` — where preparation/submission actually is;
* ``outcome`` — what the employer has communicated (pending, interview,
  offer, rejection, withdrawal).

A failed workflow never becomes an employer rejection, and a manual status
never becomes submission proof. A submission claim is accepted only with a
verified receipt or an explicitly labelled manual attestation.

Reminders are outbox intents, not deliveries. This module never sends a
message; it records the intent and leaves it ``pending`` for an operator or a
transport that is separately authorized.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.workflow.question_authority import AtomicStore

TRACKING_EVENT = "CRM_TRACKING"

STAGE_SET = "STAGE_SET"
OUTCOME_RECORDED = "OUTCOME_RECORDED"
CONTACT_RECORDED = "CONTACT_RECORDED"
NOTE_RECORDED = "NOTE_RECORDED"
REMINDER_SCHEDULED = "REMINDER_SCHEDULED"
REMINDER_CANCELLED = "REMINDER_CANCELLED"
MATERIAL_ARCHIVED = "MATERIAL_ARCHIVED"
ANSWER_ARCHIVED = "ANSWER_ARCHIVED"
SUBMISSION_CLAIMED = "SUBMISSION_CLAIMED"

TRACKING_KINDS: frozenset[str] = frozenset(
    {
        STAGE_SET,
        OUTCOME_RECORDED,
        CONTACT_RECORDED,
        NOTE_RECORDED,
        REMINDER_SCHEDULED,
        REMINDER_CANCELLED,
        MATERIAL_ARCHIVED,
        ANSWER_ARCHIVED,
        SUBMISSION_CLAIMED,
    }
)

OUTCOMES: frozenset[str] = frozenset(
    {"pending", "interview", "offer", "rejected", "withdrawn", "unknown"}
)

#: Reminder intents are recorded on this channel and are never auto-delivered.
REMINDER_CHANNEL = "reminder"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _utc_datetime(value: Any = None, *, zone: str = "UTC") -> datetime:
    """Parse an ISO timestamp, attaching ``zone`` when it carries no offset."""
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value or "").strip()
        if not raw:
            raise ValueError("a timestamp is required")
        text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid ISO timestamp: {raw}") from exc
    if parsed.tzinfo is None:
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(str(zone or "UTC")))
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown timezone: {zone}") from exc
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _tracking_id(workflow_id: str, kind: str, payload: dict[str, Any]) -> str:
    seed = "|".join((str(workflow_id), str(kind), _canonical(payload)))
    return "trk_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _ordered(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(records, key=lambda row: (_stamp(row), str(row.get("tracking_id") or "")))


def _stamp(row: dict[str, Any]) -> str:
    """The tracking record's own timestamp.

    ``events.occurred_at`` is a separate column and is stripped from the stored
    payload by the shared writer, so the payload keeps its own ``tracked_at``.
    """
    return str(row.get("tracked_at") or row.get("occurred_at") or "")


def project_records(records: Iterable[dict[str, Any]], *, now: Any = None) -> dict[str, Any]:
    """Pure replay: project a list of tracking records, applying supersessions."""
    records = [dict(row) for row in records if str(row.get("kind") or "") in TRACKING_KINDS]
    superseded = {str(row.get("supersedes")) for row in records if row.get("supersedes")}
    active = _ordered(row for row in records if str(row.get("tracking_id")) not in superseded)

    stages = [row for row in active if row.get("kind") == STAGE_SET]
    outcomes = [row for row in active if row.get("kind") == OUTCOME_RECORDED]
    contacts: dict[str, dict[str, Any]] = {}
    notes: list[dict[str, Any]] = []
    cancelled: set[str] = set()
    reminders: list[dict[str, Any]] = []
    materials: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []

    for row in active:
        kind = str(row.get("kind"))
        if kind == CONTACT_RECORDED:
            contact_id = str(row.get("contact_id") or "")
            if contact_id:
                contacts[contact_id] = {
                    "contact_id": contact_id,
                    "name": str(row.get("name") or ""),
                    "email": str(row.get("email") or ""),
                    "role": str(row.get("role") or ""),
                    "company": str(row.get("company") or ""),
                    "recorded_at": _stamp(row),
                }
        elif kind == NOTE_RECORDED:
            notes.append(
                {
                    "note_id": str(row.get("tracking_id") or ""),
                    "text": str(row.get("text") or ""),
                    "actor": str(row.get("actor") or ""),
                    "recorded_at": _stamp(row),
                }
            )
        elif kind == REMINDER_CANCELLED:
            cancelled.add(str(row.get("reminder_id") or ""))
        elif kind == REMINDER_SCHEDULED:
            reminders.append(dict(row))
        elif kind == MATERIAL_ARCHIVED:
            materials.append(dict(row))
        elif kind == ANSWER_ARCHIVED:
            answers.append(dict(row))
        elif kind == SUBMISSION_CLAIMED:
            claims.append(dict(row))

    now_dt = _utc_datetime(now) if now is not None else datetime.now(timezone.utc)
    projected_reminders: list[dict[str, Any]] = []
    for row in reminders:
        reminder_id = str(row.get("reminder_id") or "")
        if not reminder_id or reminder_id in cancelled:
            continue
        due = _utc_datetime(row.get("due_at_utc"))
        remaining = due - now_dt
        if remaining.total_seconds() <= 0:
            state = "overdue"
        elif remaining <= timedelta(hours=24):
            state = "due_soon"
        else:
            state = "upcoming"
        projected_reminders.append(
            {
                "reminder_id": reminder_id,
                "label": str(row.get("label") or ""),
                "due_at_utc": _iso(due),
                "due_at_local": str(row.get("due_at_local") or ""),
                "timezone": str(row.get("timezone") or "UTC"),
                "state": state,
                "delivery": "manual_only",
                "outbox_id": str(row.get("outbox_id") or ""),
            }
        )
    projected_reminders.sort(key=lambda row: (row["due_at_utc"], row["reminder_id"]))

    latest_stage = stages[-1] if stages else None
    latest_outcome = outcomes[-1] if outcomes else None
    latest_claim = claims[-1] if claims else None
    claim = None
    if latest_claim is not None:
        verified = str(latest_claim.get("claim_kind") or "") == "verified_receipt"
        claim = {
            "kind": str(latest_claim.get("claim_kind") or ""),
            "verified_external": verified,
            "label": str(latest_claim.get("label") or ""),
            "receipt_id": str(latest_claim.get("receipt_id") or ""),
            "confirmation_ref": str(latest_claim.get("confirmation_ref") or "") if verified else "",
            "attestation": str(latest_claim.get("attestation") or ""),
            "recorded_at": _stamp(latest_claim),
        }

    return {
        "workflow": {
            "stage": str((latest_stage or {}).get("stage") or "UNSET"),
            "stage_history": [
                {"stage": str(row.get("stage") or ""), "occurred_at": _stamp(row)}
                for row in stages
            ],
        },
        "outcome": {
            "state": str((latest_outcome or {}).get("outcome") or "unknown"),
            "note": str((latest_outcome or {}).get("note") or ""),
            "occurred_at": _stamp(latest_outcome or {}),
            "history": [
                {
                    "state": str(row.get("outcome") or ""),
                    "note": str(row.get("note") or ""),
                    "occurred_at": _stamp(row),
                }
                for row in outcomes
            ],
        },
        "contacts": sorted(contacts.values(), key=lambda row: (row["name"], row["contact_id"])),
        "notes": notes,
        "reminders": projected_reminders,
        "materials": [
            {
                "kind": str(row.get("material_kind") or ""),
                "ref": str(row.get("ref") or ""),
                "digest": str(row.get("digest") or ""),
                "recorded_at": _stamp(row),
            }
            for row in materials
        ],
        "answer_archives": [
            {
                "plan_id": str(row.get("plan_id") or ""),
                "answers_digest": str(row.get("answers_digest") or ""),
                "count": int(row.get("count") or 0),
                "recorded_at": _stamp(row),
            }
            for row in answers
        ],
        "submission": claim,
        "counts": {
            "events": len(active),
            "superseded": len(records) - len(active),
            "contacts": len(contacts),
            "notes": len(notes),
            "reminders": len(projected_reminders),
            "materials": len(materials),
        },
        "projection_version": 1,
    }


class TrackingService:
    """Append typed records to the shared event ledger and replay projections."""

    def __init__(self, store: Any, *, now: Any = None) -> None:
        self.store = store
        self._now = now

    # --- internal -----------------------------------------------------------

    def _now_utc(self) -> datetime:
        if callable(self._now):
            current = self._now()
        elif self._now is not None:
            current = self._now
        else:
            current = datetime.now(timezone.utc)
        if isinstance(current, datetime):
            return current.astimezone(timezone.utc) if current.tzinfo else current.replace(tzinfo=timezone.utc)
        return _utc_datetime(current)

    def _record(
        self,
        workflow_id: str,
        kind: str,
        data: dict[str, Any],
        *,
        occurred_at: Any = None,
        actor: str = "ui",
        supersedes: str = "",
    ) -> dict[str, Any]:
        workflow_id = str(workflow_id or "").strip()
        if not workflow_id:
            raise ValueError("workflow_id is required")
        if kind not in TRACKING_KINDS:
            raise ValueError(f"unsupported tracking event: {kind}")
        occurred = _utc_datetime(occurred_at) if occurred_at is not None else self._now_utc()
        if supersedes:
            with self.store.transaction() as conn:
                bound = TrackingService(AtomicStore(self.store, conn), now=occurred)
                records = bound._records(workflow_id)
                prior = next((row for row in records if row["tracking_id"] == supersedes), None)
                if prior is None:
                    raise ValueError("superseded tracking record does not exist")
                if prior["kind"] != kind or _iso(occurred) < _stamp(prior):
                    raise ValueError("correction must target a current record of the same kind")
                if any(row.get("supersedes") == supersedes for row in records):
                    raise ValueError("tracking record was already superseded")
                return bound._append(workflow_id, kind, data, occurred, actor, supersedes)
        return self._append(workflow_id, kind, data, occurred, actor, "")

    def _append(self, workflow_id, kind, data, occurred, actor, supersedes):
        body = {str(key): value for key, value in data.items() if value is not None}
        body["occurred_at"] = _iso(occurred)
        body["tracked_at"] = _iso(occurred)
        body["actor"] = str(actor or "ui")
        body["kind"] = kind
        body["supersedes"] = str(supersedes or "")
        tracking_id = _tracking_id(workflow_id, kind, body)
        body["tracking_id"] = tracking_id
        written = self.store.record_workflow_events(
            workflow_id,
            [{"event_type": TRACKING_EVENT, "occurred_at": body["occurred_at"], **body}],
        )
        return {"tracking_id": tracking_id, "written": int(written), "occurred_at": body["occurred_at"], "kind": kind}

    def _records(self, workflow_id: str) -> list[dict[str, Any]]:
        rows = self.store.list_events(workflow_id=workflow_id) or []
        records: list[dict[str, Any]] = []
        for row in rows:
            if str(row.get("event_type") or "") != TRACKING_EVENT:
                continue
            try:
                payload = json.loads(str(row.get("payload_json") or "{}"))
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and str(payload.get("kind") or "") in TRACKING_KINDS:
                records.append(payload)
        return records

    # --- writes -------------------------------------------------------------

    def set_stage(
        self,
        workflow_id: str,
        stage: str,
        *,
        note: str = "",
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        stage = str(stage or "").strip()
        if not stage:
            raise ValueError("stage is required")
        return self._record(
            workflow_id,
            STAGE_SET,
            {"stage": stage, "note": str(note or "")},
            occurred_at=occurred_at,
            actor=actor,
        )

    def record_outcome(
        self,
        workflow_id: str,
        outcome: str,
        *,
        note: str = "",
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        outcome = str(outcome or "").strip().lower()
        if outcome not in OUTCOMES:
            raise ValueError(f"unsupported outcome: {outcome}")
        return self._record(
            workflow_id,
            OUTCOME_RECORDED,
            {"outcome": outcome, "note": str(note or "")},
            occurred_at=occurred_at,
            actor=actor,
        )

    def add_contact(
        self,
        workflow_id: str,
        *,
        contact_id: str,
        name: str,
        email: str = "",
        role: str = "",
        company: str = "",
        occurred_at: Any = None,
        actor: str = "ui",
        supersedes: str = "",
    ) -> dict[str, Any]:
        contact_id = str(contact_id or "").strip()
        name = str(name or "").strip()
        if not contact_id or not name:
            raise ValueError("contact_id and name are required")
        return self._record(
            workflow_id,
            CONTACT_RECORDED,
            {
                "contact_id": contact_id,
                "name": name,
                "email": str(email or ""),
                "role": str(role or ""),
                "company": str(company or ""),
            },
            occurred_at=occurred_at,
            actor=actor,
            supersedes=supersedes,
        )

    def add_note(
        self,
        workflow_id: str,
        text: str,
        *,
        occurred_at: Any = None,
        actor: str = "ui",
        supersedes: str = "",
    ) -> dict[str, Any]:
        text = str(text or "").strip()
        if not text:
            raise ValueError("note text is required")
        return self._record(
            workflow_id,
            NOTE_RECORDED,
            {"text": text},
            occurred_at=occurred_at,
            actor=actor,
            supersedes=supersedes,
        )

    def schedule_reminder(
        self,
        workflow_id: str,
        *,
        reminder_id: str,
        label: str,
        due_at: Any,
        timezone_name: str = "UTC",
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        reminder_id = str(reminder_id or "").strip()
        if not reminder_id:
            raise ValueError("reminder_id is required")
        zone = str(timezone_name or "UTC")
        due = _utc_datetime(due_at, zone=zone)
        try:
            local = due.astimezone(ZoneInfo(zone))
        except ZoneInfoNotFoundError as exc:
            raise ValueError("unknown timezone") from exc
        with self.store.transaction() as conn:
            bound = TrackingService(AtomicStore(self.store, conn), now=self._now)
            for prior in bound.records(workflow_id):
                if prior["kind"] == REMINDER_SCHEDULED and prior["reminder_id"] == reminder_id:
                    if (prior["label"], prior["due_at_utc"], prior["timezone"]) != (str(label or ""), _iso(due), zone):
                        raise ValueError("reminder ID already belongs to a different schedule")
                    return {**prior, "written": 0, "delivery": "manual_only"}
            return bound._schedule_reminder(workflow_id, reminder_id, label, due, zone, local, occurred_at, actor)

    def _schedule_reminder(self, workflow_id, reminder_id, label, due, zone, local, occurred_at, actor):
        outbox_id = self.store.enqueue_outbox(
            REMINDER_CHANNEL,
            {
                "kind": "reminder",
                "reminder_id": reminder_id,
                "workflow_id": str(workflow_id),
                "label": str(label or ""),
                "due_at_utc": _iso(due),
                "timezone": zone,
                "delivery": "manual_only",
            },
            dedupe_key=f"reminder:{workflow_id}:{reminder_id}",
            workflow_id=str(workflow_id),
        )
        result = self._record(
            workflow_id,
            REMINDER_SCHEDULED,
            {
                "reminder_id": reminder_id,
                "label": str(label or ""),
                "due_at_utc": _iso(due),
                "due_at_local": local.isoformat(timespec="seconds"),
                "timezone": zone,
                "outbox_id": str(outbox_id),
            },
            occurred_at=occurred_at,
            actor=actor,
        )
        return {**result, "outbox_id": str(outbox_id), "due_at_utc": _iso(due), "delivery": "manual_only"}

    def cancel_reminder(
        self,
        workflow_id: str,
        *,
        reminder_id: str,
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        reminder_id = str(reminder_id or "").strip()
        if not reminder_id:
            raise ValueError("reminder_id is required")
        occurred = _utc_datetime(occurred_at) if occurred_at is not None else self._now_utc()
        with self.store.transaction() as conn:
            bound = TrackingService(AtomicStore(self.store, conn), now=occurred)
            records = [row for row in bound.records(workflow_id) if row.get("reminder_id") == reminder_id]
            scheduled = next((row for row in records if row["kind"] == REMINDER_SCHEDULED), None)
            if scheduled is None or _iso(occurred) < _stamp(scheduled):
                raise ValueError("reminder cancellation requires a current schedule")
            prior = next((row for row in records if row["kind"] == REMINDER_CANCELLED), None)
            if prior:
                return {**prior, "written": 0}
            conn.execute("UPDATE outbox SET status='cancelled', updated_at=? "
                         "WHERE outbox_id=? AND workflow_id=? AND channel=? AND status='pending'",
                         (_iso(occurred), scheduled["outbox_id"], workflow_id, REMINDER_CHANNEL))
            return bound._record(workflow_id, REMINDER_CANCELLED, {"reminder_id": reminder_id}, actor=actor)

    def archive_material(
        self,
        workflow_id: str,
        *,
        kind: str,
        ref: str,
        digest: str,
        plan_id: str,
        metadata: dict[str, Any] | None = None,
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        kind = str(kind or "").strip()
        digest = str(digest or "").strip()
        if not kind or not digest:
            raise ValueError("material kind and digest are required")
        base = Path(self.store.db_path).resolve().parent
        path = Path(ref)
        if not path.is_absolute():
            path = base / path
        try:
            material = path.read_bytes()
        except OSError as exc:
            raise ValueError("archived material is not readable") from exc
        actual = hashlib.sha256(material).hexdigest()
        if actual != digest.removeprefix("sha256:"):
            raise ValueError("archived material digest does not match the file")
        archived_ref = Path("artifacts") / "tracking" / f"{actual}.pdf"
        target = base / archived_ref
        if "pdf" not in kind.lower() or not material.startswith(b"%PDF"):
            raise ValueError("material archive requires PDF bytes")
        target.parent.mkdir(parents=True, exist_ok=True)
        with self.store.transaction() as conn:
            bound = TrackingService(AtomicStore(self.store, conn), now=self._now)
            plan = conn.execute("SELECT payload_json FROM application_plans WHERE plan_id=? AND workflow_id=?",
                                (plan_id, workflow_id)).fetchone()
            documents = json.loads(plan["payload_json"]).get("uploaded_documents", []) if plan else []
            if not any(item.get("kind") == kind and item.get("ref") == ref and
                       str(item.get("digest") or "").removeprefix("sha256:") == actual for item in documents):
                raise ValueError("material must match a document recorded in this workflow's plan")
            if not target.exists():
                with target.open("xb") as handle:
                    handle.write(material)
            elif target.read_bytes() != material:
                raise ValueError("existing archived material bytes differ")
            return bound._record_material(workflow_id, kind, archived_ref.as_posix(), digest,
                                          {**(metadata or {}), "plan_id": plan_id}, occurred_at, actor)

    def _record_material(self, workflow_id, kind, ref, digest, metadata, occurred_at, actor):
        artifact_id = self.store.record_artifact(
            workflow_id,
            "tracking_material_pdf",
            digest=digest,
            ref=str(ref or ""),
            metadata=metadata or {},
        )
        result = self._record(
            workflow_id,
            MATERIAL_ARCHIVED,
            {"material_kind": kind, "ref": str(ref or ""), "digest": digest, "artifact_id": str(artifact_id)},
            occurred_at=occurred_at,
            actor=actor,
        )
        return {**result, "artifact_id": str(artifact_id)}

    def archive_answers(
        self,
        workflow_id: str,
        *,
        plan_id: str,
        answers: Iterable[dict[str, Any]],
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        with self.store._read() as conn:
            row = conn.execute("SELECT payload_json FROM application_plans WHERE plan_id=? AND workflow_id=?",
                               (plan_id, workflow_id)).fetchone()
        if row is None:
            raise ValueError("answer archive requires a plan belonging to this workflow")
        items = json.loads(row["payload_json"]).get("answers")
        if not isinstance(items, list) or items != [dict(answer) for answer in answers]:
            raise ValueError("archived answers must match the exact saved plan")
        exact_json = _canonical(items)
        digest = hashlib.sha256(exact_json.encode("utf-8")).hexdigest()
        artifact_id = self.store.record_artifact(
            workflow_id,
            "answer_archive",
            digest=digest,
            ref=str(plan_id or ""),
            metadata={"count": len(items), "canonical_answers_json": exact_json},
        )
        result = self._record(
            workflow_id,
            ANSWER_ARCHIVED,
            {
                "plan_id": str(plan_id or ""),
                "answers_digest": digest,
                "count": len(items),
                "artifact_id": str(artifact_id),
            },
            occurred_at=occurred_at,
            actor=actor,
        )
        return {**result, "answers_digest": digest, "artifact_id": str(artifact_id)}

    def claim_submission(
        self,
        workflow_id: str,
        *,
        receipt: dict[str, Any] | None = None,
        manual_attestation: str = "",
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        if receipt is not None:
            with self.store._read() as conn:
                durable = conn.execute(
                    "SELECT r.receipt_id, r.confirmation_ref FROM application_receipts r "
                    "JOIN application_submissions s ON s.receipt_id=r.receipt_id AND s.plan_id=r.plan_id "
                    "AND s.workflow_id=r.workflow_id WHERE r.workflow_id=? AND r.receipt_id=? "
                    "AND r.action='submit_application' AND r.status='confirmed' AND s.status='confirmed'",
                    (workflow_id, str(receipt.get("receipt_id") or "")),
                ).fetchone()
            if durable is None or not durable["confirmation_ref"].strip():
                raise ValueError("a verified submission claim requires a confirmed receipt for this workflow")
            return self._record(
                workflow_id,
                SUBMISSION_CLAIMED,
                {
                    "claim_kind": "verified_receipt",
                    "label": "Verified external submission",
                    "receipt_id": durable["receipt_id"],
                    "confirmation_ref": durable["confirmation_ref"],
                },
                occurred_at=occurred_at,
                actor=actor,
            )
        attestation = str(manual_attestation or "").strip()
        if not attestation:
            raise ValueError("a verified receipt or an explicit manual attestation is required")
        return self._record(
            workflow_id,
            SUBMISSION_CLAIMED,
            {
                "claim_kind": "manual_attestation",
                "label": "Manually tracked submission — no verified receipt",
                "attestation": attestation,
            },
            occurred_at=occurred_at,
            actor=actor,
        )

    def correct(
        self,
        workflow_id: str,
        *,
        supersedes: str,
        kind: str,
        data: dict[str, Any],
        occurred_at: Any = None,
        actor: str = "ui",
    ) -> dict[str, Any]:
        """Append a correction; the superseded record is retained, not edited."""
        supersedes = str(supersedes or "").strip()
        if not supersedes:
            raise ValueError("supersedes is required")
        fields = {STAGE_SET: "stage", OUTCOME_RECORDED: "outcome", NOTE_RECORDED: "text"}
        field = fields.get(kind)
        if field is None or not isinstance(data.get(field), str) or not data[field].strip():
            raise ValueError("correction requires a supported field and value")
        if kind == OUTCOME_RECORDED and data[field] not in OUTCOMES:
            raise ValueError("unsupported outcome")
        return self._record(
            workflow_id,
            kind,
            {key: data[key] for key in (field, "note") if key in data},
            occurred_at=occurred_at,
            actor=actor,
            supersedes=supersedes,
        )

    # --- reads --------------------------------------------------------------

    def records(self, workflow_id: str) -> list[dict[str, Any]]:
        return _ordered(self._records(workflow_id))

    def project(self, workflow_id: str, *, now: Any = None) -> dict[str, Any]:
        current = _utc_datetime(now) if now is not None else self._now_utc()
        return project_records(self._records(workflow_id), now=current)

    def reminders(self, workflow_id: str, *, now: Any = None) -> list[dict[str, Any]]:
        return self.project(workflow_id, now=now)["reminders"]


__all__ = [
    "ANSWER_ARCHIVED",
    "CONTACT_RECORDED",
    "MATERIAL_ARCHIVED",
    "NOTE_RECORDED",
    "OUTCOMES",
    "REMINDER_CANCELLED",
    "REMINDER_CHANNEL",
    "REMINDER_SCHEDULED",
    "STAGE_SET",
    "SUBMISSION_CLAIMED",
    "TRACKING_EVENT",
    "TRACKING_KINDS",
    "TrackingService",
    "project_records",
]
