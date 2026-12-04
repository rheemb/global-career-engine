import shutil
from src.db.migrate import MIGRATIONS_DIR, run_migrations, discover_migrations
from src.db.workflow_store import WorkflowStore


def test_s7_fresh_and_populated_v18_upgrade_preserves_data_and_known_scope_only(tmp_path):
    assert [m.version for m in discover_migrations()]==list(range(1,32))
    fresh=tmp_path/'fresh.sqlite'
    assert run_migrations(fresh).applied==tuple(range(1,32))
    assert run_migrations(fresh).applied==()
    legacy=tmp_path/'v18';legacy.mkdir()
    for p in MIGRATIONS_DIR.glob('*.sql'):
        if int(p.name.split('_')[0])<=18:shutil.copy2(p,legacy/p.name)
    db=tmp_path/'populated.sqlite';assert run_migrations(db,migrations_dir=legacy).schema_version==18
    store=WorkflowStore(db,auto_initialize=False)
    with store.transaction() as c:
        c.execute("INSERT INTO discovery_profiles(profile_id,name,role_query,country_name,country_code,created_at,updated_at) VALUES ('gb','GB','de','uk','GB','fixture','fixture')")
        c.execute("INSERT INTO discovery_jobs(canonical_apply_url,profile_id,run_id,title,sources,first_seen_at,last_seen_at) VALUES ('https://example.invalid/job','gb','old-run','de','[\"linkedin\"]','fixture','fixture')")
        c.execute("INSERT INTO discovery_imports VALUES ('wf-existing','https://example.invalid/job','fixture')")
    with store._read() as c:
        discovery_job_columns=','.join(str(r['name']) for r in c.execute('PRAGMA table_info(discovery_jobs)'))
    tables={'discovery_jobs':discovery_job_columns,'discovery_profiles':'profile_id,name,role_query,country_name,country_code,created_at,updated_at','discovery_imports':'*','jobs':'*','application_cases':'*','apply_sessions':'*','approvals':'*','human_application_answers':'*','events':'*'}
    with store._read() as c:before={t:[tuple(r) for r in c.execute('SELECT '+cols+' FROM '+t)] for t,cols in tables.items()}
    assert run_migrations(db).applied==(19,20,21,22,23,24,25,26,27,28,29,30,31)
    with store._read() as c:
        assert before=={t:[tuple(r) for r in c.execute('SELECT '+cols+' FROM '+t)] for t,cols in tables.items()}
        assert [tuple(r) for r in c.execute('SELECT source_filter FROM discovery_profiles').fetchall()]==[('all',)]
        assert c.execute('SELECT profile_id,criteria_revision,evidence_json FROM discovery_profile_matches').fetchall()[0][:]==('gb','','{}')
        assert c.execute('SELECT COUNT(*) FROM discovery_sightings').fetchone()[0]==0
        assert c.execute('SELECT workflow_id,created_workflow FROM discovery_import_attempts').fetchone()[:]==('wf-existing',0)
        assert c.execute('SELECT workspace_skip_reason,workspace_skipped_at FROM discovery_jobs').fetchone()[:]==('','')
    assert run_migrations(db).applied==()


def test_revisionless_pre_feature_match_preserves_history_but_cannot_import(tmp_path):
    legacy=tmp_path/'v18';legacy.mkdir()
    for p in MIGRATIONS_DIR.glob('*.sql'):
        if int(p.name.split('_')[0])<=18:shutil.copy2(p,legacy/p.name)
    db=tmp_path/'legacy.sqlite'
    assert run_migrations(db,migrations_dir=legacy).schema_version==18
    store=WorkflowStore(db,auto_initialize=False)
    with store.transaction() as c:
        c.execute("INSERT INTO discovery_profiles(profile_id,name,role_query,country_name,country_code,created_at,updated_at) VALUES ('old','Old','engineer','ca','CA','old','old')")
        c.execute("INSERT INTO discovery_jobs(canonical_apply_url,profile_id,run_id,title,sources,verdict,first_seen_at,last_seen_at) VALUES ('https://example.invalid/old','old','','Engineer','[\"linkedin\"]','new','old','old')")
    store.initialize()
    with store._read() as c:
        match=c.execute("SELECT run_id,criteria_revision,verdict FROM discovery_profile_matches WHERE profile_id='old'").fetchone()
        assert tuple(match)==('', '', 'new')
    old=store.get_discovery_profile('old')
    assert old['title']==''
    store.upsert_discovery_profile({**old, 'country_hard_filter': True})
    from src.etl.discovery.scopes import begin_import
    import pytest
    with pytest.raises(ValueError,match='criteria changed'):
        begin_import(store,store.get_discovery_job('https://example.invalid/old'),
                     {'discovery_profile_id':'old'})
    with store._read() as c:
        assert tuple(c.execute("SELECT run_id,criteria_revision,verdict FROM discovery_profile_matches WHERE profile_id='old'").fetchone())==('', '', 'new')


def test_v26_sql_only_and_store_modified_profiles_upgrade_with_one_versioned_schema(tmp_path):
    import sqlite3
    old=tmp_path/'v26';old.mkdir()
    for path in MIGRATIONS_DIR.glob('*.sql'):
        if int(path.name.split('_')[0])<=26:shutil.copy2(path,old/path.name)
    for initialized in (False,True):
        db=tmp_path/('initialized.sqlite' if initialized else 'sql-only.sqlite')
        assert run_migrations(db,migrations_dir=old).schema_version==26
        if initialized:WorkflowStore(db,auto_initialize=False)._ensure_discovery_profile_columns()
        conn=sqlite3.connect(db)
        try:
            columns={row[1] for row in conn.execute('PRAGMA table_info(discovery_profiles)')}
            if not initialized:assert 'title' not in columns and 'criteria_json' not in columns
            conn.execute("INSERT INTO discovery_profiles(profile_id,name,role_query,country_name,country_code,created_at,updated_at) VALUES ('historical','History','engineer','ca','CA','old','old')")
            conn.commit()
        finally:conn.close()
        assert run_migrations(db).applied==(27,28,29,30,31)
        assert run_migrations(db).applied==()
        conn=sqlite3.connect(db)
        try:
            columns={row[1] for row in conn.execute('PRAGMA table_info(discovery_profiles)')}
            assert {'criteria_json','title','country_hard_filter','employment_types','salary_hard_filter'}<=columns
            assert conn.execute("SELECT role_query,country_code,title FROM discovery_profiles WHERE profile_id='historical'").fetchone()==('engineer','CA','')
        finally:conn.close()
