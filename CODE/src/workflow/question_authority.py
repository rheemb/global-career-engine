"""S4 question identity and atomic adapters; no applicant values in diagnostics."""
from contextlib import contextmanager
import hashlib,json,types

def digest(value):
 return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()

def context_hash(q):
 return digest({k:q.get(k) for k in ('question_id','workflow_id','plan_id','browser_field_id','field_signature','page_context','page_path','control','record_id','record_scope')})

def revision(q):
 # Advisory suggestion timestamps are not answer authority or option changes.
 return digest({k:q.get(k) for k in ('question_id','workflow_id','question','plan_id','browser_field_id','field_signature','page_context','control','options_json','options_hash','required','status','answer_value_json','canonical_key','resolved_at')})

class AtomicStore:
 """Bind the existing shared services to one BEGIN IMMEDIATE connection."""
 def __init__(self,store,connection):self._store=store;self._connection=connection
 def __getattr__(self,name):
  value=getattr(self._store,name)
  if isinstance(value,types.MethodType) and value.__self__ is self._store:return types.MethodType(value.__func__,self)
  return value
 @contextmanager
 def transaction(self):yield self._connection
 @contextmanager
 def _read(self):yield self._connection

def normalise(control,value,options,*,draft=False,legacy=False):
 """Shared typed contract. Offered textual labels retain exact spelling."""
 if control not in {'textbox','textarea','text','radio','select','combobox','listbox','multiselect','checkbox','toggle','number','email','tel','url','date'}:
  raise ValueError('unsupported question control')
 if control in {'checkbox','toggle'} and not options:
  if value is None and draft:return False
  if legacy and isinstance(value,str) and value in {'Yes','No','yes','no'}:return value
  if not isinstance(value,bool):raise ValueError('this checkbox requires a boolean')
  return value
 if control=='checkbox' and len(options)==1 and isinstance(value,str):
  if value.strip().casefold()!=str(options[0]).strip().casefold():raise ValueError('answer is not an allowed option')
  return str(options[0])
 multi=control in {'multiselect','listbox'} or control=='checkbox'
 if multi:
  if value is None and draft:return []
  if not isinstance(value,list) or any(not isinstance(x,str) for x in value):raise ValueError('this question requires a list of choices')
  if len(set(value))!=len(value) or any(not x.strip() for x in value):raise ValueError('select each nonblank choice only once')
  values=value
 else:
  if value is None and draft:return ''
  if not isinstance(value,str):raise ValueError('this question requires a textual answer')
  values=[value]
 if options:
  exact={str(x).strip().casefold():str(x) for x in options}
  if any(x.strip().casefold() not in exact for x in values if x or not draft):raise ValueError('answer is not an allowed option')
  values=[exact.get(x.strip().casefold(),x) for x in values]
 return values if multi else values[0]
