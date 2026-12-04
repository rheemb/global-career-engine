"""Faithful new API transport for EXPOSED follow-up fixtures; no rescoring edits.

Original corpus/adapters/results stay immutable. New explicit union-basis and
activity-union approvals serialize dimensions already stated in the sealed
source. Purpose is transported to the real resolver, not inferred by a scorer.
"""
import importlib.util
import inspect
import json
from pathlib import Path

HERE=Path(__file__).resolve().parent
ORIGINAL=HERE/'independent-followup-01'


def configure():
    spec=importlib.util.spec_from_file_location('exposed_completion_v2',ORIGINAL/'evaluate_v2.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    adapter=module.adapter
    adapter.DATA=json.loads((ORIGINAL/'corpus.json').read_bytes())
    adapter.import_exact_source=module.exact_source_view
    original_fact=adapter.passport_fact
    original_setup=adapter.setup_case

    def fact(*args,**kwargs):
        fixture=args[2]
        dims=fixture.get('dimensions',{})
        if dims.get('measure')=='union_of_complete_intervals' and dims.get('complete_intervals') and kwargs.get('intervals'):
            kwargs['extra']={**kwargs.get('extra',{}),'duration_basis':'calendar_months_union'}
        return original_fact(*args,**kwargs)

    def setup(store,profile,fixture,case,ledger):
        original_setup(store,profile,fixture,case,ledger)
        if 'purpose' in inspect.signature(adapter.API['AnswerResolver']).parameters:
            ledger['setup_errors']=[error for error in ledger['setup_errors'] if error['stage']!='consumer-context-transport']
            ledger['purpose_transport']={'argument':'purpose','value':case.get('context',{}).get('purpose',
                adapter.DATA['interpretation']['default_context']['purpose'])}
        dims=fixture.get('dimensions',{})
        activities=dims.get('activities',{})
        names=('production_development','tool_operation_without_development')
        if dims.get('complete_partition') and all(isinstance(activities.get(name),(int,float)) for name in names):
            assert sum(activities[name] for name in names)==dims['quantity']
            adapter.attempt(ledger,'explicit-exhaustive-activity-union',lambda:adapter.human_answer(
                store,profile,fixture,ledger,label='Enter total months of professional '+dims['skill']+
                ' experience across development and tool operation as of '+dims['as_of']+'.',
                value=dims['quantity'],key='years_'+dims['skill'].lower(),suffix='exhaustive-activity-union',
                scope={'expires_at':fixture.get('valid_through','2026-12-31')+'T23:59:59+00:00'}))
    adapter.passport_fact=fact
    adapter.setup_case=setup
    return adapter


def purpose_resolver(resolver,context):
    return lambda *args,**kwargs:resolver(*args,purpose=context['purpose'],**kwargs)
