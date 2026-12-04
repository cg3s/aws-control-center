import json
import time
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

from controlplane import quotas


def test_auto_regions_use_account_discovery_and_filter_lightsail(control, monkeypatch):
    web, client, headers, aws = control
    monkeypatch.setattr(web, 'AUTO_REGIONS', True)
    monkeypatch.setattr(web, 'REGIONS', list(web.DEFAULT_REGIONS))
    aws.get_account_information.return_value = {'AccountCreatedDate': datetime(2019, 1, 2, tzinfo=timezone.utc)}
    aws.describe_regions.return_value = {'Regions': [
        {'RegionName': 'us-east-1', 'OptInStatus': 'opt-in-not-required'},
        {'RegionName': 'ap-northeast-3', 'OptInStatus': 'opt-in-not-required'},
        {'RegionName': 'ap-east-1', 'OptInStatus': 'opted-in'},
        {'RegionName': 'ap-southeast-5', 'OptInStatus': 'not-opted-in'},
    ]}
    assert client.post('/api/key-accounts/activate', headers=headers, json={'alias':'default'}).is_success
    assert set(client.get('/api/config').json()['regions']) == set(web.DEFAULT_REGIONS)
    assert client.post('/api/account-health/refresh?profile=default', headers=headers).is_success
    assert quotas.scan_one(web)
    config = client.get('/api/config').json()
    assert config['regions'] == ['ap-east-1', 'ap-northeast-3', 'us-east-1']
    assert config['regions_by_service']['lightsail'] == ['ap-east-1', 'us-east-1']
    assert client.get('/api/catalog?profile=default&region=ap-northeast-3&service=lightsail').status_code == 400
    assert client.get('/api/catalog?profile=default&region=ap-southeast-5&service=ec2').status_code == 400
    aws.get_bundles.assert_not_called()

    scanned = []
    monkeypatch.setattr(web, 'aws_session', lambda profile: None)

    def scan(session, profile, region, service):
        scanned.append((region, service))
        return [{'id':region, 'name':region, 'profile':profile, 'region':region, 'service':'ec2', 'state':'running'}], []

    monkeypatch.setattr(web, 'scan_one', scan)
    web.instances('default')
    assert scanned == [('us-east-1', 'all')]
    setting = client.put('/api/resources/scan-regions?profile=default', headers=headers,
                         json={'regions':config['regions']})
    assert setting.json()['selected'] == config['regions']
    scanned.clear()
    assert client.post('/api/resources/refresh?profile=default', headers=headers).is_success
    assert sorted(scanned) == [('ap-east-1', 'all'), ('ap-northeast-3', 'ec2'), ('us-east-1', 'all')]
    assert client.get('/api/resources?profiles=default').json()['total'] == 3

    scan_url = '/api/resources/scan-regions?profile=default'
    assert client.put(scan_url, headers=headers, json={'regions':['ap-southeast-5']}).status_code == 400
    assert client.put(scan_url, headers=headers, json={'regions':['us-east-1']}).is_success
    assert [item['id'] for item in client.get('/api/resources?profiles=default').json()['items']] == ['us-east-1']
    assert client.put(scan_url, headers=headers, json={'regions':[]}).is_success
    scanned.clear()
    assert web.instances('default') == {'items':[], 'errors':[]}
    assert not scanned

    monkeypatch.setattr(web, 'AUTO_REGIONS', False)
    monkeypatch.setattr(web, 'REGIONS', ['us-east-1'])
    assert client.get('/api/config').json()['regions'] == ['us-east-1']
    assert client.get('/api/catalog?profile=default&region=ap-east-1&service=lightsail').status_code == 400


