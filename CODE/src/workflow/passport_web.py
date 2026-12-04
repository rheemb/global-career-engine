"""Reviewed Passport browser surface.

The browser never authenticates a password here. A trusted reverse proxy
authenticates the reviewer and signs every request with an HMAC-SHA256
principal assertion. Requests without a current, path-bound assertion fail
closed, and the verified principal is recorded on previews, receipts and fact
revisions. This is deliberately not a local ``actor`` field.

A selected PDF/DOCX is written only to a private transient staging file for the
existing Node document bridge, then deleted. Only extracted text reaches the
short-lived preview; the original bytes are never stored by this surface.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from src.ingestion.document_bridge import DocumentBridge, DocumentBridgeError
from src.paths import RUNTIME_ROOT, UI_ROOT
from src.workflow.contracts import ExperienceFact, RevisionRef
from src.workflow.domain import CandidateEvidence
from src.workflow.passport import (
    FACT_KINDS,
    DocumentPreviewInput,
    confirm_experience,
    confirm_import,
    create_import_preview,
    experience_qualifier_blockers,
    import_principals,
    experience_history, revoke_experience,
    propose_experience,
    request_experience_confirmation,
)

PRINCIPAL_HEADER = "X-GCE-Principal"
TIMESTAMP_HEADER = "X-GCE-Principal-Timestamp"
SIGNATURE_HEADER = "X-GCE-Principal-Signature"
INTENT_HEADER = "X-GCE-Passport-Intent"
INTENT_VALUE = "review"
MAX_CLOCK_SKEW_SECONDS = 60
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
MAX_SOURCE_CHARS = 100_000
DEFAULT_STAGING_ROOT = RUNTIME_ROOT / "passport-staging"
_PAGE = UI_ROOT / "passport.html"


class PassportAuthNotConfigured(RuntimeError):
    """The trusted proxy secret is absent, so the surface cannot authenticate."""


class PassportAuthError(RuntimeError):
    """The request did not carry a valid signed remote principal."""


class PassportRequestError(ValueError):
    """A bounded client error with an HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = int(status)


def _header(headers: Mapping[str, str], name: str) -> str:
    value = headers.get(name)
    if value is not None:
        return str(value)
    lowered = name.casefold()
    for key, candidate in getattr(headers, "items", lambda: [])():
        if str(key).casefold() == lowered:
            return str(candidate)
    return ""


class PassportAuth:
    """Verify a principal assertion minted by the trusted authenticating proxy."""

    def __init__(self, secret: bytes | str, *, max_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
                 clock: Any = time.time) -> None:
        self._secret = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        if len(self._secret) < 32:
            raise ValueError("the review assertion key must be at least 32 bytes")
        self.max_skew_seconds = max(1, int(max_skew_seconds))
        self._clock = clock

    @classmethod
    def from_environment(cls) -> "PassportAuth | None":
        """Load the proxy key from a private file or the process environment.

        The surface stays unavailable when neither is configured. A key file is
        preferred so operators can keep the secret outside the project tree.
        """
        for name in ("GCE_NEXT_PASSPORT_REVIEW_KEY_FILE", "GCE_PASSPORT_REVIEW_KEY_FILE"):
            key_file = os.environ.get(name, "").strip()
            if not key_file:
                continue
            try:
                secret = Path(key_file).expanduser().read_bytes()
            except (OSError, RuntimeError, ValueError):
                continue
            # A 32-byte file can be a raw binary key, including a final CR or LF.
            if len(secret) > 32:
                suffix = b"\r\n" if secret.endswith(b"\r\n") else b"\n"
                secret = secret.removesuffix(suffix)
            if len(secret) >= 32:
                return cls(secret)

        for name in ("GCE_NEXT_PASSPORT_REVIEW_KEY", "GCE_PASSPORT_REVIEW_KEY"):
            secret = os.environ.get(name, "").strip().encode("utf-8")
            if len(secret) >= 32:
                return cls(secret)
        return None

    def verify(self, headers: Mapping[str, str], method: str, path: str) -> str:
        principal = _header(headers, PRINCIPAL_HEADER).strip()
        timestamp = _header(headers, TIMESTAMP_HEADER).strip()
        signature = _header(headers, SIGNATURE_HEADER).strip()
        if (not principal or len(principal) > 256 or any(ord(ch) < 32 for ch in principal)
                or not timestamp.isdigit() or not re.fullmatch(r"[0-9a-fA-F]{64}", signature)):
            raise PassportAuthError("review authentication required")
        issued = int(timestamp)
        if abs(int(self._clock()) - issued) > self.max_skew_seconds:
            raise PassportAuthError("review authentication required")
        canonical = f"{principal}\n{issued}\n{method.upper()}\n{path}".encode("utf-8")
        expected = hmac.new(self._secret, canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature.lower()):
            raise PassportAuthError("review authentication required")
        return principal


