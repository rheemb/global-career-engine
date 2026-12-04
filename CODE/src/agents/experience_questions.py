"""Typed duration meaning and exact arithmetic only; no fact/approval authority."""
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from fractions import Fraction
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from src.etl.content_boundary import SourceRole, as_data, label_untrusted

EXPERIENCE_KEYS = {'years_python':'python','years_sql':'sql',
                   'years_data_analysis':'data analysis','years_data_engineering':'data engineering',
                   **{'years_'+subject:subject for subject in (
                       'rust','julia','scala','kotlin','go','r','elixir','swift','clojure',
                       'typescript','java','ruby','php','javascript','postgresql')}}
VERSION = 'qualified-experience/v1'
_SUBJECTS = {**{subject:r'\b'+re.escape(subject)+r'\b' for subject in EXPERIENCE_KEYS.values()},
              # The ordinary verb "go" does not identify a programming language.
              'go':r'\bgo(?= (?:experience|programming|language|development|professionally|months?|years?)\b)|(?<=professional )go\b|(?<=personal )go\b|(?<=academic )go\b',
              'data analysis':r'\bdata analys(?:is|t|ts)\b|\bdata analytics\b',
             'data engineering':r'\bdata engineer(?:ing|s)?\b'}
_UNITS = {'years':r'\b(?:years?|yrs?|yoe)\b', 'months':r'\b(?:months?|mos?)\b', 'hours':r'\b(?:hours?|hrs?)\b'}
# Only explicit half-open boundaries establish a reusable window. A bare date
# range or a relative period never acquires an inferred endpoint convention.
_EXACT_WINDOW = re.compile(r'\b(?:from|between|during) (\d{4}) (\d{2}) (\d{2}) inclusive '
                           r'(?:to|through|and) (\d{4}) (\d{2}) (\d{2}) exclusive\b')
_MONTHS = {name:index for index,name in enumerate((
    'january','february','march','april','may','june','july','august',
    'september','october','november','december'),1)}
_MONTHS.update({name[:3]:index for name,index in list(_MONTHS.items())})
_MONTHS['sept']=9
_MONTH_NAMES='(?:'+'|'.join(sorted(_MONTHS,key=len,reverse=True))+')'
_MEASUREMENT_DATE=re.compile(r'\b(?P<intro>as\s+of|on)\s+(?P<stamp>\d{4}-\d{2}-\d{2}|'
    r'\d{1,2}\s+'+_MONTH_NAMES+r'\s+\d{4}|'+_MONTH_NAMES+r'\s+\d{1,2},?\s+\d{4})\b',re.I)
_FORMAT_NOTE=re.compile(r'\b(?:decimals|fractions) (?:are )?(?:accepted|allowed)\b')
_NUMBER_WORDS={word:str(value) for value,word in enumerate((
    'zero','one','two','three','four','five','six','seven','eight','nine','ten',
    'eleven','twelve','thirteen','fourteen','fifteen','sixteen','seventeen','eighteen','nineteen','twenty'))}
_PREDICATE_OPERATORS={'at least':'ge','at most':'le','more than':'gt','greater than':'gt',
    'over':'gt','less than':'lt','fewer than':'lt','under':'lt','exactly':'eq'}
_COMPARISON=re.compile(r'\b(?P<operator>'+'|'.join(_PREDICATE_OPERATORS)+r')\s+'
    r'(?P<amount>\d+(?:\.\d+)?|'+'|'.join(_NUMBER_WORDS)+r')\b(?![\w./])',re.I)


def _without_windows(text):
    return _EXACT_WINDOW.sub(' ',text)


class ExperiencePredicate(BaseModel):
    """A query over a duration, never a stored duration or approval."""
    model_config = ConfigDict(extra='forbid', frozen=True)
    operator: Literal['ge','gt','le','lt','eq']
    threshold: str
    negated: bool = False
    response: Literal['yes_no','true_false'] = 'yes_no'


