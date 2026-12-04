"""Database CLI for global-career-engine.

Usage::

    python -m src.db init

Initializes the configured operational stores using the existing logic:

- ``state.sqlite`` — authoritative SQLite state, WAL-enabled, all migrations
  applied via :func:`db.migrate.run_migrations` / :func:`db.sqlite_manager.connect_sqlite`;
- ``analytics.duckdb`` — rebuildable DuckDB projection via
  :class:`db.duckdb_manager.DuckDBManager`.

``python -m src.db backup [--keep N]`` (W16, plan 11 §4.2) takes a WAL-safe
online SQLite backup of the state + checkpoint databases into
``<operational dir>/backups/<utc-stamp>/`` and prunes stamp directories
beyond ``--keep`` (default 7). DuckDB is rebuildable and not backed up.

No argument (or an invalid one) prints usage.
"""

from __future__ import annotations

import sys
from pathlib import Path

USAGE = "Usage: python -m src.db init | python -m src.db seed-vault [--country US] | python -m src.db backup [--keep N] [--restore-ready]"


def _src_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _ensure_src_on_path() -> None:
    src = str(_src_dir())
    if src not in sys.path:
        sys.path.insert(0, src)


def init() -> int:
    _ensure_src_on_path()

    from src.paths import analytics_db_path, load_project_env, state_db_path

    load_project_env()
    from src.db.duckdb_manager import DuckDBManager
    from src.db.migrate import run_migrations
    from src.db.sqlite_manager import connect_sqlite

    state_path = state_db_path()
    analytics_path = analytics_db_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    analytics_path.parent.mkdir(parents=True, exist_ok=True)

    # SQLite (authoritative): apply migrations (WAL + busy_timeout applied by the
    # shared connection factory) and confirm journal_mode.
    result = run_migrations(state_path)
    conn = connect_sqlite(state_path)
    try:
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        conn.close()

    # DuckDB (rebuildable projection): create the schema.
    manager = DuckDBManager(analytics_path)
    manager.initialize()
    manager.close()

    print(f"Initialized SQLite state DB: {state_path} (schema v{result.schema_version}, journal_mode={journal_mode})")
    print(f"Initialized DuckDB analytics DB: {analytics_path}")
    print("Success: both databases were created.")
    return 0


def seed_vault(argv: list[str]) -> int:
    """W5 (G11): seed the answer vault from my_profile.yaml + country agents.

    ``python -m src.db seed-vault [--country US]`` — one owner review, durable
    reuse (doc 04 §4.1.1). Demographic keys are never seeded; unknown keys are
    skipped loudly; every seeded row is editable in Settings -> Answer Vault.
    """
    _ensure_src_on_path()
    from src.paths import load_project_env, workflow_db_path

    load_project_env()
    country = ""
    if "--country" in argv:
        index = argv.index("--country")
        if index + 1 < len(argv):
            country = argv[index + 1]
    from src.db.migrate import run_migrations
    from src.db.workflow_store import WorkflowStore

    db_path = workflow_db_path()
    run_migrations(db_path)
    store = WorkflowStore(db_path)
    try:
        from src.agents.answer_vault import seed_vault_from_profile

        result = seed_vault_from_profile(store, country_code=country)
    except Exception as exc:  # noqa: BLE001 - operator-facing failure
        print(f"seed-vault failed: {exc}")
        return 1
    suffix = f" (country {country})" if country else ""
    print(f"Seeded {result['seeded']} vault answer(s){suffix}: {', '.join(result['keys'])}")
    print("Success: answer vault seeded.")
    return 0


def backup(argv: list[str]) -> int:
    """W16 (plan 11 §4.2): WAL-safe online backup of the operational DBs.

    ``python -m src.db backup [--keep N]`` — state + checkpoint databases
    into ``<operational dir>/backups/<utc-stamp>/``; DuckDB is rebuildable
    and intentionally skipped (D4).
    """
    _ensure_src_on_path()
    from src.paths import load_project_env

    load_project_env()
    keep = 7
    if "--keep" in argv:
        index = argv.index("--keep")
        if index + 1 < len(argv):
            try:
                keep = int(argv[index + 1])
            except ValueError:
                print("backup failed: --keep must be an integer")
                return 1
    from src.db.backup import run_backup

    try:
        result = run_backup(keep=keep, include_documents="--restore-ready" in argv)
    except (OSError, ValueError) as exc:
        print(f"backup failed: {exc}")
        return 1
    for skipped in result["skipped"]:
        print(f"Skipped {skipped}")
    if result["errors"]:
        for error in result["errors"]:
            print(f"Error: {error}")
        print("backup failed")
        return 1
    if not result["backed_up"]:
        print("backup failed: no operational databases found to back up")
        return 1
    names = ", ".join(result["backed_up"])
    print(f"Backed up {names} to {result['destination']}")
    if result["pruned"]:
        print(f"Pruned {result['pruned']} old backup directori(es) (keep={keep})")
    print("Success: backup complete.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["init"]:
        return init()
    if args[:1] == ["seed-vault"]:
        return seed_vault(args[1:])
    if args[:1] == ["backup"]:
        return backup(args[1:])
    print(USAGE)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