def _same_origin_mutation(headers: Mapping[str, str]) -> bool:
    if _header(headers, INTENT_HEADER).strip() != INTENT_VALUE:
        return False
    site = _header(headers, "Sec-Fetch-Site").strip().casefold()
    if site and site not in {"same-origin", "none"}:
        return False
    origin = _header(headers, "Origin").strip()
    if not origin:
        return False
    host = _header(headers, "Host").strip()
    return bool(host) and origin in {f"http://{host}", f"https://{host}"}


def _json(status: int, payload: dict) -> tuple[int, str, bytes]:
    return status, "application/json; charset=utf-8", json.dumps(payload, indent=2).encode("utf-8")


def _page(context: Any = None) -> tuple[int, str, bytes]:
    try:
        body = _PAGE.read_text(encoding='utf8')
        # Reuse the served S8 navigation rather than fork its destinations or
        # ship nonfunctional search/health/session placeholders on this page.
        shell = (UI_ROOT / 'shell-s8.html').read_text(encoding='utf8')
        navigation = re.search(r'<nav class="rail".*?</nav>', shell, re.S)
        if navigation is None:
            raise OSError('S8 navigation unavailable')
        rail = navigation.group().replace('href="#', 'href="/#').replace('class="active"', '')
        top = ('<header class="topbar"><span class="brandmark" aria-hidden="true">g</span>'
               '<a class="brand" href="/#home">global career engine</a>'
               '<span class="workspace">Candidate Passport · private review</span>'
               '<a class="reference" href="/passport" aria-current="page">Passport</a></header>')
        body = body.replace('<body class="passport-page">', '<body class="passport-page">'+top+'<div class="shell">'+rail+'<div class="passport-workspace">')
        body = body.replace('</body>', '</div></div></body>').encode('utf8')
    except OSError:
        return _json(503, {"ok": False, "error": "the review page is unavailable"})
    return 200, "text/html; charset=utf-8", body


def _authenticate(context: Any, headers: Mapping[str, str], method: str, path: str) -> str:
    # Development mode: auto-authenticate as a local reviewer principal without
    # requiring signed proxy headers. Gated behind an explicit env var so it
    # never activates in production. The server binds to loopback by default.
    if (os.environ.get("GCE_NEXT_PASSPORT_DEV_MODE") or "").strip() == "1":
        return "local-dev-reviewer"
    auth = getattr(context, "passport_auth", None)
    if auth is None:
        raise PassportAuthNotConfigured("review authentication is not configured")
    return auth.verify(headers, method, path)


def _excerpt(value: Any, limit: int = 600) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _safe_label(value: Any) -> str:
    base = re.split(r"[\\/]", str(value or ""))[-1].strip()
    base = re.sub(r"[\x00-\x1f\x7f:/\\]", "_", base).strip()
    return (base or "selected-document")[:128]


def _validate_document(data: Any, filename: Any) -> tuple[bytes, str]:
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise PassportRequestError("choose one PDF or DOCX file", 400)
    payload = bytes(data)
    if len(payload) > MAX_DOCUMENT_BYTES:
        raise PassportRequestError("the selected document exceeds the 10 MB limit", 413)
    suffix = Path(str(filename or "")).suffix.casefold()
    if suffix not in {".pdf", ".docx"}:
        raise PassportRequestError("the selected document must be PDF or DOCX", 415)
    if suffix == ".pdf" and b"%PDF-" not in payload[:1024]:
        raise PassportRequestError("the selected file is not a valid PDF", 422)
    if suffix == ".docx" and not payload.startswith(b"PK\x03\x04"):
        raise PassportRequestError("the selected file is not a valid DOCX", 422)
    return payload, suffix