class ExperienceMeaning(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    version: str = VERSION
    canonical_key: str = ''
    subject: str = ''
    experience_type: Literal['professional','personal','academic','mixed','unknown'] = 'unknown'
    unit: Literal['years','months','hours',''] = ''
    measurement: Literal['duration','historical_note'] = 'duration'
    display: Literal['exact','completed_years'] = 'exact'
    temporal_basis: Literal['as_confirmed','current','as_of'] = 'as_confirmed'
    as_of: str = ''
    jurisdiction: str = ''
    employer_bound: bool = False
    qualifiers: dict[str, str] = Field(default_factory=dict)
    predicate: ExperiencePredicate | None = None
    supported: bool = False
    reason: str = ''


def _norm(text):
    return re.sub(r'[^a-z0-9]+',' ',unicodedata.normalize('NFKC',text).casefold()).strip()


def _measurement_date(question):
    """Canonicalize one explicit measurement date, never a range or relative date.

    `on DATE` is accepted only for a stated total, where it names the total's
    measurement date rather than a day on which experience was accumulated.
    Numeric slash dates, missing years and multiple dates stay unparsed/manual.
    """
    matches=list(_MEASUREMENT_DATE.finditer(question))
    if len(matches)>1:return question,'multiple measurement dates require clarification'
    if not matches:
        return question,'exact as-of date required' if re.search(r'\bas\s+of\b',question,re.I) else ''
    match=matches[0]
    if match['intro'].casefold()=='on' and not re.search(r'\btotal\b',question,re.I):
        return question,'an on-date requires explicit total measurement meaning'
    raw=match['stamp'].casefold()
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}',raw):stamp=date.fromisoformat(raw)
        else:
            parts=raw.replace(',','').split()
            day,month=(int(parts[0]),_MONTHS[parts[1]]) if parts[0].isdigit() else (int(parts[1]),_MONTHS[parts[0]])
            stamp=date(int(parts[2]),month,day)
    except (ValueError,KeyError):return question,'invalid as-of date'
    return question[:match.start()]+'as of '+stamp.isoformat()+question[match.end():],''


def _predicate_question(question,field):
    """Extract one explicit comparison and its polarity before duration parsing.

    Only observed choice controls enter this grammar. The remaining body still
    passes every subject/type/window/qualifier guard; unknown words are never
    stripped to make a predicate eligible.
    """
    if getattr(field,'control','') not in {'radio','select','combobox','listbox'} or not getattr(field,'options',[]):
        return question,None,''
    raw=' '.join(question.split())
    match=re.fullmatch(r'(?P<date>as of \d{4}-\d{2}-\d{2}[, ]+)?'
        r'(?P<head>do you (?:not )?have|do you lack|is it true that you do (?:not )?have|is it false that you have|did you (?:not )?accumulate|have you (?:not )?(?:completed|accumulated)|is your)\s+(?P<body>.+)',raw,re.I)
    if not match:return question,None,''
    body=match['body']
    comparisons=list(_COMPARISON.finditer(body))
    if len(comparisons)!=1:return question,None,'one explicit duration comparison is required'
    comparison=comparisons[0]
    if not any(re.search(pattern,_norm(body)) for pattern in _UNITS.values()):
        return question,None,'comparison requires explicit duration units'
    before=body[:comparison.start()]
    adjacent=re.search(r'\bnot\s+$',before,re.I)
    negated=bool(re.search(r'\b(not|lack|false)\b',match['head'],re.I))
    if adjacent:
        if negated:return question,None,'multiple negations require clarification'
        negated=True
        before=before[:adjacent.start()]
    amount=comparison['amount'].casefold()
    amount=_NUMBER_WORDS.get(amount,amount)
    predicate=ExperiencePredicate(operator=_PREDICATE_OPERATORS[comparison['operator'].casefold()],
        threshold=format(number(amount),'f'),negated=negated,
        response='true_false' if match['head'].casefold().startswith('is it false') else 'yes_no')
    return (match['date'] or '')+'Enter '+before+' '+body[comparison.end():],predicate,''


def duration_intent(question):
    text = _norm(question)
    return bool((re.search(r'\b(experience|tenure)\b',text) and
                 (any(re.search(pattern,text) for pattern in _SUBJECTS.values()) or
                  re.search(r'\b(professional|personal|academic|mixed|total|how many|how long)\b',text)))
                or ((any(re.search(pattern,text) for pattern in _UNITS.values()) or re.match(r'^(?:for )?how long\b',text)) and
                    any(re.search(pattern,text) for pattern in _SUBJECTS.values())))


