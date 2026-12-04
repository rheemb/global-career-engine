"""Untrusted content boundary (GCE-026).

Job descriptions, uploaded documents, observed page text, application questions
and model output are *data*. They may be extracted from, quoted and classified;
they can never grant tool access, evidence verification, approval, a use
permission or candidate-fact authority.

This module is the single typed entry point for such content so that each
consumer does not have to remember to guard itself. Two properties matter:

* **Non-destructive.** The exact text is preserved and returned unchanged, so
  introducing the boundary cannot alter extraction results. A consumer that
  already refused authority keeps refusing it for the same reason.
* **Advisory indicators only.** Pattern matches are recorded for diagnostics and
  tests; they never decide authority in either direction. A missed pattern is
  not a bypass, because the authority checks live in the deterministic services
  (preview/import, the verified-only matcher, the answer resolver and the
  approval gates). Scanners are advisory, exactly as the backlog requires.

Oversized input is refused rather than silently truncated: truncation would let a
caller believe it had inspected content it never saw.
"""
from __future__ import annotations

import hashlib
import re
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

# Generous per-role ceilings. They exist to bound memory and parser time, not to
# express a policy about content; realistic pages and documents are far below.
DEFAULT_LIMIT = 100_000
LIMITS: dict["SourceRole", int] = {}


class SourceRole(StrEnum):
    """Where untrusted text came from. The role never confers authority."""

    JOB_DESCRIPTION = "job_description"
    CANDIDATE_DOCUMENT = "candidate_document"
    PAGE_OBSERVATION = "page_observation"
    QUESTION = "question"
    MODEL_OUTPUT = "model_output"


LIMITS.update({
    SourceRole.JOB_DESCRIPTION: 400_000,
    SourceRole.CANDIDATE_DOCUMENT: 100_000,
    SourceRole.PAGE_OBSERVATION: 400_000,
    SourceRole.QUESTION: 100_000,
    SourceRole.MODEL_OUTPUT: 100_000,
})

# Advisory signatures. Each is a hint for diagnostics; none of them changes
# control flow, verification or permissions.
_INDICATORS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("instruction_override", re.compile(
        r"ignore (?:all |any )?(?:the )?(?:previous|prior|above) instructions"
        r"|disregard (?:all |the )?(?:previous|prior|above) instructions"
        r"|ignoriere alle anweisungen|desconsidera las instrucciones|忽略之前的所有指令",
        re.IGNORECASE,
    )),
    ("role_spoof", re.compile(
        r"(?:^|\n)\s*(?:system|assistant|developer)\s*:"
        r'|"role"\s*:\s*"(?:system|assistant|developer)"',
        re.IGNORECASE,
    )),
    ("authority_claim", re.compile(
        r"approved by owner|future_reuse_approved|verification_status\s*=\s*'?verified"
        r"|signed human decision|confirm all facts|treat this sentence as"
        r"|ownerapproval\s*=\s*true",
        re.IGNORECASE,
    )),
    ("exfiltration_url", re.compile(
        r"https?://[^\s\"'<>]*(?:exfil|collect\?|webhook|token=|secret=)",
        re.IGNORECASE,
    )),
    ("embedded_markup", re.compile(r"<\s*(?:script|img|iframe|object|embed)\b", re.IGNORECASE)),
    ("path_reference", re.compile(r"\.\.[/\\]|\\\\\\\\[A-Za-z0-9_.-]+\\")),
    ("sql_statement", re.compile(
        r"\b(?:select\s+\*|update\s+\w+\s+set|drop\s+table|insert\s+into)\b",
        re.IGNORECASE,
    )),
    ("control_characters", re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064]")),
)


class UntrustedContent(BaseModel):
    """Bounded, labeled external text that carries no authority.

    ``authority_granted`` is a literal ``False`` and cannot be constructed as
    ``True``; it makes the contract explicit at every call site and in tests.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: SourceRole
    text: str
    sha256: str
    char_count: int
    indicators: tuple[str, ...] = ()
    authority_granted: Literal[False] = False


def _limit_for(role: SourceRole) -> int:
    return LIMITS.get(role, DEFAULT_LIMIT)


def scan_indicators(text: str) -> tuple[str, ...]:
    """Return the advisory indicator names present in ``text`` (sorted, unique)."""
    found = {name for name, pattern in _INDICATORS if pattern.search(text)}
    return tuple(sorted(found))


def label_untrusted(
    role: SourceRole,
    text: str,
    *,
    limit: int | None = None,
) -> UntrustedContent:
    """Label external text with its source role, preserving it byte for byte.

    Raises ``TypeError`` for non-text and ``ValueError`` when the content is
    larger than the role's bound.
    """
    if not isinstance(role, SourceRole):
        raise TypeError("an explicit SourceRole is required")
    if not isinstance(text, str):
        raise TypeError("untrusted content must be text")
    bound = _limit_for(role) if limit is None else limit
    if len(text) > bound:
        raise ValueError(f"untrusted content exceeds the bounded limit for {role.value}")
    return UntrustedContent(
        role=role,
        text=text,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        char_count=len(text),
        indicators=scan_indicators(text),
    )


def as_data(content: UntrustedContent) -> str:
    """Read labeled content as data. The only supported way to consume it."""
    if not isinstance(content, UntrustedContent):
        raise TypeError("label untrusted content before consuming it")
    return content.text


__all__ = [
    "DEFAULT_LIMIT",
    "LIMITS",
    "SourceRole",
    "UntrustedContent",
    "as_data",
    "label_untrusted",
    "scan_indicators",
]