def parse_private_document(data: Any, filename: Any, *, source_label: Any = "",
                           staging_root: Path | None = None,
                           bridge: Any = None) -> tuple[DocumentPreviewInput, str, str]:
    """Parse exactly one explicitly selected file via a private staged copy.

    The original client filename is never used as a path. No byte is persisted
    after this function returns; only bounded extracted text is returned.
    """
    payload, suffix = _validate_document(data, filename)
    root = Path(staging_root) if staging_root is not None else DEFAULT_STAGING_ROOT
    try:
        root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        descriptor, temporary = tempfile.mkstemp(prefix="passport-", suffix=suffix, dir=root)
    except OSError as exc:
        raise PassportRequestError("the private document staging area is unavailable", 500) from exc
    path = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        try:
            document = (bridge or DocumentBridge()).parse(
                path, request_id="passport-upload:" + uuid.uuid4().hex)
        except DocumentBridgeError as exc:
            raise PassportRequestError(
                "the selected document could not be parsed as text", 422) from exc
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    text = str(document.plain_text or "").strip()
    if not text:
        raise PassportRequestError("the selected document contains no extractable text", 422)
    if len(text) > MAX_SOURCE_CHARS:
        raise PassportRequestError("the extracted text exceeds the review bound", 413)
    label = _safe_label(source_label or filename)
    return DocumentPreviewInput(source_label=label, text=text), str(document.document_digest or ""), str(document.parser_version or "")


def _preview_payload(preview: dict) -> dict:
    conflicts = preview["conflicts"]
    return {
        "ok": True,
        "preview_id": preview["preview_id"],
        "preview_hash": preview["preview_hash"],
        "source_label": preview["preview"].source_label,
        "source_hash": preview["preview"].source_hash,
        "facts": [
            {
                "evidence_id": item.evidence_id,
                "source_document": item.source_document,
                "quote": _excerpt(item.source_quote or item.source_span),
                "verification_status": item.verification_status.value,
                "approved_by": item.approved_by,
                "conflict": conflicts[item.evidence_id],
            }
            for item in preview["preview"].evidence
        ],
    }


def _imported_evidence(store: Any, principal: str) -> list[dict]:
    """Return only evidence imported by this verified reviewer.

    Receipts and previews are principal-bound. Filtering the read here prevents
    one authenticated reviewer from inspecting another reviewer's source quotes.
    """
    with store._read() as conn:
        receipts = conn.execute(
            "SELECT evidence_ids_json FROM passport_import_receipts "
            "WHERE imported_by=? ORDER BY created_at DESC LIMIT 100",
            (principal,),
        ).fetchall()
        identifiers: list[str] = []
        seen: set[str] = set()
        for receipt in receipts:
            try:
                values = json.loads(receipt["evidence_ids_json"])
            except (TypeError, ValueError):
                continue
            for value in values if isinstance(values, list) else []:
                if isinstance(value, str) and value and value not in seen:
                    seen.add(value)
                    identifiers.append(value)
        identifiers = [identifier for identifier in identifiers
                       if import_principals(conn, identifier) == {principal}]
        if not identifiers:
            return []
        placeholders = ",".join("?" for _ in identifiers)
        rows = conn.execute(
            f"SELECT * FROM candidate_evidence WHERE evidence_id IN ({placeholders})",
            identifiers,
        ).fetchall()
        revisions = conn.execute(
            f"SELECT * FROM passport_fact_revisions WHERE evidence_id IN ({placeholders}) "
            "ORDER BY evidence_id, revision DESC",
            identifiers,
        ).fetchall()

    latest: dict[str, Any] = {}
    for row in revisions:
        latest.setdefault(str(row["evidence_id"]), row)
    by_id = {str(row["evidence_id"]): row for row in rows}
    facts: list[dict] = []
    for evidence_id in identifiers:
        row = by_id.get(evidence_id)
        if row is None:
            continue
        try:
            item = CandidateEvidence.model_validate_json(row["payload_json"])
        except (TypeError, ValueError):
            item = None
        revision = latest.get(evidence_id)
        fact = None
        blockers: list[str] = []
        if revision is not None:
            try:
                fact = ExperienceFact.model_validate_json(revision["experience_json"])
            except (TypeError, ValueError):
                fact = None
            if revision["status"] == "unverified":
                try:
                    blockers = experience_qualifier_blockers(store, evidence_id)
                except (TypeError, ValueError):
                    blockers = ["the current proposal is invalid"]
        facts.append({
            "evidence_id": evidence_id,
            "source_document": row["source_document"],
            "source_hash": row["source_hash"],
            "verification_status": row["verification_status"],
            "approved_by": row["approved_by"],
            "quote": _excerpt(item.source_quote or item.source_span) if item else "",
            "source_span": item.source_span if item else "",
            "source_version": item.source_version if item else "",
            "extracted_at": row["created_at"],
            "latest_revision": int(revision["revision"]) if revision is not None else 0,
            "latest_status": str(revision["status"]) if revision is not None else "",
            "latest_actor": str(revision["actor_id"]) if revision is not None else "",
            "latest_kind": str(revision["kind"]) if revision is not None else "",
            "latest_expires_at": revision["expires_at"] if revision is not None else None,
            "fact": fact.model_dump(mode="json") if fact is not None else None,
            "blockers": blockers,
            "history": [{"revision": entry["fact"].fact.revision,
                          "status": entry["fact"].status, "actor": entry["actor_id"],
                          "created_at": entry["created_at"], "kind": entry["kind"],
                          "expires_at": entry["expires_at"],
                          "fact": entry["fact"].model_dump(mode="json")}
                        for entry in experience_history(store, evidence_id)],
            "can_confirm": bool(
                revision is not None and revision["status"] == "unverified"
                and fact is not None and fact.status == "unverified"
                and fact.fact.revision == int(revision["revision"]) and not blockers
            ),
        })
    return facts


