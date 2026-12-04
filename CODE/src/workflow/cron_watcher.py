"""Deterministic 08:00 Mini-Google watcher (Phase 14).

This module implements the scheduled autonomous intake described in
``target.md`` section 8. It is intentionally small, deterministic and free of
LLMs and Telegram:

- the schedule is **08:00 in an explicitly configured IANA timezone** (never the
  machine locale);
- a single-tick source lease prevents concurrent ticks from importing twice;
- an unchanged size+mtime fingerprint stops immediately (no parse, no writes);
- the file is read into a stable snapshot and hashed; a mid-read change is
  treated as incomplete and does not advance the cursor;
- new/changed rows are merged through :mod:`layoff_pilot.intake` and events,
  jobs, revisions, the cursor and the last-seen snapshot are committed in one
  transaction (a failure rolls everything back);
- each new/changed revision enqueues exactly one AUTONOMOUS workflow start
  (the same shared graph used by ``/url``), while already submitted cases are
  never re-applied.

The watcher only *enqueues* work; a separate worker executes the graph. It never
registers an OS scheduled task and never enables live external execution.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field

from src.etl import intake
from src.workflow.domain import (
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)
from src.paths import PROJECT_ROOT
from src.db.workflow_store import SourceState, WorkflowStore, stable_job_id, utc_now

logger = logging.getLogger("workflow.cron_watcher")

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "autonomous.yaml"
WATCHER_VERSION = "cron-watcher/v1"

# Case statuses that mean "do not auto-reapply a changed JD".
SUBMITTED_CASE_STATUSES = frozenset({"COMPLETED", "APPLIED", "SUBMITTED", "SENT", "OFFER", "ACCEPTED"})


class WatcherConfigError(RuntimeError):
    """Raised when the watcher configuration is missing or invalid."""


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class WatcherSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    schedule: str = "08:00"
    timezone: str = ""
    source: str = "mini_google"
    source_path: str = ""
    min_score: float = 0.1
    lease_seconds: int = 900
    catch_up: bool = True
    grace_minutes: int = 60
    target_country: str = "US"
    max_rows: int = 0

    def schedule_parts(self) -> tuple[int, int]:
        text = str(self.schedule or "").strip()
        head, _, tail = text.partition(":")
        hour, minute = int(head), int(tail or "0")
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise WatcherConfigError(f"invalid schedule: {self.schedule!r} (expected HH:MM)")
        return hour, minute

    def validate_explicit(self) -> None:
        """Enforce the explicit-configuration rules when the watcher is enabled."""
        if not self.enabled:
            return
        if not str(self.timezone or "").strip():
            raise WatcherConfigError("watcher.timezone (IANA) is required when the watcher is enabled")
        try:
            ZoneInfo(self.timezone)
        except Exception as exc:  # noqa: BLE001
            raise WatcherConfigError(f"unknown IANA timezone: {self.timezone!r}") from exc
        if not str(self.source_path or "").strip():
            raise WatcherConfigError("watcher.source_path is required when the watcher is enabled")
        if not str(self.target_country or "").strip():
            raise WatcherConfigError("watcher.target_country is required when the watcher is enabled")
        self.schedule_parts()


class WorkerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_limit: int = 50
    live_application_submit: bool = False


class AutonomousConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    watcher: WatcherSettings = Field(default_factory=WatcherSettings)
    worker: WorkerSettings = Field(default_factory=WorkerSettings)

    def validate_for_run(self) -> None:
        self.watcher.validate_explicit()


def load_autonomous_config(path: str | Path | None = None) -> AutonomousConfig:
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not config_path.exists():
        raise WatcherConfigError(f"autonomous config not found: {config_path}")
    payload = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        raise WatcherConfigError(f"{config_path} must contain a YAML mapping")
    return AutonomousConfig.model_validate(payload)


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WatchResult:
    status: str
    source: str = ""
    reason: str = ""
    rows: int = 0
    filtered: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    duplicates: int = 0
    invalid: int = 0
    events: int = 0
    command_ids: tuple[str, ...] = ()
    cursor: str = ""
    file_sha256: str = ""
    next_run_at: str = ""
    dry_run: bool = False
    began_at: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": self.status not in {"failed"},
            "status": self.status,
            "source": self.source,
            "reason": self.reason,
            "rows": self.rows,
            "filtered": self.filtered,
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "duplicates": self.duplicates,
            "invalid": self.invalid,
            "events": self.events,
            "started_commands": list(self.command_ids),
            "cursor": self.cursor,
            "file_sha256": self.file_sha256,
            "next_run_at": self.next_run_at,
            "dry_run": self.dry_run,
            "began_at": self.began_at,
        }

    def summary_line(self) -> str:
        return (
            f"watcher: {self.status} source={self.source or '-'} "
            f"created={self.created} updated={self.updated} events={self.events} "
            f"started={len(self.command_ids)} next={self.next_run_at or '-'}"
        )


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------


class CronWatcher:
    """Run one deterministic scheduled-intake tick."""

    def __init__(
        self,
        store: WorkflowStore,
        *,
        config: AutonomousConfig,
        worker: Any = None,
        clock: Callable[[], str] | None = None,
        stat: Callable[[str | Path], Any] | None = None,
        reader: Callable[[str | Path], bytes] | None = None,
        loader: Callable[[str | Path], list[dict[str, Any]]] | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.worker = worker
        self.clock = clock or utc_now
        self._stat = stat or (lambda path: Path(path).stat())
        self._read = reader or (lambda path: Path(path).read_bytes())
        self._loader = loader or _default_loader

    # --- schedule -----------------------------------------------------------

    def _now(self, now: datetime | str | None = None) -> datetime:
        if now is None:
            parsed = _parse_iso(self.clock())
            return parsed or datetime.now(timezone.utc)
        if isinstance(now, str):
            parsed = _parse_iso(now)
            if parsed is None:
                raise WatcherConfigError(f"invalid 'now' value: {now!r}")
            return parsed
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)

    def _timezone(self) -> ZoneInfo:
        name = str(self.config.watcher.timezone or "").strip()
        if not name:
            return ZoneInfo("UTC")
        try:
            return ZoneInfo(name)
        except Exception as exc:  # noqa: BLE001
            raise WatcherConfigError(f"unknown IANA timezone: {name!r}") from exc

    def scheduled_occurrence(self, now: datetime | str | None = None, *, next_: bool = False) -> datetime:
        """Return the most recent (or next) scheduled instant in UTC.

        DST is handled by ``zoneinfo`` using the standard ``fold=0`` resolution;
        08:00 is unambiguous in practice, so the same local wall-clock time maps
        deterministically to a UTC instant on every day.
        """
        tz = self._timezone()
        local = self._now(now).astimezone(tz)
        hour, minute = self.config.watcher.schedule_parts()
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_:
            if candidate <= local:
                candidate += timedelta(days=1)
        elif candidate > local:
            candidate -= timedelta(days=1)
        return candidate.astimezone(timezone.utc).replace(microsecond=0)

    def is_due(self, now: datetime | str | None = None) -> bool:
        watcher = self.config.watcher
        if not watcher.enabled:
            return False
        occurrence = self.scheduled_occurrence(now)
        state = self.store.source_state(watcher.source)
        last = _parse_iso(state.last_success_at) if state else None
        if last is None:
            return True
        if last >= occurrence:
            return False
        if watcher.catch_up:
            return True
        return self._now(now) <= occurrence + timedelta(minutes=watcher.grace_minutes)

    # --- tick ---------------------------------------------------------------

    def run_once(
        self,
        now: datetime | str | None = None,
        *,
        dry_run: bool = False,
        force: bool = False,
    ) -> WatchResult:
        watcher = self.config.watcher
        now_dt = self._now(now)
        next_run = self.scheduled_occurrence(now_dt, next_=True).isoformat()

        if not watcher.enabled and not (dry_run or force):
            return WatchResult(
                status="disabled",
                source=watcher.source,
                reason="watcher disabled in config/autonomous.yaml",
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )
        if not str(watcher.timezone or "").strip() and not (dry_run or force):
            return WatchResult(
                status="not_configured",
                source=watcher.source,
                reason="watcher.timezone (IANA) is not configured",
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )
        if not force and not dry_run and not self.is_due(now_dt):
            return WatchResult(
                status="not_due",
                source=watcher.source,
                reason="the scheduled run for today already completed",
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )

        owner = f"watcher-{uuid.uuid4().hex[:8]}"
        if not self.store.acquire_source_lease(watcher.source, owner, watcher.lease_seconds, now=now_dt.isoformat()):
            return WatchResult(
                status="skipped_lease",
                source=watcher.source,
                reason="another tick holds the source lease",
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )
        try:
            return self._tick(now_dt, dry_run=dry_run, next_run=next_run)
        except Exception as exc:  # noqa: BLE001 - report, never advance the cursor
            logger.exception("cron watcher tick failed")
            return WatchResult(
                status="failed",
                source=watcher.source,
                reason=str(exc),
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )
        finally:
            self.store.release_source_lease(watcher.source, owner)

    def _tick(self, now_dt: datetime, *, dry_run: bool, next_run: str) -> WatchResult:
        watcher = self.config.watcher
        source = watcher.source
        path = Path(watcher.source_path)

        if not path.exists():
            return WatchResult(
                status="no_source",
                source=source,
                reason=f"source file not found: {path}",
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )

        state = self.store.source_state(source)
        previous_watch = state.watch if state else {}

        stat1 = self._stat(path)
        current = intake.FileMetadata(
            path=str(path), size=int(stat1.st_size), mtime_ns=int(stat1.st_mtime_ns)
        )
        if intake.metadata_unchanged(previous_watch, current):
            return WatchResult(
                status="unchanged",
                source=source,
                reason="source metadata unchanged; nothing to do",
                file_sha256=str(previous_watch.get("sha256") or ""),
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )

        # Stable snapshot: read once and confirm the file did not change mid-read.
        data = self._read(path)
        stat2 = self._stat(path)
        if (int(stat2.st_size), int(stat2.st_mtime_ns)) != (current.size, current.mtime_ns):
            return WatchResult(
                status="incomplete",
                source=source,
                reason="source changed while reading; cursor not advanced",
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )
        digest = intake.hash_bytes(data)

        if digest and digest == str(previous_watch.get("sha256") or ""):
            metadata = {
                **previous_watch,
                "size": current.size,
                "mtime_ns": current.mtime_ns,
                "sha256": digest,
                "last_run_at": now_dt.isoformat(),
                "last_status": "unchanged_content",
            }
            if not dry_run:
                self.store.set_source_watch_metadata(source, metadata)
            return WatchResult(
                status="unchanged_content",
                source=source,
                reason="metadata changed but content hash is identical; no jobs created",
                file_sha256=digest,
                next_run_at=next_run,
                began_at=now_dt.isoformat(),
            )

        batch = f"{source}-{now_dt.strftime('%Y%m%dT%H%M%SZ')}"
        raw_rows = self._loader(path)
        prepared, filtered = intake.prepare_export_rows(
            raw_rows,
            input_path=path,
            import_batch=batch,
            min_score=watcher.min_score,
        )
        if watcher.max_rows and watcher.max_rows > 0:
            prepared = prepared[: watcher.max_rows]

        if dry_run:
            return WatchResult(
                status="dry_run",
                source=source,
                reason="dry-run; nothing persisted",
                rows=len(prepared),
                filtered=filtered,
                file_sha256=digest,
                next_run_at=next_run,
                dry_run=True,
                began_at=now_dt.isoformat(),
            )

        metadata = {
            "size": current.size,
            "mtime_ns": current.mtime_ns,
            "sha256": digest,
            "last_run_at": now_dt.isoformat(),
            "last_status": "imported",
            "batch": batch,
            "rows": len(prepared),
            "filtered": filtered,
            "watcher_version": WATCHER_VERSION,
        }
        result = intake.ingest_jobs_durable(
            prepared,
            store=self.store,
            source=source,
            cursor=digest,
            import_batch=batch,
            metadata=metadata,
            success_at=now_dt.isoformat(),
        )
        started = self._start_from_events(result.events, batch)
        return WatchResult(
            status="imported",
            source=source,
            reason="changed content imported",
            rows=len(prepared),
            filtered=filtered,
            created=result.created,
            updated=result.updated,
            unchanged=result.unchanged,
            duplicates=result.duplicates,
            invalid=result.invalid,
            events=len(result.events),
            command_ids=tuple(started),
            cursor=digest,
            file_sha256=digest,
            next_run_at=next_run,
            began_at=now_dt.isoformat(),
        )

    # --- autonomous starts --------------------------------------------------

    def _start_from_events(self, events: Any, batch: str) -> list[str]:
        if self.worker is None:
            return []
        watcher = self.config.watcher
        started: list[str] = []
        for event in events:
            if event.event_type not in {"job_created", "job_updated"}:
                continue
            job_id = stable_job_id(event.identity)
            if self._has_submitted_case(job_id):
                logger.info("skipping auto-start for submitted case job=%s", job_id)
                continue
            workflow = WorkflowState(
                workflow_id=_det_id("wf", "cron", event.identity, str(event.revision)),
                execution_mode=ExecutionMode.AUTONOMOUS,
                target_country=TargetCountry(str(watcher.target_country)),
                initiator=WorkflowInitiator(source=InitiatorSource.CRON, correlation_id=batch),
                job_id=job_id,
                job_revision_id=f"{job_id}:{event.revision}",
            )
            self.store.ensure_case(workflow)
            command = self.worker.enqueue_watched_start(workflow, job_revision_id=workflow.job_revision_id)
            started.append(command.command_id)
        return started

    def _has_submitted_case(self, job_id: str) -> bool:
        case = self.store.get_case_for_job(job_id)
        if not case:
            return False
        if str(case.get("status") or "").upper() in SUBMITTED_CASE_STATUSES:
            return True
        workflow_id = str(case.get("workflow_id") or "")
        return bool(workflow_id) and self.store.has_application_submission(workflow_id)


def _default_loader(path: str | Path) -> list[dict[str, Any]]:
    from src.etl.importer import load_rows

    return load_rows(Path(path))


__all__ = [
    "DEFAULT_CONFIG_PATH",
    "WATCHER_VERSION",
    "SUBMITTED_CASE_STATUSES",
    "WatcherConfigError",
    "WatcherSettings",
    "WorkerSettings",
    "AutonomousConfig",
    "load_autonomous_config",
    "WatchResult",
    "CronWatcher",
]
