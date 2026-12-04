"""Durable agent pause/resume control state (Phase 5).

A single, shared, durable flag that both control planes (Web UI and Telegram)
read and write. Pausing is advisory and safe: it prevents the worker from
*claiming new commands*; it never interrupts an in-flight command or an external
browser action. Resuming clears the flag.

State is persisted in the same small ``data/settings.json`` used for the ATS-mode
runtime override, so no schema change is required. Absence of the key means
"running" (not paused), which keeps every existing workflow and test unchanged.
"""

from __future__ import annotations

from typing import Any

from src.db.workflow_store import utc_now
from src.workflow.ui_data import load_ui_settings, save_ui_settings

PAUSE_KEY = "agent_paused"


def is_paused() -> bool:
    """True when the operator has paused new work. Missing key means running."""
    return bool(load_ui_settings().get(PAUSE_KEY))


def control_state() -> dict[str, Any]:
    settings = load_ui_settings()
    return {
        "paused": bool(settings.get(PAUSE_KEY)),
        "paused_by": str(settings.get("agent_paused_by") or ""),
        "paused_at": str(settings.get("agent_paused_at") or ""),
        "source": str(settings.get("agent_paused_source") or ""),
    }


def set_paused(paused: bool, *, actor: str = "", source: str = "") -> dict[str, Any]:
    """Persist the pause flag and return the new control state."""
    value = bool(paused)
    save_ui_settings(
        {
            PAUSE_KEY: value,
            "agent_paused_by": str(actor or ""),
            "agent_paused_at": utc_now() if value else "",
            "agent_paused_source": str(source or ""),
        }
    )
    return control_state()


__all__ = ["PAUSE_KEY", "is_paused", "control_state", "set_paused"]
