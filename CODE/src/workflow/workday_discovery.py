"""Workday tenant discovery, registry, and adaptive workflow router (stage G4/G5).

One module, three independently testable sections:

1. **Observation models** — ``TenantFlowFacts`` / ``TenantProfile``: typed,
   explicit-state records (required/optional/offered_after_submission/
   not_observed/unknown/blocked). An unobserved feature is never treated as
   absent. No credentials, OTP values, tokens, or cookies are ever recorded.
2. **Registry** — durable persistence via ``WorkflowStore`` using the
   ``workday_tenants`` migration-015 tables, keyed by
   :func:`src.workflow.apply_session.tenant_key` (the canonical
   Workday host identity; non-Workday shared hosts retain the first-path-segment key). Freshness: a stored profile is
   reused only while it stays ``discover``ed and fresh; any host/behavior
   drift downgrades the profile to ``changed`` and forces re-discovery.
3. **Discovery service** — reads REAL evidence through the same browser
   bridge the preparation service builds (no separate automation stack):
   page URL/redirect state, headings/buttons, wall shape, blockers. The
   guest-wizard walk reuses the classifier + wall handlers already proven
   live on Material/Priceline. CAPTCHA / MFA / unsupported SSO → honest
   ``blocked`` + human review, never circumvented.
4. **Router** — the adaptive decision: given a profile + current page
   facts, choose the next stage (discover / create_account / sign_in /
   guest_apply / needs_human). Account creation, email verification,
   profile completion, application fill, and submission stay distinct
   stages; submission remains authorization-gated downstream.

Design boundary: the router never drives the browser itself — it only
returns typed decisions the preparation service acts on, so every routing
decision is inspectable and auditable from the tenant tables.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Literal
from urllib.parse import urlparse

FlowState = Literal["required", "optional", "offered_after_submission", "not_observed", "unknown", "blocked"]
VerificationMethod = Literal["otp_code", "email_link", "both", "not_observed", "unknown"]
Confidence = Literal["low", "medium", "high"]
ProfileStatus = Literal["needs_discovery", "discovered", "changed", "needs_human"]

#: A stored profile older than this is re-verified before reuse (§5 freshness).
FRESH_DAYS = 30


def canonical_tenant_key(url: str) -> str:
    """Canonical portal identity — reuses apply_session.tenant_key semantics."""
    from src.workflow.apply_session import tenant_key

    key = tenant_key(url)
    if key:
        return key
    host = (urlparse(str(url or "")).netloc or "").lower()
    return host


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 1. Observation models
# ---------------------------------------------------------------------------

@dataclass
class TenantFlowFacts:
    """What one discovery pass observed about ONE tenant's flow."""

    tenant_key: str
    employer_name: str = ""
    account_flow: FlowState = "unknown"
    guest_apply: FlowState = "not_observed"
    email_verification: FlowState = "not_observed"
    verification_method: VerificationMethod = "not_observed"
    resume_autofill: FlowState = "not_observed"
    sso_options: tuple[str, ...] = ()
    captcha_present: FlowState = "not_observed"
    evidence: tuple[str, ...] = ()
    page_path: str = ""
    blocked_reason: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "TenantFlowFacts":
        data = json.loads(str(raw or "{}"))
        data["sso_options"] = tuple(data.get("sso_options") or ())
        data["evidence"] = tuple(data.get("evidence") or ())
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)

    def conflicts(self, other: "TenantFlowFacts") -> bool:
        """True when two observations disagree on a decided (>not_observed) fact."""
        decided = {k: v for k, v in asdict(self).items() if v not in ("not_observed", "") and not k.endswith(("_key", "_reason", "evidence", "page_path", "_name"))}
        decided_other = {k: v for k, v in asdict(other).items() if v not in ("not_observed", "") and not k.endswith(("_key", "_reason", "evidence", "page_path", "_name"))}
        shared = set(decided) & set(decided_other)
        return any(str(decided[k]).lower() != str(decided_other[k]).lower() for k in shared if k != "sso_options")


