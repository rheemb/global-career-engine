from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.db.workflow_store import WorkflowStore
from src.etl.discovery.providers.base import DiscoveryHit, hits_from_job_records
from src.etl.discovery.providers.jobspy_p import JobSpyDiscoveryProvider, build_jobspy_request
from src.etl.discovery.runner import run_discovery
from src.etl.discovery.scopes import begin_import, criteria_revision, latest_request, parse_scope, projection
from src.etl.models import JobRecord
from src.workflow.search_profiles import compile_search_profile, evaluate_hard_filters


class HardFilterCaseTests(unittest.TestCase):
    def test_provider_onsite_suffix_excludes_remote_only_search(self) -> None:
        record = JobRecord(
            job_id="fixture", country="US", company_name="Example",
            job_title="Senior Data Engineer - Analytics (Austin) On-Site",
            source_url="https://jobs.example.test/1", source_type="job_board",
        )
        remote_only = {"remote_only": True}
        hit = hits_from_job_records([record])[0]
        self.assertEqual(hit.filter_evidence["mode_source"], "provider_title")
        self.assertEqual(
            evaluate_hard_filters(remote_only, hit.filter_evidence),
            ("exclude", "mode mismatch: profile=remote, evidence=onsite"),
        )
        for title in ("Data Engineer - Remote or On-Site", "Data Engineer - Not On-Site", "Data Engineer"):
            with self.subTest(title=title):
                hit = hits_from_job_records([record.model_copy(update={"job_title": title})])[0]
                self.assertEqual(
                    evaluate_hard_filters(remote_only, hit.filter_evidence),
                    ("unknown", "mode evidence missing"),
                )

    def test_thirty_profile_evidence_cases(self) -> None:
        cases = [
            ("mode-remote-match", {"mode": "remote", "mode_hard_filter": True}, {"mode": "remote"}, "eligible"),
            ("mode-onsite-match", {"mode": "onsite", "mode_hard_filter": True}, {"work_mode": "on-site"}, "eligible"),
            ("mode-hybrid-match", {"mode": "hybrid", "mode_hard_filter": True}, {"mode": "hybrid"}, "eligible"),
            ("mode-remote-mismatch", {"mode": "remote", "mode_hard_filter": True}, {"mode": "onsite"}, "exclude"),
            ("mode-onsite-mismatch", {"mode": "onsite", "mode_hard_filter": True}, {"mode": "remote"}, "exclude"),
            ("mode-missing", {"mode": "remote", "mode_hard_filter": True}, {}, "unknown"),
            ("country-code-match", {"country": "United States", "country_code": "US", "country_hard_filter": True}, {"country": "US"}, "eligible"),
            ("country-display-match", {"country": "US", "country_hard_filter": True}, {"country_name": "United States"}, "eligible"),
            ("country-mismatch", {"country": "US", "country_hard_filter": True}, {"country": "GB"}, "exclude"),
            ("country-missing", {"country": "US", "country_hard_filter": True}, {}, "unknown"),
            ("country-conflicting", {"country": "US", "country_hard_filter": True}, {"country": ["US", "GB"]}, "unknown"),
            ("salary-inside", {"salary_min": 100000, "salary_max": 150000, "salary_hard_filter": True, "salary_currency": "USD"}, {"salary": {"minimum": 110000, "maximum": 140000, "currency": "USD"}}, "eligible"),
            ("salary-at-floor", {"salary_min": 100000, "salary_hard_filter": True}, {"salary": {"minimum": 100000, "maximum": 120000}}, "eligible"),
            ("salary-at-ceiling", {"salary_max": 150000, "salary_hard_filter": True}, {"salary": {"minimum": 130000, "maximum": 150000}}, "eligible"),
            ("salary-below-floor", {"salary_min": 100000, "salary_hard_filter": True}, {"salary": {"minimum": 70000, "maximum": 90000}}, "exclude"),
            ("salary-above-ceiling", {"salary_max": 150000, "salary_hard_filter": True}, {"salary": {"minimum": 160000, "maximum": 180000}}, "exclude"),
            ("salary-missing", {"salary_min": 100000, "salary_hard_filter": True}, {}, "unknown"),
            ("salary-type-mismatch", {"salary_type": "annual", "salary_hard_filter": True}, {"salary_type": "hourly"}, "exclude"),
            ("salary-type-match", {"salary_type": "annual", "salary_hard_filter": True}, {"salary_type": "annual"}, "eligible"),
            ("salary-currency-missing", {"salary_min": 100000, "salary_hard_filter": True, "salary_currency": "USD"}, {"salary": {"minimum": 110000, "maximum": 130000}}, "unknown"),
            ("salary-currency-conflict", {"salary_min": 100000, "salary_hard_filter": True, "salary_currency": "USD"}, {"salary": {"minimum": 110000, "maximum": 130000, "currency": "GBP"}}, "unknown"),
            ("salary-range-incomplete", {"salary_min": 100000, "salary_hard_filter": True}, {"salary": {"minimum": 90000}}, "unknown"),
            ("authorization-match", {"authorization": "sponsorship available"}, {"authorization": "sponsorship available"}, "eligible"),
            ("authorization-mismatch", {"authorization": "sponsorship available"}, {"authorization": "no sponsorship"}, "exclude"),
            ("authorization-missing", {"authorization": "sponsorship available"}, {}, "unknown"),
            ("exclusion-present", {"exclusions": ["staffing agency"]}, {"text": "Role posted by a staffing agency"}, "exclude"),
            ("exclusion-absent-complete", {"exclusions": ["staffing agency"]}, {"text": "Direct employer role", "text_complete": True}, "eligible"),
            ("exclusion-absent-incomplete", {"exclusions": ["staffing agency"]}, {"text": "Direct employer role", "text_complete": False}, "unknown"),
            ("no-hard-filters", {}, {}, "eligible"),
            ("combined-known-match", {"mode": "remote", "mode_hard_filter": True, "country": "US", "country_hard_filter": True}, {"mode": "remote", "country": "US"}, "eligible"),
        ]
        self.assertEqual(len(cases), 30)
        for label, profile, evidence, expected in cases:
            with self.subTest(case=label):
                status, _reason = evaluate_hard_filters(profile, evidence)
                self.assertEqual(status, expected)

    def test_title_filter_accepts_approved_titles_and_fails_closed(self) -> None:
        cases = [
            ({"title": "Data Engineer"}, {"title": "Senior Data Engineer II"}, "eligible"),
            ({"title": "Data Engineer", "title_alternatives": ["Analytics Engineer"]},
             {"title": "Analytics Engineer"}, "eligible"),
            ({"title": "Data Engineer"}, {"title": "Software Engineer"}, "exclude"),
            ({"title": "Data Engineer"}, {}, "unknown"),
            ({"title": "Data Engineer"}, {"title_candidates": ["Data Engineer", "Software Engineer"]}, "unknown"),
        ]
        for profile, evidence, expected in cases:
            with self.subTest(profile=profile, evidence=evidence):
                status, _reason = evaluate_hard_filters(profile, evidence)
                self.assertEqual(status, expected)

    def test_legacy_role_query_alone_does_not_become_a_new_title_filter(self) -> None:
        status, reason = evaluate_hard_filters(
            {"role_query": "data engineer"}, {"title": "Untitled role"}
        )
        self.assertEqual((status, reason), ("eligible", ""))

    def test_remote_only_requires_matching_mode_evidence(self) -> None:
        cases = [
            ({"remote_only": True}, {"mode": "remote"}, "eligible"),
            ({"remote_only": True}, {"mode": "hybrid"}, "exclude"),
            ({"remote_only": True}, {}, "unknown"),
        ]
        for profile, evidence, expected in cases:
            with self.subTest(profile=profile, evidence=evidence):
                status, _reason = evaluate_hard_filters(profile, evidence)
                self.assertEqual(status, expected)


class DiscoveryHardFilterIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.store = WorkflowStore(Path(self.tmp.name) / "gce014.sqlite")
        self.profile = {
            "profile_id": "remote-us",
            "name": "Remote US",
            "role_query": "data engineer",
            "title": "data engineer",
            "country_code": "US",
            "country": "US",
            "country_hard_filter": True,
            "mode": "remote",
            "mode_hard_filter": True,
            "salary_min": 100000,
            "salary_hard_filter": True,
        }
        self.store.upsert_discovery_profile(self.profile)
        self.profile = self.store.get_discovery_profile(self.profile["profile_id"])

    def _hit(self, evidence: dict, title: str = "Data Engineer") -> DiscoveryHit:
        return DiscoveryHit(
            title=title,
            company="Example",
            location="Boston",
            listing_url="https://jobs.example.test/1",
            source="jobspy",
            posted_age_hours=2,
            filter_evidence=evidence,
        )

    def _run(self, evidence: dict, title: str = "Data Engineer") -> dict:
        return run_discovery(
            [self.profile],
            "manual",
            self.store,
            mode="free",
            providers_cfg={"jobspy": True, "brave": False},
            provider_overrides={"jobspy": lambda _request: [self._hit(evidence, title)]},
            fetcher=lambda _url: None,
            threshold=0,
        )

    def test_runner_skips_unknown_or_unsupported_hard_filter_evidence(self) -> None:
        result = self._run({})
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["skipped"], 1)
        row = self.store.get_discovery_job("https://jobs.example.test/1")
        self.assertIsNotNone(row)
        self.assertEqual(row["verdict"], "skipped")
        self.assertIn("hard-filter: unknown:", row["skip_reason"])
        self.assertEqual(__import__("json").loads(row["meta_json"])["hard_filter"]["status"], "unknown")
        scoped = self.store.list_discovery_jobs("skipped")
        self.assertEqual(len(scoped), 1)

    def test_runner_keeps_supported_matching_evidence_eligible(self) -> None:
        result = self._run({
            "mode": "remote",
            "country": "US",
            "salary": {"minimum": 110000, "maximum": 130000, "currency": "USD"},
            "salary_currency": "USD",
        })
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(len(self.store.list_discovery_jobs("new")), 1)

    def test_runner_uses_provider_title_and_keeps_mismatch_skipped(self) -> None:
        evidence = {
            "mode": "remote",
            "country": "US",
            "salary": {"minimum": 110000, "maximum": 130000, "currency": "USD"},
            "salary_currency": "USD",
        }
        result = self._run(evidence, title="Software Engineer")
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["skipped"], 1)
        row = self.store.get_discovery_job("https://jobs.example.test/1")
        self.assertIsNotNone(row)
        self.assertIn("hard-filter: exclude: title mismatch", row["skip_reason"])
        self.assertEqual(__import__("json").loads(row["meta_json"])["hard_filter"]["status"], "exclude")
        with self.assertRaisesRegex(ValueError, "skipped in the requested saved search"):
            begin_import(self.store, row, {"discovery_profile_id": self.profile["profile_id"]})

    def test_filter_skip_is_rechecked_and_cannot_be_imported_from_saved_search(self) -> None:
        self._run({"mode": "remote"})
        row = self.store.get_discovery_job("https://jobs.example.test/1")
        self.assertIsNotNone(row)
        with self.assertRaisesRegex(ValueError, "skipped in the requested saved search"):
            begin_import(self.store, row, {"discovery_profile_id": self.profile["profile_id"]})

    def test_stale_saved_profile_match_cannot_be_imported_after_enabling_hard_filter(self) -> None:
        initial = {
            **self.profile,
            "country_hard_filter": False,
            "mode_hard_filter": False,
            "salary_hard_filter": False,
        }
        self.store.upsert_discovery_profile(initial)
        self.profile = self.store.get_discovery_profile(self.profile["profile_id"])
        self._run({"mode": "remote"})
        row = self.store.get_discovery_job("https://jobs.example.test/1")
        self.assertIsNotNone(row)
        self.assertEqual(row["verdict"], "new")

        updated = {**self.profile, "salary_hard_filter": True}
        self.store.upsert_discovery_profile(updated)
        with self.assertRaisesRegex(ValueError, "criteria changed"):
            begin_import(self.store, row, {"discovery_profile_id": self.profile["profile_id"]})

    def test_legacy_profile_match_without_revision_cannot_be_imported(self) -> None:
        self._run({
            "mode": "remote",
            "country": "US",
            "salary": {"minimum": 110000, "maximum": 130000, "currency": "USD"},
            "salary_currency": "USD",
        })
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE discovery_profile_matches SET criteria_revision='' WHERE profile_id=? AND canonical_apply_url=?",
                (self.profile["profile_id"], "https://jobs.example.test/1"),
            )
        row = self.store.get_discovery_job("https://jobs.example.test/1")
        self.assertIsNotNone(row)
        with self.assertRaisesRegex(ValueError, "criteria changed"):
            begin_import(self.store, row, {"discovery_profile_id": self.profile["profile_id"]})

    def test_migrated_revisionless_match_without_run_cannot_be_imported(self) -> None:
        self._run({"mode": "remote", "country": "US", "salary": {"minimum": 110000, "maximum": 130000}})
        with self.store.transaction() as conn:
            conn.execute("UPDATE discovery_profile_matches SET run_id='',criteria_revision='' WHERE profile_id=?", (self.profile['profile_id'],))
        with self.assertRaisesRegex(ValueError, "criteria changed"):
            begin_import(self.store, self.store.get_discovery_job('https://jobs.example.test/1'),
                         {'discovery_profile_id': self.profile['profile_id']})

    def test_legacy_revisionless_ingestion_cannot_launder_current_profile_revision(self) -> None:
        self._run({'mode':'remote', 'country':'US', 'salary':{'minimum':110000,'maximum':130000}})
        url='https://jobs.example.test/1'
        with self.store.transaction() as conn:
            conn.execute("UPDATE discovery_profile_matches SET run_id='',criteria_revision='' WHERE profile_id=? AND canonical_apply_url=?",
                         (self.profile['profile_id'],url))
        self.store.upsert_discovery_profile({**self.profile, 'salary_min': 140000})
        from src.etl.discovery.ledger import merge_hits
        merge_hits([self._hit({'country':'US','mode':'remote','salary':{'minimum':100000,'maximum':120000}})],
                   store=self.store,profile_id=self.profile['profile_id'],run_id='',profile=None,
                   criteria_revision='',threshold=0,fetcher=lambda _:None)
        with self.store._read() as conn:
            match=conn.execute('SELECT run_id,criteria_revision FROM discovery_profile_matches WHERE profile_id=? AND canonical_apply_url=?',
                               (self.profile['profile_id'],url)).fetchone()
            self.assertEqual(tuple(match),('',''))
        with self.assertRaisesRegex(ValueError,'criteria changed'):
            begin_import(self.store,self.store.get_discovery_job(url),{'discovery_profile_id':self.profile['profile_id']})

    def test_unknown_run_with_proffered_revision_cannot_override_a_current_match(self) -> None:
        self._run({'country':'US','mode':'remote','salary':{'minimum':110000,'maximum':130000}})
        from src.etl.discovery.ledger import merge_hits
        from src.etl.discovery.scopes import criteria_revision
        url='https://jobs.example.test/1'
        with self.store._read() as conn:
            before=dict(conn.execute('SELECT * FROM discovery_profile_matches WHERE profile_id=? AND canonical_apply_url=?',
                                     (self.profile['profile_id'],url)).fetchone())
        merge_hits([self._hit({})],store=self.store,profile_id=self.profile['profile_id'],run_id='unknown-old-run',
                   profile=self.profile,criteria_revision=criteria_revision(self.profile),threshold=0,fetcher=lambda _:None)
        with self.store._read() as conn:
            after=dict(conn.execute('SELECT * FROM discovery_profile_matches WHERE profile_id=? AND canonical_apply_url=?',
                                    (self.profile['profile_id'],url)).fetchone())
            sighting=conn.execute("SELECT criteria_revision FROM discovery_sightings WHERE run_id='unknown-old-run' AND profile_id=?",(self.profile['profile_id'],)).fetchone()
        self.assertEqual(after['run_id'],before['run_id'])
        self.assertEqual(after['criteria_revision'],before['criteria_revision'])
        self.assertEqual(after['verdict'],before['verdict'])
        self.assertEqual(sighting['criteria_revision'],'')

    def test_direct_upsert_current_hash_without_run_is_not_import_authority(self) -> None:
        url='https://jobs.example.test/direct'
        self.store.upsert_discovery_job({'canonical_apply_url':url,'profile_id':self.profile['profile_id'],
            'criteria_revision':criteria_revision(self.profile),'title':'Data Engineer','verdict':'new',
            'sources':['linkedin'],'listing_urls':[url]})
        with self.store._read() as conn:
            match=conn.execute('SELECT criteria_revision,verdict FROM discovery_profile_matches WHERE canonical_apply_url=?',(url,)).fetchone()
            self.assertEqual(tuple(match),('','skipped'))
        with self.assertRaisesRegex(ValueError,'criteria changed'):
            begin_import(self.store,self.store.get_discovery_job(url),{'discovery_profile_id':self.profile['profile_id']})

    def test_verified_destination_does_not_authorize_unassessed_scoped_import(self) -> None:
        from destination_test_support import synthetic_proof
        from src.workflow.ui_server import _discovery_import_one_for, build_ui_workflow_context
        url='https://jobs.example.com/verified-but-unassessed'
        self.store.upsert_discovery_job({'canonical_apply_url':url,'profile_id':self.profile['profile_id'],
            'criteria_revision':criteria_revision(self.profile),'title':'Data Engineer','verdict':'new',
            'sources':['linkedin'],'listing_urls':[url],
            'destination_resolution':synthetic_proof(url).model_dump(mode='json')})
        ctx=build_ui_workflow_context(store=self.store)
        status,payload=_discovery_import_one_for(ctx,self.store.get_discovery_job(url),
            {'discovery_profile_id':self.profile['profile_id']})
        self.assertEqual(status,409)
        self.assertIn('criteria changed',payload['error'])
        self.assertFalse(self.store.list_cases())

    def test_profile_mismatch_cannot_borrow_valid_run_revision(self) -> None:
        from src.etl.discovery.scopes import claim_run
        from src.etl.discovery.ledger import merge_hits
        claimed,_=claim_run(self.store,[self.profile],'synthetic','free',['jobspy'],'2026-11-11T00:00:00+00:00')
        false_profile={**self.profile,'country_hard_filter':False,'salary_hard_filter':False,'mode_hard_filter':False}
        hit=self._hit({'country':'CA','mode':'onsite'})
        counts=merge_hits([hit],store=self.store,profile_id=self.profile['profile_id'],run_id=claimed['run_id'],
                   profile=false_profile,criteria_revision=criteria_revision(self.profile),threshold=0,fetcher=lambda _:None)
        self.assertEqual(counts['found'],1)
        with self.store._read() as conn:
            match=conn.execute('SELECT criteria_revision,verdict FROM discovery_profile_matches WHERE profile_id=? AND canonical_apply_url=?',
                               (self.profile['profile_id'],'https://jobs.example.test/1')).fetchone()
            self.assertIsNotNone(match, {'matches':[tuple(row) for row in conn.execute('SELECT profile_id,canonical_apply_url,criteria_revision,verdict FROM discovery_profile_matches')],
                                         'jobs':[tuple(row) for row in conn.execute('SELECT canonical_apply_url,profile_id FROM discovery_jobs')], 'counts':counts})
            self.assertEqual(tuple(match),('','skipped'))
        with self.assertRaisesRegex(ValueError,'criteria changed'):
            begin_import(self.store,self.store.get_discovery_job('https://jobs.example.test/1'),
                         {'discovery_profile_id':self.profile['profile_id']})

    def test_same_run_duplicate_assessments_preserve_history_and_bind_current_import(self) -> None:
        import json
        from src.etl.discovery.scopes import claim_run
        from src.etl.discovery.ledger import merge_hits
        self.profile=self.store.upsert_discovery_profile({**self.profile,'mode':'','remote_only':False,
            'mode_hard_filter':False,'salary_hard_filter':False})
        run,_=claim_run(self.store,[self.profile],'synthetic','free',['jobspy'],'2026-11-11T00:00:00+00:00')
        url='https://jobs.example.test/1'
        def observe(country):
            merge_hits([self._hit({'country':country} if country else {})],store=self.store,
                profile_id=self.profile['profile_id'],run_id=run['run_id'],profile=self.profile,
                criteria_revision=criteria_revision(self.profile),threshold=0,fetcher=lambda _:None)
        observe('CA')
        with self.assertRaisesRegex(ValueError,'skipped'):
            begin_import(self.store,self.store.get_discovery_job(url),{'discovery_profile_id':self.profile['profile_id']})
        observe('US')
        with self.store._read() as conn:
            statuses=[row['status'] for row in conn.execute('SELECT status FROM discovery_filter_evaluations WHERE canonical_apply_url=? ORDER BY rowid',(url,))]
            sight=conn.execute('SELECT evidence_json FROM discovery_sightings WHERE run_id=? AND canonical_apply_url=? AND run_id NOT LIKE \'destination:%\'',(run['run_id'],url)).fetchone()
            match=conn.execute('SELECT evidence_json FROM discovery_profile_matches WHERE profile_id=? AND canonical_apply_url=?',(self.profile['profile_id'],url)).fetchone()
        self.assertEqual(statuses,['exclude','eligible'])
        self.assertEqual(json.loads(sight['evidence_json'])['filter_evaluation']['status'],'exclude')
        self.assertEqual(json.loads(match['evidence_json'])['filter_evaluation']['status'],'eligible')
        attempt,created=begin_import(self.store,self.store.get_discovery_job(url),{'discovery_profile_id':self.profile['profile_id']})
        self.assertTrue(created)
        self.assertEqual(attempt['run_id'],run['run_id'])
        observe('CA')
        with self.assertRaisesRegex(ValueError,'skipped'):
            begin_import(self.store,self.store.get_discovery_job(url),{'discovery_profile_id':self.profile['profile_id']})
        observe(None)
        with self.store._read() as conn:
            statuses=[row['status'] for row in conn.execute('SELECT status FROM discovery_filter_evaluations WHERE canonical_apply_url=? ORDER BY rowid',(url,))]
        self.assertEqual(statuses,['exclude','eligible','exclude','unknown'])
        with self.assertRaisesRegex(ValueError,'skipped'):
            begin_import(self.store,self.store.get_discovery_job(url),{'discovery_profile_id':self.profile['profile_id']})
        observe('US')
        new,created=begin_import(self.store,self.store.get_discovery_job(url),{'discovery_profile_id':self.profile['profile_id']})
        self.assertTrue(created)
        self.assertNotEqual(new['attempt_id'],attempt['attempt_id'])

    def test_unchanged_saved_run_does_not_claim_stale_request(self) -> None:
        self._run({"mode": "remote"})
        scope = parse_scope(self.store, {'scope': ['profile'], 'profile_id': [self.profile['profile_id']]})
        request = latest_request(self.store, scope)
        self.assertEqual(criteria_revision(request['requests'][0]), scope['criteria_revision'])
        self.assertFalse(request['criteria_stale'])
        self.store.upsert_discovery_profile({**self.profile, 'salary_min': 120000})
        scope = parse_scope(self.store, {'scope': ['profile'], 'profile_id': [self.profile['profile_id']]})
        self.assertTrue(latest_request(self.store, scope)['criteria_stale'])

    def test_delayed_old_run_cannot_replace_current_match_or_import_eligibility(self) -> None:
        original = self.profile
        first = self._run({"mode": "remote"})
        self.store.upsert_discovery_profile({**original, 'salary_min': 120000})
        self.profile = self.store.get_discovery_profile(original['profile_id'])
        second = self._run({"mode": "remote", "country": "US", "salary": {"minimum": 130000, "maximum": 145000}})
        with self.store._read() as conn:
            before = dict(conn.execute('SELECT * FROM discovery_profile_matches WHERE profile_id=?', (original['profile_id'],)).fetchone())
        # Simulate a delayed first-generation result, including its old revision.
        from src.etl.discovery.ledger import merge_hits
        merge_hits([self._hit({"mode": "remote"})], store=self.store, profile_id=original['profile_id'],
                   run_id=first['run_id'], profile=original, criteria_revision=criteria_revision(original),
                   threshold=0, fetcher=lambda _url: None)
        with self.store._read() as conn:
            after = dict(conn.execute('SELECT * FROM discovery_profile_matches WHERE profile_id=?', (original['profile_id'],)).fetchone())
            assert conn.execute('SELECT 1 FROM discovery_sightings WHERE run_id=? AND profile_id=?',
                                (first['run_id'], original['profile_id'])).fetchone()
        for key in ('run_id', 'criteria_revision', 'verdict', 'skip_reason'):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after['run_id'], second['run_id'])
        attempt, created = begin_import(self.store, self.store.get_discovery_job('https://jobs.example.test/1'),
                                        {'discovery_profile_id': original['profile_id']})
        self.assertTrue(created)
        self.assertEqual(attempt['run_id'], second['run_id'])

    def test_saved_legacy_role_query_remains_query_only(self) -> None:
        legacy = {'profile_id': 'legacy-title', 'name': 'Legacy', 'role_query': 'data engineer'}
        self.store.upsert_discovery_profile(legacy)
        saved = self.store.get_discovery_profile('legacy-title')
        self.assertEqual(saved['title'], '')
        self.assertEqual(evaluate_hard_filters(saved, {'title': 'Untitled role'})[0], 'eligible')
        self.store.upsert_discovery_profile(saved)
        resaved = self.store.get_discovery_profile('legacy-title')
        self.assertEqual(resaved['title'], '')
        self.assertEqual(evaluate_hard_filters(resaved, {'title': 'Untitled role'})[0], 'eligible')
        self.assertFalse(compile_search_profile(resaved)['hard_filters']['title'])

    def test_unchecked_country_salary_and_query_only_type_are_disclosed(self) -> None:
        from src.etl.discovery.registry import provider_capabilities
        saved = {'role_query': 'data engineer', 'country': 'CA', 'salary_min': 80000,
                 'employment_types': ['full-time']}
        compiled = compile_search_profile(saved)
        self.assertFalse(compiled['hard_filters']['country'])
        self.assertFalse(compiled['hard_filters']['salary'])
        self.assertIn('employment_types', compiled['query_only_fields'])
        self.assertIn('employment_types', provider_capabilities('jobspy', saved)['query_only_fields'])
        self.assertEqual(evaluate_hard_filters(saved, {'country': 'US', 'salary': None,
                                                       'employment_type': 'part-time'})[0], 'eligible')

    def test_unscoped_import_cannot_bypass_a_profile_match(self) -> None:
        self._run({
            "mode": "remote",
            "country": "US",
            "salary": {"minimum": 110000, "maximum": 130000, "currency": "USD"},
            "salary_currency": "USD",
        })
        row = self.store.get_discovery_job("https://jobs.example.test/1")
        self.assertIsNotNone(row)
        row["profile_id"] = ""
        with self.assertRaisesRegex(ValueError, "saved-search profile is required"):
            begin_import(self.store, row, {})

    def test_later_matching_evidence_clears_only_the_automatic_filter_skip(self) -> None:
        first = self._run({})
        matching = {
            "mode": "remote",
            "country": "US",
            "salary": {"minimum": 110000, "maximum": 130000, "currency": "USD"},
            "salary_currency": "USD",
        }
        latest = self._run(matching)
        from src.etl.discovery.scopes import projection

        view = projection(
            self.store,
            {"kind": "profile", "profile_id": self.profile["profile_id"], "run_id": None, "criteria_revision": None},
            tab="new",
        )
        self.assertEqual(view["total"], 1)
        old_run_view = projection(
            self.store,
            {"kind": "run", "profile_id": self.profile["profile_id"], "run_id": first["run_id"], "criteria_revision": None},
            tab="skipped",
        )
        self.assertEqual(old_run_view["total"], 1)
        self.assertIn("eligibility for this run is no longer current", old_run_view["rows"][0]["skip_reason"])
        with self.assertRaisesRegex(ValueError, "different saved-search run"):
            begin_import(
                self.store,
                self.store.get_discovery_job("https://jobs.example.test/1"),
                {
                    "discovery_profile_id": self.profile["profile_id"],
                    "discovery_run_id": first["run_id"],
                },
            )
        attempt, created = begin_import(
            self.store,
            self.store.get_discovery_job("https://jobs.example.test/1"),
            {"discovery_profile_id": self.profile["profile_id"]},
        )
        self.assertTrue(created)
        self.assertEqual(attempt["status"], "extracting")
        self.assertNotEqual(first["run_id"], latest["run_id"])

    def test_missing_country_is_not_promoted_to_us_or_jobspy_worldwide(self) -> None:
        request = build_jobspy_request({"profile_id": "unspecified", "role_query": "data engineer"})
        self.assertEqual(request.country_key, "")
        self.assertEqual(request.country_name, "")
        self.assertEqual(request.indeed_country, "")
        self.assertFalse(request.is_remote)

        calls = []
        provider = JobSpyDiscoveryProvider(scrape_jobs_func=lambda **_kwargs: calls.append(True))
        self.assertEqual(provider.search(request), [])
        self.assertEqual(calls, [])
        self.assertIn("country unspecified", provider.skip_reason)


class QueryCompilerRegressionTests(unittest.TestCase):
    def test_compiler_preserves_primary_and_alternate_title_terms(self) -> None:
        compiled = compile_search_profile({
            "role_query": "data engineer",
            "title_alternatives": ["analytics engineer"],
            "aliases": ["data platform engineer"],
            "curated_synonyms": ["ETL engineer"],
            "skills": ["Python", "SQL"],
        })
        self.assertEqual(compiled["title_terms"], [
            "data engineer", "analytics engineer", "data platform engineer", "ETL engineer",
        ])
        self.assertIn('"data engineer"', compiled["search_query"])
        self.assertIn('("Python" OR "SQL")', compiled["search_query"])

    def test_compiler_does_not_infer_unprovided_title_aliases(self) -> None:
        compiled = compile_search_profile({"role_query": "data engineer"})
        self.assertEqual(compiled["title_terms"], ["data engineer"])
