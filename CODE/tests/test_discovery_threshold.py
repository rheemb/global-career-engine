"""Threshold read-path tests (stage-7 §2.4 + §3).

Regression guards for the falsy-coercion defect: both read sites used
``settings.get("score_threshold") or 60``, so an operator threshold of 0
(validation allows 0–100) silently became 60 — and the fallback disagreed
with ``DEFAULTS`` (50). Fully offline: fake scoring config, injected
fetcher, temp-DB store, settings patched at the import site.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.db.workflow_store import WorkflowStore
from src.etl.discovery.ledger import merge_hits
from src.etl.discovery.providers.base import DiscoveryHit
from src.etl.discovery.runner import run_discovery
from src.workflow import discovery_settings


def _hit(url: str, title: str = "Untitled role") -> DiscoveryHit:
    return DiscoveryHit(
        title=title,
        company="Amgen",
        location="Boston, MA",
        listing_url=url,
        source="linkedin",
        posted_age_hours=2,
    )


# empty scoring config → every hit scores 0, so the threshold decides alone
_ZERO_SCORING = {"scores": {}, "priority": {}}


class LedgerThresholdTests(unittest.TestCase):
    """merge_hits resolves the threshold itself when ``threshold=None``."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "threshold.sqlite")

    def _merge(self) -> dict:
        return merge_hits(
            [_hit("https://www.linkedin.com/jobs/view/0")],
            store=self.store,
            profile_id="p",
            run_id="r",
            country="US",
            threshold=None,  # ← exercise the settings read path
            fetcher=lambda url: None,
            scoring_config=_ZERO_SCORING,
            role_keywords=["data engineer"],
        )

    def test_zero_threshold_is_honored(self) -> None:
        # stage-7 §2.4: `or 60` used to coerce a valid 0 into 60 → skipped
        with mock.patch(
            "src.workflow.discovery_settings.load_discovery_settings",
            return_value={"score_threshold": 0},
        ):
            counts = self._merge()
        self.assertEqual(counts["new"], 1)
        self.assertEqual(counts["skipped"], 0)
        self.assertEqual(len(self.store.list_discovery_jobs("new")), 1)

    def test_missing_key_falls_back_to_defaults_not_60(self) -> None:
        with mock.patch(
            "src.workflow.discovery_settings.load_discovery_settings",
            return_value={},
        ):
            counts = self._merge()
        self.assertEqual(counts["skipped"], 1)
        skipped = self.store.list_discovery_jobs("skipped")
        self.assertEqual(len(skipped), 1)
        # DEFAULTS["score_threshold"] is 50 — never the stale 60 fallback
        self.assertIn("threshold 50", skipped[0]["skip_reason"])


class RunnerThresholdTests(unittest.TestCase):
    """run_discovery without an explicit ``threshold`` reads settings."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "runner_threshold.sqlite")
        self.profile = {
            "profile_id": "data-engineer-us",
            "role_query": "data engineer",
            "country_code": "US",
            "country_name": "usa",
            "posted_within_hours": 24,
            "sites": '["linkedin"]',
            "enabled": 1,
        }

    def _run(self) -> dict:
        return run_discovery(
            [self.profile],
            "manual",
            self.store,
            mode="free",
            providers_cfg={"jobspy": True, "brave": False},
            provider_overrides={
                "jobspy": lambda request: [_hit("https://www.linkedin.com/jobs/view/1")]
            },
            fetcher=lambda url: None,
            threshold=None,  # ← exercise the settings read path
        )

    def test_runner_honors_zero_threshold(self) -> None:
        with mock.patch(
            "src.etl.discovery.runner.load_discovery_settings",
            return_value={"score_threshold": 0},
        ):
            summary = self._run()
        self.assertEqual(summary["new"], 1)
        self.assertEqual(summary["skipped"], 0)

    def test_runner_falls_back_to_defaults_when_key_absent(self) -> None:
        with mock.patch(
            "src.etl.discovery.runner.load_discovery_settings",
            return_value={},
        ):
            summary = self._run()
        self.assertEqual(summary["skipped"], 1)  # DEFAULTS 50, not 60


class ValidationTests(unittest.TestCase):
    def test_validate_accepts_zero_and_rejects_out_of_range(self) -> None:
        # the validator is the contract the read path must honor: 0 is legal
        self.assertEqual(discovery_settings._validate({"score_threshold": 0}), {"score_threshold": 0})
        self.assertEqual(discovery_settings._validate({"score_threshold": 100}), {"score_threshold": 100})
        with self.assertRaises(ValueError):
            discovery_settings._validate({"score_threshold": -1})
        with self.assertRaises(ValueError):
            discovery_settings._validate({"score_threshold": 101})


if __name__ == "__main__":
    unittest.main()
