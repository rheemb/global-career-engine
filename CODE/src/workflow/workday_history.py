"""Workday Work Experience / Education completion (Step 8, Phase 8A).

Policy plus orchestration over the shared history tools in ``browser-tools.mjs``:
``workday_history_snapshot`` observes section-owned cards and
``workday_history_act`` performs one scoped, read-back-verified action.

Rules enforced here:

- Only human-approved facts may be written or used to add a card. Field
  provenance ``user_approved`` or an explicit operator "approve this extracted
  record" answer grants approval. Extracted values are matching hints only.
- Existing populated Workday values are preserved. A difference is a conflict
  that needs a human decision, never a silent overwrite.
- Cards are matched by employer+title (or school) identity, never by index.
  Duplicate or unmatched non-blank cards block; nothing is deleted.
- No month is invented for a year-only date, no current status is inferred from
  an empty end date, GPA is never converted, degrees are only matched through
  documented abbreviation equivalence, and a different school is never chosen.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from src.workflow.browser_models import BrowserField, OptionItem

EMPLOYMENT = "employment"
EDUCATION = "education"
REVIEW_OPTIONS = ("Approve as extracted", "Do not use this record")
CONFLICT_OPTIONS = ("Keep portal value", "Use approved value")

_MONTHS = ("january", "february", "march", "april", "may", "june", "july",
           "august", "september", "october", "november", "december")
_DEGREE_GROUPS = (
    ("bachelor of science", "bs", "bsc", "b s", "b sc"),
    ("bachelor of arts", "ba", "b a"),
    ("master of science", "ms", "msc", "m s", "m sc"),
    ("master of arts", "ma", "m a"),
    ("master of business administration", "mba"),
    ("doctor of philosophy", "phd", "ph d"),
)
_DEGREE_CLASS = {alias: group[0] for group in _DEGREE_GROUPS for alias in group}
_EMPLOYMENT_FIELDS = ("employer", "title", "location", "start_date", "end_date", "is_current", "summary")
_EDUCATION_FIELDS = ("institution", "degree", "field", "start_date", "end_date", "gpa", "gpa_scale")
_NON_WORD = re.compile(r"[\W_]+")


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _key(value: Any) -> str:
    return " ".join(_NON_WORD.sub(" ", str(value or "").casefold()).split())


def same_text(left: Any, right: Any) -> bool:
    """Exact comparison after case, spacing and punctuation normalization (never substring)."""
    return bool(_key(left)) and _key(left) == _key(right)


def saved_workday_employment_matches(expected: dict, observed: dict) -> bool:
    """Verify a one-to-one set of roles from separately observed saved Review."""
    roles = observed.get('roles') or []
    if not expected or observed.get('complete') is not True or len(roles) != len(expected):
        return False

    def matches_saved(role, facts):
        if not all(facts.get(name) for name in ('employer', 'title', 'start_date')):
            return False
        if any(not same_text(role.get(name), value) for name, value in facts.items()
               if name in {'employer', 'title', 'location', 'summary'}):
            return False
        for which in ('start', 'end'):
            date = facts.get(which + '_date')
            if date:
                try:
                    if parse_date(role.get(which)) != (date['year'], date['month']):
                        return False
                except (DateSyntaxError, KeyError, TypeError):
                    return False
        if 'current' in facts:
            reported = _text(role.get('current')).casefold()
            if reported not in {'yes', 'no'} or (reported == 'yes') != facts['current']:
                return False
        return True

    used = set()
    for facts in expected.values():
        candidates = [index for index, role in enumerate(roles) if index not in used and matches_saved(role, facts)]
        if len(candidates) != 1:
            return False
        used.add(candidates[0])
    return True


def _title(kind: str) -> str:
    return "Work Experience" if kind == EMPLOYMENT else "Education"


class DateSyntaxError(ValueError):
    """Unsupported date text. Callers ask for a month/year instead of guessing."""


def parse_date(value: Any) -> tuple[int, int | None] | None:
    """Return (year, month) for explicit forms, (year, None) for year-only, None when blank."""
    text = _text(value)
    if not text:
        return None
    match = re.fullmatch(r"(0?[1-9]|1[0-2])/((?:19|20)\d{2})", text)
    if match:
        return int(match.group(2)), int(match.group(1))
    match = re.fullmatch(r"((?:19|20)\d{2})-(0[1-9]|1[0-2])(?:-\d{2})?", text)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = re.fullmatch(r"([A-Za-z]{3,9})\.?\s+((?:19|20)\d{2})", text)
    if match:
        name = match.group(1).lower()
        for number, full in enumerate(_MONTHS, start=1):
            if name == full or (len(name) == 3 and full.startswith(name)):
                return int(match.group(2)), number
        raise DateSyntaxError(text)
    if re.fullmatch(r"(?:19|20)\d{2}", text):
        return int(text), None
    raise DateSyntaxError(text)


def degree_class(value: Any) -> str:
    """Equivalence class for documented abbreviations only (never a level upgrade)."""
    text = _text(value)
    key = _key(text)
    if key in _DEGREE_CLASS:
        return _DEGREE_CLASS[key]
    match = re.fullmatch(r"(.+?)\s*\((.+)\)", text)
    if match:
        base, inner = _key(match.group(1)), _key(match.group(2))
        if base in _DEGREE_CLASS and _DEGREE_CLASS.get(base) == _DEGREE_CLASS.get(inner):
            return _DEGREE_CLASS[base]
    return ""


def match_degree(approved: Any, options: list[str]) -> tuple[str, str]:
    """Return (status, label): exact, equivalent, ambiguous or none. Never guesses."""
    exact = [option for option in options if same_text(option, approved)]
    if len(exact) == 1:
        return "exact", exact[0]
    if len(exact) > 1:
        return "ambiguous", ""
    cls = degree_class(approved)
    if not cls:
        return "none", ""
    equivalent = [option for option in options if degree_class(option) == cls]
    if len(equivalent) == 1:
        return "equivalent", equivalent[0]
    return ("ambiguous" if equivalent else "none"), ""


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _source_approved(row: Any, name: str) -> bool:
    provenance = _get(row, "provenance") or {}
    source = provenance.get(name) if isinstance(provenance, dict) else None
    return bool(_get(source, "user_approved", False)) if source is not None else False


@dataclass
class Record:
    """One candidate history record. ``values`` are approved; ``extracted`` are not."""

    kind: str
    record_id: str
    values: dict[str, str] = field(default_factory=dict)
    extracted: dict[str, str] = field(default_factory=dict)
    excluded: bool = False

    def identity(self, name: str) -> str:
        return self.values.get(name) or self.extracted.get(name, "")

    def approve(self) -> None:
        self.values = {**self.extracted, **self.values}
        self.extracted = {}

    @property
    def label(self) -> str:
        if self.kind == EMPLOYMENT:
            return f"{self.identity('employer')} — {self.identity('title')}".strip(" —")
        return self.identity("institution")


def build_records(kind: str, rows: Any) -> list[Record]:
    names = _EMPLOYMENT_FIELDS if kind == EMPLOYMENT else _EDUCATION_FIELDS
    records: list[Record] = []
    for index, row in enumerate(rows or [], start=1):
        approved: dict[str, str] = {}
        extracted: dict[str, str] = {}
        for name in names:
            raw = _get(row, name)
            if name == "is_current":
                if raw is None:
                    continue
                text = "true" if raw else "false"
            else:
                text = _text(raw)
            if not text:
                continue
            (approved if _source_approved(row, name) else extracted)[name] = text
        record_id = str(_get(row, "record_id") or f"{kind}-{index}")
        records.append(Record(kind, record_id, approved, extracted))
    return records


@dataclass(frozen=True)
class Card:
    """One observed portal card. Keys are Workday's own ids, never list positions."""

    key: str
    values: dict[str, Any]
    has: dict[str, bool]
    required: dict[str, bool]
    committed: dict[str, bool] = field(default_factory=dict)
    dom_owner: str = ""

    def text(self, name: str) -> str:
        return _text(self.values.get(name, ""))

    def date(self, which: str) -> tuple[str, str]:
        return _text(self.values.get(f"{which}_month")), _text(self.values.get(f"{which}_year"))

    @property
    def current(self) -> bool:
        return bool(self.values.get("current"))

    @property
    def blank(self) -> bool:
        filled = any(_text(v) for k, v in self.values.items() if k != "current")
        return not filled and not self.current


