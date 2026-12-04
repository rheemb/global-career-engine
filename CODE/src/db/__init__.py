"""Database managers.

Phase 2 adds :mod:`db.duckdb_manager` only. SQLite state management arrives in
Phase 6. DuckDB holds raw/clean ETL batches and rebuildable analytics; it is
never the authority for workflow/approval state (decision D4).
"""

__all__: list[str] = []
