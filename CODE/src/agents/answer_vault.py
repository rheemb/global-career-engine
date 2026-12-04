"""Answer vault (W5, doc 04 §4.1.1) — durable, inspectable application answers.

The vault is a table of canonical-key → answer rows the operator owns:
seeded once from ``my_profile.yaml`` (``answers_seed`` + derived personal
fields) and each country agent's answer seeds (owner data wins), then kept
fresh by the ``Save as reusable answer`` flow. Every row is visible and
individually editable in Settings → Answer Vault — no silent black box.

Precedence when resolving an application answer (04 §4.1 resolution order):
the workflow's own approved human answer first, then the vault row (country
dimension first, then the profile-wide row), then approved profile answers.
Seeding never touches demographic keys (04 §4.1.3) — an operator may explicitly
opt to store an answer, reused only when the portal offers the exact choice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from src.agents.answer_resolver import DEMOGRAPHIC_KEYS, normalize_question
from src.agents.answer_policy_pack import fact_applies
from src.db.workflow_store import utc_now

VAULT_SOURCE = "vault"
COUNTRY_SEED_SOURCE = "country_seed"
PROFILE_SEED_SOURCE = "profile_seed"


class VaultError(RuntimeError):
    pass


def profile_scope_ids(conn, profile_id):
    """Principal-bound profiles cannot inherit ownerless operator/global facts."""
    identifier = str(profile_id or '')
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='passport_profile_owners'").fetchone()
    owned = exists and conn.execute('SELECT 1 FROM passport_profile_owners WHERE profile_id=?', (identifier,)).fetchone()
    return (identifier if owned else '', identifier)


@dataclass(frozen=True)
class VaultAnswer:
    canonical_key: str
    answer: str
    profile_id: str = ""
    country_code: str = ""
    source: str = ""
    source_note: str = ""
    user_approved: bool = True
    safe_for_auto_use: bool = True
    created_at: str = ""
    updated_at: str = ""


def _clean_country(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())[:4]


def _require_canonical_key(key: str) -> str:
    from src.agents.answer_resolver import CANONICAL_CATEGORIES

    normalized = str(key or "").strip().lower()
    if normalized not in CANONICAL_CATEGORIES:
        raise VaultError(f"unknown canonical key: {key}")
    return normalized


def vault_seed_rows(
    *,
    profile_id: str = "",
    country_code: str = "",
    template_answers: dict[str, str] | None = None,
    country_answers: dict[str, str] | None = None,
    identity: dict[str, Any] | None = None,
) -> list[VaultAnswer]:
    """Build seed rows from owner-authored data (04 §4.1.1).

    ``template_answers`` is the owner's ``my_profile.yaml`` ``answers_seed``;
    ``country_answers`` are the country agent's answer defaults (doc 09). The
    owner wins on conflicts. ``identity`` optionally supplies derived personal
    fields (``name`` → first/last name, ``email``, ``phone``, ``locations``,
    ``links``). Unknown or demographic keys are skipped, not stored — seeding
    never invents eligibility or touches sensitive demographics.
    """
    from src.agents.answer_resolver import CANONICAL_CATEGORIES

    rows: dict[str, VaultAnswer] = {}
    if country_answers:
        for key, value in country_answers.items():
            normalized = str(key or "").strip().lower()
            if normalized not in CANONICAL_CATEGORIES or normalized in DEMOGRAPHIC_KEYS or normalized == 'terms_receipt_acknowledgment':
                continue
            text = str(value or "").strip()
            if text:
                rows[normalized] = VaultAnswer(
                    canonical_key=normalized,
                    answer=text,
                    profile_id=str(profile_id or ""),
                    country_code=_clean_country(country_code),
                    source=COUNTRY_SEED_SOURCE,
                    source_note="country agent answer seed",
                )
    if template_answers:
        for key, value in template_answers.items():
            normalized = str(key or "").strip().lower()
            if normalized not in CANONICAL_CATEGORIES or normalized in DEMOGRAPHIC_KEYS or normalized == 'terms_receipt_acknowledgment':
                continue
            text = str(value or "").strip()
            if text:
                rows[normalized] = VaultAnswer(
                    canonical_key=normalized,
                    answer=text,
                    profile_id=str(profile_id or ""),
                    country_code=_clean_country(country_code),
                    source=PROFILE_SEED_SOURCE,
                    source_note="my_profile.yaml answers_seed",
                )
    if identity:
        email = str(identity.get("email") or "").strip()
        if email and "email" in CANONICAL_CATEGORIES:
            rows["email"] = VaultAnswer(
                canonical_key="email",
                answer=email,
                profile_id=str(profile_id or ""),
                country_code=_clean_country(country_code),
                source=PROFILE_SEED_SOURCE,
                source_note="my_profile.yaml identity.email",
            )
        phones = identity.get("phones") or []
        phone = str(phones[0] if phones else identity.get("phone") or "").strip()
        if phone and "phone" in CANONICAL_CATEGORIES:
            rows["phone"] = VaultAnswer(
                canonical_key="phone",
                answer=phone,
                profile_id=str(profile_id or ""),
                country_code=_clean_country(country_code),
                source=PROFILE_SEED_SOURCE,
                source_note="my_profile.yaml identity.phone",
            )
        # W23g: name → first/last name, as the docstring above already
        # promised — live GE form-walk stopped on `no approved answer for
        # first_name/last_name` while identity.name carried the value.
        # Whitespace split mirrors the resolver's ``profile.full_name``
        # derivation (first token / last token); owner-seeded rows win via
        # ``setdefault`` (this block runs last).
        name = str(identity.get("name") or "").strip()
        name_parts = [part for part in name.split() if part]
        if name_parts and "first_name" in CANONICAL_CATEGORIES:
            rows.setdefault(
                "first_name",
                VaultAnswer(
                    canonical_key="first_name",
                    answer=name_parts[0],
                    profile_id=str(profile_id or ""),
                    country_code=_clean_country(country_code),
                    source=PROFILE_SEED_SOURCE,
                    source_note="my_profile.yaml identity.name",
                ),
            )
        if len(name_parts) >= 2 and "last_name" in CANONICAL_CATEGORIES:
            rows.setdefault(
                "last_name",
                VaultAnswer(
                    canonical_key="last_name",
                    answer=name_parts[-1],
                    profile_id=str(profile_id or ""),
                    country_code=_clean_country(country_code),
                    source=PROFILE_SEED_SOURCE,
                    source_note="my_profile.yaml identity.name",
                ),
            )
        locations = [str(loc) for loc in (identity.get("locations") or []) if str(loc).strip()]
        if locations:
            derived: list[tuple[str, str]] = []
            if "country" in CANONICAL_CATEGORIES:
                derived.append(("country", locations[-1]))
            if "city" in CANONICAL_CATEGORIES:
                derived.append(("city", locations[0]))
            for key, value in derived:
                rows.setdefault(
                    key,
                    VaultAnswer(
                        canonical_key=key,
                        answer=value,
                        profile_id=str(profile_id or ""),
                        country_code=_clean_country(country_code),
                        source=PROFILE_SEED_SOURCE,
                        source_note="my_profile.yaml identity.locations",
                    ),
                )
        links = identity.get("links") or {}
        linkedin = str(links.get("linkedin") or "").strip()
        if linkedin and "linkedin_url" in CANONICAL_CATEGORIES:
            rows["linkedin_url"] = VaultAnswer(
                canonical_key="linkedin_url",
                answer=linkedin,
                profile_id=str(profile_id or ""),
                country_code=_clean_country(country_code),
                source=PROFILE_SEED_SOURCE,
                source_note="my_profile.yaml identity.links.linkedin",
            )
    return list(rows.values())


def save_vault_answers(store: Any, rows: list[VaultAnswer]) -> int:
    """Insert owner-approved rows; demographics require a human response."""
    from src.agents.answer_resolver import CANONICAL_CATEGORIES
    from src.workflow.answer_learning import ensure_learning_tables
    ensure_learning_tables(store)

    now = utc_now()
    written = 0
    with store.transaction() as conn:
        for row in rows:
            key = _require_canonical_key(row.canonical_key)
            if key in DEMOGRAPHIC_KEYS and (row.source != "user_response" or not row.user_approved):
                raise VaultError(f"demographic answers require an explicit human response: {key}")
            if key == 'terms_receipt_acknowledgment' and (row.source != 'user_response' or not row.user_approved):
                raise VaultError('standing receipt acknowledgment requires an explicit human response')
            answer = str(row.answer or "").strip()
            if not answer:
                raise VaultError(f"empty vault answer for {key}")
            if key not in CANONICAL_CATEGORIES:
                raise VaultError(f"unknown canonical key: {key}")
            conn.execute(
                """
                INSERT INTO answer_vault
                (canonical_key, profile_id, country_code, answer, source, source_note,
                 user_approved, safe_for_auto_use, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_key, profile_id, country_code) DO UPDATE SET
                    answer = excluded.answer,
                    source = excluded.source,
                    source_note = excluded.source_note,
                    user_approved = excluded.user_approved,
                    safe_for_auto_use = excluded.safe_for_auto_use,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    str(row.profile_id or ""),
                    _clean_country(row.country_code),
                    answer,
                    str(row.source or PROFILE_SEED_SOURCE),
                    str(row.source_note or ""),
                    int(bool(row.user_approved)),
                    int(bool(row.safe_for_auto_use)),
                    row.created_at or now,
                    now,
                ),
            )
            if row.source == 'user_response':
                # A direct owner correction/revocation invalidates learned
                # renderings of the old fact, not the append-only human history.
                conn.execute('UPDATE answer_vault_scoped SET active=0 WHERE canonical_key=? AND profile_id=? '
                             "AND (?='' OR country_code=?)",
                             (key,str(row.profile_id or ''),_clean_country(row.country_code),_clean_country(row.country_code)))
            written += 1
    return written


