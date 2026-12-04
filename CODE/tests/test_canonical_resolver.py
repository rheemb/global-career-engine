"""Canonical apply-URL resolver tests (stage-2 §3).

Fully offline: the fetcher is always a fake redirect table; the real HTTP
client is never imported (it lives behind a lazy import). Proves the owner's
dedupe primitive: LinkedIn + Indeed URLs of one opening collapse to one
canonical apply target.
"""

from __future__ import annotations

import unittest

from src.etl.discovery.canonical import (
    MAX_HOPS,
    is_ats_apply_url,
    resolve_canonical_apply_url,
)


def _chain_fetcher(table: dict[str, str | None], calls: list[str] | None = None):
    def fetcher(url: str) -> str | None:
        if calls is not None:
            calls.append(url)
        return table.get(url)

    return fetcher


class CanonicalResolverTests(unittest.TestCase):
    def test_apply_hint_never_wins_without_proof(self) -> None:
        calls: list[str] = []
        fetcher = _chain_fetcher({}, calls)
        resolved = resolve_canonical_apply_url(
            "https://www.linkedin.com/jobs/view/123",
            "https://jobs.amgen.com/wd/job/apply",
            fetcher=fetcher,
        )
        self.assertEqual(resolved, "https://www.linkedin.com/jobs/view/123")
        self.assertEqual(calls, ['https://www.linkedin.com/jobs/view/123'])

    def test_redirect_chain_to_ats_apply_is_canonical(self) -> None:
        fetcher = _chain_fetcher({
            "https://www.linkedin.com/jobs/view/123": "https://jobs.amgen.com/wd/redirect",
            "https://jobs.amgen.com/wd/redirect": "https://jobs.amgen.com/wd/job/99/apply",
        })
        resolved = resolve_canonical_apply_url("https://www.linkedin.com/jobs/view/123", fetcher=fetcher)
        self.assertEqual(resolved, "https://jobs.amgen.com/wd/job/99/apply")
        self.assertFalse(is_ats_apply_url(resolved))  # Custom domain needs independent employer association.

    def test_redirect_to_non_ats_destination_still_wins_over_listing(self) -> None:
        fetcher = _chain_fetcher({
            "https://indeed.com/viewjob?jk=7": "https://careers.stripe.com/postings/42",
        })
        resolved = resolve_canonical_apply_url("https://indeed.com/viewjob?jk=7", fetcher=fetcher)
        self.assertEqual(resolved, "https://careers.stripe.com/postings/42")

    def test_hop_cap_falls_back_to_listing(self) -> None:
        # an endless redirect loop must not hang or raise
        table = {f"https://hop/{i}": f"https://hop/{i + 1}" for i in range(20)}
        fetcher = _chain_fetcher(table)
        resolved = resolve_canonical_apply_url("https://hop/0", fetcher=fetcher)
        self.assertEqual(resolved, "https://hop/0")  # normalized listing fallback

    def test_fetcher_exception_degrades_to_fallback(self) -> None:
        def broken(url: str) -> str | None:
            raise ConnectionError("network down")

        resolved = resolve_canonical_apply_url("https://www.linkedin.com/jobs/view/9", fetcher=broken)
        self.assertEqual(resolved, "https://www.linkedin.com/jobs/view/9")

    def test_no_redirects_returns_normalized_listing(self) -> None:
        fetcher = _chain_fetcher({"https://indeed.com/viewjob?jk=3": None})
        resolved = resolve_canonical_apply_url("https://indeed.com/viewjob?jk=3", fetcher=fetcher)
        self.assertEqual(resolved, "https://indeed.com/viewjob?jk=3")

    def test_scheme_and_host_lowercase_trailing_slash_dropped(self) -> None:
        resolved = resolve_canonical_apply_url("https://LinkedIn.com/jobs/view/5/")
        self.assertEqual(resolved, "https://linkedin.com/jobs/view/5")

    def test_two_board_urls_one_opening_collapse_to_one_target(self) -> None:
        # the owner's exact scenario: LinkedIn + Indeed listings, same apply page
        fetcher = _chain_fetcher({
            "https://www.linkedin.com/jobs/view/777": "https://jobs.amgen.com/wd/job/55/apply",
            "https://indeed.com/viewjob?jk=888": "https://jobs.amgen.com/wd/job/55/apply",
        })
        linkedin = resolve_canonical_apply_url("https://www.linkedin.com/jobs/view/777", fetcher=fetcher)
        indeed = resolve_canonical_apply_url("https://indeed.com/viewjob?jk=888", fetcher=fetcher)
        self.assertEqual(linkedin, indeed)

    def test_at_regexes(self) -> None:
        self.assertTrue(is_ats_apply_url("https://amgen.wd1.myworkdayjobs.com/en-US/External/job/x/y/apply"))
        self.assertTrue(is_ats_apply_url("https://boards.greenhouse.io/stripe/jobs/1/apply"))
        self.assertTrue(is_ats_apply_url("https://jobs.lever.co/acme/abc/apply"))
        self.assertTrue(is_ats_apply_url("https://jobs.ashbyhq.com/acme/xyz/apply"))
        self.assertTrue(is_ats_apply_url("https://jobs.smartrecruiters.com/Acme/12/apply"))
        self.assertFalse(is_ats_apply_url("https://www.linkedin.com/jobs/view/1"))
        self.assertFalse(is_ats_apply_url("https://jobs.amgen.com/wd/job/99"))  # listing, not apply

    def test_empty_and_garbage_inputs_never_raise(self) -> None:
        self.assertEqual(resolve_canonical_apply_url(""), "")
        self.assertEqual(resolve_canonical_apply_url("not a url"), "not a url")
        fetcher = _chain_fetcher({"x": "y"})
        self.assertEqual(resolve_canonical_apply_url("", fetcher=fetcher), "")

    def test_max_hops_is_five(self) -> None:
        self.assertEqual(MAX_HOPS, 5)


if __name__ == "__main__":
    unittest.main()
