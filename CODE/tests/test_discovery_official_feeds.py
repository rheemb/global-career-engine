from __future__ import annotations

from unittest.mock import patch

import pytest

from src.etl.discovery.providers import official_feeds
from src.etl.discovery.providers.official_feeds import FeedRateLimited, OfficialFeedProvider, _to_hit
from src.workflow.discovery_settings import _validate


@pytest.mark.parametrize("provider,host", [
    ("greenhouse", "https://boards.greenhouse.io/acme/jobs/17"),
    ("lever", "https://jobs.lever.co/acme/17"),
    ("ashby", "https://jobs.ashbyhq.com/acme/17"),
])
def test_official_feed_maps_issuer_ids_dates_and_untrusted_destination(provider, host):
    board = {"provider": provider, "board_id": "acme", "employer": "Acme"}
    hit = _to_hit(provider, board, {
        "id": "17", "title": "Engineer", "location": {"name": "Remote"},
        "createdAt": "2026-11-01T12:00:00Z", "updatedAt": "2026-11-02T12:00:00Z",
        "jobUrl": host, "applyUrl": "https://evil.example/submit",
    }, "2026-11-03T00:00:00+00:00")
    assert hit is not None
    assert hit.provider == provider
    assert hit.provider_id == "acme:17"
    assert hit.listing_url == host
    assert hit.job_url_direct == host
    assert hit.apply_url_hint == ""
    assert hit.posted_at == "2026-11-01T12:00:00+00:00"
    assert hit.timestamp_source == f"{provider}:posted"
    assert hit.filter_evidence["updated_at"] == "2026-11-02T12:00:00+00:00"
    assert hit.filter_evidence["country"] is None
    assert hit.filter_evidence["salary"] is None
    assert hit.filter_evidence["destination_hint_untrusted"] is True


def test_unlisted_and_missing_id_rows_are_not_live_hits():
    board = {"provider": "greenhouse", "board_id": "acme", "employer": "Acme"}
    assert _to_hit("greenhouse", board, {"id": "17", "isListed": False}, "now") is None
    assert _to_hit("greenhouse", board, {"title": "No ID"}, "now") is None
    assert _to_hit("greenhouse", board, {"id": "../../other", "title": "Unsafe ID"}, "now") is None


def test_greenhouse_fallback_url_uses_public_jobs_path():
    hit = _to_hit("greenhouse", {"provider": "greenhouse", "board_id": "acme", "employer": "Acme"},
                  {"id": "17", "title": "Engineer", "absolute_url": "https://evil.example/fake"}, "now")
    assert hit is not None
    assert hit.listing_url == "https://boards.greenhouse.io/acme/jobs/17"
    assert hit.job_url_direct == hit.listing_url


def test_disabled_watchlists_make_zero_requests():
    calls = []
    provider = OfficialFeedProvider("lever", boards=[], fetcher=lambda *a, **k: calls.append(a))
    assert provider.search(object()) == []
    assert provider.skip_reason == "no enabled employer watchlists"
    assert calls == []


def test_pagination_is_bounded_and_reserves_each_request():
    official_feeds._CACHE.clear()
    official_feeds._LAST_CALL.clear()
    responses = iter([
        {"jobs": [{"id": "1", "title": "One"}], "meta": {"next_page": 2}},
        {"jobs": [{"id": "2", "title": "Two"}], "meta": {"next_page": 3}},
    ])
    calls = []

    def fetch(url, *, params, timeout):
        calls.append(params["page"])
        return next(responses)

    def metered(name, callback):
        calls.append(name)
        return callback(), ""

    provider = OfficialFeedProvider("greenhouse", boards=[{"board_id": "acme", "employer": "Acme", "enabled": True}],
                                    fetcher=fetch, clock=lambda: 100, sleeper=lambda _: None)
    with patch.object(official_feeds, "MAX_PAGES", 2), patch("src.etl.discovery.budget.metered_call", side_effect=metered):
        hits = provider.search(object())
    assert [hit.provider_id for hit in hits] == ["acme:1", "acme:2"]
    assert calls == ["greenhouse", 1, "greenhouse", 2]
    assert provider.coverage == {"boards": [{"board_id": "acme", "pages": 2, "items": 2, "complete": False}],
                                 "complete": False, "pages": 2, "items": 2}
    assert provider.partial_error == "page limit reached"