def qualification_constraints(text, reference_date=None):
    """Observed restrictions, not inferred facts. Counts remain source-owned."""
    result={}
    if re.search(r'\bfull time\b',text):
        text=re.sub(r'\bdo not count part time or fte conversions\b','',text)
    reference_date=reference_date or datetime.now(timezone.utc).date()
    windows=_EXACT_WINDOW.findall(text)
    if windows:
        if len(windows)!=1:return {},'multiple dated windows require separate approved counts'
        parts=windows[0]
        try:
            start=date(*map(int,parts[:3]));end=date(*map(int,parts[3:]))
        except ValueError:return {},'invalid dated window'
        if end<=start:return {},'dated window must have a later exclusive endpoint'
        result['period']='window:'+start.isoformat()+'/'+end.isoformat()
        text=_without_windows(text)
    if re.search(r'\b(?:this|current|previous|prior|next|last|past)\s+(?:calendar\s+)?(?:\d+\s+)?(?:days?|weeks?|months?|quarters?|decades?|centur(?:y|ies))\b',text):
        return {},'unsupported time period requires explicit dated qualification'
    if re.search(r'\b(?:this|current) (?:calendar )?year\b|\byear to date\b|\bytd\b',text):
        result['period']='calendar_year:'+str(reference_date.year)
    fixed=re.findall(r'\b(?:in|during|within|for) (?:the )?(?:calendar )?(?:year )?((?:19|20)\d{2})\b',text)
    if fixed:
        periods={'calendar_year:'+year for year in fixed}
        if len(periods)>1 or (result.get('period') and result['period'] not in periods):
            return {},'multiple time periods require separate approved counts'
        result['period']=next(iter(periods))
    if re.search(r'\b(uninterrupted|continuous|continuously|consecutive|consecutively|unbroken|non stop)\b|\bin a row\b|\bwithout (?:any )?(breaks|interruptions|gaps)\b|\bno (breaks|interruptions|gaps)\b',text):
        result['continuity']='uninterrupted'
    if re.search(r'\blongest (?:uninterrupted|continuous)\b|\blongest (?:uninterrupted )?spell\b',text):
        result.update(continuity='uninterrupted',measure='longest_spell')
    if re.search(r'\b(intermittent|discontinuous|sporadic|non consecutive)\b',text):
        if 'continuity' in result:return {},'contradictory continuity requirements'
        result['continuity']='intermittent'
    if re.search(r'\b(full time equivalent|equivalent full time|fte)\b',text):
        result['workload']='full_time_equivalent'
    elif re.search(r'\bfull time\b',text):
        result['workload']='full_time'
    elif re.search(r'\bpart time\b',text):
        result['workload']='part_time'
    basis=re.search(r'\bon (?:a )?(\d+) hour (?:week )?basis\b',text)
    if basis:
        if result.get('workload')!='full_time_equivalent' or int(basis[1])<=0:return {},'workload basis requires an explicit FTE measure'
        result['full_time_basis_hours']=basis[1]
    if re.search(r'\bfull time\b',text) and re.search(r'\bpart time\b',text):
        return {},'multiple workload measures require explicit separate counts'
    activities=[]
    activity_text=text
    for pattern in _SUBJECTS.values():activity_text=re.sub(pattern,' ',activity_text)
    activity_text=' '.join(activity_text.split())
    if re.search(r'\bdevelopment (?:or|and) tool operation\b',text):
        result['activity_union']='production_development+tool_operation_without_development'
    compositions=[name for name,pattern in {
        'permanent_employee':r'\bpermanent employee\b',
        'fixed_term_employee':r'\bfixed term employee\b',
        'self_employed':r'\bself employed\b',
    }.items() if re.search(pattern,text)]
    if len(compositions)>1:return {},'multiple employment components require separate measures'
    if compositions:result['employment_composition']=compositions[0]
    if re.search(r'\bcount (?:simultaneous roles only|overlap) once\b|\bcounting (?:concurrent roles|overlapping calendar time) once\b',text):
        result['overlap']='count_once'
    for activity,pattern in {
        'teaching':r'\b(teaching|taught|teacher|instructing|instructed|tutoring|tutored|educating)\b|\btraining (?:other people|others|students)\b',
        'team_leadership':r'\bteam leadership\b|\bteam lead\b|\b(?:leading|led|managing|managed|supervising|supervised) (?:a |the )?(?:teams?|people|engineers|developers)\b|\bpeople management\b',
        'project_leadership':r'\bproject leadership\b|\b(?:leading|led|managing|managed) (?:a |the )?projects?\b',
        'production_development':r'\b(?:developing|developed|development of) production (?:software|applications)\b',
        'software_development':r'\bsoftware development(?: activity)?\b',
    }.items():
        if re.search(pattern,activity_text):activities.append(activity)
    if len(activities)>1:return {},'multiple activities require separate approved counts'
    if activities:result['activity']=activities[0]
    elif re.search(r'\bleadership\b',text):result['activity']='leadership'
    elif re.search(r'\bmanagement\b',text):result['activity']='management'
    if re.search(r'\b(?:exclud\w*|except|outside|without|not including) (?:any |the )?internships?\b|\bnon internship\b|\binternships? excluded\b',text):
        result['internships']='excluded'
    elif re.search(r'\binternships?\b|\bintern experience\b',text):
        # An internship-only total is not the all-professional total either.
        return {},'internship inclusion requires an explicit supported measure'
    if re.search(r'\bpaid (?:employment|work|positions?|roles?)\b|\bcompensated (?:employment|work)\b|\bfor pay\b',text) or re.search(r'\bpaid (?:professional )?employment\b',activity_text):
        result['compensation']='paid'
    return result,''


