from src.etl.discovery.providers.base import _posted_age_hours
from src.etl.discovery.providers.jobspy_p import build_jobspy_request


def test_eight_hours_is_not_rounded_to_twenty_four():
    request=build_jobspy_request({'role_query':'de','country_code':'US','posted_within_hours':8})
    assert getattr(request,'posted_within_hours',request.days*24)==8


def test_naive_date_is_not_assumed_utc():
    assert _posted_age_hours('2026-10-28T10:00:00') is None


def test_future_date_is_not_clamped_to_zero_age():
    assert _posted_age_hours('2099-01-01T00:00:00+00:00') is None
