"""Start the global-career-engine UI server.

Usage::

    python -m src.ui            # http://localhost:8000
    python -m src.ui.server     # same
    python -m src.ui.server --host 127.0.0.1 --port 8000

Delegates to the existing adapter (:mod:`workflow.ui_server`); it does not
re-implement the server. The durable store uses the canonical path from
``src.paths.workflow_db_path()``, shared with the worker and Telegram poller.
Serves the Legora-style UI assets from ``src/workflow/ui/``.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path


def _src_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _project_root() -> Path:
    from src.paths import PROJECT_ROOT
    return PROJECT_ROOT


def _ensure_src_on_path() -> None:
    src = str(_src_dir())
    if src not in sys.path:
        sys.path.insert(0, src)


def build_context():
    """Build the UI context over the shared canonical workflow database."""
    from src.paths import load_project_env

    load_project_env()

    from src.db.workflow_store import WorkflowStore
    from src.workflow.ui_server import build_ui_workflow_context

    store = WorkflowStore()
    # G4 session 3 (2026-10-12): UI Approve & Submit must resolve through the
    # SAME env-gated executor the worker plane uses. Without this the control
    # service fell back to its internal dry-run executor, so a live flip never
    # reached the UI plane (the TRI live submit returned DRY_RUN receipts).
    # Still gate-honest: no flag -> the identical helper returns a dry-run
    # executor, unchanged from before.
    from src.workflow.worker import _application_executor_from_env

    return build_ui_workflow_context(
        store=store,
        application_executor=_application_executor_from_env(store),
    )


def _configure_logging() -> logging.Logger:
    from src.paths import LOG_ROOT
    log_dir = LOG_ROOT
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        handlers.append(logging.FileHandler(log_dir / "ui_server.log", encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=handlers,
        force=True,
    )
    return logging.getLogger("ui.server")


def main(argv: list[str] | None = None) -> int:
    _ensure_src_on_path()
    log = _configure_logging()

    from src.paths import load_project_env

    load_project_env()

    from src.workflow.ui_server import make_server

    parser = argparse.ArgumentParser(prog="python -m src.ui", description="Serve the Global Career Engine UI (loopback).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    ns = parser.parse_args(argv)

    try:
        server = make_server(ns.host, ns.port, context=build_context())
    except OSError as exc:
        log.error("Cannot bind %s:%s -> %s", ns.host, ns.port, exc)
        print(f"\n[ERROR] Port {ns.port} is already in use ({exc}).")
        print("        Another UI server is probably still running.")
        print("        Stop it (Ctrl+C in its window) or start with: python -m src.ui --port 8010\n")
        return 1
    port = server.server_address[1]
    log.info("Global Career Engine UI running at http://localhost:%s", port)
    print(f"Global Career Engine UI running at http://localhost:{port}")
    print("(Leave this window open. Press Ctrl+C to stop.)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - operator interrupt
        log.info("UI server stopped by Ctrl+C.")
    except Exception as exc:  # noqa: BLE001 - log why the loop ended
        log.exception("UI server crashed: %s", exc)
        return 1
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