def test_lever_offset_pagination_continues_after_full_page():
    official_feeds._CACHE.clear()
    official_feeds._LAST_CALL.clear()
    params_seen = []

    def fetch(_url, *, params, timeout):
        params_seen.append(params["skip"])
        if params["skip"] == 0:
            return [{"id": str(i), "text": "Engineer", "categories": {"location": "Remote"}} for i in range(100)]
        return [{"id": "100", "text": "Engineer", "categories": {"location": "Remote"}}]

    provider = OfficialFeedProvider("lever", boards=[{"board_id": "acme", "employer": "Acme", "enabled": True}],
                                    fetcher=fetch, clock=lambda: 100, sleeper=lambda _: None)
    with patch("src.etl.discovery.budget.metered_call", side_effect=lambda _name, fn: (fn(), "")):
        hits = provider.search(object())
    assert len(hits) == 101
    assert params_seen == [0, 100]
    assert provider.coverage["complete"] is True


def test_later_page_error_preserves_earlier_hits_and_reports_partial_coverage():
    official_feeds._CACHE.clear()
    official_feeds._LAST_CALL.clear()
    calls = 0

    def fetch(url, *, params, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"jobs": [{"id": "1", "title": "One"}], "meta": {"next_page": 2}}
        raise OSError("fixture timeout")

    provider = OfficialFeedProvider("greenhouse", boards=[{"board_id": "acme", "employer": "Acme", "enabled": True}],
                                    fetcher=fetch, clock=lambda: 100, sleeper=lambda _: None)
    with patch("src.etl.discovery.budget.metered_call", side_effect=lambda _name, fn: (fn(), "")):
        hits = provider.search(object())
    assert len(hits) == 1
    assert provider.coverage["complete"] is False
    assert provider.partial_error == "OSError: fixture timeout"


def test_rate_retry_reserves_again_and_honors_bounded_delay():
    official_feeds._CACHE.clear()
    official_feeds._LAST_CALL.clear()
    fetches = []
    reservations = []
    delays = []

    def fetch(url, *, params, timeout):
        fetches.append(params["skip"])
        return [{"id": "7", "title": "Engineer"}]

    def reserve(name, callback):
        reservations.append(name)
        if len(reservations) == 1:
            raise FeedRateLimited(0.5)
        return callback(), ""

    provider = OfficialFeedProvider("lever", boards=[{"board_id": "acme", "employer": "Acme", "enabled": True}],
                                    fetcher=fetch, clock=lambda: 100, sleeper=delays.append)
    with patch("src.etl.discovery.budget.metered_call", side_effect=reserve):
        hits = provider.search(object())
    assert [hit.provider_id for hit in hits] == ["acme:7"]
    assert reservations == ["lever", "lever"]
    assert fetches == [0]
    assert delays == [0.5]


def test_budget_exhaustion_prevents_fetch():
    official_feeds._CACHE.clear()
    official_feeds._LAST_CALL.clear()
    calls = []
    provider = OfficialFeedProvider("ashby", boards=[{"board_id": "acme", "employer": "Acme", "enabled": True}],
                                    fetcher=lambda *a, **k: calls.append(a), clock=lambda: 100, sleeper=lambda _: None)
    with patch("src.etl.discovery.budget.metered_call", return_value=(None, "budget exhausted (2/2)")):
        assert provider.search(object()) == []
    assert provider.skip_reason == "budget exhausted (2/2)"
    assert calls == []


def test_item_limit_is_enforced_and_reported_as_partial():
    official_feeds._CACHE.clear()
    official_feeds._LAST_CALL.clear()
    rows = [{"id": str(i), "title": "Engineer"} for i in range(3)]
    provider = OfficialFeedProvider("ashby", boards=[{"board_id": "acme", "employer": "Acme", "enabled": True}],
                                    fetcher=lambda *_a, **_k: {"jobs": rows}, clock=lambda: 100, sleeper=lambda _: None)
    with patch.object(official_feeds, "MAX_ITEMS", 2), patch("src.etl.discovery.budget.metered_call", side_effect=lambda _name, fn: (fn(), "")):
        hits = provider.search(object())
    assert len(hits) == 2
    assert provider.coverage["items"] == 2
    assert provider.coverage["complete"] is False
    assert provider.partial_error == "item limit reached"


def test_watchlist_validation_rejects_urls_and_duplicate_issuers():
    with pytest.raises(ValueError):
        _validate({"employer_watchlists": [{"provider": "greenhouse", "board_id": "https://evil.example", "employer": "Acme"}]})
    with pytest.raises(ValueError):
        _validate({"employer_watchlists": [
            {"provider": "lever", "board_id": "acme", "employer": "Acme"},
            {"provider": "lever", "board_id": "acme", "employer": "Acme 2"},
        ]})
