"""Schema18 is additive for real pre-existing S5 records and consumers."""
from pathlib import Path
import shutil
import sqlite3
from src.db.migrate import MIGRATIONS_DIR,discover_migrations,run_migrations
from src.db.workflow_store import WorkflowStore
from src.workflow.apply_session import record_state
from src.workflow.ui_data import _apply_sessions_health


def test_explicit_fresh_and_v17_upgrade_preserves_legacy_data_and_is_idempotent(tmp_path):
    # Retain the explicit S6 historical17→18 contract independently of S7.
    s6=tmp_path/'s6-migrations';s6.mkdir()
    for p in MIGRATIONS_DIR.glob('*.sql'):
        if int(p.name.split('_',1)[0])<=18:shutil.copy2(p,s6/p.name)
    assert [m.version for m in discover_migrations(s6)]==list(range(1,19))
    assert discover_migrations(s6)[-1].name=='018_browser_sessions.sql'
    fresh=tmp_path/'fresh.sqlite';first=run_migrations(fresh,migrations_dir=s6)
    assert first.schema_version==18 and first.applied==tuple(range(1,19))
    assert run_migrations(fresh,migrations_dir=s6).applied==()
    previous=tmp_path/'v17-migrations';previous.mkdir()
    for p in MIGRATIONS_DIR.glob('*.sql'):
        if int(p.name.split('_',1)[0])<=17:shutil.copy2(p,previous/p.name)
    db=tmp_path/'v17.sqlite';assert run_migrations(db,migrations_dir=previous).schema_version==17
    store=WorkflowStore(db,auto_initialize=False)
    with store.transaction() as c:
        c.execute("INSERT INTO jobs(job_id,identity,company,title,url,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                  ('synthetic-job','synthetic-identity','Example','Engineer','https://example.invalid/job','{}','2026-01-01','2026-01-01'))
        c.execute("INSERT INTO browser_sessions(session_id,workflow_id,url,status,updated_at) VALUES(?,?,?,?,?)",
                  ('legacy-tab','synthetic-workflow','https://example.invalid/apply','SAVED','2026-01-01'))
    assert record_state(store,'synthetic-workflow','TAKEOVER')
    with store._read() as c:
        before={table:[tuple(row) for row in c.execute('SELECT * FROM '+table+' ORDER BY rowid')] for table in ['jobs','browser_sessions','events','approvals','human_application_answers']}
    upgraded=run_migrations(db,migrations_dir=s6);assert upgraded.applied==(18,) and upgraded.schema_version==18
    reopened=WorkflowStore(db,auto_initialize=False);assert reopened.schema_version()==18
    with reopened._read() as c:
        after={table:[tuple(row) for row in c.execute('SELECT * FROM '+table+' ORDER BY rowid')] for table in before}
        tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert after==before
    assert {'apply_sessions','browser_session_workers','browser_session_controls','browser_session_prepare_intents','browser_session_recovery','browser_sessions'} <= tables
    assert {'browser_session_host_lock','browser_session_application_lock'} <= indexes
    assert _apply_sessions_health(reopened)['active']==1
    assert run_migrations(db,migrations_dir=s6).applied==()
