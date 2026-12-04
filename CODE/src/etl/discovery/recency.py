"""Posting-time evidence and provider-specific request precision (no I/O).

An age bucket, crawl date or timezone-free date is never an exact posting instant.
One UTC anchor is shared across all providers/profiles of a discovery run.
"""
from datetime import datetime, timedelta, timezone
from typing import Any


def exact_hours(value: Any = 24) -> int:
    if isinstance(value, bool) or not str(value).strip().isdigit():
        raise ValueError('posted_within_hours must be a positive integer')
    hours = int(value)
    if not 1 <= hours <= 87600:
        raise ValueError('posted_within_hours must be between 1 and 87600')
    return hours


def utc_anchor(value: datetime | str | None = None) -> datetime:
    current = value if value is not None else datetime.now(timezone.utc)
    if isinstance(current, str):
        current = datetime.fromisoformat(current.replace('Z', '+00:00'))
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError('as_of requires an explicit UTC offset')
    return current.astimezone(timezone.utc)


def assess_timestamp(raw: Any, *, precision: str, source: str, as_of: datetime | str, hours: int) -> dict:
    anchor = utc_anchor(as_of)
    cutoff = anchor - timedelta(hours=exact_hours(hours))
    result = {'posted_at': None, 'timestamp_raw': str(raw) if raw else None,
              'timestamp_source': source, 'timestamp_precision': precision,
              'as_of': anchor.isoformat(), 'cutoff': cutoff.isoformat(),
              'age_status': 'unverified', 'age_reason': 'missing posting timestamp', 'age_hours': None}
    if not raw:
        return result
    if precision != 'instant':
        result['age_reason'] = 'coarse or unknown posting precision'
        return result
    try:
        posted = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        result['age_reason'] = 'malformed posting timestamp'
        return result
    if posted.tzinfo is None or posted.utcoffset() is None:
        result['age_reason'] = 'posting timezone unknown'
        return result
    if not source:
        result['age_reason'] = 'posting timestamp source unknown'
        return result
    posted = posted.astimezone(timezone.utc)
    result['posted_at'] = posted.isoformat()
    if posted > anchor:
        result['age_reason'] = 'future posting timestamp'
        return result
    result['age_hours'] = (anchor - posted).total_seconds() / 3600
    result['age_status'] = 'verified' if posted >= cutoff else 'stale'
    result['age_reason'] = 'within inclusive cutoff' if posted >= cutoff else 'before cutoff'
    return result


def provider_precision(provider: str, hours: int) -> dict:
    hours = exact_hours(hours)
    if provider == 'jobspy':
        parameters = {'hours_old': hours}
        precision = 'hour request; vendored boards generally return day-only posting dates'
    elif provider == 'brave':
        parameters = {'freshness': 'pd' if hours <= 24 else 'pw' if hours <= 168 else 'pm'} if hours <= 720 else {}
        precision = 'coarse web freshness; search/crawl freshness is not employer posting time'
    elif provider == 'serpapi-google-jobs':
        parameters = {}
        precision = 'no exact-hour Google Jobs parameter claimed; relative labels remain unverified'
    else:
        parameters = {'tbs': {24:'qdr:d',168:'qdr:w',720:'qdr:m'}.get(hours, f'qdr:h{hours}')}
        precision = 'Google web freshness request only; not employer posting-time verification'
    return {'requested_hours': hours, 'request_parameters': parameters, 'precision': precision,
            'verification': 'only explicit offset-aware posting instants are locally verified',
            'unknown_age_policy': 'retain for review; exclude from age-verified totals'}
