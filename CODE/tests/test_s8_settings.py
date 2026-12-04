import json
import threading
from concurrent.futures import ThreadPoolExecutor
from src.workflow import autopilot, ui_data


def test_autopilot_concurrent_partial_updates_preserve_unrelated_and_quota(tmp_path, monkeypatch):
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'unknown': {'keep': True}, 'discovery': {'usage': {'brave': {'month': '2026-10', 'count': 4}}}, 'autopilot': {'unknown_flag': 'keep', 'enabled': False, 'digest': True}}), encoding='utf8')
    monkeypatch.setattr(ui_data, '_settings_path', lambda: path)
    original = autopilot._read_file_block
    barrier = threading.Barrier(2)
    def both_read_old():
        block = original()
        barrier.wait(timeout=5)
        return block
    monkeypatch.setattr(autopilot, '_read_file_block', both_read_old)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(autopilot.save_autopilot_settings, {'enabled': True}), pool.submit(autopilot.save_autopilot_settings, {'digest': False})]
        for future in futures: future.result(timeout=10)
    actual = json.loads(path.read_text(encoding='utf8'))
    assert actual['autopilot']['enabled'] is True
    assert actual['autopilot']['digest'] is False
    assert actual['autopilot']['unknown_flag'] == 'keep'
    assert actual['unknown'] == {'keep': True}
    assert actual['discovery']['usage']['brave']['count'] == 4


def test_stale_autopilot_settings_are_rejected_without_losing_edits(tmp_path, monkeypatch):
    from src.workflow import ui_server
    path = tmp_path / 'settings.json'
    monkeypatch.setattr(ui_data, '_settings_path', lambda: path)
    revision = autopilot.autopilot_settings_payload()['revision']
    assert ui_server.route_post('/api/autopilot/settings', {'enabled': True, 'revision': revision})[0] == 200
    status, _, body = ui_server.route_post('/api/autopilot/settings', {'digest': False, 'revision': revision})
    assert status == 409
    assert 'changed' in json.loads(body)['error'].lower()
    assert json.loads(path.read_text(encoding='utf8'))['autopilot']['enabled'] is True


def test_discovery_stale_edit_preserves_usage_and_latest_settings(tmp_path, monkeypatch):
    from src.workflow import discovery_settings, ui_server
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({'discovery': {'usage': {'brave': {'month': '2026-10', 'count': 7}}, 'custom': 'preserve'}}), encoding='utf8')
    monkeypatch.setattr(ui_data, '_settings_path', lambda: path)
    revision = discovery_settings.settings_payload()['revision']
    assert ui_server.route_post('/api/discovery/settings', {'mode': 'hybrid', 'revision': revision})[0] == 200
    status, _, body = ui_server.route_post('/api/discovery/settings', {'mode': 'paid', 'revision': revision})
    assert status == 409 and 'changed' in json.loads(body)['error'].lower()
    saved = json.loads(path.read_text(encoding='utf8'))['discovery']
    assert saved['mode'] == 'hybrid' and saved['usage']['brave']['count'] == 7 and saved['custom'] == 'preserve'


def test_concurrent_daily_use_preserves_distinct_real_days(tmp_path, monkeypatch):
    from src.workflow import daily_use
    path = tmp_path / 'settings.json'
    monkeypatch.setattr(ui_data, '_settings_path', lambda: path)
    original = daily_use._block
    barrier = threading.Barrier(2)
    def both_read_old(*args):
        value = original(*args)
        if not args:
            barrier.wait(timeout=5)
        return value
    monkeypatch.setattr(daily_use, '_block', both_read_old)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(daily_use.record_use, today='2020-01-01'), pool.submit(daily_use.record_use, today='2020-01-02')]
        assert all(f.result(timeout=10) for f in futures)
    assert json.loads(path.read_text(encoding='utf8'))['daily_use']['days'] == ['2020-01-01', '2020-01-02']


def test_runtime_logging_path_reports_actual_configured_sink(tmp_path, monkeypatch):
    from src.workflow import ui_data
    monkeypatch.setenv('GCE_LLM_LOG_DIR',str(tmp_path/'logs'))
    assert ui_data.capabilities_payload()['agent_runtime']['prompt_logging']['file'] == str(tmp_path/'logs'/'invocations.jsonl')
