"""Manual CSV import for contacts."""

import csv
import hashlib
from pathlib import Path

from src.etl.models import ContactRecord, ContactSourceRecord, RecordStatus


def import_contacts_csv(path: str | Path) -> list[ContactRecord]:
    resolved = Path(path)
    with open(resolved, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        return [_contact_from_row(row, resolved) for row in reader if _has_required_contact_fields(row)]


def _contact_from_row(row: dict[str, str], source_path: Path) -> ContactRecord:
    company_name = _value(row, "company_name", "company")
    name = _value(row, "name", "contact_name")
    title = _value(row, "title", "role", "job_title")
    linkedin_url = _value(row, "linkedin_url", "linkedin", "profile_url")
    email = _value(row, "email")
    potential_emails = _value(row, "potential_emails", "potential_email")
    contact_id = _value(row, "contact_id") or _stable_contact_id(company_name, name, title, linkedin_url, email)
    notes = _value(row, "notes")
    bounce_tracking = _value(row, "bounce_tracking")
    if bounce_tracking:
        notes = f"{notes}\nBounce tracking: {bounce_tracking}".strip()
    return ContactRecord(
        contact_id=contact_id,
        company_name=company_name,
        name=name,
        title=title,
        country=_value(row, "country"),
        location=_value(row, "location"),
        linkedin_url=linkedin_url,
        email=email,
        email_confidence=_confidence(_value(row, "email_confidence"), default="unknown"),
        potential_emails=potential_emails,
        source_job_id=_value(row, "source_job_id"),
        source_company_id=_value(row, "source_company_id"),
        source_records=[
            ContactSourceRecord(
                source_type="manual_csv",
                source_name=_value(row, "source_name") or source_path.name,
                source_url=_value(row, "source_url"),
                confidence=_confidence(_value(row, "source_confidence", "confidence"), default="medium"),
            )
        ],
        tags=_tags(_value(row, "tags")),
        notes=notes,
        status=RecordStatus(
            confidence=_confidence(_value(row, "confidence"), default="medium"),
            review_status=_value(row, "review_status", "status") or "imported",
        ),
    )


def _has_required_contact_fields(row: dict[str, str]) -> bool:
    return bool(_value(row, "company_name", "company"))


def _value(row: dict[str, str], *names: str) -> str:
    normalized = {str(key or "").strip().lower(): str(value or "").strip() for key, value in row.items()}
    for name in names:
        value = normalized.get(name.lower(), "")
        if value:
            return value
    return ""


def _tags(raw: str) -> list[str]:
    return [part.strip() for part in raw.replace(",", ";").split(";") if part.strip()]


def _confidence(raw: str, default: str) -> str:
    value = raw.lower().strip()
    if value in {"unknown", "low", "medium", "high"}:
        return value
    return default


def _stable_contact_id(company_name: str, name: str, title: str, linkedin_url: str, email: str) -> str:
    raw = "|".join([email.lower(), linkedin_url.lower().rstrip("/"), company_name.lower(), name.lower(), title.lower()])
    return hashlib.md5(raw.encode("utf-8")).hexdigest()
