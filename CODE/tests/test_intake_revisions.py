"""Phase 2 tests for deterministic intake, identity, and revisions.

Port of layoff-pilot/tests/test_intake_revisions.py with imports retargeted to
the new namespace. Hermetic: temporary files/directories only, no network, no
model calls. (The Mini-Google export tests are deferred with that adapter.)
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from etl import intake
from etl.importer import import_jobs, normalize_job


def norm(raw: dict, name: str = "upload.json") -> dict:
    return normalize_job(raw, input_path=Path(name), import_batch="batch-1")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


BASE_JOB = {
    "company": "Acme",
    "job_title": "Data Engineer",
    "apply_url": "https://acme.example/jobs/1",
    "location": "Austin, TX",
    "job_description": "python sql spark pipelines",
    "relevance_score": "4.5",
}


class CanonicalUrlTests(unittest.TestCase):
    def test_strips_tracking_and_keeps_ashby_jid(self) -> None:
        url = "https://www.BasePowerCompany.com/open-roles?utm_source=x&ashby_jid=abc123&b=2&a=1"
        canonical = intake.canonicalize_url(url)
        self.assertIn("ashby_jid=abc123", canonical)
        self.assertNotIn("utm_source", canonical)
        self.assertTrue(canonical.startswith("https://www.basepowercompany.com/open-roles?"))
        self.assertLess(canonical.index("a=1"), canonical.index("ashby_jid=abc123"))
        self.assertLess(canonical.index("ashby_jid=abc123"), canonical.index("b=2"))

    def test_trailing_slash_and_fragment_removed(self) -> None:
        self.assertEqual(
            intake.canonicalize_url("https://Jobs.Example.com/Role/1/#apply"),
            "https://jobs.example.com/Role/1",
        )

    def test_invalid_url_returns_empty(self) -> None:
        self.assertEqual(intake.canonicalize_url("not a url"), "")
        self.assertEqual(intake.canonicalize_url(""), "")


class AtsIdentityTests(unittest.TestCase):
    def test_custom_and_hosted_ashby_collapse(self) -> None:
        custom = "https://www.basepowercompany.com/open-roles?ashby_jid=e0c632cd"
        hosted = "https://jobs.ashbyhq.com/base-power/e0c632cd"
        self.assertEqual(intake.ats_identity(custom), ("ashby", "e0c632cd"))
        self.assertEqual(intake.ats_identity(custom), intake.ats_identity(hosted))

    def test_different_ashby_ids_are_distinct(self) -> None:
        a = intake.ats_identity("https://jobs.ashbyhq.com/base-power/AAA")
        b = intake.ats_identity("https://jobs.ashbyhq.com/base-power/BBB")
        self.assertNotEqual(a, b)

    def test_greenhouse_lever_workday_identities(self) -> None:
        self.assertEqual(intake.ats_identity("https://boards.greenhouse.io/acme/jobs/12345"), ("greenhouse", "12345"))
        self.assertEqual(intake.ats_identity("https://job-boards.greenhouse.io/acme/jobs/99?gh_jid=99"), ("greenhouse", "99"))
        self.assertEqual(intake.ats_identity("https://jobs.lever.co/acme/abc-def-123"), ("lever", "abc-def-123"))
        self.assertEqual(
            intake.ats_identity("https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Data-Engineer_REF123"),
            ("workday", "Data-Engineer_REF123"),
        )

    def test_identity_falls_back_to_canonical_url(self) -> None:
        job = {"url": "https://plain.example/jobs/7?utm_source=x", "company": "P", "title": "T"}
        self.assertEqual(intake.job_identity(job), "url:https://plain.example/jobs/7")


class FingerprintTests(unittest.TestCase):
    def test_operator_fields_ignored(self) -> None:
        base = norm(BASE_JOB)
        variant = dict(base)
        variant["review_status"] = "approved"
        variant["import_batch"] = "another-batch"
        variant["run_id"] = "xyz"
        self.assertEqual(intake.content_fingerprint(base), intake.content_fingerprint(variant))

    def test_content_change_changes_fingerprint(self) -> None:
        base = norm(BASE_JOB)
        changed = norm({**BASE_JOB, "job_description": "python sql kafka"})
        self.assertNotEqual(intake.content_fingerprint(base), intake.content_fingerprint(changed))

    def test_changed_fields_reports_only_asserted_changes(self) -> None:
        base = norm(BASE_JOB)
        sparse = norm({"company": "Acme", "job_title": "Data Engineer", "apply_url": BASE_JOB["apply_url"]})
        self.assertEqual(intake.changed_fields(base, sparse), ())
        changed = norm({**BASE_JOB, "job_description": "python sql kafka"})
        self.assertEqual(intake.changed_fields(base, changed), ("job_description",))


class IngestRevisionTests(unittest.TestCase):
    def test_same_export_twice_has_no_events(self) -> None:
        repo = intake.InMemoryIntakeRepository()
        first_sink = intake.InMemoryEventSink()
        second_sink = intake.InMemoryEventSink()

        first = intake.ingest_jobs([norm(BASE_JOB)], repository=repo, event_sink=first_sink)
        second = intake.ingest_jobs([norm(BASE_JOB)], repository=repo, event_sink=second_sink)

        self.assertEqual((first.created, first.updated, first.unchanged), (1, 0, 0))
        self.assertEqual(len(first_sink.events), 1)
        self.assertEqual((second.created, second.updated, second.unchanged), (0, 0, 1))
        self.assertEqual(second_sink.events, [])
        self.assertEqual(len(repo.load()), 1)

    def test_changed_row_creates_one_revision_and_event(self) -> None:
        repo = intake.InMemoryIntakeRepository()
        intake.ingest_jobs([norm(BASE_JOB)], repository=repo)

        sink = intake.InMemoryEventSink()
        result = intake.ingest_jobs(
            [norm({**BASE_JOB, "job_description": "python sql kafka streaming"})],
            repository=repo,
            event_sink=sink,
        )

        self.assertEqual((result.created, result.updated, result.unchanged), (0, 1, 0))
        self.assertEqual(len(sink.events), 1)
        event = sink.events[0]
        self.assertEqual(event.event_type, "job_updated")
        self.assertEqual(event.previous_revision, 1)
        self.assertEqual(event.revision, 2)
        self.assertIn("job_description", event.changed_fields)

        stored = repo.load()[0]
        self.assertEqual(stored["revision"], 2)
        self.assertEqual(
            stored["content_hash"],
            intake.content_fingerprint(norm({**BASE_JOB, "job_description": "python sql kafka streaming"})),
        )

    def test_different_ashby_ids_are_not_collapsed(self) -> None:
        repo = intake.InMemoryIntakeRepository()
        rows = [
            norm({"company": "Base", "job_title": "Data Engineer", "apply_url": "https://www.basepowercompany.com/open-roles?ashby_jid=AAA"}),
            norm({"company": "Base", "job_title": "Data Engineer", "apply_url": "https://www.basepowercompany.com/open-roles?ashby_jid=BBB"}),
        ]
        result = intake.ingest_jobs(rows, repository=repo)
        self.assertEqual(result.created, 2)
        self.assertEqual(result.duplicates, 0)
        self.assertEqual(len(repo.load()), 2)

    def test_unassociated_custom_and_hosted_ashby_are_distinct(self) -> None:
        repo = intake.InMemoryIntakeRepository()
        custom = norm({"company": "Base", "job_title": "Data Engineer", "apply_url": "https://www.basepowercompany.com/open-roles?ashby_jid=CCC"})
        hosted = norm({"company": "Base", "job_title": "Data Engineer", "apply_url": "https://jobs.ashbyhq.com/base-power/CCC"})
        first = intake.ingest_jobs([custom], repository=repo)
        second = intake.ingest_jobs([hosted], repository=repo)
        self.assertEqual(first.created, 1)
        self.assertEqual((second.created, second.unchanged), (1, 0))
        self.assertEqual(len(repo.load()), 2)

    def test_within_batch_duplicates_counted_once(self) -> None:
        repo = intake.InMemoryIntakeRepository()
        result = intake.ingest_jobs([norm(BASE_JOB), norm(BASE_JOB)], repository=repo)
        self.assertEqual(result.created, 1)
        self.assertEqual(result.duplicates, 1)
        self.assertEqual(len(repo.load()), 1)

    def test_incomplete_rows_are_invalid_and_emit_nothing(self) -> None:
        repo = intake.InMemoryIntakeRepository()
        sink = intake.InMemoryEventSink()
        rows = [
            norm({"job_title": "No Company", "apply_url": "https://acme.example/1"}),
            norm({"company": "Acme", "apply_url": "https://acme.example/2"}),
            norm({"company": "Acme", "job_title": "No URL"}),
            norm({"company": "Acme", "job_title": "Bad URL", "apply_url": "ftp://acme.example/3"}),
        ]
        result = intake.ingest_jobs(rows, repository=repo, event_sink=sink)
        self.assertEqual(result.invalid, 4)
        self.assertEqual(result.created, 0)
        self.assertEqual(repo.load(), [])
        self.assertEqual(sink.events, [])

    def test_sparse_existing_record_becomes_a_change(self) -> None:
        repo = intake.InMemoryIntakeRepository(
            [{"company": "Acme", "title": "Data Engineer", "url": "https://acme.example/jobs/1", "review_status": "approved"}]
        )
        sink = intake.InMemoryEventSink()
        result = intake.ingest_jobs([norm(BASE_JOB)], repository=repo, event_sink=sink)
        stored = repo.load()[0]
        self.assertEqual(result.updated, 1)
        self.assertEqual(stored["revision"], 2)
        self.assertTrue(stored["content_hash"])
        self.assertEqual(len(sink.events), 1)

    def test_unchanged_reimport_backfills_hash_and_revision(self) -> None:
        existing = dict(norm(BASE_JOB))
        existing.pop("content_hash", None)
        existing.pop("revision", None)
        existing["review_status"] = "approved"
        repo = intake.InMemoryIntakeRepository([existing])
        sink = intake.InMemoryEventSink()

        result = intake.ingest_jobs([norm(BASE_JOB)], repository=repo, event_sink=sink)

        self.assertEqual((result.created, result.updated, result.unchanged), (0, 0, 1))
        self.assertEqual(sink.events, [])
        stored = repo.load()[0]
        self.assertEqual(stored["revision"], 1)
        self.assertTrue(stored["content_hash"])
        self.assertEqual(stored["review_status"], "approved")


class ReviewPreservationTests(unittest.TestCase):
    def _approved_repo(self) -> intake.InMemoryIntakeRepository:
        repo = intake.InMemoryIntakeRepository()
        intake.ingest_jobs([norm(BASE_JOB)], repository=repo)
        records = repo.load()
        records[0]["review_status"] = "approved"
        repo.save(records)
        return repo

    def test_unchanged_reimport_preserves_reviewed_status(self) -> None:
        repo = self._approved_repo()
        result = intake.ingest_jobs([norm(BASE_JOB)], repository=repo)
        self.assertEqual((result.created, result.updated, result.unchanged), (0, 0, 1))
        self.assertEqual(repo.load()[0]["review_status"], "approved")

    def test_content_update_preserves_reviewed_status(self) -> None:
        repo = self._approved_repo()
        sink = intake.InMemoryEventSink()
        result = intake.ingest_jobs(
            [norm({**BASE_JOB, "job_description": "python sql kafka"})],
            repository=repo,
            event_sink=sink,
        )
        self.assertEqual(result.updated, 1)
        self.assertEqual(len(sink.events), 1)
        self.assertEqual(repo.load()[0]["review_status"], "approved")


class RepositoryAndSinkTests(unittest.TestCase):
    def test_jsonl_repository_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "candidates.jsonl"
            repo = intake.JsonlIntakeRepository(path)
            intake.ingest_jobs([norm(BASE_JOB)], repository=repo)
            self.assertTrue(path.exists())
            reloaded = intake.JsonlIntakeRepository(path).load()
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0]["company"], "Acme")

    def test_jsonl_event_sink_appends_only_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = intake.JsonlIntakeRepository(Path(td) / "candidates.jsonl")
            sink = intake.JsonlEventSink(Path(td) / "events.jsonl")
            intake.ingest_jobs([norm(BASE_JOB)], repository=repo, event_sink=sink)
            intake.ingest_jobs([norm(BASE_JOB)], repository=repo, event_sink=sink)
            intake.ingest_jobs([norm({**BASE_JOB, "job_description": "changed"})], repository=repo, event_sink=sink)
            lines = read_jsonl(Path(td) / "events.jsonl")
            self.assertEqual([line["event_type"] for line in lines], ["job_created", "job_updated"])


class ImportJobsFileTests(unittest.TestCase):
    def _write(self, td: str, name: str, rows: list[dict]) -> Path:
        path = Path(td) / name
        path.write_text(json.dumps(rows), encoding="utf-8")
        return path

    def test_import_jobs_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_path = self._write(td, "jobs.json", [BASE_JOB])
            output = Path(td) / "discovery_candidates.jsonl"
            first = import_jobs(job_path, output_path=output)
            second = import_jobs(job_path, output_path=output)
            self.assertEqual((first.imported, first.updated), (1, 0))
            self.assertEqual((second.imported, second.updated), (0, 0))
            self.assertEqual(len(read_jsonl(output)), 1)

    def test_import_jobs_reports_changed_row(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "discovery_candidates.jsonl"
            import_jobs(self._write(td, "a.json", [BASE_JOB]), output_path=output)
            changed = self._write(td, "b.json", [{**BASE_JOB, "job_description": "python sql kafka"}])
            result = import_jobs(changed, output_path=output)
            self.assertEqual((result.imported, result.updated), (0, 1))
            self.assertEqual(len(result.events), 1)
            self.assertEqual(result.events[0].event_type, "job_updated")

    def test_same_size_unchanged_rows_are_not_meaningful_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "discovery_candidates.jsonl"
            file_a = self._write(td, "a.json", [{**BASE_JOB, "job_description": "aaaa"}])
            file_b = self._write(td, "b.json", [{**BASE_JOB, "job_description": "bbbb"}])
            self.assertEqual(file_a.stat().st_size, file_b.stat().st_size)

            import_jobs(file_a, output_path=output)
            same = import_jobs(file_a, output_path=output)
            self.assertEqual((same.imported, same.updated), (0, 0))

            different = import_jobs(file_b, output_path=output)
            self.assertEqual((different.imported, different.updated), (0, 1))

    def test_import_jobs_preserves_ashby_jid_and_strips_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "discovery_candidates.jsonl"
            row = {
                "company": "Base",
                "job_title": "Data Engineer",
                "apply_url": "https://www.basepowercompany.com/open-roles?utm_source=email&ashby_jid=KEEP123",
            }
            import_jobs(self._write(td, "base.json", [row]), output_path=output)
            stored = read_jsonl(output)[0]
            self.assertIn("ashby_jid=KEEP123", stored["url"])
            self.assertNotIn("utm_source", stored["url"])

    def test_import_jobs_incomplete_rows_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "discovery_candidates.jsonl"
            rows = [
                {"job_title": "No Company", "apply_url": "https://acme.example/1"},
                {"company": "Acme"},
                {"company": "Acme", "job_title": "Bad", "apply_url": "not-a-url"},
            ]
            result = import_jobs(self._write(td, "bad.json", rows), output_path=output)
            self.assertEqual(result.imported, 0)
            self.assertEqual(result.invalid, 3)
            self.assertEqual(read_jsonl(output), [])


if __name__ == "__main__":
    unittest.main()
