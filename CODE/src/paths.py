"""Project path resolution for global-career-engine (Phase 1).

Provenance: refactored from ``layoff-pilot/src/layoff_pilot/paths.py``. The
source kept a per-user, non-synced operational directory because a live
SQLite/WAL file must not be synced through OneDrive. This destination keeps that
behavior and exposes ``GCE_*`` overrides.

Logical project paths (``db/state.sqlite``, ``db/checkpoints.sqlite``,
``db/analytics.duckdb``) are documented in ``db/README.md`` and physically
resolved by the connection managers in Phase 6. SQLite owns state; DuckDB owns
rebuildable analytics (decision D4).

This module performs no I/O at import time and never imports a source repo.
"""

from __future__ import annotations

import os
from pathlib import Path

from src.runtime import REPOSITORY_ROOT, runtime_root, validate_path

PROJECT_ROOT = REPOSITORY_ROOT
CODE_ROOT = PROJECT_ROOT / 'CODE'
BROWSER_ROOT = CODE_ROOT / 'browser'
UI_ROOT = PROJECT_ROOT / 'UI'
RUNTIME_ROOT = runtime_root()
DATA_ROOT = RUNTIME_ROOT / 'data'
LOG_ROOT = RUNTIME_ROOT / 'logs'
TEMP_ROOT = RUNTIME_ROOT / 'tmp'
OUTPUT_ROOT = RUNTIME_ROOT / 'output'
CONFIG_DIR = PROJECT_ROOT / "config"
DOCS_DIR = PROJECT_ROOT / "docs"
DB_DIR = RUNTIME_ROOT / 'db'

EVENT_LOG_PATH = DB_DIR / "agent_events.jsonl"
DEFAULT_STATE_DB_NAME = "state.sqlite"
DEFAULT_CHECKPOINT_DB_NAME = "checkpoints.sqlite"
DEFAULT_ANALYTICS_DB_NAME = "analytics.duckdb"


def _env_path(name: str) -> Path | None:
    value = (os.environ.get(name) or "").strip()
    if not value:
        return None
    return validate_path(value)


def load_project_env() -> None:
    """Load project ``.env`` before a process resolves its database or secrets.

    Import-time path resolution stays side-effect free; CLI entry points call
    this explicitly before constructing stores or transports.
    """
    from src.runtime import initialize_runtime
    initialize_runtime()
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - dependency is required for runtime config
        return
    env_file = RUNTIME_ROOT / "config" / ".env"
    if env_file.is_file():
        # Only explicitly namespaced settings are accepted. Never load the old
        # project's .env or generic inherited provider credentials.
        from dotenv import dotenv_values
        from src.runtime import configure_environment
        for key, value in dotenv_values(env_file).items():
            if key.startswith('GCE_NEXT_') and value is not None:
                os.environ.setdefault(key, value)
        configure_environment()


def default_operational_dir() -> Path:
    """Return the default local (non-synced) operational data directory.

    Override with ``GCE_DB_DIR``. Defaults to a per-user local application-data
    directory so an operational SQLite/WAL file is never written into a
    network-synced folder such as OneDrive.
    """
    override = _env_path("GCE_DB_DIR")
    if override is not None:
        return override
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return runtime_root() / 'db'
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return runtime_root() / 'db'


def state_db_path() -> Path:
    """Path to the authoritative workflow SQLite database."""
    override = _env_path("GCE_STATE_DB_PATH")
    if override is not None:
        return override
    return default_operational_dir() / DEFAULT_STATE_DB_NAME


def workflow_db_path() -> Path:
    """Alias for :func:`state_db_path` (the source store's historical name)."""
    return state_db_path()


def checkpoint_db_path() -> Path:
    """Path to the LangGraph checkpointer SQLite database."""
    override = _env_path("GCE_CHECKPOINT_DB_PATH")
    if override is not None:
        return override
    return default_operational_dir() / DEFAULT_CHECKPOINT_DB_NAME


def analytics_db_path() -> Path:
    """Path to the rebuildable DuckDB analytics database."""
    override = _env_path("GCE_ANALYTICS_DB_PATH")
    if override is not None:
        return override
    return default_operational_dir() / DEFAULT_ANALYTICS_DB_NAME


def legacy_project_state_db() -> Path | None:
    """Return the historical in-repo ``db/state.sqlite`` when it exists.

    Hotfix helper: the worker previously preferred this file while the UI and
    the Telegram poller used :func:`state_db_path`, so commands queued by
    Telegram were never claimed. All processes must resolve to the same
    canonical file from :func:`state_db_path`; a present-but-unused legacy file
    is reported (never silently used) so the operator can migrate or point
    ``GCE_STATE_DB_PATH`` at it explicitly.
    """
    candidate = DB_DIR / DEFAULT_STATE_DB_NAME
    try:
        if candidate.exists():
            return candidate
    except OSError:  # pragma: no cover - defensive
        return None
    return None


def describe_state_db() -> dict[str, str]:
    """Safe, secret-free DB resolution info for startup logs and health output."""
    resolved = str(state_db_path())
    legacy = legacy_project_state_db()
    legacy_text = str(legacy) if legacy is not None else ""
    return {
        "path": resolved,
        "legacy_project_db": legacy_text,
        "split_db_risk": "1" if (legacy_text and legacy_text != resolved) else "",
    }


def log_state_db_startup(log_fn: object, label: str) -> dict[str, str]:
    """Log the resolved canonical DB path for a process (UI/worker/poller).

    ``log_fn`` is any ``print``-like callable. Never logs secrets.
    """
    info = describe_state_db()
    log = log_fn  # type: ignore[assignment]
    log(f"[{label}] DB path: {info['path']}")
    if info["split_db_risk"]:
        log(
            f"[{label}] WARNING: legacy project DB exists at {info['legacy_project_db']} "
            f"but this process uses {info['path']}. Run every process with the same "
            "GCE_STATE_DB_PATH (or migrate state) or commands will never be claimed."
        )
    elif info["legacy_project_db"]:
        log(f"[{label}] legacy project DB present and in use: {info['legacy_project_db']}")
    return info


def is_synced_or_project_path(path: str | Path) -> bool:
    """True when ``path`` lives under the repository or a known synced folder.

    Used for a startup warning only; it never blocks the caller and never reads
    or writes the path.
    """
    try:
        resolved = Path(path).resolve()
    except OSError:  # pragma: no cover - defensive
        return False
    project_root = PROJECT_ROOT.resolve()
    if resolved == project_root or project_root in resolved.parents:
        return True
    home = Path.home().resolve()
    try:
        relative = resolved.relative_to(home)
    except ValueError:
        return False
    synced_names = {"onedrive", "dropbox", "google drive", "googledrive", "icloud drive"}
    return bool(relative.parts) and relative.parts[0].lower() in synced_names


__all__ = [
    "PROJECT_ROOT",
    "CONFIG_DIR",
    "DOCS_DIR",
    "DB_DIR",
    "load_project_env",
    "EVENT_LOG_PATH",
    "DEFAULT_STATE_DB_NAME",
    "DEFAULT_CHECKPOINT_DB_NAME",
    "DEFAULT_ANALYTICS_DB_NAME",
    "default_operational_dir",
    "state_db_path",
    "legacy_project_state_db",
    "describe_state_db",
    "log_state_db_startup",
    "workflow_db_path",
    "checkpoint_db_path",
    "analytics_db_path",
    "is_synced_or_project_path",
]
