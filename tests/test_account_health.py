from datetime import datetime, timezone

from botocore.exceptions import ClientError

from controlplane import quotas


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
