"""Exact-hour contracts; all providers and clocks are deterministic/offline."""
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import pytest

from src.etl.discovery.providers.base import DiscoveryHit
from src.etl.discovery.providers.jobspy_p import build_jobspy_request
from src.etl.discovery.xray import xray_preview
from src.etl.discovery.recency import assess_timestamp, provider_precision
from src.etl.jobspy_adapter import VendoredJobSpyAdapter

NOW = datetime(2026, 11, 1, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize('hours', [8, 12, 24, 72, 168, 720, 37])
def test_exact_integer_hours_survive_request_and_scraper(hours):
    request = build_jobspy_request({'country_code':'GB','role_query':'Data Engineer','posted_within_hours':hours,'sites':['linkedin']})
    assert request.posted_within_hours == hours
    calls=[]
    adapter=VendoredJobSpyAdapter({},[],scrape_jobs_func=lambda **kw: calls.append(kw) or [])
    adapter.search(request)
    assert calls[0]['hours_old'] == hours


@pytest.mark.parametrize('hours', [8,12,24,72,168,720,37])
def test_inclusive_cutoff_and_one_millisecond_outside(hours):
    cutoff=NOW-timedelta(hours=hours)
    for delta,expected in [(timedelta(0),'verified'),(timedelta(milliseconds=1),'stale')]:
        result=assess_timestamp((cutoff-delta).isoformat(),precision='instant',source='fixture',as_of=NOW,hours=hours)
        assert result['age_status']==expected
    assert assess_timestamp((NOW+timedelta(milliseconds=1)).isoformat(),precision='instant',source='fixture',as_of=NOW,hours=hours)['age_status']=='unverified'


@pytest.mark.parametrize('raw,precision,reason', [(None,'unknown','missing'),('2026-11-01','day','coarse'),('2026-11-01T08:00:00','instant','timezone'),('nonsense','instant','malformed')])
def test_unknown_coarse_naive_and_malformed_are_not_fresh(raw,precision,reason):
    result=assess_timestamp(raw,precision=precision,source='fixture',as_of=NOW,hours=8)
    assert result['age_status']=='unverified' and reason in result['age_reason']


def test_offsets_and_dst_fall_back_are_compared_as_instants():
    one=assess_timestamp('2026-11-01T01:30:00-04:00',precision='instant',source='fixture',as_of=NOW,hours=8)
    two=assess_timestamp('2026-11-01T01:30:00-05:00',precision='instant',source='fixture',as_of=NOW,hours=8)
    assert one['posted_at'] != two['posted_at']
    assert one['age_status']==two['age_status']=='verified'
    assert one['age_hours']-two['age_hours']==1


@pytest.mark.parametrize('hours',[8,12,24,72,168,720,37])
def test_xray_encoding_grouping_and_web_freshness_only(hours):
    preview=xray_preview(['ashbyhq.com','jobs.lever.co'],'Data "Engineer"','München & remote',hours)
    params=parse_qs(urlsplit(preview['google_url']).query)
    assert params['q']==[preview['query']]
    assert params['tbs']==[f'qdr:h{hours}']
    assert '(site:ashbyhq.com OR site:jobs.lever.co)' in preview['query']
    assert '"Data Engineer"' in preview['query'] and 'München & remote' in preview['query']
    assert preview['posted_within_hours']==hours and preview['posting_time_verified'] is False
    assert 'tbs' not in provider_precision('serpapi-google-jobs',hours)['request_parameters']


@pytest.mark.parametrize('value',[0,-1,8.5,True,'8.5'])
def test_invalid_hour_values_rejected(value):
    with pytest.raises(ValueError):
        build_jobspy_request({'country_code':'US','role_query':'de','posted_within_hours':value})


def test_runner_anchors_and_persists_exact_criteria_filters_only_reliable_stale(tmp_path):
    import json
    from src.db.workflow_store import WorkflowStore
    from src.etl.discovery.runner import run_discovery
    store=WorkflowStore(tmp_path/'state.sqlite')
    calls=[]
    def provider(request):
        calls.append(request)
        return [DiscoveryHit('Data Engineer','Fixture','GB',f'https://example.invalid/{i}','fixture',
                            posted_age_hours=0,posted_at=raw,timestamp_source='fixture',timestamp_precision=precision)
                for i,(raw,precision) in enumerate([
                    ((NOW-timedelta(hours=8)).isoformat(),'instant'),
                    ((NOW-timedelta(hours=8,milliseconds=1)).isoformat(),'instant'),
                    (None,'unknown'),('2026-11-01','day'),
                    ((NOW+timedelta(seconds=1)).isoformat(),'instant')])]
    profile={'profile_id':'gb','role_query':'Data Engineer','country_code':'GB','posted_within_hours':8,'sites':['linkedin']}
    with patch('src.etl.discovery.runner.load_discovery_settings',return_value={'mode':'free','providers':{'jobspy':True,'brave':False}}):
        result=run_discovery([profile],'manual',store,provider_overrides={'jobspy':provider},fetcher=lambda url:None,threshold=0,as_of=NOW)
    assert result['age_verified']==1 and result['age_unverified']==3 and result['stale_filtered']==1
    assert len(store.list_discovery_jobs(tab='all'))==4
    saved=json.loads(store.get_discovery_run(result['run_id'])['per_provider_json'])
    assert saved['jobspy']['requests'][0]['request']['posted_within_hours']==8
    assert saved['jobspy']['requests'][0]['request']['as_of']==NOW.isoformat()
    assert calls[0].effective_hours==8 and result['as_of']==NOW.isoformat()


@pytest.mark.parametrize('hours',[8,12,37])
def test_provider_requests_do_not_mix_google_web_and_jobs_parameters(hours):
    from src.etl.discovery.providers.brave_p import BraveXrayProvider
    from src.etl.discovery.providers.serpapi_p import SerpApiProvider
    request=build_jobspy_request({'role_query':'Data Engineer','country_code':'GB','posted_within_hours':hours,'xray_sites':['ashbyhq.com']})
    calls=[]
    def fetch(url,**kw):calls.append(kw['params']);return {}
    settings=lambda:{'budgets':{'brave_monthly':100,'serpapi_monthly':100}}
    BraveXrayProvider(fetcher=fetch,settings_loader=settings,usage_recorder=lambda p:None,api_key='fixture').search(request)
    assert calls[0]['freshness']==('pd' if hours<=24 else 'pw') and 'tbs' not in calls[0]
    calls.clear()
    SerpApiProvider(fetcher=fetch,settings_loader=settings,usage_recorder=lambda p:None,api_key='fixture').search(request)
    assert calls[0]['engine']=='google_jobs' and 'tbs' not in calls[0]
    assert calls[1]['engine']=='google' and calls[1]['tbs']==f'qdr:h{hours}'
