"""Account-access routing for Workday tenants (no browser, no I/O).

``decide_route`` maps what is known about an account and what the page shows to
exactly one route. Rules that matter most:

* A creation that was submitted but has no recorded outcome blocks every
  further auth action (``STOP_UNCERTAIN``).
* A confirmed account is signed into, never registered again.
* Registration needs local authorization. ``registration_knowledge`` folds that
  authorization into the knowledge state, so ``REGISTER`` always means
  "authorized and not blocked by an existing or uncertain account".

The driver and the browser agent both call ``registration_knowledge`` and
``decide_route`` before any Create Account submit.
"""
from __future__ import annotations

from enum import Enum


class AccountKnowledge(str, Enum):
    UNKNOWN = "unknown"
    OPERATOR_REPORTS_NO_ACCOUNT = "no_account"
    OPERATOR_REPORTS_EXISTING = "existing"
    REGISTRATION_AUTHORIZED = "registration_authorized"
    ACCOUNT_CONFIRMED = "account_confirmed"
    VERIFICATION_PENDING = "verification_pending"
    CREATION_OUTCOME_UNKNOWN = "creation_outcome_unknown"


class Route(str, Enum):
    CHECKPOINT = "checkpoint"
    WAIT = "wait"
    VERIFY = "verify"
    SIGN_IN = "sign_in"
    SELECT_SIGN_IN = "select_sign_in"
    OPEN_REGISTRATION = "open_registration"
    REGISTER = "register"
    TAKEOVER = "takeover"
    STOP_NEEDS_PERMISSION = "stop_needs_permission"
    STOP_OPERATOR_CORRECTION = "stop_operator_correction"
    STOP_LOCKED = "stop_locked"
    STOP_UNCERTAIN = "stop_uncertain"
    STOP_UNKNOWN = "stop_unknown"


_AUTH_PAGES = frozenset(
    {"sign_in", "create_account", "account_not_found", "account_exists", "verification", "wrong_password", "locked"}
)
_EXISTING_ACCOUNT = frozenset({AccountKnowledge.OPERATOR_REPORTS_EXISTING, AccountKnowledge.ACCOUNT_CONFIRMED})
_REGISTRATION_OK = frozenset({AccountKnowledge.OPERATOR_REPORTS_NO_ACCOUNT, AccountKnowledge.REGISTRATION_AUTHORIZED})


def account_tenant_identity(tenant: str) -> str:
    """Workday accounts are host-owned; locale/career-route aliases are not new accounts."""
    key = str(tenant or '').strip().casefold()
    host = key.split('::', 1)[0]
    return host if host.endswith('.myworkdayjobs.com') else key


def decide_route(knowledge: AccountKnowledge, observed: str) -> Route:
    """Return the single route for the observed page under the known account state."""
    if observed == "application":
        return Route.CHECKPOINT
    if observed == "loading":
        return Route.WAIT
    if observed == "captcha":
        return Route.TAKEOVER
    if observed == "locked":
        return Route.STOP_LOCKED

    if knowledge is AccountKnowledge.CREATION_OUTCOME_UNKNOWN and observed in _AUTH_PAGES:
        return Route.STOP_UNCERTAIN

    if observed == "verification":
        return Route.VERIFY
    if observed == "wrong_password":
        return Route.STOP_OPERATOR_CORRECTION
    if observed == "account_exists":
        return Route.SIGN_IN

    if observed == "account_not_found":
        if knowledge in _EXISTING_ACCOUNT:
            return Route.STOP_OPERATOR_CORRECTION
        if knowledge in _REGISTRATION_OK:
            return Route.REGISTER
        return Route.STOP_NEEDS_PERMISSION

    if observed == "sign_in":
        if knowledge is AccountKnowledge.OPERATOR_REPORTS_NO_ACCOUNT:
            return Route.OPEN_REGISTRATION
        return Route.SIGN_IN

    if observed == "create_account":
        if knowledge in _EXISTING_ACCOUNT:
            return Route.SELECT_SIGN_IN
        if knowledge in _REGISTRATION_OK:
            return Route.REGISTER
        if knowledge is AccountKnowledge.VERIFICATION_PENDING:
            return Route.VERIFY
        return Route.STOP_NEEDS_PERMISSION

    return Route.STOP_UNKNOWN


def registration_knowledge(*, authorized: bool, log_state: str) -> AccountKnowledge:
    """Fold the attempt-log state and local authorization into one knowledge state.

    ``log_state`` is ``"missing"`` (no log configured), or the value from
    ``AttemptLog.status``: ``"fresh"``, ``"uncertain"`` or ``"confirmed"``.
    """
    if log_state == "uncertain":
        return AccountKnowledge.CREATION_OUTCOME_UNKNOWN
    if log_state == "confirmed":
        return AccountKnowledge.ACCOUNT_CONFIRMED
    if log_state == "missing" or not authorized:
        return AccountKnowledge.UNKNOWN
    return AccountKnowledge.REGISTRATION_AUTHORIZED


def registration_refusal(route: Route, *, log_missing: bool) -> str:
    """Operator-facing reason a creation is refused, or '' when the route is REGISTER."""
    if route is Route.REGISTER:
        return ""
    if log_missing:
        return "no account-attempt log configured; account creation refused"
    if route is Route.STOP_UNCERTAIN:
        return "a previous creation is uncertain; operator must verify before retrying"
    if route is Route.SELECT_SIGN_IN:
        return "account already created for this tenant; sign in instead of creating"
    if route is Route.STOP_NEEDS_PERMISSION:
        return "account creation is not authorized in the local portal credentials"
    return f"account route {route.value} does not allow creation"
