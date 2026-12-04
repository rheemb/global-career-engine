from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from src.agents import agent_prompts, llm

FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "name": ("name", "full_name", "contact_name"),
    "email": ("email", "email_address", "mail"),
    "title": ("title", "job_title", "role"),
    "company": ("company", "company_name", "organization"),
    "linkedin": ("linkedin", "linkedin_url", "profile"),
    "country": ("country", "location"),
}


@dataclass(frozen=True)
class Contact:
    name: str = ""
    email: str = ""
    title: str = ""
    company: str = ""
    linkedin: str = ""
    country: str = ""
    confidence: str = "unknown"


class ContactAgent:
    """Manual contact intake (CSV) with optional LLM enrichment."""

    def __init__(self, model=None) -> None:
        self.model = model

    def ingest_csv(self, path: str | Path) -> list[Contact]:
        rows = self._read_csv(Path(path))
        contacts: list[Contact] = []
        for row in rows:
            if not any(str(value).strip() for value in row.values()):
                continue
            contacts.append(self._normalize(row))
        return contacts

    def candidates_from_csv(self, path: str | Path, *, workflow_id: str = ""):
        """Phase 13: return cited :class:`~layoff_pilot.contact_research.ContactCandidate`s.

        Additive adapter; the legacy :meth:`ingest_csv` remains unchanged.
        """
        from src.agents.contact_research import contacts_from_csv

        return contacts_from_csv(path, workflow_id=workflow_id, source_type="manual_csv")

    def enrich(self, contact: Contact, context: str = "") -> Contact:
        if self.model is None:
            return contact
        prompt = self._enrich_prompt(contact, context)
        try:
            text = self._invoke_model(prompt).strip()
        except Exception:
            return contact
        return self._merge_enrichment(contact, text)

    def _read_csv(self, path: Path) -> list[dict[str, str]]:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]

    def _normalize(self, row: dict[str, str]) -> Contact:
        def pick(names: tuple[str, ...]) -> str:
            for name in names:
                for key, value in row.items():
                    if key.strip().lower() == name and str(value).strip():
                        return str(value).strip()
            return ""

        email = pick(FIELD_ALIASES["email"])
        return Contact(
            name=pick(FIELD_ALIASES["name"]),
            email=email,
            title=pick(FIELD_ALIASES["title"]),
            company=pick(FIELD_ALIASES["company"]),
            linkedin=pick(FIELD_ALIASES["linkedin"]),
            country=pick(FIELD_ALIASES["country"]),
            confidence="high" if email else "low",
        )

    def _enrich_prompt(self, contact: Contact, context: str) -> str:
        return agent_prompts.contact_enrich_user(
            name=contact.name,
            company=contact.company,
            title=contact.title,
            context=context,
        )

    def _invoke_model(self, prompt: str) -> str:
        return llm.invoke_text(self.model, prompt)

    def _merge_enrichment(self, contact: Contact, text: str) -> Contact:
        if not text:
            return contact
        company = contact.company
        title = contact.title
        for chunk in text.split("|"):
            chunk = chunk.strip()
            if chunk.lower().startswith("company:") and not company:
                company = chunk.split(":", 1)[1].strip()
            elif chunk.lower().startswith("title:") and not title:
                title = chunk.split(":", 1)[1].strip()
        if not company and not title and len(text) <= 120:
            if not title:
                title = text
        return Contact(
            name=contact.name,
            email=contact.email,
            title=title,
            company=company,
            linkedin=contact.linkedin,
            country=contact.country,
            confidence=contact.confidence,
        )