def cards_from(section: Any) -> list[Card]:
    cards: list[Card] = []
    for item in (section or {}).get("cards") or []:
        if isinstance(item, dict) and item.get("key"):
            cards.append(Card(str(item["key"]), dict(item.get("values") or {}),
                              dict(item.get("has") or {}), dict(item.get("required") or {}),
                              dict(item.get('committed') or {}), str(item.get('dom_owner') or '')))
    return cards


def matches(card: Card, record: Record) -> bool:
    """Identity match: employer (and title when both present) or institution. Never by index."""
    if record.kind == EMPLOYMENT:
        if not same_text(card.text("employer"), record.identity("employer")):
            return False
        card_title, record_title = card.text("title"), record.identity("title")
        # A titleless record cannot identify one of several roles at the same employer.
        if not record_title:
            return not card_title
        return not card_title or same_text(card_title, record_title)
    return same_text(card.text("institution"), record.identity("institution"))


def _date_key(value: str) -> tuple[int, int | None] | None:
    try:
        return parse_date(value)
    except DateSyntaxError:
        return None


def identity_key(kind: str, record: Record) -> tuple:
    """Duplicate-approved-record detection for one-to-one assignment (review R3)."""
    if kind == EMPLOYMENT:
        return ("employment", _key(record.identity("employer")), _key(record.identity("title")),
                _date_key(record.values.get("start_date", "")), _date_key(record.values.get("end_date", "")))
    degree = record.values.get("degree", "")
    return ("education", _key(record.identity("institution")), degree and degree_class(degree),
            _key(record.values.get("field", "")))


def identity_conflict(card: Card, record: Record) -> bool:
    """True when a shared identity component differs while the card still plausibly belongs to the record (review R3).

    A differing employer/title or institution means the card belongs to a
    DIFFERENT record: that is a non-match, not an ambiguity.
    """
    if record.kind == EMPLOYMENT:
        if not same_text(card.text("employer"), record.identity("employer")):
            return False
        card_title, record_title = card.text("title"), record.identity("title")
        if card_title and record_title and not same_text(card_title, record_title):
            return False
        for which in ("start", "end"):
            approved = _text(record.values.get(f"{which}_date", ""))
            if not approved:
                continue
            try:
                parsed = parse_date(approved)
            except DateSyntaxError:
                continue
            if parsed is None:
                continue
            year, month = parsed
            portal_month, portal_year = card.date(which)
            if portal_year.isdigit() and int(portal_year) != year:
                return True
            if portal_month.isdigit() and month is not None and int(portal_month) != month:
                return True
        return False
    if not same_text(card.text("institution"), record.identity("institution")) and card.text("institution"):
        return False
    portal_degree = card.text("degree")
    approved_degree = record.values.get("degree", "")
    if portal_degree and approved_degree and match_degree(approved_degree, [portal_degree])[0] not in ("exact", "equivalent"):
        return True
    portal_field = card.text("field")
    approved_field = record.values.get("field", "")
    if portal_field and approved_field and not same_text(portal_field, approved_field):
        return True
    return False


def facts_digest(record: Record) -> str:
    """Stable digest over the exact presented facts (review R2): a change creates a new approval question."""
    basis = "\n".join(f"{name}={_text(value)}" for name, value in sorted({**record.extracted, **record.values}.items()) if _text(value))
    return hashlib.sha256(f"{record.kind}|{record.record_id}|{basis}".encode("utf-8")).hexdigest()[:12]


@dataclass
class HistoryNeed:
    """A blocking item. ``question`` empty means a portal-state blocker, not a recordable card."""

    label: str
    reason: str
    question: str = ""
    control: str = "textbox"
    options: list[str] = field(default_factory=list)
    required: bool = True

    @property
    def field_id(self) -> str:
        basis = self.question or self.reason
        return "history:" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:24]


@dataclass
class HistoryOutcome:
    status: str
    needs: list[HistoryNeed] = field(default_factory=list)
    actions: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    verified_fields: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)


