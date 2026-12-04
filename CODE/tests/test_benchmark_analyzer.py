"""W1 benchmark goldens — analyzer v2 against the 10-JD L2 set.

DoD (07 W1): the 10-JD benchmark shows **0 junk requirements** — no benefits,
EEO, or boilerplate line survives into ``requirements`` on any fixture, every
surviving requirement carries a v2 ``category``, and required+preferred
coverage stays non-empty for the 8 technical JDs. Also pins the deterministic
mode badge fields (``mode``, ``excluded_categories``) added in W1.
"""

from __future__ import annotations

import unittest

from fixtures_benchmark import FIXTURES, TECHNICAL_JD_IDS
from src.agents.jd_analysis import CATEGORIES, analyze_jd_text


class AnalyzerBenchmarkTests(unittest.TestCase):
    def _analyze(self, fixture):
        return analyze_jd_text(
            fixture.text,
            job_revision_id=f"rev-{fixture.jd_id}",
            title=fixture.title,
            company=fixture.company,
        )

    def test_zero_junk_requirements_across_all_ten_jds(self) -> None:
        """The W1 DoD: 0 benefits/EEO/boilerplate items in requirements."""
        for fixture in FIXTURES:
            with self.subTest(jd=fixture.jd_id):
                analysis = self._analyze(fixture)
                for requirement in analysis.requirements:
                    self.assertIn(
                        requirement.category,
                        {"requirement", "preferred", "responsibility"},
                        f"{fixture.jd_id}: junk category {requirement.category!r} leaked into requirements: {requirement.text!r}",
                    )
                    if fixture.forbidden_requirement_fragment:
                        self.assertNotIn(
                            fixture.forbidden_requirement_fragment,
                            requirement.text.lower(),
                            f"{fixture.jd_id}: trap text leaked into requirements: {requirement.text!r}",
                        )

    def test_technical_jds_keep_nonempty_requirements(self) -> None:
        for jd_id in TECHNICAL_JD_IDS:
            fixture = next(f for f in FIXTURES if f.jd_id == jd_id)
            with self.subTest(jd=jd_id):
                analysis = self._analyze(fixture)
                technical = [
                    r
                    for r in analysis.requirements
                    if r.kind.value == "REQUIRED" and (r.skills or r.tools)
                ]
                self.assertGreaterEqual(
                    len(technical),
                    fixture.min_technical_requirements,
                    f"{jd_id}: expected >= {fixture.min_technical_requirements} technical requirements, got {[r.text for r in analysis.requirements]}",
                )

    def test_every_requirement_carries_v2_category(self) -> None:
        for fixture in FIXTURES:
            with self.subTest(jd=fixture.jd_id):
                analysis = self._analyze(fixture)
                for requirement in analysis.requirements:
                    self.assertIn(requirement.category, CATEGORIES)
                    self.assertTrue(requirement.requirement_id.startswith("REQ-"))

    def test_benefit_trap_fixture_counts_exclusions(self) -> None:
        """The Visa-JD-class bug is dead AND the exclusion is visible, not silent."""
        fixture = next(f for f in FIXTURES if f.jd_id == "traps-1")
        analysis = self._analyze(fixture)
        self.assertGreaterEqual(analysis.excluded_categories.get("benefits", 0), 1)
        self.assertEqual(analysis.mode, "deterministic")

    def test_eeo_trap_fixture_counts_eeoc_exclusion(self) -> None:
        fixture = next(f for f in FIXTURES if f.jd_id == "traps-2-visa")
        analysis = self._analyze(fixture)
        self.assertGreaterEqual(analysis.excluded_categories.get("eeoc", 0), 1)
        # Sponsorship boilerplate is excluded too.
        self.assertGreaterEqual(analysis.excluded_categories.get("boilerplate", 0), 1)
        # ...while the real technical requirement survives.
        self.assertTrue(any("sql" in r.text.lower() for r in analysis.requirements))

    def test_compensation_trap_fixture_keeps_real_requirements(self) -> None:
        fixture = next(f for f in FIXTURES if f.jd_id == "traps-3")
        analysis = self._analyze(fixture)
        self.assertGreaterEqual(analysis.excluded_categories.get("benefits", 0), 1)
        self.assertTrue(any("terraform" in r.text.lower() for r in analysis.requirements))

    def test_mode_defaults_to_deterministic_on_direct_calls(self) -> None:
        analysis = analyze_jd_text("Requirements: Python required.", job_revision_id="rev-x")
        self.assertEqual(analysis.mode, "deterministic")


if __name__ == "__main__":
    unittest.main()
