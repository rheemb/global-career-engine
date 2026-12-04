"""Isolated S9 worker process; uses the production worker iteration."""
import json,time,os,traceback
from pathlib import Path
from src.db.workflow_store import WorkflowStore
from src.workflow import worker
from src.workflow import session_runtime
if os.environ.get('S9_REQUIRE_MATCH')=='1':
    # Inject only a deterministic decision-node recommendation. The real policy
    # engine must request MATCH, and normal durable UI resolution must resume it.
    original=worker._service_for_command
    def with_match_review(store,command):
        service=original(store,command)
        def review(state):
            from src.workflow.domain import JevDecisionRecord,JevDecisionKind
            state['workflow'].jev_decision=JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL,rationale='Synthetic S9 policy-required match review')
            return state
        service.graph.nodes.jev_decision=review
        return service
    worker._service_for_command=with_match_review
if os.environ.get('S9_POLL_DIAG')=='1':
    # Test-only: record whether the session manager actually polls an owned
    # session and whether a Stop close is acknowledged or fences the tab.
    diagnostic=Path(os.environ['GCE_STATE_DB_PATH']).with_name('s9-poll-diagnostics.jsonl')
    def record(entry):
        try:
            with diagnostic.open('a',encoding='utf8') as handle:handle.write(json.dumps(entry)+'\n')
        except Exception:pass
    original_poll=session_runtime.OwnedBrowser.poll
    def diagnostic_poll(self):
        try:
            import sqlite3
            with sqlite3.connect('file:'+Path(os.environ['GCE_STATE_DB_PATH']).as_posix()+'?mode=ro',uri=True) as conn:
                controls=conn.execute('SELECT action,status,generation FROM browser_session_controls WHERE session_id=?',(self.session_id,)).fetchall()
        except Exception:controls='unavailable'
        try:result=original_poll(self)
        except BaseException as exc:
            record({'event':'poll_error','session':self.session_id,'generation':self.generation,
                    'closed':self.closed,'close_unverified':self.close_unverified,
                    'error':repr(exc)[:400],'trace':traceback.format_exc()[-1200:]})
            raise
        record({'event':'poll','session':self.session_id,'generation':self.generation,
                'acknowledged':bool(result),'closed':self.closed,'close_unverified':self.close_unverified,
                'locked':bool(getattr(self._lock,'locked',lambda:False)()),'controls':controls})
        return result
    session_runtime.OwnedBrowser.poll=diagnostic_poll
    original_tick=session_runtime.WorkerSessionManager.tick
    def diagnostic_tick(self):
        record({'event':'tick','handles':sorted(self.handles),'running':sorted(self.running)})
        return original_tick(self)
    session_runtime.WorkerSessionManager.tick=diagnostic_tick
store=WorkflowStore()
while True:
    worker._run_worker_iteration(store)
    time.sleep(.2)
