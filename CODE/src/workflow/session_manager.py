"""Canonical S6 session authority; live handles belong only to their owning worker.

All claims and fences use the existing store's BEGIN IMMEDIATE transaction.
No cookies, portal text, raw URLs or browser objects are persisted here.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Callable
from urllib.parse import urlparse, urlunsplit

from src.workflow.apply_session import host_of, tenant_key

RETAINED = {'APPLY_RUNNING', 'WAITING_OTP', 'TAKEOVER', 'NEEDS_INPUT', 'READY_FOR_FINAL_REVIEW'}
TERMINAL = {'STOPPED', 'LATER', 'LOST', 'FAILED', 'BLOCKED'}


def canonical_host(url: str) -> str:
    parsed=urlparse(url)
    if parsed.scheme.lower() not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('HTTP application URL without embedded credentials required')
    host=parsed.hostname.rstrip('.').lower().encode('idna').decode('ascii')
    if ':' in host:host='['+host+']'
    port=parsed.port
    return host+((':'+str(port)) if port and port!=({'http':80,'https':443}[parsed.scheme.lower()]) else '')


def target_digest(url: str) -> str:
    parsed=urlparse(url)
    normalized=urlunsplit((parsed.scheme.lower(),canonical_host(url),parsed.path or '/',parsed.query,parsed.fragment))
    return hashlib.sha256(normalized.encode()).hexdigest()


class SessionAuthority:
    def __init__(self, store: Any, *, clock: Callable[[], float] = time.time,
                 lease_seconds: float = 30, capacity: int = 3):
        self.store, self.clock = store, clock
        self.lease_seconds = max(1.0, float(lease_seconds))
        self.capacity = max(1, min(3, int(capacity)))

    def _expire(self, conn: Any) -> None:
        now = self.clock()
        rows=conn.execute('SELECT * FROM apply_sessions WHERE slot=1').fetchall()
        workers={r['worker_id'] for r in conn.execute('SELECT worker_id FROM browser_session_workers WHERE lease_until>?',(now,))}
        for raw in rows:
            row=dict(raw)
            if row['lease_until']>now and row['worker_id'] in workers and row['state']!='LOST':continue
            confirmed=self._closure_confirmed(conn,row)
            first=row['state']!='LOST'
            if first:
                conn.execute("UPDATE browser_session_recovery SET status=CASE WHEN status='executing' THEN 'uncertain' ELSE 'worker_lost' END,updated_at=? WHERE session_id=? AND status IN ('requested','executing')",(now,row['session_id']))
                conn.execute("UPDATE browser_session_controls SET status='worker_lost',result='no_halt_acknowledgement' WHERE session_id=? AND status='requested'",(row['session_id'],))
            conn.execute("""UPDATE apply_sessions SET state='LOST',owner='none',slot=?,handle_live=0,
              generation=generation+?,resume_mode='guarded_reopen',updated_at=?,queue_reason=?,requested_action=''
              WHERE session_id=?""",(0 if confirmed else 1,int(first),now,'worker_lost' if confirmed else 'closure_unconfirmed',row['session_id']))

    def _closure_confirmed(self, conn: Any, row: dict) -> bool:
        from src.workflow.session_processes import closed
        accepted={row['generation']}
        if row['state']=='LOST':accepted.add(row['generation']-1)
        for event in conn.execute("SELECT payload_json FROM events WHERE workflow_id=? AND event_type='BROWSER_SESSION_OWNER_PROOF' ORDER BY occurred_at DESC,event_id DESC",(row['workflow_id'],)):
            try:proof=json.loads(event['payload_json'])
            except (TypeError,ValueError):continue
            if proof.get('session_id')!=row['session_id'] or proof.get('generation') not in accepted or proof.get('worker_id')!=row['worker_id']:continue
            if proof.get('closed_acknowledged') is True:return True
            if closed(proof.get('process_identity')):return True
        return False

    def record_owner_proof(self, sid: str, generation: int, worker_id: str, *, process_identity=None, closed_acknowledged=False) -> None:
        """Internal owned-handle evidence, never a client-supplied recovery route."""
        with self.store.transaction() as conn:
            raw=conn.execute('SELECT * FROM apply_sessions WHERE session_id=?',(sid,)).fetchone()
            if raw is None:raise ValueError('session unavailable')
            row=dict(raw)
            if row['worker_id']!=worker_id or not (row['generation']==generation or (row['state']=='LOST' and row['generation']==generation+1)):
                raise ValueError('stale closure evidence')
            proof={'session_id':sid,'generation':generation,'worker_id':worker_id,'process_identity':process_identity,'closed_acknowledged':closed_acknowledged}
            encoded=json.dumps(proof,sort_keys=True);event_id='owner-proof-'+hashlib.sha256(encoded.encode()).hexdigest()
            conn.execute("INSERT OR IGNORE INTO events(event_id,event_type,workflow_id,job_id,identity,payload_json,occurred_at) VALUES (?,'BROWSER_SESSION_OWNER_PROOF',?,'','',?,?)",(event_id,row['workflow_id'],encoded,str(self.clock())))

    def worker_heartbeat(self, worker_id: str) -> None:
        if not worker_id: raise ValueError('worker identity required')
        now = self.clock()
        with self.store.transaction() as c:
            c.execute("""INSERT INTO browser_session_workers VALUES(?,?,?)
              ON CONFLICT(worker_id) DO UPDATE SET heartbeat=excluded.heartbeat,
              lease_until=excluded.lease_until""", (worker_id, now, now+self.lease_seconds))

    def request_start(self, workflow_id: str, *, case_id: str, url: str) -> dict:
        if not workflow_id or not case_id or urlparse(url).scheme not in {'http','https'} or not canonical_host(url):
            raise ValueError('exact workflow, application and HTTP host required')
        sid = 'session-' + hashlib.sha256(workflow_id.encode()).hexdigest()[:24]
        now = self.clock()
        with self.store.transaction() as c:
            existing = c.execute('SELECT * FROM apply_sessions WHERE workflow_id=?',(workflow_id,)).fetchone()
            if existing:
                if existing['case_id']!=case_id or existing['host']!=canonical_host(url) or existing['tenant_key']!=tenant_key(url) or existing['target_digest']!=target_digest(url):
                    raise ValueError('session application/tenant identity changed')
                return dict(existing)
            c.execute("""INSERT INTO apply_sessions(session_id,workflow_id,case_id,host,tenant_key,target_digest,created_at,updated_at)
              VALUES(?,?,?,?,?,?,?,?)""",(sid,workflow_id,case_id,canonical_host(url),tenant_key(url),target_digest(url),now,now))
            return dict(c.execute('SELECT * FROM apply_sessions WHERE session_id=?',(sid,)).fetchone())

    def claim_next(self, worker_id: str) -> dict | None:
        with self.store.transaction() as c:
            self._expire(c)
            if not c.execute('SELECT 1 FROM browser_session_workers WHERE worker_id=? AND lease_until>?',
                             (worker_id,self.clock())).fetchone():
                raise ValueError('worker offline')
            if c.execute('SELECT COUNT(*) FROM apply_sessions WHERE slot=1').fetchone()[0]>=self.capacity:
                return None
            row=c.execute("""SELECT s.* FROM apply_sessions s WHERE s.state='QUEUED'
              AND NOT EXISTS(SELECT 1 FROM apply_sessions o WHERE o.slot=1
                AND (o.host=s.host OR o.case_id=s.case_id)) ORDER BY created_at,s.rowid LIMIT 1""").fetchone()
            if not row:return None
            now=self.clock()
            c.execute("""UPDATE apply_sessions SET state='STARTING',owner='agent',worker_id=?,
              generation=generation+1,slot=1,handle_live=0,heartbeat=?,lease_until=?,updated_at=?,
              queue_reason='' WHERE session_id=? AND state='QUEUED'""",
              (worker_id,now,now+self.lease_seconds,now,row['session_id']))
            return dict(c.execute('SELECT * FROM apply_sessions WHERE session_id=?',(row['session_id'],)).fetchone())

    def _owned(self,c:Any,sid:str,generation:int,worker_id:str) -> dict:
        self._expire(c)
        row=c.execute('SELECT * FROM apply_sessions WHERE session_id=?',(sid,)).fetchone()
        if not row or row['generation']!=generation or row['worker_id']!=worker_id or not row['slot']:
            raise ValueError('stale session ownership')
        return dict(row)

    def assert_owner(self,sid:str,generation:int,worker_id:str) -> dict:
        with self.store.transaction() as c:return self._owned(c,sid,generation,worker_id)

    def acknowledge_open(self,sid:str,generation:int,worker_id:str) -> None:
        with self.store.transaction() as c:
            self._owned(c,sid,generation,worker_id)
            c.execute("UPDATE apply_sessions SET handle_live=1,state='APPLY_RUNNING',resume_mode='retained_tab',updated_at=? WHERE session_id=?",(self.clock(),sid))

    def heartbeat(self,sid:str,generation:int,worker_id:str) -> None:
        self.worker_heartbeat(worker_id)
        with self.store.transaction() as c:
            self._owned(c,sid,generation,worker_id)
            now=self.clock()
            c.execute('UPDATE apply_sessions SET heartbeat=?,lease_until=?,updated_at=? WHERE session_id=?',
                      (now,now+self.lease_seconds,now,sid))

    def set_wait(self,sid:str,generation:int,worker_id:str,state:str) -> None:
        if state not in RETAINED:raise ValueError('invalid retained session state')
        with self.store.transaction() as c:
            row=self._owned(c,sid,generation,worker_id)
            if not row['handle_live']:raise ValueError('no acknowledged live tab')
            c.execute('UPDATE apply_sessions SET state=?,owner=?,updated_at=? WHERE session_id=?',
                      (state,'human' if state=='TAKEOVER' else 'paused',self.clock(),sid))

    def request_control(self, workflow_id: str, action: str, *, generation: int,
                        operation_key: str) -> dict:
        if action not in {'takeover','stop','later','resume'} or not operation_key or len(operation_key)>200:
            raise ValueError('action and bounded operation key required')
        now=self.clock()
        with self.store.transaction() as c:
            self._expire(c)
            row=c.execute('SELECT * FROM apply_sessions WHERE workflow_id=?',(workflow_id,)).fetchone()
            if not row:raise ValueError('session unavailable')
            prior=c.execute('SELECT * FROM browser_session_controls WHERE session_id=? AND operation_key=?',
                            (row['session_id'],operation_key)).fetchone()
            if prior:
                if prior['action']!=action or prior['generation']!=generation:
                    raise ValueError('operation key reused for different control')
                return dict(prior)
            if row['generation']!=generation:raise ValueError('stale session generation')
            if row['state']=='LOST' and row['slot'] and action=='resume':
                raise ValueError('browser closure unconfirmed; ownership must be reconciled before reopen')
            pending=c.execute("SELECT * FROM browser_session_controls WHERE session_id=? AND generation=? AND status='requested'",
                              (row['session_id'],generation)).fetchone()
            if pending:
                if pending['action']==action:return dict(pending)
                raise ValueError('another control is pending acknowledgement')
            recovery_pending=c.execute("SELECT 1 FROM browser_session_recovery WHERE session_id=? AND status IN ('requested','executing')", (row['session_id'],)).fetchone()
            if recovery_pending and action not in {'stop','later'}:
                raise ValueError('recovery is pending acknowledgement')
            if recovery_pending:
                # A queued recovery has not acted. An executing recovery remains fenced
                # until the actual browser tool reaches its action boundary.
                c.execute("UPDATE browser_session_recovery SET status='cancelled',result_json=?,updated_at=? WHERE session_id=? AND status='requested'",
                          (json.dumps({'reason':'Cancelled before execution by Stop/Later'}),now,row['session_id']))
            if action=='takeover' and (not row['handle_live'] or row['owner']=='human'):
                raise ValueError('takeover requires an agent-owned live tab')
            if action=='resume' and row['state'] in {'STARTING','APPLY_RUNNING'}:
                raise ValueError('session is already running')
            cid='control-'+hashlib.sha256((row['session_id']+':'+operation_key).encode()).hexdigest()[:28]
            c.execute('INSERT INTO browser_session_controls(command_id,session_id,generation,action,operation_key,created_at) VALUES(?,?,?,?,?,?)',
                      (cid,row['session_id'],generation,action,operation_key,now))
            # A queue has no owned browser to halt; cancellation can be acknowledged atomically.
            if action in {'stop','later'} and not row['slot']:
                c.execute("UPDATE apply_sessions SET state=?,owner='none',requested_action='',updated_at=? WHERE session_id=?",
                          ('STOPPED' if action=='stop' else 'LATER',now,row['session_id']))
                c.execute("UPDATE browser_session_controls SET status='acknowledged',acknowledged_at=?,result='no_live_tab' WHERE command_id=?",(now,cid))
            elif action=='resume' and not row['slot']:
                c.execute("UPDATE apply_sessions SET state='QUEUED',owner='none',resume_mode='guarded_reopen',updated_at=? WHERE session_id=?",(now,row['session_id']))
                c.execute("UPDATE browser_session_controls SET status='acknowledged',acknowledged_at=?,result='guarded_reopen_queued' WHERE command_id=?",(now,cid))
            else:
                c.execute('UPDATE apply_sessions SET requested_action=?,updated_at=? WHERE session_id=?',(action,now,row['session_id']))
            return dict(c.execute('SELECT * FROM browser_session_controls WHERE command_id=?',(cid,)).fetchone())

    def pending_control(self, sid: str, generation: int, worker_id: str) -> dict | None:
        with self.store.transaction() as c:
            self._owned(c,sid,generation,worker_id)
            row=c.execute("SELECT * FROM browser_session_controls WHERE session_id=? AND generation=? AND status='requested' ORDER BY created_at LIMIT 1",(sid,generation)).fetchone()
            return dict(row) if row else None

    def acknowledge_control(self, command_id: str, generation: int, worker_id: str,
                            *, closed: bool=False, observation_id: str='') -> dict:
        with self.store.transaction() as c:
            command=c.execute('SELECT * FROM browser_session_controls WHERE command_id=?',(command_id,)).fetchone()
            if not command or command['generation']!=generation:raise ValueError('stale control')
            if command['status']=='acknowledged':return dict(command)
            row=self._owned(c,command['session_id'],generation,worker_id)
            if command['status']!='requested':raise ValueError('stale control status')
            action=command['action'];now=self.clock()
            if action=='takeover':
                if not row['handle_live']:raise ValueError('no live tab to retain')
                c.execute("UPDATE apply_sessions SET state='TAKEOVER',owner='human',requested_action='',updated_at=? WHERE session_id=?",(now,row['session_id']))
                result='retained_tab'
            elif action=='resume':
                if not observation_id or observation_id==row['observation_id']:
                    raise ValueError('fresh owned observation required before resume')
                c.execute("UPDATE apply_sessions SET state='APPLY_RUNNING',owner='agent',requested_action='',observation_id=?,updated_at=? WHERE session_id=?",(observation_id,now,row['session_id']))
                result='retained_tab_reobserved'
            else:
                if not closed:raise ValueError('actual browser close acknowledgement required')
                # If an executing recovery did not report before close, do not infer
                # its outcome or automatically replay it after the generation changes.
                c.execute("UPDATE browser_session_recovery SET status='uncertain',result_json=?,updated_at=? WHERE session_id=? AND status='executing'",
                          (json.dumps({'reason':'Stopped while recovery outcome was pending; reconcile before retry'}),now,row['session_id']))
                c.execute("""UPDATE apply_sessions SET state=?,owner='none',slot=0,handle_live=0,
                  generation=generation+1,requested_action='',resume_mode='guarded_reopen',updated_at=? WHERE session_id=?""",
                  ('STOPPED' if action=='stop' else 'LATER',now,row['session_id']))
                result='closed_saved_state_is_not_portal_save'
            c.execute("UPDATE browser_session_controls SET status='acknowledged',acknowledged_at=?,result=? WHERE command_id=?",(now,result,command_id))
            return dict(c.execute('SELECT * FROM browser_session_controls WHERE command_id=?',(command_id,)).fetchone())

    def request_recovery(self, workflow_id: str, action: str, *, generation: int,
                         operation_key: str, observation: dict | None = None) -> dict:
        if (not isinstance(action, str) or action not in {'observe_attachment', 'remove_attachment', 'observe_history', 'keep_history'} or not isinstance(generation, int)
                or isinstance(generation, bool) or not isinstance(operation_key, str)
                or not operation_key or len(operation_key) > 200):
            raise ValueError('exact generation, recovery action and bounded operation key required')
        payload = observation or {}
        if not isinstance(payload, dict) or (action in {'remove_attachment','keep_history'} and not payload):
            raise ValueError('displayed recovery observation required')
        expected_keys = {'workflow_id','case_id','session_id','generation','slot','artifact_id','artifact_digest',
                         'filename','widget_id','expected_count','observation_id'}
        history_keys = {'workflow_id','case_id','session_id','generation','section','record_count','blank_count','inventory_digest','observation_id','records'}
        if action == 'keep_history':
            if (set(payload)!=history_keys or any(not isinstance(payload.get(k),str) or not payload[k] or len(payload[k])>512
                    for k in history_keys-{'generation','record_count','blank_count','records'})
                    or any(type(payload.get(k)) is not int for k in {'generation','record_count','blank_count'})
                    or not isinstance(payload.get('records'),list) or not 0<=len(payload['records'])<=100
                    or payload['record_count']!=len(payload['records']) or not 0<=payload['blank_count']<=payload['record_count']
                    or any(not isinstance(r,dict) or set(r)!={'record_id','dom_owner','label','blank'}
                        or not isinstance(r['record_id'],str) or not r['record_id'] or len(r['record_id'])>128
                        or not isinstance(r['dom_owner'],str) or not r['dom_owner'] or len(r['dom_owner'])>128
                        or not isinstance(r['label'],str) or len(r['label'])>256 or type(r['blank']) is not bool for r in payload['records'])
                    or payload['blank_count']!=sum(r['blank'] for r in payload['records']) or payload['section']!='employment'):
                raise ValueError('exact history observation fields required')
        if ((action in {'observe_attachment','observe_history'} and payload) or
                (action == 'remove_attachment' and (set(payload) != expected_keys or
                 any(not isinstance(payload.get(key), str) or not payload[key] or len(payload[key]) > 512
                     for key in expected_keys - {'generation','expected_count'}) or
                 type(payload.get('generation')) is not int or type(payload.get('expected_count')) is not int))):
            raise ValueError('exact recovery observation fields required')
        encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'))
        if len(encoded) > 8192:
            raise ValueError('recovery observation too large')
        now = self.clock()
        with self.store.transaction() as c:
            self._expire(c)
            row = c.execute('SELECT * FROM apply_sessions WHERE workflow_id=?', (workflow_id,)).fetchone()
            if not row:
                raise ValueError('session unavailable')
            prior = c.execute('SELECT * FROM browser_session_recovery WHERE session_id=? AND operation_key=?',
                              (row['session_id'], operation_key)).fetchone()
            if prior:
                if prior['action'] != action or prior['generation'] != generation or prior['payload_json'] != encoded:
                    raise ValueError('operation key reused for different recovery')
                return self._recovery_view(prior)
            if (row['generation'] != generation or row['owner'] != 'paused' or row['state'] != 'NEEDS_INPUT'
                    or not row['slot'] or not row['handle_live'] or row['requested_action']):
                raise ValueError('recovery requires current paused owned tab')
            if action == 'remove_attachment' and c.execute("SELECT 1 FROM browser_session_recovery WHERE session_id=? AND action='remove_attachment' AND status='uncertain'", (row['session_id'],)).fetchone():
                raise ValueError('uncertain prior removal requires manual reconciliation')
            if action in {'remove_attachment','keep_history'} and (payload.get('workflow_id') != workflow_id
                    or payload.get('case_id') != row['case_id'] or payload.get('session_id') != row['session_id']
                    or payload.get('generation') != generation):
                raise ValueError('recovery observation identity mismatch')
            pending = c.execute("SELECT 1 FROM browser_session_recovery WHERE session_id=? AND status IN ('requested','executing')",
                                (row['session_id'],)).fetchone()
            if pending:
                raise ValueError('another recovery is pending')
            cid = 'recovery-' + hashlib.sha256((row['session_id']+':'+operation_key).encode()).hexdigest()[:28]
            c.execute('INSERT INTO browser_session_recovery(command_id,session_id,generation,operation_key,action,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',
                      (cid,row['session_id'],generation,operation_key,action,encoded,now,now))
            return self._recovery_view(c.execute('SELECT * FROM browser_session_recovery WHERE command_id=?',(cid,)).fetchone())

    @staticmethod
    def _recovery_view(row: Any) -> dict:
        return {'command_id':row['command_id'], 'session_id':row['session_id'], 'generation':row['generation'],
                'action':row['action'], 'status':row['status'], 'result':json.loads(row['result_json'])}

    def recovery_status(self, workflow_id: str, command_id: str) -> dict:
        with self.store._read() as c:
            c.execute('BEGIN')
            row = c.execute('SELECT r.*,s.slot AS session_slot,s.state AS session_state,s.lease_until AS session_lease,s.worker_id AS session_worker FROM browser_session_recovery r JOIN apply_sessions s ON s.session_id=r.session_id WHERE s.workflow_id=? AND r.command_id=?',
                            (workflow_id, command_id)).fetchone()
            if not row:
                raise ValueError('recovery command unavailable')
            view=self._recovery_view(row)
            online=c.execute('SELECT 1 FROM browser_session_workers WHERE worker_id=? AND lease_until>?',(row['session_worker'],self.clock())).fetchone()
            if row['session_slot'] and (row['session_state']=='LOST' or row['session_lease']<=self.clock() or not online):
                if row['status'] in {'requested','executing'}:view['status']='uncertain' if row['status']=='executing' else 'worker_lost'
            return view

    def claim_recovery(self, sid: str, generation: int, worker_id: str) -> dict | None:
        with self.store.transaction() as c:
            row = self._owned(c, sid, generation, worker_id)
            if row['owner'] != 'paused' or row['state'] != 'NEEDS_INPUT' or row['requested_action']:
                return None
            command = c.execute("SELECT * FROM browser_session_recovery WHERE session_id=? AND generation=? AND status='requested' ORDER BY created_at LIMIT 1", (sid,generation)).fetchone()
            if not command:
                return None
            c.execute("UPDATE browser_session_recovery SET status='executing',updated_at=? WHERE command_id=? AND status='requested'", (self.clock(),command['command_id']))
            return {**dict(command), 'payload':json.loads(command['payload_json'])}

    def finish_recovery(self, command_id: str, sid: str, generation: int, worker_id: str,
                        *, status: str, result: dict) -> None:
        if status not in {'succeeded','refused','uncertain'}:
            raise ValueError('invalid recovery outcome')
        with self.store.transaction() as c:
            self._owned(c,sid,generation,worker_id)
            c.execute("UPDATE browser_session_recovery SET status=?,result_json=?,updated_at=? WHERE command_id=? AND session_id=? AND generation=? AND status='executing'",
                      (status,json.dumps(result,sort_keys=True),self.clock(),command_id,sid,generation))

    def request_prepare_intent(self, sid: str, generation: int, command_id: str) -> None:
        if not command_id:raise ValueError('durable prepare command identity required')
        with self.store.transaction() as c:
            row=c.execute('SELECT generation FROM apply_sessions WHERE session_id=?',(sid,)).fetchone()
            if not row or row['generation']!=generation:raise ValueError('stale prepare intent')
            c.execute('INSERT OR IGNORE INTO browser_session_prepare_intents(command_id,session_id,generation,created_at) VALUES(?,?,?,?)',
                      (command_id,sid,generation,self.clock()))

    def pending_prepare_intent(self, sid: str, generation: int) -> dict | None:
        with self.store._read() as c:
            row=c.execute("SELECT * FROM browser_session_prepare_intents WHERE session_id=? AND generation=? AND status='requested' ORDER BY created_at,rowid LIMIT 1",(sid,generation)).fetchone()
            return dict(row) if row else None

    def begin_prepare(self, sid: str, generation: int, worker_id: str) -> None:
        with self.store.transaction() as c:
            row=self._owned(c,sid,generation,worker_id)
            if row['owner']!='agent':raise ValueError('human ownership cannot be resumed by answer intent')
            c.execute("UPDATE browser_session_prepare_intents SET status='observing' WHERE session_id=? AND generation=? AND status='requested'",(sid,generation))

    def release_closed(self, sid: str, generation: int, worker_id: str, *, state: str, reason: str = "") -> None:
        if state not in {'FAILED','BLOCKED','STOPPED','LATER','LOST'}:raise ValueError('invalid closed state')
        with self.store.transaction() as c:
            self._owned(c,sid,generation,worker_id)
            c.execute("UPDATE browser_session_recovery SET status=CASE WHEN status='executing' THEN 'uncertain' ELSE 'worker_lost' END,updated_at=? WHERE session_id=? AND generation=? AND status IN ('requested','executing')",(self.clock(),sid,generation))
            c.execute("UPDATE browser_session_controls SET status='closed_unacknowledged',result='no_halt_acknowledgement' WHERE session_id=? AND generation=? AND status='requested'",(sid,generation))
            c.execute("""UPDATE apply_sessions SET state=?,owner='none',slot=0,handle_live=0,
              generation=generation+1,requested_action='',resume_mode='guarded_reopen',updated_at=?,queue_reason=? WHERE session_id=?""",
              (state,self.clock(),reason,sid))

    def transport_lost(self, sid: str, generation: int, worker_id: str) -> bool:
        """A dead Node process is not proof its Chromium descendants stopped."""
        with self.store.transaction() as conn:
            row=self._owned(conn,sid,generation,worker_id)
            confirmed=self._closure_confirmed(conn,row)
            conn.execute('UPDATE apply_sessions SET lease_until=? WHERE session_id=?',(self.clock(),sid))
            self._expire(conn)
            return confirmed

    def projection(self) -> dict:
        with self.store._read() as c:
            c.execute('BEGIN')
            rows=[dict(r) for r in c.execute('SELECT * FROM apply_sessions ORDER BY created_at,session_id')]
            workers=[dict(r) for r in c.execute('SELECT * FROM browser_session_workers WHERE lease_until>?',(self.clock(),))]
            pending={r['session_id']:r['action'] for r in c.execute("SELECT session_id,action FROM browser_session_recovery WHERE status IN ('requested','executing')")}
            online={worker['worker_id'] for worker in workers}
            for row in rows:
                row['closure_confirmed']=False
                if row['slot'] and (row['state']=='LOST' or row['lease_until']<=self.clock() or row['worker_id'] not in online):
                    confirmed=self._closure_confirmed(c,row)
                    if row['state']!='LOST':row['generation']+=1
                    row.update(state='LOST',owner='none',slot=0 if confirmed else 1,handle_live=0,
                        resume_mode='guarded_reopen',queue_reason='worker_lost' if confirmed else 'closure_unconfirmed',
                        requested_action='',closure_confirmed=confirmed)
        for row in rows:
            row['recovery_pending']=pending.get(row['session_id'],'')
        live=sum(bool(r['slot'] and r['handle_live']) for r in rows)
        reserved=sum(r['slot'] for r in rows)
        locked_hosts={r['host'] for r in rows if r['slot']}
        locked_cases={r['case_id'] for r in rows if r['slot']}
        for row in rows:
            row['live']=bool(row['slot'] and row['handle_live'])
            row['session_state']=row['state']
            if row['state']=='QUEUED':
                row['queue_reason']=('worker_offline' if not workers else 'application_busy' if row['case_id'] in locked_cases
                    else 'host_busy' if row['host'] in locked_hosts else 'capacity' if reserved>=self.capacity else 'waiting_worker')
        # Legacy tape is history, never proof of a live tab. Do not manufacture leases.
        known={r['workflow_id'] for r in rows};historical={}
        for event in self.store.list_events():
            if event.get('event_type')!='APPLY_SESSION_EVENT' or event.get('workflow_id') in known:continue
            try:message=str(json.loads(event.get('payload_json') or '{}').get('message') or '')
            except (ValueError,TypeError):continue
            state=message.split(' — ',1)[0]
            if state not in RETAINED|{'APPLY_QUEUED','BLOCKED','FAILED'}:continue
            wf=event.get('workflow_id')
            historical[wf]={'workflow_id':wf,'session_id':'','state':'UNAVAILABLE','session_state':state,
              'live':False,'owner':'none','generation':0,'resume_mode':'guarded_reopen',
              'queue_reason':'legacy_unverified','message':state,'occurred_at':event.get('occurred_at',''),
              'legacy_history':True}
        return {'sessions':rows+list(historical.values()),'active':live,'live':live,'reserved':reserved,
                'capacity':self.capacity,'available':max(0,self.capacity-reserved),
                'queued':sum(r['state']=='QUEUED' for r in rows),'worker_online':bool(workers),
                'workers':workers,'authority':'canonical_sessions'}


def register_requested_session(store: Any, workflow_id: str) -> dict | None:
    """Register real queued preparation intent, without starting or inventing a tab."""
    workflow=(store.load_graph_state(workflow_id) or {}).get('workflow')
    if workflow is None:return None
    source=getattr(getattr(workflow,'jd',None),'source',None)
    url=str(getattr(source,'original_url','') or '')
    if not url:
        from src.workflow.intake_coordinator import lookup_job
        try:url=str(lookup_job(store,str(getattr(workflow,'job_id',''))).get('url') or '')
        except (ValueError,KeyError):return None
    if not url:return None
    case_id=str(getattr(workflow,'application_case_id','') or 'case_'+workflow_id)
    return SessionAuthority(store).request_start(workflow_id,case_id=case_id,url=url)
