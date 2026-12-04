"""S4.1: private question drafts stay separate from approved answers."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from db.workflow_store import WorkflowStore
from src.workflow import application_drafts as drafts
from src.workflow.application_drafts import DraftError
from src.workflow.application_questions import ApplicationQuestionService, option_set_hash


def _store(root: Path | None = None) -> WorkflowStore:
    if root is None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(tmp.name)
        store = WorkflowStore(root / "state.sqlite")
        store._tmp = tmp
        return store
    return WorkflowStore(root / "state.sqlite")


def _question(store: WorkflowStore, qid: str, *, control: str, options: list[str], wf: str = "wf-draft") -> dict:
    now = "2026-10-27T00:00:00+00:00"
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO application_questions "
            "(question_id, plan_id, workflow_id, question, kind, status, created_at, browser_field_id, "
            " canonical_key, resolution_status, required, control, options_json, options_hash, updated_at) "
            "VALUES (?, 'prep', ?, 'Pick one?', 'application_question', 'needs_input', ?, 'f1', "
            " '', 'NEEDS_INPUT', 1, ?, ?, ?, ?)",
            (qid, wf, now, control, json.dumps(options), option_set_hash(options), now),
        )
    return ApplicationQuestionService(store).get_question(qid)


class DraftIsolationTests(unittest.TestCase):
    def test_draft_never_writes_an_answer_or_resolves_the_question(self) -> None:
        store = _store()
        q = _question(store, "aq-1", control="textbox", options=[])
        drafts.save_draft(store, q, "half typed", options_hash=q["options_hash"])
        with store.transaction() as conn:
            answers = conn.execute("SELECT COUNT(*) AS n FROM human_application_answers").fetchone()["n"]
        self.assertEqual(answers, 0)
        self.assertEqual(ApplicationQuestionService(store).get_question("aq-1")["status"], "needs_input")

    def test_blank_draft_is_allowed_but_is_not_an_answer(self) -> None:
        store = _store()
        q = _question(store, "aq-2", control="textbox", options=[])
        draft = drafts.save_draft(store, q, "   ", options_hash=q["options_hash"])
        self.assertEqual(draft["value"], "   ")
        with store.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM human_application_answers").fetchone()["n"], 0)


class TypedValueTests(unittest.TestCase):
    def test_multiselect_round_trips_a_real_list(self) -> None:
        store = _store()
        q = _question(store, "aq-m", control="multiselect", options=["Email", "Phone", "Post"])
        drafts.save_draft(store, q, ["Email", "Post"], options_hash=q["options_hash"])
        loaded = drafts.load_draft(store, q)
        self.assertEqual(loaded["value"], ["Email", "Post"])
        self.assertFalse(loaded["stale"])

    def test_checkbox_round_trips_a_boolean(self) -> None:
        store = _store()
        q = _question(store, "aq-c", control="checkbox", options=[])
        drafts.save_draft(store, q, True, options_hash=q["options_hash"])
        self.assertIs(drafts.load_draft(store, q)["value"], True)

    def test_single_choice_rejects_an_off_option_value(self) -> None:
        store = _store()
        q = _question(store, "aq-r", control="radio", options=["Yes", "No"])
        with self.assertRaises(DraftError):
            drafts.save_draft(store, q, "Maybe", options_hash=q["options_hash"])

    def test_list_for_a_single_choice_is_refused(self) -> None:
        store = _store()
        q = _question(store, "aq-s", control="select", options=["Yes", "No"])
        with self.assertRaises(DraftError):
            drafts.save_draft(store, q, ["Yes"], options_hash=q["options_hash"])

    def test_multiselect_refuses_a_duplicate_choice(self) -> None:
        store = _store()
        q = _question(store, "aq-d", control="multiselect", options=["A", "B"])
        with self.assertRaises(DraftError):
            drafts.save_draft(store, q, ["A", "A"], options_hash=q["options_hash"])

    def test_blank_choice_in_a_list_is_refused(self) -> None:
        store = _store()
        q = _question(store, "aq-b", control="multiselect", options=["A", "B"])
        with self.assertRaises(DraftError):
            drafts.save_draft(store, q, ["A", "  "], options_hash=q["options_hash"])


class StaleAndRevisionTests(unittest.TestCase):
    def test_changed_options_flag_the_draft_stale_without_applying_it(self) -> None:
        store = _store()
        q = _question(store, "aq-st", control="radio", options=["Yes", "No"])
        drafts.save_draft(store, q, "Yes", options_hash=q["options_hash"])
        with store.transaction() as conn:
            conn.execute("UPDATE application_questions SET options_hash = ? WHERE question_id = 'aq-st'",
                         (option_set_hash(["Yes", "No", "Maybe"]),))
        changed = ApplicationQuestionService(store).get_question("aq-st")
        loaded = drafts.load_draft(store, changed)
        self.assertTrue(loaded["stale"])
        self.assertEqual(loaded["value"], "Yes")

    def test_each_save_increments_the_revision(self) -> None:
        store = _store()
        q = _question(store, "aq-rev", control="textbox", options=[])
        first = drafts.save_draft(store, q, "a", options_hash=q["options_hash"])
        second = drafts.save_draft(store, q, "ab", options_hash=q["options_hash"])
        self.assertEqual((first["revision"], second["revision"]), (1, 2))

    def test_a_resolved_question_cannot_take_a_new_draft(self) -> None:
        store = _store()
        q = _question(store, "aq-done", control="textbox", options=[])
        with store.transaction() as conn:
            conn.execute("UPDATE application_questions SET status = 'resolved' WHERE question_id = 'aq-done'")
        with self.assertRaises(DraftError):
            drafts.save_draft(store, ApplicationQuestionService(store).get_question("aq-done"), "x",
                              options_hash=q["options_hash"])


class DurabilityTests(unittest.TestCase):
    def test_draft_survives_a_fresh_store_instance(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(tmp.name)
        store = _store(root)
        q = _question(store, "aq-p", control="textarea", options=[])
        drafts.save_draft(store, q, "persist me", options_hash=q["options_hash"])
        fresh = _store(root)
        loaded = drafts.load_draft(fresh, ApplicationQuestionService(fresh).get_question("aq-p"))
        self.assertEqual(loaded["value"], "persist me")
        tmp.cleanup()

    def test_discard_removes_only_the_draft(self) -> None:
        store = _store()
        q = _question(store, "aq-x", control="textbox", options=[])
        drafts.save_draft(store, q, "temp", options_hash=q["options_hash"])
        self.assertTrue(drafts.discard_draft(store, q))
        self.assertIsNone(drafts.load_draft(store, q))
        self.assertEqual(ApplicationQuestionService(store).get_question("aq-x")["status"], "needs_input")


if __name__ == "__main__":
    unittest.main()
