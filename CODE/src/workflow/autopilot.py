"""Pipeline Autopilot (v0.6): selection engine, settings, preview — plan doc 12.

W20 (rung 1) ships the engine W21's nightly scheduler will call:

- **settings** — the ``data/settings.json`` ``autopilot`` block
  (defaults < file < env), strict validation on save; the run gate is the
  two-key pattern: env master switch ``GCE_AUTOPILOT_ENABLED`` AND
  ``enabled`` must **both** be on (same shape as discovery's
  ``GCE_ENABLE_DISCOVERY``). Default deployment: nothing runs.
- **selection** — a pure function over the discovery rows the manual feed
  already shows (verdict ``new``, un-imported): score floor (default: inherit
  ``discovery.score_threshold``), ``None``-score rows dropped, deterministic
  order (score desc → ``last_seen_at`` desc → URL), capped at
  ``max_nightly`` (default 5, hard cap 25), minus URLs a recent autopilot
  run already picked.
- **preview** — a read-only report of what a run would do. It never imports;
  it works whether or not the gates are open, so the operator can see the
  would-run batch *before* opting in.
- **history** — machine-written bounded block (``autopilot.history``, newest
  first): the exclude memory across runs and the audit trail. Mirrors
  ``discovery.usage``: never part of the validated operator update surface.

The autopilot automates only import + prepare. Every prepared application
ends at ``READY_FOR_FINAL_REVIEW`` behind the existing approval gate — the
submit path is untouched (plan 12 §1).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from src.workflow import ui_data
from src.workflow.discovery_scheduler import BACKFILL_GAP, parse_schedule

logger = logging.getLogger("workflow.autopilot")

ENV_FLAG = "GCE_AUTOPILOT_ENABLED"
ENV_MAX_NIGHTLY = "GCE_AUTOPILOT_MAX_NIGHTLY"
ENV_TRUE = {"1", "true", "yes", "on"}
HISTORY_MAX = 30
PICK_LIMIT_MAX = 25
DEFAULT_TICK_SECONDS = 60.0
_SCAN_LIMIT = 200  # rows considered per run (matches the feed's sane ceiling)

DEFAULTS: dict[str, Any] = {
    "enabled": False,   # opt-in; ANDed with the env master switch
    "dry_run": True,    # report-only until the operator explicitly flips
    "max_nightly": 5,   # bounded blast radius (hard cap PICK_LIMIT_MAX)
    "min_score": None,  # None = inherit discovery.score_threshold
    "schedule": "02:00 America/New_York",  # W21: when the nightly run fires
    "digest": True,     # W22: Telegram morning digest (silences, not disables)
}

# W22 pause-on-failures guard: a LIVE night trips when at least this many
# picks failed AND at least half the batch did — one flaky URL must not
# disable the autopilot; a systematically failing night must.
PAUSE_MIN_FAILED = 2

__all__ = [
    "ENV_FLAG",
    "ENV_MAX_NIGHTLY",
    "DEFAULTS",
    "HISTORY_MAX",
    "PICK_LIMIT_MAX",
    "env_enabled",
    "autopilot_enabled",
    "load_autopilot_settings",
    "save_autopilot_settings",
    "select_autopilot_jobs",
    "preview_run",
    "record_autopilot_run",
    "autopilot_settings_payload",
    "AutopilotScheduler",
    "run_nightly_batch",
    "main",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def env_enabled() -> bool:
    """The owner's master switch: ``GCE_AUTOPILOT_ENABLED`` in ``.env``."""
    return str(os.environ.get(ENV_FLAG, "")).strip().lower() in ENV_TRUE


def _env_overrides() -> tuple[dict[str, Any], list[str]]:
    """Effective env overrides + the names that actually applied."""
    overrides: dict[str, Any] = {}
    applied: list[str] = []
    raw_limit = os.environ.get(ENV_MAX_NIGHTLY, "").strip()
    if raw_limit:
        try:
            value = int(raw_limit)
        except ValueError:
            value = -1
        if 1 <= value <= PICK_LIMIT_MAX:
            overrides["max_nightly"] = value
            applied.append("max_nightly")
    return overrides, applied


def _read_file_block() -> dict[str, Any]:
    data = ui_data.load_ui_settings()
    block = data.get("autopilot")
    return dict(block) if isinstance(block, dict) else {}


