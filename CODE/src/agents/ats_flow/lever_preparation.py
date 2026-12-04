"""GCE-011 scoped, read-back-only preparation for an owned Lever form."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

from src.agents.application_browser import (
    AnswerNeed, FilledField, NeedsInputForField, STATUS_BLOCKED, STATUS_NEEDS_INPUT, STATUS_READY,
    is_verification_field,
)
from src.agents.ats_flow.lever import (
    lever_field_capability, lever_preparation_decision, lever_route,
)
from src.workflow.browser_bridge import BrowserToolError
from src.workflow.browser_models import BrowserField, PageState


def _signature(raw):
    return {
        key: value for key, value in raw.items()
        if key not in {"value", "invalid", "checked", "attachment_digest"}
    }


def _approved_value(field, value):
    if field.control == "checkbox":
        if type(value) is bool:
            return value
        text = " ".join(str(value).casefold().split())
        if text in {"yes", "true", "no", "false"}:
            return text in {"yes", "true"}
        raise ValueError("a single explicit Yes or No is required")
    if field.control in {"select", "radio"}:
        wanted = " ".join(str(value).casefold().split())
        choices = [
            row.value for row in field.options if not row.disabled and row.value
            and wanted in {" ".join(text.casefold().split()) for text in (row.label, row.value)}
        ]
        if len(choices) != 1:
            raise ValueError("the approved answer does not identify one available option")
        return choices[0]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("an approved non-empty text answer is required")
    return value


def _attach(attach, provider, snapshot, raw, *, retained):
    path = str(getattr(provider, "resume_path", "") or "")
    digest = str(getattr(provider, "resume_digest", "") or "")
    authority = getattr(provider, "resume_upload_authority", None)
    if not path or not digest or not callable(authority):
        raise ValueError("approve a bound resume PDF in the workflow")
    allowed, reason = authority()
    if not allowed:
        raise ValueError(reason or "the resume binding is no longer approved")
    name = Path(path).name
    if raw.get("value"):
        if retained and raw["value"] == name and raw.get("attachment_digest") == digest:
            return name, digest
        raise ValueError("the existing attachment is not the approved file on this owned resume. Check it manually")
    try:
        result = attach(snapshot, raw, path, digest)
    except BrowserToolError as exc:
        if exc.code == "upload_digest_mismatch":
            _, reason = authority(bytes_changed=True)
            raise ValueError(reason or "resume bytes changed after approval") from exc
        raise
    if result.get("attached_digest") != digest or result.get("filename") != name:
        raise ValueError("the approved resume bytes and filename were not independently verified")
    return name, digest


def prepare_lever(agent, preparation, target_url):
    return prepare_owned_native(agent, preparation, target_url, vendor="lever", title="Lever", parse=lever_route)


def prepare_owned_native(agent, preparation, target_url, *, vendor, title, parse):
    """Prepare an owned native form using exact observation, authority, and read-back."""
    bridge = agent.bridge
    target = parse(target_url)
    icims = vendor == "icims"
    filled = {}
    identity = (*target[:2], *target[3:]) if target else ()
    context = vendor + ":" + sha256(json.dumps(identity).encode()).hexdigest() if target else ""

    def stop(reason, *, field=None, blocked=False, recordable=True):
        preparation.status = STATUS_BLOCKED if blocked else STATUS_NEEDS_INPUT
        preparation.reason = f"{title}: {reason}"
        preparation.filled = list(filled.values())
        if field is not None:
            preparation.needs.append(AnswerNeed(field.label, field.field_id, field.control, reason, field.required))
            record = getattr(agent.answers, "record_needs_for", None)
            if record is not None and recordable:
                choice = field.control in {"checkbox", "radio", "select"}
                record(field, reason, context=context, complete=not choice or field.options_complete,
                       options=[option.label for option in field.options if not option.disabled])
        return agent._finish(preparation, capture_storage=False)

    if not target:
        return stop("open a verified hosted posting or application URL", blocked=True)

    if icims and target[2] in {"login", "register", "review"}:
        return stop("this account or separate Review route requires manual action")

    def observe():
        snapshot = getattr(bridge, f"{vendor}_observe")()
        route = parse(snapshot.get("url", ""))
        if not route or (*route[:2], *route[3:]) != identity:
            raise ValueError("the observed form no longer belongs to the same tenant and posting")
        return snapshot, route

    current_field = None
    try:
        opened = bridge.open(target_url, session_id=agent.session_id, **{f"{vendor}_preparation": True})
        retained = opened.get("retained") is True
        snapshot, route = observe()
        if snapshot.get("kind") == "posting" and route[2] == "posting":
            getattr(bridge, f"{vendor}_enter")(snapshot)
            snapshot, route = observe()
        if snapshot.get("kind") == "confirmation" and route[2] == "confirmation":
            return stop("an owned confirmation page was observed. Reconcile the existing attempt before taking any action",
                        blocked=True)
        if snapshot.get("kind") == "handoff":
            return stop(snapshot["reason"])
        if snapshot.get("kind") != "form" or route[2] != "apply":
            return stop("the owned application form is unverified. Open the exact posting and review the form manually")

        form_id = snapshot["form_id"]
        set_context = getattr(agent.answers, "set_page_context", None)
        if set_context is not None:
            set_context(context)

        verified = {}
        attachment = None
        for step in range(1, agent.max_steps + 1):
            preparation.current_step = preparation.steps = step
            if snapshot.get("kind") != "form" or snapshot.get("form_id") != form_id:
                return stop("the form changed during preparation. Review the current form before continuing")
            raw_fields = snapshot["fields"]
            fields = {raw["field_id"]: BrowserField.model_validate(raw) for raw in raw_fields}
            current = {raw["field_id"]: raw for raw in raw_fields}
            preparation.discovered = max(preparation.discovered, len(fields))
            names = [field.name for field in fields.values() if field.name]
            if len(fields) != len(raw_fields) or len(names) != len(set(names)):
                return stop("the form contains ambiguous field identities. Review it manually")
            for field_id, (signature, expected) in verified.items():
                raw = current.get(field_id)
                if raw is None or _signature(raw) != signature or raw.get("value") != expected:
                    fresh = fields.get(field_id)
                    usable = fresh is not None and bool(fresh.label and fresh.name) and lever_field_capability(fresh)[0]
                    return stop("a reviewed field, selected value or option catalog changed. Recheck your answers",
                                field=fresh if usable else None)

            state = PageState(url=snapshot["url"], buttons=["Submit application"])
            uploads = [field for field in fields.values() if field.control == "file_upload"]
            if len(uploads) != 1 or uploads[0].field_id != snapshot.get("resume_field_id"):
                return stop("one owned resume PDF slot is required. Check the file slots manually")
            if attachment is not None and current[uploads[0].field_id].get("attachment_digest") != attachment[1]:
                return stop("the selected resume bytes changed. Recheck the attachment", field=uploads[0])
            for raw in raw_fields:
                current_field = fields[raw["field_id"]]
                field = current_field
                if field.field_id in verified:
                    continue
                if field.control == "file_upload":
                    attachment = _attach(getattr(bridge, f"{vendor}_attach"), agent.answers, snapshot, raw,
                                         retained=retained)
                    expected = attachment[0]
                else:
                    if is_verification_field(field):
                        return stop("verification requires manual action", field=field, blocked=True)
                    supported, reason = lever_field_capability(field)
                    if not supported or not field.name or not (field.label or field.group_label):
                        if field.required or "consent" in reason or not field.label or field.value not in (None, "", False):
                            return stop(reason if not supported else "identify the unlabeled or unnamed control",
                                        field=field, recordable=bool(field.name and field.label
                                                    and "consent" not in reason
                                                    and (field.control not in {"checkbox", "radio", "select"}
                                                         or field.options_complete)))
                        continue
                    try:
                        value = agent.answers(field, state)
                        verifier = getattr(agent.answers, "validate_before_fill", None)
                        if verifier is not None and not verifier(field, state, value):
                            raise ValueError("reapprove the answer before filling")
                        expected = _approved_value(field, value)
                    except NeedsInputForField as exc:
                        if field.required or field.value not in (None, "", False):
                            return stop(exc.reason or "provide an approved answer to this question", field=field)
                        continue
                    if raw.get("value") != expected:
                        getattr(bridge, f"{vendor}_fill")(snapshot, raw, expected)
                snapshot, _ = observe()
                after = next((item for item in snapshot.get("fields", []) if item["field_id"] == field.field_id), None)
                if (snapshot.get("form_id") != form_id or after is None
                        or _signature(after) != _signature(raw) or after.get("value") != expected):
                    fresh = BrowserField.model_validate(after) if after and snapshot.get("form_id") == form_id else None
                    usable = fresh is not None and bool(fresh.label and fresh.name) and lever_field_capability(fresh)[0]
                    return stop("a reviewed field, selected value or option catalog changed. Recheck your answers",
                                field=fresh if usable else None)
                verified[field.field_id] = (_signature(after), expected)
                filled[field.field_id] = FilledField(field.field_id, field.group_label or field.label,
                                                     field.control, expected)
                break
            else:
                current_field = None
                issues = snapshot.get("validation", [])
                if issues:
                    invalid = next((field for field in fields.values() if field.invalid), None)
                    return stop("resolve the visible form validation before final review", field=invalid)
                if icims:
                    from src.agents.ats_flow.icims import icims_preparation_decision

                    decision = icims_preparation_decision(snapshot, target=target, fields=list(fields.values()),
                                                          attachment_filename=attachment[0])
                else:
                    decision = lever_preparation_decision(
                        snapshot["url"], expected_posting_id=target[1], page_state=state, fields=list(fields.values()),
                        attachment_filename=attachment[0],
                        attachment_verified=True, save_observed=snapshot.get("save_observed") is True,
                    )
                if not decision.permitted or not verified:
                    return stop(decision.reason if not decision.permitted else "no approved answers were verified")
                latest, _ = observe()
                if latest != snapshot:
                    return stop("the application changed during independent final read-back. Review it again")
                # Bind public review evidence to the current form and its verified read-back.
                fingerprint = sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
                preparation.status = STATUS_READY
                preparation.review_verified = True
                preparation.final_fingerprint = fingerprint
                preparation.filled = list(filled.values())
                review = {
                    "version": 1, "url": snapshot["url"], "fingerprint": fingerprint,
                    "attachment_digest": attachment[1],
                    "save_capability": decision.save_capability,
                }
                setattr(preparation, f"{vendor}_review", review)
                save = ("A Save control was observed and left untouched." if snapshot["save_observed"]
                        else "No Save control was observed. Answers are browser-session only.")
                preparation.reason = f"{title} application is ready for manual final review. {save}"
                return agent._finish(preparation, capture_storage=False)
        return stop("the form exceeded the bounded preparation steps. Review the remaining questions manually")
    except BrowserToolError as exc:
        return stop(f"browser handoff required ({exc.code}). Review the current form before continuing",
                    field=None if exc.code == f"{vendor}_field_changed" else current_field)
    except ValueError as exc:
        return stop(str(exc), field=current_field)
