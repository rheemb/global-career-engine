"""Public, unauthenticated ATS board feeds; network is injectable for tests.

Only fixed vendor origins and validated board tokens are accepted. Responses
are bounded and every page reserves one unit in the existing discovery budget.
"""
from __future__ import annotations

import json
import re
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

from src.etl.discovery.providers.base import DiscoveryHit

TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
MAX_PAGES = 5
MAX_TOTAL_PAGES = 50
MAX_ITEMS = 500
MAX_BYTES = 2_000_000
MAX_SECONDS = 12
CACHE_TTL = 300

_CACHE: dict[tuple[str, str, int], tuple[float, Any]] = {}
_LAST_CALL: dict[tuple[str, str], float] = {}


class FeedRateLimited(RuntimeError):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(f"feed rate limited; retry after {retry_after:g}s")

FEEDS = {
    "greenhouse": {"host": "boards-api.greenhouse.io", "root": "https://boards-api.greenhouse.io/v1/boards/{board}/jobs"},
    "lever": {"host": "api.lever.co", "root": "https://api.lever.co/v0/postings/{board}"},
    "ashby": {"host": "api.ashbyhq.com", "root": "https://api.ashbyhq.com/posting-api/job-board/{board}"},
}


def _stamp(value: Any) -> tuple[str | None, str]:
    if value in (None, ""):
        return None, "unknown"
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value) / (1000 if value > 10_000_000_000 else 1), timezone.utc).isoformat(), "instant"
        except (ValueError, OverflowError, OSError):
            return None, "unknown"
    text = str(value).strip()
    if not text:
        return None, "unknown"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        precision = "instant" if "T" in text else "day"
        if parsed.tzinfo is None:
            if precision == "instant":
                return None, "unknown"
            return parsed.date().isoformat(), precision
        return parsed.isoformat(), precision
    except ValueError:
        return None, "unknown"


