from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import jsonschema
import pytest
from pydantic import ValidationError
from src.workflow.contracts import *
from src.db.migrate import run_migrations, MIGRATIONS_DIR

ROOT=Path(__file__).resolve().parents[1]

def observation():
    return SourceObservation(observation_id='obs-1',opportunity_id='opp-1',
        source_url='https://example.invalid/listing',provider='synthetic',provider_id='123',
        job_url='https://example.invalid/listing',job_url_direct='https://employer.invalid/req-1',
        jd_refs=['jd-1'],observed_at=datetime.now(timezone.utc))

def test_unverified_legacy_and_separate_provider_fields_roundtrip():
    result=DestinationResolution(observation=observation(),revision=1,reason_code='legacy_no_proof',
                                 apply_url='https://employer.invalid/req-1')
    restored=DestinationResolution.model_validate_json(result.model_dump_json())
    assert restored.state==ResolutionState.UNRESOLVED and not restored.application_verified
    assert restored.observation.job_url != restored.observation.job_url_direct
    assert restored.observation.country is None
    schema=json.loads((ROOT/'shared/schemas/DestinationResolution.v1.json').read_text())
    jsonschema.validate(restored.model_dump(mode='json'),schema)
    with pytest.raises(ValidationError):
        DestinationResolution(**{**restored.model_dump(),'application_verified':True})

def test_posting_proof_does_not_verify_application():
    now=datetime.now(timezone.utc)
    result=DestinationResolution(observation=observation(),revision=2,
        state=ResolutionState.VERIFIED_EMPLOYER_POSTING,posting_url='https://employer.invalid/req-1',
        posting_verified=True,employer_id='employer-1',requisition_issuer='tenant-1',
        requisition_id='req-1',evidence_refs=['proof-1'],evidence_digest='sha256:synthetic',
        checked_at=now,expires_at=now+timedelta(hours=1),reason_code='fixture_identity_match')
    assert not result.application_verified and result.apply_url is None

def test_unqualified_experience_and_revision_preserved():
    fact=ExperienceFact(fact=RevisionRef(record_id='years_python',revision=1),subject='Python',quantity=3,unit='years')
    restored=ExperienceFact.model_validate_json(fact.model_dump_json())
    assert restored.experience_type=='unknown' and restored.as_of is None
    assert not restored.future_reuse_approved and restored.status=='unverified'
    assert not restored.allowed_uses

def test_channel_identity_and_command_revision_are_required():
    with pytest.raises(ValidationError): ChannelContext(channel='telegram',origin='ui')
    with pytest.raises(ValidationError): CommandEnvelope(operation_id='op',target_id='wf',command='approve')
    owner=ChannelContext(channel='telegram',principal_id='synthetic-owner',workflow_id='wf',access_policy_revision=1,origin='ui')
    assert not owner.automatic_notifications

def test_v19_upgrade_preserves_rows_and_replay(tmp_path):
    legacy=tmp_path/'migrations'; legacy.mkdir()
    for file in sorted(MIGRATIONS_DIR.glob('*.sql')):
        if int(file.name.split('_')[0])<=19: shutil.copyfile(file,legacy/file.name)
    db=tmp_path/'legacy.sqlite'
    assert run_migrations(db,migrations_dir=legacy).schema_version==19
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE m0_synthetic_sentinel (id TEXT PRIMARY KEY, value TEXT)')
        conn.execute("INSERT INTO m0_synthetic_sentinel VALUES ('one', 'preserve-me')")
    assert run_migrations(db).applied==(20,21,22,23,24,25,26,27,28,29,30,31)
    assert run_migrations(db).applied==()
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT * FROM m0_synthetic_sentinel').fetchall()==[('one','preserve-me')]
        assert conn.execute('PRAGMA integrity_check').fetchone()==('ok',)
        assert conn.execute('PRAGMA foreign_key_check').fetchall()==[]

def test_all_schema_definitions_validate():
    for file in (ROOT/'shared/schemas').glob('*.json'):
        jsonschema.Draft202012Validator.check_schema(json.loads(file.read_text()))

def test_persistent_registry_roundtrip_replay_and_immutable_revision(tmp_path):
    from src.workflow.contract_registry import register_contracts,validate_wire
    db=tmp_path/'registry.sqlite';run_migrations(db)
    with sqlite3.connect(db) as conn:
        assert register_contracts(conn)==8
        assert register_contracts(conn)==0
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM shared_contract_revisions').fetchone()[0]==8
        command=CommandEnvelope(operation_id='operation-one',expected_revision=0,target_id='workflow-one',command='synthetic')
        assert validate_wire('CommandEnvelope',command.model_dump(mode='json'))==command
        conn.execute("UPDATE shared_contract_revisions SET schema_digest='tampered' WHERE contract_name='CommandEnvelope'")
        with pytest.raises(ValueError,match='Immutable'):register_contracts(conn)
