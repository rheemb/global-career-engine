"""S2 additive read contracts, synthetic durable store only."""
import json
from unittest.mock import patch, Mock
from src.db.workflow_store import WorkflowStore
from src.etl.intake import ingest_jobs_durable
from src.workflow import ui_server

def seeded(tmp_path,n):
    store=WorkflowStore(tmp_path/'state.sqlite')
    ingest_jobs_durable([{'company':f'S2 Example {i:04d}','title':f'Engineer {i:04d}','url':f'https://example.invalid/jobs/{i}','description':f'Synthetic career role {i}. Python pipelines.','country':'US'} for i in range(n)],store=store,source='s2-synthetic')
    return store,ui_server.build_ui_workflow_context(store=store,service_factory=lambda _:None)

def test_later_grid_pages_reach_records_after_200(tmp_path):
    store,ctx=seeded(tmp_path,550)
    with patch.object(ui_server,'get_ui_workflow_context',return_value=ctx):
        replies=[json.loads(ui_server.route_get('/api/workflows',f'page={page}&page_size=200&sort=role&dir=asc')[2]) for page in [1,2,3]]
    assert [len(r['rows']) for r in replies]==[200,200,150]
    assert len({row['id'] for r in replies for row in r['rows']})==550
    assert all(r['total']==550 for r in replies)
    assert replies[2]['page']==3

def test_source_job_detail_is_read_only_and_has_no_workflow_identity(tmp_path):
    store,ctx=seeded(tmp_path,1)
    job=store.list_jobs()[0]
    before=(len(store.list_cases()),len(store.list_commands()))
    with patch.object(ui_server,'get_ui_workflow_context',return_value=ctx):
        status,_,body=ui_server.route_get('/api/source-jobs/'+job['job_id'])
    assert status==200
    data=json.loads(body)
    assert data['record_type']=='source_job' and data['workflow_id'] is None
    assert data['job_id']==job['job_id'] and 'Synthetic career role' in data['source']['text']
    assert before==(len(store.list_cases()),len(store.list_commands()))==(0,0)


def add_case_fixture(store, job, number):
    from src.workflow.domain import WorkflowState,WorkflowInitiator,InitiatorSource,ExecutionMode,TargetCountry,WorkflowStatus,JDExtractionResult,JDExtractionContent,JDExtractionSource,JDExtractionStatus,JDExtractionMethod
    w=WorkflowState(workflow_id=f'wf-s2-io-{number}',job_id=job['job_id'],job_revision_id='s2-read-fixture',execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,destination_country_code='US',initiator=WorkflowInitiator(source=InitiatorSource.UI),status=WorkflowStatus.READY,jd=JDExtractionResult(status=JDExtractionStatus.SUCCESS,method=JDExtractionMethod.MANUAL,source=JDExtractionSource(original_url=job['url']),content=JDExtractionContent(company='Older fixture snapshot company',title='Older fixture snapshot title',plain_text='Synthetic only.')))
    store.ensure_case(w);store.save_checkpoint(w.workflow_id,w.workflow_id,{'workflow':w,'node_trace':[],'route':'__end__'})
    return w.workflow_id


def test_all_grid_csv_is_not_truncated_to_public_page_limit(tmp_path):
    import csv,io
    store,ctx=seeded(tmp_path,550)
    with patch.object(ui_server,'get_ui_workflow_context',return_value=ctx):
        status,_,body=ui_server.route_get('/api/workflows/export-csv')
        public=json.loads(ui_server.route_get('/api/workflows','page_size=100000')[2])
    assert status==200
    rows=list(csv.DictReader(io.StringIO(body.decode('utf-8-sig'))))
    assert len(rows)==len({r['Workflow ID'] for r in rows})==550
    assert len(public['rows'])==200 and public['page_size']==200 and public['total']==550


def test_default_grid_uses_bounded_job_reads_and_one_state_decode_per_case(tmp_path):
    store,ctx=seeded(tmp_path,50)
    jobs=store.list_jobs()[:10]
    ids=[add_case_fixture(store,j,i) for i,j in enumerate(jobs)]
    with patch.object(store,'list_jobs',wraps=store.list_jobs) as reads,patch('src.db.workflow_store.decode_graph_state',wraps=__import__('src.db.workflow_store',fromlist=['decode_graph_state']).decode_graph_state) as states,patch.object(ui_server,'get_ui_workflow_context',return_value=ctx):
        data=json.loads(ui_server.route_get('/api/workflows')[2])
    assert len(data['rows'])==data['total']==50
    assert reads.call_count<=3, 'Job metadata must not rescan the whole job table per workflow'
    assert states.call_count==10, 'Decode every case exactly once in the batch; do not omit or re-decode cases'
    lookup={row['id']:row for row in data['rows']}
    assert all(lookup[wid]['company']==job['company'] and lookup[wid]['role']==job['title'] for wid,job in zip(ids,jobs))


def test_custom_job_lookup_keeps_its_existing_precedence(tmp_path):
    store,_=seeded(tmp_path,1);job=store.list_jobs()[0];wid=add_case_fixture(store,job,0)
    ctx=ui_server.build_ui_workflow_context(store=store,service_factory=lambda _:None,job_lookup=Mock(return_value={'company':'Custom fixture company','title':'Custom fixture role','url':'https://example.invalid/custom'}))
    with patch.object(ui_server,'get_ui_workflow_context',return_value=ctx):data=json.loads(ui_server.route_get('/api/workflows')[2])
    row=next(row for row in data['rows'] if row['id']==wid)
    assert row['company']=='Custom fixture company' and row['role']=='Custom fixture role'