def test_health_scan_pagination_unknowns_and_partial_permissions(control):
    web, client, headers, aws = control
    aws.get_account_information.return_value = {'AccountCreatedDate': datetime(2019, 1, 2, tzinfo=timezone.utc)}
    aws.describe_regions.return_value = {'Regions': [
        {'RegionName': 'us-east-1', 'OptInStatus': 'opt-in-not-required'},
        {'RegionName': 'me-south-1', 'OptInStatus': 'not-opted-in'},
    ]}
    assert client.post('/api/account-health/refresh?profile=default', headers=headers).is_success
    assert quotas.scan_one(web)
    base = {'QuotaName': 'A', 'QuotaCode': 'A', 'Unit': 'Count', 'Value': 8}
    aws.list_aws_default_service_quotas.side_effect = [
        {'Quotas': [base], 'NextToken': 'next'}, {'Quotas': [{**base, 'QuotaCode': 'B'}]},
    ]
    aws.list_service_quotas.return_value = {'Quotas': [{**base, 'Value': 0}]}
    assert quotas.scan_one(web)
    rows = client.get('/api/account-health?profile=default').json()['items']
    assert rows[0]['data']['created_at'].startswith('2019-01-02')
    assert {r['region'] for r in rows} == {'', 'us-east-1'}
    result = next(r for r in rows if r['service'] == 'ec2')['data']['quotas']
    assert result[0]['applied'] == 0 and result[0]['remaining'] is None
    assert result[1]['applied'] is None and result[1]['default'] == 8
    assert aws.list_aws_default_service_quotas.call_args.kwargs['NextToken'] == 'next'
    denied = ClientError({'Error': {'Code': 'AccessDenied'}}, 'GetAccountInformation')
    aws.get_account_information.side_effect = denied
    quotas.refresh(web, 'default')
    quotas.scan_one(web)
    root = quotas.snapshot(web, 'default')['items'][0]['data']
    assert 'AccessDenied' in root['account_error'] and root['created_at'].startswith('2019')


def test_live_diagnostic_requires_development_mode(control, monkeypatch):
    web, client, headers, aws = control
    path = '/api/live-test/diagnostics?profile=default&region=us-east-1&probe=catalog'
    assert client.post(path, headers=headers).status_code == 404
    monkeypatch.setattr(web, 'LIVE_TEST', True)
    aws.describe_subnets.return_value = {'Subnets': [], 'ResponseMetadata': {'RequestId': 'req'}}
    data = client.post(path, headers=headers).json()
    assert data['ok'] and data['request_id'] == 'req'
    aws.describe_subnets.assert_called_once_with(MaxResults=5)


def test_expired_quota_is_retained_on_denial_and_other_aliases_keep_their_results(control, monkeypatch):
    web,client,_,_ = control
    monkeypatch.setattr(web,'base_profiles',lambda:['default','same-account'])
    now = datetime.now(timezone.utc)
    expired = (now-timedelta(hours=7)).isoformat()
    quota = {'code':'L-1216C47A','name':'Standard on-demand vCPU','unit':'vCPU'}
    with web.db() as db:
        db.executemany('''INSERT INTO quota_scans(profile,region,service,next_at,payload,updated_at)
                          VALUES(?,?,'ec2',?,?,?)''',[
            ('default','us-east-1',0,json.dumps({'quotas':[quota|{'remaining':2}]}),expired),
            ('default','us-west-2',time.time()+300,json.dumps({'quotas':[quota|{'remaining':6}]}),now.isoformat()),
            ('same-account','us-east-1',time.time()+300,json.dumps({'quotas':[quota|{'remaining':8}]}),now.isoformat()),
        ])

    def denied(*args):
        assert args[1:]==('default','us-east-1','ec2')
        raise ClientError({'Error':{'Code':'AccessDenied'}},'ListServiceQuotas')

    monkeypatch.setattr(quotas,'quota_rows',denied)
    assert quotas.scan_one(web)
    state = client.get('/api/account-health?profile=default').json()
    east,west = state['items']
    assert east['stale'] and east['updated_at']==expired and 'AccessDenied' in east['error']
    assert not west['stale'] and not west['error']
    assert quotas.preflight(web,'default','us-east-1')['remaining']==2
    assert quotas.preflight(web,'default','us-east-1')['stale']
    assert quotas.preflight(web,'same-account','us-east-1')['remaining']==8


def test_account_discovery_uses_endpoint_in_credential_partition(control, monkeypatch):
    web,_,_,aws = control
    monkeypatch.setattr(quotas,'identity',lambda *_:('123456789012','aws-cn'))
    aws.get_account_information.return_value = {'AccountCreatedDate':datetime(2020,1,1,tzinfo=timezone.utc)}
    aws.describe_regions.return_value = {'Regions':[]}
    endpoints = []

    def client(profile, service, region):
        endpoints.append((service,region))
        return aws

    monkeypatch.setattr(web,'client',client)
    assert quotas.discover(web,'default',{})['partition']=='aws-cn'
    assert endpoints==[('account','cn-northwest-1'),('ec2','cn-northwest-1')]