def vault_answers_for(
    store: Any,
    *,
    profile_id: str = "",
    country_code: str = "",
) -> dict[str, str]:
    """Precedence lookup: country vault rows first, then profile-wide rows."""
    if store is None:
        return {}
    country = _clean_country(country_code)
    with store.transaction() as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT canonical_key, answer, country_code, source, source_note FROM answer_vault "
            "WHERE user_approved = 1 AND safe_for_auto_use = 1 AND profile_id IN (?, ?) "
            "ORDER BY profile_id",
            profile_scope_ids(conn, profile_id),
        ).fetchall()]
    answers: dict[str, str] = {}
    # Profile-wide rows first, then the matching country row overrides
    # (most specific scope wins). Country rows for OTHER markets never apply.
    # Options-specific llm_batch cache rows (source_note carries options=<hash>)
    # are NOT general answers — they are only read through OptionsVaultCache.
    def _is_options_cache(row: Any) -> bool:
        return str(row.get("source") or "") == "llm_batch" or "options=" in str(row.get("source_note") or "")

    for row in rows:
        if not row["country_code"] and not _is_options_cache(row) and fact_applies(str(row["canonical_key"]), country):
            answers[str(row["canonical_key"])] = str(row["answer"])
    if country:
        for row in rows:
            if row["country_code"] == country and not _is_options_cache(row):
                answers[str(row["canonical_key"])] = str(row["answer"])
    return answers


