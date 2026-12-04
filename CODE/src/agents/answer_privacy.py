"""Private projections shared by model context and diagnostics (S1).

Private human storage/display does not use this policy. Only enumerated career
facts may become drafting evidence; unknown answer categories fail closed.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import re
from typing import Any

_SAFE_ANSWERS = frozenset({
    "years_python", "years_sql", "years_data_analysis", "years_data_engineering",
})
_PRIVATE: ContextVar[tuple[str, ...]] = ContextVar("gce_private_answers", default=())
_SAFE_CONTEXT = ContextVar("gce_safe_career_context", default=False)
_REDACTED = "[REDACTED]"
_KEY = re.compile(
    r"password|secret|token|authorization|salary|sponsor|citizen|ethnic|gender|"
    r"disab|veteran|consent|signature|criminal|government|email|phone|address|birth",
    re.IGNORECASE,
)
_PRIVATE_KEYS = frozenset({
    "full_name", "first_name", "last_name", "preferred_name", "emails", "phones",
    "locations", "approved_application_answers", "answers_seed", "answer_value_json",
})
_EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")
_SECRET = re.compile(r"sk-[A-Za-z0-9]{16,}|Bearer\s+\S{16,}")


def _safe_answer(key: str, value: Any) -> bool:
    # Tenure is numeric evidence, not an arbitrary approved prose escape hatch.
    return key in _SAFE_ANSWERS and bool(re.fullmatch(r"\d{1,2}(?:\.\d)?", str(value)))


def private_values(profile: Any) -> tuple[str, ...]:
    values: list[str] = []
    for key in ("full_name", "emails", "phones", "locations"):
        value = getattr(profile, key, None)
        if isinstance(value, (list, tuple)):
            values.extend(str(item) for item in value if item)
        elif value:
            values.append(str(value))
    for key, value in dict(getattr(profile, "approved_application_answers", {}) or {}).items():
        if value is not None and not _safe_answer(key, value):
            values.append(str(value))
    return tuple(sorted(set(values), key=len, reverse=True))


def sanitize(value: Any, *, private: tuple[str, ...] = ()) -> Any:
    """Remove known private values, structured sensitive keys and obvious secrets."""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            name = str(key)
            secret = (name.casefold() in _PRIVATE_KEYS
                      or (_KEY.search(name) and not name.endswith("_tokens")))
            cleaned[sanitize(name, private=private)] = (
                _REDACTED if secret else sanitize(item, private=private)
            )
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize(item, private=private) for item in value]
    if isinstance(value, str):
        for item in (*_PRIVATE.get(), *private):
            if item:
                pattern = re.escape(item)
                if len(item) < 4:
                    pattern = r"(?<!\w)" + pattern + r"(?!\w)"
                value = re.sub(pattern, _REDACTED, value, flags=re.IGNORECASE)
        return _SECRET.sub(_REDACTED, _EMAIL.sub(_REDACTED, value))
    return value


@contextmanager
def career_scope(profile: Any):
    """Bind only for this call; never share private values across workers."""
    token = _PRIVATE.set(private_values(profile))
    safe = _SAFE_CONTEXT.set(True)
    try:
        yield
    finally:
        _SAFE_CONTEXT.reset(safe)
        _PRIVATE.reset(token)


def private_profile_context(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with career_scope(self.profile):
            return method(self, *args, **kwargs)
    return wrapped


def diagnostic_text(value: Any) -> str:
    # Opaque untrusted text cannot be made safe using regular expressions alone.
    # Full text is available only in an explicitly projected career context.
    return str(sanitize(value)) if _SAFE_CONTEXT.get() else _REDACTED


def safe_answer_items(profile: Any) -> list[tuple[str, str]]:
    return [
        (key, value)
        for key, value in dict(getattr(profile, "approved_application_answers", {}) or {}).items()
        if _safe_answer(key, value)
    ]


def private_draft_category(question: str, canonical_key: str = "") -> bool:
    """Private decisions are resolved by authority, never by career drafting."""
    from src.agents.answer_resolver import (
        canonical_key_for_question, _is_signature_text, normalize_question,
        CANONICAL_CATEGORIES, SENSITIVE_KEYS,
    )

    mapped, _, source = canonical_key_for_question(question)
    key = canonical_key or mapped
    return (source in {"purpose_consent", "sensitive_scope"}
            or _is_signature_text(normalize_question(question))
            or key in SENSITIVE_KEYS
            or CANONICAL_CATEGORIES.get(key, ("", ""))[0] == "personal")