@dataclass
class TenantProfile:
    tenant_key: str
    employer_name: str = ""
    account_flow: FlowState = "unknown"
    guest_apply: FlowState = "not_observed"
    email_verification: FlowState = "not_observed"
    verification_method: VerificationMethod = "not_observed"
    resume_autofill: FlowState = "not_observed"
    sso_options: tuple[str, ...] = ()
    captcha_present: FlowState = "not_observed"
    confidence: Confidence = "low"
    status: ProfileStatus = "needs_discovery"
    evidence: tuple[str, ...] = ()
    last_success_workflow: str = ""
    last_error: str = ""
    needs_human: bool = False
    first_observed_at: str = ""
    last_verified_at: str = ""
    registered_at: str = ""

    @classmethod
    def from_facts(cls, facts: TenantFlowFacts, *, confidence: Confidence = "medium") -> "TenantProfile":
        return cls(
            tenant_key=facts.tenant_key,
            employer_name=facts.employer_name,
            account_flow=facts.account_flow,
            guest_apply=facts.guest_apply,
            email_verification=facts.email_verification,
            verification_method=facts.verification_method,
            resume_autofill=facts.resume_autofill,
            sso_options=facts.sso_options,
            captcha_present=facts.captcha_present,
            confidence=confidence,
            status="discovered",
            evidence=facts.evidence,
            last_verified_at=_utcnow(),
            first_observed_at=_utcnow(),
            needs_human=bool(facts.blocked_reason),
        )

    def is_fresh(self, *, now: datetime | None = None) -> bool:
        if self.status not in ("discovered",):
            return False
        stamp = str(self.last_verified_at or "")
        if not stamp:
            return False
        try:
            observed = datetime.fromisoformat(stamp)
        except ValueError:
            return False
        now = now or datetime.now(timezone.utc)
        return (now - observed) <= timedelta(days=FRESH_DAYS)


# ---------------------------------------------------------------------------
# 2. Registry (durably persisted through WorkflowStore)
# ---------------------------------------------------------------------------

