"""S4.2: Save All submits a captured snapshot the server enforces."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from db.workflow_store import WorkflowStore
from src.workflow.application_control import answer_questions_batch
from src.workflow.application_questions import ApplicationQuestionService, option_set_hash


def _store() -> WorkflowStore:
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    store = WorkflowStore(Path(tmp.name) / "state.sqlite")
    store._tmp = tmp
    return store


def _question(store, qid, *, wf, options=(), control="textbox", required=1) -> str:
    opts = list(options)
    now = "2026-10-27T00:00:00+00:00"
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO application_questions "
            "(question_id, plan_id, workflow_id, question, kind, status, created_at, browser_field_id, "
            " canonical_key, resolution_status, required, control, options_json, options_hash, updated_at) "
            "VALUES (?, 'prep', ?, ?, 'application_question', 'needs_input', ?, ?, '', 'NEEDS_INPUT', ?, ?, ?, ?, ?)",
            (qid, wf, f"Question {qid}?", now, "f-" + qid, required, control, json.dumps(opts),
             option_set_hash(opts), now),
        )
    return qid


def _hash(store, qid) -> str:
    return str(ApplicationQuestionService(store).get_question(qid)["options_hash"])


class SaveAllSnapshotTests(unittest.TestCase):
    def test_late_question_is_not_saved_by_an_earlier_snapshot(self) -> None:
        store = _store()
        _question(store, "q-shown", wf="wf-A")
        snapshot = {"questions": {"q-shown": _hash(store, "q-shown")}}
        # A question that appears after the operator rendered the form.
        _question(store, "q-late", wf="wf-A")
        status, result = answer_questions_batch(store, None, {
            "workflow_id": "wf-A", "snapshot": snapshot,
            "answers": {"q-shown": {"value": "Yes"}, "q-late": {"value": "Yes"}},
        })
        self.assertEqual(status, 200)
        self.assertEqual(result["results"]["q-late"]["status"], 409)
        self.assertEqual(ApplicationQuestionService(store).get_question("q-late")["status"], "needs_input")
        self.assertEqual(ApplicationQuestionService(store).get_question("q-shown")["status"], "resolved")

    def test_forged_per_entry_workflow_is_rejected(self) -> None:
        store = _store()
        _question(store, "q-A", wf="wf-A")
        _question(store, "q-B", wf="wf-B")
        snapshot = {"questions": {"q-A": _hash(store, "q-A")}}
        status, result = answer_questions_batch(store, None, {
            "workflow_id": "wf-A", "snapshot": snapshot,
            "answers": {"q-A": {"value": "Yes", "workflow_id": "wf-B"}},
        })
        self.assertEqual(result["results"]["q-A"]["status"], 409)
        self.assertEqual(ApplicationQuestionService(store).get_question("q-A")["status"], "needs_input")

    def test_question_from_another_application_is_rejected_even_if_listed(self) -> None:
        store = _store()
        _question(store, "q-B", wf="wf-B")
        snapshot = {"questions": {"q-B": _hash(store, "q-B")}}
        status, result = answer_questions_batch(store, None, {
            "workflow_id": "wf-A", "snapshot": snapshot,
            "answers": {"q-B": {"value": "Yes"}},
        })
        self.assertEqual(result["results"]["q-B"]["status"], 409)
        self.assertEqual(ApplicationQuestionService(store).get_question("q-B")["status"], "needs_input")

    def test_changed_options_are_rejected_per_entry_and_others_still_save(self) -> None:
        store = _store()
        _question(store, "q-opt", wf="wf-A", control="radio", options=["Yes", "No"])
        _question(store, "q-text", wf="wf-A")
        old = _hash(store, "q-opt")
        with store.transaction() as conn:
            conn.execute("UPDATE application_questions SET options_hash=? WHERE question_id='q-opt'",
                         (option_set_hash(["Yes", "No", "Maybe"]),))
        snapshot = {"questions": {"q-opt": old, "q-text": _hash(store, "q-text")}}
        status, result = answer_questions_batch(store, None, {
            "workflow_id": "wf-A", "snapshot": snapshot,
            "answers": {"q-opt": {"value": "Yes"}, "q-text": {"value": "Hello"}},
        })
        self.assertEqual(result["results"]["q-opt"]["status"], 409)
        self.assertEqual(result["results"]["q-text"]["status"], 200)
        self.assertEqual(ApplicationQuestionService(store).get_question("q-opt")["status"], "needs_input")

    def test_blank_required_entry_stays_actionable(self) -> None:
        store = _store()
        _question(store, "q-req", wf="wf-A", required=1)
        snapshot = {"questions": {"q-req": _hash(store, "q-req")}}
        status, result = answer_questions_batch(store, None, {
            "workflow_id": "wf-A", "snapshot": snapshot,
            "answers": {"q-req": {"value": "   "}},
        })
        self.assertNotEqual(result["results"]["q-req"]["status"], 200)
        self.assertEqual(ApplicationQuestionService(store).get_question("q-req")["status"], "needs_input")

    def test_retry_of_a_saved_batch_does_not_duplicate_answers(self) -> None:
        store = _store()
        _question(store, "q-r", wf="wf-A")
        body = {"workflow_id": "wf-A", "snapshot": {"questions": {"q-r": _hash(store, "q-r")}},
                "answers": {"q-r": {"value": "Yes"}}}
        answer_questions_batch(store, None, body)
        answer_questions_batch(store, None, body)
        with store.transaction() as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM human_application_answers WHERE question_id='q-r'").fetchone()["n"]
        self.assertEqual(count, 1)

    def test_two_applications_at_one_company_stay_independent(self) -> None:
        store = _store()
        _question(store, "q-us", wf="wf-US")
        _question(store, "q-nl", wf="wf-NL")
        status, result = answer_questions_batch(store, None, {
            "workflow_id": "wf-US", "snapshot": {"questions": {"q-us": _hash(store, "q-us")}},
            "answers": {"q-us": {"value": "Yes"}},
        })
        self.assertEqual(ApplicationQuestionService(store).get_question("q-nl")["status"], "needs_input")

    def test_snapshot_without_outer_workflow_is_refused(self) -> None:
        store = _store()
        status, result = answer_questions_batch(store, None, {
            "snapshot": {"questions": {}}, "answers": {"q": {"value": "x"}},
        })
        self.assertEqual(status, 400)

    def test_legacy_batch_without_snapshot_is_unchanged(self) -> None:
        store = _store()
        _question(store, "q-legacy", wf="wf-A")
        status, result = answer_questions_batch(store, None, {
            "workflow_id": "wf-A", "answers": {"q-legacy": {"value": "Yes"}},
        })
        self.assertEqual(status, 200)
        self.assertEqual(ApplicationQuestionService(store).get_question("q-legacy")["status"], "resolved")


if __name__ == "__main__":
    unittest.main()
