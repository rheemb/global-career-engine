"""JD Analyzer must extract hard technical skills only (no soft skills)."""

from __future__ import annotations

import unittest

from src.agents.jd_analysis import analyze_jd_text, is_soft_skill
from src.workflow.review import build_jd_snapshot

JD = """Senior Data Engineer - Acme Corp

Requirements:
- Python, AWS, SQL, Spark, Docker
- Strong communication skills
- Ability to work independently
- Team player
- Willingness to travel
- Excellent interpersonal skills

Responsibilities:
- Build ETL pipelines
- Develop REST APIs
- Maintain AWS data infrastructure
"""

SOFT = [
    "communication",
    "ability to work independently",
    "team player",
    "travel",
    "interpersonal",
]


class JDHardSkillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.analysis = analyze_jd_text(JD, job_revision_id="rev1")

    def test_required_skills_are_technical_only(self) -> None:
        required = [
            r for r in self.analysis.requirements
            if r.kind.value == "REQUIRED"
        ]
        blob = " ".join(r.text.lower() for r in required)
        for soft in SOFT:
            self.assertNotIn(soft, blob, f"soft skill leaked: {soft}")
        # The hard-skill requirement is present.
        self.assertTrue(any("python" in r.text.lower() for r in required))

    def test_skills_and_tools_lists_are_technical(self) -> None:
        blob = " ".join([*self.analysis.skills, *self.analysis.tools]).lower()
        for soft in SOFT:
            self.assertNotIn(soft, blob)
        for hard in ("python", "aws", "sql", "spark", "docker"):
            self.assertIn(hard, blob)

    def test_jd_snapshot_contains_only_technical(self) -> None:
        snapshot = build_jd_snapshot(self.analysis)
        self.assertIsNotNone(snapshot)
        skills_blob = " ".join(snapshot["technical_skills"]).lower()
        for soft in SOFT:
            self.assertNotIn(soft, skills_blob)
        self.assertIn("python", skills_blob)
        self.assertIn("aws", skills_blob)
        # Technical responsibilities captured; soft-skills dropped.
        resp_blob = " ".join(snapshot["technical_responsibilities"]).lower()
        self.assertNotIn("travel", resp_blob)

    def test_is_soft_skill(self) -> None:
        self.assertTrue(is_soft_skill("Strong communication skills"))
        self.assertTrue(is_soft_skill("Ability to work independently"))
        self.assertFalse(is_soft_skill("Python and AWS"))

    def test_greenhouse_inline_headings_exclude_compensation_and_application_form(self) -> None:
        text = """What you bring Minimum Requirements: Bachelor's degree and five years of experience.
Education and/or experience must include: Build pipelines using Python, Spark, and Airflow.
Write complex SQL queries. Develop dashboards. Use generative AI and large language models.
Background checks required What we offer Challenging work and a competitive base salary.
Base Pay Range: $141,773.00 - $162,000.00 per year Apply for this job First Name Last Name Email.
Equal Employment Opportunity Information: What is your gender identity?"""

        analysis = analyze_jd_text(text, job_revision_id="greenhouse-inline")

        blob = " ".join(requirement.text.lower() for requirement in analysis.requirements)
        for term in ("python", "spark", "airflow", "sql", "dashboards", "generative ai", "large language models"):
            self.assertIn(term, blob)
        for noise in ("base pay range", "141,773", "first name", "equal employment", "gender identity", "challenging work"):
            self.assertNotIn(noise, blob)

    def test_inline_responsibilities_stop_requirement_section(self) -> None:
        analysis = analyze_jd_text(
            "Requirements: 5+ years with Python and SQL. Responsibilities: Build data pipelines.",
            job_revision_id="inline-headings",
        )
        self.assertEqual(len(analysis.requirements), 1)
        self.assertIn("python", analysis.requirements[0].skills)
        self.assertTrue(any("build data pipelines" in item.lower() for item in analysis.responsibilities))


if __name__ == "__main__":
    unittest.main()