class WorkdayHistoryFiller:
    """Observe -> match by identity -> approved fill/add -> read back -> verify."""

    # Late-mounted saved cards (defect 1): a card set counts as complete only
    # after this many consecutive identical, not-loading observations.
    settle_reads = 3
    max_settle_reads = 12
    settle_seconds = 0.25

    def __init__(self, bridge: Any, *, answers: Any = None, employment: Any = (),
                 education: Any = (), emit: Callable[[str, dict[str, Any]], None] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 repair_saved_employment: bool = False, retouch_saved_employment: bool = False) -> None:
        self.bridge = bridge
        self.answers = answers
        self.emit = emit or (lambda _name, _payload: None)
        self._sleep = sleep or time.sleep
        self._repair_saved_employment = repair_saved_employment
        self._retouch_saved_employment = retouch_saved_employment
        self._inventory: dict[str, frozenset[str]] = {}
        self.records: dict[str, list[Record]] = {
            EMPLOYMENT: build_records(EMPLOYMENT, employment),
            EDUCATION: build_records(EDUCATION, education),
        }
        self.needs: list[HistoryNeed] = []
        self._need_keys: set[str] = set()
        self._asked = 0
        self.actions = 0
        self.adds = {EMPLOYMENT: 0, EDUCATION: 0}
        self._written: dict[tuple[str, str, str], Any] = {}
        self._initial_counts: dict[str, int] = {}
        self.assigned: dict[str, dict[str, str]] = {EMPLOYMENT: {}, EDUCATION: {}}
        self._initial_blank_keys: set[tuple[str, str]] = set()
        self._last_cards: dict[tuple[str, str], Card] = {}

    def run(self) -> HistoryOutcome:
        payload = self.bridge.workday_history_snapshot()
        if not payload.get("supported"):
            return HistoryOutcome("unsupported")
        sections = payload.get("sections") or {}
        present = {kind: bool((sections.get(kind) or {}).get("present")) for kind in (EMPLOYMENT, EDUCATION)}
        if not any(present.values()):
            observe = getattr(self.bridge, 'page_state', None)
            wait = getattr(self.bridge, 'wait_for_change', None)
            state = observe() if callable(observe) else None
            active = getattr(state, 'active_headings', []) or []
            if callable(wait) and any(str(h).strip().casefold() == 'my experience' for h in active):
                wait(getattr(state, 'fingerprint', ''), timeout_ms=3000)
                payload = self.bridge.workday_history_snapshot()
                sections = payload.get('sections') or {}
                present = {kind: bool((sections.get(kind) or {}).get('present')) for kind in (EMPLOYMENT, EDUCATION)}
            if not any(present.values()):
                return HistoryOutcome("absent")
        for kind in (EMPLOYMENT, EDUCATION):
            if present[kind]:
                self._section(kind)
        # Verify again after all sections: a later widget action must not
        # invalidate an earlier card's committed values unnoticed.
        for kind, initial in self._initial_counts.items():
            self._verify(kind, initial)
        status = "needs_input" if self.needs else "complete"
        counts = {"employment_records": len(self.records[EMPLOYMENT]),
                  "education_records": len(self.records[EDUCATION]), "adds": sum(self.adds.values())}
        proof=self._approved_readback() if status=='complete' else {}
        return HistoryOutcome(status, list(self.needs), self.actions, counts, proof)

    def _approved_readback(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Record-owned current proof for obsolete generic needs; not a new fact source."""
        payload=self.bridge.workday_history_snapshot()
        if not payload.get('supported'):
            return {}
        result={}
        for kind,assigned in self.assigned.items():
            section=(payload.get('sections') or {}).get(kind) or {}
            cards={card.key:card for card in cards_from(section)}
            if section.get('loading') or not section.get('present') or set(cards)!=set(assigned.values()):
                continue
            records={r.record_id:r for r in self.records[kind] if not r.excluded}
            if set(records)!=set(assigned):
                continue
            proved={}
            for rid,key in assigned.items():
                record,card=records[rid],cards[key]
                if not all(record.values.get(name) for name in self._required(kind)):
                    continue
                values={}
                names=('employer','title','location','summary') if kind==EMPLOYMENT else ('institution','degree','field','gpa')
                for name in names:
                    wanted=record.values.get(name,'')
                    if kind==EDUCATION and name in {'degree','field'}:
                        label='Degree' if name=='degree' else 'Field of Study'
                        wanted=self._answer(f'Workday Education: {record.label} [{record.record_id}] — {label}') or wanted
                    actual=card.text(name)
                    matching=(match_degree(wanted,[actual])[0] in {'exact','equivalent'} if name=='degree'
                              else same_text(wanted,actual))
                    if name in {'institution','field'} and card.committed.get(name) is not True:
                        matching=False
                    if wanted and matching:
                        values[name]=actual
                for which in ('start','end'):
                    try:
                        date=parse_date(record.values.get(which+'_date'))
                    except DateSyntaxError:
                        date=None
                    if date and date[1] is not None and self._same_month(*card.date(which),date[1],date[0]):
                        values[which+'_date']={'month':date[1],'year':date[0]}
                current=record.values.get('is_current')
                if kind==EMPLOYMENT and current in {'true','false'} and card.current==(current=='true'):
                    values['current']=card.current
                proved[key]=values
            result[kind]=proved
        return result

    # --- observation and actuation (bridge only; no page JavaScript here)
    def _cards(self, kind: str) -> list[Card]:
        payload = self.bridge.workday_history_snapshot()
        return cards_from((payload.get("sections") or {}).get(kind))

    def _settled(self, kind: str, *, mutation_guard: bool = False) -> list[Card] | None:
        """Owned cards only after the inventory stops changing (defect 1).

        One partial read is never proof of completeness: a loading section or a
        card set still changing across reads returns None, and the caller stops
        before any reuse or Add.
        """
        previous: tuple[Any, ...] | None = None
        streak = 0
        for attempt in range(self.max_settle_reads):
            section = (self.bridge.workday_history_snapshot().get("sections") or {}).get(kind) or {}
            cards = cards_from(section)
            loading = bool(section.get("loading"))
            signature = (tuple(sorted(card.key for card in cards)), loading)
            streak = 0 if loading else (streak + 1 if signature == previous else 1)
            previous = signature
            # Missing busy markers do not establish absence. Before reusing a blank
            # slot or adding a card, observe the entire bounded window.
            required = self.max_settle_reads if mutation_guard else self.settle_reads
            if streak >= required:
                return cards
            if attempt + 1 < self.max_settle_reads:
                self._sleep(self.settle_seconds)
        return None

    def _claim_slot(self, kind: str, claimed: set[str]) -> str:
        """Revalidate immediately before reusing a blank card or adding one (defect 1).

        The settled inventory must still equal the set this run began with. A
        card that appeared since then is neither reused nor ignored, and nothing
        is selected by list position.
        """
        settled = self._settled(kind, mutation_guard=True)
        if settled is None or frozenset(card.key for card in settled) != self._inventory.get(kind):
            self._need(f"Workday {_title(kind)} cards changed while loading; nothing was added; reopen the section and rerun")
            return ""
        blank = next((card for card in settled if card.blank and card.key not in claimed), None)
        key = blank.key if blank else self._add(kind)
        if key:
            self._initial_blank_keys.add((kind, key))
        return key

    def _card(self, kind: str, key: str) -> Card:
        for card in self._cards(kind):
            if card.key == key:
                self._last_cards[kind, key] = card
                return card
        self._last_cards.pop((kind, key), None)
        return Card(key, {}, {}, {})

    def _act(self, kind: str, action: dict[str, Any], label: str) -> dict[str, Any] | None:
        if action.get("op") != "options":
            payload = self.bridge.workday_history_snapshot()
            section = (payload.get("sections") or {}).get(kind) or {}
            cards = cards_from(section)
            keys = [card.key for card in cards]
            expected = self._inventory.get(kind)
            key = str(action.get("key") or "")
            record_ids = [rid for rid, assigned_key in self.assigned[kind].items() if assigned_key == key]
            target = next((card for card in cards if card.key == key), None)
            record = next((record for record in self.records[kind] if record_ids == [record.record_id]), None)
            newly_blank = (kind, key) in self._initial_blank_keys
            identity_pending = newly_blank and not any(section == kind and card_key == key
                for section, card_key, _ in self._written)
            identity_ok = not key or (target is not None and record is not None and
                (target.blank if identity_pending else matches(target, record)))
            previous = self._last_cards.get((kind, key))
            observation_ok = not key or identity_pending or (previous is not None and previous == target)
            if (not payload.get("supported") or not section.get("present") or section.get("loading")
                    or expected is None or len(keys) != len(set(keys)) or frozenset(keys) != expected
                    or (key and len(record_ids) != 1) or not identity_ok or not observation_ok):
                self._need(f"Workday {_title(kind)} history inventory changed or is incomplete; nothing was changed; reopen the section and rerun")
                return None
        self.actions += 1
        try:
            guarded_action = dict(action)
            if kind == EMPLOYMENT and self._retouch_saved_employment and action.get('op') in {'set', 'date'}:
                guarded_action['retouch'] = True
            if action.get("op") != "options":
                # Node repeats this comparison at the actuator boundary; the
                # Python observation alone is not permission to overwrite.
                guarded_action["expected_history"] = {
                    "section": kind, "keys": sorted(keys),
                    "card": ({"key": target.key, "values": target.values, "has": target.has,
                              "required": target.required, "committed": target.committed,
                              **({"dom_owner": target.dom_owner} if target.dom_owner else {})} if key else None),
                }
            result = self.bridge.workday_history_act(guarded_action)
        except Exception as exc:  # noqa: BLE001 - only the bridge's own tool error is an honest stop
            if type(exc).__name__ != "BrowserToolError":
                raise
            self._need(f"{label} could not be completed in Workday ({getattr(exc, 'code', 'tool_error')})")
            return None
        self.emit("workday_history_action", {"section": kind, "op": action.get("op"),
                                             "committed": bool(result.get("committed"))})
        if result.get('committed') and action.get('key'):
            key = str(action['key'])
            if action.get('op') in {'set', 'choose'}:
                self._written[kind, key, str(action['field'])] = action.get('value')
            elif action.get('op') == 'current':
                self._written[kind, key, 'current'] = bool(action.get('checked'))
            elif action.get('op') == 'date':
                for component in ('month', 'year'):
                    self._written[kind, key, f"{action['which']}_{component}"] = action[component]
        return result

    # --- questions and needs (replay uses only this workflow's exact saved answers)
    def _answer(self, question: str) -> str | None:
        lookup = getattr(self.answers, "history_answer", None)
        if not callable(lookup) or not question:
            return None
        try:
            value = lookup(question)
        except Exception:  # noqa: BLE001 - a lookup failure is simply not an answer
            return None
        text = _text(value)
        return text or None

    def _need(self, reason: str, *, question: str = "", options: Any = (), control: str = "textbox",
              required: bool = True) -> None:
        key = question or reason
        if key in self._need_keys:
            return
        self._need_keys.add(key)
        if question:
            self._asked += 1
        need = HistoryNeed(label=question or reason, reason=reason, question=question, control=control,
                           options=[str(o) for o in options], required=required)
        self.needs.append(need)
        self.emit("workday_history_needs_input", {"question": bool(question), "options": len(need.options)})
        recorder = getattr(self.answers, "record_needs_for", None)
        if question and callable(recorder):
            field_obj = BrowserField(field_id=need.field_id, label=question, group_label=question,
                                     control=control, required=required,
                                     options=[OptionItem(value=o, label=o) for o in need.options])
            try:
                recorder(field_obj, reason, options=list(need.options) or None)
            except Exception:  # noqa: BLE001 - the Needs Input stop is already recorded above
                pass

    def _ask(self, question: str, *, reason: str, options: Any = (), control: str | None = None) -> str | None:
        answer = self._answer(question)
        if answer is not None and (not options or answer in [str(o) for o in options]):
            return answer
        self._need(reason, question=question, options=options,
                   control=control or ("combobox" if options else "textbox"))
        return None

    # --- section loop
    def _section(self, kind: str) -> None:
        if kind == EDUCATION:
            self._education_entry_question()
        cards = self._settled(kind)
        if cards is None:
            self._need(f"Workday {_title(kind)} history did not finish loading; nothing was added or changed; reopen the section and rerun")
            return
        if kind == EMPLOYMENT and self._repair_saved_employment:
            cards = self._remove_approved_duplicates(cards)
            if cards is None:
                return
        initial = len(cards)
        self._initial_counts[kind] = initial
        self._inventory[kind] = frozenset(card.key for card in cards)
        asked_start = self._asked
        claimed: set[str] = set()
        claimed_identities: set[tuple] = set()
        for record in self.records[kind]:
            if record.excluded:
                continue
            # Review R3: one card per record, one record per card. Candidates
            # exclude already-claimed keys, and a shared-component conflict
            # (dates/degree/field) is ambiguity to resolve BEFORE mutation —
            # never silently matched onto a neighbouring card.
            candidates = [card for card in cards if card.key not in claimed and matches(card, record)]
            if len(candidates) > 1:
                self._need(f"{record.label} matches {len(candidates)} Workday {_title(kind)} cards; remove the duplicate in Workday and rerun")
                claimed.update(card.key for card in candidates)
                continue
            if candidates:
                key = candidates[0].key
                claimed.add(key)
                claimed_identities.add(identity_key(kind, record))
                self.assigned[kind][record.record_id] = key
                self._reconcile(kind, record, key)
                cards = self._cards(kind)
                continue
            conflicting = [card for card in cards if card.key not in claimed
                           and not matches(card, record) and identity_conflict(card, record)]
            if conflicting:
                self._need(f"{record.label} conflicts with Workday {_title(kind)} card {conflicting[0].key} "
                           f"on shared facts (dates or degree/field); review before any change")
                continue
            if not self._approved_ready(kind, record):
                continue
            identity = identity_key(kind, record)
            if identity in claimed_identities:
                self._need(f"Two approved {_title(kind)} records share the identity {record.label} [{record.record_id}]; review the records")
                continue
            key = self._claim_slot(kind, claimed)
            if not key:
                continue
            claimed.add(key)
            claimed_identities.add(identity)
            self.assigned[kind][record.record_id] = key
            self._populate(kind, record, key)
            cards = self._cards(kind)
        for card in cards:
            if card.key in claimed:
                continue
            if not card.blank:
                self._need(f"Workday {_title(kind)} card {card.key} does not match an approved record; review it in Workday")
            elif self._asked == asked_start:
                self._need(f"Workday {_title(kind)} has an empty card ({card.key}) with no approved record")
        self._verify(kind, initial)

    def _remove_approved_duplicates(self, cards: list[Card]) -> list[Card] | None:
        """Repair observed copies before any card IDs are assigned to records."""
        records = [record for record in self.records[EMPLOYMENT] if not record.excluded]
        for _ in range(len(cards)):
            duplicates = None
            for record in records:
                matches_record = [card for card in cards if matches(card, record)]
                if len(matches_record) < 2:
                    continue
                retained, *copies = matches_record
                if (sum(matches(retained, other) for other in records) != 1
                        or not self._approved_employment_copy(retained, record)
                        or not all(copy.values == retained.values and copy.has == retained.has
                                   and copy.required == retained.required and copy.committed == retained.committed
                                   and copy.dom_owner and copy.dom_owner != retained.dom_owner
                                   for copy in copies)
                        or not retained.dom_owner):
                    self._need('Workday employment has conflicting or unverified duplicate cards; review the rows before continuing')
                    return None
                duplicates = (retained, copies[-1])
            if duplicates is None:
                return cards
            retained, copy = duplicates
            receipt = self.bridge.workday_history_act({
                'op': 'remove_duplicate', 'key': copy.key, 'retained_key': retained.key,
                'expected_history': {
                    'section': EMPLOYMENT, 'keys': sorted(card.key for card in cards),
                    'card': {'key': copy.key, 'values': copy.values, 'has': copy.has,
                             'required': copy.required, 'committed': copy.committed, 'dom_owner': copy.dom_owner},
                    'retained_owner': retained.dom_owner,
                },
            })
            self.actions += 1
            after = self._settled(EMPLOYMENT)
            if not receipt.get('committed') or after is None or len(after) != len(cards) - 1:
                self._need('Workday employment duplicate removal did not verify; reopen and review the rows')
                return None
            cards = after
        return cards

    def _approved_employment_copy(self, card: Card, record: Record) -> bool:
        if not all(record.values.get(name) for name in ('employer', 'title', 'start_date')):
            return False
        for name in ('employer', 'title', 'location', 'summary'):
            current, approved = card.text(name), record.values.get(name, '')
            if card.has.get(name) and (current or approved) and not same_text(current, approved):
                return False
        if not card.has.get('employer') or not card.has.get('title') or not card.has.get('start'):
            return False
        try:
            start = parse_date(record.values.get('start_date'))
            end = parse_date(record.values.get('end_date'))
        except DateSyntaxError:
            return False
        if not start or start[1] is None or not self._same_month(*card.date('start'), start[1], start[0]):
            return False
        if record.values.get('is_current') == 'true':
            return end is None and card.current and not any(card.date('end'))
        return bool(end and end[1] is not None and not card.current
                    and self._same_month(*card.date('end'), end[1], end[0]))

    def _education_entry_question(self) -> None:
        if self.records[EDUCATION]:
            return
        school = self._ask("Workday Education: School or University for the first education entry",
                           reason="Workday shows an Education section but no approved education record is available")
        if school:
            self.records[EDUCATION].append(Record(EDUCATION, "education-entry-1", values={"institution": school}))

    def _add(self, kind: str) -> str:
        result = self._act(kind, {"op": "add", "section": kind}, _title(kind))
        if not result or not result.get("key"):
            self._need(f"Workday {_title(kind)} Add control did not produce a new card")
            return ""
        self.adds[kind] += 1
        key = str(result["key"])
        self._inventory[kind] = self._inventory.get(kind, frozenset()) | {key}
        return key

    def _verify(self, kind: str, initial: int) -> None:
        cards = {card.key: card for card in self._cards(kind)}
        expected = initial + self.adds[kind]
        if len(cards) != expected:
            self._need(f"Workday {_title(kind)} has {len(cards)} cards, expected {expected}; review before continuing")
        for (section, key, name), expected_value in self._written.items():
            if section != kind:
                continue
            card = cards.get(key)
            actual = card.values.get(name) if card is not None else None
            if name.endswith(('_month', '_year')):
                try:
                    matches_value = int(actual) == int(expected_value)
                except (TypeError, ValueError):
                    matches_value = False
            elif name == 'current':
                matches_value = actual is expected_value
            else:
                matches_value = same_text(_text(actual), _text(expected_value))
            if card is not None and card.committed.get(name) is False:
                matches_value=False
            if not matches_value:
                self._need(f"Workday {_title(kind)} card {key}: {name} no longer matches its committed value; review before continuing")
        by_id = {record.record_id: record for record in self.records[kind]}
        for record_id, key in self.assigned[kind].items():
            card = cards.get(key)
            record = by_id.get(record_id)
            if card is None or record is None:
                self._need(f"{_title(kind)} record could not be verified in Workday")
            elif kind == EMPLOYMENT and not same_text(card.text("employer"), record.identity("employer")):
                self._need(f"{record.label} did not verify in Workday")

    _FIELD_NAMES = {"employer": "Employer", "title": "Job title", "start_date": "Start month and year (MM/YYYY)",
                    "institution": "School or University", "location": "Location",
                    "summary": "Role description", "field": "Field of Study", "gpa": "GPA"}

    @staticmethod
    def _required(kind: str) -> tuple[str, ...]:
        return ("employer", "title", "start_date") if kind == EMPLOYMENT else ("institution",)

    @staticmethod
    def _month_ok(text: str) -> bool:
        try:
            parsed = parse_date(text)
        except DateSyntaxError:
            return False
        return parsed is not None and parsed[1] is not None

    # --- approval gate: extracted values are never written or added without a decision
    def _review(self, kind: str, record: Record) -> bool:
        # Review R2: approval binds to these EXACT facts, not to the stable
        # record identity. Any later change of the extracted facts produces a
        # new digest, so an old approval can never authorize new facts.
        digest = facts_digest(record)
        question = f"Workday {_title(kind)} record to approve: {record.label} [{record.record_id}] facts {digest}"
        answer = self._ask(
            question,
            reason=(f"{record.label} came from resume extraction and needs your approval before Workday changes; "
                    f"approval binds the exact facts revision {digest}"),
            options=REVIEW_OPTIONS,
        )
        if answer == REVIEW_OPTIONS[0]:
            record.approve()
            return True
        if answer == REVIEW_OPTIONS[1]:
            record.excluded = True
        return False

    def _approved_ready(self, kind: str, record: Record) -> bool:
        """Required facts must be approved (review, or an explicit answer) before a card is added."""
        for name in self._required(kind):
            if record.values.get(name):
                continue
            if record.extracted.get(name) and not self._review(kind, record):
                return False
            if record.values.get(name):
                continue
            label = self._FIELD_NAMES.get(name, name)
            answer = self._ask(f"Workday {_title(kind)}: {record.label} [{record.record_id}] — {label}",
                               reason=f"{record.label}: {label} is required and not approved")
            if not answer:
                return False
            if name == "start_date" and not self._month_ok(answer):
                self._need(f"{record.label}: start must be a month and year (MM/YYYY)")
                return False
            record.values[name] = answer
        return True

    def _populate(self, kind: str, record: Record, key: str) -> None:
        if kind == EMPLOYMENT:
            if not self._set(kind, key, "employer", record.values["employer"], f"{record.label}: Employer"):
                return
        else:
            result = self._act(kind, {"op": "choose", "key": key, "field": "institution",
                                      "value": record.values["institution"]}, f"{record.label}: School or University")
            if result is None or not result.get("committed"):
                if result is not None:
                    self._need(f"{record.label}: School or University did not verify in Workday")
                return
        self._reconcile(kind, record, key)

    def _reconcile(self, kind: str, record: Record, key: str) -> None:
        if record.excluded:
            return
        if kind == EMPLOYMENT:
            employer = self._card(kind, key).text('employer')
            if (self._retouch_saved_employment and record.values.get('employer')
                    and same_text(employer, record.values['employer'])):
                self._set(kind, key, 'employer', record.values['employer'], f'{record.label}: Employer')
            self._text(kind, record, key, "title", required=True)
            self._text(kind, record, key, "location", required=False)
            self._text(kind, record, key, "summary", required=False)
            self._date(kind, record, key, "start")
            self._end_or_current(record, key)
            return
        if self._card(EDUCATION,key).committed.get('institution') is False:
            if not self._approved_ready(EDUCATION,record):
                return
            if not self._choose_text(record,key,'institution',record.values['institution']):
                return
        self._degree(record, key)
        self._field(record, key)
        self._gpa(record, key)
        self._date(kind, record, key, "start")
        self._date(kind, record, key, "end")

    # --- writers: every write is read back by the actuator and must commit
    def _set(self, kind: str, key: str, name: str, value: str, label: str) -> bool:
        result = self._act(kind, {"op": "set", "key": key, "field": name, "value": value}, label)
        if result is None:
            return False
        if not result.get("committed"):
            self._need(f"{label} did not verify in Workday; check the field and rerun")
            return False
        return True

    def _set_date(self, kind: str, key: str, which: str, month: int, year: int, label: str) -> bool:
        result = self._act(kind, {"op": "date", "key": key, "which": which, "month": month, "year": year}, label)
        if result is None:
            return False
        if not result.get("committed"):
            self._need(f"{label} did not verify in Workday; check the date and rerun")
            return False
        return True

    def _set_current(self, key: str, checked: bool, label: str) -> bool:
        result = self._act(EMPLOYMENT, {"op": "current", "key": key, "checked": checked}, label)
        if result is None:
            return False
        if not result.get("committed"):
            self._need(f"{label} current-role status did not verify in Workday")
            return False
        return True

    def _choose_text(self, record: Record, key: str, name: str, value: str) -> bool:
        label = f"{record.label}: {self._FIELD_NAMES.get(name, name)}"
        result = self._act(EDUCATION, {"op": "choose", "key": key, "field": name, "value": value}, label)
        if result is None:
            return False
        if not result.get("committed"):
            self._need(f"{label} did not verify in Workday; choose the exact approved option")
            return False
        return True

    def _conflict(self, kind: str, record: Record, label: str, portal: str, approved: str, apply: Callable[[], Any]) -> None:
        """Portal and approved values differ: the operator decides; nothing is overwritten silently."""
        question = (f"Workday {_title(kind)}: {record.label} [{record.record_id}] — {label} differs "
                    f"(Workday: {portal}; approved: {approved})")
        answer = self._ask(question, reason=f"{label} in Workday differs from the approved fact", options=CONFLICT_OPTIONS)
        if answer == CONFLICT_OPTIONS[1]:
            apply()

    @staticmethod
    def _same_month(month_text: str, year_text: str, month: int, year: int) -> bool:
        try:
            return int(month_text) == month and int(year_text) == year
        except ValueError:
            return False

    def _text(self, kind: str, record: Record, key: str, name: str, *, required: bool) -> None:
        label = self._FIELD_NAMES.get(name, name)
        card = self._card(kind, key)
        portal = card.text(name)
        required = required or bool(card.required.get(name))
        approved = record.values.get(name, "")
        if not approved:
            if portal or not required:
                return
            if record.extracted.get(name) and not self._review(kind, record):
                return
            approved = record.values.get(name, "")
            if not approved:
                answer = self._ask(f"Workday {_title(kind)}: {record.label} [{record.record_id}] — {label}",
                                   reason=f"{record.label}: {label} is required by Workday and not approved")
                if not answer:
                    return
                record.values[name] = answer
                approved = answer
        if not card.has.get(name):
            if required:
                self._need(f"{record.label}: {label} control is not present on the Workday card")
            return
        if not portal:
            self._set(kind, key, name, approved, f"{record.label}: {label}")
            return
        if kind == EMPLOYMENT and self._retouch_saved_employment and same_text(portal, approved):
            self._set(kind, key, name, approved, f"{record.label}: {label}")
            return
        if not same_text(portal, approved):
            self._conflict(kind, record, label, portal, approved,
                           lambda: self._set(kind, key, name, approved, f"{record.label}: {label}"))

    def _date(self, kind: str, record: Record, key: str, which: str) -> None:
        name = f"{which}_date"
        label = f"{'Start' if which == 'start' else 'End'} date"
        if kind == EMPLOYMENT and which == "end":
            return  # employment end is handled by _end_or_current
        card = self._card(kind, key)
        # Review R6: observed requiredness is retained. A missing widget for a
        # mandatory date is an actionable need, never a skipped field.
        required = bool((kind == EMPLOYMENT and which == "start")
                        or card.required.get(f"{which}_date") or card.required.get(which))
        if not card.has.get(which):
            if not required:
                return  # no observed optional date widget: nothing is invented or typed elsewhere
            self._need(f"{record.label}: {label} is required but the Workday card has no date control")
            return
        if not record.values.get(name) and required and record.extracted.get(name):
            if not self._review(kind, record) or record.excluded:
                return
        approved = record.values.get(name, "")
        month_text, year_text = card.date(which)
        portal_set = bool(month_text or year_text)
        if not approved:
            if not required or portal_set:
                return
            answer = self._ask(f"Workday {_title(kind)}: {record.label} [{record.record_id}] — {label} (MM/YYYY)",
                               reason=f"{record.label}: {label} is required and not approved")
            if not answer:
                return
            record.values[name] = approved = answer
        try:
            parsed = parse_date(approved)
        except DateSyntaxError:
            self._need(f"{record.label}: {label} '{approved}' is not a recognized month and year")
            return
        if parsed is None:
            return
        year, month = parsed
        if month is None:
            if portal_set:
                return  # year-only approval never overrides a portal month/year
            answer = self._ask(f"Workday {_title(kind)}: {record.label} [{record.record_id}] — {label} month and year (MM/YYYY)",
                               reason=f"{record.label}: {label} has a year but no month; the month is needed")
            if not answer or not self._month_ok(answer):
                if answer:
                    self._need(f"{record.label}: {label} must be a month and year (MM/YYYY)")
                return
            year, month = parse_date(answer)  # type: ignore[misc]
        if not portal_set:
            self._set_date(kind, key, which, month, year, f"{record.label}: {label}")
            return
        if self._same_month(month_text, year_text, month, year):
            if kind == EMPLOYMENT and self._retouch_saved_employment:
                self._set_date(kind, key, which, month, year, label)
            return
        self._conflict(kind, record, label, f"{month_text}/{year_text}", f"{month:02d}/{year}",
                       lambda: self._set_date(kind, key, which, month, year, f"{record.label}: {label}"))

    def _end_or_current(self, record: Record, key: str) -> None:
        card = self._card(EMPLOYMENT, key)
        label = f"{record.label}: End date"
        current = record.values.get("is_current", "")
        end_text = record.values.get("end_date", "")
        try:
            parsed_end = parse_date(end_text)
        except DateSyntaxError:
            self._need(f"{record.label}: approved end date '{end_text}' is not a recognized month and year")
            return
        portal_end = any(card.date("end"))
        if current == "true":
            if parsed_end is not None:
                self._need(f"{record.label}: approved facts give both a current role and an end date; confirm which is correct")
                return
            if portal_end:
                self._need(f"{record.label}: Workday has an end date but the approved role is current; correct it in Workday")
                return
            if not card.current:
                self._set_current(key, True, label)
            return
        if parsed_end is not None and parsed_end[1] is not None:
            year, month = parsed_end
            if card.current:
                self._conflict(EMPLOYMENT, record, "Current role", "current", f"ended {month:02d}/{year}",
                               lambda: self._apply_end(key, month, year, label))
                return
            if not portal_end:
                self._set_date(EMPLOYMENT, key, "end", month, year, label)
                return
            end_month, end_year = card.date("end")
            if not self._same_month(end_month, end_year, month, year):
                self._conflict(EMPLOYMENT, record, "End date", f"{end_month}/{end_year}", f"{month:02d}/{year}",
                               lambda: self._set_date(EMPLOYMENT, key, "end", month, year, label))
            elif self._retouch_saved_employment:
                self._set_date(EMPLOYMENT, key, "end", month, year, label)
            return
        if current == "false" and card.current and parsed_end is None:
            # Review R5: an explicit approved not-current can never silently
            # accept a portal checkbox that is checked; ask, then uncheck only
            # if the operator confirms.
            self._conflict(EMPLOYMENT, record, "Current role", "current", "not current",
                           lambda: self._set_current(key, False, label))
            return
        if card.current or portal_end:
            return  # Workday's own explicit state is preserved, not reinterpreted
        answer = self._ask(f"Workday Work Experience: {record.label} [{record.record_id}] — End date (MM/YYYY), or Current if ongoing",
                           reason=f"{record.label}: end date or current status is not approved")
        if not answer:
            return
        if answer.strip().lower() == "current":
            self._set_current(key, True, label)
            return
        if not self._month_ok(answer):
            self._need(f"{record.label}: end must be a month and year (MM/YYYY) or Current")
            return
        # parse_date returns (year, month): the earlier unpack swapped them
        # (12/2018 became month 2018, year 12) and the actuator rejected it.
        year_end, month_end = parse_date(answer)  # type: ignore[misc]
        self._set_date(EMPLOYMENT, key, "end", month_end, year_end, label)

    def _apply_end(self, key: str, month: int, year: int, label: str) -> None:
        if self._set_current(key, False, label):
            self._set_date(EMPLOYMENT, key, "end", month, year, label)

    def _degree_options(self, key: str, record: Record) -> list[str]:
        result = self._act(EDUCATION, {"op": "options", "key": key, "field": "degree"}, f"{record.label}: Degree")
        return [str(option) for option in (result or {}).get("options") or []]

    def _choose_degree(self, record: Record, key: str, label: str) -> bool:
        return self._choose_text(record, key, "degree", label)

    def _choose_matching_degree(self, record: Record, key: str, approved: str) -> bool:
        status, label = match_degree(approved, self._degree_options(key, record))
        if status in ("exact", "equivalent"):
            return self._choose_degree(record, key, label)
        self._need(f"{record.label}: no unique Workday Degree option matches the approved degree")
        return False

    def _degree(self, record: Record, key: str) -> None:
        card = self._card(EDUCATION, key)
        question = f"Workday Education: {record.label} [{record.record_id}] — Degree"
        approved = self._answer(question) or record.values.get("degree", "") or ""
        portal = card.text("degree")
        if portal:
            if approved and match_degree(approved, [portal])[0] not in ("exact", "equivalent"):
                self._conflict(EDUCATION, record, "Degree", portal, approved,
                               lambda: self._choose_matching_degree(record, key, approved))
            return
        options = self._degree_options(key, record)
        if approved and match_degree(approved, options)[0] in ("exact", "equivalent"):
            self._choose_matching_degree(record, key, approved)
            return
        if not options:
            self._need(f"{record.label}: Workday Degree options could not be read")
            return
        answer = self._ask(f"Workday Education: {record.label} [{record.record_id}] — Degree",
                           reason=f"{record.label}: no unique Workday Degree option matches the approved degree",
                           options=options, control="combobox")
        if answer:
            self._choose_degree(record, key, answer)

    def _field(self, record: Record, key: str) -> None:
        card = self._card(EDUCATION, key)
        question = f"Workday Education: {record.label} [{record.record_id}] — Field of Study"
        approved = self._answer(question) or record.values.get("field", "") or ""
        portal = card.text("field")
        if not approved:
            if (portal and card.committed.get('field') is not False) or not card.required.get('field'):
                if not portal and card.has.get('field') and not card.required.get('field'):
                    reconcile = getattr(self.answers, 'reconcile_optional_history_omission', None)
                    if callable(reconcile):
                        reconcile(question)
                return
            approved = self._ask(question, reason=f"{record.label}: required Field of Study is not approved")
            if not approved:
                return
        if portal:
            if not same_text(portal, approved):
                self._conflict(EDUCATION, record, "Field of Study", portal, approved,
                               lambda: self._choose_text(record, key, "field", approved))
            elif card.committed.get('field') is False:
                self._choose_text(record,key,'field',approved)
            return
        if not card.has.get("field"):
            self._need(f"{record.label}: Field of Study control is not present on the Workday card")
            return
        result = self._act(EDUCATION, {"op": "choose", "key": key, "field": "field", "value": approved},
                           f"{record.label}: Field of Study")
        if result is None or result.get("committed"):
            return
        options = [str(option) for option in result.get("options") or []]
        if not options:
            self._need(f"{record.label}: approved Field of Study has no Workday match")
            return
        answer = self._ask(f"Workday Education: {record.label} [{record.record_id}] — Field of Study",
                           reason=f"{record.label}: Field of Study needs an exact Workday option",
                           options=options, control="combobox")
        if answer:
            self._choose_text(record, key, "field", answer)

    def _gpa(self, record: Record, key: str) -> None:
        card = self._card(EDUCATION, key)
        question = f"Workday Education: {record.label} [{record.record_id}] — GPA"
        approved = record.values.get("gpa", "") or self._answer(question) or ""
        if not approved:
            if card.text('gpa') or not card.required.get('gpa'):
                return  # optional: nothing supplied, nothing converted or inferred
            approved = self._ask(question, reason=f"{record.label}: required GPA is not approved; no conversion is inferred")
            if not approved:
                return
        scale = record.values.get("gpa_scale", "")
        value = f"{approved} / {scale}" if scale else approved
        if not card.has.get("gpa"):
            if card.required.get('gpa'):
                self._need(f"{record.label}: GPA control is not present on the Workday card")
            return
        portal = card.text("gpa")
        if not portal:
            self._set(EDUCATION, key, "gpa", value, f"{record.label}: GPA")
        elif not same_text(portal, value) and not same_text(portal, approved):
            self._conflict(EDUCATION, record, "GPA", portal, value,
                           lambda: self._set(EDUCATION, key, "gpa", value, f"{record.label}: GPA"))
