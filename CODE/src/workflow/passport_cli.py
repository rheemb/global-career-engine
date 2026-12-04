"""Local Passport CLI: reviewed import and experience-fact confirmation.

The deciding principal is the local OS account stamped by this terminal channel
(``cli:<user>``); no request field selects it. This is local identity, not
remote authentication. Nothing is imported or confirmed without a typed
decision token after the exact selection, revision and scope are displayed.
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path
from typing import Any

from src.db.workflow_store import WorkflowStore
from src.workflow.passport import (
    DocumentPreviewInput, confirm_experience, confirm_import, create_import_preview,
    experience_history, experience_qualifier_blockers, import_principals, request_experience_confirmation,
)

MAX_SOURCE_CHARS = 100_000


class _Abort(Exception):
    """A reviewed decision could not be completed; nothing was changed."""


def _principal() -> str:
    return "cli:" + (str(getpass.getuser() or "").strip() or "local")


def _ask(stdin: Any, stdout: Any, prompt: str) -> str:
    stdout.write(prompt)
    stdout.flush()
    line = stdin.readline()
    if not line:
        raise _Abort("no decision received; nothing changed")
    return line.strip()


def _fact_line(index: int, item: Any, conflict: str) -> str:
    quote = " ".join(str(item.source_quote or item.source_span or "").split())
    if len(quote) > 120:
        quote = quote[:117] + "..."
    return f"{index}. [{item.evidence_id}] {quote} ({conflict})\n"


def import_command(store: Any, *, path: str, source_label: str, stdin: Any, stdout: Any) -> int:
    """Preview one bounded local text document, then import an explicit selection."""
    text = Path(path).read_text(encoding="utf-8")
    if len(text) > MAX_SOURCE_CHARS:
        raise _Abort("source text exceeds the 100000 character preview bound")
    preview = create_import_preview(store, DocumentPreviewInput(source_label=source_label, text=text),
                                    principal=_principal())
    stdout.write(f"Preview {preview['preview_id']} — every fact is unverified.\n")
    items = preview["preview"].evidence
    if not items:
        stdout.write("No candidate facts were extracted; nothing to import.\n")
        return 1
    for index, item in enumerate(items, 1):
        stdout.write(_fact_line(index, item, preview["conflicts"][item.evidence_id]))
    choice = _ask(stdin, stdout, "Select fact numbers to import (comma-separated): ")
    try:
        numbers = sorted({int(part.strip()) for part in choice.split(",") if part.strip()})
    except ValueError as error:
        raise _Abort("selection must be comma-separated fact numbers") from error
    if not numbers or any(number < 1 or number > len(items) for number in numbers):
        raise _Abort("selection is outside this preview")
    selected = [items[number - 1].evidence_id for number in numbers]
    stdout.write(f"Selected {len(selected)} of {len(items)} facts; "
                 "this imports no verification or approval.\n")
    typed = _ask(stdin, stdout, "Type IMPORT to confirm this exact selection: ")
    if typed != "IMPORT":
        stdout.write("Not imported.\n")
        return 1
    receipt = confirm_import(store, preview_id=preview["preview_id"],
                             preview_hash=preview["preview_hash"], selected_ids=selected,
                             operation_key="cli-" + preview["preview_id"], principal=_principal())
    stdout.write(f"Imported {len(receipt['evidence_ids'])} facts as {receipt['status']} "
                 f"(receipt {receipt['receipt_id']}).\n")
    return 0


def confirm_command(store: Any, *, evidence_id: str, stdin: Any, stdout: Any) -> int:
    """Display the current proposal and confirm exactly that revision and scope."""
    principal = _principal()
    with store._read() as conn:
        owners = import_principals(conn, evidence_id)
    # The legacy local receipt is the pre-principal CLI compatibility path.
    history = experience_history(store, evidence_id) if owners in ({principal}, {"legacy:local"}) else []
    if not history or history[-1]["fact"].status != "unverified":
        stdout.write("No current unverified proposal for this evidence.\n")
        return 1
    current = history[-1]
    fact = current["fact"]
    stdout.write(f"Evidence {evidence_id}; proposal revision {fact.fact.revision} "
                 f"({current['created_at']}).\n")
    stdout.write(f"Subject: {fact.subject}\nType: {fact.experience_type}\n")
    quantity = "unknown" if fact.quantity is None else f"{format(fact.quantity, 'g')} {fact.unit or ''}".strip()
    stdout.write(f"Quantity: {quantity}\n")
    stdout.write(f"Intervals: {fact.supported_intervals or 'unknown'}\n")
    stdout.write(f"As of: {fact.as_of or 'unknown'}\nConditions: {fact.conditions or 'unknown'}\n")
    blockers = experience_qualifier_blockers(store, evidence_id)
    if blockers:
        stdout.write("Cannot confirm: " + "; ".join(blockers) + ".\n")
        return 1
    uses = _ask(stdin, stdout, "Permitted uses (resume, application): ")
    allowed = sorted({part.strip() for part in uses.split(",") if part.strip()})
    if not allowed or not set(allowed) <= {"resume", "application"}:
        raise _Abort("permitted uses must be resume and/or application")
    reuse = _ask(stdin, stdout, "Allow future reuse? (yes/no): ").casefold()
    if reuse not in {"yes", "no"}:
        raise _Abort("future reuse must be yes or no")
    typed = _ask(stdin, stdout,
                 f"Type CONFIRM {fact.fact.revision} to approve exactly this revision and scope: ")
    if typed != f"CONFIRM {fact.fact.revision}":
        stdout.write("Not confirmed.\n")
        return 1
    request = request_experience_confirmation(
        store, evidence_id=evidence_id, expected_revision=fact.fact.revision,
        allowed_uses=allowed, future_reuse_approved=reuse == "yes", requested_by=principal)
    confirmed = confirm_experience(store, confirmation_id=request["confirmation_id"],
                                   confirmation_hash=request["confirmation_hash"])
    stdout.write(f"Approved revision {confirmed.fact.revision} for "
                 f"{', '.join(confirmed.allowed_uses)}; future reuse "
                 f"{'allowed' if confirmed.future_reuse_approved else 'not allowed'}.\n")
    return 0


def main(argv: list[str] | None = None, *, store: Any = None, stdin: Any = None,
         stdout: Any = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m src.workflow.passport_cli",
        description="Local, reviewed Passport import and fact confirmation.")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="preview a local document and import an explicit selection")
    importer.add_argument("--path", required=True, help="local plain-text document")
    importer.add_argument("--source-label", required=True)
    confirmer = commands.add_parser("confirm", help="review and confirm the current experience proposal")
    confirmer.add_argument("--evidence", required=True)
    args = parser.parse_args(argv)
    store = store if store is not None else WorkflowStore()
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    try:
        if args.command == "import":
            return import_command(store, path=args.path, source_label=args.source_label,
                                  stdin=stdin, stdout=stdout)
        return confirm_command(store, evidence_id=args.evidence, stdin=stdin, stdout=stdout)
    except _Abort as error:
        stdout.write(str(error) + "\n")
        return 2
    except (OSError, ValueError) as error:
        stdout.write(f"Refused: {error}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
