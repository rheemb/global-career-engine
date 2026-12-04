"""Intake / jobs / ETL-publication / source-lease domain (W9, audit H1)."""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from src.db.store.base import (
    IntakePersistenceResult,
    SourceState,
    _deterministic_id,
    _parse_json_obj,
    _shift_seconds,
    stable_job_id,
    utc_now,
)  # noqa: F401
from src.etl import intake


class IntakeDomain:
    """Methods were moved verbatim from WorkflowStore; they rely on the
    owner class for ``_connect``/``_read``/``transaction`` only."""


    # --- jobs / revisions / cursors ----------------------------------------

    def load_job_records(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute("SELECT payload_json FROM jobs ORDER BY created_at, job_id").fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at, job_id").fetchall()
        return [dict(row) for row in rows]

    def find_intake_job(self, conn, identity: str):
        rows = conn.execute("""
            SELECT * FROM jobs WHERE identity=? OR job_id IN (
                SELECT job_id FROM intake_job_aliases WHERE identity=? AND trusted=1
            )
        """, (identity, identity)).fetchall()
        if len(rows) > 1:
            from src.workflow.intake_coordinator import IntakeConflict
            raise IntakeConflict('ambiguous_source', 'Several records match this identity. Select an exact job.')
        return rows[0] if rows else None

    def get_job(self, identity: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = self.find_intake_job(conn, identity)
        return dict(row) if row else None

    def get_job_revision(self, job_id: str, revision_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute('SELECT payload_json FROM job_revisions WHERE job_id=? AND job_revision_id=?',
                               (job_id, revision_id)).fetchone()
        return {**json.loads(row['payload_json']), 'job_revision_id': revision_id} if row else None

    def list_revisions(self, job_id: str) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM job_revisions WHERE job_id = ? ORDER BY revision", (job_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def _upsert_job(self, conn: sqlite3.Connection, record: dict[str, Any], *, stored_identity: str = "", stored_job_id: str = "") -> None:
        identity = stored_identity or intake.job_identity(record)
        job_id = stored_job_id or stable_job_id(identity)
        revision = int(record.get("revision") or 1)
        content_hash = str(record.get("content_hash") or intake.content_fingerprint(record))
        payload = json.dumps(record, ensure_ascii=False, sort_keys=True)
        now = utc_now()
        conn.execute(
            """
            INSERT INTO jobs
            (job_id, identity, company, title, url, source, current_revision, review_status, payload_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(identity) DO UPDATE SET
                company = excluded.company,
                title = excluded.title,
                url = excluded.url,
                source = excluded.source,
                current_revision = excluded.current_revision,
                review_status = excluded.review_status,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (
                job_id,
                identity,
                str(record.get("company") or ""),
                str(record.get("title") or ""),
                str(record.get("url") or record.get("apply_url") or ""),
                str(record.get("source") or ""),
                revision,
                str(record.get("review_status") or ""),
                payload,
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO job_revisions
            (job_revision_id, job_id, revision, content_hash, changed_fields, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"{job_id}:{revision}",
                job_id,
                revision,
                content_hash,
                "[]",
                payload,
                now,
            ),
        )

    def _insert_event(self, conn: sqlite3.Connection, event: intake.IntakeEvent) -> None:
        payload = intake.event_payload(event)
        event_id = _deterministic_id(
            "evt", event.event_type, event.identity, str(event.revision), event.content_hash
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO events
            (event_id, event_type, workflow_id, job_id, identity, payload_json, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                event.event_type,
                "",
                event.job_id,
                event.identity,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                event.occurred_at,
            ),
        )

    def _upsert_cursor(
        self,
        conn: sqlite3.Connection,
        source: str,
        cursor: str,
        metadata: dict[str, Any] | None = None,
        at: str | None = None,
    ) -> None:
        now = at or utc_now()
        row = conn.execute("SELECT metadata_json FROM source_cursors WHERE source = ?", (source,)).fetchone()
        existing = _parse_json_obj(row["metadata_json"]) if row is not None else {}
        if metadata is not None:
            existing["watch"] = dict(metadata)
        conn.execute(
            """
            INSERT INTO source_cursors (source, cursor, metadata_json, last_success_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET
                cursor = excluded.cursor,
                metadata_json = excluded.metadata_json,
                last_success_at = excluded.last_success_at,
                updated_at = excluded.updated_at
            """,
            (source, cursor, json.dumps(existing, ensure_ascii=False, sort_keys=True), now, now),
        )

    def _insert_batch(
        self,
        conn: sqlite3.Connection,
        source: str,
        cursor: str,
        result: intake.IntakeResult,
        import_batch: str,
    ) -> None:
        batch_id = import_batch or f"{source}-{uuid.uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT OR REPLACE INTO ingestion_batches
            (batch_id, source, cursor, total_rows, created, updated, unchanged, duplicates, invalid, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                source,
                cursor,
                int(getattr(result, "total_rows", 0) or 0),
                int(getattr(result, "created", 0) or 0),
                int(getattr(result, "updated", 0) or 0),
                int(getattr(result, "unchanged", 0) or 0),
                int(getattr(result, "duplicates", 0) or 0),
                int(getattr(result, "invalid", 0) or 0),
                utc_now(),
            ),
        )

    def persist_intake(
        self,
        *,
        source: str,
        cursor: str,
        records: list[dict[str, Any]],
        events: list[intake.IntakeEvent],
        result: intake.IntakeResult,
        import_batch: str = "",
        metadata: dict[str, Any] | None = None,
        success_at: str | None = None,
    ) -> IntakePersistenceResult:
        """Persist job records, events, and the source cursor in ONE transaction.

        The cursor only advances if every job/event write succeeds; any error
        rolls the whole batch back so a failed import cannot silently advance
        the source position (``target.md`` section 8). ``metadata`` (the last-seen
        file snapshot) is written in the same transaction. ``success_at`` lets a
        deterministic clock record the tick time as ``last_success_at``.
        """
        with self.transaction() as conn:
            for record in records:
                self._upsert_job(conn, record)
            for event in events:
                self._insert_event(conn, event)
            self._upsert_cursor(conn, source, cursor, metadata, at=success_at)
            self._insert_batch(conn, source, cursor, result, import_batch)
        return IntakePersistenceResult(
            source=source,
            cursor=cursor,
            created=int(getattr(result, "created", 0) or 0),
            updated=int(getattr(result, "updated", 0) or 0),
            unchanged=int(getattr(result, "unchanged", 0) or 0),
            duplicates=int(getattr(result, "duplicates", 0) or 0),
            invalid=int(getattr(result, "invalid", 0) or 0),
            events=len(events),
        )

    # --- ETL publication receipts (Phase 6 two-database seam) --------------

    def has_publication(self, batch_id: str) -> bool:
        with self._read() as conn:
            row = conn.execute("SELECT 1 FROM etl_publications WHERE batch_id = ?", (batch_id,)).fetchone()
        return row is not None

    def list_publications(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM etl_publications ORDER BY published_at, batch_id").fetchall()
        return [dict(row) for row in rows]

    def publish_etl_batch(
        self,
        *,
        batch_id: str,
        rows: list[dict[str, Any]],
        source: str = "etl",
        cursor: str = "",
        snapshot_id: str = "",
    ) -> dict[str, Any]:
        """Idempotently publish a committed batch into SQLite, in ONE transaction.

        The receipt (``etl_publications.batch_id``) and the job/revision/event
        writes commit together; a replay returns ``status="duplicate"`` without
        writing anything. This is NOT a distributed transaction with DuckDB: a
        committed batch that has no receipt is re-driven by
        :func:`etl.pipeline.reconcile_publications`.

        ``intake._merge_jobs`` is the deterministic merge core reused from the
        intake seam so publication follows the same revision rules as any import.
        """
        now = utc_now()
        with self.transaction() as conn:
            existing = conn.execute("SELECT 1 FROM etl_publications WHERE batch_id = ?", (batch_id,)).fetchone()
            if existing is not None:
                return {"batch_id": batch_id, "status": "duplicate", "created": 0, "updated": 0, "unchanged": 0}
            result = self.ingest_jobs_atomic(rows, source=source, cursor=cursor, import_batch=batch_id, connection=conn)
            conn.execute(
                "INSERT INTO etl_publications (batch_id, source, cursor, snapshot_id, record_count, created, updated, "
                "unchanged, duplicates, invalid, published_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    source,
                    cursor,
                    snapshot_id,
                    len(rows),
                    int(getattr(result, "created", 0) or 0),
                    int(getattr(result, "updated", 0) or 0),
                    int(getattr(result, "unchanged", 0) or 0),
                    int(getattr(result, "duplicates", 0) or 0),
                    int(getattr(result, "invalid", 0) or 0),
                    now,
                ),
            )
        return {
            "batch_id": batch_id,
            "status": "published",
            "created": int(getattr(result, "created", 0) or 0),
            "updated": int(getattr(result, "updated", 0) or 0),
            "unchanged": int(getattr(result, "unchanged", 0) or 0),
        }

    def get_cursor(self, source: str) -> str:
        with self._read() as conn:
            row = conn.execute("SELECT cursor FROM source_cursors WHERE source = ?", (source,)).fetchone()
        return str(row["cursor"]) if row else ""

    def list_batches(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM ingestion_batches ORDER BY occurred_at").fetchall()
        return [dict(row) for row in rows]

    # --- scheduled source state / lease (Phase 14) -------------------------

    def source_state(self, source: str) -> SourceState | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM source_cursors WHERE source = ?", (source,)).fetchone()
        if row is None:
            return None
        meta = _parse_json_obj(row["metadata_json"])
        watch = meta.get("watch")
        return SourceState(
            source=row["source"],
            cursor=row["cursor"] or "",
            watch=dict(watch) if isinstance(watch, dict) else {},
            last_success_at=row["last_success_at"] or "",
            lease_owner=str(meta.get("lease_owner") or ""),
            lease_expires_at=str(meta.get("lease_expires_at") or ""),
        )

    def acquire_source_lease(
        self,
        source: str,
        owner: str,
        lease_seconds: float = 900.0,
        now: str | None = None,
    ) -> bool:
        """Atomically acquire a single-tick lease for a scheduled source."""
        now_iso = now or utc_now()
        expires = _shift_seconds(now_iso, lease_seconds)
        with self.transaction() as conn:
            row = conn.execute("SELECT metadata_json FROM source_cursors WHERE source = ?", (source,)).fetchone()
            meta = _parse_json_obj(row["metadata_json"]) if row is not None else {}
            lease_owner = str(meta.get("lease_owner") or "")
            lease_exp = str(meta.get("lease_expires_at") or "")
            free = (not lease_owner) or (bool(lease_exp) and lease_exp <= now_iso)
            if not free:
                return False
            meta["lease_owner"] = owner
            meta["lease_expires_at"] = expires
            payload = json.dumps(meta, ensure_ascii=False, sort_keys=True)
            if row is None:
                conn.execute(
                    "INSERT INTO source_cursors (source, cursor, metadata_json, last_success_at, updated_at) VALUES (?, '', ?, '', ?)",
                    (source, payload, now_iso),
                )
            else:
                conn.execute(
                    "UPDATE source_cursors SET metadata_json = ?, updated_at = ? WHERE source = ?",
                    (payload, now_iso, source),
                )
        return True

    def release_source_lease(self, source: str, owner: str) -> None:
        with self.transaction() as conn:
            row = conn.execute("SELECT metadata_json FROM source_cursors WHERE source = ?", (source,)).fetchone()
            if row is None:
                return
            meta = _parse_json_obj(row["metadata_json"])
            if str(meta.get("lease_owner") or "") != str(owner):
                return
            meta["lease_owner"] = ""
            meta["lease_expires_at"] = ""
            conn.execute(
                "UPDATE source_cursors SET metadata_json = ?, updated_at = ? WHERE source = ?",
                (json.dumps(meta, ensure_ascii=False, sort_keys=True), utc_now(), source),
            )

    def set_source_watch_metadata(self, source: str, metadata: dict[str, Any]) -> None:
        now = utc_now()
        with self.transaction() as conn:
            row = conn.execute("SELECT metadata_json FROM source_cursors WHERE source = ?", (source,)).fetchone()
            meta = _parse_json_obj(row["metadata_json"]) if row is not None else {}
            meta["watch"] = dict(metadata)
            payload = json.dumps(meta, ensure_ascii=False, sort_keys=True)
            if row is None:
                conn.execute(
                    "INSERT INTO source_cursors (source, cursor, metadata_json, last_success_at, updated_at) VALUES (?, '', ?, '', ?)",
                    (source, payload, now),
                )
            else:
                conn.execute(
                    "UPDATE source_cursors SET metadata_json = ?, updated_at = ? WHERE source = ?",
                    (payload, now, source),
                )

    def record_intake_sighting(self, conn, job_id, source, record):
        raw = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
        sighting = _deterministic_id('src', job_id, source, raw)
        conn.execute("""
            INSERT OR IGNORE INTO intake_sightings
            (sighting_id,job_id,source,original_url,resolved_url,canonical_url,destination_country_code,region,raw_json,jd_text,occurred_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (sighting, job_id, source, str(record.get('original_url') or ''), str(record.get('resolved_url') or ''),
              str(record.get('canonical_url') or ''), str(record.get('destination_country_code') or record.get('country') or ''),
              str(record.get('target_country') or ''), raw, str(record.get('job_description') or ''), utc_now()))

    def ingest_jobs_atomic(self, jobs, *, source, cursor='', import_batch='', metadata=None, success_at=None, connection=None,
                           discovery_opportunity_id=None):
        from dataclasses import replace
        from src.workflow.intake_coordinator import normalize_source, IntakeConflict, country_code
        from contextlib import nullcontext
        with (self.transaction() if connection is None else nullcontext(connection)) as conn:
            stored = [dict(r) for r in conn.execute('SELECT * FROM jobs ORDER BY created_at,job_id').fetchall()]
            records = [intake._backfill_urls(json.loads(r['payload_json'])) for r in stored]
            original = {}
            ambiguous = set()
            stored_by_id = {row['job_id']: row for row in stored}
            for record, row in zip(records, stored):
                key = intake.job_identity(record)
                if key in original:
                    ambiguous.add(key)
                original[key] = row
            aliases = {r['identity']: stored_by_id[r['job_id']] for r in conn.execute(
                'SELECT identity,job_id FROM intake_job_aliases WHERE trusted=1')}
            originals = [normalize_source(dict(job), source=source) for job in jobs]
            incoming = [dict(job) for job in originals]
            incoming_aliases = []
            for job in incoming:
                primary = intake.job_identity(job)
                keys = {primary}
                if job.get('intake_source_quality') == 'extracted' and source in {'ui', 'ui_manual_url', 'telegram_url'}:
                    from src.etl.opportunity_identity import url_requisition
                    source_url = job.get('original_url') or ''
                    source_identity = url_requisition(source_url)
                    if source_identity and source_identity != url_requisition(job['url']):
                        raise IntakeConflict('ambiguous_source', 'The extracted destination has a different requisition. Review the source.')
                    keys.add(intake.job_identity({**job, 'original_url': job['url']}))
                if keys & ambiguous:
                    raise IntakeConflict('ambiguous_source', 'Several legacy jobs match this source. Select the exact existing record.')
                matches = {row['job_id']: row for key in keys
                           for row in (original.get(key), aliases.get(key)) if row is not None}
                if len(matches) > 1:
                    raise IntakeConflict('ambiguous_source', 'Source aliases match several existing jobs.')
                if matches:
                    prior = next(iter(matches.values()))
                    old = json.loads(prior['payload_json'])
                    job['url'] = old.get('url') or old.get('apply_url')
                    job['apply_url'] = job['url']
                    job['original_url'] = old.get('original_url') or job['url']
                incoming_aliases.append(keys)

            # Original destination/profile/provenance remain authoritative on reuse.
            for job in incoming:
                prior = original.get(intake.job_identity(job))
                if prior:
                    payload=json.loads(prior['payload_json'])
                    if job.get('intake_source_quality')=='url_only':
                        job['intake_source_quality']=payload.get('intake_source_quality') or 'existing'
                        for label in ('company','title'):job[label]=payload.get(label) or job.get(label)
                    for label in ('company','title'):
                        if str(payload.get(label) or '').casefold()==str(job.get(label) or '').casefold():job[label]=payload[label]
                    for key in ('country','destination_country_code','profile_id','base_profile_id','base_version'):
                        left,right=payload.get(key),job.get(key)
                        if key in {'country','destination_country_code'}:
                            left,right=country_code(left),country_code(right)
                        if left and right and str(left).upper()!=str(right).upper():
                            raise IntakeConflict('intake_conflict',f'Existing {key} differs; existing records were preserved.',job_id=prior['job_id'])
            wanted={intake.job_identity(job) for job in incoming}
            relevant=[record for record in records if intake.job_identity(record) in wanted]
            merged,events,result=intake._merge_jobs(relevant,incoming,import_batch)
            actual={}
            for record in merged:
                identity=intake.job_identity(record);prior=original.get(identity)
                if prior:
                    previous=json.loads(prior['payload_json'])
                    for key in ('country','destination_country_code','target_country','profile_id','base_profile_id','base_version','profile_binding','source','original_url','resolved_url','canonical_url'):
                        enriching_stub=previous.get('intake_source_quality')=='url_only' and record.get('intake_source_quality')=='extracted'
                        if key in previous and not (enriching_stub and key in {'resolved_url','canonical_url'}):record[key]=previous[key]
                    if json.dumps(record,sort_keys=True,default=str)!=json.dumps(previous,sort_keys=True,default=str):
                        self._upsert_job(conn,record,stored_identity=prior['identity'],stored_job_id=prior['job_id'])
                    actual[identity]=(prior['identity'],prior['job_id'])
                else:
                    self._upsert_job(conn,record);actual[identity]=(identity,stable_job_id(identity))
                from src.db.store.opportunity_domain import bind_job
                bind_job(conn, actual[identity][1], discovery_opportunity_id)
            for record, keys in zip(incoming, incoming_aliases):
                primary = intake.job_identity(record)
                if primary in actual:
                    for key in keys | {primary}:
                        conn.execute("""
                            INSERT INTO intake_job_aliases(identity,job_id,trusted) VALUES(?,?,1)
                            ON CONFLICT(identity) DO UPDATE SET job_id=excluded.job_id,trusted=1
                            WHERE intake_job_aliases.trusted=0
                        """, (key, actual[primary][1]))
            corrected=[]
            for event in events:
                identity,jid=actual[event.identity]
                changed=replace(event,identity=identity,job_id=jid)
                self._insert_event(conn,changed);corrected.append(changed)
            for record, original_record in zip(incoming, originals):
                identity=intake.job_identity(record)
                if identity not in actual:continue
                self.record_intake_sighting(conn, actual[identity][1], source, original_record)
            self._upsert_cursor(conn,source,cursor,metadata,at=success_at);self._insert_batch(conn,source,cursor,result,import_batch)
            return replace(result,events=tuple(corrected))
