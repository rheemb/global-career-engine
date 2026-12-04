"""Phase 8A: Workday Work Experience / Education policy, offline.

A FakeHistoryBridge emulates the section-scoped snapshot/act tools with
non-sequential portal ids, so the matching, approval, date, degree and
read-back rules are tested without Chromium. Browser behaviour of the JS
actuators is covered by WorkdayHistoryCardsTests in test_browser_tools_live.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any

from src.workflow.browser_bridge import BrowserToolError
from src.workflow.workday_history import (
    EDUCATION,
    EMPLOYMENT,
    DateSyntaxError,
    WorkdayHistoryFiller,
    match_degree,
    parse_date,
)

DEGREES = ["Bachelor of Science", "Master of Science", "Associate of Arts"]
SCHOOLS = ["Penn State University", "Pennsylvania State University"]
FIELDS = ["Mechanical Engineering", "Mechanical Engineering Technology", "Electrical Engineering"]
PAIR = {"employer": "Acme Corp", "title": "Engineer"}


def approved(**fields: Any) -> dict[str, Any]:
    """A record whose every supplied field is human-approved (provenance user_approved)."""
    provenance = {name: {"user_approved": True} for name in fields}
    return {**fields, "provenance": provenance}


def extracted(**fields: Any) -> dict[str, Any]:
    """Resume-extracted values with no approval: matching hints only."""
    return dict(fields)


def card(key: str, kind: str, **values: Any) -> dict[str, Any]:
    names = ("employer", "title", "location", "summary") if kind == EMPLOYMENT else ("institution", "degree", "field", "gpa")
    blank = {name: "" for name in names}
    blank.update({"start_month": "", "start_year": "", "end_month": "", "end_year": ""})
    blank.update({"current": False} if kind == EMPLOYMENT else {})
    blank.update(values)
    has = {name: True for name in names}
    has.update({"start": True, "end": True})
    has.update({"current": True} if kind == EMPLOYMENT else {})
    return {"key": key, "values": blank, "has": has, "required": {}}


class FakeHistoryBridge:
    """Section-scoped Workday emulation. Keys are non-sequential, as on the portal."""

    def __init__(self, *, employment: list[dict] | None = None, education: list[dict] | None = None,
                 present: dict[str, bool] | None = None, supported: bool = True,
                 degree_options: list[str] | None = None, refuse_fields: set[str] | None = None,
                 add_returns_key: bool = True, raise_on: str = "") -> None:
        self.cards: dict[str, list[dict]] = {EMPLOYMENT: list(employment or []), EDUCATION: list(education or [])}
        self.present = present or {EMPLOYMENT: bool(employment), EDUCATION: bool(education)}
        self.supported = supported
        self.degree_options = list(DEGREES if degree_options is None else degree_options)
        self.refuse_fields = set(refuse_fields or ())
        self.add_returns_key = add_returns_key
        self.raise_on = raise_on
        self.acts: list[dict[str, Any]] = []
        self._seq = 100

    def workday_history_snapshot(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "sections": {
                kind: {"present": self.present.get(kind, False), "add_available": True,
                       "cards": copy.deepcopy(self.cards[kind])}
                for kind in (EMPLOYMENT, EDUCATION)
            },
        }

    def _card(self, key: str) -> dict[str, Any]:
        for kind in (EMPLOYMENT, EDUCATION):
            for item in self.cards[kind]:
                if item["key"] == key:
                    return item
        raise AssertionError(f"unknown card {key}")

    def workday_history_act(self, action: dict[str, Any]) -> dict[str, Any]:
        self.acts.append(dict(action))
        if self.raise_on and action["op"] == self.raise_on:
            raise BrowserToolError("control_not_found", "Workday history control missing")
        op = action["op"]
        if op == "add":
            kind = action["section"]
            self._seq += 1
            key = ("workExperience-" if kind == EMPLOYMENT else "education-") + str(self._seq)
            if not self.add_returns_key:
                return {"key": "", "committed": False}
            self.cards[kind].append(card(key, kind))
            return {"key": key, "section": kind, "committed": True}
        target = self._card(action["key"])["values"]
        if op == "set":
            if action["field"] in self.refuse_fields:
                return {"committed": False, "value": target.get(action["field"], "")}
            target[action["field"]] = action["value"]
            return {"committed": True, "value": action["value"]}
        if op == "date":
            which = action["which"]
            target[f"{which}_month"] = str(action["month"])
            target[f"{which}_year"] = str(action["year"])
            return {"committed": True}
        if op == "current":
            target["current"] = bool(action["checked"])
            return {"committed": True, "checked": bool(action["checked"])}
        if op == "options":
            return {"options": list(self.degree_options), "complete": True}
        if op == "choose":
            field, value = action["field"], action["value"]
            if field == "degree":
                ok = value in self.degree_options
                if ok:
                    target["degree"] = value
                return {"committed": ok, "value": target.get("degree", ""), "options": list(self.degree_options)}
            catalog = SCHOOLS if field == "institution" else FIELDS
            if value in catalog:
                target[field] = value
                return {"committed": True, "value": value, "options": list(catalog)}
            return {"committed": False, "value": target.get(field, ""), "options": [c for c in catalog if value.lower() in c.lower()]}
        raise AssertionError(f"unexpected op {op}")

    def ops(self, op: str, *, section: str | None = None) -> list[dict[str, Any]]:
        return [a for a in self.acts if a["op"] == op and (section is None or a.get("section") == section or a.get("section") is None)]


class FakeAnswers:
    """Exact-question replay plus a record of Needs Input rows (mirrors the human-answer index)."""

    def __init__(self, replies: dict[str, str] | None = None, by_prefix: dict[str, str] | None = None) -> None:
        self.replies = dict(replies or {})
        self.by_prefix = dict(by_prefix or {})
        self.recorded: list[str] = []

    def history_answer(self, question: str) -> str | None:
        if question in self.replies:
            return self.replies[question]
        for prefix, value in self.by_prefix.items():
            if question.startswith(prefix):
                return value
        return None

    def record_needs_for(self, field: Any, reason: str, **_: Any) -> bool:
        self.recorded.append(reason)
        return True


APPROVED_JOB_1 = approved(record_id="job-1", employer="Globex", title="Analyst",
                          start_date="03/2015", end_date="12/2018", location="Austin")
APPROVED_JOB_2 = approved(record_id="job-2", employer="Acme Corp", title="Engineer",
                          start_date="06/2019", is_current=True, summary="Built data pipelines.")
APPROVED_EDU = approved(record_id="edu-1", institution="Penn State University", degree="BS",
                        field="Mechanical Engineering", start_date="08/2014", end_date="05/2018",
                        gpa="3.6", gpa_scale="4.0")


def run(bridge: FakeHistoryBridge, *, employment=(), education=(), answers: FakeAnswers | None = None):
    return WorkdayHistoryFiller(bridge, answers=answers, employment=list(employment),
                                education=list(education)).run()


class DatePolicyTests(unittest.TestCase):
    def test_explicit_month_year_forms_and_pre_2000_years(self) -> None:
        self.assertEqual(parse_date("03/2015"), (2015, 3))
        self.assertEqual(parse_date("1998-03"), (1998, 3))
        self.assertEqual(parse_date("Jun 1995"), (1995, 6))
        self.assertEqual(parse_date("06/1997"), (1997, 6))

    def test_year_only_stays_year_only_and_blank_is_none(self) -> None:
        self.assertEqual(parse_date("2014"), (2014, None))
        self.assertIsNone(parse_date(""))
        self.assertIsNone(parse_date("   "))

    def test_unsupported_dates_are_refused_not_guessed(self) -> None:
        for text in ("13/2010", "2010-00", "Smarch 2010", "next year", "5/20"):
            with self.subTest(text=text), self.assertRaises(DateSyntaxError):
                parse_date(text)


class DegreePolicyTests(unittest.TestCase):
    def test_documented_abbreviation_is_equivalent_not_upgraded(self) -> None:
        self.assertEqual(match_degree("BS", ["Bachelor of Science", "Master of Science"]),
                         ("equivalent", "Bachelor of Science"))
        self.assertEqual(match_degree("MS", ["Bachelor of Science"]), ("none", ""))
        self.assertEqual(match_degree("Master of Science", ["Bachelor of Science", "Associate of Arts"]),
                         ("none", ""))

    def test_several_equivalent_options_are_ambiguous(self) -> None:
        self.assertEqual(match_degree("BS", ["Bachelor of Science", "BSc"])[0], "ambiguous")

    def test_exact_text_wins_over_equivalence(self) -> None:
        self.assertEqual(match_degree("Bachelor of Science", ["Bachelor of Science"]), ("exact", "Bachelor of Science"))


class HistoryPolicyTests(unittest.TestCase):
    def test_absent_sections_are_a_clean_no_op(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: False, EDUCATION: False})
        outcome = run(bridge, employment=[APPROVED_JOB_1], education=[APPROVED_EDU])
        self.assertEqual(outcome.status, "absent")
        self.assertEqual(bridge.acts, [])

    def test_unsupported_page_does_not_touch_anything(self) -> None:
        bridge = FakeHistoryBridge(supported=False)
        outcome = run(bridge, employment=[APPROVED_JOB_1])
        self.assertEqual(outcome.status, "unsupported")
        self.assertEqual(bridge.acts, [])

    def test_work_and_education_fill_from_approved_facts_with_section_scoped_adds(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: True})
        outcome = run(bridge, employment=[APPROVED_JOB_1, APPROVED_JOB_2], education=[APPROVED_EDU])
        self.assertEqual(outcome.status, "complete", outcome.needs)
        self.assertEqual(len(bridge.cards[EMPLOYMENT]), 2)
        self.assertEqual(len(bridge.cards[EDUCATION]), 1)
        employers = sorted(c["values"]["employer"] for c in bridge.cards[EMPLOYMENT])
        self.assertEqual(employers, ["Acme Corp", "Globex"])
        school = bridge.cards[EDUCATION][0]["values"]
        self.assertEqual(school["institution"], "Penn State University")
        self.assertEqual(school["degree"], "Bachelor of Science")
        self.assertEqual(school["field"], "Mechanical Engineering")
        self.assertEqual(school["gpa"], "3.6 / 4.0")
        self.assertEqual((school["start_month"], school["start_year"]), ("8", "2014"))
        acme = next(c for c in bridge.cards[EMPLOYMENT] if c["values"]["employer"] == "Acme Corp")
        self.assertTrue(acme["values"]["current"])
        self.assertEqual(acme["values"]["summary"], "Built data pipelines.")
        self.assertEqual(sorted(a["section"] for a in bridge.ops("add")), [EDUCATION, EMPLOYMENT, EMPLOYMENT])

    def test_work_only_never_writes_education(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        outcome = run(bridge, employment=[APPROVED_JOB_1], education=[APPROVED_EDU])
        self.assertEqual(outcome.status, "complete")
        self.assertEqual(bridge.cards[EDUCATION], [])
        self.assertFalse(any(a.get("section") == EDUCATION or a.get("key", "").startswith("education") for a in bridge.acts))

    def test_extracted_facts_are_never_written_without_approval(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        record = extracted(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015")
        outcome = run(bridge, employment=[record])
        self.assertEqual(outcome.status, "needs_input")
        self.assertEqual(bridge.cards[EMPLOYMENT], [])
        self.assertEqual(bridge.acts, [])
        self.assertIn("record to approve", outcome.needs[0].question)

    def test_operator_approval_answer_grants_use_of_extracted_record(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        record = extracted(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015",
                           end_date="12/2018")
        answers = FakeAnswers(by_prefix={"Workday Work Experience record to approve": "Approve as extracted"})
        outcome = run(bridge, employment=[record], answers=answers)
        self.assertEqual(outcome.status, "complete", outcome.needs)
        self.assertEqual(bridge.cards[EMPLOYMENT][0]["values"]["employer"], "Globex")

    def test_rejected_extracted_record_is_excluded_not_written(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        record = extracted(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015")
        answers = FakeAnswers(by_prefix={"Workday Work Experience record to approve": "Do not use this record"})
        outcome = run(bridge, employment=[record], answers=answers)
        self.assertEqual(outcome.status, "complete")
        self.assertEqual(bridge.cards[EMPLOYMENT], [])

    def test_rerun_is_idempotent_and_adds_no_duplicates(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: True})
        first = run(bridge, employment=[APPROVED_JOB_1, APPROVED_JOB_2], education=[APPROVED_EDU])
        self.assertEqual(first.status, "complete", first.needs)
        before = len(bridge.acts)
        second = run(bridge, employment=[APPROVED_JOB_1, APPROVED_JOB_2], education=[APPROVED_EDU])
        self.assertEqual(second.status, "complete", second.needs)
        self.assertEqual(second.actions, 0)
        self.assertEqual(len(bridge.acts), before)
        self.assertEqual(len(bridge.cards[EMPLOYMENT]), 2)
        self.assertEqual(len(bridge.cards[EDUCATION]), 1)

    def test_reordered_non_sequential_portal_ids_match_by_identity_not_index(self) -> None:
        bridge = FakeHistoryBridge(
            employment=[
                card("workExperience-12", EMPLOYMENT, employer="Acme Corp", title="Engineer",
                     start_month="1", start_year="2019", end_month="6", end_year="2021"),
                card("workExperience-3", EMPLOYMENT, employer="Globex", title="Analyst", location="Austin",
                     start_month="3", start_year="2015", end_month="12", end_year="2018"),
            ],
            present={EMPLOYMENT: True, EDUCATION: False},
        )
        acme = approved(record_id="job-2", employer="Acme Corp", title="Engineer", start_date="01/2019", end_date="06/2021")
        outcome = run(bridge, employment=[APPROVED_JOB_1, acme])
        self.assertEqual(outcome.status, "complete", outcome.needs)
        self.assertEqual(bridge.ops("add"), [])
        self.assertEqual(bridge.acts, [])

    def test_partly_populated_matched_card_is_completed_not_duplicated(self) -> None:
        bridge = FakeHistoryBridge(
            employment=[card("workExperience-7", EMPLOYMENT, employer="Globex", title="Analyst")],
            present={EMPLOYMENT: True, EDUCATION: False},
        )
        outcome = run(bridge, employment=[APPROVED_JOB_1])
        self.assertEqual(outcome.status, "complete", outcome.needs)
        self.assertEqual(bridge.ops("add"), [])
        values = bridge.cards[EMPLOYMENT][0]["values"]
        self.assertEqual((values["start_month"], values["start_year"]), ("3", "2015"))
        self.assertEqual((values["end_month"], values["end_year"]), ("12", "2018"))
        self.assertEqual(values["location"], "Austin")

    def test_duplicate_matching_cards_block_without_mutation(self) -> None:
        dup = [card("workExperience-12", EMPLOYMENT, **PAIR, start_month="1", start_year="2019"),
               card("workExperience-13", EMPLOYMENT, **PAIR, start_month="1", start_year="2019")]
        bridge = FakeHistoryBridge(employment=dup, present={EMPLOYMENT: True, EDUCATION: False})
        acme = approved(record_id="job-2", employer="Acme Corp", title="Engineer", start_date="01/2019")
        outcome = run(bridge, employment=[acme])
        self.assertEqual(outcome.status, "needs_input")
        self.assertIn("matches 2", outcome.needs[0].reason)
        self.assertEqual(bridge.acts, [])

    def test_conflicting_portal_value_asks_and_never_overwrites_silently(self) -> None:
        bridge = FakeHistoryBridge(
            employment=[card("workExperience-3", EMPLOYMENT, employer="Globex", title="Analyst",
                             location="Dallas", start_month="3", start_year="2015", end_month="12", end_year="2018")],
            present={EMPLOYMENT: True, EDUCATION: False},
        )
        outcome = run(bridge, employment=[APPROVED_JOB_1])
        self.assertEqual(outcome.status, "needs_input")
        self.assertFalse(any(a["op"] == "set" and a["field"] == "location" for a in bridge.acts))
        self.assertEqual(bridge.cards[EMPLOYMENT][0]["values"]["location"], "Dallas")

    def test_conflict_answer_applies_only_the_chosen_side(self) -> None:
        def build() -> FakeHistoryBridge:
            return FakeHistoryBridge(
                employment=[card("workExperience-3", EMPLOYMENT, employer="Globex", title="Analyst",
                                 location="Dallas", start_month="3", start_year="2015", end_month="12", end_year="2018")],
                present={EMPLOYMENT: True, EDUCATION: False})

        keep = build()
        run(keep, employment=[APPROVED_JOB_1],
            answers=FakeAnswers(by_prefix={"Workday Work Experience: Globex": "Keep portal value"}))
        self.assertEqual(keep.cards[EMPLOYMENT][0]["values"]["location"], "Dallas")
        use = build()
        outcome = run(use, employment=[APPROVED_JOB_1],
                      answers=FakeAnswers(by_prefix={"Workday Work Experience: Globex": "Use approved value"}))
        self.assertEqual(outcome.status, "complete", outcome.needs)
        self.assertEqual(use.cards[EMPLOYMENT][0]["values"]["location"], "Austin")

    def test_current_and_concurrent_roles_are_both_supported(self) -> None:
        current_a = approved(record_id="job-a", employer="Globex", title="Analyst", start_date="03/2015", is_current=True)
        current_b = approved(record_id="job-b", employer="Globex", title="Consultant", start_date="01/2019", is_current=True)
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        outcome = run(bridge, employment=[current_a, current_b])
        self.assertEqual(outcome.status, "complete", outcome.needs)
        self.assertEqual(len(bridge.cards[EMPLOYMENT]), 2)
        self.assertTrue(all(c["values"]["current"] for c in bridge.cards[EMPLOYMENT]))
        self.assertFalse(any(a["op"] == "date" and a["which"] == "end" for a in bridge.acts))

    def test_empty_end_date_is_not_treated_as_current(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        record = approved(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015")
        outcome = run(bridge, employment=[record])
        self.assertEqual(outcome.status, "needs_input")
        self.assertFalse(any(a["op"] == "current" for a in bridge.acts))
        self.assertIn("End date (MM/YYYY), or Current if ongoing", outcome.needs[0].question)

    def test_missing_required_title_is_asked_for_not_guessed(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        record = approved(record_id="job-1", employer="Globex", start_date="03/2015")
        outcome = run(bridge, employment=[record])
        self.assertEqual(outcome.status, "needs_input")
        self.assertEqual(bridge.cards[EMPLOYMENT], [])
        self.assertIn("Job title", outcome.needs[0].question)

    def test_history_replay_is_exact_per_record(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        job_1 = approved(record_id="job-1", employer="Globex", start_date="03/2015", end_date="12/2018")
        job_2 = approved(record_id="job-2", employer="Globex", start_date="03/2015", end_date="12/2018")
        answers = FakeAnswers(replies={"Workday Work Experience: Globex [job-1] — Job title": "Analyst"})
        outcome = run(bridge, employment=[job_1, job_2], answers=answers)
        self.assertEqual(outcome.status, "needs_input")
        self.assertEqual(len(bridge.cards[EMPLOYMENT]), 1)
        self.assertEqual(bridge.cards[EMPLOYMENT][0]["values"]["title"], "Analyst")
        self.assertIn("[job-2]", outcome.needs[0].question)

    def test_year_only_start_date_is_never_expanded_to_a_month(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: False, EDUCATION: True})
        edu = approved(record_id="edu-1", institution="Penn State University", degree="BS", start_date="2014")
        outcome = run(bridge, education=[edu])
        self.assertEqual(outcome.status, "needs_input")
        self.assertFalse(any(a["op"] == "date" and a["which"] == "start" for a in bridge.acts))
        self.assertIn("month and year", outcome.needs[0].question)

    def test_year_only_start_with_approved_month_answer_is_written_as_asked(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: False, EDUCATION: True})
        edu = approved(record_id="edu-1", institution="Penn State University", degree="BS", start_date="2014")
        answers = FakeAnswers(by_prefix={"Workday Education: Penn State University [edu-1] — Start date month": "08/2014"})
        outcome = run(bridge, education=[edu], answers=answers)
        self.assertEqual(outcome.status, "complete", outcome.needs)
        start = bridge.cards[EDUCATION][0]["values"]
        self.assertEqual((start["start_month"], start["start_year"]), ("8", "2014"))

    def test_pre_2000_employment_dates_are_written_exactly(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        old = approved(record_id="job-old", employer="Initech", title="Programmer", start_date="06/1997", end_date="02/1999")
        outcome = run(bridge, employment=[old])
        self.assertEqual(outcome.status, "complete", outcome.needs)
        values = bridge.cards[EMPLOYMENT][0]["values"]
        self.assertEqual((values["start_month"], values["start_year"]), ("6", "1997"))
        self.assertEqual((values["end_month"], values["end_year"]), ("2", "1999"))

    def test_optional_gpa_is_not_invented_and_scale_is_not_inferred(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: False, EDUCATION: True})
        no_gpa = approved(record_id="edu-1", institution="Penn State University", degree="BS",
                          field="Mechanical Engineering", start_date="08/2014")
        run(bridge, education=[no_gpa])
        self.assertFalse(any(a.get("field") == "gpa" for a in bridge.acts))
        bridge = FakeHistoryBridge(present={EMPLOYMENT: False, EDUCATION: True})
        bare = approved(record_id="edu-2", institution="Penn State University", degree="BS",
                        field="Mechanical Engineering", start_date="08/2014", gpa="3.9")
        run(bridge, education=[bare])
        self.assertEqual(bridge.cards[EDUCATION][0]["values"]["gpa"], "3.9")

    def test_degree_with_several_equivalent_options_is_asked_not_guessed(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: False, EDUCATION: True},
                                   degree_options=["Bachelor of Science", "BSc"])
        edu = approved(record_id="edu-1", institution="Penn State University", degree="BS", start_date="08/2014")
        outcome = run(bridge, education=[edu])
        self.assertEqual(outcome.status, "needs_input")
        self.assertFalse(any(a["op"] == "choose" and a["field"] == "degree" for a in bridge.acts))
        self.assertIn("Degree", outcome.needs[0].question)

    def test_degree_is_never_upgraded_to_a_higher_level(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: False, EDUCATION: True},
                                   degree_options=["Bachelor of Science"])
        edu = approved(record_id="edu-1", institution="Penn State University", degree="Master of Science",
                       start_date="08/2014")
        outcome = run(bridge, education=[edu])
        self.assertEqual(outcome.status, "needs_input")
        self.assertFalse(any(a["op"] == "choose" and a["field"] == "degree" for a in bridge.acts))

    def test_school_is_never_substituted_by_a_similar_name(self) -> None:
        bridge = FakeHistoryBridge(
            education=[card("education-16", EDUCATION, institution="Pennsylvania State University")],
            present={EMPLOYMENT: False, EDUCATION: True})
        edu = approved(record_id="edu-1", institution="Penn State University", degree="BS", start_date="08/2014")
        outcome = run(bridge, education=[edu])
        self.assertEqual(outcome.status, "needs_input")
        self.assertFalse(any(a.get("key") == "education-16" and a["op"] != "options" for a in bridge.acts))
        self.assertEqual(bridge.cards[EDUCATION][0]["values"]["institution"], "Pennsylvania State University")
        self.assertEqual(len(bridge.cards[EDUCATION]), 2)
        self.assertIn("does not match an approved record", outcome.needs[0].reason)

    def test_read_back_that_does_not_commit_is_needs_input_not_success(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False}, refuse_fields={"employer"})
        outcome = run(bridge, employment=[APPROVED_JOB_1])
        self.assertEqual(outcome.status, "needs_input")
        self.assertIn("did not verify", outcome.needs[0].reason)

    def test_add_that_does_not_produce_a_card_is_actionable(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False}, add_returns_key=False)
        outcome = run(bridge, employment=[APPROVED_JOB_1])
        self.assertEqual(outcome.status, "needs_input")
        self.assertIn("Add control did not produce a new card", outcome.needs[0].reason)
        self.assertEqual(bridge.cards[EMPLOYMENT], [])

    def test_bridge_tool_error_is_an_honest_need_not_a_crash(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False}, raise_on="date")
        outcome = run(bridge, employment=[APPROVED_JOB_1])
        self.assertEqual(outcome.status, "needs_input")
        self.assertIn("control_not_found", outcome.needs[0].reason)

    def test_unexpected_exceptions_are_not_swallowed(self) -> None:
        class Broken(FakeHistoryBridge):
            def workday_history_act(self, action):
                raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            run(Broken(present={EMPLOYMENT: True, EDUCATION: False}), employment=[APPROVED_JOB_1])


class ReviewRegressionTests(unittest.TestCase):
    """Reviewer reproductions, adapted to the hardenened contract (red-first guard)."""

    def test_manual_end_answer_preserves_month_and_year(self) -> None:
        bridge = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        job = approved(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015", is_current=False)
        question = "Workday Work Experience: Globex — Analyst [job-1] — End date (MM/YYYY), or Current if ongoing"
        outcome = run(bridge, employment=[job], answers=FakeAnswers(replies={question: "12/2018"}))
        values = bridge.cards[EMPLOYMENT][0]["values"]
        self.assertEqual((values["end_month"], values["end_year"]), ("12", "2018"),
                         (outcome.status, values["end_month"], values["end_year"]))

    def test_approved_not_current_cannot_silently_accept_checked_portal_current(self) -> None:
        bridge = FakeHistoryBridge(employment=[card("workExperience-7", EMPLOYMENT, employer="Globex", title="Analyst",
                                                    start_month="3", start_year="2015", current=True)],
                                   present={EMPLOYMENT: True, EDUCATION: False})
        job = approved(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015", is_current=False)
        outcome = run(bridge, employment=[job])
        self.assertEqual(outcome.status, "needs_input")
        self.assertTrue(bridge.cards[EMPLOYMENT][0]["values"]["current"], "nothing was changed before asking")

    def test_two_degrees_cannot_claim_the_same_portal_school_card(self) -> None:
        bridge = FakeHistoryBridge(education=[card("education-16", EDUCATION, institution="Penn State University",
                                                   degree="Bachelor of Science", start_month="8", start_year="2014",
                                                   end_month="5", end_year="2018")],
                                   present={EMPLOYMENT: False, EDUCATION: True})
        first = approved(record_id="edu-1", institution="Penn State University", degree="BS",
                         start_date="08/2014", end_date="05/2018")
        second = approved(record_id="edu-2", institution="Penn State University", degree="MS",
                          start_date="08/2020", end_date="05/2022")
        filler = WorkdayHistoryFiller(bridge, education=[first, second],
                                      answers=FakeAnswers(by_prefix={"Workday Education:": "Keep portal value"}))
        outcome = filler.run()
        assigned = filler.assigned[EDUCATION]
        self.assertEqual(len(set(assigned.values())), len(assigned), (outcome.status, assigned))
        self.assertEqual(len(bridge.cards[EDUCATION]), 2)

    def test_unresolved_second_degree_cannot_fill_the_first_degrees_missing_field(self) -> None:
        bridge = FakeHistoryBridge(education=[card("education-16", EDUCATION, institution="Penn State University",
                                                   degree="Bachelor of Science", start_month="8", start_year="2014",
                                                   end_month="5", end_year="2018")],
                                   present={EMPLOYMENT: False, EDUCATION: True})
        first = approved(record_id="edu-1", institution="Penn State University", degree="BS",
                         start_date="08/2014", end_date="05/2018")
        second = approved(record_id="edu-2", institution="Penn State University", degree="MS", field="Electrical Engineering",
                          start_date="08/2020", end_date="05/2022")
        outcome = run(bridge, education=[first, second])
        portal = bridge.cards[EDUCATION][0]["values"]
        self.assertEqual(portal["field"], "", (outcome.status, portal["degree"], portal["field"]))

    def _employment_with_summary(self, summary: str) -> dict[str, Any]:
        return extracted(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015",
                         end_date="12/2018", summary=summary)

    def test_record_approval_binds_to_the_exact_facts_revision(self) -> None:
        offered_run = WorkdayHistoryFiller(
            FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False}),
            employment=[self._employment_with_summary("Original approved description")],
            answers=FakeAnswers()).run()
        offered = [need.question for need in offered_run.needs]
        self.assertTrue(any("record to approve" in q and "facts " in q for q in offered), offered)
        approval_question = next(q for q in offered if "record to approve" in q)
        # Approval replayed for the OLD facts revision must not authorize changed facts.
        changed = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        outcome = WorkdayHistoryFiller(changed, employment=[self._employment_with_summary("Changed unapproved description")],
                                       answers=FakeAnswers(replies={approval_question: "Approve as extracted"})).run()
        writes = [a for a in changed.acts if a.get("field") == "summary" and "Changed" in str(a.get("value"))]
        self.assertEqual(writes, [], (outcome.status, writes))
        self.assertEqual(outcome.status, "needs_input")
        # Positive control: identical facts replay exactly and are approved.
        same = FakeHistoryBridge(present={EMPLOYMENT: True, EDUCATION: False})
        done = WorkdayHistoryFiller(same, employment=[self._employment_with_summary("Original approved description")],
                                    answers=FakeAnswers(replies={approval_question: "Approve as extracted"})).run()
        written = [a for a in same.acts if a.get("field") == "summary" and "Original" in str(a.get("value"))]
        self.assertEqual(done.status, "complete", done.needs)
        self.assertTrue(written, done.needs)

    def test_missing_required_employment_start_widget_is_not_complete(self) -> None:
        existing = card("workExperience-7", EMPLOYMENT, employer="Globex", title="Analyst", current=True)
        existing["has"]["start"] = False
        bridge = FakeHistoryBridge(employment=[existing], present={EMPLOYMENT: True, EDUCATION: False})
        job = approved(record_id="job-1", employer="Globex", title="Analyst", start_date="03/2015", is_current=True)
        outcome = run(bridge, employment=[job])
        self.assertEqual(outcome.status, "needs_input", "missing mandatory start widget was skipped")

    def test_required_education_date_is_not_treated_as_optional(self) -> None:
        existing = card("education-16", EDUCATION, institution="Penn State University", degree="Bachelor of Science")
        existing["required"]["start"] = True
        bridge = FakeHistoryBridge(education=[existing], present={EMPLOYMENT: False, EDUCATION: True})
        school = approved(record_id="edu-1", institution="Penn State University", degree="BS")
        outcome = run(bridge, education=[school])
        self.assertEqual(outcome.status, "needs_input", "required education date was skipped")


if __name__ == "__main__":
    unittest.main()


class LateMountBridge(FakeHistoryBridge):
    """Saved cards mount only after ``late_reads`` observations (Step 8 defect 1).

    While unmounted the section reports ``loading`` and no cards, like a
    partially hydrated Workday page.
    """

    def __init__(self, late_reads: int, *, loading_forever: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.late_reads = late_reads
        self.loading_forever = loading_forever
        self.reads = 0

    def workday_history_snapshot(self) -> dict[str, Any]:
        self.reads += 1
        snap = super().workday_history_snapshot()
        mounted = self.reads > self.late_reads and not self.loading_forever
        employment = snap["sections"][EMPLOYMENT]
        if not mounted:
            employment["cards"] = []
        employment["loading"] = not mounted
        return snap


class MidRunMountBridge(FakeHistoryBridge):
    """An unrelated saved card mounts after the section first settles (defect 1)."""

    def __init__(self, mount_after: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.mount_after = mount_after
        self.reads = 0

    def workday_history_snapshot(self) -> dict[str, Any]:
        self.reads += 1
        snap = super().workday_history_snapshot()
        if self.reads > self.mount_after:
            snap["sections"][EMPLOYMENT]["cards"].append(
                card("workExperience-16", EMPLOYMENT, employer="Late Mounted", title="Other"))
        return snap


class LateMountedHistoryTests(unittest.TestCase):
    """Defect 1: a partial early snapshot is never the full inventory before Add."""

    RECORD = approved(employer="Synthetic Co", title="Analyst", start_date="01/2020")

    def test_unmarked_empty_shell_does_not_authorize_add_before_saved_cards_mount(self):
        class Unmarked(LateMountBridge):
            def workday_history_snapshot(self):
                snapshot=super().workday_history_snapshot()
                snapshot['sections'][EMPLOYMENT]['loading']=False
                return snapshot
        bridge=Unmarked(8,present={EMPLOYMENT:True,EDUCATION:False},
                        employment=[card('workExperience-8',EMPLOYMENT,employer='Synthetic Co',title='Analyst')])
        WorkdayHistoryFiller(bridge,employment=[self.RECORD],sleep=lambda _s:None).run()
        self.assertEqual([a for a in bridge.acts if a['op']=='add'],[])
        self.assertEqual(len(bridge.cards[EMPLOYMENT]),1)

    def test_late_mounted_saved_card_is_reused_not_added(self) -> None:
        bridge = LateMountBridge(2, employment=[card("workExperience-8", EMPLOYMENT,
                                                    employer="Synthetic Co", title="Analyst")])
        WorkdayHistoryFiller(bridge, employment=[self.RECORD], sleep=lambda _s: None).run()
        self.assertEqual([a for a in bridge.acts if a["op"] == "add"], [])
        self.assertEqual(len(bridge.cards[EMPLOYMENT]), 1)

    def test_section_that_never_settles_is_never_extended(self) -> None:
        bridge = LateMountBridge(0, loading_forever=True, present={EMPLOYMENT: True, EDUCATION: False},
                                 employment=[])
        outcome = WorkdayHistoryFiller(bridge, employment=[self.RECORD], sleep=lambda _s: None).run()
        self.assertEqual(bridge.acts, [])
        self.assertEqual(outcome.status, "needs_input")
        self.assertTrue(any("did not finish loading" in n.reason for n in outcome.needs))

    def test_card_mounting_before_add_stops_instead_of_adding(self) -> None:
        # Reads: 1 presence, 2-4 section-start settle (empty), 5+ the late card.
        bridge = MidRunMountBridge(4, present={EMPLOYMENT: True, EDUCATION: False}, employment=[])
        outcome = WorkdayHistoryFiller(bridge, employment=[self.RECORD], sleep=lambda _s: None).run()
        self.assertEqual([a for a in bridge.acts if a["op"] == "add"], [])
        self.assertTrue(any("changed while loading" in n.reason for n in outcome.needs))


class ReviewSummaryIsNotHistoryTests(unittest.TestCase):
    """Defect 2: read-only Review summaries are recognized as Review, never editable history."""

    def test_live_review_summary_with_submit_and_no_fields_is_review(self) -> None:
        from types import SimpleNamespace  # noqa: F401 - documents the no-field case
        from src.agents.ats_flow import classify_application_section

        headings = ["Review", "My Information", "My Experience", "Application Questions 1 of 2",
                    "Application Questions 2 of 2", "Voluntary Disclosures"]
        self.assertEqual(classify_application_section(headings, buttons=["Submit Application"], fields=[]),
                         "review")

    def test_editable_field_keeps_a_sidebar_review_out_of_review(self) -> None:
        from types import SimpleNamespace
        from src.agents.ats_flow import classify_application_section

        optional = [SimpleNamespace(control="textbox", required=False, disabled=False, readonly=False)]
        self.assertNotEqual(
            classify_application_section(["Review", "My Experience", "Application Questions 1 of 2"],
                                         buttons=["Submit Application"], fields=optional),
            "review")

    def test_history_gate_skips_review_but_not_an_editable_experience_page(self) -> None:
        from src.agents.application_browser import _is_review_page
        from src.workflow.browser_models import PageState

        review = PageState(url="https://example.myworkdayjobs.com/apply", headings=["Review", "My Experience"],
                           active_headings=["Review", "My Experience", "Application Questions 1 of 2"],
                           buttons=["Submit Application"])
        editable = PageState(url="https://example.myworkdayjobs.com/apply", headings=["My Experience"],
                             active_headings=["My Experience"], buttons=["Save and Continue"])
        self.assertTrue(_is_review_page(review, []))
        self.assertFalse(_is_review_page(editable, []))


class PopulatedDropdownIdentityTests(unittest.TestCase):
    """Defect 3: a populated group-less dropdown keeps the same page-entry identity."""

    def test_group_less_named_combo_identity_ignores_its_selected_label(self) -> None:
        from src.agents.application_browser import _identity_key
        from src.workflow.browser_models import BrowserField

        empty = BrowserField(field_id="f1", label="Gender Select One Required", control="combobox", name="gender")
        populated = BrowserField(field_id="f1", label="Gender Male Required", control="combobox", name="gender")
        self.assertEqual(_identity_key(empty), _identity_key(populated))

    def test_different_named_questions_still_have_distinct_identity(self) -> None:
        from src.agents.application_browser import _identity_key
        from src.workflow.browser_models import BrowserField

        gender = BrowserField(field_id="f1", label="Gender Male Required", control="combobox", name="gender")
        veteran = BrowserField(field_id="f2", label="Veteran Status Select One", control="combobox", name="veteran")
        self.assertNotEqual(_identity_key(gender), _identity_key(veteran))

    def test_grouped_combo_identity_is_unchanged_for_stored_contexts(self) -> None:
        from src.agents.application_browser import _field_key, _identity_key
        from src.workflow.browser_models import BrowserField

        grouped = BrowserField(field_id="f1", label="Select One Required", group_label="What is your gender?",
                               control="combobox", name="gender")
        self.assertEqual(_identity_key(grouped), _field_key(grouped))


def test_history_cold_absence_reobserves_on_an_active_experience_page():
    from types import SimpleNamespace
    snapshots=[{'supported':True,'sections':{}},{'supported':True,'sections':{'employment':{'present':True,'cards':[]},'education':{'present':False}}}]
    class ColdBridge(FakeHistoryBridge):
        def workday_history_snapshot(self):
            return snapshots.pop(0) if snapshots else super().workday_history_snapshot()
        def page_state(self):return SimpleNamespace(active_headings=['My Experience'],fingerprint='cold')
        def wait_for_change(self,*args,**kwargs):return {'changed':True}
    bridge=ColdBridge(present={EMPLOYMENT:True,EDUCATION:False})
    outcome=WorkdayHistoryFiller(bridge,employment=[],education=[],answers=FakeAnswers()).run()
    assert outcome.status=='complete'
def test_explicit_record_portal_degree_and_subject_override_resume_wording_without_changing_source():
    original=approved(record_id='education-approved',institution='University of Connecticut',degree='MS',
                      field='Business Analytics and Project Management, Data Science')
    observed=card('education-1',EDUCATION,institution='University of Connecticut',degree="Master's Degree",field='Business Data Analytics')
    bridge=FakeHistoryBridge(education=[observed],present={EMPLOYMENT:False,EDUCATION:True})
    prefix='Workday Education: University of Connecticut [education-approved] — '
    replies={prefix+'Degree':"Master's Degree",prefix+'Field of Study':'Business Data Analytics'}
    outcome=WorkdayHistoryFiller(bridge,education=[original],answers=FakeAnswers(replies=replies)).run()
    assert outcome.status=='complete',outcome.needs
    assert outcome.actions==0
    assert original['degree']=='MS'
    assert original['field']=='Business Analytics and Project Management, Data Science'


def test_genuine_empty_history_add_still_works_and_replay_does_not_add_again():
    bridge=FakeHistoryBridge(present={EMPLOYMENT:True,EDUCATION:False})
    record=approved(employer='Synthetic Co',title='Analyst',start_date='01/2020',is_current=True)
    result=WorkdayHistoryFiller(bridge,employment=[record],sleep=lambda _:None).run()
    assert result.status=='complete',result.needs
    assert len([a for a in bridge.acts if a['op']=='add'])==1
    result=WorkdayHistoryFiller(bridge,employment=[record],sleep=lambda _:None).run()
    assert result.status=='complete',result.needs
    assert len([a for a in bridge.acts if a['op']=='add'])==1


def test_unmarked_mount_at_end_of_empty_guard_stops_without_mutating_saved_cards():
    class Unmarked(LateMountBridge):
        def workday_history_snapshot(self):
            snap=super().workday_history_snapshot();snap['sections'][EMPLOYMENT]['loading']=False;return snap
    bridge=Unmarked(15,present={EMPLOYMENT:True,EDUCATION:False},employment=[card('workExperience-8',EMPLOYMENT,employer='Synthetic Co',title='Analyst')])
    WorkdayHistoryFiller(bridge,employment=[LateMountedHistoryTests.RECORD],sleep=lambda _:None).run()
    assert bridge.acts==[]
    assert len(bridge.cards[EMPLOYMENT])==1


def test_partial_nonempty_inventory_cannot_authorize_add_before_target_mounts():
    class Partial(FakeHistoryBridge):
        reads=0
        def workday_history_snapshot(self):
            self.reads+=1;snap=super().workday_history_snapshot()
            if self.reads<=8:snap['sections'][EMPLOYMENT]['cards']=snap['sections'][EMPLOYMENT]['cards'][:1]
            return snap
    bridge=Partial(present={EMPLOYMENT:True,EDUCATION:False},employment=[card('workExperience-1',EMPLOYMENT,employer='Earlier Co',title='Engineer'),card('workExperience-8',EMPLOYMENT,employer='Synthetic Co',title='Analyst')])
    WorkdayHistoryFiller(bridge,employment=[LateMountedHistoryTests.RECORD],sleep=lambda _:None).run()
    assert bridge.acts==[]
    assert len(bridge.cards[EMPLOYMENT])==2