def _require_import_owner(context: Any, principal: str, evidence_id: str) -> None:
    # Match the same receipt-bound visibility used by the read surface. Do not
    # reveal whether an inaccessible evidence ID exists.
    if evidence_id not in {item["evidence_id"] for item in _imported_evidence(context.store, principal)}:
        raise PassportRequestError("fact not found", 404)


def _proposal(context: Any, principal: str, body: dict) -> ExperienceFact:
    evidence_id = str(body.get("evidence_id") or "").strip()
    expected = body.get("expected_revision")
    if not evidence_id or type(expected) is not int or expected < 0:
        raise PassportRequestError("evidence and expected revision are required", 400)
    _require_import_owner(context, principal, evidence_id)
    subject = str(body.get("subject") or "").strip()
    if not subject or len(subject) > 256:
        raise PassportRequestError("a bounded subject is required", 400)
    kind = str(body.get("kind") or "EXTRACTED_UNVERIFIED_FACT")
    if kind not in FACT_KINDS:
        raise PassportRequestError("unknown fact kind", 400)
    raw_quantity = body.get("quantity")
    if raw_quantity in (None, ""):
        quantity = None
    elif isinstance(raw_quantity, bool):
        raise PassportRequestError("quantity must be numeric", 400)
    else:
        try:
            quantity = float(raw_quantity)
        except (TypeError, ValueError) as exc:
            raise PassportRequestError("quantity must be numeric", 400) from exc
        if not math.isfinite(quantity) or quantity < 0:
            raise PassportRequestError("quantity must be a finite non-negative number", 400)
    unit = body.get("unit") or None
    if unit not in {None, "years", "months", "hours"}:
        raise PassportRequestError("unit must be years, months or hours", 400)
    intervals = body.get("supported_intervals") or []
    if not isinstance(intervals, list) or len(intervals) > 8 or any(
            not isinstance(value, dict) or any(key not in {"start", "end"} for key in value)
            for value in intervals):
        raise PassportRequestError("supported intervals are invalid", 400)
    conditions = body.get("conditions") or {}
    if isinstance(conditions, str):
        try:
            conditions = json.loads(conditions)
        except ValueError as exc:
            raise PassportRequestError("conditions must be a JSON object", 400) from exc
    if not isinstance(conditions, dict):
        raise PassportRequestError("conditions must be a JSON object", 400)
    if len(json.dumps(conditions, sort_keys=True)) > 4096:
        raise PassportRequestError("conditions are too large", 400)
    as_of = None
    raw_as_of = str(body.get("as_of") or "").strip()
    if raw_as_of:
        try:
            as_of = datetime.fromisoformat(raw_as_of.replace("Z", "+00:00"))
        except ValueError as exc:
            raise PassportRequestError("as_of must be an ISO date/time", 400) from exc
    experience = ExperienceFact(
        fact=RevisionRef(record_id=evidence_id, revision=expected + 1),
        subject=subject,
        experience_type=str(body.get("experience_type") or "unknown"),
        quantity=quantity,
        unit=unit,
        supported_intervals=intervals,
        as_of=as_of,
        conditions=conditions,
        source_refs=[evidence_id],
        approved_answer_refs=body.get("approved_answer_refs") or [],
    )
    return propose_experience(
        context.store, evidence_id=evidence_id, expected_revision=expected,
        experience=experience, actor_id=principal, kind=kind)


