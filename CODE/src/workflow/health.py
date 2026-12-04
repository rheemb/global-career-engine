"""Read-only component health for GCE-022.

The older health payload can look green while a worker, a browser lease, a
discovery schedule or an outbox is dead. This module reports each domain
independently, with an explicit ``unknown`` when there is no evidence, and with
thresholds/timestamps so a stale component cannot hide behind a live UI.

Nothing here mutates state, resumes a worker, sends a reminder or contacts a
provider.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_THRESHOLDS: dict[str, float] = {
    "worker_heartbeat_seconds": 120.0,
    "discovery_stale_hours": 48.0,
    "outbox_stale_minutes": 60.0,
    "disk_free_bytes": 2 * 1024 * 1024 * 1024,
    "database_latency_ms": 500.0,
    "ui_last_seen_seconds": 12 * 60 * 60,
}


def _now(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return _now(raw)
    except (TypeError, ValueError):
        return None


def _age(value: Any, now: datetime) -> float | None:
    stamp = _parse(value)
    if stamp is None:
        return None
    return max(0.0, (now - stamp).total_seconds())


def _component(state: str, **detail: Any) -> dict[str, Any]:
    return {"state": state, **detail}


def _resolve_ref(ref: str, bases: list[Path]) -> Path | None:
    candidate = Path(ref)
    if candidate.is_absolute():
        return candidate
    for base in bases:
        path = Path(base) / candidate
        if path.exists():
            return path
    return Path(bases[0]) / candidate if bases else candidate


def collect_health(
    store: Any,
    *,
    now: Any = None,
    thresholds: dict[str, float] | None = None,
    artifact_root: str | Path | None = None,
    free_bytes: int | Callable[[], int] | None = None,
    ui_last_seen: Any = None,
) -> dict[str, Any]:
    """Return independent component health plus an explicit overall state."""
    current = _now(now)
    limits = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    components: dict[str, dict[str, Any]] = {}

    # --- database -----------------------------------------------------------
    started = time.perf_counter()
    try:
        with store._read() as conn:
            integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            foreign_keys = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
            tables = int(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0])
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        if integrity.lower() != "ok":
            components["database"] = _component(
                "failed", integrity=integrity, foreign_key_violations=len(foreign_keys), latency_ms=latency_ms
            )
        elif foreign_keys:
            components["database"] = _component(
                "degraded", integrity=integrity, foreign_key_violations=len(foreign_keys), latency_ms=latency_ms
            )
        elif latency_ms > float(limits["database_latency_ms"]):
            components["database"] = _component(
                "degraded", integrity=integrity, latency_ms=latency_ms, threshold_ms=limits["database_latency_ms"]
            )
        else:
            components["database"] = _component(
                "ok",
                integrity=integrity,
                foreign_key_violations=0,
                tables=tables,
                latency_ms=latency_ms,
                path=str(getattr(store, "db_path", "")),
            )
    except Exception as exc:  # noqa: BLE001 - health must report, not raise
        components["database"] = _component("failed", error=str(exc))

    # --- UI -----------------------------------------------------------------
    last_seen_age = _age(ui_last_seen, current) if ui_last_seen else None
    if last_seen_age is None:
        components["ui"] = _component(
            "unknown", reason="no UI observation"
        )
    elif last_seen_age > float(limits["ui_last_seen_seconds"]):
        components["ui"] = _component(
            "degraded",
            last_seen_age_seconds=last_seen_age,
            threshold_seconds=limits["ui_last_seen_seconds"],
        )
    else:
        components["ui"] = _component("ok", last_seen_age_seconds=last_seen_age)

    # --- worker and browser -------------------------------------------------
    try:
        from src.workflow.session_manager import SessionAuthority

        projection = SessionAuthority(store, clock=current.timestamp).projection()
        with store._read() as conn:
            worker_rows = [dict(row) for row in conn.execute("SELECT * FROM browser_session_workers").fetchall()]
    except Exception as exc:  # noqa: BLE001
        projection = {"sessions": [], "workers": [], "worker_online": False}
        worker_rows = []
        components["browser"] = _component("unknown", error=str(exc))
        components["worker"] = _component("unknown", reason="worker observations unavailable")
    else:
        now_epoch = current.timestamp()
        workers = [dict(row) for row in worker_rows]
        live_workers = [
            row for row in workers
            if float(row["lease_until"]) > now_epoch
            and 0 <= now_epoch - float(row["heartbeat"]) <= limits["worker_heartbeat_seconds"]
        ]
        newest_age = min((max(0, now_epoch - float(row["heartbeat"])) for row in workers), default=None)
        if live_workers:
            components["worker"] = _component(
                "ok", workers=len(live_workers), newest_heartbeat_age_seconds=newest_age
            )
        elif workers:
            components["worker"] = _component(
                "degraded",
                workers=0,
                recorded_workers=len(workers),
                newest_heartbeat_age_seconds=newest_age,
                reason="worker heartbeat expired",
            )
        elif projection.get("sessions"):
            components["worker"] = _component("failed", workers=0, reason="queued sessions with no worker heartbeat")
        else:
            components["worker"] = _component("unknown", workers=0, reason="no worker heartbeat recorded")

        sessions = [dict(row) for row in projection.get("sessions") or []]
        live = int(projection.get("live") or 0)
        unconfirmed = [row for row in sessions if row.get("state") == "LOST" and not row.get("closure_confirmed", False)]
        if live:
            components["browser"] = _component("ok", live=live, sessions=len(sessions))
        elif unconfirmed:
            components["browser"] = _component(
                "degraded", live=0, sessions=len(sessions), closure_unconfirmed=len(unconfirmed)
            )
        elif sessions:
            components["browser"] = _component("degraded", live=0, sessions=len(sessions), reason="no live tab")
        else:
            components["browser"] = _component("unknown", live=0, sessions=0, reason="no browser session recorded")

    # --- discovery ----------------------------------------------------------
    try:
        run = store.last_discovery_run()
    except Exception as exc:  # noqa: BLE001
        components["discovery"] = _component("unknown", error=str(exc))
    else:
        if not run:
            components["discovery"] = _component("unknown", reason="no discovery run recorded")
        else:
            error = str(run.get("error") or "")
            finished = _parse(run.get("finished_at"))
            started_at = _parse(run.get("started_at"))
            age_hours = ((current - (finished or started_at)).total_seconds() / 3600.0) if (finished or started_at) else None
            if error:
                components["discovery"] = _component(
                    "degraded", run_id=str(run.get("run_id") or ""), error=error, age_hours=age_hours
                )
            elif finished is None:
                components["discovery"] = _component(
                    "degraded", run_id=str(run.get("run_id") or ""), reason="run did not finish", age_hours=age_hours
                )
            elif age_hours is not None and age_hours > float(limits["discovery_stale_hours"]):
                components["discovery"] = _component(
                    "degraded", run_id=str(run.get("run_id") or ""), age_hours=age_hours,
                    threshold_hours=limits["discovery_stale_hours"],
                )
            else:
                components["discovery"] = _component(
                    "ok", run_id=str(run.get("run_id") or ""), age_hours=age_hours
                )

    # --- outbox -------------------------------------------------------------
    try:
        outbox = [dict(row) for row in store.list_outbox()]
    except Exception as exc:  # noqa: BLE001
        components["outbox"] = _component("unknown", error=str(exc))
    else:
        pending = [row for row in outbox if row.get("status") == "pending"]
        failed = [row for row in outbox if row.get("status") == "failed"]
        ages = [age for age in ((_age(row.get("created_at"), current)) for row in pending) if age is not None]
        oldest = max(ages) if ages else None
        if failed:
            components["outbox"] = _component(
                "degraded", pending=len(pending), failed=len(failed), oldest_pending_seconds=oldest
            )
        elif oldest is not None and oldest > float(limits["outbox_stale_minutes"]) * 60:
            components["outbox"] = _component(
                "degraded", pending=len(pending), failed=0, oldest_pending_seconds=oldest,
                threshold_seconds=float(limits["outbox_stale_minutes"]) * 60,
            )
        else:
            components["outbox"] = _component("ok", pending=len(pending), failed=0, oldest_pending_seconds=oldest)

    # --- storage ------------------------------------------------------------
    try:
        database_path = getattr(store, "db_path", "")
        if str(database_path) == ":memory:" or not database_path:
            components["storage"] = _component("unknown", reason="in-memory database")
        else:
            if callable(free_bytes):
                available = int(free_bytes())
            elif free_bytes is not None:
                available = int(free_bytes)
            else:
                available = int(shutil.disk_usage(Path(database_path).parent).free)
            floor = int(limits["disk_free_bytes"])
            components["storage"] = _component(
                "ok" if available >= floor else "failed",
                free_bytes=available,
                threshold_bytes=floor,
                path=str(Path(database_path).parent),
            )
            if available < floor:
                components["storage"]["reason"] = "free space below floor"
    except Exception as exc:  # noqa: BLE001
        components["storage"] = _component("unknown", error=str(exc))

    # --- artifact readability ----------------------------------------------
    try:
        artifacts = [dict(row) for row in store.list_artifacts()]
    except Exception as exc:  # noqa: BLE001
        components["artifacts"] = _component("unknown", error=str(exc))
    else:
        from src.paths import default_operational_dir

        bases = [Path(default_operational_dir())]
        if artifact_root is not None:
            bases.insert(0, Path(artifact_root))
        if getattr(store, "db_path", ""):
            bases.append(Path(str(store.db_path)).parent)
        missing: list[str] = []
        mismatched: list[str] = []
        checked = 0
        for row in artifacts:
            if "pdf" not in str(row.get("kind") or "").lower():
                continue
            ref = str(row.get("ref") or "")
            if not ref:
                continue
            path = _resolve_ref(ref, bases)
            if path is None or not path.is_file():
                missing.append(ref)
                continue
            checked += 1
            expected = str(row.get("digest") or "").removeprefix("sha256:")
            if expected:
                try:
                    with path.open("rb") as handle:
                        actual = hashlib.file_digest(handle, "sha256").hexdigest()
                except OSError:
                    missing.append(ref)
                    continue
                if actual != expected:
                    mismatched.append(ref)
        if missing or mismatched:
            components["artifacts"] = _component(
                "failed", missing=missing, digest_mismatch=mismatched, checked=checked
            )
        else:
            components["artifacts"] = _component("ok", checked=checked)

    states = {name: str(component.get("state") or "unknown") for name, component in components.items()}
    if "failed" in states.values():
        overall = "failed"
    elif "degraded" in states.values():
        overall = "degraded"
    elif "unknown" in states.values():
        overall = "unknown"
    else:
        overall = "ok"
    return {
        "ok": overall == "ok",
        "state": overall,
        "checked_at": current.isoformat(timespec="seconds"),
        "thresholds": limits,
        "components": components,
    }


__all__ = ["DEFAULT_THRESHOLDS", "collect_health"]
