"""New generation using the retained phase-2 adapter with explicit setup fixes."""
import importlib.util
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import uuid

HERE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('independent_adapter',HERE/'evaluate.py')
adapter=importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
original_corpus=adapter.corpus
adapter.HERE=HERE/'v2'

def exact_source_view(store,fixture,record,ledger,suffix,text=None):
    text,source=(adapter.source_text(fixture,record) if text is None else (text,'combined-source'))
    document='SYNTHETIC SOURCE VIEW '+fixture['id']+' '+suffix.upper()+'\nEXPERIENCE\n- '+text
    service=adapter.API['passport']
    preview=service.create_import_preview(store,service.DocumentPreviewInput(
        source_label=fixture['id']+'-'+suffix+'.txt',text=document),principal=ledger['principal'])
    ids=[item.evidence_id for item in preview['preview'].evidence if text in (item.source_quote or '')]
    if len(ids)!=1:raise ValueError('exact original source span did not yield one evidence record')
    receipt=service.confirm_import(store,preview_id=preview['preview_id'],preview_hash=preview['preview_hash'],
        selected_ids=ids,operation_key='import-'+suffix,principal=ledger['principal'])
    ledger['source_imports'].append({'source':source,'text':text,'evidence_id':ids[0],
        'receipt':receipt,'preview_hash':preview['preview_hash'],'framing_heading':document.splitlines()[0]})
    return ids[0]

def run():
    parent=Path(os.environ['LOCALAPPDATA'])/'global-career-engine-next/verification'
    assert parent.is_dir()
    runtime=parent/('gce-006-independent-followup-'+uuid.uuid4().hex)
    assert not runtime.exists()
    runtime.mkdir();(runtime/'tmp').mkdir()
    env={k:v for k,v in os.environ.items() if not k.startswith('GCE_')}
    env.update(GCE_NEXT_RUNTIME_ROOT=str(runtime),GCE_NEXT_QUESTION_CLASSIFIER='0',
               GCE_NEXT_LLM_FORMATTING='0',GCE_NEXT_SKIP_DOTENV='1',PYTHONDONTWRITEBYTECODE='1',
               TEMP=str(runtime/'tmp'),TMP=str(runtime/'tmp'))
    receipts=[]
    for phase in ('produce','consume'):
        command=[sys.executable,'-I','-B',str(Path(__file__).resolve()),phase,str(runtime)]
        started=adapter.utc()
        child=subprocess.run(command,cwd=str(adapter.ROOT),env=env,capture_output=True,text=True,encoding='utf-8')
        receipts.append({'phase':phase,'command':command,'started_utc':started,'finished_utc':adapter.utc(),
                         'returncode':child.returncode,'stdout':child.stdout,'stderr':child.stderr})
        print(child.stdout,end='')
        if child.returncode:
            print(child.stderr)
            break
    adapter.write_new(adapter.HERE/'run.json',{'orchestrator_pid':os.getpid(),'runtime':str(runtime),
        'base_adapter_sha256':adapter.sha(HERE/'evaluate.py'),'v2_adapter_sha256':adapter.sha(__file__),
        'commands':receipts,'producer_terminated_before_consumer':len(receipts)==2 and receipts[0]['returncode']==0})
    assert len(receipts)==2 and all(r['returncode']==0 for r in receipts)

if __name__=='__main__':
    mode=sys.argv[1]
    if mode=='run':run()
    else:
        assert mode in ('produce','consume')
        # Warm only stdlib platform metadata. The actual imports remain subject
        # to deny_external; no provider/browser transport is initialized.
        platform.uname()
        assert adapter.sha(HERE/'corpus.json')==adapter.CORPUS_SHA
        adapter.DATA=json.loads((HERE/'corpus.json').read_bytes())
        adapter.API=adapter.import_services()
        adapter.import_exact_source=exact_source_view
        adapter.set_clock()
        if mode=='produce':adapter.produce(Path(sys.argv[2]))
        else:adapter.consume(Path(sys.argv[2]))
