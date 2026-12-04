"""Maintained controls for GCE-022 independent health, backup and restore."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.db.backup import restore_fresh, run_backup, verify_backup
from src.db.workflow_store import WorkflowStore
from src.workflow.health import collect_health
from src.workflow.session_manager import SessionAuthority


def _store(tmp_path: Path) -> WorkflowStore:
    return WorkflowStore(tmp_path / "state.sqlite")


def test_dead_worker_and_browser_are_visible_not_false_green(tmp_path):
    store = _store(tmp_path)
    empty = collect_health(store, now="2026-11-20T12:00:00Z")
    assert empty["components"]["worker"]["state"] == "unknown"
    assert empty["components"]["browser"]["state"] == "unknown"
    assert empty["components"]["ui"]["state"] == "unknown"
    assert empty["ok"] is False and empty["state"] == "unknown"

    now_epoch = time.time()
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO browser_session_workers(worker_id, heartbeat, lease_until) VALUES (?,?,?)",
            ("dead-worker", now_epoch - 600, now_epoch - 300),
        )
    stale = collect_health(store, now=datetime.now(timezone.utc))
    assert stale["components"]["worker"]["state"] == "degraded"
    assert stale["components"]["worker"]["reason"] == "worker heartbeat expired"
    assert 599 <= stale["components"]["worker"]["newest_heartbeat_age_seconds"] < 610
    with store.transaction() as conn:
        conn.execute("UPDATE browser_session_workers SET lease_until=?", (now_epoch + 600,))
    assert collect_health(store)["components"]["worker"]["state"] == "degraded"


def test_queued_session_without_a_worker_fails_the_worker_component(tmp_path):
    store = _store(tmp_path)
    SessionAuthority(store).request_start("wf-queue", case_id="case-queue", url="https://fixture.invalid/apply")
    health = collect_health(store, now=datetime.now(timezone.utc))
    assert health["components"]["worker"]["state"] == "failed"
    assert health["components"]["worker"]["reason"] == "queued sessions with no worker heartbeat"


def test_disk_full_and_corrupt_database_are_explicit_failures(tmp_path):
    store = _store(tmp_path)
    full = collect_health(store, free_bytes=1024)
    assert full["components"]["storage"]["state"] == "failed"
    assert full["components"]["storage"]["reason"] == "free space below floor"
    assert full["state"] == "failed" and full["ok"] is False

    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"this is not a sqlite database")
    broken = WorkflowStore(corrupt, auto_initialize=False)
    report = collect_health(broken, now=datetime.now(timezone.utc))
    assert report["components"]["database"]["state"] == "failed"
    assert report["state"] == "failed"


def test_missing_artifact_is_reported_with_its_reference(tmp_path):
    store = _store(tmp_path)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(exist_ok=True)
    store.record_artifact("wf-pdf", "resume_pdf", digest="deadbeef", ref="resume.pdf")
    health = collect_health(store, artifact_root=artifacts, now=datetime.now(timezone.utc))
    assert health["components"]["artifacts"]["state"] == "failed"
    assert health["components"]["artifacts"]["missing"] == ["resume.pdf"]


def test_backup_checksum_manifest_detects_changed_bytes(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    state = source / "state.sqlite"
    checkpoint = source / "checkpoints.sqlite"
    store = WorkflowStore(state)
    with sqlite3.connect(checkpoint) as conn:
        conn.execute("CREATE TABLE synthetic_checkpoint(id TEXT PRIMARY KEY)")
    artifact = source / "artifacts" / "review.pdf"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"%PDF synthetic review fixture")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO artifact_manifest(artifact_id,workflow_id,kind,digest,ref,created_at) VALUES (?,?,?,?,?,?)",
            ("art-1", "wf-1", "resume_pdf", digest, "artifacts/review.pdf", "2026-01-01"),
        )
    root = tmp_path / "backups"
    result = run_backup(
        keep=0,
        stamp="20260101T000000Z",
        state_path=state,
        checkpoint_path=checkpoint,
        backup_root=root,
        include_documents=True,
    )
    assert result["ok"] and result["manifest_digest"]
    snapshot = root / "20260101T000000Z"
    assert not (snapshot / "manifest.json").exists(), "the manifest stays outside the database snapshot directory"
    verified = verify_backup(snapshot)
    assert verified["ok"] and verified["manifest_digest"] == result["manifest_digest"]
    assert {check["name"] for check in verified["checks"]} == {"state.sqlite", "checkpoints.sqlite", "artifacts/review.pdf"}
    # Changing one byte invalidates the checksum, not merely the size.
    with (snapshot / "state.sqlite").open("ab") as handle:
        handle.write(b"x")
    assert verify_backup(snapshot)["ok"] is False


def test_manifest_itself_is_immutable_and_tampering_is_detected(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    store = WorkflowStore(source / "state.sqlite")
    root = tmp_path / "backups"
    result = run_backup(keep=0, stamp="20260102T000000Z", state_path=store.db_path,
                        checkpoint_path=source / "missing.sqlite", backup_root=root, include_documents=True)
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][0]["size"] = int(manifest["files"][0]["size"]) + 1
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_backup(root / "20260102T000000Z")["ok"] is False


def test_restore_into_a_fresh_root_verifies_documents_and_disables_effects(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    state = source / "state.sqlite"
    store = WorkflowStore(state)
    artifact = source / "artifacts" / "review.pdf"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"%PDF restored document")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO artifact_manifest(artifact_id,workflow_id,kind,digest,ref,created_at) VALUES (?,?,?,?,?,?)",
            ("art-restore", "wf-restore", "resume_pdf", digest, "artifacts/review.pdf", "2026-01-01"),
        )
    root = tmp_path / "backups"
    result = run_backup(keep=0, stamp="20260103T000000Z", state_path=state,
                        checkpoint_path=source / "missing.sqlite", backup_root=root, include_documents=True)
    snapshot = Path(result["destination"])
    (snapshot / "unlisted.txt").write_text("not part of the backup", encoding="utf-8")
    target = tmp_path / "restored"
    receipt = restore_fresh(snapshot, target)
    assert receipt["ok"] and receipt["verification"]["ok"]
    assert receipt["effects_enabled"] is False
    assert receipt["worker_started"] is False and receipt["browser_opened"] is False
    assert receipt["resumed_external_effects"] is False
    assert receipt["missing_artifacts"] == [] and receipt["artifact_digest_mismatch"] == []
    assert receipt["migration_checks"]["schema_version"] == store.schema_version()
    assert not (target / "unlisted.txt").exists()
    assert json.loads((target / "RESTORE_EFFECTS_DISABLED.json").read_text())["effects_enabled"] is False
    assert hashlib.sha256((target / "artifacts" / "review.pdf").read_bytes()).hexdigest() == digest
    restored = WorkflowStore(target / "state.sqlite")
    assert SessionAuthority(restored).projection()["live"] == 0
    with pytest.raises(ValueError, match="read-only"):
        SessionAuthority(restored).request_start("restore-probe", case_id="synthetic", url="https://fixture.invalid/apply")
    from src.workflow import ui_server, worker
    context = ui_server.build_ui_workflow_context(store=restored)
    with pytest.raises(OSError, match="isolated restore drill"):
        ui_server.make_server(context=context)
    from src import paths
    monkeypatch.setattr(paths, "load_project_env", lambda: None)
    monkeypatch.setattr(worker, "_default_state_db_path", lambda: restored.db_path)
    monkeypatch.setattr(worker, "WorkflowStore", lambda *_: pytest.fail("worker opened restored state"))
    assert worker.main() == 2
    with pytest.raises(ValueError, match="external effects disabled"):
        restore_fresh(snapshot, tmp_path / "other", effects_enabled=True)
    with pytest.raises(ValueError, match="must be empty"):
        restore_fresh(snapshot, target)
