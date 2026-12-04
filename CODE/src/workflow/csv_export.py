"""CSV export projections for the UI (Polars-backed).

Streams the current workflow/application list and the base-resume registry as
downloadable CSV. Uses Polars (no Pandas). The SQLite workflow store is the
master list; this module only reads.
"""

from __future__ import annotations

from typing import Any

WORKFLOW_COLUMNS = (
    "Workflow ID",
    "Company",
    "Role",
    "Country",
    "Status",
    "Alignment Score",
    "Base Resume Used",
    "Date Created",
)

RESUME_COLUMNS = (
    "Profile ID",
    "Target Country",
    "Target Domain",
    "Version",
    "Parser",
    "Filename",
    "Document Digest",
    "Last Registered",
)


def _base_resume_label(store: Any, workflow_id: str, country: str) -> str:
    try:
        draft = store.latest_resume_draft(workflow_id)
    except Exception:  # noqa: BLE001
        draft = None
    if not draft:
        return ""
    domain = _selected_domain(store, workflow_id)
    country_code = str(draft.get("country") or country or "").strip().upper()
    return f"{country_code}_{domain}" if country_code else domain


def _selected_domain(store: Any, workflow_id: str) -> str:
    try:
        state = store.load_graph_state(workflow_id) or {}
        workflow = state.get("workflow")
    except Exception:  # noqa: BLE001
        workflow = None
    from src.workflow.artifacts import _selected_domain as _impl

    return _impl(workflow)


def workflows_csv(store: Any, approval_service: Any, *, job_lookup: Any = None) -> bytes:
    """Return the application list as CSV bytes."""
    import polars as pl

    from src.workflow.ui_data import grid_rows

    grid = grid_rows(store, approval_service, job_lookup=job_lookup, unpaginated=True)
    rows: list[dict[str, Any]] = []
    for row in grid.get("rows", []):
        workflow_id = str(row.get("id") or "")
        country = str(row.get("country") or "")
        alignment = row.get("alignment")
        rows.append(
            {
                "Workflow ID": workflow_id,
                "Company": row.get("company", ""),
                "Role": row.get("role", ""),
                "Country": country,
                "Status": row.get("status", ""),
                "Alignment Score": "" if alignment is None else alignment,
                "Base Resume Used": _base_resume_label(store, workflow_id, country),
                "Date Created": row.get("created_at", ""),
            }
        )

    frame = pl.DataFrame(rows, schema={column: pl.Utf8 for column in WORKFLOW_COLUMNS}) if rows else pl.DataFrame({column: [] for column in WORKFLOW_COLUMNS})
    buffer = frame.write_csv()
    return buffer.encode("utf-8") if isinstance(buffer, str) else bytes(buffer)


def resumes_csv(resume_rows: list[dict[str, Any]]) -> bytes:
    """Return the base-resume registry as CSV bytes."""
    import polars as pl

    rows: list[dict[str, Any]] = []
    for row in resume_rows or []:
        rows.append(
            {
                "Profile ID": row.get("profile_id", ""),
                "Target Country": row.get("country", ""),
                "Target Domain": row.get("domain", ""),
                "Version": row.get("version", ""),
                "Parser": row.get("parser_version", ""),
                "Filename": row.get("filename", ""),
                "Document Digest": row.get("document_digest", ""),
                "Last Registered": row.get("created_at", ""),
            }
        )
    frame = pl.DataFrame(rows, schema={column: pl.Utf8 for column in RESUME_COLUMNS}) if rows else pl.DataFrame({column: [] for column in RESUME_COLUMNS})
    buffer = frame.write_csv()
    return buffer.encode("utf-8") if isinstance(buffer, str) else bytes(buffer)


__all__ = ["WORKFLOW_COLUMNS", "RESUME_COLUMNS", "workflows_csv", "resumes_csv"]
