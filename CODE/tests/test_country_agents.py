"""W2.5 goldens + contracts — country agents (G24, doc 09).

DoD (07 W2.5): adding a country = two data files, zero pipeline code (the
benchmark proves it). Goldens (09 §9.4):

- **GB-spelling**: a GB-tailored draft uses British spelling (optimise,
  organisation) on bullets and claims;
- **NL no-photo**: the NL agent's conventions record photo=never (honored by
  construction — the pipeline has no photo source) and appear in
  tailoring_observability;
- **immigration-flag**: a JD mentioning sponsorship/permit vocabulary gets the
  matching requirements flagged ``immigration_relevant`` and the analysis
  records the flagged terms + English-priority note;
- **owner-declaration coverage**: an immigration-flagged requirement is
  covered by the owner's declared work authorization (PARTIAL naming it),
  never scored MISSING, and never invented.

Non-negotiable addendum (09 §9.6): advisors advise, never fabricate —
eligibility comes only from the owner's profile/answers.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.agents.country.advisor import (
    CountryAgentError,
    CountryAdvisor,
    load_countries_yaml_terms,
    parse_country_agent,
)
from src.agents.candidate_matching import CandidateMatcher
from src.agents.jd_analysis import analyze_jd_text, apply_country_context
from src.agents.resume_tailoring import apply_resume_conventions, localize_spelling
from src.agents.evidence.builder import build_evidence_set
from src.agents.evidence.profile_template import ProfileTemplate
from src.agents.evidence.adjacency import AdjacencyGraph
from src.ingestion.candidate_evidence import extract_candidate_evidence
from src.workflow.domain import (
    CandidateEvidence,
    EvidenceVerificationStatus,
    JDAnalysis,
    JDRequirement,
    MatchStatus,
    RequirementKind,
)


# ---------------------------------------------------------------------------
# Advisor loader contracts
# ---------------------------------------------------------------------------


class AdvisorLoaderTests(unittest.TestCase):
    def test_all_five_destinations_load(self) -> None:
        advisor = CountryAdvisor()
        self.assertEqual(advisor.known_destinations(), ["DE", "GB", "IE", "NL", "US"])
        for code in ("US", "NL", "DE", "GB", "IE"):
            profile = advisor.for_destination(code)
            self.assertIsNotNone(profile, code)
            self.assertEqual(profile.country, code)

    def test_unknown_destination_is_none(self) -> None:
        self.assertIsNone(CountryAdvisor().for_destination("XX"))
        self.assertIsNone(CountryAdvisor().for_destination(""))

    def test_countries_yaml_terms_merged(self) -> None:
        advisor = CountryAdvisor()
        profile = advisor.for_destination("NL")
        self.assertIn("visa sponsorship", profile.immigration_terms)
        self.assertIn("highly skilled migrant", profile.immigration_terms)
        self.assertIn("30% ruling", profile.immigration_terms)  # agent-authored
        # GB agent terms + shared terms, deduplicated.
        gb = advisor.for_destination("GB")
        self.assertEqual(len(gb.immigration_terms), len(set(gb.immigration_terms)))
        self.assertIn("skilled worker visa", [t.lower() for t in gb.immigration_terms])

    def test_countries_yaml_terms_loader(self) -> None:
        terms = load_countries_yaml_terms()
        self.assertIn("netherlands", terms)
        self.assertIn("ireland", terms)
        self.assertIn("united_states", terms)
        self.assertTrue(any("LMIA" in t for t in terms["canada"]))

    def test_unknown_keys_rejected(self) -> None:
        with self.assertRaises(CountryAgentError):
            parse_country_agent({"country": "NL", "conventions_x": {}})

    def test_country_code_required(self) -> None:
        with self.assertRaises(CountryAgentError):
            parse_country_agent({"display": "No country"})

    def test_dynamic_code_file_loads_without_code_change(self) -> None:
        """The two-data-files recipe: drop a YAML in, the advisor picks it up."""
        with tempfile.TemporaryDirectory() as tmp:
            agents_dir = Path(tmp) / "country_agents"
            agents_dir.mkdir()
            (agents_dir / "pl.yaml").write_text(
                "version: 1\ncountry: PL\ndisplay: Poland\nresume:\n  region: EU\n  conventions:\n    photo: never\n",
                encoding="utf-8",
            )
            # No countries.yaml here — no shared terms to merge.
            (Path(tmp) / "countries.yaml").write_text("countries: {}\n", encoding="utf-8")
            advisor = CountryAdvisor(config_dir=tmp)
            profile = advisor.for_destination("PL")
            self.assertIsNotNone(profile)
            self.assertEqual(profile.display, "Poland")
            self.assertEqual(profile.conventions.photo, "never")

    def test_new_country_via_files_only_no_pipeline_change(self) -> None:
        """DoD: adding a country = two data files (here: FR), zero code."""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "countries.yaml").write_text(
                "countries:\n  france:\n    immigration_terms: [passeport talent]\n",
                encoding="utf-8",
            )
            agents_dir = Path(tmp) / "country_agents"
            agents_dir.mkdir()
            (agents_dir / "france.yaml").write_text(
                "version: 1\ncountry: FR\ndisplay: France\nresume:\n  region: EU\n"
                "jd_analysis:\n  immigration_signals: [visa sponsorship]\n",
                encoding="utf-8",
            )
            advisor = CountryAdvisor(config_dir=tmp)
            profile = advisor.for_destination("FR")
            self.assertIsNotNone(profile)
            self.assertIn("passeport talent", profile.immigration_terms)
            self.assertIn("visa sponsorship", profile.immigration_terms)


# ---------------------------------------------------------------------------
# Analyzer country context (09 §9.1 injection point 1)
# ---------------------------------------------------------------------------


def _nl_style_jd() -> str:
    return (
        "Senior Data Engineer\n\n"
        "Requirements\n"
        "- 5+ years of experience with Python and SQL\n"
        "- Visa sponsorship available for highly skilled migrant candidates\n"
        "- Experience with Snowflake and dbt\n"
    )


class AnalyzerCountryContextTests(unittest.TestCase):
    def test_immigration_terms_flagged(self) -> None:
        analysis = analyze_jd_text(_nl_style_jd(), job_revision_id="rev-nl")
        advised = apply_country_context(
            analysis,
            destination="NL",
            immigration_terms=["visa sponsorship", "highly skilled migrant", "30% ruling"],
            english_ok=True,
        )
        self.assertEqual(advised.country, "NL")
        self.assertIn("visa sponsorship", advised.immigration_terms)
        self.assertIn("highly skilled migrant", advised.immigration_terms)
        self.assertNotIn("30% ruling", advised.immigration_terms)  # not in the JD
        flagged = [r for r in advised.requirements if r.immigration_relevant]
        self.assertTrue(flagged, "the sponsorship line must be flagged")
        self.assertTrue(
            all("sponsorship" in r.text.lower() or "migrant" in r.text.lower() for r in flagged)
        )
        # Non-immigration requirements stay unflagged.
        unflagged = [r for r in advised.requirements if not r.immigration_relevant]
        self.assertTrue(any("python" in r.text.lower() for r in unflagged))

    def test_english_priority_note(self) -> None:
        analysis = analyze_jd_text(_nl_style_jd(), job_revision_id="rev-nl2")
        advised = apply_country_context(
            analysis, destination="NL", immigration_terms=[], english_ok=True
        )
        self.assertIn("English-first", advised.language_note)
        de = apply_country_context(
            analysis, destination="DE", immigration_terms=[], english_ok=False
        )
        self.assertIn("non-English JD is expected", de.language_note)
        # No destination → no note, no country.
        bare = apply_country_context(analysis, destination="", immigration_terms=[])
        self.assertEqual(bare.language_note, "")
        self.assertEqual(bare.country, "")

    def test_immigration_flagging_without_country_is_inert(self) -> None:
        """No country context → analysis identical to pre-W2.5 behavior."""
        analysis = analyze_jd_text(_nl_style_jd(), job_revision_id="rev-plain")
        self.assertEqual(analysis.country, "")
        self.assertEqual(analysis.immigration_terms, [])
        self.assertFalse(any(r.immigration_relevant for r in analysis.requirements))


# ---------------------------------------------------------------------------
# Tailor conventions (09 §9.1 injection point 2 + §9.2)
# ---------------------------------------------------------------------------


class ResumeConventionsTests(unittest.TestCase):
    def _conventions(self, **overrides):
        from src.agents.country.advisor import ResumeConventions

        values = {"photo": "never", "dob": "never", "spelling": ""}
        values.update(overrides)
        return ResumeConventions(**values)

    def test_gb_spelling_golden(self) -> None:
        """09 §9.4: GB resumes use optimise/analyse/organisation."""
        self.assertEqual(localize_spelling("Optimized data pipelines", "british"), "Optimised data pipelines")
        self.assertEqual(localize_spelling("analyze and organize", "british"), "analyse and organise")
        self.assertEqual(localize_spelling("organization-wide", "british"), "organisation-wide")
        # American spelling is the default (US agent), untouched.
        self.assertEqual(localize_spelling("Optimized data pipelines", ""), "Optimized data pipelines")

    def test_spelling_applies_to_bullets_and_claims(self) -> None:
        from src.agents.resume_tailoring import DraftBullet, DraftSection, ResumeDraft

        draft = ResumeDraft(
            draft_id="d1",
            workflow_id="wf1",
            job_revision_id="rev1",
            sections=[
                DraftSection(
                    name="Experience",
                    bullets=[DraftBullet(text="Optimized ETL pipelines and analyzed costs")],
                )
            ],
        )
        conventions = self._conventions(spelling="british")
        converted = apply_resume_conventions(draft, conventions, country="GB")
        text = converted.sections[0].bullets[0].text
        self.assertEqual(text, "Optimised ETL pipelines and analysed costs")
        # Digest reflects the converted content (deterministic recomputation).
        self.assertNotEqual(converted.digest, draft.digest)
        # Observability records the applied conventions (visible, not silent).
        recorded = converted.tailoring_observability["country_conventions"]
        self.assertEqual(recorded["country"], "GB")
        self.assertEqual(recorded["spelling"], "british")
        self.assertEqual(recorded["photo"], "never")
        self.assertEqual(recorded["dob"], "never")

    def test_nl_no_photo_golden(self) -> None:
        """09 §9.4: NL no-photo convention recorded; never fabricated anyway."""
        advisor = CountryAdvisor()
        conventions = advisor.conventions_for("NL")
        self.assertEqual(conventions.photo, "never")
        self.assertEqual(conventions.dob, "never")
        self.assertEqual(conventions.marital_status, "never")
        # US proves schema generality.
        self.assertEqual(CountryAdvisor().conventions_for("US").photo, "never")


# ---------------------------------------------------------------------------
# Matcher: immigration requirement covered by the owner's declaration
# ---------------------------------------------------------------------------


class ImmigrationMatchingTests(unittest.TestCase):
    def _evidence_set(self):
        resume = (
            "EXPERIENCE\n"
            "- Built ETL pipelines in Python and SQL on Snowflake, cutting load time 40%.\n"
        )
        evidence = extract_candidate_evidence(resume, source_document="resume.docx")
        evidence = [
            item.model_copy(update={"verification_status": EvidenceVerificationStatus.VERIFIED})
            for item in evidence
        ]
        return build_evidence_set(
            template=ProfileTemplate(version=1),
            resume_evidence=evidence,
            adjacency=AdjacencyGraph(version=1),
        )

    def test_flagged_requirement_covered_by_owner_declaration(self) -> None:
        analysis = JDAnalysis(
            job_revision_id="rev-imm",
            requirements=[
                JDRequirement(
                    requirement_id="REQ-IMM",
                    text="Visa sponsorship required for highly skilled migrant status",
                    kind=RequirementKind.REQUIRED,
                    source_span="Visa sponsorship required for highly skilled migrant status",
                    immigration_relevant=True,
                ),
                JDRequirement(
                    requirement_id="REQ-TECH",
                    text="Python and SQL",
                    kind=RequirementKind.REQUIRED,
                    source_span="Python and SQL",
                    skills=["python", "sql"],
                ),
            ],
        )
        matcher = CandidateMatcher()
        match = matcher.match(analysis, self._evidence_set(), answer_seeds={"work_authorization": "Requires sponsorship — IND highly skilled migrant visa"})
        by_id = {e.requirement_id: e for e in match.entries}
        # The owner's declaration covers the immigration requirement (PARTIAL,
        # named) — not MISSING, and never invented by the matcher.
        self.assertEqual(by_id["REQ-IMM"].status, MatchStatus.PARTIAL)
        self.assertIn("work_authorization", by_id["REQ-IMM"].matched_terms)
        self.assertIn("declared work authorization", by_id["REQ-IMM"].rationale)
        # Technical matching is unaffected.
        self.assertEqual(by_id["REQ-TECH"].status, MatchStatus.STRONG)

    def test_flagged_requirement_without_seed_stays_normal(self) -> None:
        analysis = JDAnalysis(
            job_revision_id="rev-imm2",
            requirements=[
                JDRequirement(
                    requirement_id="REQ-IMM",
                    text="Visa sponsorship required",
                    kind=RequirementKind.REQUIRED,
                    source_span="Visa sponsorship required",
                    immigration_relevant=True,
                )
            ],
        )
        match = CandidateMatcher().match(analysis, self._evidence_set())
        # Without an owner declaration the requirement follows the normal path
        # (no evidence → MISSING/UNKNOWN; never a fabricated eligibility).
        self.assertIn(match.entries[0].status, {MatchStatus.MISSING, MatchStatus.UNKNOWN})

    def test_no_answer_seeds_is_fully_backward_compatible(self) -> None:
        analysis = JDAnalysis(
            job_revision_id="rev-imm3",
            requirements=[
                JDRequirement(
                    requirement_id="REQ-1",
                    text="Python required",
                    kind=RequirementKind.REQUIRED,
                    source_span="Python required",
                    skills=["python"],
                )
            ],
        )
        match = CandidateMatcher().match(analysis, self._evidence_set())
        self.assertEqual(match.entries[0].status, MatchStatus.STRONG)


if __name__ == "__main__":
    unittest.main()