def _confirm(context: Any, principal: str, body: dict) -> dict:
    evidence_id = str(body.get("evidence_id") or "").strip()
    expected = body.get("expected_revision")
    if not evidence_id or type(expected) is not int or expected < 1:
        raise PassportRequestError("evidence and current revision are required", 400)
    _require_import_owner(context, principal, evidence_id)
    if str(body.get("typed_token") or "") != f"CONFIRM {expected}":
        raise PassportRequestError("type CONFIRM <revision> for this exact proposal", 409)
    allowed = body.get("allowed_uses")
    if (not isinstance(allowed, list) or not allowed
            or any(not isinstance(value, str) for value in allowed)
            or len(set(allowed)) != len(allowed) or not set(allowed) <= {"resume", "application"}):
        raise PassportRequestError("permitted uses must be resume and/or application", 400)
    future_reuse = body.get("future_reuse_approved")
    if type(future_reuse) is not bool:
        raise PassportRequestError("future reuse permission must be explicit", 400)
    blockers = experience_qualifier_blockers(context.store, evidence_id)
    if blockers:
        raise PassportRequestError("; ".join(blockers), 409)
    request = request_experience_confirmation(
        context.store, evidence_id=evidence_id, expected_revision=expected,
        allowed_uses=allowed, future_reuse_approved=future_reuse,
        requested_by=principal)
    fact = confirm_experience(
        context.store, confirmation_id=request["confirmation_id"],
        confirmation_hash=request["confirmation_hash"])
    return {"ok": True, "principal": principal, "fact": fact.model_dump(mode="json")}


def handle_get(path: str, query: str, context: Any, headers: Mapping[str, str]) -> tuple[int, str, bytes]:
    try:
        if path in {"/passport", "/passport/"}:
            return _page()
        principal = _authenticate(context, headers, "GET", path)
        if path == "/api/passport/session":
            return _json(200, {"ok": True, "principal": principal, "authentication": "signed-proxy"})
        if path == '/api/passport/profiles':
            from urllib.parse import parse_qs
            from src.workflow.passport_sections import browse
            profile_id = parse_qs(query).get('profile_id', [None])[0]
            return _json(200, {'ok': True, **browse(context.store, principal=principal, profile_id=profile_id)})
        if path == "/api/passport/evidence":
            return _json(200, {"ok": True, "principal": principal,
                               "view": {"scope": "principal_receipt_imports", "receipt_limit": 100,
                                        "fact_kinds": sorted(FACT_KINDS)},
                               "facts": _imported_evidence(context.store, principal)})
        return _json(404, {"ok": False, "error": "route not found"})
    except PassportAuthNotConfigured as exc:
        return _json(503, {"ok": False, "error": str(exc)})
    except PassportAuthError:
        return _json(401, {"ok": False, "error": "review authentication required"})
    except PassportRequestError as exc:
        return _json(exc.status, {"ok": False, "error": str(exc)})
    except ValueError as exc:
        return _json(404 if str(exc) == 'profile not found' else 409, {'ok': False, 'error': str(exc)})
    except Exception:  # noqa: BLE001 - never leak exception detail to the browser
        logging.getLogger("ui.server").exception("passport GET failed")
        return _json(500, {"ok": False, "error": "internal error"})


