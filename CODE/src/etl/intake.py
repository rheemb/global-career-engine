"""Deterministic job intake, identity, and revision tracking (Phase 2).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/intake.py``. It remains the single deterministic
seam for turning normalized job rows into de-duplicated, versioned candidates:

- ATS identity qualified by its issuer, with unproved custom domains kept
  separate from hosted ATS records;
- canonical URLs that strip known tracking parameters but retain identity
  parameters such as ``ashby_jid``;
- a meaningful content fingerprint that ignores operator/timestamp fields;
- idempotent upsert: re-importing unchanged content produces no event, and a
  substantive change produces exactly one revision and one event.

Deliberate destination changes:
- ``prepare_export_rows`` (a Mini-Google export adapter) is deferred to the phase
  that ports that source; it is intentionally not imported here.

Phase 2 scope: the JSONL repository and event sink below are the compatibility
path. Durable database persistence and cursors are Phase 6; no database, cron,
graph, Telegram, LLM, or model call is introduced here.
"""

from __future__ import annotations

from src.etl.url_trust import is_trusted_subdomain, validate_public_url

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_LOCATION = "Remote / Not Specified"

# Query parameters that never identify a posting and are safe to drop.
TRACKING_QUERY_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "utm_name",
        "gclid",
        "fbclid",
        "msclkid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "_hsenc",
        "_hsmi",
        "hsa_cam",
        "hsa_grp",
        "trk",
        "trkcampaign",
        "trackingid",
        "ref",
        "referrer",
        "gh_src",
        "lever-source",
        "lever-origin",
    }
)

# Fields that are set by human review/operator action and must never be reset
# by a re-import.
OPERATOR_FIELDS = ("review_status", "review_notes")

