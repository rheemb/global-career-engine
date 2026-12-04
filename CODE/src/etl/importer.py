"""Deterministic import of JSON/CSV/XLSX job exports (Phase 2).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/core/discovery/importer.py``. Row-field mapping
and normalization are preserved; the review-queue export and the
``layoff_pilot.core.shared.paths`` dependency are removed. The default output
path now lives under the destination ``db/`` directory.

Deliberate destination change: the ``to_review`` / review-queue rebuild is
deferred to the phase that owns the review queue; the parameter is removed
rather than silently ignored.
"""

from __future__ import annotations

import argparse
import csv
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.etl import intake
import src.paths as paths
DISCOVERY_PATH = paths.DB_DIR / "discovery_candidates.jsonl"

FIELD_MAP = {
    "company": ("company_name", "company"),
    "title": ("job_title", "title"),
    "url": ("apply_url", "job_url", "url"),
    "job_description": ("job_description", "description"),
    "score": ("relevance_score", "match_score", "score"),
}


@dataclass(frozen=True)
class ImportResult:
    input_path: Path
    output_path: Path
    format: str
    total_rows: int
    imported: int
    updated: int
    duplicates: int
    invalid: int
    events: tuple[Any, ...] = ()


def _first(raw: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = raw.get(name)
        if value not in (None, ""):
            return value
    return ""


def _string(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _score(value: Any) -> float:
    try:
        text = _string(value).removesuffix("/5").strip()
        return float(text) if text else 0.0
    except (TypeError, ValueError):
        return 0.0


def _valid_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
    except Exception:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _batch_id(input_path: Path) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{input_path.stem}-{stamp}"


def _source_for(raw: dict[str, Any], input_path: Path) -> str:
    source = _string(raw.get("source"))
    if source:
        return source
    name = input_path.name.lower()
    if "portal" in name or _string(raw.get("extractor")) in {"greenhouse", "lever", "ashby"}:
        return "portal_scanner"
    if "mini" in name or raw.get("search_keyword") or raw.get("relevance_score") is not None:
        return "mini_google"
    if "field" in name or raw.get("job_description") or raw.get("description"):
        return "direct_jd_field"
    return "manual_url"


def normalize_job(raw: dict[str, Any], input_path: Path | None = None, import_batch: str = "") -> dict[str, Any]:
    input_path = input_path or Path("import")
    company = _string(_first(raw, *FIELD_MAP["company"]))
    title = _string(_first(raw, *FIELD_MAP["title"]))
    url = _string(_first(raw, *FIELD_MAP["url"]))
    job_description = _string(_first(raw, *FIELD_MAP["job_description"]))
    score = _score(_first(raw, *FIELD_MAP["score"]))
    source = _source_for(raw, input_path)

    return {
        "company": company,
        "title": title,
        "url": url,
        "apply_url": url,
        "location": _string(raw.get("location")) or "Remote / Not Specified",
        "job_description": job_description,
        "source": source,
        "search_keyword": _string(raw.get("search_keyword")),
        "score": score,
        "date_posted": _string(raw.get("date_posted")),
        "salary_range": _string(raw.get("salary_range")),
        "review_status": _string(raw.get("review_status")) or "pending",
        "import_batch": import_batch,
    }


def _job_key(job: dict[str, Any]) -> tuple[str, str, str]:
    return (
        _string(job.get("company")).lower(),
        _string(job.get("title")).lower(),
        _string(job.get("url") or job.get("apply_url")).lower(),
    )


def _load_json(input_path: Path) -> list[dict[str, Any]]:
    data = json.loads(input_path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("jobs", data.get("results", data.get("items", [])))
    if not isinstance(data, list):
        raise ValueError(f"expected JSON list or object containing jobs/results/items, got {type(data).__name__}")
    return [row for row in data if isinstance(row, dict)]


def _load_csv(input_path: Path) -> list[dict[str, Any]]:
    with input_path.open("r", encoding="utf-8-sig", newline="") as f:
        return [dict(row) for row in csv.DictReader(f)]


def _load_xlsx(input_path: Path) -> list[dict[str, Any]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("XLSX import requires openpyxl. Install with `pip install openpyxl`.") from exc

    wb = load_workbook(input_path, read_only=True, data_only=True)
    try:
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
    finally:
        wb.close()
    if not rows:
        return []
    headers = [_string(h) for h in rows[0]]
    records = []
    for row in rows[1:]:
        records.append({headers[i]: row[i] if i < len(row) else "" for i in range(len(headers)) if headers[i]})
    return records


def load_rows(input_path: Path) -> list[dict[str, Any]]:
    suffix = input_path.suffix.lower()
    if suffix == ".json":
        return _load_json(input_path)
    if suffix == ".csv":
        return _load_csv(input_path)
    if suffix == ".xlsx":
        return _load_xlsx(input_path)
    raise ValueError(f"unsupported import format: {suffix}. Use .json, .csv, or .xlsx")


def _load_existing(output_path: Path) -> list[dict[str, Any]]:
    if not output_path.exists():
        return []
    records = []
    for line in output_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "url" not in record and record.get("apply_url"):
            record["url"] = record["apply_url"]
        if "apply_url" not in record and record.get("url"):
            record["apply_url"] = record["url"]
        records.append(record)
    return records


def import_jobs(
    input_path: Path,
    output_path: Path = DISCOVERY_PATH,
    event_sink: "intake.IntakeEventSink | None" = None,
) -> ImportResult:
    """Import a JSON/CSV/XLSX export through the deterministic intake seam.

    Public behavior is unchanged for existing callers, but duplicates are now
    detected by stable identity and a meaningful content fingerprint, so
    re-importing unchanged rows produces no new revision or event. An optional
    ``event_sink`` receives one event per created/updated candidate; durable
    event persistence is a later phase.
    """
    if not input_path.exists():
        raise FileNotFoundError(f"input file not found: {input_path}")

    rows = load_rows(input_path)
    batch = _batch_id(input_path)
    jobs = [normalize_job(row, input_path=input_path, import_batch=batch) for row in rows]

    result = intake.ingest_jobs(
        jobs,
        repository=intake.JsonlIntakeRepository(output_path),
        event_sink=event_sink,
        import_batch=batch,
    )

    return ImportResult(
        input_path=input_path,
        output_path=output_path,
        format=input_path.suffix.lower().lstrip("."),
        total_rows=result.total_rows,
        imported=result.created,
        updated=result.updated,
        duplicates=result.duplicates,
        invalid=result.invalid,
        events=result.events,
    )


def _print_result(result: ImportResult) -> None:
    print(f"Imported file: {result.input_path}")
    print(f"Format: {result.format}")
    print(f"Rows: {result.total_rows}")
    print(f"New jobs: {result.imported}")
    print(f"Updated jobs: {result.updated}")
    print(f"Duplicates skipped: {result.duplicates}")
    print(f"Invalid skipped: {result.invalid}")
    print(f"Output: {result.output_path}")


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import job exports into discovery_candidates.jsonl")
    parser.add_argument("--input", required=True, help="Path to .json, .csv, or .xlsx job export")
    parser.add_argument("--output", default=str(DISCOVERY_PATH), help="Output JSONL path")
    ns = parser.parse_args(args)

    try:
        result = import_jobs(Path(ns.input), output_path=Path(ns.output))
    except Exception as exc:
        print(f"Import failed: {exc}")
        return 1
    _print_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
