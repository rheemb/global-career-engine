"""Read a single, recent application OTP from Gmail through LangChain tools.

OAuth tokens and client secrets stay outside the repository. The utility's
broad default Gmail scope is never used; this module requests read-only access.
No message is sent, modified, or deleted, and returned codes are never logged.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse
from email.utils import parseaddr, parsedate_to_datetime

from src.paths import default_operational_dir, is_synced_or_project_path

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
OTP_SEARCH_QUERY = "newer_than:10m {subject:verification subject:code subject:security subject:login}"
#: W6 (G16): activation-link mails (Workday "activate your account") — the
#: module extracts the ONE allowlisted link; never guessed, never logged.
ACTIVATION_SEARCH_QUERY = "newer_than:60m {subject:activate subject:confirmation subject:verify}"
OTP_CONTEXT = re.compile(
    r"\b(?:verification|security|one[\s-]?time|login|sign[\s-]?in|authentication)\s+(?:code|passcode|pin)\b[^\r\n]{0,50}?\b([A-Z0-9][A-Z0-9-]{3,9})\b"
    r"|\b(?:code|passcode|otp)\b[^\r\n]{0,24}?\b([A-Z0-9][A-Z0-9-]{3,9})\b"
    r"|\b([A-Z0-9][A-Z0-9-]{3,9})\b[^\r\n]{0,40}\b(?:verification|security|one[\s-]?time|login|sign[\s-]?in)\b",
    re.IGNORECASE,
)


class GmailOtpNotFound(RuntimeError):
    """No unique, recent, allowlisted OTP could be matched to the active job."""


#: Mail dated this many seconds before the anchor still counts (clock skew).
_CLOCK_SKEW_SECONDS = 60.0


def _message_epoch(message: dict[str, Any]) -> float | None:
    """Sent time of one Gmail message as epoch seconds, or None when unreadable."""
    for key in ("date", "internal_date", "internalDate"):
        raw = message.get(key)
        if raw in (None, ""):
            continue
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            value = float(raw)
            return value / 1000.0 if value > 1e11 else value
        text = str(raw).strip()
        if text.isdigit():
            value = float(text)
            return value / 1000.0 if value > 1e11 else value
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def find_activation_link(
    reader: Any,
    *,
    application_url: str,
    company: str = "",
    recipient_hint: str = "",
    allowlisted_hosts: tuple[str, ...] = (),
    not_before: float | None = None,
) -> str:
    """Extract one recent, correlated activation URL from an allowlisted mail.

    Messages must be from an explicitly allowed sender, contain verification /
    activation evidence, and match the active employer or expected recipient.
    The link host must match the application host or explicit host allowlist.
    When ``not_before`` (epoch seconds, the recorded account-creation submit) is
    given, the Gmail query carries an ``after:`` filter, which Gmail applies on
    the server by receipt time. ``GmailSearch`` results carry no date field, so
    this filter is the freshness guarantee. A message that does carry a readable
    date is also checked client-side.
    Zero or multiple candidate links raise :class:`GmailOtpNotFound`.
    """
    from urllib.parse import urlparse

    hints = _application_hints(application_url, company)
    recipient = str(recipient_hint or "").strip().lower()
    if not hints and not recipient:
        raise GmailOtpNotFound("The active job has no safe email-matching hint.")
    query = ACTIVATION_SEARCH_QUERY
    if not_before is not None:
        query = f"{ACTIVATION_SEARCH_QUERY} after:{int(not_before - _CLOCK_SKEW_SECONDS)}"
    try:
        result = reader.search(query, 15)
        if isinstance(result, str):
            result = json.loads(result)
        if isinstance(result, dict) and isinstance(result.get("content"), str):
            result = json.loads(result["content"])
    except Exception:  # noqa: BLE001 - do not leak mail bodies
        raise GmailOtpNotFound("Gmail search failed; open the activation link manually.") from None
    if not isinstance(result, list):
        raise GmailOtpNotFound("Gmail returned no usable message list.")

    app_host = urlparse(str(application_url or "")).netloc.lower()
    links: set[str] = set()
    for message in result[:15]:
        if not isinstance(message, dict):
            continue
        sender = str(message.get("sender") or message.get("from") or "")
        if not _allowed_sender(sender, reader.allowed_senders):
            continue
        if classify_verification_message(message) not in {"email_link", "both"}:
            continue
        if not_before is not None:
            sent = _message_epoch(message)
            if sent is not None and sent < not_before - _CLOCK_SKEW_SECONDS:
                continue
        if recipient:
            recipient_metadata = " ".join(
                str(message.get(key) or "") for key in ("to", "body", "snippet")
            ).lower()
            if recipient not in recipient_metadata:
                continue
            if hints and not _message_matches_job(message, hints) and "workday" not in recipient_metadata:
                continue
        elif not _message_matches_job(message, hints):
            continue
        text = " ".join(str(message.get(key) or "") for key in ("body", "snippet"))
        for match in re.findall(r"https?://[^\s<>\"']+", text):
            host = urlparse(match).netloc.lower()
            if not host:
                continue
            explicitly_allowed = any(
                host == allowed.lower() or host.endswith("." + allowed.lower())
                for allowed in allowlisted_hosts
            )
            same_application = bool(app_host and (host == app_host or host.endswith("." + app_host)))
            if explicitly_allowed or same_application:
                links.add(match.rstrip(".,;"))
    if len(links) != 1:
        raise GmailOtpNotFound(
            "No unique activation link matched the sender, recipient, and Workday host; opening links is refused."
        )
    return next(iter(links))


def workday_apply_manually_url(application_url: str) -> str:
    """Build the Workday manual-apply URL for the same tenant and posting."""
    from urllib.parse import urlsplit, urlunsplit

    try:
        parsed = urlsplit(str(application_url or ""))
        host = (parsed.hostname or "").lower()
        if parsed.scheme.lower() != "https" or not (
            host == "myworkdayjobs.com" or host.endswith(".myworkdayjobs.com")
        ):
            return ""
        path = parsed.path.rstrip("/")
        lowered = path.lower()
        if "/apply/applymanually" in lowered:
            path = path[:lowered.index("/apply/applymanually")] + "/apply/applyManually"
        elif lowered.endswith('/apply') and '/job/' in lowered:
            path=path[:-len('/apply')]+'/apply/applyManually'
        elif "/job/" in lowered:
            path += "/apply/applyManually"
        else:
            return ""
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    except (TypeError, ValueError):
        return ""


def _allowed_sender(sender: str, allowlist: Iterable[str]) -> bool:
    address = parseaddr(str(sender or ""))[1].strip().lower()
    if not address or "@" not in address:
        return False
    domain = address.rsplit("@", 1)[1]
    for entry in allowlist:
        value = str(entry or "").strip().lower().lstrip("@")
        if not value:
            continue
        if "@" in value and address == value:
            return True
        if "@" not in value and (domain == value or domain.endswith("." + value)):
            return True
    return False


def _application_hints(application_url: str, company: str) -> set[str]:
    hints: set[str] = set()
    name = re.sub(r"[^a-z0-9]+", " ", str(company or "").lower()).strip()
    if len(name.replace(" ", "")) >= 3:
        hints.add(name)
    hostname = (urlparse(str(application_url or "")).hostname or "").lower()
    labels = [label for label in hostname.split(".") if label and label not in {"www", "jobs", "careers", "apply", "talent", "boards"}]
    for label in labels:
        if len(label) >= 4 and label not in {"greenhouse", "lever", "workday", "ashbyhq", "smartrecruiters"}:
            hints.add(label)
    return hints


def _message_matches_job(message: dict[str, Any], hints: set[str]) -> bool:
    if not hints:
        return False
    searchable = " ".join(
        str(message.get(key) or "")
        for key in ("subject", "body", "snippet", "to")
    ).lower()
    compact = re.sub(r"[^a-z0-9]+", " ", searchable)
    return any(hint in compact for hint in hints)


def _candidate_codes(text: str) -> set[str]:
    found: set[str] = set()
    for match in OTP_CONTEXT.finditer(str(text or "")):
        code = next((group for group in match.groups() if group), "").strip().upper()
        if 4 <= len(code.replace("-", "")) <= 10 and any(char.isdigit() for char in code):
            found.add(code)
    return found


def _configured_path(name: str, default: str = "") -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value or default).expanduser()


@dataclass
class GmailOtpReader:
    """A deterministic, allowlist-filtered reader around LangChain GmailSearch."""

    search: Callable[[str, int], Any]
    allowed_senders: tuple[str, ...]
    max_results: int = 20

    def find_code(self, *, application_url: str, company: str = "") -> str:
        hints = _application_hints(application_url, company)
        if not hints:
            raise GmailOtpNotFound("The active job has no safe email-matching hint.")
        try:
            result = self.search(OTP_SEARCH_QUERY, min(20, max(1, int(self.max_results))))
            if isinstance(result, str):
                result = json.loads(result)
            if isinstance(result, dict) and isinstance(result.get("content"), str):
                result = json.loads(result["content"])
        except Exception:  # noqa: BLE001 - do not leak mail bodies or tokens
            # Do not chain provider exceptions: traceback formatting can reveal
            # raw tool output (including message bodies or candidate codes).
            raise GmailOtpNotFound("Gmail search failed; enter verification manually.") from None
        if not isinstance(result, list):
            raise GmailOtpNotFound("Gmail returned no usable message list.")

        codes: set[str] = set()
        for message in result[:20]:
            if not isinstance(message, dict):
                continue
            sender = str(message.get("sender") or message.get("from") or "")
            if not _allowed_sender(sender, self.allowed_senders):
                continue
            if not _message_matches_job(message, hints):
                continue
            text = " ".join(str(message.get(key) or "") for key in ("subject", "body", "snippet"))
            codes.update(_candidate_codes(text))
        if len(codes) != 1:
             raise GmailOtpNotFound("No unique recent verification code matched the active job and sender allowlist; automatic preparation stopped.")
        return next(iter(codes))

    @classmethod
    def from_env(cls) -> "GmailOtpReader":
        client_file = _configured_path("GCE_GMAIL_CLIENT_SECRETS_FILE")
        token_file = _configured_path("GCE_GMAIL_TOKEN_FILE", str(default_operational_dir() / "gmail" / "token.json"))
        allowed = tuple(
            item.strip()
            for item in os.environ.get("GCE_GMAIL_OTP_ALLOWED_SENDERS", "").split(",")
            if item.strip()
        )
        if not allowed:
            raise RuntimeError("GCE_GMAIL_OTP_ALLOWED_SENDERS must contain approved sender addresses or domains")
        if not client_file.is_file():
            raise RuntimeError("GCE_GMAIL_CLIENT_SECRETS_FILE must point to a local Google OAuth desktop-client file")
        if not token_file.is_file():
            raise RuntimeError("Gmail is not authorized yet; run python -m src.notifications.gmail_otp auth")
        if is_synced_or_project_path(client_file) or is_synced_or_project_path(token_file):
            raise RuntimeError("Gmail OAuth files must be stored outside the repository and synced folders")

        try:
            from langchain_google_community.gmail.search import GmailSearch
            from langchain_google_community.gmail.utils import build_gmail_service, get_google_credentials
        except ImportError as exc:
            raise RuntimeError("Install the optional Gmail dependencies with pip install -e '.[gmail]'") from exc

        credentials = get_google_credentials(
            token_file=str(token_file),
            client_secrets_file=str(client_file),
            scopes=[GMAIL_READONLY_SCOPE],
        )
        service = build_gmail_service(credentials=credentials, scopes=[GMAIL_READONLY_SCOPE])
        tool = GmailSearch(api_resource=service)

        def search(query: str, max_results: int) -> Any:
            return tool.invoke({"query": query, "max_results": max_results})

        return cls(search=search, allowed_senders=allowed)


def authorize_gmail_from_env() -> Path:
    """Run the local desktop OAuth flow using read-only Gmail scope."""
    client_file = _configured_path("GCE_GMAIL_CLIENT_SECRETS_FILE")
    token_file = _configured_path("GCE_GMAIL_TOKEN_FILE", str(default_operational_dir() / "gmail" / "token.json"))
    if not client_file.is_file():
        raise RuntimeError("Set GCE_GMAIL_CLIENT_SECRETS_FILE to your downloaded OAuth desktop-client JSON file")
    if is_synced_or_project_path(client_file) or is_synced_or_project_path(token_file):
        raise RuntimeError("Gmail OAuth files must be stored outside the repository and synced folders")
    try:
        from langchain_google_community.gmail.utils import get_google_credentials
    except ImportError as exc:
        raise RuntimeError("Install the optional Gmail dependencies with pip install -e '.[gmail]'") from exc
    token_file.parent.mkdir(parents=True, exist_ok=True)
    get_google_credentials(
        token_file=str(token_file),
        client_secrets_file=str(client_file),
        scopes=[GMAIL_READONLY_SCOPE],
    )
    return token_file


def classify_verification_message(message: dict[str, Any]) -> str:
    """Classify one mail as an OTP code or a verification/activation link.

    Correlation with the active workflow happens later (sender allowlist +
    tenant hints); this inspects content shape only. Returns ``otp_code``,
    ``email_link``, ``both``, or ``neither``. Never raises.
    """
    text = " ".join(str(message.get(key) or "") for key in ("subject", "body", "snippet"))
    lower = text.lower()
    found_links = re.findall(r"https?://[^\s<>\"']+", text)
    has_code = bool(_candidate_codes(text))
    link_is_verification = any(
        marker in lower
        for marker in ("verify your email", "confirm your email", "activate your account",
                       "verify your account", "email address confirmation", "click to verify")
    ) or any(
        urlparse(link).netloc and any(
            marker in (urlparse(link).netloc + urlparse(link).path).lower()
            for marker in ("verify", "activate", "confirm")
        )
        for link in found_links
    )
    if has_code and link_is_verification:
        return "both"
    if has_code:
        return "otp_code"
    if link_is_verification:
        return "email_link"
    return "neither"


def find_verification_link(
    reader: Any,
    *,
    application_url: str,
    company: str = "",
    recipient_hint: str = "",
) -> str:
    """Return the single verification link from a message correlated with the
    active workflow against recipient, sender allowlist, and tenant hints.

    Stronger correlation than :func:`find_activation_link`: on top of sender
    + tenant-hints, the mail must address the expected recipient (when the
    operator's portal-cemail is known) and classify as email_link/both.
    Zero or multiple candidate links raise — ambiguity is never opened.
    """
    hints = _application_hints(application_url, company)
    recipient = (str(recipient_hint or "")).strip().lower().strip(".")
    if not hints and not recipient:
        raise GmailOtpNotFound("No safe correlation hints for the verification mail.")
    try:
        result = reader.search(ACTIVATION_SEARCH_QUERY, 15)
        if isinstance(result, str):
            result = json.loads(result)
        if isinstance(result, dict) and isinstance(result.get("content"), str):
            result = json.loads(result["content"])
    except Exception:  # noqa: BLE001
        raise GmailOtpNotFound("Gmail search failed; open the verification link manually.") from None
    if not isinstance(result, list):
        raise GmailOtpNotFound("Gmail returned no usable message list.")

    links: set[str] = set()
    for message in result[:15]:
        if not isinstance(message, dict):
            continue
        sender = str(message.get("sender") or message.get("from") or "")
        if not _allowed_sender(sender, reader.allowed_senders):
            continue
        if recipient:
            recipient_metadata = " ".join([str(message.get("to") or ""), str(message.get("body") or ""), str(message.get("snippet") or "")]).lower()
            if recipient and recipient not in recipient_metadata:
                continue
        if not _message_matches_job(message, hints):
            continue
        if classify_verification_message(message) == "neither":
            continue
        text = " ".join(str(message.get(key) or "") for key in ("body", "snippet"))
        for link in re.findall(r"https?://[^\s<>\"']+", text):
            links.add(link.rstrip(".,;"))
    if len(links) != 1:
        raise GmailOtpNotFound(f"No unique verification link matched the correlation; opening is refused ({len(links)} candidates).")
    return next(iter(links))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Authorize read-only Gmail OTP lookup")
    parser.add_argument("command", choices=("auth",))
    args = parser.parse_args(argv)
    if args.command == "auth":
        token_file = authorize_gmail_from_env()
        print(f"Gmail read-only authorization complete. Local token: {token_file}")
        return 0
    return 2


__all__ = [
    "ACTIVATION_SEARCH_QUERY",
    "classify_verification_message",
    "find_verification_link",
    "find_activation_link",
    "GMAIL_READONLY_SCOPE",
    "OTP_SEARCH_QUERY",
    "GmailOtpNotFound",
    "GmailOtpReader",
    "authorize_gmail_from_env",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
