"""Idempotent SQLite migration runner (infrastructure plumbing).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/db_migrate.py``. Applies every pending ``.sql``
file in ``src/db/migrations/`` in alphabetical order to the configured
operational database, recording each success in a ``schema_migrations`` table.
Re-running applies nothing.

Usage (src-layout; run from the project root)::

    python -m src.db init                  # configured workflow DB (+ DuckDB)
    python -m src.db.migrate --db path     # explicit database
    python -m src.db.migrate --json

Or from application startup::

    from src.db.migrate import run_migrations
    run_migrations()

This module contains no business logic and does not start any server, worker,
scheduler, bot, or model.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from src.db import sqlite_manager as db_util
from src.paths import workflow_db_path

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
SCHEMA_MIGRATIONS_TABLE = "schema_migrations"
SCHEMA_MIGRATIONS_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
)
_MIGRATION_NAME_RE = re.compile(r"^(\d+)_")

# Migration 027 must upgrade both SQL-only v26 databases and installations
# whose store startup already added some/all of these columns. A fixed ALTER
# script would fail on the latter; the version marker and conditional DDL are
# committed together under BEGIN IMMEDIATE.
DISCOVERY_PROFILE_COLUMNS_027 = {
    "criteria_json": "TEXT NOT NULL DEFAULT '{}'",
    **{name: "TEXT DEFAULT ''" for name in (
        "title", "title_alternatives", "aliases", "curated_synonyms", "skills",
        "seniority", "experience", "sector", "mode", "country", "authorization",
        "salary_min", "salary_max", "salary_currency", "salary_type",
        "employment_types", "exclusions", "salary_hard_filter",
        "country_hard_filter", "mode_hard_filter",
    )},
}


class MigrationError(RuntimeError):
    """Raised when a discovered migration cannot be applied."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path


