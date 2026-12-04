"""Phase 2 tests for the Polars + DuckDB batch pipeline (new architecture).

Hermetic: temporary DuckDB files, injected clock, fake normalizer, in-memory
publication sink. No network, no provider, no production database.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from db.duckdb_manager import DuckDBManager
from etl.models import EtlProvenance, JobRecord
from etl.pipeline import EtlPipeline, InMemoryPublicationSink

FIXED = datetime(2026, 9, 27, 8, 0, 0, tzinfo=timezone.utc)


def _row(title: str, url: str, site: str = "indeed") -> dict:
    return {
        "site": site,
        "title": title,
        "company": "Example Co",
        "location": "Dublin, Ireland",
        "date_posted": "2026-09-20",
        "job_url": url,
        "description": "Python SQL pipelines.",
    }


def _make_job(row: dict) -> JobRecord | None:
    if row.get("title") == "REJECT":
        return None
    return JobRecord(
        job_id="job-" + str(row.get("job_url")),
        country="Ireland",
        company_name=str(row.get("company") or ""),
        job_title=str(row.get("title") or ""),
        apply_url=str(row.get("job_url") or ""),
        source_url=str(row.get("job_url") or ""),
        source_type="job_board",
        source_provider="vendored_jobspy",
        source_site=str(row.get("site") or ""),
        description=str(row.get("description") or ""),
        provenance=EtlProvenance(provider="vendored_jobspy", site=str(row.get("site") or "")),
    )


def _manager(tmp_path: Path) -> DuckDBManager:
    return DuckDBManager(tmp_path / "analytics.duckdb")


def test_commits_batch_publishes_manifest_and_stamps_provenance(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    sink = InMemoryPublicationSink()
    pipeline = EtlPipeline(manager, sink, clock=lambda: FIXED)

    manifest = pipeline.run(
        [_row("Data Engineer", "https://ex.example/1"), _row("Analytics Engineer", "https://ex.example/2")],
        normalize=_make_job,
        source="job_boards",
        batch_id="ETL-0001",
        provider="vendored_jobspy",
        query="data engineer",
    )

    assert manifest.committed is True
    assert manifest.raw_count == 2
    assert manifest.clean_count == 2
    assert manifest.invalid_count == 0
    assert sink.calls == 1
    assert len(sink.records["ETL-0001"]) == 2

    batches = manager.list_batches()
    assert len(batches) == 1
    assert batches[0]["batch_id"] == "ETL-0001"
    assert batches[0]["committed"] is True
    assert manager.scalar("SELECT count(*) FROM clean_jobs") == 2
    assert manager.scalar("SELECT count(*) FROM raw_jobs") == 2

    stored = sink.records["ETL-0001"][0]
    assert stored["provenance"]["batch_id"] == "ETL-0001"
    assert stored["provenance"]["raw_hash"]
    assert stored["provenance"]["normalized_hash"]
    assert stored["provenance"]["raw_hash"] != stored["provenance"]["normalized_hash"]


def test_duplicate_and_invalid_rows_are_counted(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    sink = InMemoryPublicationSink()
    pipeline = EtlPipeline(manager, sink, clock=lambda: FIXED)

    rows = [
        _row("Data Engineer", "https://ex.example/1"),
        _row("Data Engineer", "https://ex.example/1"),  # duplicate job_id
        _row("REJECT", "https://ex.example/3"),          # normalizer returns None
    ]
    manifest = pipeline.run(rows, normalize=_make_job, source="job_boards", batch_id="ETL-0002")

    assert manifest.raw_count == 3
    assert manifest.clean_count == 1
    assert manifest.invalid_count == 1
    assert manifest.duplicate_count == 1


def test_replay_same_batch_id_is_idempotent(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    sink = InMemoryPublicationSink()
    pipeline = EtlPipeline(manager, sink, clock=lambda: FIXED)
    rows = [_row("Data Engineer", "https://ex.example/1")]

    first = pipeline.run(rows, normalize=_make_job, source="job_boards", batch_id="ETL-0003")
    second = pipeline.run(rows, normalize=_make_job, source="job_boards", batch_id="ETL-0003")

    assert first.raw_hash == second.raw_hash
    assert manager.scalar("SELECT count(*) FROM clean_jobs WHERE batch_id = 'ETL-0003'") == 1
    assert manager.scalar("SELECT count(*) FROM etl_batches WHERE batch_id = 'ETL-0003'") == 1
    # The sink is called on each run but stores the latest committed batch only.
    assert sink.calls == 2
    assert len(sink.records["ETL-0003"]) == 1


def test_failed_batch_is_not_committed_or_published(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    sink = InMemoryPublicationSink()
    pipeline = EtlPipeline(manager, sink, clock=lambda: FIXED)

    def boom(row: dict) -> JobRecord | None:
        raise RuntimeError("normalizer failure")

    with pytest.raises(RuntimeError):
        pipeline.run([_row("Data Engineer", "https://ex.example/1")], normalize=boom, source="job_boards", batch_id="ETL-0004")

    assert manager.scalar("SELECT count(*) FROM etl_batches") == 0
    assert manager.scalar("SELECT count(*) FROM clean_jobs") == 0
    assert sink.calls == 0


def test_distinct_jobs_are_not_merged(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    pipeline = EtlPipeline(manager, InMemoryPublicationSink(), clock=lambda: FIXED)
    manifest = pipeline.run(
        [_row("Data Engineer", "https://ex.example/1"), _row("Data Engineer", "https://ex.example/2")],
        normalize=_make_job,
        source="job_boards",
        batch_id="ETL-0005",
    )
    assert manifest.clean_count == 2
    assert manager.scalar("SELECT count(*) FROM clean_jobs") == 2
