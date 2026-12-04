"""Account-only Workday run: sign in or create the account, verify, then save the session.

Usage: python scripts/create_workday_account.py <workday job URL> [--credentials <file>] [--headed] [--wait-minutes N]

Steps (all deterministic code, no AI screenshot guidance):
1. Sign-in attempt with the local credentials through the engine's answer chain.
2. If the account does not exist yet, click Create Account on the sign-in page and
   submit the local email and password.
3. Poll Gmail for the verification (activation) link and open it.
4. Sign in again and save the session once the account reaches My Information.

The run never fills or submits an application form. Credentials and cookies are
never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.paths import load_project_env  # noqa: E402

load_project_env()

from src.agents.application_browser import ApplicationBrowserAgent  # noqa: E402
from src.workflow.application_preparation import _EmptyAnswerProvider, _OtpAwareAnswerProvider  # noqa: E402
from src.workflow.account_access import decide_route, registration_knowledge, registration_refusal  # noqa: E402
from src.workflow.account_attempts import AttemptLog, default_attempt_log  # noqa: E402
from src.workflow.apply_session import load_storage_state, persist_storage_state, tenant_key  # noqa: E402
from src.workflow.browser_bridge import BrowserBridge, StdioTransport  # noqa: E402
from src.workflow.workday_duplicate import my_applications_url  # noqa: E402

from src.paths import RUNTIME_ROOT
DEFAULT_CREDENTIALS = RUNTIME_ROOT / "config" / "portal_credentials.json"
COMPANY = "pax8"
VERIFICATION_SENT_MARKERS = ("check your email", "activation link", "verification email", "activate your account")


class _CreationBlocked(RuntimeError):
    """Raised before any click when the attempt log forbids another account creation."""


def _load_credentials(path: pathlib.Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("credentials file must contain a JSON object")
    return {str(k).strip().lower(): str(v) for k, v in data.items() if str(k).strip()}


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _otp_reader():
    if str(os.environ.get("GCE_GMAIL_OTP_ENABLED", "")).strip().lower() not in {"1", "true", "yes"}:
        return None
    from src.notifications.gmail_otp import GmailOtpReader

    return GmailOtpReader.from_env()


def _wait_for_password_pair(bridge, timeout_s: float):
    """Poll the visible fields until two password inputs appear (or the time runs out)."""
    deadline = time.monotonic() + timeout_s
    while True:
        fields = bridge.list_fields()
        password_fields = [f for f in fields if f.visible and str(f.input_type or "").lower() == "password"]
        if len(password_fields) >= 2 or time.monotonic() >= deadline:
            return fields, password_fields
        time.sleep(1.0)


def _create_account_on_signin_page(bridge, credentials: dict[str, str], on_submit=None) -> str:
    """Click Create Account on the sign-in page and submit the local email/password.

    ``on_submit`` runs immediately before the final submit click so the attempt is
    durable before the server can act on it. Returns the page text after submission
    (bounded), or '' when the form was not found.
    """
    # The Create Account form is a dialog on the applyManually page, so it may already
    # be open. Only click the link when the password pair is not visible yet, and poll
    # for the dialog to hydrate instead of sleeping for a fixed time.
    fields, password_fields = _wait_for_password_pair(bridge, timeout_s=10.0)
    if len(password_fields) < 2:
        bridge.click(label="Create Account", exact=True)
        fields, password_fields = _wait_for_password_pair(bridge, timeout_s=10.0)
    if len(password_fields) < 2:
        shown = [f"{f.label or f.name or '?'}:{f.input_type or f.control}" for f in fields if f.visible][:12]
        buttons = list(bridge.page_state().buttons)[:10]
        raise RuntimeError(
            f"Create Account form did not show a password and verify-password pair at "
            f"{str(bridge.current_url() or '').split('?', 1)[0]}; visible fields={shown}; buttons={buttons}"
        )
    # Each entry can re-render the dialog, so field IDs are re-read before every answer.
    def _label(fld) -> str:
        return _norm(" ".join([fld.label, fld.group_label or "", fld.name or ""]))

    def _answer_first(predicate, value: str) -> None:
        current = bridge.list_fields()
        target = next((f for f in current if f.visible and predicate(f)), None)
        if target is None:
            raise RuntimeError("Create Account field not found on the dialog")
        bridge.answer_field(target.field_id, value)

    def _is_verify(fld) -> bool:
        return any(word in _label(fld) for word in ("verify", "confirm", "repeat"))

    _answer_first(lambda f: "email" in _label(f) and f.control == "textbox", credentials["email"])
    _answer_first(lambda f: str(f.input_type or "").lower() == "password" and not _is_verify(f), credentials["password"])
    _answer_first(lambda f: str(f.input_type or "").lower() == "password" and _is_verify(f), credentials["password"])
    before = bridge.page_state().fingerprint
    if on_submit is not None:
        on_submit()
    bridge.click(label="Create Account", exact=True)
    try:
        bridge.wait_for_change(before, timeout_ms=15000)
    except Exception:  # noqa: BLE001 - a timeout is read from the page text below
        pass
    return str(bridge.page_text() or "")


def _create_step(bridge, credentials: dict[str, str], attempt_log: AttemptLog, tenant: str) -> str:
    """Run the create step only when the attempt log allows it, and record the outcome.

    The submit is recorded before the click. A submit with no recorded outcome stays
    uncertain and blocks every later creation for the tenant (no automatic retry).
    """
    authorized = str(credentials.get("allow_account_creation", "")).strip().lower() == "true"
    knowledge = registration_knowledge(authorized=authorized, log_state=attempt_log.status(tenant))
    refusal = registration_refusal(decide_route(knowledge, "create_account"), log_missing=False)
    if refusal:
        raise _CreationBlocked(refusal)
    text = _create_account_on_signin_page(
        bridge,
        credentials,
        on_submit=lambda: attempt_log.record(tenant, "create_submitted"),
    )
    if any(marker in " ".join(text.lower().split()) for marker in VERIFICATION_SENT_MARKERS):
        attempt_log.record(tenant, "create_confirmed")
    return text


class _CapturingBridge:
    """Forwards to the real bridge; runs the direct create step before closing if asked."""

    def __init__(
        self,
        inner,
        *,
        create_credentials: dict[str, str] | None = None,
        attempt_log: AttemptLog | None = None,
        tenant: str = "",
    ) -> None:
        self._inner = inner
        self._create_credentials = create_credentials
        self._attempt_log = attempt_log
        self._tenant = tenant
        self.last_text = ""
        self.last_url = ""
        self.create_text = ""
        self.create_error = ""

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def close(self):
        try:
            self.last_url = str(self._inner.current_url() or "")
            self.last_text = str(self._inner.page_text() or "")
            url = self.last_url.lower()
            if self._create_credentials and ("/login" in url or "/applymanually" in url):
                if self._attempt_log is None:
                    raise _CreationBlocked("no attempt log configured; creation refused")
                self.create_text = _create_step(self._inner, self._create_credentials, self._attempt_log, self._tenant)
        except Exception as exc:  # noqa: BLE001 - reported below; never blocks closing
            self.create_error = f"{type(exc).__name__}: {str(exc)[:240]}"
        return self._inner.close()


def _run_agent(url: str, credentials: dict[str, str], *, headed: bool, create: bool):
    real = BrowserBridge(StdioTransport(env={"GCE_BROWSER_HEADLESS": "false"})) if headed else BrowserBridge()
    tenant = tenant_key(url)
    bridge = _CapturingBridge(
        real,
        create_credentials=credentials if create else None,
        attempt_log=default_attempt_log(),
        tenant=tenant,
    )
    company = COMPANY
    provider = _OtpAwareAnswerProvider(
        _EmptyAnswerProvider(),
        _otp_reader(),
        application_url=url,
        company=company,
        portal_credentials=credentials,
    )
    agent = ApplicationBrowserAgent(
        bridge,
        provider,
        account_only=True,
        storage_state=load_storage_state(my_applications_url(url)),
        attempt_log=default_attempt_log(),
        attempt_tenant=tenant,
    )
    return agent.prepare(url), bridge


def _wait_for_activation_link(url: str, email: str, minutes: float) -> str:
    from src.notifications.gmail_otp import GmailOtpNotFound, find_activation_link

    from src.workflow.apply_session import tenant_key

    reader = _otp_reader()
    if reader is None:
        raise RuntimeError("Gmail OTP reader is not enabled (GCE_GMAIL_OTP_ENABLED)")
    # Fail closed: without a recorded creation submit, no mail can be dated against it.
    not_before = default_attempt_log().last_event_time(tenant_key(url), "create_submitted")
    if not_before is None:
        raise RuntimeError("no account-creation submit is recorded for this tenant; activation mail cannot be correlated")
    deadline = time.monotonic() + minutes * 60
    while True:
        try:
            return find_activation_link(
                reader, application_url=url, company=COMPANY, recipient_hint=email, not_before=not_before,
            )
        except GmailOtpNotFound:
            if time.monotonic() >= deadline:
                raise
            time.sleep(20)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--credentials", default=str(DEFAULT_CREDENTIALS))
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--wait-minutes", type=float, default=6.0)
    args = parser.parse_args(argv)

    if not my_applications_url(args.url):
        print("not a Workday job URL", file=sys.stderr)
        return 2
    credentials_path = pathlib.Path(args.credentials)
    if not credentials_path.is_file():
        print(f"credentials file not found: {credentials_path}", file=sys.stderr)
        return 2
    credentials = _load_credentials(credentials_path)
    if str(credentials.get("allow_account_creation", "")).lower() != "true":
        print("credentials file does not allow account creation", file=sys.stderr)
        return 2

    # Step 1-2: sign in; create the account by direct code if sign-in shows none.
    # The Create Account dialog lives on the manual-apply page, so start there.
    apply_url = args.url.rstrip("/")
    if not apply_url.lower().endswith("/apply/applymanually"):
        apply_url += "/apply/applyManually"
    result, bridge = _run_agent(apply_url, credentials, headed=args.headed, create=True)
    print(f"step1 status: {result.status} blocker: {getattr(result, 'blocker', '') or '-'}")
    print(f"step1 reason: {result.reason}")
    print(f"step1 last_url: {bridge.last_url.split('?', 1)[0]}")
    created_text = " ".join(bridge.create_text.split())
    if bridge.create_error:
        print(f"step2 create error: {bridge.create_error}")
    if bridge.create_text:
        print(f"step2 create_page_text_tail: {created_text[-700:]}")

    # Step 3: wait for the verification link, then open it.
    if bridge.create_text:
        try:
            link = _wait_for_activation_link(args.url, credentials.get("email", ""), args.wait_minutes)
        except Exception as exc:  # noqa: BLE001 - reported, not hidden
            print(f"step3 activation link: not found ({type(exc).__name__}: {str(exc)[:160]})")
            return 1
        print("step3 activation link found; opening it")
        opener = BrowserBridge()
        try:
            opener.open(link)
        finally:
            opener.close()

    # Step 4: sign in again; save the session only when My Information is reached.
    result, bridge = _run_agent(apply_url, credentials, headed=args.headed, create=False)
    print(f"step4 status: {result.status} blocker: {getattr(result, 'blocker', '') or '-'}")
    print(f"step4 reason: {result.reason}")
    last_text = " ".join(bridge.last_text.split())
    print(f"step4 last_text: {last_text[:600]}")
    if getattr(result, "storage_state", None) and getattr(result, "blocker", "") == "ACCOUNT_READY":
        saved = persist_storage_state(my_applications_url(args.url), result.storage_state)
        print("session saved" if saved else "session not saved (persistence disabled or write failed)")
        return 0 if saved else 1
    print("no session saved: the account step did not reach My Information")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