@dataclass(frozen=True)
class MigrationResult:
    db_path: str
    applied: tuple[int, ...] = ()
    already_applied: tuple[int, ...] = ()
    total: int = 0
    schema_version: int = 0
    migrations_dir: str = ""

    def to_payload(self) -> dict:
        return {
            "ok": True,
            "db_path": self.db_path,
            "migrations_dir": self.migrations_dir,
            "applied": list(self.applied),
            "already_applied": list(self.already_applied),
            "total": self.total,
            "schema_version": self.schema_version,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def startup_migrations_enabled() -> bool:
    """Whether automatic startup migrations should run.

    Explicit ``layoff-pilot migrate`` / ``run_migrations()`` calls always run;
    this gate only governs the convenience call wired into server/worker
    startup, so a test process never writes to the real operational database.
    """
    if os.environ.get("GCE_SKIP_MIGRATIONS") == "1":
        return False
    if "unittest" in sys.modules or "pytest" in sys.modules:
        return False
    return True


def discover_migrations(migrations_dir: str | Path | None = None) -> list[Migration]:
    """Return migrations in alphabetical order (zero-padded filenames sort by version)."""
    directory = Path(migrations_dir) if migrations_dir is not None else MIGRATIONS_DIR
    if not directory.exists():
        return []
    migrations: list[Migration] = []
    counter = 0
    for path in sorted(directory.glob("*.sql"), key=lambda item: item.name):
        match = _MIGRATION_NAME_RE.match(path.name)
        if match:
            version = int(match.group(1))
        else:
            counter += 1
            version = counter
        migrations.append(Migration(version=version, name=path.name, path=path))
    return migrations


def _ensure_schema_table(conn) -> None:
    conn.execute(SCHEMA_MIGRATIONS_DDL)
    conn.commit()


def applied_versions(conn) -> set[int]:
    _ensure_schema_table(conn)
    return {int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations")}


def _apply_script(conn, sql: str, migration: Migration) -> None:
    """Commit the version marker and DDL together under the same write lock."""
    if migration.version == 27 and migration.name == '027_discovery_profile_columns.sql':
        try:
            conn.execute('BEGIN IMMEDIATE')
            columns = {str(row[1]) for row in conn.execute('PRAGMA table_info(discovery_profiles)')}
            if not columns:
                raise MigrationError('migration 027 requires the discovery_profiles table')
            for name, definition in DISCOVERY_PROFILE_COLUMNS_027.items():
                if name not in columns:
                    conn.execute(f'ALTER TABLE discovery_profiles ADD COLUMN {name} {definition}')
            conn.execute('INSERT INTO schema_migrations (version,name,applied_at) VALUES (?,?,?)',
                         (migration.version, migration.name, _now()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return
    name, applied_at = conn.execute("SELECT quote(?), quote(?)", (migration.name, _now())).fetchone()
    marker = f"INSERT INTO schema_migrations (version,name,applied_at) VALUES ({migration.version},{name},{applied_at});"
    conn.executescript("BEGIN IMMEDIATE;\n" + marker + "\n" + sql + "\nCOMMIT;")


def run_migrations(
    db_path: str | Path | None = None,
    *,
    migrations_dir: str | Path | None = None,
    verbose: bool = False,
) -> MigrationResult:
    """Apply all pending migrations to ``db_path`` (default: configured DB).

    Idempotent: already-recorded versions are skipped. A failure raises
    :class:`MigrationError` and rolls back the script and version marker together.
    """
    target = db_path if db_path is not None else workflow_db_path()
    directory = Path(migrations_dir) if migrations_dir is not None else MIGRATIONS_DIR
    if not db_util.is_memory_path(target):
        from src.runtime import validate_path
        target = validate_path(target)
        Path(target).parent.mkdir(parents=True, exist_ok=True)

    conn = db_util.connect_sqlite(target, row_factory=None)
    try:
        already = applied_versions(conn)
        migrations = discover_migrations(directory)
        newly: list[int] = []
        skipped: list[int] = []
        for migration in migrations:
            if migration.version in already:
                skipped.append(migration.version)
                continue
            try:
                sql = migration.path.read_text(encoding="utf-8")
                _apply_script(conn, sql, migration)
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                recorded = conn.execute("SELECT name FROM schema_migrations WHERE version=?",
                                        (migration.version,)).fetchone()
                if recorded and recorded[0] == migration.name:
                    skipped.append(migration.version)
                    already.add(migration.version)
                    continue
                raise MigrationError(f"migration {migration.name} failed: {exc}") from exc
            except Exception as exc:  # noqa: BLE001 - surfaced as a typed error
                conn.rollback()
                raise MigrationError(f"migration {migration.name} failed: {exc}") from exc
            newly.append(migration.version)
            if verbose:
                print(f"applied {migration.name}")
        schema_version = max([*already, *newly], default=0)
        return MigrationResult(
            db_path=str(target),
            applied=tuple(sorted(newly)),
            already_applied=tuple(sorted(skipped)),
            total=len(migrations),
            schema_version=schema_version,
            migrations_dir=str(directory),
        )
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    from src.paths import load_project_env

    load_project_env()
    parser = argparse.ArgumentParser(
        prog="python -m src.db.migrate",
        description="Apply pending global-career-engine SQLite migrations (idempotent).",
    )
    parser.add_argument("--db", default="", help="SQLite database path (default: configured workflow DB)")
    parser.add_argument("--migrations-dir", default="", help="directory containing NNN_*.sql migrations")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    ns = parser.parse_args(argv)

    try:
        result = run_migrations(
            ns.db or None,
            migrations_dir=ns.migrations_dir or None,
            verbose=not ns.json,
        )
    except MigrationError as exc:
        if ns.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"migration failed: {exc}", file=sys.stderr)
        return 1

    if ns.json:
        print(json.dumps(result.to_payload(), indent=2))
    else:
        applied = ", ".join(str(v) for v in result.applied) or "(none)"
        already = ", ".join(str(v) for v in result.already_applied) or "(none)"
        print(f"migrations applied: {applied}")
        print(f"migrations already present: {already}")
        print(f"schema_version: {result.schema_version}")
        print(f"database: {result.db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "MIGRATIONS_DIR",
    "SCHEMA_MIGRATIONS_TABLE",
    "SCHEMA_MIGRATIONS_DDL",
    "MigrationError",
    "Migration",
    "MigrationResult",
    "discover_migrations",
    "applied_versions",
    "startup_migrations_enabled",
    "run_migrations",
    "main",
]