def vault_country_answers_for(
    store: Any,
    *,
    profile_id: str = "",
    country_code: str = "",
) -> dict[str, str]:
    """Only the country-specific rows for this market (no profile-wide rows).

    The resolver uses these to let a scoped vault fact outrank an approved
    profile fact, while profile-wide vault rows only fill gaps.
    """
    country = _clean_country(country_code)
    if store is None or not country:
        return {}
    return {
        key: value
        for key, value in vault_answers_for(store, profile_id=profile_id, country_code=country).items()
        if _is_country_row(store, profile_id, key, country)
    }


def _is_country_row(store: Any, profile_id: str, key: str, country: str) -> bool:
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT 1 FROM answer_vault WHERE canonical_key = ? AND country_code = ? "
            "AND user_approved = 1 AND safe_for_auto_use = 1 AND profile_id IN (?, ?) "
            "AND source <> 'llm_batch' AND source_note NOT LIKE '%options=%' LIMIT 1",
            (key, country, *profile_scope_ids(conn, profile_id)),
        ).fetchone()
    return row is not None


def list_vault_rows(store: Any, *, profile_id: str = "", include_mirrored_scoped: bool = False) -> list[dict[str, Any]]:
    """Every vault row for the Settings → Answer Vault view (visibility rule)."""
    if store is None:
        return []
    with store.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM answer_vault WHERE profile_id IN (?, ?) ORDER BY canonical_key, country_code",
            profile_scope_ids(conn, profile_id),
        ).fetchall()
    result = [dict(row) for row in rows]
    from src.workflow.answer_learning import ensure_learning_tables
    import json
    ensure_learning_tables(store)
    with store.transaction() as conn:
        scoped = conn.execute('SELECT * FROM answer_vault_scoped WHERE active=1 AND profile_id IN (?,?)',
                              profile_scope_ids(conn, profile_id)).fetchall()
    mirrored = {(r['canonical_key'],r['profile_id'],r['country_code'],r['answer']) for r in result}
    for raw in scoped:
        row = dict(raw)
        value = json.loads(row['value_json'])
        if not include_mirrored_scoped and (row['canonical_key'],row['profile_id'],row['country_code'],value if isinstance(value,str) else '') in mirrored:
            continue
        result.append({**row,'answer':value,'source':'user_response','source_note':row['source_answer_id'],
                       'user_approved':1,'safe_for_auto_use':1,'updated_at':row['created_at']})
    return result