def _history_entries() -> list[dict[str, Any]]:
    entries = _read_file_block().get("history")
    return [dict(e) for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def load_autopilot_settings() -> dict[str, Any]:
    """Effective settings: defaults < file block < env overrides."""
    merged = copy.deepcopy(DEFAULTS)
    merged.update({k: v for k, v in _read_file_block().items() if k != "history"})
    env, _ = _env_overrides()
    merged.update(env)
    return merged


def autopilot_enabled(
    settings: dict[str, Any] | None = None,
    *,
    settings_loader: Callable[[], dict[str, Any]] | None = None,
) -> bool:
    """Env master switch AND ``enabled`` must both be on (plan 12 §1)."""
    if not env_enabled():
        return False
    if settings is None:
        settings = settings_loader() if settings_loader is not None else load_autopilot_settings()
    return bool((settings or {}).get("enabled", False))


def _validate(updates: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    if "schedule" in updates:
        # W21: same shape as the discovery schedule ("HH:MM Area/City"); the
        # actual tz check mirrors discovery_settings._validate.
        schedule = str(updates["schedule"] or "").strip()
        from src.workflow.discovery_settings import _SCHEDULE_RE

        if not _SCHEDULE_RE.match(schedule):
            raise ValueError("schedule must look like '02:00 America/New_York'")
        from src.workflow.discovery_scheduler import parse_schedule

        if parse_schedule(schedule) is None:
            raise ValueError("schedule must look like '02:00 America/New_York'")
        clean["schedule"] = schedule
    if "enabled" in updates:
        if not isinstance(updates["enabled"], bool):
            raise ValueError("enabled must be a boolean")
        clean["enabled"] = updates["enabled"]
    if "digest" in updates:
        if not isinstance(updates["digest"], bool):
            raise ValueError("digest must be a boolean")
        clean["digest"] = updates["digest"]
    if "dry_run" in updates:
        if not isinstance(updates["dry_run"], bool):
            raise ValueError("dry_run must be a boolean")
        clean["dry_run"] = updates["dry_run"]
    if "max_nightly" in updates:
        try:
            value = int(updates["max_nightly"])
        except (TypeError, ValueError) as exc:
            raise ValueError("max_nightly must be an integer") from exc
        if not 1 <= value <= PICK_LIMIT_MAX:
            raise ValueError(f"max_nightly must be between 1 and {PICK_LIMIT_MAX}")
        clean["max_nightly"] = value
    if "min_score" in updates:
        raw = updates["min_score"]
        if raw is None or raw == "":
            clean["min_score"] = None  # inherit discovery.score_threshold
        else:
            try:
                value = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("min_score must be null or an integer") from exc
            if not 0 <= value <= 100:
                raise ValueError("min_score must be between 0 and 100")
            clean["min_score"] = value
    return clean


def _mutate_autopilot(mutate, *, revision=None, changes_config=False):
    """Mutate the current block under the shared cross-process settings lock."""
    from src.workflow.settings_store import update
    def apply(settings):
        block = settings.setdefault("autopilot", {})
        if not isinstance(block, dict):
            raise ValueError("Autopilot settings must be an object")
        current = settings.get("autopilot_revision", 0)
        if not isinstance(current, int) or isinstance(current, bool) or current < 0:
            raise ValueError("Autopilot revision is invalid")
        if revision is not None and (not isinstance(revision, int) or isinstance(revision, bool) or revision != current):
            from src.workflow.settings_store import SettingsConflict
            raise SettingsConflict("Autopilot settings changed; review your edits and refresh before retrying")
        result = mutate(block)
        if changes_config:
            settings["autopilot_revision"] = current + 1
        return result
    return update(ui_data._settings_path(), apply)


def save_autopilot_settings(updates: dict[str, Any]) -> dict[str, Any]:
    """Validate + merge into the settings.json ``autopilot`` block."""
    clean = _validate(dict(updates or {}))
    def apply(block):
        block.update(clean)
        return dict(block)
    return _mutate_autopilot(apply, revision=updates.get("revision"), changes_config=True)


def _effective_min_score(settings: dict[str, Any]) -> tuple[int, str]:
    """``(score, source)`` — the autopilot floor or the inherited discovery one."""
    raw = settings.get("min_score")
    if raw is not None:
        try:
            return int(raw), "autopilot"
        except (TypeError, ValueError):
            pass
    from src.workflow import discovery_settings

    try:
        return int(discovery_settings.load_discovery_settings().get("score_threshold", 0)), "discovery"
    except Exception:  # noqa: BLE001 - a broken settings file must not break selection
        return 0, "discovery"


def select_autopilot_jobs(
    rows: list[dict[str, Any]],
    *,
    max_nightly: int,
    min_score: int,
    exclude_urls: tuple[str, ...] | list[str] | set[str] = (),
) -> dict[str, Any]:
    """Pure selection over discovery rows (plan 12 §2).

    Order: score desc → ``last_seen_at`` desc → canonical URL (deterministic
    tie-break). Rows already picked by a recent autopilot run (``exclude_urls``)
    and rows without a score are counted, not picked.
    """
    try:
        cap = max(0, min(int(max_nightly), PICK_LIMIT_MAX))
    except (TypeError, ValueError):
        cap = 0
    excluded = {str(url) for url in (exclude_urls or ())}
    counts = {"considered": 0, "below_threshold": 0, "missing_score": 0, "excluded_recent": 0}
    candidates: list[tuple[float, str, str, dict[str, Any]]] = []
    for row in rows or []:
        url = str(row.get("canonical_apply_url") or "")
        if url in excluded:
            counts["excluded_recent"] += 1
            continue
        raw_score = row.get("score")
        if raw_score is None or str(raw_score).strip() == "":
            counts["missing_score"] += 1
            continue
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            counts["missing_score"] += 1
            continue
        if score < min_score:
            counts["below_threshold"] += 1
            continue
        counts["considered"] += 1
        candidates.append((-score, str(row.get("last_seen_at") or ""), url, row))
    # score desc → last_seen_at desc (fresher first) → URL asc; three stable
    # passes keep the composite order without a negatable key.
    candidates.sort(key=lambda item: item[2])
    candidates.sort(key=lambda item: item[1], reverse=True)
    candidates.sort(key=lambda item: item[0])
    picked = [item[3] for item in candidates[:cap]]
    return {"picked": picked, **counts}


def preview_run(
    store: Any,
    *,
    settings: dict[str, Any] | None = None,
    settings_loader: Callable[[], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read-only report of what a nightly run would pick. Never imports."""
    if settings is None:
        settings = settings_loader() if settings_loader is not None else load_autopilot_settings()
    settings = settings or {}
    floor, floor_source = _effective_min_score(settings)
    rows: list[dict[str, Any]] = []
    try:
        rows = store.list_discovery_jobs(tab="new", imported=False, limit=_SCAN_LIMIT) or []
    except Exception:  # noqa: BLE001 - an unreadable store yields an empty preview
        rows = []
    exclude = {url for entry in _history_entries() for url in entry.get("picked", []) if isinstance(entry.get("picked"), list)}
    selection = select_autopilot_jobs(
        rows,
        max_nightly=settings.get("max_nightly", DEFAULTS["max_nightly"]),
        min_score=floor,
        exclude_urls=exclude,
    )
    return {
        "ok": True,
        "mode": "preview",
        "dry_run": bool(settings.get("dry_run", True)),
        "enabled": autopilot_enabled(settings),
        "master_switch": env_enabled(),
        "max_nightly": settings.get("max_nightly", DEFAULTS["max_nightly"]),
        "min_score": floor,
        "min_score_source": floor_source,
        "picked": [
            {
                "canonical_apply_url": str(row.get("canonical_apply_url") or ""),
                "profile_id": str(row.get("profile_id") or ""),
                "run_id": str(row.get("run_id") or ""),
                "title": str(row.get("title") or ""),
                "company": str(row.get("company") or ""),
                "location": str(row.get("location") or ""),
                "score": row.get("score"),
            }
            for row in selection["picked"]
        ],
        "considered": selection["considered"],
        "below_threshold": selection["below_threshold"],
        "missing_score": selection["missing_score"],
        "excluded_recent": selection["excluded_recent"],
        "generated_at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "settings_file": "data/settings.json",
    }


def record_autopilot_run(report: dict[str, Any], *, mode: str = "record") -> dict[str, Any]:
    """Append a bounded history entry (machine-written, like ``discovery.usage``).

    Deliberately outside ``_validate``: history is run state, never part of
    the operator-facing update surface. Newest first, pruned to
    ``HISTORY_MAX``; also stamps ``autopilot.last_run``.
    """
    raw_picked = (report or {}).get("picked")
    raw_picked = raw_picked if isinstance(raw_picked, list) else []
    picked: list[str] = []
    for item in raw_picked:
        if isinstance(item, dict):  # preview rows carry the full projection
            item = item.get("canonical_apply_url")
        if item:
            picked.append(str(item))
    entry = {
        "ts": str((report or {}).get("generated_at") or _utc_now_iso()),
        "mode": str(mode),
        "count": len(picked),
        "picked": picked,
    }
    def apply(block):
        history = [e for e in block.get("history", []) if isinstance(e, dict)]
        block["history"] = [entry] + history[: HISTORY_MAX - 1]
        block["last_run"] = {"ts": entry["ts"], "mode": entry["mode"], "count": entry["count"]}
    _mutate_autopilot(apply)
    return entry


def autopilot_settings_payload() -> dict[str, Any]:
    """API payload: effective settings + gates + history + effective floor."""
    _, applied = _env_overrides()
    snapshot = ui_data.load_ui_settings()
    block = snapshot.get("autopilot") if isinstance(snapshot.get("autopilot"), dict) else {}
    settings = copy.deepcopy(DEFAULTS)
    settings.update({k: v for k, v in block.items() if k != "history"})
    overrides, _ = _env_overrides()
    settings.update(overrides)
    floor, floor_source = _effective_min_score(settings)
    next_run: dict[str, Any] = {}
    try:
        scheduler = AutopilotScheduler.__new__(AutopilotScheduler)  # no thread, no store
        scheduler.__init__(None, settings_loader=lambda: settings)
        next_run = {
            "schedule_label": scheduler.schedule_label,
            "is_due": scheduler.is_due(),
            "backfill_due": scheduler.backfill_due(),
        }
    except Exception:  # noqa: BLE001 - projection must never 500 the card
        next_run = {}
    return {
        "ok": True,
        "autopilot": settings,
        "revision": snapshot.get("autopilot_revision", 0),
        "env_overrides": applied,
        "master_switch": env_enabled(),
        "effective_min_score": floor,
        "min_score_source": floor_source,
        "last_run": block.get("last_run") or {},
        "history": [dict(e) for e in block.get("history", []) if isinstance(e, dict)][:5],
        "pause": block.get("pause") or {},
        "next_run": next_run,
        "settings_file": "data/settings.json",
    }


# --- W21: the nightly scheduler ----------------------------------------------


def run_nightly_batch(
    store: Any,
    *,
    settings: dict[str, Any] | None = None,
    worker: Any = None,
    preview: dict[str, Any] | None = None,
    importer: Callable[..., Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One nightly batch: select (preview) → import-or-reuse → prepare.

    Dry-run settings record the would-run batch and touch nothing. Live mode
    runs the exact manual import path per pick (durable intake + workflow
    start, source ``discovery``) and enqueues the durable go-apply prepare
    when the workflow has none pending. Every per-row failure is isolated
    into ``results.errors``; the batch always records its entry (plan 12 §2).
    """
    if settings is None:
        settings = load_autopilot_settings()
    settings = settings or {}
    dry_run = bool(settings.get("dry_run", True))
    report = preview or preview_run(store, settings=settings)
    results: dict[str, Any] = {
        "imported": 0,
        "reused": 0,
        "prepared": 0,
        "already_prepared": 0,
        "failed": 0,
        "errors": [],
    }
    mode = "dry-run" if dry_run else "live"
    if not dry_run:
        if importer is None:
            from src.workflow.ui_server import _discovery_import_one_for

            def importer(run_store: Any, run_job: dict[str, Any], run_body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                from src.workflow.ui_server import build_ui_workflow_context

                context = build_ui_workflow_context(store=run_store)
                return _discovery_import_one_for(context, run_job, run_body)
        if worker is None:
            from src.workflow.worker import WorkflowWorker, _service_for_store

            worker = WorkflowWorker(store, _service_for_store(store))
    for pick in report.get("picked", []):
        url = str(pick.get("canonical_apply_url") or "")
        if not url:
            continue
        try:
            if dry_run:
                continue
            job = {"canonical_apply_url": url}
            body = {}
            profile_id = str(pick.get("profile_id") or "").strip()
            if profile_id:
                job["profile_id"] = profile_id
                body["discovery_profile_id"] = profile_id
            status, payload = importer(store, job, body)
            if not payload.get("ok"):
                results["failed"] += 1
                results["errors"].append({"canonical_apply_url": url, "error": str(payload.get("error") or f"import failed ({status})")})
                continue
            if payload.get("reused"):
                results["reused"] += 1
            else:
                results["imported"] += 1
            workflow_id = str(payload.get("workflow_id") or "")
            if workflow_id:
                _ensure_prepared(store, workflow_id, worker, results)
        except Exception as exc:  # noqa: BLE001 - one row's failure never ends the batch
            results["failed"] += 1
            results["errors"].append({"canonical_apply_url": url, "error": str(exc)})
    entry = record_autopilot_run(report, mode=mode)
    original_entry = dict(entry)
    entry["results"] = results
    def record_results(block):
        history = block.get("history")
        if isinstance(history, list):
            for index, item in enumerate(history):
                if item == original_entry:
                    history[index] = entry
                    break
    _mutate_autopilot(record_results)
    # W22: record first, then guard, then announce — in that order, and none
    # of the three may fail the batch (the night is already on disk).
    picked_count = len(report.get("picked", []))
    paused: dict[str, Any] | None = None
    if mode == "live" and _pause_triggers(picked_count, int(results["failed"])):
        paused = _apply_pause(failed=int(results["failed"]), picked=picked_count)
    digest_queued = _queue_digest(store, report, entry, results, settings, pause=paused)
    return {
        "ok": True,
        "mode": mode,
        "picked": picked_count,
        "recorded": entry,
        "results": results,
        "paused": paused,
        "digest_queued": digest_queued,
    }


def _pause_triggers(picked: int, failed: int) -> bool:
    """W22 Q2: at least two failures AND at least half the batch."""
    if failed < PAUSE_MIN_FAILED or picked <= 0:
        return False
    return failed * 2 >= picked


def _apply_pause(*, failed: int, picked: int, now: datetime | None = None) -> dict[str, Any]:
    """Disable the autopilot (machine write, like history) and keep an audit
    record. The next tick fails the two-key gate before anything runs."""
    reason = f"{failed} of {picked} picks failed in the live night"
    record = {
        "ts": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "failed": int(failed),
        "picked": int(picked),
        "mode": "live",
        "reason": reason,
    }
    def pause(block):
        block["enabled"] = False
        block["pause"] = record
    _mutate_autopilot(pause, changes_config=True)
    logger.warning("[autopilot] pause-on-failures guard tripped: %s — autopilot disabled", reason)
    return record


def _queue_digest(
    store: Any,
    report: dict[str, Any],
    entry: dict[str, Any],
    results: dict[str, Any],
    settings: dict[str, Any],
    *,
    pause: dict[str, Any] | None = None,
) -> bool:
    """W22: enqueue the Telegram morning digest — best-effort, deduped.

    Sends only when there is something to report (Q1): picks, failures, or a
    pause trip. A store hiccup logs and never fails the recorded batch.
    """
    if not settings.get("digest", True):
        return False
    picked_count = len(report.get("picked", []))
    if not (picked_count > 0 or results.get("failed") or pause):
        return False
    ts = str(entry.get("ts") or entry.get("generated_at") or _utc_now_iso())
    payload = {
        "kind": "digest",
        "mode": str(entry.get("mode") or ""),
        "ts": ts,
        "counts": {
            "picked": picked_count,
            "imported": int(results.get("imported") or 0),
            "reused": int(results.get("reused") or 0),
            "prepared": int(results.get("prepared") or 0),
            "already_prepared": int(results.get("already_prepared") or 0),
            "failed": int(results.get("failed") or 0),
        },
        "picks": [
            {
                "title": str(row.get("title") or ""),
                "company": str(row.get("company") or ""),
                "score": row.get("score"),
                "canonical_apply_url": str(row.get("canonical_apply_url") or ""),
            }
            for row in report.get("picked", [])[:8]
        ],
        "errors": [
            {
                "canonical_apply_url": str(err.get("canonical_apply_url") or ""),
                "error": str(err.get("error") or "")[:160],
            }
            for err in list(results.get("errors") or [])[:3]
        ],
        "pause": pause,
    }
    try:
        from src.notifications.observer import TELEGRAM_CHANNEL

        store.enqueue_outbox(
            TELEGRAM_CHANNEL,
            payload,
            dedupe_key=f"autopilot-digest:{ts}:{payload['mode']}",
        )
        return True
    except Exception:  # noqa: BLE001 - a quiet outbox must never fail the night
        logger.exception("[autopilot] digest enqueue failed")
        return False


def _ensure_prepared(store: Any, workflow_id: str, worker: Any, results: dict[str, Any]) -> None:
    """Enqueue the go-apply prepare unless one is already pending (W21 Q2:
    live-mode-only; also completes the stale-READY case where the workflow
    exists but its prepare never got enqueued)."""
    prefix = f"go-apply:{workflow_id}"
    try:
        pending = store.list_commands("pending") or []
        for command in pending:
            key = str(getattr(command, "dedupe_key", "") or "")
            if key == prefix or key.startswith(prefix + "@"):
                results["already_prepared"] += 1
                return
    except Exception:  # noqa: BLE001 - an unreadable command list must not skip prepare
        pass
    worker.enqueue_go_apply(workflow_id)
    results["prepared"] += 1


class AutopilotScheduler:
    """Nightly autopilot loop — mirrors :class:`DiscoveryScheduler` mechanics.

    Same gating vocabulary (env master switch AND ``enabled``), same explicit
    ``HH:MM IANA`` schedule with a fake-able clock, same backfill-on-boot
    (24h gap), same one in-process lock. The tick differs: it runs
    :func:`run_nightly_batch` — dry-run settings record only; live settings
    import + enqueue prepares. A dry-run night therefore still counts as the
    day's run and keeps ``is_due`` honest (no double fire).
    """

    def __init__(
        self,
        store: Any,
        *,
        schedule: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        settings_loader: Callable[[], dict[str, Any]] | None = None,
        run_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self._settings_loader = settings_loader
        if schedule is None:
            loader = settings_loader or load_autopilot_settings
            schedule = str((loader() or {}).get("schedule") or DEFAULTS["schedule"])
        self._parsed = parse_schedule(schedule)
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self._settings = settings_loader
        self._run = run_fn or (lambda: run_nightly_batch(self.store, settings=self._current_settings()))
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._tick_seconds = DEFAULT_TICK_SECONDS

    # --- gating -------------------------------------------------------------

    def _current_settings(self) -> dict[str, Any]:
        if self._settings is not None:
            return self._settings() or {}
        return load_autopilot_settings()

    @property
    def enabled(self) -> bool:
        """Schedule parsed AND both run gates open (checked per tick)."""
        if self._parsed is None:
            return False
        return autopilot_enabled(self._current_settings())

    @property
    def schedule_label(self) -> str:
        if self._parsed is None:
            return "disabled"
        return f"{self._parsed[0]:02d}:{self._parsed[1]:02d}"

    # --- due logic ----------------------------------------------------------

    def _last_run_dt(self) -> datetime | None:
        raw = str((self._current_settings().get("last_run") or {}).get("ts") or "")
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def is_due(self, now: datetime | None = None) -> bool:
        """Schedule time passed today (schedule tz) with no run yet today."""
        if self._parsed is None:
            return False
        hour, minute, tzname = self._parsed
        tz = ZoneInfo(tzname)
        current = _as_utc(now if now is not None else self._now())
        if current is None:
            current = datetime.now(timezone.utc)
        local = current.astimezone(tz)
        scheduled_today = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if local < scheduled_today:
            return False
        last = self._last_run_dt()
        if last is None:
            return True
        return last.astimezone(tz).date() != local.date()

    def backfill_due(self, now: datetime | None = None) -> bool:
        current = _as_utc(now if now is not None else self._now())
        if current is None:
            current = datetime.now(timezone.utc)
        last = self._last_run_dt()
        if last is None:
            return True
        return (current - last) > BACKFILL_GAP

    # --- tick ---------------------------------------------------------------

    def tick(self) -> str:
        """One scheduler decision: ``ran``/``recorded``/``failed`` or a skip."""
        if not self.enabled:
            return "disabled"
        if not self._lock.acquire(blocking=False):
            logger.warning("[autopilot] run already in progress; tick skipped")
            return "in_progress"
        try:
            now = _as_utc(self._now())
            if now is None:
                now = datetime.now(timezone.utc)
            if self.backfill_due(now) or self.is_due(now):
                try:
                    outcome = self._run()
                except Exception:  # noqa: BLE001 - a failed run must not kill the loop
                    logger.exception("[autopilot] nightly run failed")
                    return "failed"
                mode = str((outcome or {}).get("mode") or "")
                logger.info("[autopilot] nightly run complete (%s): picked=%s", mode, (outcome or {}).get("picked"))
                return "recorded" if mode == "dry-run" else "ran"
            return "not_due"
        finally:
            self._lock.release()

    # --- daemon thread ------------------------------------------------------

    def start_background(self, *, tick_seconds: float = DEFAULT_TICK_SECONDS) -> None:
        if self._thread is not None:
            return
        self._tick_seconds = float(tick_seconds)
        self._thread = threading.Thread(target=self._loop, name="autopilot-scheduler", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the loop must outlive any tick
                logger.exception("[autopilot] scheduler tick crashed")
            time.sleep(self._tick_seconds)


# --- CLI ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """``python -m src.workflow.autopilot [--record] [--limit N] [--json] [--run-now] [--results]``.

    Dry-run by construction: prints the preview report. ``--record`` writes
    the picked set into the history block (an explicit operator act, Q2).
    ``--run-now`` executes one full nightly batch under the same gates as the
    scheduler (W21); ``--results`` prints the last recorded entry.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    do_record = "--record" in args
    do_json = "--json" in args
    do_run_now = "--run-now" in args
    do_results = "--results" in args
    limit: int | None = None
    if "--limit" in args:
        idx = args.index("--limit")
        if idx + 1 < len(args):
            try:
                limit = max(1, min(int(args[idx + 1]), PICK_LIMIT_MAX))
            except ValueError:
                limit = None

    from src.paths import load_project_env, state_db_path

    load_project_env()
    from src.db.workflow_store import WorkflowStore

    settings = load_autopilot_settings()
    if limit is not None:
        settings["max_nightly"] = limit
    store = WorkflowStore(state_db_path())
    if do_run_now or do_results:
        if do_results and not do_run_now:
            entry = (_history_entries() or [{}])[0]
            print(json.dumps(entry, indent=2))
            return 0
        if not autopilot_enabled(settings):
            print(
                "Autopilot run blocked: the two-key gate is closed "
                f"(env {ENV_FLAG}={'on' if env_enabled() else 'off'}, enabled={settings.get('enabled')}). "
                "Nothing was selected, imported, or prepared."
            )
            return 1
        report = preview_run(store, settings=settings)
        outcome = run_nightly_batch(store, settings=settings, preview=report)
        if do_json:
            print(json.dumps(outcome, indent=2))
            return 0
        results = outcome.get("results", {})
        print(
            f"Autopilot nightly batch — mode={outcome.get('mode')} "
            f"picked={len(report.get('picked', []))} "
            f"imported={results.get('imported', 0)} reused={results.get('reused', 0)} "
            f"prepared={results.get('prepared', 0)} "
            f"already_prepared={results.get('already_prepared', 0)} "
            f"failed={results.get('failed', 0)}"
        )
        for err in (results.get("errors") or []):
            print(f"  ERROR {err.get('canonical_apply_url')}: {err.get('error')}")
        return 0
    report = preview_run(store, settings=settings)
    if do_record:
        record_autopilot_run(report)
    if do_json:
        print(json.dumps(report, indent=2))
        return 0
    print(
        f"Autopilot preview — dry_run={report['dry_run']} enabled={report['enabled']}"
        f" (master switch {'ON' if report['master_switch'] else 'OFF'})"
        f" · floor {report['min_score']} ({report['min_score_source']})"
        f" · cap {report['max_nightly']}"
    )
    for row in report["picked"]:
        print(f"  {row['score']:>5}  {row['title']} — {row['company']}  {row['canonical_apply_url']}")
    if not report["picked"]:
        print("  (no picks tonight)")
    print(
        f"  considered {report['considered']}"
        f" · below threshold {report['below_threshold']}"
        f" · missing score {report['missing_score']}"
        f" · excluded (recent) {report['excluded_recent']}"
    )
    if do_record:
        print("  recorded to autopilot.history in data/settings.json")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via main() in tests
    sys.exit(main())
