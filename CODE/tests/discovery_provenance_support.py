"""Create a real durable synthetic run snapshot for direct discovery fixtures."""
import json
import uuid
from datetime import datetime, timezone

from src.etl.discovery.scopes import claim_run


def bind_synthetic_run(store, profile_id, run_id=None, *, shared=False):
    profile=store.get_discovery_profile(profile_id)
    assert profile, profile_id
    if not run_id:
        row,_=claim_run(store,[profile],'synthetic-fixture','free',['jobspy'],
                        datetime.now(timezone.utc).isoformat(),
                        f'synthetic-fixture:{profile_id}' if shared else 'synthetic-fixture:'+uuid.uuid4().hex)
        return row['run_id']
    with store.transaction() as conn:
        existing=conn.execute('SELECT 1 FROM discovery_search_runs WHERE run_id=?',(run_id,)).fetchone()
        if not existing:
            assert conn.execute('SELECT 1 FROM discovery_runs WHERE run_id=?',(run_id,)).fetchone()
            conn.execute('''INSERT INTO discovery_search_runs
                (run_id,request_digest,status,as_of,requests_json,updated_at)
                VALUES (?,?,'running',?,?,?)''',
                (run_id,'synthetic-fixture',datetime.now(timezone.utc).isoformat(),
                 json.dumps([profile]),datetime.now(timezone.utc).isoformat()))
    return run_id
