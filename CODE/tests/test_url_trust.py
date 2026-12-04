"""Unit tests for GCE-004: ATS hostname and redirect trust."""
from __future__ import annotations

import unittest

from src.agents.ats_flow import detect_adapter
from src.etl.ats_adapters import detect_ats
from src.etl.intake import ats_identity
from src.etl.url_trust import (
    classify_trusted_ats_host,
    is_private_or_local_host,
    is_trusted_ats_url,
    is_trusted_subdomain,
    normalize_host,
    validate_redirect_hop,
)


class UrlTrustTests(unittest.TestCase):
    def test_reproduced_lookalikes_rejected(self) -> None:
        """Criterion 1: Three reproduced lookalikes rejected."""
        lookalikes = [
            "https://greenhouse.io.attacker.com/jobs/123",
            "https://fakegreenhouse.io/jobs/123",
            "https://evil-lever.co/acme/job/1",
            "https://lever.co.phish.org/apply",
            "https://notashbyhq.com/embed",
            "https://ashbyhq.com.malicious.net/post",
            "https://myworkdayjobs.com.attacker.com/en-US/job/1",
            "https://notmyworkdayjobs.com/job/1",
        ]
        for url in lookalikes:
            with self.subTest(url=url):
                self.assertIsNone(classify_trusted_ats_host(url))
                self.assertFalse(is_trusted_ats_url(url))
                self.assertIsNone(detect_adapter(url))
                self.assertIsNone(detect_ats(url))
                self.assertIsNone(ats_identity(url))

    def test_legitimate_hosts_preserved(self) -> None:
        """Criterion 2: Legitimate hosts preserved across all adapters."""
        legit = [
            ("https://boards.greenhouse.io/stripe/jobs/1", "greenhouse"),
            ("https://job-boards.greenhouse.io/acme/jobs/42", "greenhouse"),
            ("https://greenhouse.io/jobs/1", "greenhouse"),
            ("https://jobs.lever.co/spotify/abc-123", "lever"),
            ("https://lever.co/postings", "lever"),
            ("https://jobs.ashbyhq.com/openai/xyz", "ashby"),
            ("https://ashbyhq.com/careers", "ashby"),
            ("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/1", "workday"),
            ("https://myworkdayjobs.com/job/1", "workday"),
        ]
        for url, expected_ats in legit:
            with self.subTest(url=url):
                detected = classify_trusted_ats_host(url)
                self.assertEqual(detected, expected_ats)
                self.assertTrue(is_trusted_ats_url(url, expected_ats))
                adapter = detect_adapter(url)
                self.assertIsNotNone(adapter)
                assert adapter is not None
                self.assertEqual(adapter.name, expected_ats)
                self.assertEqual(detect_ats(url), expected_ats)

    def test_flow_adapter_requires_same_absolute_url_as_shared_classifier(self) -> None:
        url = "https://JOBS.LEVER.CO:443/acme/job"
        self.assertEqual(classify_trusted_ats_host(url), "lever")
        adapter = detect_adapter(url)
        self.assertIsNotNone(adapter)
        self.assertEqual(adapter.name, "lever")
        self.assertIsNone(detect_adapter("//jobs.lever.co/acme/job"))

    def test_dot_delimited_subdomain_and_trailing_dots(self) -> None:
        """Criterion 4: Exact host or dot-delimited subdomain matching."""
        # Ambiguous authorities are rejected, never repaired into trusted hosts.
        self.assertEqual(normalize_host("boards.greenhouse.io."), "")
        self.assertFalse(is_trusted_subdomain("boards.greenhouse.io.", "greenhouse.io"))
        self.assertTrue(is_trusted_subdomain("deep.sub.boards.greenhouse.io", "greenhouse.io"))

        # Non-dot-delimited prefix rejected
        self.assertFalse(is_trusted_subdomain("notgreenhouse.io", "greenhouse.io"))
        self.assertFalse(is_trusted_subdomain("evilgreenhouse.io", "greenhouse.io"))
        self.assertFalse(is_trusted_subdomain("fakelever.co", "lever.co"))

    def test_explicit_ports_use_unambiguous_authority_syntax(self) -> None:
        self.assertEqual(normalize_host("https://jobs.lever.co:443/acme/job"), "jobs.lever.co")
        self.assertEqual(normalize_host("https://jobs.lever.co:/acme/job"), "")

    def test_userinfo_rejected(self) -> None:
        """Reject URLs embedding userinfo (credential stuffing / trick)."""
        bad = "https://admin:pass@boards.greenhouse.io/jobs/1"
        self.assertIsNone(classify_trusted_ats_host(bad))
        self.assertFalse(is_trusted_ats_url(bad))

    def test_private_and_local_addresses_rejected(self) -> None:
        """SSRF protection: private, loopback, and cloud metadata IPs rejected."""
        private_ips = [
            "127.0.0.1",
            "localhost",
            "169.254.169.254",  # AWS metadata
            "10.0.0.1",
            "192.168.1.1",
            "172.16.0.1",
            "::1",
            "0.0.0.0",
        ]
        for host in private_ips:
            with self.subTest(host=host):
                self.assertTrue(is_private_or_local_host(host))
                self.assertIsNone(classify_trusted_ats_host(f"https://{host}/apply"))

    def test_redirect_hop_validation(self) -> None:
        """Criterion 5: Redirect hops rechecked for SSRF and valid schemes."""
        origin = "https://boards.greenhouse.io/acme/jobs/1"

        # Valid relative redirect
        target = validate_redirect_hop(origin, "/acme/jobs/1/apply")
        self.assertEqual(target, "https://boards.greenhouse.io/acme/jobs/1/apply")

        # Valid absolute redirect
        target = validate_redirect_hop(origin, "https://job-boards.greenhouse.io/acme/jobs/1")
        self.assertEqual(target, "https://job-boards.greenhouse.io/acme/jobs/1")

        # Unsafe redirect to private IP / localhost
        self.assertIsNone(validate_redirect_hop(origin, "http://127.0.0.1/evil"))
        self.assertIsNone(validate_redirect_hop(origin, "http://localhost:8080/"))
        self.assertIsNone(validate_redirect_hop(origin, "http://169.254.169.254/latest/meta-data/"))

        # Unsafe non-http schemes
        self.assertIsNone(validate_redirect_hop(origin, "javascript:alert(1)"))
        self.assertIsNone(validate_redirect_hop(origin, "file:///etc/passwd"))
        self.assertIsNone(validate_redirect_hop(origin, "data:text/html,<h1>test</h1>"))

        # Userinfo in redirect
        self.assertIsNone(validate_redirect_hop(origin, "https://user:pass@attacker.com/"))


if __name__ == "__main__":
    unittest.main()