def _default_fetch(url: str, *, params: dict[str, Any], timeout: float) -> Any:
    import requests
    if timeout <= 0:
        raise TimeoutError("feed time budget exhausted")
    deadline = time.monotonic() + timeout
    request_timeout = (min(2.0, timeout), min(2.0, timeout))
    response = requests.get(url, params=params, timeout=request_timeout, allow_redirects=False,
                            headers={"Accept": "application/json", "User-Agent": "GlobalCareerEngine/1.0"}, stream=True)
    if 300 <= response.status_code < 400:
        response.close()
        # Refuse redirects entirely: even a same-host path can route params to
        # another endpoint and is not needed by the documented board APIs.
        raise ValueError("feed redirects are not followed")
    if response.status_code == 429:
        retry = str(response.headers.get("Retry-After", "0"))
        response.close()
        try:
            delay = max(0.0, float(retry))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(retry)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                raise RuntimeError("feed returned invalid Retry-After") from None
        raise FeedRateLimited(delay)
    response.raise_for_status()
    try:
        declared_size = int(response.headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        declared_size = 0
    if declared_size > MAX_BYTES:
        response.close()
        raise ValueError("feed response exceeded the size limit")
    chunks = bytearray()
    try:
        for chunk in response.iter_content(64 * 1024):
            if time.monotonic() >= deadline:
                raise TimeoutError("feed request exceeded its time limit")
            chunks.extend(chunk)
            if len(chunks) > MAX_BYTES:
                raise ValueError("feed response exceeded the size limit")
        return json.loads(chunks.decode("utf-8"))
    finally:
        response.close()


def _trusted_feed_url(provider: str, value: Any) -> str:
    """Return an ATS-origin URL only; remote response fields are untrusted."""
    text = str(value or "").strip()
    parsed = urlparse(text)
    trusted = {"greenhouse": {"boards.greenhouse.io", "job-boards.greenhouse.io"},
               "lever": {"jobs.lever.co"}, "ashby": {"jobs.ashbyhq.com"}}[provider]
    try:
        safe_port = parsed.port is None
    except ValueError:
        safe_port = False
    if parsed.scheme == "https" and (parsed.hostname or "").lower() in trusted and not parsed.username and not parsed.password and safe_port:
        return text
    return ""


def _rows(payload: Any, provider: str) -> tuple[list[dict[str, Any]], bool]:
    if provider == "lever":
        rows = [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
        # Lever's public postings API is offset/limit based and returns an
        # array without a next-page marker; a full page means probe next skip.
        return rows, len(rows) >= 100
    if not isinstance(payload, dict):
        return [], False
    if provider == "greenhouse":
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        return ([item for item in payload.get("jobs", []) if isinstance(item, dict)], bool(meta.get("next_page")))
    data = payload.get("jobs", payload.get("results", []))
    return ([item for item in data if isinstance(item, dict)] if isinstance(data, list) else [], bool(payload.get("nextPage") or payload.get("next_page")))


def _to_hit(provider: str, board: dict[str, Any], row: dict[str, Any], retrieved: str) -> DiscoveryHit | None:
    if row.get("isListed") is False or row.get("is_listed") is False:
        return None
    reqid = row.get("id") or row.get("postingId") or row.get("requisitionId")
    title = row.get("title") or row.get("name") or row.get("text") or ""
    if reqid is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(reqid)) or not str(title).strip():
        return None
    loc = row.get("location")
    if isinstance(loc, dict):
        loc = loc.get("name") or loc.get("location") or ""
    if isinstance(loc, list):
        loc = ", ".join(str(x) for x in loc if x)
    if not loc:
        locs = row.get("locations") or row.get("categories", {}).get("location") if isinstance(row.get("categories"), dict) else row.get("locations")
        if isinstance(locs, list):
            loc = ", ".join(str(x.get("name") or "") if isinstance(x, dict) else str(x) for x in locs if x)
        else:
            loc = str(locs or "")
    root = FEEDS[provider]["root"]
    token = board["board_id"]
    base = "https://boards.greenhouse.io" if provider == "greenhouse" else ("https://jobs.lever.co" if provider == "lever" else "https://jobs.ashbyhq.com")
    listed_url = _trusted_feed_url(provider, row.get("absolute_url") or row.get("hostedUrl") or row.get("jobUrl") or row.get("url"))
    fallback = f"{base}/{token}/jobs/{reqid}" if provider == "greenhouse" else f"{base}/{token}/{reqid}"
    listing = listed_url or fallback
    direct = _trusted_feed_url(provider, row.get("jobUrl") or row.get("hostedUrl") or row.get("absolute_url")) or listing
    apply = _trusted_feed_url(provider, row.get("applyUrl") or row.get("applicationUrl"))
    posted, precision = _stamp(row.get("first_published") or row.get("createdAt") or row.get("publishedAt"))
    updated, updated_precision = _stamp(row.get("updated_at") or row.get("updatedAt"))
    return DiscoveryHit(
        title=str(title).strip(), company=str(board.get("employer") or "").strip(),
        location=str(loc or "").strip(), listing_url=listing, source=f"{provider}-official",
        apply_url_hint=apply if apply and apply != listing else "", job_url_direct=direct, job_url=direct,
        posted_at=posted, timestamp_source=f"{provider}:posted" if posted else "",
        timestamp_precision=precision, retrieved_at=retrieved, provider=provider,
        provider_id=f"{token}:{reqid}",
        filter_evidence={"issuer_id": token, "requisition_id": str(reqid), "updated_at": updated,
                         "updated_precision": updated_precision, "country": row.get("country") or None,
                         "salary": row.get("compensation") or row.get("salary") or None,
                         "is_listed": True, "destination_hint_untrusted": True},
    )


def watchlist_digest(provider: str, boards: list[dict[str, Any]]) -> str:
    from src.etl.discovery.scopes import digest

    return digest(sorted(
        (str(row.get("board_id") or ""), str(row.get("employer") or ""))
        for row in boards
        if isinstance(row, dict) and row.get("provider", provider) == provider and row.get("enabled") is True
    ))


class OfficialFeedProvider:
    """One ATS source. Only explicitly enabled, token-validated boards are read."""
    def __init__(self, name: str, *, boards: list[dict[str, Any]] | None = None,
                 fetcher: Callable[..., Any] | None = None, settings_loader: Callable[[], dict[str, Any]] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleeper: Callable[[float], None] = time.sleep):
        if name not in FEEDS:
            raise ValueError("unsupported official feed")
        self.name = name
        self._boards = boards
        self._fetch = fetcher or _default_fetch
        self._settings = settings_loader
        self._clock, self._sleep = clock, sleeper
        self.skip_reason = ""
        self.partial_error = ""
        self.coverage: dict[str, Any] = {}
        self.watchlist_digest = ""

    def _configured_boards(self) -> list[dict[str, Any]]:
        if self._boards is not None:
            return list(self._boards)
        from src.workflow.discovery_settings import load_discovery_settings
        cfg = (self._settings or load_discovery_settings)()
        watchlists = cfg.get("employer_watchlists") or []
        return [row for row in watchlists if isinstance(row, dict) and row.get("enabled") is True and row.get("provider") == self.name]

    def _url_params(self, board: str, page: int) -> tuple[str, dict[str, Any]]:
        root = FEEDS[self.name]["root"].format(board=board)
        if self.name == "greenhouse":
            return root, {"content": "true", "page": page}
        if self.name == "lever":
            return root, {"mode": "json", "skip": (page - 1) * 100, "limit": 100}
        return root, {"includeCompensation": "true", "page": page}

    def search(
        self, request: Any, *, checkpoint_page: Callable | None = None,
        before_dispatch: Callable[[], None] | None = None,
    ) -> list[DiscoveryHit]:
        from src.etl.discovery.budget import metered_call
        from src.workflow.discovery_occurrences import ScheduledClaimLost
        self.skip_reason = self.partial_error = ""
        self.coverage = {"boards": [], "complete": True, "pages": 0, "items": 0}
        hits: list[DiscoveryHit] = []
        boards = self._configured_boards()
        self.watchlist_digest = watchlist_digest(self.name, boards)
        if not boards:
            self.skip_reason = "no enabled employer watchlists"
            return hits
        began = self._clock()
        deadline = began + MAX_SECONDS
        for board in boards:
            token = str(board.get("board_id") or "")
            if not TOKEN.fullmatch(token):
                self.coverage["complete"] = False
                self.partial_error = "invalid board identifier"
                continue
            result = {"board_id": token, "pages": 0, "items": 0, "complete": True}
            self.coverage["boards"].append(result)
            page_signatures: set[tuple[str, ...]] = set()
            for page in range(1, MAX_PAGES + 1):
                if self._clock() >= deadline or self.coverage["items"] >= MAX_ITEMS or self.coverage["pages"] >= MAX_TOTAL_PAGES:
                    result["complete"] = self.coverage["complete"] = False
                    self.partial_error = self.partial_error or "feed work limit reached"
                    break
                url, params = self._url_params(token, page)
                key = (self.name, token, page)
                cached = _CACHE.get(key)
                if cached and self._clock() - cached[0] < CACHE_TTL:
                    payload = cached[1]
                else:
                    last = _LAST_CALL.get((self.name, token), 0.0)
                    delay = 0.25 - (self._clock() - last)
                    if delay > 0:
                        self._sleep(delay)
                    payload = None
                    failure = None
                    for attempt in range(2):
                        remaining = min(MAX_SECONDS, deadline - self._clock())
                        if remaining <= 0:
                            failure = TimeoutError("feed time budget exhausted")
                            break
                        last = _LAST_CALL.get((self.name, token), 0.0)
                        rate_wait = max(0.0, 0.25 - (self._clock() - last)) if last else 0.0
                        if rate_wait >= remaining:
                            failure = TimeoutError("feed time budget exhausted by rate limit")
                            break
                        if rate_wait:
                            self._sleep(rate_wait)
                        if self._clock() >= deadline:
                            failure = TimeoutError("feed time budget exhausted")
                            break
                        remaining = min(MAX_SECONDS, deadline - self._clock())
                        def fetch_request():
                            _LAST_CALL[(self.name, token)] = self._clock()
                            return self._fetch(url, params=params, timeout=remaining)
                        if before_dispatch is not None:
                            before_dispatch()
                        try:
                            if before_dispatch is None:
                                payload, reason = metered_call(self.name, fetch_request)
                            else:
                                payload, reason = metered_call(self.name, fetch_request, before_send=before_dispatch)
                            if reason:
                                self.skip_reason = reason
                                result["complete"] = self.coverage["complete"] = False
                                break
                            failure = None
                            break
                        except ScheduledClaimLost:
                            raise
                        except FeedRateLimited as exc:
                            failure = exc
                            if attempt == 0:
                                remaining_wait = max(0.0, deadline - self._clock())
                                if exc.retry_after > remaining_wait:
                                    break
                                self._sleep(exc.retry_after)
                        except Exception as exc:
                            failure = exc
                            break
                    if self.skip_reason:
                        break
                    if failure is not None:
                        exc = failure
                        self.partial_error = f"{type(exc).__name__}: {exc}"
                        result["complete"] = self.coverage["complete"] = False
                        break
                    _LAST_CALL[(self.name, token)] = self._clock()
                    _CACHE[key] = (self._clock(), payload)
                rows, more = _rows(payload, self.name)
                signature = tuple(str(item.get("id") or item.get("postingId") or "") for item in rows)
                if signature and signature in page_signatures:
                    result["complete"] = self.coverage["complete"] = False
                    self.partial_error = "repeated page content detected"
                    break
                page_signatures.add(signature)
                remaining_items = MAX_ITEMS - self.coverage["items"]
                accepted_rows = rows[:remaining_items]
                overflow = len(rows) > remaining_items
                result["pages"] += 1; result["items"] += len(accepted_rows)
                self.coverage["pages"] += 1; self.coverage["items"] += len(accepted_rows)
                stamp = datetime.now(timezone.utc).isoformat()
                page_hits = []
                for row in accepted_rows:
                    hit = _to_hit(self.name, board, row, stamp)
                    if hit:
                        page_hits.append(hit)
                if checkpoint_page is not None:
                    checkpoint_page({"board_id": token, "page": page, "items": len(accepted_rows)}, page_hits)
                hits.extend(page_hits)
                if overflow:
                    result["complete"] = self.coverage["complete"] = False
                    self.partial_error = self.partial_error or "item limit reached"
                    break
                if not more or len(rows) == 0:
                    break
                if page == MAX_PAGES:
                    result["complete"] = self.coverage["complete"] = False
                    self.partial_error = self.partial_error or "page limit reached"
        return hits


def greenhouse_provider(**kwargs: Any) -> OfficialFeedProvider:
    return OfficialFeedProvider("greenhouse", **kwargs)


def lever_provider(**kwargs: Any) -> OfficialFeedProvider:
    return OfficialFeedProvider("lever", **kwargs)


def ashby_provider(**kwargs: Any) -> OfficialFeedProvider:
    return OfficialFeedProvider("ashby", **kwargs)