"""S2 close-out: complete reads, batched I/O and compatibility, synthetic only."""
import json
from unittest.mock import patch
import pytest
from src.workflow import ui_server,ui_data
from src.db import workflow_store


def case_store(tmp_path,n=20):
    store,ctx=seeded(tmp_path,n)
    jobs=store.list_jobs()[:n//2]
    ids=[add_case_fixture(store,j,i) for i,j in enumerate(jobs)]
    return store,ctx,ids


def test_complete_read_matches_every_bounded_page_with_constant_io(tmp_path):
    store,ctx,ids=case_store(tmp_path,50)
    with patch.object(ui_server,'get_ui_workflow_context',return_value=ctx):
        expected=[r for p in [1,2,3] for r in json.loads(ui_server.route_get('/api/workflows',f'page={p}&page_size=20&sort=role&dir=asc')[2])['rows']]
        with patch.object(store,'_connect',wraps=store._connect) as connections,patch.object(workflow_store,'decode_graph_state',wraps=workflow_store.decode_graph_state) as decode,patch.object(ctx.approval_service,'list_approvals',wraps=ctx.approval_service.list_approvals) as approvals:
            reply=json.loads(ui_server.route_get('/api/workflows','collection=complete&sort=role&dir=asc')[2])
        assert connections.call_count<=10
        assert decode.call_count==len(ids)
        assert approvals.call_count==1
        assert reply['complete'] is True and reply['total']==reply['page_size']==50
        assert reply['rows']==reply['workflows']==expected
        assert reply['counts']=={'approvals':0,'needs_input':0}
        ordinary=json.loads(ui_server.route_get('/api/workflows','page_size=100000')[2])
        assert ordinary['page_size']==200 and 'complete' not in ordinary


def test_complete_read_remains_fresh_after_case_mutation(tmp_path):
    store,ctx,ids=case_store(tmp_path)
    with patch.object(ui_server,'get_ui_workflow_context',return_value=ctx):
        first=json.loads(ui_server.route_get('/api/workflows','collection=complete')[2])
        with store.transaction() as conn:conn.execute("UPDATE application_cases SET status='SAVED' WHERE workflow_id=?",(ids[0],))
        second=json.loads(ui_server.route_get('/api/workflows','collection=complete')[2])
    assert next(r for r in first['rows'] if r['id']==ids[0])['status']=='READY'
    assert next(r for r in second['rows'] if r['id']==ids[0])['status']=='SAVED'


def test_native_batch_preserves_injected_state_and_draft_lookups(tmp_path):
    store,ctx,ids=case_store(tmp_path,2)
    original=store.load_graph_state(ids[0]);original['workflow'].status=__import__('src.workflow.domain',fromlist=['WorkflowStatus']).WorkflowStatus.NEEDS_INPUT
    with patch.object(store,'load_graph_state',return_value=original) as state,patch.object(store,'latest_resume_draft',return_value={'synthetic':True}) as drafts,patch.object(ui_data,'_resolve_base_resume_profile',return_value='fixture-profile'):
        reply=ui_data.grid_rows(store,ctx.approval_service,job_lookup=ctx.job_lookup)
    assert state.called and drafts.called
    row=next(r for r in reply['rows'] if r['id']==ids[0]);assert row['base_resume']=='fixture-profile'


@pytest.mark.parametrize('bad',['broken json','[]','null'])
def test_invalid_latest_draft_never_revives_older_payload(tmp_path,bad):
    store,ctx,ids=case_store(tmp_path,2);wid=ids[0]
    with store.transaction() as conn:
        for number,payload in [(1,'{"old":"valid"}'),(2,bad)]:
            conn.execute('INSERT INTO resume_drafts(draft_id,workflow_id,digest,payload_json,created_at) VALUES(?,?,?,?,?)',(f'draft{number}',wid,str(number),payload,f'2026-01-0{number}'))
    assert store.latest_resume_draft(wid) is None
    assert wid not in store.latest_resume_drafts()


def test_badge_counts_match_existing_attention_semantics(tmp_path):
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.browser_models import BrowserField
    from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
    from src.workflow.domain import WorkflowStatus
    store,ctx,ids=case_store(tmp_path,6)
    for wid,status in zip(ids,[WorkflowStatus.NEEDS_INPUT,WorkflowStatus.SAVED,WorkflowStatus.FAILED]):
        state=store.load_graph_state(wid);state['workflow'].status=status;store.save_checkpoint(wid,wid,state)
    for wid in ids[:2]:
        ApplicationQuestionService(store).record_resolution(workflow_id=wid,plan_id='synthetic-counts',field=BrowserField(field_id='where',label='Work arrangement?',control='textbox'),resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text='Work arrangement?',canonical_key='remote_willingness'))
    legacy=ui_data.home_payload(store,ctx.approval_service,job_lookup=ctx.job_lookup)['counts']
    data=ui_server._workflow_rows_payload(ctx,complete=True)
    assert data['counts']=={k:legacy[k] for k in ['approvals','needs_input']}
    assert data['counts']['needs_input']==2


def test_class_level_state_override_is_not_bypassed(tmp_path):
    store,ctx,ids=case_store(tmp_path,2)
    saved=store.load_graph_state(ids[0]);saved['workflow'].selected_profile_id='override-canary'
    with patch.object(workflow_store.WorkflowStore,'load_graph_state',lambda self,wid:saved):
        rows=ui_data.grid_rows(store,ctx.approval_service,job_lookup=ctx.job_lookup)['rows']
    assert next(r for r in rows if r['id']==ids[0])['selected_profile_id']=='override-canary'
