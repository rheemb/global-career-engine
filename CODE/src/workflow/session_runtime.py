"""Worker-owned retained BrowserBridge; never a second browser filling engine.

Only the worker holding this actual object may acknowledge action-boundary halt.
Durable control records alone cannot create a browser handle or human ownership.
"""
from __future__ import annotations

import threading
import uuid
from typing import Any

from src.workflow.browser_bridge import BrowserBridge, BrowserToolError
from src.workflow.session_manager import canonical_host,target_digest


class SessionHalted(BaseException):
    """Unwind the existing walk without converting an acknowledged pause to failure."""


class OwnedBrowser:
    def __init__(self, authority: Any, row: dict, worker_id: str, raw: BrowserBridge):
        self.authority, self.row, self.worker_id, self.raw = authority, row, worker_id, raw
        self.session_id, self.generation = row['session_id'], row['generation']
        self._lock=threading.Lock()
        self.ever_human_owned=False
        self._takeover_url=""
        self._last_open_role=""
        self.opened=False
        self.closed=False
        self.close_unverified=False
        self._attachment_observation=None
        self._history_observation=None
        self.bridge=BrowserBridge(self)
        self.bridge.retain_on_finish=True

    def _owned(self) -> dict:
        return self.authority.assert_owner(self.session_id,self.generation,self.worker_id)

    def _close_owned(self) -> None:
        """Close only with an actual transport acknowledgement; uncertainty fences the tab."""
        try:
            result=self.raw._call('close')
            if result.get('closed') is not True:
                raise BrowserToolError('close_unverified','owned browser close was not acknowledged')
        except Exception:
            self.close_unverified=True
            raise
        self.closed=True;self.opened=False
        self.authority.record_owner_proof(self.session_id,self.generation,self.worker_id,closed_acknowledged=True)

    def _shutdown_closed_transport(self) -> None:
        shutdown=getattr(self.raw.transport,'shutdown',None)
        if callable(shutdown):shutdown()

    def _controls(self) -> bool:
        command=self.authority.pending_control(self.session_id,self.generation,self.worker_id)
        if not command:return False
        action=command['action']
        self._attachment_observation = None
        if action=='takeover':
            # Capture exact owned page before releasing the agent. A hostname
            # alone is not evidence that a later page is the same application.
            state=self.raw.page_state()
            expected=self._takeover_url
            from src.workflow.workday_duplicate import same_workday_posting
            if (not state.url or canonical_host(state.url)!=self.row['host'] or
                    (expected and target_digest(state.url)!=target_digest(expected)
                     and not same_workday_posting(expected,state.url))):
                raise ValueError('takeover page identity unavailable or changed')
            self._takeover_url=state.url
            self.ever_human_owned=True
            self.authority.acknowledge_control(command['command_id'],self.generation,self.worker_id)
        elif action=='resume':
            if not self.opened or self.closed:raise ValueError('retained tab unavailable')
            # Fresh re-observation may accept only the original page or an
            # explicitly supported same-Workday-posting navigation.
            state=self.raw.page_state()
            expected=self._takeover_url
            if not expected:
                raise ValueError('retained page identity unavailable')
            from src.workflow.workday_duplicate import same_workday_posting
            if target_digest(state.url)!=target_digest(expected) and not same_workday_posting(expected,state.url):
                raise ValueError('retained page no longer matches the application')
            self.authority.acknowledge_control(command['command_id'],self.generation,self.worker_id,
                                               observation_id='observation-'+uuid.uuid4().hex)
        else:
            # Cookie persistence is supported state, never proof the portal saved text.
            from src.workflow.apply_session import persist_storage_state
            try:
                info=self.raw.session_info()
                if isinstance(info.get('storage_state'),dict):persist_storage_state(str(info.get('url') or ''),info['storage_state'])
            except Exception:
                pass
            # BrowserBridge.close() shuts down even if the outcome is unknown.
            self._close_owned()
            self.authority.acknowledge_control(command['command_id'],self.generation,self.worker_id,closed=True)
            self._shutdown_closed_transport()
        return True

    def poll(self) -> bool:
        # Never acknowledge a halt while another browser tool is still in flight.
        if not self._lock.acquire(blocking=False):return False
        try:
            if self.close_unverified:return False
            return self._controls()
        finally:self._lock.release()

    def preflight_bridge(self) -> BrowserBridge:
        handle=self
        class PreflightTransport:
            def call(self,tool,params):return handle.call(tool,params,role='preflight')
            def shutdown(self):return None
        bridge=BrowserBridge(PreflightTransport());bridge.retain_on_finish=True
        return bridge

    def call(self, tool: str, params: dict, *, role: str='walk') -> dict:
        if tool=='close':return {'retained':self.opened and not self.closed}
        # Duplicate removal is an operator recovery mutation. The legacy bridge
        # arguments lack workflow, case, artifact and fresh-observation proof.
        if tool=='remove_duplicate_attachment':
            raise BrowserToolError('recovery_unavailable','scoped recovery authorization is required')
        with self._lock:
            if self.close_unverified:raise SessionHalted()
            try:
                self._controls()
                row=self._owned()
            except ValueError:
                raise SessionHalted()
            if row['owner']!='agent' or row['state'] not in {'STARTING','APPLY_RUNNING'}:
                raise SessionHalted()
            if self.closed:raise BrowserToolError('session_lost','owned browser is closed')
            if tool=='open' and self.opened and role=='walk' and self._last_open_role=='preflight' and not self.ever_human_owned:
                # Initial duplicate preflight and real walk navigate within the SAME tab/context.
                result=self.raw._call('open',{**params,'session_id':self.session_id,'reuse_page':True})
                self._last_open_role=role
                return result
            if tool=='open' and self.opened:
                # Existing agent prepare() resets its field inventory and guards from this observation.
                # Reopening a URL here would discard the actual human-edited page.
                observed=self.raw.page_state()
                return {'session_id':self.session_id,'url':observed.url,'fingerprint':observed.fingerprint,'retained':True}
            if tool=='open':params={**params,'session_id':self.session_id}
            result=self.raw._call(tool,params)
            if self._attachment_observation is not None:
                self._attachment_observation = None
            if tool=='open':
                self.opened=True
                self._last_open_role=role
                from src.workflow.session_processes import capture
                identity=capture(getattr(self.raw.transport,'_proc',None))
                if identity:self.authority.record_owner_proof(self.session_id,self.generation,self.worker_id,process_identity=identity)
                self.authority.acknowledge_open(self.session_id,self.generation,self.worker_id)
            return result

    def _recovery_artifact(self, row: dict) -> dict:
        from pathlib import Path
        from src.workflow.resume_provenance import verify_resume_binding
        from src.agents.application_browser import ApplicationBrowserAgent
        from types import SimpleNamespace

        store = self.authority.store
        workflow = (store.load_graph_state(row['workflow_id']) or {}).get('workflow')
        if workflow is None or (workflow.application_case_id or 'case_'+workflow.workflow_id) != row['case_id']:
            raise ValueError('application case identity unavailable')
        artifacts = [a for a in store.list_artifacts(row['workflow_id']) if a.get('kind') == 'resume_pdf']
        artifact = artifacts[-1] if artifacts else None
        if not verify_resume_binding(store, workflow, artifact)[0]:
            raise ValueError('current approved resume PDF binding unavailable')
        filename = Path(artifact['ref']).name
        answers = SimpleNamespace(question_service=SimpleNamespace(store=store),
                                  workflow_id=row['workflow_id'], resume_digest=artifact['digest'])
        if not ApplicationBrowserAgent(self.bridge, answers)._previously_attached_resume(filename):
            raise ValueError('saved attachment provenance unavailable')
        return artifact

    def _recovery_owner(self) -> dict:
        row = self._owned()
        if (self.closed or not self.opened or self.close_unverified or not row['handle_live']
                or row['owner'] != 'paused' or row['state'] != 'NEEDS_INPUT' or row['requested_action']):
            raise ValueError('recovery requires an idle worker-owned needs-input tab')
        return row

    def _history_inventory(self, row: dict) -> tuple[dict, str, str]:
        """Observe stable owned history without persisting portal values in logs."""
        import hashlib, json, time
        from src.workflow.workday_history import cards_from
        state=self.raw.page_state()
        if state.loading:
            raise ValueError('history inventory is loading')
        if (not state.url or canonical_host(state.url)!=row['host']
                or not self._takeover_url or target_digest(state.url)!=target_digest(self._takeover_url)):
            raise ValueError('exact retained application page observation unavailable')
        def capture():
            snapshot=self.raw.workday_history_snapshot()
            section=(snapshot.get('sections') or {}).get('employment') or {}
            if not snapshot.get('supported') or not section.get('present') or section.get('loading'):
                raise ValueError('history inventory is unavailable or loading')
            cards=section.get('cards')
            if not isinstance(cards,list) or len(cards)>100:
                raise ValueError('history inventory is incomplete or too large')
            keys=[item.get('key') for item in cards if isinstance(item,dict)]
            if len(keys)!=len(cards) or any(not isinstance(k,str) or not k for k in keys) or len(set(keys))!=len(keys):
                raise ValueError('history records are not uniquely owned')
            if any(not isinstance(item.get('dom_owner'),str) or not item['dom_owner'] for item in cards):
                raise ValueError('history DOM owner is unavailable')
            return section
        first=capture();time.sleep(.25);second=capture()
        state_after=self.raw.page_state()
        if first!=second or state_after.url!=state.url or state_after.fingerprint!=state.fingerprint or state_after.loading:
            raise ValueError('history inventory is still changing')
        cards=cards_from(second);by_key={item['key']:item for item in second['cards']}
        records=[]
        for card in cards:
            label='Blank card' if card.blank else (' / '.join(part for part in [card.text('employer'),card.text('title')] if part) or 'Existing record')
            records.append({'record_id':card.key,'dom_owner':by_key[card.key]['dom_owner'],'label':label[:256],'blank':card.blank})
        digest='sha256:'+hashlib.sha256(json.dumps(second,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        observation={'workflow_id':row['workflow_id'],'case_id':row['case_id'],'session_id':row['session_id'],
            'generation':row['generation'],'section':'employment','record_count':len(records),
            'blank_count':sum(item['blank'] for item in records),'records':records,'inventory_digest':digest,
            'observation_id':'history-observation-'+uuid.uuid4().hex}
        return observation,state.url,state.fingerprint

    def observe_recovery_history(self) -> dict:
        with self._lock:
            self._history_observation=None
            row=self._recovery_owner()
            observed,url,fingerprint=self._history_inventory(row)
            self._history_observation=(observed,url,fingerprint,self.authority.clock())
            return dict(observed)

    def keep_recovery_history(self, request: dict) -> dict:
        with self._lock:
            row=self._recovery_owner()
            if not self._history_observation:raise ValueError('fresh owned history observation required')
            observed,url,fingerprint,observed_at=self._history_observation
            now=self.authority.clock()
            if now-observed_at>60 or now<observed_at:
                self._history_observation=None
                raise ValueError('history observation expired')
            if any(request.get(key)!=value for key,value in observed.items()):
                raise ValueError('history observation identity differs')
            current,current_url,current_fingerprint=self._history_inventory(row)
            if (current_url!=url or current_fingerprint!=fingerprint or
                    current['inventory_digest']!=observed['inventory_digest'] or current['records']!=observed['records']):
                self._history_observation=None
                raise ValueError('history observation is stale')
            # Keep is deliberately a read-only decision: no DOM actuator, status,
            # answer, approval, final readiness, file or portal record is changed.
            self._history_observation=None
            return {'decision':'kept_unchanged','record_count':observed['record_count'],
                    'blank_count':observed['blank_count'],'portal_writes':0,
                    'inventory_digest':observed['inventory_digest']}

    def observe_recovery_attachment(self) -> dict:
        # Worker-owned observation only: no mutation, no approval granted.
        from pathlib import Path
        with self._lock:
            row = self._recovery_owner()
            artifact = self._recovery_artifact(row)
            state = self.raw.page_state()
            if (not state.url or canonical_host(state.url) != row['host'] or state.loading
                    or not self._takeover_url or target_digest(state.url) != target_digest(self._takeover_url)):
                raise ValueError('exact retained application page observation unavailable')
            snapshot = self.raw.workday_attachments_snapshot()
            widgets = [w for w in snapshot.get('widgets', []) if w.get('kind') == 'resume']
            filename = Path(artifact['ref']).name
            if not snapshot.get('supported') or snapshot.get('complete') is not True or len(widgets) != 1:
                raise ValueError('complete unique resume inventory required')
            widget = widgets[0]
            items = widget.get('items') or []
            if (widget.get('complete') is not True or not 2 <= len(items) <= 20
                    or any(item.get('filename') != filename or item.get('successful') is not True for item in items)):
                raise ValueError('verified identical saved attachment inventory required')
            observation = {'workflow_id': row['workflow_id'], 'case_id': row['case_id'],
                'session_id': row['session_id'], 'generation': row['generation'], 'slot': 'resume',
                'artifact_id': artifact['artifact_id'], 'artifact_digest': artifact['digest'],
                'filename': filename, 'widget_id': widget['widget_id'], 'expected_count': len(items),
                'observation_id': 'recovery-observation-'+uuid.uuid4().hex}
            self._attachment_observation = (observation, state.url, state.fingerprint, self.authority.clock())
            return dict(observation)

    def recover_duplicate_attachment(self, request: dict) -> dict:
        with self._lock:
            row = self._recovery_owner()
            if not self._attachment_observation:
                raise ValueError('fresh owned recovery observation required')
            observed, url, fingerprint, observed_at = self._attachment_observation
            if self.authority.clock() - observed_at > 60 or self.authority.clock() < observed_at:
                self._attachment_observation = None
                raise ValueError('recovery observation expired')
            if any(request.get(key) != value for key, value in observed.items()):
                raise ValueError('recovery identity differs from the observed inventory')
            operation = request.get('operation_key')
            if not isinstance(operation, str) or not operation or len(operation) > 200:
                raise ValueError('bounded operation identity required')
            artifact = self._recovery_artifact(row)
            if artifact['artifact_id'] != observed['artifact_id'] or artifact['digest'] != observed['artifact_digest']:
                raise ValueError('approved artifact changed since observation')
            state = self.raw.page_state()
            if state.url != url or state.fingerprint != fingerprint or state.loading:
                raise ValueError('recovery observation is stale')
            # Consume before sending: unknown transport outcomes never retry a click.
            self._attachment_observation = None
            return self.raw.remove_duplicate_attachment(observed['widget_id'], observed['filename'],
                                                        expected_count=observed['expected_count'])

    def shutdown(self) -> None:
        # Existing agent close/finally must not close a retained human-owned tab.
        return None


class WorkerSessionManager:
    """Own normal preparation threads and their handles independently of command slots."""
    def __init__(self, service: Any, *, poll_seconds: float=.2):
        import os
        from src.workflow.session_manager import SessionAuthority
        self.service=service
        self.authority=SessionAuthority(service.store)
        self.worker_id='browser-worker-'+str(os.getpid())+'-'+uuid.uuid4().hex
        self.poll_seconds=max(.01,poll_seconds)
        self.handles={}
        self.running=set()
        self._control_threads={}
        self._guard=threading.RLock()
        self._stop=threading.Event()
        self.authority.worker_heartbeat(self.worker_id)
        self._thread=threading.Thread(target=self._loop,name='owned-browser-sessions',daemon=True)
        self._thread.start()

    def enqueue(self, workflow_id: str, *, resume: bool=False, refresh_answers: bool=False, intent_key: str='') -> dict:
        workflow=(self.service.store.load_graph_state(workflow_id) or {}).get('workflow')
        if workflow is None:raise ValueError('workflow unavailable')
        resolver=getattr(self.service, '_resolve_destination', self.service._apply_url)
        url=resolver(workflow)
        case_id=str(getattr(workflow,'application_case_id','') or 'case_'+workflow_id)
        row=self.authority.request_start(workflow_id,case_id=case_id,url=url)
        if refresh_answers and intent_key and row['state'] in {'STARTING','APPLY_RUNNING','TAKEOVER'}:
            self.authority.request_prepare_intent(row['session_id'],row['generation'],intent_key)
        if resume or (row['state'] in {'NEEDS_INPUT','READY_FOR_FINAL_REVIEW'} and row['owner']=='paused' and refresh_answers):
            if row['state'] not in {'QUEUED','STARTING','APPLY_RUNNING'}:
                self.authority.request_control(workflow_id,'resume',generation=row['generation'],
                    operation_key='prepare-resume:'+str(row['generation'])+':'+str(row['updated_at']))
        return row

    def _run(self, handle: OwnedBrowser) -> None:
        import copy
        from src.workflow.apply_session import STATE_BY_RESULT_STATUS
        # A paused session can resume even without an explicit takeover; pin
        # the exact owned page when the normal walk reaches its safe wait.
        local=copy.copy(self.service)
        local.session_handle=handle
        local.bridge_factory=lambda workflow:handle.bridge
        try:
            result=local.prepare(handle.row['workflow_id'])
            row=handle._owned()
            if row['owner']!='agent':return
            status=str(getattr(result,'status','FAILED'))
            wait=STATE_BY_RESULT_STATUS.get(status,'FAILED')
            if handle.opened and wait in {'NEEDS_INPUT','READY_FOR_FINAL_REVIEW','TAKEOVER','WAITING_OTP'}:
                with handle._lock:
                    # A control may have been acknowledged while preparation
                    # returned. Never overwrite human ownership with a stale wait.
                    row=handle._owned()
                    if row['owner']!='agent':
                        return
                    state=handle.raw.page_state()
                    if not state.url or canonical_host(state.url)!=row['host']:
                        raise ValueError('wait page identity unavailable')
                    handle._takeover_url=state.url
                    self.authority.set_wait(handle.session_id,handle.generation,self.worker_id,wait)
            else:
                with handle._lock:
                    handle._close_owned()
                    self.authority.release_closed(handle.session_id,handle.generation,self.worker_id,
                        state='FAILED' if status=='FAILED' else 'BLOCKED')
                    handle._shutdown_closed_transport()
        except SessionHalted:
            pass  # The acknowledged control owns the state, not an exception formatter.
        except Exception:
            # An uncertain close must remain fenced, not be retried or released.
            # Otherwise a transport failure could free a still-owned live slot.
            if handle.close_unverified:
                return
            # No private portal exception/answer enters the durable session projection.
            try:
                with handle._lock:
                    handle._close_owned()
                    self.authority.release_closed(handle.session_id,handle.generation,self.worker_id,state='FAILED')
                    handle._shutdown_closed_transport()
            except Exception:
                pass  # Uncertain close stays fenced; never claim a successful stop.
        finally:
            with self._guard:self.running.discard(handle.session_id)

    def _launch(self,handle:OwnedBrowser) -> None:
        with self._guard:
            if handle.session_id in self.running:return
            self.authority.begin_prepare(handle.session_id,handle.generation,self.worker_id)
            self.running.add(handle.session_id)
        threading.Thread(target=self._run,args=(handle,),name='prepare-'+handle.session_id,daemon=True).start()

    def _perform_recovery(self, handle: OwnedBrowser, command: dict) -> None:
        try:
            try:
                if command['action']=='observe_attachment':
                    result=handle.observe_recovery_attachment()
                elif command['action']=='remove_attachment':
                    result=handle.recover_duplicate_attachment({**command['payload'], 'operation_key':command['operation_key']})
                elif command['action']=='observe_history':
                    result=handle.observe_recovery_history()
                elif command['action']=='keep_history':
                    result=handle.keep_recovery_history({**command['payload'], 'operation_key':command['operation_key']})
                else:
                    raise ValueError('unsupported recovery action')
                status='succeeded'
            except ValueError:
                status='refused';result={'reason':'Recovery evidence changed or is unavailable; re-observe before retry.'}
            except BrowserToolError as exc:
                status='refused' if exc.code in {'attachment_recovery_refused','recovery_unavailable'} else 'uncertain'
                result={'reason':'Recovery was not verified; inspect the actual inventory before retry.'}
            except Exception:
                status='uncertain';result={'reason':'Recovery outcome is unknown; inspect the actual inventory before retry.'}
            self.authority.finish_recovery(command['command_id'],handle.session_id,handle.generation,self.worker_id,status=status,result=result)
        finally:
            with self._guard:self.running.discard(handle.session_id)

    def _poll_control(self, handle: OwnedBrowser) -> None:
        """Slow control observations must not stop ownership heartbeats.

        OwnedBrowser still serializes I/O and acknowledges only after the real
        action boundary/read-back/close. This thread grants no authority itself.
        """
        try:
            handle.poll()
        except ValueError:
            with self._guard:
                if self.handles.get(handle.session_id) is handle:
                    self.handles.pop(handle.session_id, None)
        except Exception:
            pass  # An observation failure is never a fabricated acknowledgement.
        finally:
            with self._guard:self._control_threads.pop(handle.session_id, None)

    def tick(self) -> None:
        self.authority.worker_heartbeat(self.worker_id)
        with self._guard:handles=list(self.handles.values())
        for handle in handles:
            try:
                if handle.closed:
                    with self._guard:self.handles.pop(handle.session_id,None)
                    continue
                process=getattr(handle.raw.transport,'_proc',None)
                if handle.opened and process is not None and process.poll() is not None:
                    confirmed=self.authority.transport_lost(handle.session_id,handle.generation,self.worker_id)
                    handle.closed=confirmed;handle.close_unverified=not confirmed
                    with self._guard:self.handles.pop(handle.session_id,None)
                    continue
                self.authority.heartbeat(handle.session_id,handle.generation,self.worker_id)
                pending=self.authority.pending_control(handle.session_id,handle.generation,self.worker_id)
                with self._guard:
                    control_busy=handle.session_id in self._control_threads
                    if pending and not control_busy:
                        thread=threading.Thread(target=self._poll_control,args=(handle,),
                                                name='control-'+handle.session_id,daemon=True)
                        self._control_threads[handle.session_id]=thread
                        thread.start()
                if pending or control_busy:continue
                if handle.closed:continue
                row=handle._owned()
                with self._guard:busy=handle.session_id in self.running
                if busy:
                    continue
                command=self.authority.claim_recovery(handle.session_id,handle.generation,self.worker_id)
                if command:
                    # Keep the manager polling/heartbeating every owned handle
                    # while this browser performs a potentially slow operation.
                    with self._guard:self.running.add(handle.session_id)
                    threading.Thread(target=self._perform_recovery,args=(handle,command),
                                     name='recover-'+handle.session_id,daemon=True).start()
                    continue
                intent=self.authority.pending_prepare_intent(handle.session_id,handle.generation)
                if intent and row['owner']=='paused' and row['state'] in {'NEEDS_INPUT','READY_FOR_FINAL_REVIEW'} and not row['requested_action']:
                    self.authority.request_control(row['workflow_id'],'resume',generation=row['generation'],operation_key='answer-intent:'+intent['command_id'])
                    continue  # The next tick schedules the exact resume control.
                if row['owner']=='agent' and row['state']=='APPLY_RUNNING':self._launch(handle)
            except ValueError:
                # Another generation owns authority. Never act on its browser or revive cookies.
                with self._guard:self.handles.pop(handle.session_id,None)
        while not self._stop.is_set():
            row=self.authority.claim_next(self.worker_id)
            if not row:break
            try:
                state = self.service.store.load_graph_state(row['workflow_id']) or {}
                workflow = state.get('workflow')
                if workflow is None:
                    raise ValueError('queued workflow unavailable')
                if hasattr(self.service, '_resolve_destination'):
                    from src.workflow.application_destination import application_start_gate

                    gate = application_start_gate(self.service.store, state, resume=True,
                                                  job_lookup=self.service.job_lookup)
                    if not gate['go_apply_available']:
                        self.authority.release_closed(row['session_id'], row['generation'], self.worker_id,
                                                      state='BLOCKED', reason='. '.join(gate['application_blockers']))
                        continue
                resolver = getattr(self.service, '_resolve_destination', self.service._apply_url)
                if target_digest(resolver(workflow)) != row['target_digest']:
                    self.authority.release_closed(row['session_id'], row['generation'], self.worker_id,
                                                  state='BLOCKED', reason='Application blocked: Destination URL changed after queueing')
                    continue
                handle=OwnedBrowser(self.authority,row,self.worker_id,self.service.bridge_factory(workflow))
                with self._guard:self.handles[handle.session_id]=handle
                self._launch(handle)
            except ValueError as exc:
                reason = str(exc)
                if reason.startswith(('destination_', 'unverified_application_destination')):
                    self.authority.release_closed(row['session_id'], row['generation'], self.worker_id,
                                                  state='BLOCKED', reason='Application blocked: ' + reason)
                else:
                    self.authority.release_closed(row['session_id'], row['generation'], self.worker_id, state='FAILED')
            except Exception:
                self.authority.release_closed(row['session_id'], row['generation'], self.worker_id, state='FAILED')

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            try:self.tick()
            except Exception:
                # Retain/fence authority; a failed poll is never a claimed browser acknowledgement.
                pass

    def close_test_fixture(self) -> None:
        """Explicit cleanup for owned isolated tests only; never an implicit human-tab timeout."""
        self._stop.set();self._thread.join(timeout=5)
        with self._guard:controls=list(self._control_threads.values())
        for thread in controls:thread.join(timeout=5)
        with self._guard:handles=list(self.handles.values())
        for handle in handles:
            with handle._lock:
                try:
                    handle._close_owned()
                    handle._shutdown_closed_transport()
                    self.authority.release_closed(handle.session_id,handle.generation,self.worker_id,state='STOPPED')
                except ValueError:
                    pass


_MANAGERS={}
_MANAGER_LOCK=threading.Lock()

def manager_for(service: Any) -> WorkerSessionManager:
    import os
    key=(os.getpid(),str(service.store.db_path))
    with _MANAGER_LOCK:
        manager=_MANAGERS.get(key)
        if manager is None:
            manager=WorkerSessionManager(service);_MANAGERS[key]=manager
        return manager
