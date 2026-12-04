"""Polars + DuckDB ETL batch pipeline with committed manifests (Phase 2).

This is the new architecture seam that does not exist in either source repo:

- incoming rows (already converted from the upstream Pandas DataFrame by
  :func:`etl.normalizer.dataframe_to_rows`) cross a **single Pandas→Polars
  boundary** here via ``polars.from_dicts``;
- a per-row normalizer turns raw rows into validated ``JobRecord`` objects,
  with invalid/duplicate rows counted rather than dropped silently;
- a DuckDB transaction stages ``raw_jobs``/``clean_jobs``/``source_observations``
  and only marks ``etl_batches.committed = TRUE`` if the whole transaction
  succeeds. A failed batch leaves no committed manifest and is not published;
- an injected :class:`PublicationSink` then receives the committed manifest and
  clean records. SQLite authority and the durable publication receipt arrive in
  Phase 6, so the sink here is hermetic (in-memory by default in tests).

No network, provider, or live-scrape call is made by this module.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Protocol

import polars as pl

from src.db.duckdb_manager import DuckDBManager
from src.etl.models import EtlProvenance, JDExtractionSnapshot, JobRecord

RowNormalizer = Callable[[dict[str, Any]], "JobRecord | None"]
Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BatchManifest:
    batch_id: str
    source: str
    provider: str
    query: str
    captured_at: str
    raw_count: int
    clean_count: int
    invalid_count: int
    duplicate_count: int
    raw_hash: str
    normalized_hash: str
    committed: bool = True


class PublicationSink(Protocol):
    """Receives a committed batch. Must be idempotent on ``batch_id``."""

    def publish(self, manifest: BatchManifest, records: list[dict[str, Any]]) -> None:
        ...


class InMemoryPublicationSink:
    """Test/single-process sink; keyed by batch id so replays do not duplicate."""

    def __init__(self) -> None:
        self.manifests: dict[str, BatchManifest] = {}
        self.records: dict[str, list[dict[str, Any]]] = {}
        self.calls: int = 0

    def publish(self, manifest: BatchManifest, records: list[dict[str, Any]]) -> None:
        self.calls += 1
        self.manifests[manifest.batch_id] = manifest
        self.records[manifest.batch_id] = list(records)


class EtlPipeline:
    def __init__(self, manager: DuckDBManager, sink: PublicationSink, *, clock: Clock | None = None) -> None:
        self.manager = manager
        self.sink = sink
        self.clock = clock or _utc_now
        self.manager.initialize()

    def run(
        self,
        rows: Iterable[dict[str, Any]],
        *,
        normalize: RowNormalizer,
        source: str,
        batch_id: str,
        provider: str = "",
        query: str = "",
    ) -> BatchManifest:
        raw_rows = [dict(row) for row in rows]
        captured_at = self.clock().isoformat()

        # Single Pandas -> Polars boundary. ``frame`` is the analytics view of
        # the raw batch; the domain normalizer works on plain dicts.
        frame = pl.from_dicts(raw_rows) if raw_rows else pl.DataFrame()
        frame_rows = frame.to_dicts() if frame.height else []

        clean_records: list[dict[str, Any]] = []
        clean_jobs: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        seen_job_ids: set[str] = set()
        invalid = 0
        duplicates = 0

        for index, row in enumerate(frame_rows):
            raw_hash = _sha256(row)
            # A row the normalizer rejects (returns ``None``) is counted invalid.
            # A raised exception is a programming error and fails the whole batch
            # (nothing is committed or published).
            job = normalize(row)
            if job is None:
                invalid += 1
                continue
            if job.job_id in seen_job_ids:
                duplicates += 1
                continue
            seen_job_ids.add(job.job_id)

            provenance = job.provenance or EtlProvenance()
            provenance = provenance.model_copy(
                update={
                    "batch_id": batch_id,
                    "provider": provenance.provider or provider,
                    "site": provenance.site or str(row.get("site") or ""),
                    "query": provenance.query or query,
                    "captured_at": captured_at,
                    "raw_hash": raw_hash,
                }
            )
            job.provenance = provenance
            normalized_hash = _sha256(job.model_dump(mode="json"))
            job.provenance = job.provenance.model_copy(update={"normalized_hash": normalized_hash})

            payload = job.model_dump(mode="json")
            clean_jobs.append(
                {
                    "batch_id": batch_id,
                    "job_id": job.job_id,
                    "country": job.country,
                    "company_name": job.company_name,
                    "job_title": job.job_title,
                    "apply_url": job.apply_url,
                    "source_type": job.source_type,
                    "source_provider": job.source_provider,
                    "source_site": job.source_site,
                    "posting_date": job.posting_date or "",
                    "freshness": job.freshness,
                    "role_keyword": job.role_keyword,
                    "description": job.description,
                    "total_score": float(job.scores.total_score),
                    "priority": job.scores.priority,
                    "raw_hash": raw_hash,
                    "normalized_hash": normalized_hash,
                    "payload_json": _canonical_json(job.model_dump(mode="json")),
                }
            )
            observations.append(
                {
                    "batch_id": batch_id,
                    "job_id": job.job_id,
                    "source_url": job.source_url or job.apply_url,
                    "signal_phrases_json": _canonical_json(list(job.immigration_signals.signal_phrases)),
                }
            )
            clean_records.append(job.model_dump(mode="json"))

        raw_hash = _sha256(raw_rows)
        normalized_hash = _sha256(clean_records)

        with self.manager.transaction() as conn:
            # Idempotent replay: replace any prior attempt for this batch id.
            for table in ("raw_jobs", "clean_jobs", "source_observations", "etl_batches"):
                conn.execute(f"DELETE FROM {table} WHERE batch_id = ?", [batch_id])
            if raw_rows:
                conn.executemany(
                    "INSERT INTO raw_jobs (batch_id, row_index, source, provider, site, query, raw_hash, payload_json, captured_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            batch_id,
                            index,
                            source,
                            provider,
                            str(row.get("site") or ""),
                            query,
                            _sha256(row),
                            _canonical_json(row),
                            captured_at,
                        )
                        for index, row in enumerate(frame_rows)
                    ],
                )
            if clean_jobs:
                conn.executemany(
                    "INSERT INTO clean_jobs (batch_id, job_id, country, company_name, job_title, apply_url, source_type, "
                    "source_provider, source_site, posting_date, freshness, role_keyword, description, total_score, priority, "
                    "raw_hash, normalized_hash, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            item["batch_id"], item["job_id"], item["country"], item["company_name"], item["job_title"],
                            item["apply_url"], item["source_type"], item["source_provider"], item["source_site"],
                            item["posting_date"], item["freshness"], item["role_keyword"], item["description"],
                            item["total_score"], item["priority"], item["raw_hash"], item["normalized_hash"], item["payload_json"],
                        )
                        for item in clean_jobs
                    ],
                )
            if observations:
                conn.executemany(
                    "INSERT INTO source_observations (batch_id, job_id, source_url, signal_phrases_json) VALUES (?, ?, ?, ?)",
                    [(o["batch_id"], o["job_id"], o["source_url"], o["signal_phrases_json"]) for o in observations],
                )
            conn.execute(
                "INSERT INTO etl_batches (batch_id, source, provider, query, captured_at, raw_count, clean_count, "
                "invalid_count, duplicate_count, raw_hash, normalized_hash, committed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, TRUE)",
                [
                    batch_id, source, provider, query, captured_at, len(frame_rows), len(clean_jobs),
                    invalid, duplicates, raw_hash, normalized_hash,
                ],
            )

        manifest = BatchManifest(
            batch_id=batch_id,
            source=source,
            provider=provider,
            query=query,
            captured_at=captured_at,
            raw_count=len(frame_rows),
            clean_count=len(clean_jobs),
            invalid_count=invalid,
            duplicate_count=duplicates,
            raw_hash=raw_hash,
            normalized_hash=normalized_hash,
            committed=True,
        )
        self.sink.publish(manifest, clean_records)
        return manifest

    def record_extraction(self, snapshot: JDExtractionSnapshot) -> None:
        """Persist a JD extraction snapshot (idempotent on ``extraction_id``).

        Traceability only: this links a stored job/result to its original and
        resolved URLs, extraction method/status, hashes and diagnostics. It does
        not influence workflow or approval state.
        """
        with self.manager.transaction() as conn:
            conn.execute("DELETE FROM jd_extractions WHERE extraction_id = ?", [snapshot.extraction_id])
            conn.execute(
                "INSERT INTO jd_extractions (extraction_id, original_url, resolved_url, ats, status, method, "
                "source_hash, content_hash, text_length, diagnostics_count, retryable, raw_artifact_ref, captured_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    snapshot.extraction_id,
                    snapshot.original_url,
                    snapshot.resolved_url,
                    snapshot.ats,
                    snapshot.status,
                    snapshot.method,
                    snapshot.source_hash,
                    snapshot.content_hash,
                    snapshot.text_length,
                    snapshot.diagnostics_count,
                    snapshot.retryable,
                    snapshot.raw_artifact_ref,
                    snapshot.captured_at,
                ],
            )


def job_record_to_intake_row(record: dict[str, Any]) -> dict[str, Any]:
    """Map a clean :class:`etl.models.JobRecord` dump to an intake job row.

    Keeps the two-database seam explicit: DuckDB stores the domain record, and
    SQLite's deterministic merge works on intake rows.
    """
    scores = record.get("scores") or {}
    url = record.get("apply_url") or record.get("source_url") or ""
    return {
        "company": record.get("company_name") or "",
        "title": record.get("job_title") or "",
        "url": url,
        "apply_url": url,
        "original_url": record.get("source_url") or url,
        "resolved_url": url,
        "raw_source": dict(record),
        "location": record.get("location") or "",
        "job_description": record.get("description") or "",
        "source": record.get("source_provider") or "etl",
        "score": scores.get("total_score", 0) if isinstance(scores, dict) else 0,
        "date_posted": record.get("posting_date") or "",
        "country": record.get("country") or "",
    }


class SqlitePublicationSink:
    """Publish committed DuckDB batches into SQLite via idempotent receipts.

    This is the destination side of the two-database seam: SQLite is
    authoritative and consumes a committed batch exactly once (keyed by
    ``batch_id``). Re-publishing the same batch is a no-op. A committed batch
    with no receipt is repairable with :func:`reconcile_publications`.
    """

    def __init__(self, store: Any, *, row_mapper: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        self.store = store
        self.row_mapper = row_mapper or job_record_to_intake_row

    def publish(self, manifest: BatchManifest, records: list[dict[str, Any]]) -> dict[str, Any]:
        rows = [self.row_mapper(record) for record in records]
        return self.store.publish_etl_batch(
            batch_id=manifest.batch_id,
            rows=rows,
            source=manifest.source,
            cursor=manifest.query,
            snapshot_id=manifest.normalized_hash,
        )


def reconcile_publications(
    manager: DuckDBManager,
    store: Any,
    *,
    row_mapper: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> list[str]:
    """Repair the two-database seam: publish committed batches lacking a receipt.

    Reads committed manifests from DuckDB, publishes each missing one into SQLite
    (idempotently), and returns the batch ids newly published. This is explicit
    reconciliation rather than a distributed transaction.
    """
    mapper = row_mapper or job_record_to_intake_row
    # A freshly created analytics database may not have its schema yet; creating
    # it is idempotent and never touches SQLite (the authority).
    manager.initialize()
    reconciled: list[str] = []
    for batch in manager.list_committed_batches():
        batch_id = batch["batch_id"]
        if store.has_publication(batch_id):
            continue
        rows = [mapper(record) for record in manager.clean_records(batch_id)]
        store.publish_etl_batch(
            batch_id=batch_id,
            rows=rows,
            source=str(batch.get("source") or "etl"),
            cursor=str(batch.get("query") or ""),
            snapshot_id=str(batch.get("normalized_hash") or ""),
        )
        reconciled.append(batch_id)
    return reconciled


__all__ = [
    "BatchManifest",
    "PublicationSink",
    "InMemoryPublicationSink",
    "SqlitePublicationSink",
    "EtlPipeline",
    "RowNormalizer",
    "job_record_to_intake_row",
    "reconcile_publications",
]
