from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from src.workflow import discovery_settings as discovery,ui_data


def test_concurrent_usage_does_not_lose_updates_or_preferences(tmp_path):
    path=tmp_path/'settings.json'
    with patch.object(ui_data,'_settings_path',return_value=path):
        ui_data.save_ui_settings({'unrelated':{'keep':True},'discovery':{'mode':'hybrid'}})
        with ThreadPoolExecutor(max_workers=12) as executor:
            list(executor.map(lambda _:discovery.record_discovery_usage('brave'),range(48)))
        result=ui_data.load_ui_settings()
    assert result['discovery']['usage']['brave']['count']==48
    assert result['unrelated']=={'keep':True} and result['discovery']['mode']=='hybrid'
