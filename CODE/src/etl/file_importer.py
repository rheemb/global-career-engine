"""Bulk job-file import (Polars), column normalization, and canonical dedupe.

Reads a CSV/Excel upload with **Polars** (no Pandas), maps common column
variations onto the canonical job fields, computes a deterministic
``canonical_job_id`` for each row, drops in-file duplicates and invalid rows, and
returns clean rows ready for the existing deterministic intake
(:func:`src.etl.intake.ingest_jobs_durable`).

The durable workflow store (SQLite) is the master list; re-importing a row whose
``canonical_job_id`` already exists is a no-op (intake identity), and a
substantive change produces exactly one revision.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Any

from src.db.workflow_store import stable_job_id
from src.etl.intake import canonicalize_url, job_identity

# Normalized source header -> canonical job field. Matching is on a slugified
# header (lowercase, non-alphanumerics collapsed to underscores).
COLUMN_ALIASES: dict[str, str] = {
    # company
    "company": "company",
    "company_name": "company",
    "employer": "company",
    "organization": "company",
    "organisation": "company",
    "org": "company",
    "firm": "company",
    # title
    "title": "title",
    "job_title": "title",
    "role": "title",
    "position": "title",
    "position_title": "title",
    "job": "title",
    "job_role": "title",
    # url
    "url": "url",
    "job_url": "url",
    "link": "url",
    "apply_url": "url",
    "job_link": "url",
    "posting_url": "url",
    "application_url": "url",
    "job_posting_url": "url",
    # location
    "location": "location",
    "job_location": "location",
    "city": "location",
    "region": "location",
    "country": "country",
    "market": "country",
    # description
    "job_description": "job_description",
    "description": "job_description",
    "jd": "job_description",
    "job_details": "job_description",
    "description_text": "job_description",
    "details": "job_description",
    "destination_country_code":"destination_country_code",
    "template_region":"template_region",
    "target_country":"target_country",
    "base_profile_id":"base_profile_id",
    "profile_id":"profile_id",
    "target_domain":"target_domain",
    "base_version":"base_version",
    # optional fields
    "posting_reference": "posting_reference",
    "date_posted": "date_posted",
    "posted": "date_posted",
    "posted_date": "date_posted",
    "date": "date_posted",
    "salary_range": "salary_range",
    "salary": "salary_range",
    "compensation": "salary_range",
    "pay": "salary_range",
    "score": "score",
    "match": "score",
    "match_score": "score",
    "relevance": "score",
    "relevance_score": "score",
}

CANONICAL_FIELDS = (
    "company",
    "title",
    "url",
    "location",
    "country",
    "job_description",
    "date_posted",
    "salary_range",
    "score",
)

_SUPPORTED_SUFFIXES = {".csv", ".tsv", ".txt", ".xlsx", ".xls"}
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_HTTP_RE = re.compile(r"^https?://", re.IGNORECASE)


@dataclass
class ImportStats:
    total: int = 0
    valid: int = 0
    duplicates_in_file: int = 0
    invalid: int = 0
    rows: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "valid": self.valid,
            "duplicates_in_file": self.duplicates_in_file,
            "invalid": self.invalid,
        }


TEMPLATE_HEADERS = (
    "Company",
    "Job Title",
    "URL",
    "Location",
    "Country",
    "Job Description",
    "Date Posted",
    "Salary Range",
    "Score",
)


TEMPLATE_EXAMPLE_ROW = (
    "Acme Corp",
    "Senior Data Engineer",
    "https://acme.example.com/jobs/1001",
    "Remote",
    "US",
    "Build scalable PySpark and Snowflake pipelines. Required: Python, SQL, Spark, Airflow.",
    "2026-08-01",
    "$140,000 - $170,000",
    "0.9",
)


def template_csv() -> bytes:
    """Return a ready-to-fill CSV template matching the recognized columns."""
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(TEMPLATE_HEADERS)
    writer.writerow(list(TEMPLATE_EXAMPLE_ROW))
    return buffer.getvalue().encode("utf-8")


def template_xlsx() -> bytes:
    """Return the same template as an Excel workbook (.xlsx)."""
    import io

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Jobs"
    sheet.append(list(TEMPLATE_HEADERS))
    sheet.append(list(TEMPLATE_EXAMPLE_ROW))
    for index, width in enumerate([18, 26, 46, 16, 10, 70, 14, 22, 8], start=1):
        sheet.column_dimensions[chr(64 + index)].width = width
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _slugify_header(name: str) -> str:
    return _SLUG_RE.sub("_", str(name or "").strip().lower()).strip("_")


def canonical_job_id(row: dict[str, Any]) -> str:
    """Deterministic canonical id for a job row (used to dedupe imports)."""
    return stable_job_id(job_identity(row))


def _synthetic_url(company: str, title: str) -> str:
    """Placeholder URL for rows that omit one, so intake/dedupe still works."""
    slug = _SLUG_RE.sub("-", f"{company} {title}".lower()).strip("-") or "job"
    return f"https://import.local/{slug[:120]}"


def _clean(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def normalize_columns(df: Any) -> Any:
    """Rename DataFrame columns to canonical job fields (Polars)."""
    import polars as pl

    rename: dict[str, str] = {}
    seen: set[str] = set()
    for column in df.columns:
        canonical = COLUMN_ALIASES.get(_slugify_header(column))
        if canonical and canonical not in seen:
            rename[column] = canonical
            seen.add(canonical)
    return df.rename(rename) if rename else df


def read_table(data: bytes, filename: str) -> Any:
    """Read an uploaded CSV/Excel file into a Polars DataFrame (no Pandas)."""
    import polars as pl

    suffix = "." + str(filename).lower().rsplit(".", 1)[-1] if "." in str(filename) else ""
    if suffix not in _SUPPORTED_SUFFIXES:
        raise ValueError(f"unsupported file type: {suffix or filename!r} (use CSV or Excel)")
    buffer = io.BytesIO(data)
    if suffix == ".xls" and not data.startswith(b"PK"):
        import xlrd
        book=xlrd.open_workbook(file_contents=data,on_demand=True)
        try:
            sheet=book.sheet_by_index(0)
            if not sheet.nrows:raise ValueError("The workbook has no header row.")
            headers=[]
            for i in range(sheet.ncols):
                name=str(sheet.cell_value(0,i)).strip() or f"column_{i}"
                while name in headers:name += "_duplicate"
                headers.append(name)
            rows=[]
            for i in range(1,sheet.nrows):
                values=[]
                for cell in sheet.row(i):
                    value=cell.value
                    if cell.ctype==xlrd.XL_CELL_DATE:value=xlrd.xldate_as_datetime(value,book.datemode).isoformat()
                    elif cell.ctype==xlrd.XL_CELL_NUMBER and float(value).is_integer():value=int(value)
                    values.append(str(value))
                rows.append(values)
            return pl.DataFrame(rows,schema={header:pl.String for header in headers},orient="row")
        finally:book.release_resources()
    if suffix in {".xlsx", ".xls"}:
        return pl.read_excel(buffer, engine="openpyxl")
    separator = "\t" if suffix == ".tsv" else ","
    # ``infer_schema_length=0`` keeps every column as text so identifiers such as
    # postal codes or phone-like values are never coerced to numbers.
    # ``truncate_ragged_lines`` tolerates rows with a stray unquoted comma.
    return pl.read_csv(
        buffer,
        separator=separator,
        infer_schema_length=0,
        ignore_errors=True,
        truncate_ragged_lines=True,
    )


def _row_to_job(row: dict[str, Any], *, source: str) -> dict[str, Any] | None:
    company = _clean(row.get("company"))
    title = _clean(row.get("title"))
    if not company or not title:
        return None
    url = _clean(row.get("url"))
    if not _HTTP_RE.match(url):
        url = _synthetic_url(company, title)
    url = canonicalize_url(url) or url

    job: dict[str, Any] = {
        "company": company,
        "title": title,
        "url": url,
        "apply_url": url,
        "location": _clean(row.get("location")),
        "country": _clean(row.get("country")),
        "job_description": _clean(row.get("job_description")),
        "date_posted": _clean(row.get("date_posted")),
        "posting_reference": _clean(row.get("posting_reference")),
        "salary_range": _clean(row.get("salary_range")),
        "score": _clean(row.get("score")),
        "source": source,
    }
    job = {key: value for key, value in job.items() if value or key in {"company", "title", "url"}}
    job["canonical_job_id"] = canonical_job_id(job)
    return job


def prepare_jobs(data: bytes, filename: str, *, source: str = "file_import") -> ImportStats:
    """Read, normalize, dedupe, and validate an uploaded job file.

    Returns an :class:`ImportStats` whose ``rows`` are ready for
    :func:`src.etl.intake.ingest_jobs_durable`.
    """
    df = normalize_columns(read_table(data, filename))
    columns = set(df.columns)
    stats = ImportStats()
    seen: set[str] = set()

    for raw in df.iter_rows(named=True):
        stats.total += 1
        record = {key: raw.get(key) for key in columns}
        job = _row_to_job(record, source=source)
        if job is None:
            stats.invalid += 1
            continue
        canonical = job["canonical_job_id"]
        if canonical in seen:
            stats.duplicates_in_file += 1
            continue
        seen.add(canonical)
        stats.rows.append(job)
        stats.valid += 1
    return stats


__all__ = [
    "COLUMN_ALIASES",
    "CANONICAL_FIELDS",
    "TEMPLATE_HEADERS",
    "ImportStats",
    "canonical_job_id",
    "normalize_columns",
    "read_table",
    "prepare_jobs",
    "template_csv",
    "template_xlsx",
]
