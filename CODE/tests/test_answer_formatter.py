"""Offline tests for the fact-grounded answer formatter (Phase 2).

The model boundary is replaced by ``src.agents.llm.invoke_structured``; no live
model or portal is used.
"""

from __future__ import annotations

import unittest
from unittest import mock

from src.agents.answer_formatter import AnswerFormatter, FormatFact, FormatTask
from src.agents.llm_resolve import ChoiceResolver

OPTIONS = ("Yes, I have", "I have disclosed", "No, I have not")
FACT = FormatFact(ref="approved:disclosure", value="yes", aliases=("Yes, I have", "I have disclosed"))


def _task(**overrides) -> FormatTask:
    base = dict(field_id="f1", label="Have you disclosed this?", control="dropdown",
                options=OPTIONS, facts=(FACT,))
    base.update(overrides)
    return FormatTask(**base)


def _answer(field_id="f1", status="resolved", value="Yes, I have", refs=("approved:disclosure",),
            reason="approved_format"):
    return {"field_id": field_id, "status": status, "value": value,
            "fact_refs": list(refs), "reason_code": reason}


class _Responses:
    """Scripted stand-in for invoke_structured; each call pops the next response."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, model, prompt, schema, *, stage=""):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return {"answers": item}


class AnswerFormatterTests(unittest.TestCase):
    def test_actual_model_boundary_receives_the_active_output_schema(self):
        import json
        seen=[]
        class Model:
            def invoke(self,prompt):
                marker='Required output JSON Schema:\n'
                if marker not in prompt:
                    return json.dumps({'value':['Remote']})
                seen.append(json.loads(prompt.split(marker,1)[1]))
                return json.dumps({'answers':[_answer(field_id='arrangement',value=['Remote'],refs=('approved:arrangement',))]})
        formatter=AnswerFormatter(model=Model(),max_model_calls=2)
        task=FormatTask(field_id='arrangement',label='Preferred work arrangement',control='multiselect',
            options=('Remote','Hybrid'),facts=(FormatFact('approved:arrangement','Remote'),))
        result=formatter.format_batch([task])['arrangement']
        self.assertEqual(result.category,'resolved')
        self.assertEqual(result.value,['Remote'])
        self.assertEqual(seen,[formatter.schema])
        self.assertEqual(formatter.model_calls,1)

    def _run(self, tasks, *responses, max_calls=2):
        formatter = AnswerFormatter(model=object(), max_model_calls=max_calls)
        scripted = _Responses(*responses)
        with mock.patch("src.agents.llm.invoke_structured", scripted):
            outcomes = formatter.format_batch(tasks)
        return outcomes, scripted, formatter

    def test_known_exact_option_makes_zero_model_calls(self):
        task = _task(facts=(FormatFact(ref="approved:disclosure", value="Yes, I have"),))
        outcomes, scripted, _ = self._run([task])
        self.assertEqual(outcomes["f1"].category, "resolved")
        self.assertEqual(outcomes["f1"].value, "Yes, I have")
        self.assertEqual(outcomes["f1"].source, "deterministic")
        self.assertEqual(scripted.calls, 0)

    def test_checkbox_date_and_number_are_deterministic_zero_calls(self):
        tasks = [
            _task(field_id="cb", control="checkbox", options=(), facts=(FormatFact("approved:c", "yes"),)),
            _task(field_id="dt", control="date", options=(), facts=(FormatFact("approved:d", "2024-03-05"),), date_layout="DD/MM/YYYY"),
            _task(field_id="nm", control="number", options=(), facts=(FormatFact("approved:n", "42.5"),)),
        ]
        outcomes, scripted, _ = self._run(tasks)
        self.assertIs(outcomes["cb"].value, True)
        self.assertEqual(outcomes["dt"].value, "05/03/2024")
        self.assertEqual(outcomes["nm"].value, 42.5)
        self.assertEqual(scripted.calls, 0)

    def test_valid_model_formatting_uses_one_call(self):
        task = _task(facts=(FormatFact("approved:disclosure", "disclosed", aliases=("Yes", "Yes, I have")),), options=("Yes", "Yes, I have", "No"))
        outcomes, scripted, _ = self._run([task], [_answer(value="Yes, I have")])
        self.assertEqual(outcomes["f1"].category, "resolved")
        self.assertEqual(outcomes["f1"].source, "model")
        self.assertEqual(scripted.calls, 1)

    def test_invalid_json_triggers_one_repair_then_succeeds(self):
        outcomes, scripted, formatter = self._run([_task()], ValueError("bad json"), [_answer(value="Yes, I have")])
        self.assertEqual(outcomes["f1"].category, "resolved")
        self.assertEqual(outcomes["f1"].source, "model_repaired")
        self.assertEqual(scripted.calls, 2)
        self.assertEqual(formatter.repair_calls, 1)

    def test_wrong_option_is_repaired_once(self):
        outcomes, scripted, _ = self._run([_task()], [_answer(value="Maybe")], [_answer(value="Yes, I have")])
        self.assertEqual(outcomes["f1"].value, "Yes, I have")
        self.assertEqual(outcomes["f1"].source, "model_repaired")
        self.assertEqual(scripted.calls, 2)

    def test_repair_cannot_reverse_the_approved_fact(self):
        outcomes, scripted, _ = self._run([_task()], [_answer(value='Maybe')], [_answer(value='No, I have not')])
        self.assertEqual(outcomes['f1'].category, 'scope_conflict')
        self.assertIsNone(outcomes['f1'].value)
        self.assertEqual(scripted.calls, 2)

    def test_case_only_difference_is_reformatted_without_repair(self):
        outcomes, scripted, _ = self._run([_task()], [_answer(value="yes, i have")])
        self.assertEqual(outcomes["f1"].value, "Yes, I have")
        self.assertEqual(scripted.calls, 1)

    def test_wrong_field_id_is_repaired(self):
        outcomes, scripted, _ = self._run([_task()], [_answer(field_id="other", value="Yes, I have")],
                                          [_answer(value="Yes, I have")])
        self.assertEqual(outcomes["f1"].category, "resolved")
        self.assertEqual(scripted.calls, 2)

    def test_exhausted_repair_reports_format_failure(self):
        outcomes, scripted, _ = self._run([_task()], [_answer(value="Maybe")], [_answer(value="Perhaps")])
        self.assertEqual(outcomes["f1"].category, "format_failed")
        self.assertEqual(scripted.calls, 2)

    def test_fabricated_reference_is_scope_conflict_without_repair(self):
        outcomes, scripted, _ = self._run([_task()], [_answer(refs=("approved:invented",))])
        self.assertEqual(outcomes["f1"].category, "scope_conflict")
        self.assertEqual(scripted.calls, 1)

    def test_fact_of_another_country_scope_is_conflict_without_repair(self):
        task = _task(facts=(FormatFact("approved:disclosure", "disclosed", scope="UK"),), scope="US")
        outcomes, scripted, _ = self._run([task], [_answer(value="Yes, I have")])
        self.assertEqual(outcomes["f1"].category, "scope_conflict")
        self.assertEqual(scripted.calls, 0)

    def test_multiselect_requires_exact_distinct_labels(self):
        task = _task(control="multiselect", options=("Python", "SQL", "Go"),
                     facts=(FormatFact("approved:skills", "python and sql", aliases=("Python", "SQL")),))
        outcomes, scripted, _ = self._run([task], [_answer(value=["Python", "Rust"], refs=("approved:skills",))],
                                          [_answer(value=["python", "SQL"], refs=("approved:skills",))])
        self.assertEqual(outcomes["f1"].value, ["Python", "SQL"])
        self.assertEqual(outcomes["f1"].source, "model_repaired")
        self.assertEqual(scripted.calls, 2)

    def test_fabricated_reference_is_not_sent_to_repair(self):
        tasks = [_task(field_id="bad"), _task(field_id="fmt", label="Other question?")]
        prompts = []

        def fake(model, prompt, schema, *, stage=""):
            prompts.append(prompt)
            if len(prompts) == 1:
                return {"answers": [_answer(field_id="bad", refs=("approved:invented",)),
                                    _answer(field_id="fmt", value="Maybe")]}
            return {"answers": [_answer(field_id="fmt", value="Yes, I have")]}

        with mock.patch("src.agents.llm.invoke_structured", fake):
            outcomes = AnswerFormatter(model=object()).format_batch(tasks)
        self.assertEqual(outcomes["bad"].category, "scope_conflict")
        self.assertEqual(outcomes["fmt"].value, "Yes, I have")
        self.assertEqual(len(prompts), 2)
        self.assertNotIn('"field_id": "bad"', prompts[1].split("Fields (JSON):")[1])

    def test_budget_of_one_call_forbids_repair(self):
        outcomes, scripted, _ = self._run([_task()], [_answer(value="Maybe")], max_calls=1)
        self.assertEqual(outcomes["f1"].category, "format_failed")
        self.assertEqual(scripted.calls, 1)

    def test_sensitive_label_never_reaches_the_model(self):
        task = _task(label="Gender identity", facts=(FormatFact("approved:gender", "Male"),), options=("Male", "Female"))
        outcomes, scripted, _ = self._run([task])
        self.assertEqual(outcomes["f1"].category, "blocked_sensitive")
        self.assertEqual(scripted.calls, 0)

    def test_repeated_permitted_mapping_is_cached(self):
        formatter = AnswerFormatter(model=object())
        scripted = _Responses([_answer(value="Yes, I have")])
        with mock.patch("src.agents.llm.invoke_structured", scripted):
            formatter.format_batch([_task()])
            again = formatter.format_batch([_task(field_id="f2")])
        self.assertEqual(again["f2"].value, "Yes, I have")
        self.assertEqual(scripted.calls, 1)


class _PromptRefResponder:
    """Answers using the fact ref the caller actually supplied in the prompt."""

    def __init__(self, value):
        self.value = value
        self.calls = 0

    def __call__(self, model, prompt, schema, *, stage=""):
        import re

        self.calls += 1
        ref = re.search(r'"ref": "([^"]+)"', prompt).group(1)
        field_id = re.search(r'"field_id": "([^"]+)"', prompt).group(1)
        return {"answers": [_answer(field_id=field_id, value=self.value, refs=(ref,))]}


class ChoiceResolverFormatterTests(unittest.TestCase):
    FIELDS = [{"field_id": "edu", "label": "Highest education", "options": ["Undergraduate degree", "Graduate degree"]}]

    def test_approved_fact_is_formatted_into_offered_label(self):
        scripted = _PromptRefResponder("Undergraduate degree")
        with mock.patch("src.agents.llm.invoke_structured", scripted):
            resolver = ChoiceResolver(llm=object())
            fields = [dict(self.FIELDS[0], approved_aliases=["Undergraduate degree"])]
            resolved = resolver.resolve_page(fields, approved_answers={"Highest education": "Bachelor's degree"})
        self.assertEqual(resolved[0].strategy, "formatted")
        self.assertEqual(resolved[0].value, "Undergraduate degree")
        self.assertEqual(scripted.calls, 0)  # approved unique aliases precede the model

    def test_deterministic_resolver_never_calls_the_model(self):
        scripted = _Responses()
        with mock.patch("src.agents.llm.invoke_structured", scripted):
            resolved = ChoiceResolver(llm=None).resolve_page(
                self.FIELDS, approved_answers={"Highest education": "Bachelor's degree"})
        self.assertEqual(resolved[0].strategy, "needs_input")
        self.assertEqual(scripted.calls, 0)


if __name__ == "__main__":
    unittest.main()