class WorkdayTenantRegistry:
    """Load/merge/detect-drift tenant profiles in the workflow DB."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def get(self, tenant_key: str) -> TenantProfile | None:
        try:
            row = self._read_one(tenant_key)
        except Exception:  # noqa: BLE001 - a missing table is an empty registry
            return None
        if row is None:
            return None
        return TenantProfile(
            tenant_key=str(row.get("tenant_key") or ""),
            employer_name=str(row.get("employer_name") or ""),
            account_flow=str(row.get("account_flow") or "unknown"),
            guest_apply=str(row.get("guest_apply") or "not_observed"),
            email_verification=str(row.get("email_verification") or "not_observed"),
            verification_method=str(row.get("verification_method") or "not_observed"),
            resume_autofill=str(row.get("resume_autofill") or "not_observed"),
            sso_options=tuple(s for s in str(row.get("sso_options") or "").split(",") if s),
            captcha_present=str(row.get("captcha_present") or "not_observed"),
            confidence=str(row.get("confidence") or "low"),
            status=str(row.get("status") or "needs_discovery"),
            evidence=tuple(json.loads(row.get("occupation_json") or "[]")),
            last_success_workflow=str(row.get("last_success_workflow") or ""),
            last_error=str(row.get("last_error") or ""),
            needs_human=bool(row.get("needs_human") or 0),
            first_observed_at=str(row.get("first_observed_at") or ""),
            last_verified_at=str(row.get("last_verified_at") or ""),
            registered_at=str(row.get("registered_at") or ""),
        )

    def save(self, profile: TenantProfile, *, workflow_id: str = "") -> None:
        facts = TenantFlowFacts(
            tenant_key=profile.tenant_key,
            employer_name=profile.employer_name,
            account_flow=profile.account_flow,
            guest_apply=profile.guest_apply,
            email_verification=profile.email_verification,
            verification_method=profile.verification_method,
            resume_autofill=profile.resume_autofill,
            sso_options=profile.sso_options,
            captcha_present=profile.captcha_present,
            evidence=profile.evidence,
        )
        self._upsert(profile, facts)
        if workflow_id:
            self.record_observation(profile.tenant_key, facts, workflow_id=workflow_id)

    def record_observation(self, tenant_key: str, facts: TenantFlowFacts, *, workflow_id: str = "") -> None:
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO workday_tenant_observations"
                " (observation_id, tenant_key, workflow_id, observed_at, facts_json, reviewer)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (f"obs_{uuid.uuid4().hex[:20]}", tenant_key, workflow_id, _utcnow(), facts.to_json(), ""),
            )

    def recent_observations(self, tenant_key: str, limit: int = 20) -> list[TenantFlowFacts]:
        try:
            with self.store._read() as conn:
                rows = conn.execute(
                    "SELECT facts_json FROM workday_tenant_observations"
                    " WHERE tenant_key = ? ORDER BY observed_at DESC LIMIT ?",
                    (tenant_key, int(limit)),
                ).fetchall()
        except Exception:  # noqa: BLE001 - no table yet → empty history
            return []
        return [TenantFlowFacts.from_json(r["facts_json"]) for r in rows]

    def mark_changed(self, tenant_key: str, reason: str, *, workflow_id: str = "") -> None:
        """Portal drifted from the stored profile — force re-discovery."""
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE workday_tenants SET status = 'changed', last_error = ?, needs_human = 0,"
                " last_verified_at = ? WHERE tenant_key = ?",
                (reason[:300], _utcnow(), tenant_key),
            )
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO workday_tenant_observations"
                " (observation_id, tenant_key, workflow_id, observed_at, facts_json, reviewer)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (f"obs_{uuid.uuid4().hex[:20]}", tenant_key, workflow_id, _utcnow(),
                 json.dumps({"changed_reason": reason[:300]}), ""),
            )

    def note_success(self, tenant_key: str, workflow_id: str, *, registered: bool = False) -> None:
        with self.store.transaction() as conn:
            if registered:
                conn.execute(
                    "UPDATE workday_tenants SET last_success_workflow = ?, registered_at = ?,"
                    " last_verified_at = ? WHERE tenant_key = ?",
                    (workflow_id, _utcnow(), _utcnow(), tenant_key),
                )
            else:
                conn.execute(
                    "UPDATE workday_tenants SET last_success_workflow = ?, last_verified_at = ?"
                    " WHERE tenant_key = ?",
                    (workflow_id, _utcnow(), tenant_key),
                )

    # -- internal SQL -------------------------------------------------------

    def _read_one(self, tenant_key: str) -> dict[str, Any] | None:
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT * FROM workday_tenants WHERE tenant_key = ?", (tenant_key,)
            ).fetchone()
        return dict(row) if row is not None else None

    def _upsert(self, profile: TenantProfile, facts: TenantFlowFacts) -> None:
        existing = self._read_one(profile.tenant_key)
        now = _utcnow()
        with self.store.transaction() as conn:
            if existing is None:
                conn.execute(
                    "INSERT INTO workday_tenants"
                    " (tenant_key, employer_name, account_flow, account_site, guest_apply,"
                    "  email_verification, verification_method, resume_autofill, sso_options,"
                    "  captcha_present, confidence, status, occupation_json,"
                    "  last_success_workflow, last_error, needs_human,"
                    "  first_observed_at, last_verified_at, registered_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        profile.tenant_key, profile.employer_name, profile.account_flow,
                        profile.account_flow, profile.guest_apply, profile.email_verification,
                        profile.verification_method, profile.resume_autofill,
                        ",".join(profile.sso_options), profile.captcha_present,
                        profile.confidence, profile.status,
                        json.dumps(list(profile.evidence), ensure_ascii=False),
                        profile.last_success_workflow, profile.last_error,
                        1 if profile.needs_human else 0,
                        profile.first_observed_at or now, profile.last_verified_at or now,
                        profile.registered_at or "",
                    ),
                )
            else:
                conn.execute(
                    "UPDATE workday_tenants SET"
                    "  employer_name = CASE WHEN ? = '' THEN employer_name ELSE ? END,"
                    "  account_flow = ?, guest_apply = ?, email_verification = ?,"
                    "  verification_method = ?, resume_autofill = ?, sso_options = ?,"
                    "  captcha_present = ?, confidence = ?, status = ?, occupation_json = ?,"
                    "  last_error = CASE WHEN ? = '' THEN last_error ELSE ? END,"
                    "  needs_human = ?, last_verified_at = ?,"
                    "  first_observed_at = CASE WHEN first_observed_at = '' THEN ? ELSE first_observed_at END,"
                    "  registered_at = CASE WHEN ? = '' THEN registered_at ELSE ? END"
                    " WHERE tenant_key = ?",
                    (
                        profile.employer_name, profile.employer_name,
                        profile.account_flow, profile.guest_apply, profile.email_verification,
                        profile.verification_method, profile.resume_autofill,
                        ",".join(profile.sso_options), profile.captcha_present,
                        profile.confidence, profile.status,
                        json.dumps(list(profile.evidence), ensure_ascii=False),
                        profile.last_error, profile.last_error,
                        1 if profile.needs_human else 0, profile.last_verified_at or now,
                        profile.first_observed_at or now,
                        profile.registered_at, profile.registered_at,
                        profile.tenant_key,
                    ),
                )


# ---------------------------------------------------------------------------
# 3. Discovery service (evidence-based; same bridge as preparation)
# ---------------------------------------------------------------------------

_CAPTCHA_MARKERS = ("captcha", "recaptcha", "hcaptcha", "i am not a robot", "verify you are human", "press & hold", "cf-challenge")
_SSO_HINTS = ("sign in with", "continue with", "single sign-on", " okta", "workday sso")


class WorkdayPortalDiscovery:
    """Observe one tenant's career-site flow through an existing BrowserBridge.

    The observer reads page facts only. It may NAVIGATE the guest wizard (the
    apply modal choice click is the same bounded, resumable action the apply
    router already takes) but never fills wall forms or submits anything —
    account creation decisions belong to the router + human policy, not to
    discovery. Anything ambiguous is recorded as ``unknown`` / ``needs_human``.
    """

    def __init__(self, bridge: Any, *, max_waits: int = 3) -> None:
        self.bridge = bridge
        self._max_waits = int(max_waits)

    def observe(self, apply_url: str, *, workflow_id: str = "") -> TenantFlowFacts:
        from src.agents.ats_flow import (
            WORKDAY_CREATE_BUTTON_MARKERS,
            WORKDAY_SIGNIN_BUTTON_MARKERS,
            classify_workday_page,
        )

        opened = self.bridge.open(apply_url)
        facts = TenantFlowFacts(
            tenant_key=canonical_tenant_key(apply_url),
            page_path=_path_of(str(opened.get("url") or apply_url)),
        )
        evidence: list[str] = [f"opened {facts.page_path}"]
        # Bounded hydration loop: cold SPAs render chrome first (live-proven).
        for wait_i in range(self._max_waits):
            state = self.bridge.page_state()
            fields = self.bridge.list_fields()
            visible = [f for f in fields if getattr(f, "visible", True) and not getattr(f, "disabled", False)]
            flow_page = classify_workday_page(state, fields)
            button_labels = [str(b or "").lower() for b in (getattr(state, "buttons", None) or [])]
            all_text = " ".join([*evidence, *button_labels, *(getattr(state, "headings", None) or [])]).lower()

            if any(marker in all_text for marker in _CAPTCHA_MARKERS):
                facts.captcha_present = "yes"
                facts.blocked_reason = "captcha challenge observed during discovery"
                facts.account_flow = "blocked"
                evidence.append("captcha on career site")
                break
            sso = tuple(
                label for label in button_labels
                for hint in _SSO_HINTS
                if hint in label
            )
            if sso:
                facts.sso_options = tuple(dict.fromkeys((*facts.sso_options, *(
                    _clean_sso_label(b) for b in (getattr(state, "buttons", None) or [])
                    if any(h in str(b or "").lower() for h in _SSO_HINTS)
                ))))
            has_apply = any(b in ("apply", "apply now", "apply for this job") for b in button_labels)
            has_password = any(str(getattr(f, "input_type", "") or "").lower() == "password" for f in visible)
            email_fields = [
                f for f in visible
                if "email" in " ".join([str(getattr(f, "label", "") or ""), str(getattr(f, "name", "") or "")]).lower()
                and str(getattr(f, "control", "")) in {"textbox", "combobox"}
            ]
            if flow_page.value == "create_account" or (has_password and any("create" in b for b in button_labels)):
                facts.account_flow = "required"
                facts.account_site = "create"
                evidence.append("create-account wall with password field observed")
                break
            if has_apply and not has_password and not email_fields:
                # Guest-modal present — click resume-default choice exactly as the
                # router does, then observe what the wizard demands next.
                choice = self._guest_choice(state)
                if choice:
                    evidence.append(f"guest apply modal: chose {choice!r}")
                    self.bridge.click(label=choice, allow_entry_apply=True)
                    from src.agents.application_browser import BrowserToolError  # noqa: F401
                    try:
                        self.bridge.wait_for_change(str(getattr(state, "fingerprint", "") or ""))
                    except Exception:  # noqa: BLE001
                        pass
                    continue
            if flow_page.value == "sign_in" and has_password and email_fields:
                facts.account_flow = "required"
                facts.account_site = "signin"
                evidence.append("sign-in wall with password field observed")
                break
            if any("apply with" in b or "autofill" in b for b in button_labels) and not has_password:
                # Apply-choice modal seen WITHOUT credentials = the tenant offers
                # a guest/autofill path. Record it; the choice itself is left to
                # the router-controlled apply walk (never clicked here).
                facts.account_flow = facts.account_flow if facts.account_flow in ("optional", "required") else "optional"
                facts.guest_apply = "optional"
                evidence.append("apply-choice modal observed (no credentials required to enter)")
                flow_page = None
            if flow_page is not None and flow_page.value == "form":
                facts.account_flow = "optional"
                facts.account_site = "guest"
                facts.guest_apply = "optional"
                evidence.append("guest wizard form reachable without credentials")
                break
            if flow_page is not None and (flow_page.value == "otp_wait" or "verification" in all_text):
                facts.email_verification = "required"
                evidence.append("verification prompt observed")
                codeish = any(
                    str(getattr(f, "control", "")) in {"textbox"} and
                    any(m in " ".join([str(getattr(f, "label", "") or "")]).lower()
                        for m in ("verification", "code", "one-time", "security code"))
                    for f in visible
                )
                facts.verification_method = "otp_code" if codeish else "email_link"
                break
            # Nothing decided — wait once more (bounded) for hydration.
            try:
                self.bridge.wait_for_change(str(getattr(state, "fingerprint", "") or ""))
            except Exception:  # noqa: BLE001
                pass
        else:
            pass
        if facts.account_flow == "unknown":
            facts.evidence = tuple(evidence)
            facts.blocked_reason = facts.blocked_reason or "flow not recognizable from observed pages"
        else:
            facts.evidence = tuple(evidence)
        return facts

    # -- internals -----------------------------------------------------------

    def _guest_choice(self, state: Any) -> str:
        labels = [str(b or "") for b in (getattr(state, "buttons", None) or [])]
        for label in labels:
            text = " ".join(str(label or "").lower().split())
            if not text:
                continue
            if "apply manually" in text:
                continue
            if "apply with" in text or "upload" in text and "resume" in text or "autofill" in text:
                return label
        return ""


def _path_of(url: str) -> str:
    try:
        return (urlparse(url).path or "/")[:120]
    except Exception:  # noqa: BLE001
        return "/"


def _clean_sso_label(label: str) -> str:
    return " ".join(str(label or "").split())[:80]


# ---------------------------------------------------------------------------
# 4. Adaptive workflow router
# ---------------------------------------------------------------------------

RouterAction = Literal[
    "discover",
    "guest_apply",
    "sign_in",
    "create_account",
    "needs_human",
    "blocked",
]


@dataclass
class RouterDecision:
    action: RouterAction
    tenant_key: str
    reason: str
    profile_status: ProfileStatus
    evidence: tuple[str, ...] = ()


class WorkdayWorkflowRouter:
    """Select the next application stage from the tenant profile + page facts.

    Purely decisional — no browser interaction, so every decision can be
    unit-tested against synthetic profile/page combinations and replayed
    from the registry for auditing.
    """

    def __init__(self, registry: WorkdayTenantRegistry) -> None:
        self.registry = registry

    def decide(
        self,
        apply_url: str,
        *,
        page_facts: TenantFlowFacts | None = None,
        allow_registration: bool = True,
        allow_guest: bool = True,
    ) -> RouterDecision:
        tenant_key = canonical_tenant_key(apply_url)
        stored = self.registry.get(tenant_key)
        facts = page_facts or TenantFlowFacts(tenant_key=tenant_key)

        if stored is None or not stored.last_verified_at:
            return RouterDecision("discover", tenant_key,
                                  "no stored tenant profile; discovery required", "needs_discovery")
        if not stored.is_fresh() or stored.status in ("changed", "needs_discovery"):
            return RouterDecision("discover", tenant_key,
                                  f"stored profile stale or changed (status={stored.status})", stored.status)
        if stored.needs_human or stored.captcha_present == "yes" or facts.captcha_present == "yes":
            return RouterDecision("needs_human", tenant_key,
                                  stored.last_error or "captcha/human-only challenge on record", stored.status,
                                  stored.evidence)

        page_says = _page_says_account(flow_page=facts.page_path, facts=facts)
        # A live sign-in wall outranks stored knowledge: the tenant may gate
        # at a different point than the last walk observed.
        if page_says == "signin":
            if allow_registration and stored.account_flow in ("required", "unknown", "not_observed"):
                # Credentials live only in the operator file via the G16 chain;
                # the wall handler owns the fill or the honest stop.
                return RouterDecision("sign_in", tenant_key,
                                      "in-flow sign-in wall observed; credentials come from the operator file",
                                      stored.status)
            return RouterDecision("needs_human", tenant_key,
                                  "sign-in required but registration not permitted by policy", stored.status)
        if page_says == "create":
            if not allow_registration:
                return RouterDecision("needs_human", tenant_key,
                                      "account creation required but not permitted by policy", stored.status)
            return RouterDecision("create_account", tenant_key,
                                  "create-account wall observed; registration is the current stage", stored.status)
        if page_says == "verification":
            return RouterDecision("guest_apply", tenant_key,
                                  "verification stage observed (OTP/link handling downstream)", stored.status)

        # Staged plan from stored knowledge:
        flow = (stored.account_flow or "unknown").lower()
        if flow == "required":
            if _guest_wizard_seen(facts) and allow_guest and stored.guest_apply == "optional":
                return RouterDecision("guest_apply", tenant_key,
                                      "tenant requires an account only at submission; guest wizard allowed",
                                      stored.status)
            return RouterDecision("sign_in", tenant_key,
                                  "account required before application (observed)", stored.status,
                                  stored.evidence)
        if flow == "offered_after_submission":
            return RouterDecision("guest_apply", tenant_key,
                                  "account offered after submission; complete application first", stored.status)
        if flow == "optional":
            if allow_guest:
                return RouterDecision("guest_apply", tenant_key,
                                      "guest application available and permitted", stored.status)
            return RouterDecision("sign_in", tenant_key,
                                  "guest disabled by policy; sign-in requested", stored.status)
        return RouterDecision("discover", tenant_key,
                              f"stored flow state unactionable ({flow!r})", stored.status)


def _page_says_account(*, flow_page: Any, facts: TenantFlowFacts) -> str:
    shape = getattr(flow_page, "value", "") if flow_page is not None else ""
    path = (facts.page_path or "").lower()
    if shape in ("sign_in",):
        return "signin"
    if shape in ("create_account",):
        return "create"
    if shape in ("otp_wait",):
        return "verification"
    return ""


def _guest_wizard_seen(facts: TenantFlowFacts) -> bool:
    return any("wizard" in e or "guest" in e for e in facts.evidence)


__all__ = [
    "FRESH_DAYS",
    "RouterDecision",
    "TenantFlowFacts",
    "TenantProfile",
    "WorkdayPortalDiscovery",
    "WorkdayTenantRegistry",
    "WorkdayWorkflowRouter",
    "canonical_tenant_key",
]