def _qualification_grammar(text,qualifiers):
    text=re.sub(r'\bregardless of weekly hours\b','',text)
    if qualifiers.get('workload')=='full_time':text=re.sub(r'\bdo not count part time or fte conversions\b','',text)
    if qualifiers.get('full_time_basis_hours'):text=re.sub(r'\bon (?:a )?\d+ hour (?:week )?basis\b','',text)
    if qualifiers.get('activity_union'):text=re.sub(r'\b(?:across )?development (?:or|and) tool operation\b','',text)
    if qualifiers.get('overlap'):text=re.sub(r'\bcount (?:simultaneous roles only|overlap) once\b|\bcounting (?:concurrent roles|overlapping calendar time) once\b','',text)
    return ' '.join(text.split())


def unknown_duration_qualifiers(text, qualifiers):
    """Fail closed on unparsed restrictions instead of silently dropping them.

    This is intentionally a bounded grammar, not an open-ended language model.
    Known grammar words do not carry fact authority; substantive restrictions
    must be represented in the typed qualifier packet before they are reusable.
    """
    text=_qualification_grammar(_without_windows(text),qualifiers)
    text=re.sub(r'\bpaid or unpaid\b','',text)
    text=re.sub(r'\bas of \d{4} \d{2} \d{2}\b','',text)
    text=re.sub(r'\b(?:in|during|within|for) (?:the )?(?:calendar )?(?:year )?(?:19|20)\d{2}\b','',text)
    for pattern in _SUBJECTS.values():text=re.sub(pattern,'',text)
    for pattern in _UNITS.values():text=re.sub(pattern,'',text)
    allowed=set(('how many much long what is are was were be been being do does did have has had you your i my '
                 'of with in a an the and or using use used work worked working experience tenure background '
                   'please enter provide indicate specify state report give tell us select choose which describes band number amount length duration exact approved '
                   'total overall cumulative complete lifetime completed elapsed spent exposure gain gaining gained earn earning earned accumulate accumulating accumulated acquired expressed measured listed reported '
                  'professional professionally occupational commercial industry workplace personal personally hobby hobbies academic academically '
                  'coursework university college classroom class mixed combined across settings programming coding capacity required optional '
                 'application applications question questions questionnaire skills job specific only so far as at for this our employer company organization '
                 'current currently today now to date calendar year years row germany german jurisdiction united states usa uk kingdom britain based').split())
    additions={
        'period':'this current calendar year to date ytd',
        'continuity':'uninterrupted continuous continuously consecutive consecutively unbroken non stop in a row without any no breaks interruptions gaps intermittent discontinuous sporadic',
        'workload':'full time equivalent fte part actual employed employment',
        'measure':'longest spell',
        'overlap':'complete approved intervals history',
        'employment_composition':'permanent fixed term employee self employed consulting',
        'activity':{'teaching':'teaching taught teacher instructing instructed tutoring tutored educating training other others people students',
                    'team_leadership':'team teams leadership lead leading led managing managed supervising supervised people engineers developers management',
                     'project_leadership':'project projects leadership leading led managing managed',
                      'production_development':'developing developed development production software applications',
                      'software_development':'software development activity',
                    'leadership':'leadership','management':'management'},
        'internships':'excluding excluded exclude except outside without not including any the non internship internships',
        'compensation':'paid employment work position positions role roles compensated pay',
    }
    for key,value in qualifiers.items():
        words=additions.get(key,'')
        if isinstance(words,dict):words=words.get(value,'')
        allowed.update(words.split())
    return sorted({word for word in text.split() if word not in allowed})


