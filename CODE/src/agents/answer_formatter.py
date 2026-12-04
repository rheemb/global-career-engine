"""Fact-grounded ATS answer formatter (Phase 2 of the answer-policy streamlining).

The formatter maps APPROVED facts that the deterministic resolver already holds
onto an observed field's exact offered format. It never authors a fact, never
grants approval, never selects an option the portal did not offer, and never
sends a sensitive label or a sensitive fact to the model.

Order of work for a batch of tasks:

1. Deterministic pass (zero model calls): exact option match, checkbox boolean,
   date rendering, numeric range check, text that already fits its limit.
2. One batched structured model call for the remaining permitted tasks.
3. Independent validation of every returned item (coverage, fact references,
   fact scope, option membership, value type, length).
4. Deterministic reformatting of format-only errors (case/whitespace to the
   exact offered label), then at most ONE structured repair call containing only
   the rejected tasks, their unchanged facts and the validator errors.
5. Anything still unresolved is reported with a category that separates
   missing facts, incomplete options, unsupported controls and format failures.

Prompt and contract: docs/workday_answer_formatter_prompt.md and
config/templates/ats_answer_formatter.schema.json.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.agents.answer_resolver import SENSITIVE_KEYS, normalize_question, canonical_key_for_question, _is_signature_text
from src.agents.llm_resolve import is_sensitive_label

#: Controls the model may format. Checkbox, date and number are deterministic only.
MODEL_CONTROLS = frozenset({"dropdown", "radio", "multiselect", "text"})
DETERMINISTIC_CONTROLS = frozenset({"checkbox", "date", "number"})
RESULT_STATUSES = frozenset({"resolved", "omit_optional", "needs_fact", "needs_options",
                             "scope_conflict", "unsupported_format"})
REASON_CODES = frozenset({"approved_exact", "approved_equivalent", "approved_format", "explicit_omission",
                          "missing_approved_fact", "incomplete_options", "ambiguous_meaning",
                          "scope_mismatch", "format_not_supported"})
DATE_LAYOUTS = {"MM/DD/YYYY": "%m/%d/%Y", "DD/MM/YYYY": "%d/%m/%Y", "YYYY-MM-DD": "%Y-%m-%d"}


@dataclass(frozen=True)
class FormatFact:
    """One approved fact the caller is permitted to expose. ``ref`` is its source id."""

    ref: str
    value: str
    scope: str = ""
    aliases: tuple[str, ...] = ()  # explicitly approved equivalents, never model-created


@dataclass(frozen=True)
class FormatTask:
    field_id: str
    label: str
    control: str
    options: tuple[str, ...] = ()
    facts: tuple[FormatFact, ...] = ()
    max_length: int = 0
    optional: bool = False
    date_layout: str = "MM/DD/YYYY"
    scope: str = ""  # job country the field belongs to; a cited fact of another scope is a conflict
    workflow_id: str = ""
    page_context: str = ""
    options_complete: bool = True
    min_value: str | None = None
    max_value: str | None = None
    precision: int | None = None
    currency: str = ""
    fact_currency: str = ""
    pay_period: str = ""
    fact_pay_period: str = ""


@dataclass(frozen=True)
class FormatOutcome:
    """Field-ready result. ``category`` separates missing facts from format failures."""

    field_id: str
    category: str  # resolved | needs_fact | needs_options | scope_conflict | unsupported_format | format_failed | blocked_sensitive | omitted
    value: Any = None
    source: str = ""  # deterministic | model | model_repaired
    fact_refs: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class ValidationError:
    field_id: str
    kind: str  # format (repairable) | fact (not repairable) | coverage (repairable)
    message: str


class _FormatItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1)
    status: Literal['resolved', 'omit_optional', 'needs_fact', 'needs_options', 'scope_conflict', 'unsupported_format']
    value: Any
    fact_refs: list[str]
    reason_code: Literal['approved_exact', 'approved_equivalent', 'approved_format', 'explicit_omission',
                         'missing_approved_fact', 'incomplete_options', 'ambiguous_meaning', 'scope_mismatch', 'format_not_supported']


class _FormatOutput(BaseModel):
    """Runtime contract mirroring config/templates/ats_answer_formatter.schema.json."""

    model_config = ConfigDict(extra="forbid")

    answers: list[_FormatItem]


def _sensitive_task(task: FormatTask) -> bool:
    key, _, source = canonical_key_for_question(task.label)
    if (is_sensitive_label(task.label) or key in SENSITIVE_KEYS
            or source in {'purpose_consent', 'sensitive_scope'}
            or _is_signature_text(normalize_question(task.label))):
        return True
    return any(f.ref.split(":", 1)[-1] in SENSITIVE_KEYS for f in task.facts)


def _scope_problem(task: FormatTask) -> bool:
    return any(f.scope and f.scope.upper() != task.scope.upper() for f in task.facts)


def _approved_strings(task: FormatTask) -> set[str]:
    return {re.sub(r'\s+', ' ', str(value)).strip().casefold()
            for fact in task.facts for value in (fact.value, *fact.aliases)}


def _preserves_fact(task: FormatTask, value: Any) -> bool:
    values = value if isinstance(value, list) else [value]
    allowed = _approved_strings(task)
    return bool(values) and all(isinstance(v, str) and
        re.sub(r'\s+', ' ', v).strip().casefold() in allowed for v in values)


def _render_date(iso_value: str, layout: str) -> str | None:
    """Render one approved ISO calendar date in the observed layout (no guessing)."""
    if layout not in DATE_LAYOUTS:
        return None
    try:
        parsed = date.fromisoformat(str(iso_value).strip())
    except ValueError:
        return None
    return parsed.strftime(DATE_LAYOUTS[layout])


def _deterministic(task: FormatTask) -> FormatOutcome | None:
    """Zero-model answer for a task whose approved fact already fits the field."""
    fact = task.facts[0] if task.facts else None
    refs = tuple(f.ref for f in task.facts)
    if fact is None:
        return None
    text = str(fact.value).strip()
    if task.control == "checkbox":
        if text.lower() in {"true", "yes"}:
            return FormatOutcome(task.field_id, "resolved", True, "deterministic", refs, "approved_format")
        if text.lower() in {"false", "no"}:
            return FormatOutcome(task.field_id, "resolved", False, "deterministic", refs, "approved_format")
        return FormatOutcome(task.field_id, "needs_fact", reason="checkbox fact is not a boolean")
    if task.control == "date":
        rendered = _render_date(text, task.date_layout)
        if rendered is None:
            return FormatOutcome(task.field_id, "unsupported_format", reason="date fact or layout not renderable")
        return FormatOutcome(task.field_id, "resolved", rendered, "deterministic", refs, "approved_format")
    if task.control == "number":
        try:
            number = Decimal(text)
            if (not number.is_finite()
                    or task.min_value is not None and number < Decimal(task.min_value)
                    or task.max_value is not None and number > Decimal(task.max_value)
                    or task.precision is not None and max(0, -number.as_tuple().exponent) > task.precision
                    or task.currency != task.fact_currency or task.pay_period != task.fact_pay_period):
                return FormatOutcome(task.field_id, 'unsupported_format', reason='number violates bounds, precision or units')
        except (ValueError, InvalidOperation):
            return FormatOutcome(task.field_id, "unsupported_format", reason="number fact is not numeric")
        rendered = float(number)
        if not math.isfinite(rendered):
            return FormatOutcome(task.field_id, 'unsupported_format', reason='number cannot be represented finitely')
        if number == number.to_integral_value():
            return FormatOutcome(task.field_id, 'resolved', int(number), 'deterministic', refs, 'approved_format')
        if Decimal(str(rendered)) != number:
            return FormatOutcome(task.field_id, 'unsupported_format', reason='numeric rendering would change the approved amount')
        return FormatOutcome(task.field_id, "resolved", rendered, "deterministic", refs, "approved_format")
    if task.control in {"dropdown", "radio"}:
        match = _exact_option(text, task.options)
        if match is not None:
            return FormatOutcome(task.field_id, "resolved", match, "deterministic", refs, "approved_exact")
        matches = {match for alias in fact.aliases if (match := _exact_option(alias, task.options)) is not None}
        if len(matches) == 1:
            return FormatOutcome(task.field_id, 'resolved', matches.pop(), 'deterministic', refs, 'approved_equivalent')
        return None
    if task.control == "text":
        collapsed = re.sub(r"\s+", " ", text)
        if collapsed and (not task.max_length or len(collapsed) <= task.max_length):
            return FormatOutcome(task.field_id, "resolved", collapsed, "deterministic", refs, "approved_exact")
        return None
    return None


def _exact_option(value: str, options: tuple[str, ...]) -> str | None:
    needle = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    if not needle:
        return None
    hits = [o for o in options if re.sub(r"\s+", " ", o).strip().lower() == needle]
    return hits[0] if len(hits) == 1 else None


def _reformat(task: FormatTask, value: Any) -> Any:
    """Format-only normalization: case/whitespace to the exact offered label."""
    if task.control in {"dropdown", "radio"} and isinstance(value, str):
        return _exact_option(value, task.options) or value
    if task.control == "multiselect" and isinstance(value, list):
        out: list[Any] = []
        for item in value:
            if isinstance(item, str):
                item = _exact_option(item, task.options) or item
            if item not in out:
                out.append(item)
        return out
    if task.control == "text" and isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip()
    return value


def validate_items(tasks: list[FormatTask], items: list[dict[str, Any]]) -> tuple[dict[str, FormatOutcome], list[ValidationError]]:
    """Independently validate model output. Returns accepted outcomes and errors."""
    by_id = {task.field_id: task for task in tasks}
    accepted: dict[str, FormatOutcome] = {}
    errors: list[ValidationError] = []
    seen: set[str] = set()
    counts = Counter(str(item.get('field_id') or '') for item in items)
    if any(fid not in by_id or count != 1 for fid, count in counts.items()):
        return {}, [ValidationError(task.field_id, 'coverage', 'unknown or duplicate field IDs') for task in tasks]
    for item in items:
        field_id = str(item.get("field_id") or "")
        task = by_id.get(field_id)
        if task is None:
            errors.append(ValidationError(field_id, "coverage", "unknown field_id; return only requested ids"))
            continue
        if field_id in seen:
            errors.append(ValidationError(field_id, "coverage", "duplicate result for field_id"))
            continue
        seen.add(field_id)
        status = str(item.get("status") or "")
        refs = tuple(str(r) for r in (item.get("fact_refs") or []))
        reason = str(item.get("reason_code") or "")
        allowed_refs = {f.ref for f in task.facts}
        if reason and reason not in REASON_CODES:
            errors.append(ValidationError(field_id, "format", f"reason_code {reason!r} is not allowed"))
            continue
        if status not in RESULT_STATUSES:
            errors.append(ValidationError(field_id, "format", f"status {status!r} is not allowed"))
            continue
        if status != "resolved":
            if status == "omit_optional" and not task.optional:
                errors.append(ValidationError(field_id, "format", "omission is not permitted for a required field"))
                continue
            category = {"omit_optional": "omitted"}.get(status, status)
            accepted[field_id] = FormatOutcome(field_id, category, None, "model", refs, reason)
            continue
        if not refs or any(ref not in allowed_refs for ref in refs):
            errors.append(ValidationError(field_id, "fact", "fact_refs must cite only the supplied approved facts"))
            continue
        if task.scope and any(f.scope and f.scope != task.scope for f in task.facts if f.ref in refs):
            errors.append(ValidationError(field_id, "fact", f"cited fact is scoped to another country than {task.scope!r}"))
            continue
        value = _reformat(task, item.get("value"))
        problem = _value_problem(task, value)
        if problem:
            errors.append(ValidationError(field_id, "format", problem))
            continue
        if not _preserves_fact(replace(task, facts=tuple(f for f in task.facts if f.ref in refs)), value):
            errors.append(ValidationError(field_id, 'fact', 'value is not the approved fact or an explicitly approved equivalent'))
            continue
        accepted[field_id] = FormatOutcome(field_id, "resolved", value, "model", refs, reason or "approved_format")
    for task in tasks:
        if task.field_id not in seen:
            errors.append(ValidationError(task.field_id, "coverage", "no result returned for this field_id"))
    return accepted, errors


def _value_problem(task: FormatTask, value: Any) -> str:
    if task.control in {"dropdown", "radio"}:
        if not isinstance(value, str) or value not in task.options:
            return "value must be exactly one offered option label"
        return ""
    if task.control == "multiselect":
        if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
            return "value must be a non-empty array of offered option labels"
        if any(v not in task.options for v in value) or len(set(value)) != len(value):
            return "every value must be an exact offered label, without duplicates"
        return ""
    if task.control == "text":
        if not isinstance(value, str) or not value:
            return "value must be non-empty text"
        if task.max_length and len(value) > task.max_length:
            return f"text exceeds the field limit of {task.max_length} characters"
        return ""
    return f"control {task.control!r} is not model-formatted"


def _prompt(tasks: list[FormatTask], errors: list[ValidationError] | None = None, previous: list[dict[str, Any]] | None = None, *, system_prompt: str) -> str:
    payload = [
        {
            "field_id": t.field_id,
            "question": t.label[:500],
            "control": t.control,
            "options": list(t.options),
            "max_length": t.max_length,
            "optional": t.optional,
            "scope": t.scope,
            "facts": [{"ref": f.ref, "value": f.value, "scope": f.scope, 'approved_aliases': list(f.aliases)} for f in t.facts],
        }
        for t in tasks
    ]
    text = system_prompt
    text += "\n\nFields (JSON):\n" + json.dumps(payload, ensure_ascii=False)
    if errors:
        text += (
            "\n\nREPAIR: the previous answers failed validation for these reasons. "
            "Keep the same facts and fix only the format.\n"
            + json.dumps({"previous": previous or [], "errors": [e.message for e in errors]}, ensure_ascii=False)
        )
    return text


class AnswerFormatter:
    """Batched, bounded, cached formatter. ``model=None`` means deterministic only."""

    def __init__(self, *, model: Any = None, max_model_calls: int = 8) -> None:
        self.model = model
        self.max_model_calls = max(0, int(max_model_calls))
        self.model_calls = 0
        self.repair_calls = 0
        self.cache: dict[str, Any] = {}
        self.prompt, self.schema = _load_contract()
        self.contract_identity = json.dumps([self.prompt, self.schema], sort_keys=True)

    def format_batch(self, tasks: list[FormatTask]) -> dict[str, FormatOutcome]:
        outcomes: dict[str, FormatOutcome] = {}
        pending: list[FormatTask] = []
        if len({t.field_id for t in tasks}) != len(tasks):
            return {t.field_id: FormatOutcome(t.field_id, 'format_failed', reason='duplicate task IDs') for t in tasks}
        for task in tasks:
            if _scope_problem(task):
                outcomes[task.field_id] = FormatOutcome(task.field_id, 'scope_conflict', reason='approved fact scope differs from destination')
                continue
            if _sensitive_task(task):
                outcomes[task.field_id] = FormatOutcome(task.field_id, "blocked_sensitive", reason="sensitive label or fact is never model-formatted")
                continue
            if task.control in {'dropdown', 'radio', 'multiselect'} and not task.options_complete:
                outcomes[task.field_id] = FormatOutcome(task.field_id, 'needs_options', reason='options are incomplete')
                continue
            done = _deterministic(task)
            if done is not None:
                outcomes[task.field_id] = done
                continue
            if task.control not in MODEL_CONTROLS:
                outcomes[task.field_id] = FormatOutcome(task.field_id, "unsupported_format", reason=f"control {task.control!r} has no deterministic rule")
                continue
            if not task.facts:
                outcomes[task.field_id] = FormatOutcome(task.field_id, "needs_fact", reason="no approved fact supplied")
                continue
            if task.control in {"dropdown", "radio", "multiselect"} and not task.options:
                outcomes[task.field_id] = FormatOutcome(task.field_id, "needs_options", reason="complete options were not observed")
                continue
            key = self.contract_identity + self._cache_key(task)
            if key in self.cache:
                outcomes[task.field_id] = replace(self.cache[key], field_id=task.field_id)
                continue
            pending.append(task)
        if pending:
            outcomes.update(self._model_pass(pending))
        for task in tasks:
            if task.field_id in outcomes:
                self.cache[self.contract_identity + self._cache_key(task)] = outcomes[task.field_id]
        return outcomes

    def _model_pass(self, pending: list[FormatTask]) -> dict[str, FormatOutcome]:
        result: dict[str, FormatOutcome] = {}
        if self.model is None or self.model_calls >= self.max_model_calls:
            for task in pending:
                result[task.field_id] = FormatOutcome(task.field_id, "format_failed", reason="model unavailable or budget exhausted")
            return result
        items, errors = self._call(pending, None, None)
        accepted, errors = validate_items(pending, items)
        for fid, outcome in accepted.items():
            result[fid] = outcome
        hard = [e for e in errors if e.kind == "fact"]
        for error in hard:
            result[error.field_id] = FormatOutcome(error.field_id, "scope_conflict", reason=error.message)
        hard_ids = {e.field_id for e in hard}
        # Fact/scope violations are never repaired; only format or coverage failures are.
        rejected = [t for t in pending if t.field_id not in accepted and t.field_id not in hard_ids]
        repairable = [e for e in errors if e.kind in {"format", "coverage"}]
        if rejected and repairable and self.model_calls < self.max_model_calls:
            self.repair_calls += 1
            rejected_ids = {t.field_id for t in rejected}
            previous = [i for i in items if i.get("field_id") in rejected_ids]
            retry_items, _ = self._call(rejected, [e for e in repairable if e.field_id in rejected_ids], previous)
            accepted2, retry_errors = validate_items(rejected, retry_items)
            for fid, outcome in accepted2.items():
                result[fid] = FormatOutcome(outcome.field_id, outcome.category, outcome.value, "model_repaired", outcome.fact_refs, outcome.reason)
            for error in retry_errors:
                if error.kind == 'fact':
                    result[error.field_id] = FormatOutcome(error.field_id, 'scope_conflict', reason=error.message)
            rejected = [t for t in rejected if t.field_id not in accepted2]
        for task in rejected:
            if task.field_id not in result:
                result[task.field_id] = FormatOutcome(task.field_id, "format_failed", reason="validation failed after bounded repair")
        for task in pending:
            outcome = result.get(task.field_id)
            if outcome and outcome.category == "resolved":
                self.cache[self.contract_identity + self._cache_key(task)] = outcome
        return result

    def _call(self, tasks: list[FormatTask], errors: list[ValidationError] | None, previous: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]], list[ValidationError]]:
        from src.agents.llm import invoke_structured

        self.model_calls += 1
        try:
            prompt=_prompt(tasks,errors,previous,system_prompt=self.prompt)
            prompt+='\n\nRequired output JSON Schema:\n'+json.dumps(self.schema,ensure_ascii=False)
            parsed = invoke_structured(self.model, prompt, _FormatOutput, stage="answer_format")
            if not isinstance(parsed, _FormatOutput):
                parsed = _FormatOutput.model_validate(parsed)
            from jsonschema import Draft202012Validator
            Draft202012Validator(self.schema).validate(parsed.model_dump())
            return [item.model_dump() for item in parsed.answers], []
        except Exception as exc:  # noqa: BLE001 - invalid JSON is a format failure, never a crash
            return [], [ValidationError("", "coverage", f"invalid structured output: {type(exc).__name__}")]

    @staticmethod
    def _cache_key(task: FormatTask) -> str:
        return json.dumps({
            "control": task.control,
            "label": normalize_question(task.label),
            "options": list(task.options),
            "max_length": task.max_length,
            "optional": task.optional,
            'scope': task.scope, 'workflow_id': task.workflow_id, 'page_context': task.page_context,
            'options_complete': task.options_complete, 'date_layout': task.date_layout,
            'numeric': [task.min_value, task.max_value, task.precision, task.currency, task.fact_currency,
                        task.pay_period, task.fact_pay_period],
            "facts": [[f.ref, f.value, f.scope, f.aliases] for f in task.facts],
        }, sort_keys=True, ensure_ascii=False)


def _load_contract() -> tuple[str, dict[str, Any]]:
    from jsonschema import Draft202012Validator
    root = Path(__file__).resolve().parents[3]
    document = (root / 'docs/workday_answer_formatter_prompt.md').read_text(encoding='utf-8')
    prompt = re.search(r'```text\s*\n(.*?)\n```', document, re.S)
    if prompt is None:
        raise ValueError('answer formatter system prompt is missing')
    schema = json.loads((root / 'config/templates/ats_answer_formatter.schema.json').read_text(encoding='utf-8'))
    Draft202012Validator.check_schema(schema)
    return prompt[1], schema


__all__ = [
    "AnswerFormatter",
    "FormatFact",
    "FormatOutcome",
    "FormatTask",
    "ValidationError",
    "validate_items",
]