def learned_vault_answer_for(store: Any, key: str, question: str, **scope: Any) -> tuple[bool, dict[str, Any] | None]:
    """Scoped extension of the same vault; never flatten contextual facts."""
    from src.workflow.answer_learning import learned_answer
    return learned_answer(store,key,question,**scope)


def vault_payload(store: Any, *, profile_id: str = "") -> dict[str, Any]:
    """Settings → Answer Vault payload: rows + a dry-run seed preview."""
    from src.agents.evidence.profile_template import load_profile_template

    try:
        template = load_profile_template()
    except Exception:
        template = None
    template_answers = dict(getattr(template, "answers_seed", {}) or {})
    seed_rows = vault_seed_rows(
        profile_id=str(profile_id or ""),
        template_answers=template_answers,
        identity={
            "email": getattr(getattr(template, "identity", None), "links", {}).get("email", "") if template else "",
            "links": getattr(getattr(template, "identity", None), "links", {}) or {},
            "locations": getattr(getattr(template, "identity", None), "locations", []) or [],
        },
    )
    return {
        "ok": True,
        "rows": list_vault_rows(store, profile_id=profile_id),
        "seed_preview": {
            "count": len(seed_rows),
            "keys": sorted(row.canonical_key for row in seed_rows),
        },
        "hit_rate": vault_hit_rate(store, profile_id=profile_id),
        'reuse_policies': list_reuse_policies(store,profile_id=profile_id),
    }


def list_reuse_policies(store: Any, *, profile_id: str = '') -> list[dict[str, Any]]:
    if store is None:
        return []
    from src.workflow.answer_learning import ensure_learning_tables
    ensure_learning_tables(store)
    with store.transaction() as conn:
        rows = conn.execute("SELECT * FROM answer_reuse_policies WHERE profile_id IN ('',?) ORDER BY canonical_key,country_code,purpose",
                            (profile_id,)).fetchall()
    return [dict(row) for row in rows]


def vault_hit_rate(store: Any, *, profile_id: str = "") -> dict[str, Any]:
    """W17 (v0.5 rung 1): per-key autofill hit rates over durable question rows.

    Every recorded resolution lives in ``application_questions`` with its
    canonical key, status and answer source — across ALL applications. This
    reports, per canonical key, how often the machine could answer (vault /
    profile / cached model resolutions) vs how often a human had to: the
    number the "answered once, forever" loop is supposed to push up. Human
    answers (``user_response``) are deliberately NOT in the numerator.

    Unmapped questions (empty canonical key) are counted in the summary but
    kept out of the per-key list. Read-only and failure-tolerant: analytics
    must never break Settings (an unreachable store yields an empty report).
    """
    empty_summary = {
        "asked": 0,
        "auto_filled": 0,
        "from_user": 0,
        "outstanding": 0,
        "unmapped_asked": 0,
        "hit_rate": None,
        "keys_seen": 0,
        "vault_seeded_keys": 0,
    }
    try:
        with store.transaction() as conn:
            rows = conn.execute(
                "SELECT canonical_key, status, answer_source, COUNT(*) AS n "
                "FROM application_questions GROUP BY canonical_key, status, answer_source"
            ).fetchall()
        vault_keys = {
            str(row["canonical_key"])
            for row in list_vault_rows(store, profile_id=profile_id)
            if row.get("user_approved", 1)
        }
    except Exception:  # noqa: BLE001 - analytics must never break Settings
        return {"summary": empty_summary, "keys": []}

    asked = from_user = outstanding = unmapped = 0
    per_key: dict[str, dict[str, int]] = {}
    for row in rows:
        key = str(row["canonical_key"] or "")
        count = int(row["n"] or 0)
        status = str(row["status"] or "")
        source = str(row["answer_source"] or "")
        asked += count
        if not key:
            unmapped += count
            continue
        slot = per_key.setdefault(
            key,
            {"asked": 0, "from_vault": 0, "from_profile": 0, "from_cache": 0, "from_user": 0, "outstanding": 0, "other": 0},
        )
        slot["asked"] += count
        if status in {"needs_input", "ambiguous"}:
            slot["outstanding"] += count
            outstanding += count
        elif status == "resolved":
            if source == "answer_vault":
                slot["from_vault"] += count
            elif source == "user_response":
                slot["from_user"] += count
                from_user += count
            elif source in {"candidate_profile"} or source.startswith("profile"):
                slot["from_profile"] += count
            elif source == "llm_batch":
                slot["from_cache"] += count
            else:
                slot["other"] += count
        else:
            slot["other"] += count

    def _auto(slot: dict[str, int]) -> int:
        return slot["from_vault"] + slot["from_profile"] + slot["from_cache"]

    keys = []
    for key, slot in sorted(per_key.items(), key=lambda item: (-item[1]["asked"], item[0])):
        auto = _auto(slot)
        keys.append(
            {
                "canonical_key": key,
                **slot,
                "auto_filled": auto,
                "hit_rate": round(auto / slot["asked"], 3) if slot["asked"] else None,
                "seeded": key in vault_keys,
            }
        )
    auto_total = sum(_auto(slot) for slot in per_key.values())
    summary = {
        "asked": asked,
        "auto_filled": auto_total,
        "from_user": from_user,
        "outstanding": outstanding,
        "unmapped_asked": unmapped,
        "hit_rate": round(auto_total / asked, 3) if asked else None,
        "keys_seen": len(per_key),
        "vault_seeded_keys": len(vault_keys),
    }
    return {"summary": summary, "keys": keys}