def interpret(question, field=None, *, reference_date=None):
    question = as_data(label_untrusted(SourceRole.QUESTION,question))
    question,date_error=_measurement_date(question)
    question,predicate,predicate_error=_predicate_question(question,field)
    text = _FORMAT_NOTE.sub(' ',_norm(question))
    text=re.sub(r'\bas a decimal number of\b','',text)
    text=re.sub(r'\bwithout updating it for elapsed time\b|\bnot an elapsed time estimate\b','',text)
    text=re.sub(r'\ballow decimals\b','',text)
    display='exact'
    if re.search(r'\bcompleted whole years\b',text):
        display='completed_years'
        text=re.sub(r'\bcompleted whole years\b','years',text)
        text=re.sub(r'\bdiscard any partial year\b','',text)
        text=re.sub(r'\b(?:discard|discarding) (?:any )?remaining months\b','',text)
    historical=re.fullmatch(r'copy (?:the )?historical (.+?) (months?|years?|hours?) value from (?:your|the) old unqualified note do not treat it as a current or professional total',text)
    if historical:
        key=next((key for key,subject in EXPERIENCE_KEYS.items() if subject==historical[1]),'')
        section=_norm(str(getattr(field,'section','') or ''))
        if key and section in {'','skills','application questions'} and not getattr(field,'placeholder',None):
            unit=next(name for name,pattern in _UNITS.items() if re.fullmatch(pattern,historical[2]))
            return ExperienceMeaning(canonical_key=key,subject=historical[1],measurement='historical_note',unit=unit,supported=True)
    # This complement explicitly requests the all-compensation total. It is
    # not a paid-only restriction and cannot turn an approved paid subtotal
    # into a general professional fact.
    text=re.sub(r'\bpaid or unpaid\b',' ',text)
    subjects = [subject for subject,pattern in _SUBJECTS.items() if re.search(pattern,text)]
    duration = bool(re.search(r'\b(experience|tenure|worked|working|work|background)\b|^(?:for )?how long\b',text) or any(re.search(pattern,text) for pattern in _UNITS.values()))
    if not subjects or not duration:
        return ExperienceMeaning(reason='no supported skill-specific duration meaning')
    subject = subjects[0] if len(subjects)==1 else ''
    key = next((key for key,value in EXPERIENCE_KEYS.items() if value==subject),'')
    data = dict(subject=subject,canonical_key=key,predicate=predicate,display=display)
    def reject(reason):
        return ExperienceMeaning(**data,reason=reason)
    if date_error:return reject(date_error)
    if predicate_error:return reject(predicate_error)
    if len(subjects)!=1:
        return reject('multiple subjects require separate qualified facts')
    if re.search(r'\b(django|flask|numpy|pandas|pytorch|tensorflow|spark|postgres|mysql|oracle|azure|aws|gcp)\b|\bsql server\b|\b(?:python|sql) \d',text):
        return reject('additional skill/version/environment qualifiers require their own evidence')
    if re.search(r'\b(such as|e g|for example)\b',text):
        return reject('a subject example does not establish the requested total')
    qualifier_text=text+' '+_norm(str(getattr(field,'section','') or ''))+' '+_norm(str(getattr(field,'placeholder','') or ''))
    qualifiers,error=qualification_constraints(qualifier_text,reference_date)
    data['qualifiers']=qualifiers
    if error:return reject(error)
    text=_qualification_grammar(text,qualifiers)
    subject_match=re.search(_SUBJECTS[subject],text)
    tail=_without_windows(text[subject_match.end():]) if subject_match else ''
    if re.search(r'\b(?:and|or|plus|including|alongside|together with)\s+(?!professional\b|personal\b|academic\b|hobby\b)',tail):
        return reject('compound experience scope requires separate confirmation')
    head=re.sub(r'^as of \d{4} \d{2} \d{2}\s+','',text)
    head=re.sub(r'^for (?=how (?:many|long|much)\b)','',head)
    numeric_choice=bool(re.match(r'^(select|choose|which duration)\b',head) and getattr(field,'control','') in
                        {'select','radio','combobox','listbox'} and getattr(field,'options',[]))
    interval_question=qualifiers.get('overlap')=='count_once' and re.match(r'^across\b',head) and re.search(r'\bhow many\b',head)
    if not numeric_choice and not interval_question and not re.match(r'^(how|what|number|total|please|enter|provide|indicate|specify|state|give|report|duration|your|professional|personal|academic|mixed|years?|months?|hours?)\b',head):
        return reject('a quantitative duration question is required, not an inferred yes/no or skill rating')
    negation_text=re.sub(r'\b(?:without (?:any )?(?:breaks|interruptions|gaps)|no (?:breaks|interruptions|gaps)|without (?:any |the )?internships?|not including (?:any |the )?internships?)\b','',text)
    if re.search(r'\b(not|never|without|no|zero|free of|free from|non professional|nonprofessional|lack|less experience)\b'
                 r'|\b(?:don|doesn|didn|won|wouldn|shouldn|couldn|mustn|needn|isn|aren|wasn|weren|haven|hasn|hadn|can) t\b',negation_text):
        return reject('negated or excluded experience requires clarification')
    if re.search(r'\b(family|relative|spouse|partner|father|mother|colleague)\b',text):
        return reject('the question does not establish applicant experience')
    scope_text = text+' '+_norm(str(getattr(field,'section','') or ''))
    types = [kind for kind,pattern in {
        'professional':r'\b(professional|professionally|occupational|commercial|paid employment|paid work|work experience|workplace|industry experience)\b',
        'personal':r'\b(personal|personally|hobby|hobbies|personal projects)\b',
        'academic':r'\b(academic|academically|coursework|university|classroom|college)\b',
    }.items() if re.search(pattern,scope_text)]
    combined = bool(re.search(r'\b(mixed|combined|total across)\b',scope_text) or
                    (len(types)==3 and re.search(r'\bacross\b',scope_text) and not re.search(r'\bor\b',scope_text)))
    kind = 'mixed' if combined else types[0] if len(types)==1 else 'unknown'
    data['experience_type'] = kind
    if kind=='unknown' or (len(types)>1 and not combined):
        return reject('professional/personal/academic scope is unknown or ambiguous')
    hints = [str(getattr(field,'placeholder','') or ''),str(getattr(field,'section','') or '')]
    hints.extend(str(option.label or option.value) for option in getattr(field,'options',[]) if not option.disabled)
    unit_text = scope_text+' '+_qualification_grammar(_norm(' '.join(hints)),qualifiers)
    # A calendar-year restriction is not a request to measure in years.
    unit_text=re.sub(r'\b(?:this|current) (?:calendar )?year\b|\byear to date\b|\bytd\b','',unit_text)
    units = [unit for unit,pattern in _UNITS.items() if re.search(pattern,unit_text)]
    if len(units)!=1:
        return reject('expected duration unit is missing or contradictory')
    data['unit'] = units[0]
    if display=='completed_years' and (units[0]!='years' or predicate):return reject('completed years requires a numeric years display')
    window_text=re.sub(r'\b(?:in|during|within|for) (?:the )?(?:calendar )?(?:year )?(?:19|20)\d{2}\b','',_without_windows(text))
    if re.search(r'\b(last|past|within|since|before|after|between|until|during)\b',window_text):
        return reject('a restricted time window requires an explicitly matching dated fact')
    if qualifiers.get('period') and re.search(r'\b(?:this|current) (?:calendar )?year\b|\byear to date\b|\bytd\b',qualifier_text):
        data['temporal_basis']='current'
    stamp = re.search(r'\bas of\s+(\d{4}-\d{2}-\d{2})\b',question,re.I)
    if stamp:
        try:date.fromisoformat(stamp[1])
        except ValueError:return reject('invalid as-of date')
        if re.search(r'\b(current|currently|today|now)\b',text) and stamp[1]!=(reference_date or datetime.now(timezone.utc).date()).isoformat():
            return reject('current experience requires a matching current measurement date')
        data.update(temporal_basis='as_of',as_of=stamp[1])
    elif 'as of' in text:
        return reject('exact as-of date required')
    elif re.search(r'\b(current|currently|today|now)\b',text):
        data['temporal_basis']='current'
    jurisdictions = {code for pattern,code in ((r'\bin (?:germany|german jurisdiction)\b|\bgerman experience\b','DE'),(r'\bin (?:the )?(?:united states|usa|us)\b|\bus based\b','US'),(r'\bin (?:the )?(?:united kingdom|uk|britain)\b|\buk based\b','GB')) if re.search(pattern,text)}
    if len(jurisdictions)>1:
        return reject('multiple experience jurisdictions require clarification')
    data['jurisdiction'] = next(iter(jurisdictions),'')
    if re.search(r'\b(at|for) (your|my|another|any|a different) (current )?(employer|company)\b',text):
        return reject('experience employer is not the observed destination employer')
    data['employer_bound'] = bool(re.search(r'\b(at|for) (this|our|the) (employer|company|organization)\b',text))
    if data['employer_bound']:data['qualifiers']['experience_employer']='destination'
    # Named employers/unsupported locations are not silently discarded.
    stripped = re.sub(r'\b(at|for) (this|our|the) (employer|company|organization)\b','',head)
    stripped=_without_windows(stripped)
    stripped=re.sub(r'\b(?:in|during|within|for) (?:the )?(?:calendar )?(?:year )?(?:19|20)\d{2}\b','',stripped)
    locations_removed=re.sub(r'\bin (?:total|years?|months?|hours?|python|sql|data analysis|data analytics|data engineering|a professional capacity|paid employment|paid work|university|college|class|your career|germany|german jurisdiction|the united states|united states|usa|us|the united kingdom|united kingdom|uk|britain|a row)\b','',window_text)
    locations_removed=re.sub(r'\bin (?:calendar|full time equivalent|full time|part time|fte) (?:years?|months?|hours?)\b','',locations_removed)
    for pattern in _SUBJECTS.values():
        locations_removed=re.sub(r'\bin (?:'+pattern+r')','',locations_removed)
    if qualifiers.get('period'):
        locations_removed=re.sub(r'\bin (?:the )?(?:this|current) (?:calendar )?year\b','',locations_removed)
    if re.search(r'\b(?:at|for)\b',stripped) or re.search(r'\bin\b',locations_removed):
        return reject('additional employer/location conditions require explicit supported scope')
    if unknown_duration_qualifiers(qualifier_text,qualifiers):
        return reject('unparsed experience qualifications require explicit clarification')
    return ExperienceMeaning(**data,supported=True)


