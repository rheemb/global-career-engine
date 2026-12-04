"""W2 goldens + contracts — evidence & matching truth (gaps G6/G7).

L2 matcher goldens (06-qa-test-strategy §6.1) against the benchmark set:

- **named terms**: every PARTIAL/STRONG match names its ``matched_terms``;
- **thresholds**: a single matched token never clears PARTIAL (it is UNKNOWN);
- **single-token long requirement** that does not match → UNKNOWN (not MISSING);
- **adjacency**: profile-adjacent rows (pharma profile vs pharma-flavored JD,
  finance profile vs insurance JD) match at **PARTIAL with the adjacency path**
  (``healthcare→pharma`` / ``finance→insurance``), never STRONG via peers;
- **profile facts matchable**: ``my_profile.yaml`` facts participate in matching
  (and template records never enter the tailoring evidence set — the profile
  enriches matching, it never auto-creates resume claims).

Also covers the new loader contracts: profile template validation (unknown
keys, malformed YAML), adjacency graph parsing (self-peer, weight range,
vocab-only industries), EvidenceSet ``covers()`` direct vs via-industry, and
the v2 matcher prompt contract (named ``matched_terms`` in the schema).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fixtures_benchmark import FIXTURES, PROFILES, TECHNICAL_JD_IDS
from src.agents.candidate_matching import MATCHER_VERSION, CandidateMatcher, _AdjacencyLookup
from src.agents.evidence.adjacency import (
    AdjacencyError,
    adjacency_path,
    load_adjacency,
    parse_adjacency,
)
from src.agents.evidence.builder import build_evidence_set
from src.agents.evidence.profile_template import (
    ProfileError,
    load_profile_template,
)
from src.agents.jd_analysis import analyze_jd_text
from src.ingestion.candidate_evidence import extract_candidate_evidence
from src.workflow.domain import (
    CandidateEvidence,
    EvidenceVerificationStatus,
    JDAnalysis,
    JDRequirement,
    MatchStatus,
    RequirementKind,
)


def _resume_evidence(text: str, *, doc: str = "resume.docx") -> list[CandidateEvidence]:
    """Parsed resume evidence (verified, like a confirmed base resume)."""
    evidence = extract_candidate_evidence(text, source_document=doc)
    return [
        item.model_copy(update={"verification_status": EvidenceVerificationStatus.VERIFIED})
        for item in evidence
    ]


# --- the W2 profiles (each benchmark row's ``profile``) ----------------------


def _evidence_set_for(profile_id: str):
    fixture = PROFILES[profile_id]
    template = load_profile_template_text(fixture.profile)
    return build_evidence_set(
        template=template,
        resume_evidence=_resume_evidence(RESUME_TEXTS[profile_id]),
        adjacency=load_adjacency(),
    )


def load_profile_template_text(text: str):
    import yaml

    from src.agents.evidence.profile_template import ProfileTemplate, _normalize

    return ProfileTemplate.model_validate(_normalize(yaml.safe_load(text)))


RESUME_TEXTS: dict[str, str] = {
    "data_engineering": (
        "EXPERIENCE\n"
        "- Built scalable ETL pipelines in Python and SQL on Snowflake with dbt, Airflow and Kafka, cutting load time 40%.\n"
        "- Deployed infrastructure with Terraform and Kubernetes on AWS; containerized services with Docker.\n"
        "SKILLS\n"
        "- Spark, MLflow, Tableau, Looker, BigQuery\n"
    ),
    "analytics": (
        "EXPERIENCE\n"
        "- Developed dbt models and Looker dashboards on BigQuery and Snowflake for finance stakeholders.\n"
        "SKILLS\n"
        "- SQL, Python, Tableau, Kafka\n"
    ),
    "pharma": (
        "EXPERIENCE\n"
        "- Built HIPAA-compliant claims data pipelines on Snowflake with SQL and Python for population health.\n"
        "SKILLS\n"
        "- dbt, Airflow\n"
    ),
    "finance": (
        "EXPERIENCE\n"
        "- Automated finance reconciliation across warehouses with SQL and Python, reporting in Tableau and Power BI.\n"
        "SKILLS\n"
        "- Snowflake, Kafka\n"
    ),
}


# ---------------------------------------------------------------------------
# L2 goldens — matcher v2 on the benchmark set
# ---------------------------------------------------------------------------


class MatcherBenchmarkTests(unittest.TestCase):
    """Run matcher v2 over every benchmark JD with its W2 profile evidence."""

    def _match(self, fixture):
        analysis = analyze_jd_text(
            fixture.text,
            job_revision_id=f"rev-{fixture.jd_id}",
            title=fixture.title,
            company=fixture.company,
        )
        evidence_set = _evidence_set_for(fixture.profile)
        return CandidateMatcher(adjacency=evidence_set.adjacency).match(analysis, evidence_set)

    def test_adjacent_industry_rows_match_partial_with_path(self) -> None:
        """The W2 DoD: adjacent rows ≥ PARTIAL with the adjacency path named."""
        cases = {
            "adjacent-pharma": "healthcare→pharma",
            "adjacent-insurance": "finance→insurance",
        }
        for jd_id, expected_path in cases.items():
            with self.subTest(jd=jd_id):
                fixture = next(f for f in FIXTURES if f.jd_id == jd_id)
                match = self._match(fixture)
                adjacency_entries = [e for e in match.entries if e.adjacency_used]
                self.assertTrue(
                    adjacency_entries,
                    f"{jd_id}: no entry matched via adjacency; statuses="
                    f"{[(e.status.value, e.matched_terms) for e in match.entries]}",
                )
                for entry in adjacency_entries:
                    self.assertEqual(entry.status, MatchStatus.PARTIAL)
                    self.assertEqual(entry.adjacency_used, expected_path)
                    self.assertTrue(entry.matched_terms, "adjacency match must name its terms")
                for entry in adjacency_entries:
                    self.assertNotEqual(entry.status, MatchStatus.STRONG)

    def test_every_partial_or_strong_match_names_terms(self) -> None:
        for fixture in FIXTURES:
            with self.subTest(jd=fixture.jd_id):
                match = self._match(fixture)
                for entry in match.entries:
                    if entry.status in {MatchStatus.PARTIAL, MatchStatus.STRONG}:
                        self.assertTrue(
                            entry.matched_terms,
                            f"{fixture.jd_id}/{entry.requirement_id}: unnamed {entry.status.value} match",
                        )

    def test_single_token_long_requirement_is_unknown_when_unmatched(self) -> None:
        """The 'Matched 1 term(s)' bug: one unmatched token is UNKNOWN, not MISSING."""
        fixture = next(f for f in FIXTURES if f.jd_id == "w2-single-term")
        match = self._match(fixture)
        # 'Terraform' IS in the data_engineering profile, so assert the inverse
        # property directly at unit level; the fixture row exercises the real
        # analyzer + matcher pipeline.
        statuses = {e.status for e in match.entries}
        self.assertIn(MatchStatus.STRONG, statuses | {MatchStatus.PARTIAL})
        # Unit-level golden: a long requirement whose single concrete term misses.
        analysis = JDAnalysis(
            job_revision_id="rev-x",
            requirements=[
                JDRequirement(
                    requirement_id="REQ-LONE",
                    text="Demonstrated expertise with GxP is required",
                    kind=RequirementKind.REQUIRED,
                    source_span="Demonstrated expertise with GxP is required",
                    tools=["gxp"],
                )
            ],
        )
        evidence_set = _evidence_set_for("data_engineering")
        lone = CandidateMatcher(adjacency=evidence_set.adjacency).match(analysis, evidence_set)
        self.assertEqual(lone.entries[0].status, MatchStatus.UNKNOWN)
        self.assertEqual(lone.entries[0].matched_terms, [])

    def test_matched_terms_come_from_the_requirement(self) -> None:
        """Named terms must be requirement vocabulary, never invented content."""
        for fixture in FIXTURES:
            analysis = analyze_jd_text(
                fixture.text,
                job_revision_id=f"rev-{fixture.jd_id}",
                title=fixture.title,
                company=fixture.company,
            )
            evidence_set = _evidence_set_for(fixture.profile)
            match = CandidateMatcher(adjacency=evidence_set.adjacency).match(analysis, evidence_set)
            with self.subTest(jd=fixture.jd_id):
                for requirement, entry in zip(analysis.requirements, match.entries):
                    for term in entry.matched_terms:
                        self.assertIn(
                            term.lower(),
                            requirement.text.lower(),
                            f"{fixture.jd_id}: matched term {term!r} not in requirement text",
                        )

    def test_strong_on_key_terms_survives_domain_guard(self) -> None:
        fixture = next(f for f in FIXTURES if f.jd_id == "clean-1")
        match = self._match(fixture)
        strong = [e for e in match.entries if e.status == MatchStatus.STRONG]
        self.assertTrue(strong, "clean-1 vs data_engineering must yield STRONG rows")
        for entry in strong:
            self.assertTrue(entry.matched_terms)

    def test_matcher_version_is_v2(self) -> None:
        fixture = next(f for f in FIXTURES if f.jd_id == "clean-1")
        match = self._match(fixture)
        self.assertEqual(match.matcher_version, "candidate-matcher/v2")
        self.assertEqual(MATCHER_VERSION, "candidate-matcher/v2")


# ---------------------------------------------------------------------------
# Profile template loader (03 §3.4)
# ---------------------------------------------------------------------------


class ProfileTemplateTests(unittest.TestCase):
    def test_load_example_file(self) -> None:
        """The shipped example must load cleanly (it documents the schema)."""
        from src.agents.evidence.profile_template import profile_path

        example = profile_path().with_name("my_profile.example.yaml")
        if not example.exists():
            self.skipTest("example file not shipped")
        template = load_profile_template(example)
        self.assertEqual(template.version, 1)
        self.assertTrue(template.industries)

    def test_missing_file_is_empty_template(self) -> None:
        template = load_profile_template(Path(tempfile.gettempdir()) / "no-such-profile.yaml")
        self.assertEqual(template.industries, [])
        self.assertEqual(template.skills, [])

    def test_unknown_keys_fail_loudly(self) -> None:
        with self.assertRaises(ProfileError):
            load_profile_template_text("version: 1\nskillz: [Python]\n")

    def test_malformed_yaml_fails_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "my_profile.yaml"
            bad.write_text("version: 1\n  bad indentation: [here\n", encoding="utf-8")
            with self.assertRaises(ProfileError):
                load_profile_template(bad)

    def test_pivot_alias_accepted(self) -> None:
        template = load_profile_template_text(
            "version: 1\npivots:\n  - {from: healthcare, to: pharma, rationale: data governance}\n"
        )
        self.assertEqual(template.pivots[0].from_industry, "healthcare")
        self.assertEqual(template.pivots[0].to_industry, "pharma")

    def test_industries_ordered_by_weight(self) -> None:
        template = load_profile_template_text(PROFILES["pharma"].profile)
        self.assertEqual(template.industry_names[0], "healthcare")
        self.assertIn("pharma", template.industry_names)


# ---------------------------------------------------------------------------
# Adjacency graph (03 §3.5)
# ---------------------------------------------------------------------------


class AdjacencyTests(unittest.TestCase):
    def test_spec_families_load(self) -> None:
        graph = load_adjacency()
        self.assertIn("healthcare", graph.families)
        self.assertIn("pharma", graph.families)
        self.assertIn("finance", graph.families)
        self.assertIn("insurance", graph.families)
        self.assertEqual(graph.peers("healthcare"), ["pharma", "clinical_trials", "life_sciences"])
        self.assertEqual(graph.weight("insurance"), 0.6)
        self.assertIn("gxp", [term.lower() for term in graph.hint_terms("pharma")])

    def test_path_label_format(self) -> None:
        self.assertEqual(adjacency_path("healthcare", "pharma"), "healthcare→pharma")

    def test_self_peer_rejected(self) -> None:
        with self.assertRaises(AdjacencyError):
            parse_adjacency({"version": 1, "families": {"pharma": {"peers": ["pharma"], "weight": 0.7}}})

    def test_weight_out_of_range_rejected(self) -> None:
        with self.assertRaises(AdjacencyError):
            parse_adjacency({"version": 1, "families": {"finance": {"peers": ["insurance"], "weight": 1.5}}})

    def test_vocab_only_industry_resolves(self) -> None:
        graph = parse_adjacency({"version": 1, "terms": {"energy": ["smart grid"]}})
        self.assertEqual(graph.hint_terms("energy"), ["smart grid"])

    def test_lookup_finds_peer_vocab_terms(self) -> None:
        graph = load_adjacency()
        lookup = _AdjacencyLookup(["healthcare"], graph)
        hit = lookup.lookup("pharmacovigilance")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "pharma")
        self.assertEqual(hit[1], "healthcare→pharma")
        self.assertIsNone(lookup.lookup("kubernetes"))

    def test_vocab_terms_keep_spaces(self) -> None:
        graph = load_adjacency()
        self.assertIn("regulatory submissions", graph.hint_terms("pharma"))


# ---------------------------------------------------------------------------
# EvidenceSet (C2)
# ---------------------------------------------------------------------------


class EvidenceSetTests(unittest.TestCase):
    def test_template_facts_carry_span_quotes_and_verified_flag(self) -> None:
        evidence_set = _evidence_set_for("pharma")
        template_facts = [f for f in evidence_set.facts if f.source == "template"]
        self.assertTrue(template_facts)
        for fact in template_facts:
            self.assertTrue(fact.span_quote, "span_quote is non-negotiable (C2)")
            self.assertTrue(fact.verified, "profile facts are owner-attested")
            self.assertTrue(fact.fact_id.startswith("fact_"))

    def test_precedence_template_before_resume(self) -> None:
        evidence_set = _evidence_set_for("data_engineering")
        sources = [fact.source for fact in evidence_set.facts]
        self.assertIn("template", sources)
        self.assertIn("resume", sources)
        self.assertEqual(sources.index("template"), 0)

    def test_resume_facts_keep_original_evidence_ids(self) -> None:
        evidence_set = _evidence_set_for("data_engineering")
        resume_facts = [f for f in evidence_set.facts if f.source == "resume"]
        self.assertTrue(resume_facts)
        for fact in resume_facts:
            self.assertTrue(fact.origin.startswith("ev_"))
            self.assertTrue(fact.span_quote)

    def test_covers_direct_and_via_industry(self) -> None:
        evidence_set = _evidence_set_for("pharma")
        covered, via = evidence_set.covers("snowflake")
        self.assertTrue(covered)
        self.assertEqual(via, "")
        # 'gxp' is pharma vocab: the pharma profile's peer lookup covers it via
        # healthcare→pharma adjacency.
        covered, via = evidence_set.covers("gxp")
        self.assertTrue(covered)
        self.assertEqual(via, "pharma")
        covered, _ = evidence_set.covers("kubernetes")
        self.assertFalse(covered)

    def test_template_facts_are_matchable(self) -> None:
        """G7 DoD: profile facts participate in matching."""
        analysis = JDAnalysis(
            job_revision_id="rev-t",
            requirements=[
                JDRequirement(
                    requirement_id="REQ-T",
                    text="Expert Python required",
                    kind=RequirementKind.REQUIRED,
                    source_span="Expert Python required",
                    skills=["python"],
                )
            ],
        )
        evidence_set = _evidence_set_for("data_engineering")
        match = CandidateMatcher(adjacency=evidence_set.adjacency).match(analysis, evidence_set)
        entry = match.entries[0]
        self.assertEqual(entry.status, MatchStatus.STRONG)
        self.assertIn("python", [term.lower() for term in entry.matched_terms])
        self.assertTrue(entry.evidence_ids)

    def test_profile_template_facts_carry_fact_ids_not_ev_ids(self) -> None:
        evidence_set = _evidence_set_for("analytics")
        template_facts = [f for f in evidence_set.facts if f.source == "template"]
        for fact in template_facts:
            self.assertEqual(fact.origin, "")
            self.assertTrue(fact.fact_id.startswith("fact_"))


# ---------------------------------------------------------------------------
# Matcher v2 protocol details
# ---------------------------------------------------------------------------


class MatcherProtocolTests(unittest.TestCase):
    def test_model_named_terms_are_validated(self) -> None:
        """Model-claimed terms outside the requirement's vocabulary are dropped."""
        import json

        class _FakeModel:
            def __init__(self, response: str) -> None:
                self.response = response

            def invoke(self, prompt: object) -> str:
                return self.response

        from src.agents.candidate_matching import _validate_matched_terms

        requirement = JDRequirement(
            requirement_id="REQ-1",
            text="Python and Terraform",
            kind=RequirementKind.REQUIRED,
            source_span="Python and Terraform",
            skills=["python"],
            tools=["terraform"],
        )
        kept = _validate_matched_terms(["python", "terraform", "kubernetes-invented"], requirement)
        self.assertIn("python", kept)
        self.assertIn("terraform", kept)
        self.assertNotIn("kubernetes-invented", kept)

        # Full model path: the fake model claims a match without naming terms;
        # the cited evidence genuinely supports 'python', so names are derived.
        analysis = JDAnalysis(
            job_revision_id="rev-m",
            requirements=[requirement],
        )
        evidence_set = _evidence_set_for("data_engineering")
        from src.agents.candidate_matching import _records_from_evidence_set

        records = _records_from_evidence_set(evidence_set)
        evidence_id = next(r.evidence_id for r in records if "python" in (r.source_quote or "").lower())
        model = _FakeModel(
            json.dumps(
                {
                    "entries": [
                        {
                            "requirement_id": "REQ-1",
                            "status": "STRONG",
                            "evidence_ids": [evidence_id],
                            "matched_terms": [],
                            "rationale": "direct support",
                        }
                    ],
                    "overall": "STRONG",
                    "rationale": "ok",
                }
            )
        )
        match = CandidateMatcher(model=model, adjacency=evidence_set.adjacency).match(
            analysis, evidence_set
        )
        entry = match.entries[0]
        self.assertEqual(entry.status, MatchStatus.STRONG)
        self.assertIn("python", [term.lower() for term in entry.matched_terms])

    def test_model_unnamed_unsupported_match_is_demoted(self) -> None:
        """A claimed STRONG with no real overlap cannot survive (unnamed = banned)."""
        import json

        class _FakeModel:
            def __init__(self, response: str) -> None:
                self.response = response

            def invoke(self, prompt: object) -> str:
                return self.response

        analysis = JDAnalysis(
            job_revision_id="rev-m2",
            requirements=[
                JDRequirement(
                    requirement_id="REQ-1",
                    text="Kafka streaming required",
                    kind=RequirementKind.REQUIRED,
                    source_span="Kafka streaming required",
                    tools=["kafka"],
                )
            ],
        )
        evidence_set = _evidence_set_for("analytics")
        from src.agents.candidate_matching import _records_from_evidence_set

        records = _records_from_evidence_set(evidence_set)
        # Cite an evidence record with zero kafka overlap.
        no_overlap = next(
            (r for r in records if "kafka" not in (r.source_quote or "").lower()),
            None,
        )
        model = _FakeModel(
            json.dumps(
                {
                    "entries": [
                        {
                            "requirement_id": "REQ-1",
                            "status": "STRONG",
                            "evidence_ids": [no_overlap.evidence_id] if no_overlap else [],
                            "matched_terms": [],
                            "rationale": "trust me",
                        }
                    ],
                    "overall": "STRONG",
                    "rationale": "ok",
                }
            )
        )
        match = CandidateMatcher(model=model, adjacency=evidence_set.adjacency).match(
            analysis, evidence_set
        )
        self.assertEqual(match.entries[0].status, MatchStatus.UNKNOWN)

    def test_prompt_schema_bans_unnamed_matches(self) -> None:
        from src.agents import agent_prompts

        prompt = agent_prompts.candidate_match_user(
            [{"requirement_id": "REQ-1", "kind": "REQUIRED", "text": "Python"}],
            [],
        )
        self.assertIn("matched_terms", prompt)
        self.assertIn("MUST list the concrete matched terms", prompt)

    def test_deterministic_run_records_invocation(self) -> None:
        import os

        from src.agents.observability import invocations_path, logging_mode

        if logging_mode() == "off":
            self.skipTest("file logging off")
        before = os.environ.get("GCE_LLM_LOG_DIR")
        log_dir = Path(tempfile.mkdtemp())
        os.environ["GCE_LLM_LOG_DIR"] = str(log_dir)
        try:
            # Force re-resolution of the sink path via a fresh observe call.
            from src.agents.observability import AgentInvocation, observe

            observe(
                AgentInvocation(
                    invocation_id="inv-test",
                    stage="candidate_matching",
                    agent="candidate_matcher",
                    mode="deterministic",
                    parsed_ok=True,
                )
            )
            path = invocations_path()
            self.assertTrue(path.exists())
            self.assertIn("candidate_matching", path.read_text(encoding="utf-8"))
        finally:
            if before is None:
                os.environ.pop("GCE_LLM_LOG_DIR", None)
            else:
                os.environ["GCE_LLM_LOG_DIR"] = before

    def test_empty_evidence_set_still_yields_deterministic_match(self) -> None:
        analysis = JDAnalysis(
            job_revision_id="rev-e",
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
        match = CandidateMatcher().match(analysis, [])
        self.assertEqual(match.entries[0].status, MatchStatus.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
