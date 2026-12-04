"""W16: local operational backups (plan 11 §4.2) — ``python -m src.db backup``.

SQLite **online backup** (the ``sqlite3`` backup API) of the authoritative
state DB and the LangGraph checkpoint DB — whichever exist — into
``<operational dir>/backups/<utc-stamp>/``. The backup API takes a consistent
snapshot while the source stays live (WAL-safe): no locks, no downtime, safe
to run while the worker and UI hold the databases open.

DuckDB (``analytics.duckdb``) is a rebuildable projection (decision D4) and is
deliberately NOT backed up. Retention: ``--keep N`` (default 7) prunes the
oldest stamp directories so the local disk cannot fill silently.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.paths import checkpoint_db_path, default_operational_dir, state_db_path

DEFAULT_KEEP = 7
MANIFEST_VERSION = 1
RESTORE_MARKER = "RESTORE_EFFECTS_DISABLED.json"

_STAMP_RE = re.compile(r"^\d{8}T\d{6}Z$")


def backup_directory() -> Path:
    """Backup root (under the operational dir; ``GCE_DB_DIR`` overrides it)."""
    return Path(default_operational_dir()) / "backups"


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _backup_one(source: Path, target: Path) -> None:
    """Copy a live SQLite database into ``target`` via the backup API."""
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(source))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _prune(root: Path, keep: int) -> int:
    """Delete the oldest stamp directories beyond ``keep``. Returns the count."""
    if keep <= 0:
        return 0
    stamps = sorted(
        (d for d in root.iterdir() if d.is_dir() and _STAMP_RE.match(d.name)),
        key=lambda d: d.name,
        reverse=True,
    )
    pruned = 0
    for stale in stamps[keep:]:
        shutil.rmtree(stale, ignore_errors=True)
        pruned += 1
    return pruned


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _sqlite_checks(path: Path) -> dict[str, Any]:
    """Read-only integrity and foreign-key evidence for a copied database.

    ``immutable=1`` avoids creating ``-wal``/``-shm`` companions beside a
    snapshot that is supposed to stay byte-for-byte reproducible.
    """
    uri = f"file:{Path(path).as_posix()}?mode=ro&immutable=1"
    with sqlite3.connect(uri, uri=True) as conn:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        violations = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
    return {"integrity": integrity, "foreign_key_violations": len(violations)}


def _manifest_path_for(destination: Path) -> Path:
    return destination.parent / f"{destination.name}.manifest.json"


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _write_manifest(destination: Path, entries: list[dict[str, Any]], *, created_at: str) -> dict[str, Any]:
    body = {
        "manifest_version": MANIFEST_VERSION,
        "created_at": created_at,
        "files": sorted(entries, key=lambda row: str(row.get("name") or "")),
    }
    body["manifest_digest"] = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
    path = _manifest_path_for(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(body, handle, ensure_ascii=False, sort_keys=True, indent=2)
    return body


def verify_backup(destination: str | Path, *, manifest_path: str | Path | None = None) -> dict[str, Any]:
    """Verify a snapshot against its immutable checksum/integrity manifest.

    Missing, resized, changed or corrupt files fail closed. The manifest's own
    digest is recomputed so an edited manifest is detectable.
    """
    destination = Path(destination)
    manifest_file = Path(manifest_path) if manifest_path is not None else _manifest_path_for(destination)
    if not destination.is_dir():
        return {"ok": False, "error": f"snapshot directory not found: {destination}", "checks": []}
    if not manifest_file.is_file():
        return {"ok": False, "error": f"manifest not found: {manifest_file}", "checks": []}
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"manifest unreadable: {exc}", "checks": []}
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list) or not manifest["files"]:
        return {"ok": False, "error": "invalid manifest", "checks": []}
    claimed_digest = str(manifest.get("manifest_digest") or "")
    body = {key: value for key, value in manifest.items() if key != "manifest_digest"}
    actual_digest = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
    checks: list[dict[str, Any]] = []
    ok = bool(claimed_digest) and claimed_digest == actual_digest
    if not ok:
        checks.append({"name": "manifest", "ok": False, "error": "manifest digest mismatch"})
    names = set()
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or type(entry.get("size")) is not int:
            return {"ok": False, "error": "invalid manifest entry", "checks": checks}
        name = str(entry.get("name") or "")
        path = destination / name
        relative = Path(name)
        if (not name or relative.is_absolute() or relative.drive or ".." in relative.parts or
                name in names or not path.resolve().is_relative_to(destination.resolve())):
            return {"ok": False, "error": "unsafe or duplicate manifest path", "checks": checks}
        names.add(name)
        check: dict[str, Any] = {"name": name, "ok": True}
        if not name or not path.is_file():
            check.update(ok=False, error="file missing")
        else:
            size = path.stat().st_size
            if entry["size"] != size:
                check.update(ok=False, error="size mismatch", expected=entry["size"], actual=size)
            digest = _sha256(path)
            check["sha256"] = digest
            if str(entry.get("sha256") or "") != digest:
                check.update(ok=False, error="sha256 mismatch", expected=str(entry.get("sha256") or ""), actual=digest)
            if name.endswith(".sqlite"):
                try:
                    sqlite_check = _sqlite_checks(path)
                except sqlite3.DatabaseError as exc:
                    check.update(ok=False, error=f"sqlite unreadable: {exc}")
                else:
                    check.update(sqlite_check)
                    if sqlite_check["integrity"].lower() != "ok" or sqlite_check["foreign_key_violations"]:
                        check.update(ok=False, error="sqlite integrity/foreign-key failure")
        ok = ok and bool(check["ok"])
        checks.append(check)
    return {
        "ok": ok,
        "destination": str(destination),
        "manifest_path": str(manifest_file),
        "manifest_digest": actual_digest,
        "checks": checks,
    }


def restore_fresh(
    backup_dir: str | Path,
    target_dir: str | Path,
    *,
    force: bool = False,
    effects_enabled: bool = False,
) -> dict[str, Any]:
    """Restore a verified snapshot into a fresh root with effects disabled.

    The live operational root is never used as the target. Copied sessions and
    cookies are bytes only: this function does not start a worker, open a
    browser or resume any external effect.
    """
    source = Path(backup_dir)
    target = Path(target_dir)
    if effects_enabled:
        raise ValueError("restore drills must run with external effects disabled")
    if force or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise ValueError("restore target must be empty")
    target = target.resolve()
    source = source.resolve()
    protected = {state_db_path().resolve().parent, checkpoint_db_path().resolve().parent}
    if (any(target.is_relative_to(root) or root.is_relative_to(target) for root in protected) or
            target.is_relative_to(source) or source.is_relative_to(target)):
        raise ValueError("restore target must be separate from operational and backup roots")
    verification = verify_backup(source)
    if not verification.get("ok"):
        return {
            "ok": False,
            "error": "backup verification failed",
            "verification": verification,
            "effects_enabled": False,
            "resumed_external_effects": False,
        }
    target.mkdir(parents=True, exist_ok=True)
    disabled_marker = target / RESTORE_MARKER
    with disabled_marker.open("x", encoding="utf-8") as handle:
        json.dump({"effects_enabled": False, "reason": "fresh-root restore drill"}, handle)
    for entry in verification["checks"]:
        destination = target / entry["name"]
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / entry["name"], destination)
        if _sha256(destination) != entry["sha256"]:
            raise ValueError("copied backup bytes changed during restore")

    state_file = target / "state.sqlite"
    missing_artifacts: list[str] = []
    digest_mismatch: list[str] = []
    migration_checks = {}
    if state_file.is_file():
        from src.db.migrate import run_migrations

        migration = run_migrations(state_file)
        migration_checks = _sqlite_checks(state_file)
        migration_checks["schema_version"] = migration.schema_version
        with sqlite3.connect(str(state_file)) as conn:
            rows = conn.execute("SELECT ref, digest FROM artifact_manifest WHERE kind LIKE '%pdf%'").fetchall()
        for ref, digest in rows:
            ref = str(ref or "")
            if not ref:
                continue
            path = Path(ref)
            path = (target / path).resolve()
            if not path.is_relative_to(target) or not path.is_file():
                missing_artifacts.append(ref)
            elif str(digest or "") and _sha256(path) != str(digest).removeprefix("sha256:"):
                digest_mismatch.append(ref)

    receipt = {
        "ok": (bool(migration_checks) and migration_checks["integrity"] == "ok"
               and not migration_checks["foreign_key_violations"] and not missing_artifacts and not digest_mismatch),
        "source": str(source),
        "target": str(target),
        "verification": verification,
        "effects_enabled": False,
        "worker_started": False,
        "browser_opened": False,
        "resumed_external_effects": False,
        "missing_artifacts": missing_artifacts,
        "artifact_digest_mismatch": digest_mismatch,
        "migration_checks": migration_checks,
        "disabled_marker": str(disabled_marker),
    }
    (target / "restore_receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8"
    )
    return receipt



def run_backup(
    *,
    keep: int = DEFAULT_KEEP,
    stamp: str = "",
    state_path: Path | None = None,
    checkpoint_path: Path | None = None,
    backup_root: Path | None = None,
    include_documents: bool = False,
) -> dict[str, Any]:
    """Back up the operational SQLite stores once. Returns a result summary.

    Injectable paths keep this testable without touching a real operational
    directory; the CLI passes nothing and uses the configured paths.
    """
    resolved_state = Path(state_path) if state_path else state_db_path()
    resolved_checkpoint = Path(checkpoint_path) if checkpoint_path else checkpoint_db_path()
    root = Path(backup_root) if backup_root else backup_directory()
    dir_stamp = stamp or _stamp()
    destination = root / dir_stamp
    if not _STAMP_RE.fullmatch(dir_stamp) or destination.exists() or _manifest_path_for(destination).exists():
        raise ValueError("backup requires an unused UTC snapshot stamp")

    backed_up: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    entries: list[dict[str, Any]] = []
    for name, source in (("state.sqlite", resolved_state), ("checkpoints.sqlite", resolved_checkpoint)):
        if not Path(source).exists():
            skipped.append(f"{name}: no database at {source}")
            continue
        try:
            _backup_one(Path(source), destination / name)
            if (destination / name).stat().st_size > 0:
                backed_up.append(name)
                entry: dict[str, Any] = {
                    "name": name,
                    "size": (destination / name).stat().st_size,
                    "sha256": _sha256(destination / name),
                }
                try:
                    checks = _sqlite_checks(destination / name)
                except sqlite3.DatabaseError as exc:
                    errors.append(f"{name}: backup is not readable as SQLite: {exc}")
                    entry.update(integrity="unreadable", foreign_key_violations=-1)
                else:
                    entry.update(checks)
                    if checks["integrity"].lower() != "ok":
                        errors.append(f"{name}: integrity check failed: {checks['integrity']}")
                    if checks["foreign_key_violations"]:
                        errors.append(f"{name}: foreign-key violations: {checks['foreign_key_violations']}")
                entries.append(entry)
            else:
                errors.append(f"{name}: backup file is empty")
        except Exception as exc:  # noqa: BLE001 - operator-facing failure
            errors.append(f"{name}: {exc}")

    pruned = 0
    manifest: dict[str, Any] = {}
    manifest_path = ""
    if destination.exists():
        try:
            destination.mkdir(parents=True, exist_ok=True)
            pruned = _prune(root, int(keep))
        except Exception as exc:  # noqa: BLE001 - pruning must not fail the backup
            errors.append(f"prune: {exc}")
    if include_documents and "state.sqlite" not in backed_up:
        errors.append("restore-ready backup requires the workflow state database")
    if include_documents and "state.sqlite" in backed_up:
        uri = (destination / "state.sqlite").resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            has_manifest = conn.execute("SELECT 1 FROM sqlite_master WHERE name='artifact_manifest'").fetchone()
            artifacts = conn.execute("SELECT DISTINCT ref,digest FROM artifact_manifest WHERE kind LIKE '%pdf%'").fetchall() if has_manifest else []
        source_root = resolved_state.resolve().parent
        for ref, digest in artifacts:
            origin = (source_root / ref).resolve()
            if not origin.is_relative_to(source_root) or not origin.is_file():
                errors.append("referenced PDF is unavailable within the backup source root")
                continue
            name = origin.relative_to(source_root)
            if Path(ref).is_absolute() or name.as_posix() in {"state.sqlite", "checkpoints.sqlite"}:
                errors.append("referenced PDF requires a relative artifact path for portable restore")
                continue
            snapshot_file = destination / name
            snapshot_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, snapshot_file)
            file_digest = _sha256(snapshot_file)
            if file_digest != str(digest).removeprefix("sha256:"):
                errors.append("referenced PDF digest mismatch")
            if not any(entry["name"] == name.as_posix() for entry in entries):
                entries.append({"name": name.as_posix(), "size": snapshot_file.stat().st_size, "sha256": file_digest})
    if entries and not errors:
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        manifest = _write_manifest(destination, entries, created_at=created_at)
        manifest_path = str(_manifest_path_for(destination))

    return {
        "ok": bool(backed_up) and not errors,
        "restore_ready": bool(include_documents and "state.sqlite" in backed_up and not errors),
        "destination": str(destination),
        "backed_up": backed_up,
        "skipped": skipped,
        "pruned": pruned,
        "errors": errors,
        "manifest": manifest,
        "manifest_path": manifest_path,
        "manifest_digest": str(manifest.get("manifest_digest") or ""),
        "checksums": {entry["name"]: entry["sha256"] for entry in entries},
    }


__all__ = [
    "DEFAULT_KEEP",
    "MANIFEST_VERSION",
    "backup_directory",
    "restore_fresh",
    "run_backup",
    "verify_backup",
]