def number(value):
    if isinstance(value,bool) or value is None:
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and result>=0 else None
    except (InvalidOperation,ValueError):
        return None


def quantity(value, default_unit):
    if not isinstance(value,(str,int,float,Decimal)) or isinstance(value,bool):
        return None
    matched = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(years?|yrs?|months?|mos?|hours?|hrs?)?\s*',str(value),re.I)
    if not matched:
        return None
    unit = default_unit
    if matched[2]:
        unit = next(unit for unit,pattern in _UNITS.items() if re.search(pattern,matched[2].lower()))
    return number(matched[1]),unit


def convert(value, source_unit, target_unit):
    value = number(value)
    if value is None or source_unit not in _UNITS or target_unit not in _UNITS:
        return None
    if source_unit==target_unit:
        return value
    if {source_unit,target_unit} != {'years','months'}:
        return None  # Hours do not establish working days/months/years.
    exact = Fraction(value)*12 if source_unit=='years' else Fraction(value)/12
    denominator = exact.denominator
    for prime in (2,5):
        while denominator%prime==0:denominator//=prime
    if denominator!=1:return None
    converted = Decimal(exact.numerator)/Decimal(exact.denominator)
    if Fraction(converted)!=exact:return None
    return converted


def text_number(value):
    return format(value.normalize(),'f')


