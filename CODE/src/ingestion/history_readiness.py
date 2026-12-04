"""Sanitized structured-history readiness, without filling or approving facts."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any


def date_precision(value: str) -> str:
    text = str(value or '').strip()
    for fmt, precision in (('%Y', 'year'), ('%m/%Y', 'month'), ('%Y-%m', 'month'),
                           ('%b %Y', 'month'), ('%B %Y', 'month'), ('%Y-%m-%d', 'day')):
        try:
            datetime.strptime(text, fmt)
            return precision
        except ValueError:
            pass
    return 'unknown'


def history_readiness(profile: Any) -> dict[str, Any]:
    """Return IDs/counts/missing keys only; never private record values/quotes.

    Absence of records means unavailable structured data, not a claim that the
    candidate has no employment or education. Extraction is not human approval.
    """
    result: dict[str, Any] = {}
    for kind, required in (('employment', ('employer', 'title', 'start_date')),
                           ('education', ('institution', 'degree'))):
        records = list(getattr(profile, kind, []) or [])
        counts = Counter(row.record_id for row in records)
        result[kind] = {
            'count': len(records),
            'available': bool(records),
            'records': [{
                'record_id': row.record_id,
                'duplicate_identity': counts[row.record_id] > 1,
                'missing_fields': [key for key in required if not getattr(row, key, '')],
                'unapproved_fields': [key for key in required if key not in row.provenance or not row.provenance[key].user_approved],
                'start_date_precision': date_precision(row.start_date),
                'end_date_precision': date_precision(row.end_date),
                **({'current_status_known': row.is_current is not None} if kind == 'employment' else
                   {'gpa_present': bool(row.gpa), 'gpa_scale_present': bool(row.gpa_scale)}),
            } for row in records],
        }
    return result
