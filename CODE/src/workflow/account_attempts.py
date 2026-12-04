"""Durable record of account-creation attempts per ATS tenant.

Each line is one event. Only event kinds and a short operator note are stored;
never a password, email address or token. A ``create_submitted`` with no later
``create_confirmed`` or ``create_failed`` is an uncertain creation: the account
may already exist, so no further creation is allowed for that tenant until an
operator records ``operator_reset`` with a note saying what was checked.

Operator CLI (after checking the portal by hand)::

    python -m src.workflow.account_attempts status --url <job URL>
    python -m src.workflow.account_attempts reset --url <job URL> --note "<what you checked>"
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from src.workflow.account_access import account_tenant_identity

_OUTCOME_EVENTS = frozenset({"create_confirmed", "create_failed", "account_verified"})
_KIND_EVENTS = frozenset(
    {"create_submitted", "create_confirmed", "create_failed", "account_verified", "operator_reset", "sign_in_submitted", "sign_in_not_actuated", "sign_in_submit_intent", "sign_in_submit_uncertain"}
)


class AttemptLog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def record(self, tenant: str, event: str, note: str = "") -> None:
        if event not in _KIND_EVENTS:
            raise ValueError(f"unknown attempt event: {event}")
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "tenant": str(tenant),
            "event": event,
            "note": _scrub(note),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _events_for(self, tenant: str) -> list[str]:
        if not self.path.is_file():
            return []
        events: list[str] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if account_tenant_identity(entry.get("tenant")) == account_tenant_identity(tenant):
                events.append(str(entry.get("event", "")))
        return events

    def last_event_time(self, tenant: str, event: str) -> float | None:
        """Epoch seconds of the latest ``event`` recorded for the tenant, or None."""
        if not self.path.is_file():
            return None
        latest: float | None = None
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if account_tenant_identity(entry.get("tenant")) != account_tenant_identity(tenant) or entry.get("event") != event:
                continue
            try:
                stamp = datetime.fromisoformat(str(entry.get("ts", ""))).timestamp()
            except ValueError:
                continue
            latest = stamp if latest is None or stamp > latest else latest
        return latest

    def status(self, tenant: str) -> str:
        """Return ``"fresh"``, ``"uncertain"`` or ``"confirmed"`` for the tenant."""
        open_submit = False
        confirmed = False
        for event in self._events_for(tenant):
            if event == "create_submitted":
                open_submit = True
            elif event in _OUTCOME_EVENTS:
                open_submit = False
                confirmed = confirmed or event in {"create_confirmed", "account_verified"}
            elif event == "operator_reset":
                open_submit = False
                confirmed = False
        if open_submit:
            return "uncertain"
        if confirmed:
            return "confirmed"
        return "fresh"

    def may_create(self, tenant: str) -> tuple[bool, str]:
        """Return (allowed, reason). Creation is refused when uncertain or already confirmed."""
        state = self.status(tenant)
        if state == "uncertain":
            return False, "a previous creation is uncertain; operator must verify before retrying"
        if state == "confirmed":
            return False, "account already created for this tenant"
        return True, ""


def default_attempt_log() -> AttemptLog:
    """The attempt log in the local apply-sessions directory (never a synced folder)."""
    from src.workflow.apply_session import sessions_dir

    return AttemptLog(sessions_dir() / "account_attempts.jsonl")


def _scrub(note: str) -> str:
    # Notes are operator-facing summaries. Keep them short and free of anything
    # that looks like a credential or an address.
    text = " ".join(str(note or "").split())[:200]
    for marker in ("password", "passwd", "token", "@"):
        if marker in text.lower():
            return "[redacted]"
    return text


def main(argv: list[str], log: AttemptLog | None = None) -> int:
    from src.workflow.apply_session import tenant_key

    parser = argparse.ArgumentParser(prog="python -m src.workflow.account_attempts")
    commands = parser.add_subparsers(dest="command", required=True)
    status_cmd = commands.add_parser("status", help="show the account-creation state for a Workday job URL")
    status_cmd.add_argument("--url", required=True)
    reset_cmd = commands.add_parser("reset", help="clear an uncertain or confirmed state after checking the portal")
    reset_cmd.add_argument("--url", required=True)
    reset_cmd.add_argument("--note", required=True, help="what you checked on the portal (no credentials)")
    args = parser.parse_args(argv)

    tenant = tenant_key(args.url)
    if not tenant:
        print("not a usable job URL; no tenant key", file=sys.stderr)
        return 2
    attempt_log = log or default_attempt_log()
    if args.command == "status":
        print(f"tenant={tenant} state={attempt_log.status(tenant)}")
        return 0
    if not str(args.note).strip():
        print("a non-empty --note is required", file=sys.stderr)
        return 2
    attempt_log.record(tenant, "operator_reset", args.note)
    print(f"tenant={tenant} reset recorded; state={attempt_log.status(tenant)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