def seed_vault_from_profile(store: Any, *, profile_id: str = "", country_code: str = "") -> dict[str, Any]:
    """The seed command's core: one owner review, durable reuse (04 §4.1.1)."""
    from src.agents.country.advisor import CountryAdvisor
    from src.agents.evidence.profile_template import load_profile_template

    template = load_profile_template()  # ProfileError when missing/malformed: fails loudly
    identity = template.identity
    identity_data = {
        "name": str(getattr(identity, "name", "") or ""),
        "email": (identity.links or {}).get("email", ""),
        "phones": [],
        "links": identity.links or {},
        "locations": identity.locations or [],
    }
    try:
        country_answers = CountryAdvisor().answer_seeds_for(country_code) if country_code else {}
    except Exception:  # noqa: BLE001 - unknown country = profile seeds only
        country_answers = {}
    rows = vault_seed_rows(
        profile_id=str(profile_id or ""),
        country_code=country_code,
        template_answers=dict(template.answers_seed),
        country_answers=country_answers,
        identity=identity_data,
    )
    written = save_vault_answers(store, rows)
    return {"ok": True, "seeded": written, "keys": sorted(row.canonical_key for row in rows)}


def normalize_vault_question(key_or_question: str) -> str:
    """Best-effort canonical key for a raw label (no confidence guarantee)."""
    from src.agents.answer_resolver import canonical_key_for_question

    key, confidence, source = canonical_key_for_question(key_or_question)
    if key and source != "ambiguous" and confidence >= 0.75:
        return key
    return normalize_question(key_or_question)


class OptionsVaultCache:
    """W6 (C4) seam: vault lookups/writes keyed (canonical_key, options_hash).

    The choice resolver caches model resolutions here so the next run over an
    identical option set takes the O(ms) vault path. Country-scoped rows are
    used when a ``country_code`` is supplied. Failures never raise.
    """

    def __init__(self, store: Any, *, profile_id: str = "", country_code: str = "") -> None:
        self._store = store
        self._profile_id = str(profile_id or "")
        self._country = _clean_country(country_code)

    def get(self, canonical_key: str, options_digest: str) -> str | None:
        try:
            with self._store.transaction() as conn:
                rows = conn.execute(
                    "SELECT answer, country_code, source_note FROM answer_vault "
                    "WHERE canonical_key = ? AND profile_id IN (?, ?) AND user_approved = 1 AND safe_for_auto_use = 1 "
                    "ORDER BY (country_code = ?) DESC, profile_id DESC",
                    (str(canonical_key), *profile_scope_ids(conn, self._profile_id), self._country),
                ).fetchall()
            for entry in rows:
                note = str(entry["source_note"] or "")
                if f"options={options_digest}" in note:
                    return str(entry["answer"])
            return None
        except Exception:  # noqa: BLE001
            return None

    def put(self, canonical_key: str, options_digest: str, answer: str) -> None:
        try:
            save_vault_answers(
                self._store,
                [
                    VaultAnswer(
                        canonical_key=str(canonical_key),
                        answer=str(answer),
                        profile_id=self._profile_id,
                        country_code=self._country,
                        source="llm_batch",
                        source_note=f"options={options_digest}",
                    )
                ],
            )
        except Exception:  # noqa: BLE001 - caching must never break resolving
            pass


__all__ = [
    "COUNTRY_SEED_SOURCE",
    "PROFILE_SEED_SOURCE",
    "VAULT_SOURCE",
    "OptionsVaultCache",
    "VaultAnswer",
    "VaultError",
    "list_vault_rows",
    "normalize_vault_question",
    "save_vault_answers",
    "seed_vault_from_profile",
    "vault_answers_for",
    "vault_payload",
    "vault_hit_rate",
    "vault_seed_rows",
]
