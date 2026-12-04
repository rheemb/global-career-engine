"""GCE-023 released-slice parity controls (criterion 8).

Synthetic records and fake channel metadata only. No external message, live
account, browser or submission is used. Channel must never change the shared
GCE-020 receipt or grant submission authority.
"""
from datetime import datetime, timezone

import pytest

from src.workflow.commands import ChannelContext, channel_receipt
from src.workflow.tracking import project_records


NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
AT = "2026-11-20T12:00:00+00:00"


def records(note="Synthetic follow-up"):
    return [
        {"kind": "STAGE_SET", "stage": "PREPARATION", "occurred_at": AT, "tracked_at": AT,
         "tracking_id": "stage-1", "actor": "ui"},
        {"kind": "OUTCOME_RECORDED", "outcome": "interview", "note": "Synthetic employer update",
         "occurred_at": AT, "tracked_at": AT, "tracking_id": "outcome-1", "actor": "telegram"},
        {"kind": "NOTE_RECORDED", "text": note, "occurred_at": AT, "tracked_at": AT,
         "tracking_id": "note-1", "actor": "cli"},
        {"kind": "SUBMISSION_CLAIMED", "claim_kind": "manual_attestation", "label": "Operator note",
         "attestation": "Synthetic, no receipt", "occurred_at": AT, "tracked_at": AT,
         "tracking_id": "claim-1", "actor": "ui"},
    ]


def context(channel="ui", *, principal="owner-1", workflow="wf-1", allowed=("wf-1", "wf-2"),
            enabled=True, notifications=False):
    return ChannelContext(
        channel=channel, principal=principal, workflow_id=workflow,
        allowed_workflow_ids=frozenset(allowed), channel_enabled=enabled,
        notifications_enabled=notifications,
    )


def mapping():
    return {"wf-1": records(), "wf-2": records("OTHER WORKFLOW SECRET")}


def test_all_channels_share_the_exact_receipt():
    results = [channel_receipt(context(channel), mapping(), now=NOW)
               for channel in ("ui", "cli", "telegram")]
    assert all(result.receipt == results[0].receipt for result in results)
    assert results[0].receipt == project_records(records(), now=NOW)
    assert [result.workflow_id for result in results] == ["wf-1"] * 3
    assert all(not result.submission_authorized for result in results)


def test_channel_and_notification_metadata_are_audit_only():
    plain = channel_receipt(context("telegram"), mapping(), now=NOW)
    notified = channel_receipt(context("cli", notifications=True), mapping(), now=NOW)
    assert plain.receipt == notified.receipt
    assert not plain.notifications_enabled and notified.notifications_enabled
    assert plain.channel == "telegram" and notified.channel == "cli"


@pytest.mark.parametrize("channel", ["", "browser", "SMS"])
def test_unsupported_channel_fails_closed(channel):
    result = channel_receipt(context(channel), mapping(), now=NOW)
    assert not result.submission_authorized
    assert "unsupported channel" in result.receipt["error"]


def test_disabled_channel_fails_closed():
    result = channel_receipt(context("telegram", enabled=False), mapping(), now=NOW)
    assert "channel access is disabled" in result.receipt["error"]


@pytest.mark.parametrize("principal", ["", "   "])
def test_missing_principal_fails_closed(principal):
    result = channel_receipt(context(principal=principal), mapping(), now=NOW)
    assert "authenticated principal is required" in result.receipt["error"]


@pytest.mark.parametrize("workflow,allowed", [("wf-3", ("wf-1", "wf-2")), ("", ("wf-1",))])
def test_workflow_outside_allowlist_fails_closed(workflow, allowed):
    result = channel_receipt(context(workflow=workflow, allowed=allowed), mapping(), now=NOW)
    assert "workflow is not authorized" in result.receipt["error"]


def test_missing_records_fail_closed():
    result = channel_receipt(context("ui"), {"wf-2": records()}, now=NOW)
    assert "no authoritative receipt records" in result.receipt["error"]


def test_only_requested_workflow_is_disclosed():
    result = channel_receipt(context("telegram", workflow="wf-2"), mapping(), now=NOW)
    assert "OTHER WORKFLOW SECRET" in str(result.receipt["notes"])
    assert "Synthetic follow-up" not in str(result.receipt["notes"])
    assert result.workflow_id == "wf-2"


def test_manual_claim_never_grants_submission_authority():
    result = channel_receipt(context("ui"), mapping(), now=NOW)
    assert result.receipt["submission"]["verified_external"] is False
    assert result.receipt["submission"]["kind"] == "manual_attestation"
    assert result.submission_authorized is False


def test_repeated_read_is_identical_and_does_not_mutate_inputs():
    source = mapping()
    before = {key: [dict(row) for row in value] for key, value in source.items()}
    first = channel_receipt(context("cli"), source, now=NOW)
    second = channel_receipt(context("telegram"), source, now=NOW)
    assert first.receipt == second.receipt
    assert source == before