def display_conversion(value,source_unit,meaning):
    if meaning.display=='completed_years' and source_unit in {'years','months'} and meaning.unit=='years':
        exact=Fraction(number(value))/(12 if source_unit=='months' else 1)
        return Decimal(exact.numerator//exact.denominator)
    return convert(value,source_unit,meaning.unit)


def quantity_identity(value,unit):
    return ('months',Fraction(number(value))*(12 if unit=='years' else 1)) if unit in {'years','months'} else (unit,Fraction(number(value)))


def fact_quantity(fact):
    intervals = []
    for interval in fact.supported_intervals:
        try:
            start,end = date.fromisoformat(interval['start']),date.fromisoformat(interval['end'])
        except (ValueError,TypeError,KeyError):
            return None
        if end<=start:
            return None
        intervals.append((start,end))
    intervals.sort()
    union=fact.conditions.get('duration_basis')=='calendar_months_union'
    if not union and any(a[1]>b[0] for a,b in zip(intervals,intervals[1:])):
        return None
    if union:
        if not intervals or any(start.day!=1 or end.day!=1 for start,end in intervals):return None
        merged=[]
        for start,end in intervals:
            if merged and start<=merged[-1][1]:merged[-1]=(merged[-1][0],max(end,merged[-1][1]))
            else:merged.append((start,end))
        intervals=merged
    qualifiers=fact.conditions.get('experience_qualifiers',{})
    if not isinstance(qualifiers,dict):return None
    if qualifiers.get('continuity')=='uninterrupted' and any(a[1]!=b[0] for a,b in zip(intervals,intervals[1:])):
        return None
    value = number(fact.quantity)
    if value is not None:
        return (value,fact.unit) if fact.unit in _UNITS else None
    if qualifiers.get('workload')=='full_time_equivalent':return None
    if not intervals or fact.conditions.get('duration_basis') not in {'calendar_months','calendar_months_union'} or any(start.day!=end.day for start,end in intervals):
        return None
    months = sum((end.year-start.year)*12+end.month-start.month for start,end in intervals)
    return Decimal(months),'months'


def _option_interval(option, default_unit):
    """Explicit nonnegative numeric bounds only; returns no inferred buckets."""
    n=r'\d+(?:\.\d+)?'
    suffix=r'\s*(?P<unit>years?|yrs?|months?|mos?|hours?|hrs?)?'
    patterns=[
        (rf'(?P<low>{n})\s*(?:[-–]|through)\s*(?P<high>{n})'+suffix,True,True),
        (rf'(?P<low>{n})\s+to\s+(?P<high>{n})'+suffix+r'(?:\s+inclusive)?',True,True),
        (rf'at least\s+(?P<low>{n})\s+but less than\s+(?P<high>{n})'+suffix,True,False),
        (rf'(?P<low>{n})\s+to less than\s+(?P<high>{n})'+suffix,True,False),
        (rf'(?:less than|under)\s+(?P<high>{n})'+suffix,True,False),
        (rf'at most\s+(?P<high>{n})'+suffix,True,True),
        (rf'(?:more than|over)\s+(?P<low>{n})'+suffix,False,True),
        (rf'at least\s+(?P<low>{n})'+suffix,True,True),
        (rf'(?P<low>{n})'+suffix+r'\s+or more',True,True),
        (rf'(?P<low>{n})\s*\+'+suffix,True,True),
    ]
    for pattern,low_inclusive,high_inclusive in patterns:
        match=re.fullmatch(pattern,option.strip(),re.I)
        if not match:continue
        values=match.groupdict()
        low=number(values.get('low'))
        high=number(values.get('high'))
        if low is not None and high is not None and (low>high or low==high and not (low_inclusive and high_inclusive)):
            return None
        raw=values.get('unit')
        unit=next((name for name,unit_pattern in _UNITS.items() if raw and re.fullmatch(unit_pattern,raw,re.I)),default_unit)
        return low,high,low_inclusive,high_inclusive,unit
    return None


def format_experience_answer(value, meaning, field=None):
    """Format an exact approved duration or evaluate its explicit query predicate."""
    if not isinstance(meaning,ExperienceMeaning):meaning=ExperienceMeaning.model_validate(meaning)
    if not meaning.supported:return None
    predicate=meaning.predicate
    if predicate is None:
        if meaning.display=='completed_years':value=number(value).to_integral_value(rounding=ROUND_FLOOR)
        return format_quantity(value,meaning.unit,field)
    if getattr(field,'control','') not in {'radio','select','combobox','listbox'} or not getattr(field,'options_complete',False):
        return None
    value,threshold=number(value),number(predicate.threshold)
    if value is None or threshold is None:return None
    truth={'ge':value>=threshold,'gt':value>threshold,'le':value<=threshold,'lt':value<threshold,'eq':value==threshold}[predicate.operator]
    if predicate.negated:truth=not truth
    wanted=('true' if truth else 'false') if predicate.response=='true_false' else ('yes' if truth else 'no')
    options=[str(option.label or option.value) for option in getattr(field,'options',[]) if not option.disabled]
    hits=[option for option in options if option.strip().casefold()==wanted]
    return hits[0] if len(hits)==1 else None


def format_quantity(value, unit, field=None):
    if value is None or value.as_tuple().exponent < -6:
        return None
    options = [str(option.label or option.value) for option in getattr(field,'options',[]) if not option.disabled]
    if getattr(field,'control','') in {'radio','select','combobox','listbox','multiselect'} and (not getattr(field,'options_complete',False) or not options):
        return None
    if options:
        hits = []
        for option in options:
            parsed = quantity(option,unit)
            if parsed and convert(parsed[0],parsed[1],unit)==value:
                hits.append(option)
                continue
            bound=_option_interval(option,unit)
            if bound:
                low,high,low_inclusive,high_inclusive,option_unit=bound
                comparable=convert(value,unit,option_unit)
                if comparable is None:continue
                above=low is None or (comparable>=low if low_inclusive else comparable>low)
                below=high is None or (comparable<=high if high_inclusive else comparable<high)
                if above and below:hits.append(option)
        return hits[0] if len(hits)==1 else None
    if getattr(field,'input_type',None) not in (None,'','text','number'):
        return None
    for name,compare in (('min',lambda a,b:a>=b),('max',lambda a,b:a<=b)):
        raw = getattr(field,name,None)
        if raw not in (None,''):
            limit = number(raw)
            if limit is None or not compare(value,limit):return None
    step = getattr(field,'step',None)
    if step in (None,'') and getattr(field,'input_type',None)=='number':
        step='1'  # HTML number controls have an effective default step of one.
    if step not in (None,'','any'):
        step_value = number(step)
        minimum = number(getattr(field,'min',None)) or Decimal(0)
        if not step_value or (value-minimum)%step_value:return None
    if getattr(field,'control','textbox') not in {'textbox','textarea','text','number'}:
        return None
    return text_number(value)
