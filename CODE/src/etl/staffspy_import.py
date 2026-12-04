"""Import StaffSpy CSV exports into the manual contact workspace."""

import csv
import hashlib
import re
from pathlib import Path

from src.etl.models import ContactRecord, ContactSourceRecord, RecordStatus


def import_staffspy_csv(path: str | Path, default_company: str = "", default_country: str = "") -> list[ContactRecord]:
    resolved = Path(path)
    with open(resolved, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        return [
            _contact_from_staffspy_row(row, resolved, default_company, default_country)
            for row in reader
            if _has_staffspy_contact(row, default_company)
        ]


def _contact_from_staffspy_row(
    row: dict[str, str],
    source_path: Path,
    default_company: str,
    default_country: str,
) -> ContactRecord:
    company_name = _value(row, "company", "company_name") or default_company
    name = _value(row, "name") or " ".join(part for part in [_value(row, "first_name"), _value(row, "last_name")] if part).strip()
    title = _value(row, "position", "title", "role")
    linkedin_url = _value(row, "profile_link", "linkedin_url", "linkedin")
    potential_emails = _email_values(_value(row, "potential_email", "potential_emails", "email", "email_address"))
    email = potential_emails[0] if potential_emails else ""
    location = _value(row, "location")
    contact_id = _stable_contact_id(company_name, name, title, linkedin_url, email)
    return ContactRecord(
        contact_id=contact_id,
        company_name=company_name,
        name=name,
        title=title,
        country=default_country,
        location=location,
        linkedin_url=linkedin_url,
        email=email,
        email_confidence="low" if email else "unknown",
        potential_emails=" | ".join(potential_emails),
        source_records=[ContactSourceRecord(
            source_type="staffspy_csv",
            source_name=source_path.name,
            confidence="medium",
        )],
        tags=["staffspy", "manual_review_required"],
        notes="Imported from StaffSpy CSV export. Verify manually before outreach.",
        source_job_id=_value(row, "source_job_id"),
        source_company_id=_value(row, "source_company_id"),
        status=RecordStatus(confidence="medium", review_status="staffspy_review"),
    )


def _has_staffspy_contact(row: dict[str, str], default_company: str) -> bool:
    return bool((_value(row, "company", "company_name") or default_company) and (_value(row, "name", "first_name", "profile_link", "profile_id")))


def _value(row: dict[str, str], *names: str) -> str:
    normalized = {str(key or "").strip().lower(): str(value or "").strip() for key, value in row.items()}
    for name in names:
        value = normalized.get(name.lower(), "")
        if value:
            return value
    return ""


def _first_email(raw: str) -> str:
    emails = _email_values(raw)
    return emails[0] if emails else ""


def _email_values(raw: str) -> list[str]:
    found = re.findall(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", str(raw or ""), flags=re.IGNORECASE)
    deduped: list[str] = []
    seen = set()
    for email in found:
        value = email.lower().strip()
        if value not in seen:
            seen.add(value)
            deduped.append(value)
    return deduped


def _stable_contact_id(company_name: str, name: str, title: str, linkedin_url: str, email: str) -> str:
    raw = "|".join([email.lower(), linkedin_url.lower().rstrip("/"), company_name.lower(), name.lower(), title.lower()])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()