# Fields that describe the job itself and therefore define "meaningful" change.
MEANINGFUL_FIELDS = (
    "company",
    "title",
    "url",
    "location",
    "job_description",
    "score",
    "date_posted",
    "salary_range",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# URL identity and canonicalization
# ---------------------------------------------------------------------------


def canonicalize_url(url: str) -> str:
    """Return a stable canonical form of a job URL.

    Lowercases scheme/host, drops the fragment and known tracking parameters,
    sorts the remaining query parameters, and removes a trailing path slash.
    Identity parameters such as ``ashby_jid`` are retained.
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.netloc:
        return ""
    netloc = parts.netloc.lower()
    path = parts.path or ""
    if path and path != "/":
        path = path.rstrip("/")
    else:
        path = ""
    pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in TRACKING_QUERY_PARAMS
    ]
    pairs.sort(key=lambda item: item[0].lower())
    query = urlencode(pairs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def ats_identity(url: str) -> tuple[str, str] | None:
    """Return ``(ats, external_job_id)`` when the URL carries a stable id.

    Returns ``None`` when no ATS id can be derived, in which case callers fall
    back to the canonical URL.
    """
    raw = str(url or "").strip()
    if not raw:
        return None
    if not validate_public_url(raw):
        return None
    parts = urlsplit(raw)
    host = parts.netloc.lower().split(":")[0]
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    path_parts = [segment for segment in parts.path.split("/") if segment]

    if is_trusted_subdomain(host, "ashbyhq.com"):
        if query.get("ashby_jid"):
            return ("ashby", query["ashby_jid"])
        if len(path_parts) >= 2:
            return ("ashby", path_parts[1])
    if query.get("ashby_jid"):
        return ("ashby", query["ashby_jid"])

    if is_trusted_subdomain(host, "greenhouse.io"):
        if query.get("gh_jid"):
            return ("greenhouse", query["gh_jid"])
        match = _first_match(r"/jobs/(\d+)", parts.path)
        if match:
            return ("greenhouse", match)

    if is_trusted_subdomain(host, "lever.co") and len(path_parts) >= 2:
        return ("lever", path_parts[1])

    if is_trusted_subdomain(host, "myworkdayjobs.com") and path_parts:
        return ("workday", path_parts[-1])

    return None


def _first_match(pattern: str, value: str) -> str | None:
    import re

    match = re.search(pattern, value)
    return match.group(1) if match else None


def job_identity(job: dict[str, Any]) -> str:
    """Return a stable identity string for a normalized job row."""
    from src.etl.opportunity_identity import url_requisition

    locator = _record_url(job)
    url = _text(job.get('original_url')) or locator
    proof = job.get('destination_resolution')
    if (job.get('source') == 'discovery' and isinstance(proof, dict)
            and canonicalize_url(proof.get('apply_url') or '') == canonicalize_url(locator)):
        # The service supplies this binding only after validating a persisted
        # discovery result. Raw redirects retain their source-record key.
        url = locator
    canonical = canonicalize_url(url)
    parts = urlsplit(url)
    if parts.hostname in {'manual.local', 'import.local'} or not canonical:
        destination = _text(job.get('destination_country_code') or job.get('country')).upper()
        destination = 'GB' if destination == 'UK' else destination
        if destination == 'EU' or not destination:
            destination = 'region:' + _text(job.get('target_country') or destination or 'unknown').upper()
        reference = _text(job.get('posting_reference'))
        source_key = [parts.hostname, _text(job.get('company')).casefold(), destination]
        if reference:
            source_key.extend(['reference', reference])
        else:
            # A title or generated placeholder is insufficient. Only exact
            # source content is idempotent when the author supplies no ID.
            source_key.extend(['content', _text(job.get('title')).casefold(),
                               _text(job.get('location')), _text(job.get('job_description')),
                               _text(job.get('posted_at') or job.get('date_posted'))])
        return 'manual:' + hashlib.sha256(json.dumps(source_key).encode()).hexdigest()
    identity = url_requisition(url)
    if identity:
        posting_query = [(key, value) for key, value in parse_qsl(urlsplit(canonical).query, keep_blank_values=True)
                         if key.lower() not in {'ashby_jid', 'gh_jid'}]
        suffix = '|query:' + urlencode(posting_query) if posting_query else ''
        return 'ats:' + json.dumps(identity, separators=(',', ':')) + suffix
    return f"url:{canonical}"


# ---------------------------------------------------------------------------
# Meaningful content fingerprint
# ---------------------------------------------------------------------------


def _record_url(job: dict[str, Any]) -> str:
    return _text(job.get("url") or job.get("apply_url"))


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _nonempty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) > 0
    return True


def _score_value(value: Any) -> float:
    try:
        text = _text(value).removesuffix("/5").strip()
        return float(text) if text else 0.0
    except (TypeError, ValueError):
        return 0.0


def _score_text(value: Any) -> str:
    number = _score_value(value)
    return "" if number == 0 else str(number)


def _asserted_text(value: Any, default: str) -> str:
    text = _text(value)
    if not text or text.lower() == default.lower():
        return ""
    return text


def _meaningful_view(job: dict[str, Any]) -> dict[str, str]:
    raw_url = _record_url(job)
    # When a stable ATS id exists, the same posting may legitimately appear as a
    # custom-domain or hosted URL. Identity already covers it, so URL
    # representation must not create revision churn.
    from src.etl.opportunity_identity import url_requisition
    url_key = "" if url_requisition(raw_url) else canonicalize_url(raw_url)
    return {
        "company": _text(job.get("company")),
        "title": _text(job.get("title")),
        "url": url_key,
        "location": _asserted_text(job.get("location"), DEFAULT_LOCATION),
        "job_description": _text(job.get("job_description")),
        "score": _score_text(job.get("score")),
        "date_posted": _text(job.get("date_posted")),
        "salary_range": _text(job.get("salary_range")),
    }


def content_fingerprint(job: dict[str, Any]) -> str:
    """SHA-256 of the meaningful job content.

    Operator fields (``review_status``, ...), import metadata, and timestamps
    are excluded, so re-importing identical content is a no-op even if it is
    re-batched. Two exports of the same byte size but different content produce
    different fingerprints.
    """
    blob = json.dumps(_meaningful_view(job), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def changed_fields(existing: dict[str, Any], incoming: dict[str, Any]) -> tuple[str, ...]:
    """Return meaningful fields the incoming row asserts differently.

    Fields the incoming row does not assert (empty, zero score, or the default
    location placeholder) are not treated as changes.
    """
    current = _meaningful_view(existing)
    proposed = _meaningful_view(incoming)
    changed = [
        name
        for name in MEANINGFUL_FIELDS
        if proposed.get(name) and proposed.get(name) != current.get(name)
    ]
    return tuple(sorted(changed))


# ---------------------------------------------------------------------------
# Repository and event seam
# ---------------------------------------------------------------------------


class IntakeRepository(Protocol):
    def load(self) -> list[dict[str, Any]]:
        ...

    def save(self, records: list[dict[str, Any]]) -> None:
        ...


class JsonlIntakeRepository:
    """Whole-file JSONL repository; compatibility path until Phase 6."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        records: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(_backfill_urls(record))
        return records

    def save(self, records: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
            encoding="utf-8",
        )


class InMemoryIntakeRepository:
    """In-memory repository for tests and dry runs."""

    def __init__(self, records: Iterable[dict[str, Any]] | None = None) -> None:
        self._records = [dict(record) for record in (records or [])]

    def load(self) -> list[dict[str, Any]]:
        return [dict(record) for record in self._records]

    def save(self, records: list[dict[str, Any]]) -> None:
        self._records = [dict(record) for record in records]


def _backfill_urls(record: dict[str, Any]) -> dict[str, Any]:
    updated = dict(record)
    if not updated.get("url") and updated.get("apply_url"):
        updated["url"] = updated["apply_url"]
    if not updated.get("apply_url") and updated.get("url"):
        updated["apply_url"] = updated["url"]
    return updated


@dataclass(frozen=True)
class IntakeEvent:
    event_type: str
    identity: str
    job_id: str
    company: str
    title: str
    url: str
    source: str
    revision: int
    previous_revision: int
    content_hash: str
    previous_content_hash: str
    changed_fields: tuple[str, ...]
    occurred_at: str = field(default_factory=utc_now)


class IntakeEventSink(Protocol):
    def emit(self, event: IntakeEvent) -> None:
        ...


class InMemoryEventSink:
    def __init__(self) -> None:
        self.events: list[IntakeEvent] = []

    def emit(self, event: IntakeEvent) -> None:
        self.events.append(event)


class JsonlEventSink:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def emit(self, event: IntakeEvent) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event_payload(event), ensure_ascii=False) + "\n")