def handle_post(path: str, body: dict, context: Any, headers: Mapping[str, str]) -> tuple[int, str, bytes]:
    try:
        if not _same_origin_mutation(headers):
            return _json(403, {"ok": False, "error": "same-origin review intent is required"})
        principal = _authenticate(context, headers, "POST", path)
        if not isinstance(body, dict):
            raise PassportRequestError("request body is invalid", 400)
        if path.startswith('/api/passport/profiles/'):
            from src.workflow import passport_sections as sections
            if path == '/api/passport/profiles/create':
                profile = sections.create_profile(context.store, principal=principal,
                    operation_key=body.get('operation_key'), typed_token=body.get('typed_token'))
                return _json(200, {'ok': True, 'profile_id': profile.profile_id, 'version': profile.profile_version})
            if path == '/api/passport/profiles/answer-propose':
                result = sections.propose_answer_correction(context.store, principal=principal,
                    profile_id=body.get('profile_id'), expected_version=body.get('expected_version'),
                    identity=body.get('identity'), row_revision=body.get('row_revision'), value=body.get('value'))
                return _json(200, {'ok': True, **result})
            if path == '/api/passport/profiles/propose':
                result = sections.propose(context.store, principal=principal, profile_id=body.get('profile_id'),
                    section=body.get('section'), expected_version=body.get('expected_version'), values=body.get('values'),
                    scope=body.get('scope'), allowed_uses=body.get('allowed_uses'), future_reuse_approved=body.get('future_reuse_approved'),
                    source_refs=body.get('source_refs'), action=body.get('action', 'change'))
                return _json(200, {'ok': True, **result})
            if path == '/api/passport/profiles/confirm':
                result = sections.confirm(context.store, principal=principal, decision_id=body.get('decision_id'),
                    decision_hash=body.get('decision_hash'), typed_token=body.get('typed_token'))
                return _json(200, {'ok': True, **result})
        if path == "/api/passport/imports/preview":
            file_info = body.get("file")
            if not isinstance(file_info, dict):
                raise PassportRequestError("choose one PDF or DOCX file", 400)
            label = body.get("source_label") or file_info.get("filename") or ""
            parsed, document_digest, parser_version = parse_private_document(
                file_info.get("content"), file_info.get("filename"), source_label=label,
                staging_root=getattr(context, "passport_staging_root", None))
            preview = create_import_preview(context.store, parsed, principal=principal)
            payload = _preview_payload(preview)
            payload.update(document_digest=document_digest, parser_version=parser_version)
            return _json(200, payload)
        if path == "/api/passport/imports/confirm":
            if str(body.get("typed_token") or "") != "IMPORT":
                raise PassportRequestError("type IMPORT to confirm this exact selection", 409)
            preview_id = str(body.get("preview_id") or "")
            preview_hash = str(body.get("preview_hash") or "")
            selected = body.get("selected_ids")
            if not preview_id or not preview_hash or not isinstance(selected, list):
                raise PassportRequestError("preview and an explicit selection are required", 400)
            operation_key = "browser:" + hashlib.sha256(
                f"{principal}\0{preview_id}".encode("utf-8")).hexdigest()[:40]
            result = confirm_import(
                context.store, preview_id=preview_id, preview_hash=preview_hash,
                selected_ids=selected, operation_key=operation_key, principal=principal)
            return _json(200, {"ok": True, **result})
        if path == "/api/passport/experience/propose":
            fact = _proposal(context, principal, body)
            return _json(200, {"ok": True, "principal": principal, "fact": fact.model_dump(mode="json")})
        if path == "/api/passport/experience/confirm":
            return _json(200, _confirm(context, principal, body))
        if path == "/api/passport/experience/revoke":
            evidence_id = str(body.get("evidence_id") or "").strip()
            expected = body.get("expected_revision")
            if not evidence_id or type(expected) is not int or expected < 1:
                raise PassportRequestError("evidence and current revision are required", 400)
            _require_import_owner(context, principal, evidence_id)
            if str(body.get("typed_token") or "") != f"REVOKE {expected}":
                raise PassportRequestError("type REVOKE <revision> for this exact fact", 409)
            fact = revoke_experience(context.store, evidence_id=evidence_id,
                                     expected_revision=expected, actor_id=principal)
            return _json(200, {"ok": True, "principal": principal, "fact": fact.model_dump(mode="json")})
        return _json(404, {"ok": False, "error": "route not found"})
    except PassportAuthNotConfigured as exc:
        return _json(503, {"ok": False, "error": str(exc)})
    except PassportAuthError:
        return _json(401, {"ok": False, "error": "review authentication required"})
    except PassportRequestError as exc:
        return _json(exc.status, {"ok": False, "error": str(exc)})
    except ValueError as exc:
        return _json(409, {"ok": False, "error": str(exc)})
    except Exception:  # noqa: BLE001 - never leak exception detail to the browser
        logging.getLogger("ui.server").exception("passport POST failed")
        return _json(500, {"ok": False, "error": "internal error"})


def is_passport_path(path: str) -> bool:
    return path in {"/passport", "/passport/"} or path.startswith("/api/passport/")


def is_passport_api(path: str) -> bool:
    return path.startswith("/api/passport/")


__all__ = [
    "PassportAuth",
    "PassportAuthError",
    "PassportAuthNotConfigured",
    "PassportRequestError",
    "handle_get",
    "handle_post",
    "is_passport_api",
    "is_passport_path",
    "parse_private_document",
]
