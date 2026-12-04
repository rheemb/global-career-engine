"""global-career-engine source root (Phase 1).

Package mapping decision (see docs/architecture/decisions.md, D3): the physical
``src/`` directory is the import root (src-layout). The requested subdirectories
are top-level import packages/modules:

    workflow.domain, workflow.compat       -> src/workflow/
    etl.models                             -> src/etl/
    ingestion.contracts                    -> src/ingestion/
    paths                                  -> src/paths.py

The distribution name is ``global-career-engine`` and ``pyproject.toml`` maps
``package-dir = {"" = "src"}`` so an installed build exposes the same top-level
names. This keeps ``import db`` from resolving to an unrelated top-level ``db``
package (the workflow SQLite manager lives under ``db.`` only from Phase 6).

This module intentionally performs no I/O at import time.
"""

from .runtime import configure_environment

configure_environment()
__all__: list[str] = []