def event_payload(event: IntakeEvent) -> dict[str, Any]:
    payload = asdict(event)
    payload["changed_fields"] = list(event.changed_fields)
    return payload


# ---------------------------------------------------------------------------
# Deterministic ingestion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IntakeResult:
    total_rows: int
    created: int
    updated: int
    unchanged: int
    duplicates: int
    invalid: int
    events: tuple[IntakeEvent, ...] = ()


def _valid_http_url(value: str) -> bool:
    parsed = urlsplit(str(value or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _asserted_value(key: str, value: Any) -> Any:
    if not _nonempty(value):
        return None
    if key == "location" and _text(value).lower() == DEFAULT_LOCATION.lower():
        return None
    if key == "score" and _score_value(value) == 0.0:
        return None
    return value


def _merge_records(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    for key, value in incoming.items():
        if key in {"content_hash", "revision"}:
            continue
        asserted = _asserted_value(key, value)
        if asserted is None:
            continue
        merged[key] = asserted
    for operator_field in OPERATOR_FIELDS:
        if _nonempty(existing.get(operator_field)):
            merged[operator_field] = existing[operator_field]
    return merged


def _revision(record: dict[str, Any]) -> int:
    try:
        value = int(record.get("revision") or 0)
    except (TypeError, ValueError):
        return 0
    return value


def _current_revision(record: dict[str, Any]) -> int:
    """A stored record is at least revision 1, even if it predates versioning."""
    return max(1, _revision(record))


def _next_revision(record: dict[str, Any]) -> int:
    return _current_revision(record) + 1


def _event(event_type: str, record: dict[str, Any], *, previous: dict[str, Any] | None, changed: tuple[str, ...]) -> IntakeEvent:
    return IntakeEvent(
        event_type=event_type,
        identity=job_identity(record),
        job_id=_text(record.get("id")),
        company=_text(record.get("company")),
        title=_text(record.get("title")),
        url=canonicalize_url(_record_url(record)),
        source=_text(record.get("source")),
        revision=_current_revision(record),
        previous_revision=_current_revision(previous) if previous else 0,
        content_hash=_text(record.get("content_hash")),
        previous_content_hash=_text(previous.get("content_hash")) if previous else "",
        changed_fields=changed,
    )


def _merge_jobs(
    records: list[dict[str, Any]],
    jobs: Iterable[dict[str, Any]],
    import_batch: str = "",
) -> tuple[list[dict[str, Any]], list[IntakeEvent], IntakeResult]:
    """Deterministic merge core shared by the file and durable store paths.

    Mutates ``records`` in place and returns the merged records, the events, and
    an :class:`IntakeResult`. It performs no persistence itself.
    """
    index_of: dict[str, int] = {}
    for position, record in enumerate(records):
        index_of.setdefault(job_identity(record), position)

    created = updated = unchanged = duplicates = invalid = 0
    events: list[IntakeEvent] = []
    seen_in_batch: set[str] = set()

    for raw in jobs:
        job = dict(raw)
        if import_batch:
            job["import_batch"] = import_batch
        canonical = canonicalize_url(_record_url(job))
        if canonical:
            job["url"] = canonical
            job["apply_url"] = canonical

        company = _text(job.get("company"))
        title = _text(job.get("title"))
        if not company or not title or not _valid_http_url(_record_url(job)):
            invalid += 1
            continue

        identity = job_identity(job)
        if identity in seen_in_batch:
            duplicates += 1
            continue
        seen_in_batch.add(identity)

        incoming_hash = content_fingerprint(job)
        job["content_hash"] = incoming_hash

        position = index_of.get(identity)
        if position is None:
            job["revision"] = 1
            records.append(job)
            index_of[identity] = len(records) - 1
            created += 1
            events.append(_event("job_created", job, previous=None, changed=()))
            continue

        current = records[position]
        changed = changed_fields(current, job)
        if not changed:
            existing_hash = _text(current.get("content_hash")) or content_fingerprint(current)
            current["content_hash"] = existing_hash
            current["revision"] = _current_revision(current)
            unchanged += 1
            continue

        merged = _merge_records(current, job)
        merged["revision"] = _next_revision(current)
        merged["content_hash"] = incoming_hash
        records[position] = merged
        updated += 1
        events.append(_event("job_updated", merged, previous=current, changed=changed))

    result = IntakeResult(
        total_rows=created + updated + unchanged + duplicates + invalid,
        created=created,
        updated=updated,
        unchanged=unchanged,
        duplicates=duplicates,
        invalid=invalid,
        events=tuple(events),
    )
    return records, events, result


def ingest_jobs(
    jobs: Iterable[dict[str, Any]],
    *,
    repository: IntakeRepository,
    event_sink: IntakeEventSink | None = None,
    import_batch: str = "",
) -> IntakeResult:
    """Merge normalized job rows into a repository deterministically.

    Unchanged rows are a no-op (no event, revision preserved/backfilled).
    Substantive changes produce exactly one new revision and one event. Rows
    with duplicate identities *within the same batch* are counted once.
    """
    records = [_backfill_urls(record) for record in repository.load()]
    records, events, result = _merge_jobs(records, jobs, import_batch)
    repository.save(records)
    if event_sink is not None:
        for event in events:
            event_sink.emit(event)
    return result


def ingest_jobs_durable(
    jobs: Iterable[dict[str, Any]],
    *,
    store: Any,
    source: str,
    cursor: str = "",
    import_batch: str = "",
    event_sink: IntakeEventSink | None = None,
    metadata: dict[str, Any] | None = None,
    success_at: str | None = None,
) -> IntakeResult:
    """Persist a batch transactionally through a durable workflow store.

    Job rows, revision rows, events, the source cursor, and the batch record are
    written in a single transaction by ``store.persist_intake``; if any write
    fails the cursor does not advance and no job/event is partially persisted
    (``target.md`` section 8). ``metadata`` (e.g. last-seen file metadata) is
    merged into the same transaction, so it cannot drift from the cursor.

    Any error propagates to the caller.
    """
    native = getattr(store, 'ingest_jobs_atomic', None)
    if callable(native):
        result = native(list(jobs), source=source, cursor=cursor, import_batch=import_batch, metadata=metadata, success_at=success_at)
        if event_sink is not None:
            for event in result.events:
                event_sink.emit(event)
        return result
    records = [_backfill_urls(record) for record in store.load_job_records()]
    records, events, result = _merge_jobs(records, jobs, import_batch)
    store.persist_intake(
        source=source,
        cursor=cursor,
        records=records,
        events=events,
        result=result,
        import_batch=import_batch,
        metadata=metadata,
        success_at=success_at,
    )
    if event_sink is not None:
        for event in events:
            event_sink.emit(event)
    return result


# ---------------------------------------------------------------------------
# Deterministic source snapshots (Phase 14)
# ---------------------------------------------------------------------------
#
# The cron watcher must be able to decide "nothing changed" without parsing the
# file, and must never advance its cursor for a partial/failed read. These
# helpers are pure/deterministic and call no LLM.


@dataclass(frozen=True)
class FileMetadata:
    path: str
    size: int
    mtime_ns: int
    sha256: str = ""
    exists: bool = True

    @property
    def fingerprint(self) -> tuple[int, int]:
        return (int(self.size), int(self.mtime_ns))


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_file(path: str | Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_metadata(path: str | Path, *, data: bytes | None = None) -> FileMetadata:
    """Return size/mtime/sha256 for a file, optionally hashing supplied bytes."""
    target = Path(path)
    stat = target.stat()
    digest = hash_bytes(data) if data is not None else hash_file(target)
    return FileMetadata(path=str(target), size=int(stat.st_size), mtime_ns=int(stat.st_mtime_ns), sha256=digest)


def metadata_unchanged(previous: dict[str, Any] | None, current: FileMetadata) -> bool:
    """True when the cheap size+mtime fingerprint matches the last snapshot."""
    if not previous:
        return False
    try:
        return (
            int(previous.get("size", -1)) == current.size
            and int(previous.get("mtime_ns", -1)) == current.mtime_ns
        )
    except (TypeError, ValueError):
        return False


def prepare_export_rows(
    rows: Iterable[dict[str, Any]],
    *,
    input_path: str | Path,
    import_batch: str = "",
    min_score: float = 0.1,
) -> tuple[list[dict[str, Any]], int]:
    """Deterministically normalize a sourced export into intake rows.

    Applies a minimum score filter and a valid public-http(s) URL/title check,
    then maps rows through :func:`etl.importer.normalize_job`. Returns
    ``(prepared_rows, filtered_count)``. No LLM is involved.
    """
    from src.etl.importer import normalize_job

    prepared: list[dict[str, Any]] = []
    filtered = 0
    for raw in rows:
        if not isinstance(raw, dict):
            filtered += 1
            continue
        try:
            score = float(raw.get("relevance_score") or raw.get("match_score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if score < min_score:
            filtered += 1
            continue
        title = _text(raw.get("job_title") or raw.get("title"))
        url = _text(raw.get("apply_url") or raw.get("job_url") or raw.get("url"))
        if not title or not _valid_http_url(url):
            filtered += 1
            continue
        prepared.append(normalize_job(raw, input_path=Path(input_path), import_batch=import_batch))
    return prepared, filtered


__all__ = [
    "DEFAULT_LOCATION",
    "TRACKING_QUERY_PARAMS",
    "OPERATOR_FIELDS",
    "MEANINGFUL_FIELDS",
    "utc_now",
    "canonicalize_url",
    "ats_identity",
    "job_identity",
    "content_fingerprint",
    "changed_fields",
    "IntakeRepository",
    "JsonlIntakeRepository",
    "InMemoryIntakeRepository",
    "IntakeEvent",
    "IntakeEventSink",
    "InMemoryEventSink",
    "JsonlEventSink",
    "event_payload",
    "IntakeResult",
    "ingest_jobs",
    "ingest_jobs_durable",
    "FileMetadata",
    "hash_bytes",
    "hash_file",
    "file_metadata",
    "metadata_unchanged",
    "prepare_export_rows",
]
