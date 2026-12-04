"""Grid rows carry session state and receipt proof, synthetic store only."""
from src.db.workflow_store import WorkflowStore
from src.etl.intake import ingest_jobs_durable
from src.workflow import ui_data
from tests.test_s2_read_contract import add_case_fixture


def test_grid_rows_expose_manual_tracking_and_receipt_proof_without_intent_upgrade(tmp_path):
    store = WorkflowStore(tmp_path / 'state.sqlite')
    ingest_jobs_durable([
        {'company': 'Grid Example A', 'title': 'Engineer A', 'url': 'https://example.invalid/jobs/a', 'description': 'Synthetic A.', 'country': 'US'},
        {'company': 'Grid Example B', 'title': 'Engineer B', 'url': 'https://example.invalid/jobs/b', 'description': 'Synthetic B.', 'country': 'US'},
    ], store=store, source='grid-synthetic')
    jobs = sorted(store.list_jobs(), key=lambda j: j['company'])
    manual_id = add_case_fixture(store, jobs[0], 1)
    verified_id = add_case_fixture(store, jobs[1], 2)
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO application_receipts (receipt_id, workflow_id, plan_id, action, status, confirmation_ref, created_at) "
            "VALUES (?, ?, ?, 'submit_application', 'confirmed', 'SYNTH-CONF-1', '2026-10-01T00:00:00Z')",
            ('rcpt-grid-1', verified_id, 'plan-grid-1'),
        )
    rows = {r['id']: r for r in ui_data.grid_rows(store, None)['rows']}
    # A confirmed submit receipt is proof; a workflow without one is not, whatever its status.
    assert rows[verified_id]['verified_external'] is True
    assert rows[manual_id]['verified_external'] is False
    assert all(set(['session_state', 'manual_tracking', 'verified_external']) <= set(r) for r in rows.values())
