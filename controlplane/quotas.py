"""Persistent per-credential account and regional quota scans."""
import json
import time
from datetime import datetime, timedelta, timezone

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from .resources import enabled_profiles, identity
from .store import stamp

COMMON = {'L-1216C47A':'vCPU','L-34B43A08':'vCPU','L-0263D0A3':'个','L-F678F1CE':'个'}
REFRESH_SECONDS = 6*60*60


def stale(checked_at):
    return bool(checked_at and time.time()-datetime.fromisoformat(checked_at).timestamp()>=REFRESH_SECONDS)


def enqueue(c, profile, region='', service=''):
    c.execute('''INSERT INTO quota_scans(profile,region,service,next_at) VALUES(?,?,?,0)
                 ON CONFLICT(profile,region,service) DO UPDATE SET next_at=0''', (profile, region, service))


def snapshot(web, profile):
    if profile not in enabled_profiles(web):
        raise HTTPException(400, '请选择已启用的账户')
    with web.db() as c:
        rows = c.execute('SELECT * FROM quota_scans WHERE profile=? ORDER BY region,service', (profile,)).fetchall()
        global_rows = c.execute('SELECT payload FROM quota_global WHERE profile=? ORDER BY service,code',(profile,)).fetchall()
    return {'global_quotas':[json.loads(r[0]) for r in global_rows],
            'items': [{'region': r['region'], 'service': r['service'], 'data': json.loads(r['payload']),
                       'updated_at': r['updated_at'], 'error': r['error'], 'checked_at': r['checked_at'],
                       'pending': r['next_at'] <= time.time(), 'stale': stale(r['updated_at'])} for r in rows]}


def refresh(web, profile, region='', service=''):
    if web.PAUSE_QUOTA_SCANS:
        raise HTTPException(503, '配额扫描已暂停，可查看上次扫描结果')
    if profile not in enabled_profiles(web):
        raise HTTPException(400, '请选择已启用的账户')
    with web.db() as c:
        if region:
            root = c.execute("SELECT payload FROM quota_scans WHERE profile=? AND region='' AND service=''", (profile,)).fetchone()
            regions = json.loads(root[0]).get('regions', []) if root else []
            if not any(r['RegionName'] == region and r['OptInStatus'] != 'not-opted-in' for r in regions):
                raise HTTPException(400, '请选择账户已启用的区域')
        if not region and not service:
            c.execute('UPDATE quota_scans SET next_at=0 WHERE profile=?', (profile,))
        enqueue(c, profile, region, service)
    return {'profile': profile, 'queued': True}


def pages(client, name, field, **filters):
    token = None
    while True:
        response = getattr(client, name)(**filters, **({'NextToken': token} if token else {}))
        yield from response[field]
        token = response.get('NextToken')
        if not token:
            break


def quota_rows(web, profile, region, service):
    client = web.client(profile, 'service-quotas', region)
    if not service:
        return {'services': list(pages(client, 'list_services', 'Services'))}
    defaults = {q['QuotaCode']: q for q in pages(client, 'list_aws_default_service_quotas', 'Quotas', ServiceCode=service)}
    actual = {q['QuotaCode']: q for q in pages(client, 'list_service_quotas', 'Quotas', ServiceCode=service)}
    rows = []
    cw = web.client(profile, 'cloudwatch', region)
    for code in sorted(defaults.keys() | actual.keys()):
        q = actual.get(code, defaults.get(code))
        applied = actual.get(code, {}).get('Value')
        metric = q.get('UsageMetric')
        usage = source = usage_error = sampled_at = None
        try:
            if metric:
                statistic = metric.get('MetricStatisticRecommendation', 'Maximum')
                end = datetime.now(timezone.utc)
                response = cw.get_metric_statistics(Namespace=metric['MetricNamespace'], MetricName=metric['MetricName'],
                    Dimensions=[{'Name': k, 'Value': v} for k, v in metric.get('MetricDimensions', {}).items()],
                    StartTime=end-timedelta(hours=3), EndTime=end, Period=300, Statistics=[statistic])
                points = response.get('Datapoints', [])
                if points:
                    latest = max(points, key=lambda p: p['Timestamp'])
                    usage, source, sampled_at = latest[statistic], 'CloudWatch', latest['Timestamp'].isoformat()
            elif code == 'L-0263D0A3' and service == 'ec2':
                usage = len(web.client(profile, 'ec2', region).describe_addresses()['Addresses'])
                source, sampled_at = 'EC2 DescribeAddresses', stamp()
        except (ClientError, BotoCoreError) as exc:
            usage_error = web.aws_error(exc)
        unit = COMMON.get(code,q['Unit']) if q['Unit'] in ('None','Count') else q['Unit']
        rows.append({'code': code, 'name': q['QuotaName'], 'unit': unit, 'applied': applied,
                     'default': defaults.get(code, {}).get('Value'), 'usage': usage, 'source': source,
                     'sampled_at': sampled_at, 'usage_error': usage_error,
                     'remaining': applied-usage if applied is not None and usage is not None else None,
                     'adjustable': q.get('Adjustable'), 'global': q.get('GlobalQuota', False)})
    return {'quotas': rows}


def discover(web, profile, previous):
    account, partition = identity(web, profile)
    data = {'account_id': account, 'partition': partition}
    if previous.get('account_id') == account and previous.get('partition') == partition:
        data.update({k: previous[k] for k in ('created_at','created_checked_at','regions') if k in previous})
    endpoint = {'aws': 'us-east-1', 'aws-cn': 'cn-northwest-1', 'aws-us-gov': 'us-gov-west-1'}.get(partition, web.REGIONS[0])
    try:
        info = web.client(profile, 'account', endpoint).get_account_information()
        data.update(created_at=info['AccountCreatedDate'].astimezone(timezone.utc).isoformat(), created_checked_at=stamp())
    except AttributeError:
        data['account_error'] = '请升级 boto3 和 botocore 以支持 GetAccountInformation'
    except (ClientError, BotoCoreError) as exc:
        data['account_error'] = 'account:GetAccountInformation · ' + web.aws_error(exc)
    try:
        data['regions'] = web.client(profile, 'ec2', endpoint).describe_regions(AllRegions=True)['Regions']
    except (ClientError, BotoCoreError) as exc:
        data['regions_error'] = 'ec2:DescribeRegions · ' + web.aws_error(exc)
        data.setdefault('regions', [{'RegionName': r, 'OptInStatus': 'unknown'} for r in web.REGIONS])
    return data


def scan_one(web):
    """One scan thread per monitor process. A lease allows recovery after restart."""
    if web.PAUSE_QUOTA_SCANS:
        return False
    now = time.time()
    with web.db() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('''SELECT * FROM quota_scans WHERE next_at<=? AND lease<=?
                           ORDER BY next_at,region,service LIMIT 1''', (now, now)).fetchone()
        if not row:
            return False
        key = (row['profile'], row['region'], row['service'])
        lease = now + 1800
        c.execute('UPDATE quota_scans SET lease=? WHERE profile=? AND region=? AND service=?', (lease, *key))
    profile, region, service = key
    data = None
    try:
        if profile not in enabled_profiles(web):
            raise HTTPException(409, '账户已禁用')
        data = quota_rows(web, *key) if region else discover(web, profile, json.loads(row['payload']))
        error = ''
    except (ClientError, BotoCoreError, HTTPException) as exc:
        error = exc.detail if isinstance(exc, HTTPException) else web.aws_error(exc)
    with web.db() as c:
        global_rows = []
        if data and 'quotas' in data:
            global_rows = [r for r in data['quotas'] if r['global']]
            data['quotas'] = [r for r in data['quotas'] if not r['global']]
        saved = c.execute('''UPDATE quota_scans SET payload=?,updated_at=?,checked_at=?,error=?,lease=0,next_at=?
                          WHERE profile=? AND region=? AND service=? AND lease=?''',
                          (json.dumps(data) if data is not None else row['payload'], stamp() if data is not None else row['updated_at'],
                           stamp(), error, time.time() + (900 if error else REFRESH_SECONDS), *key, lease))
        if saved.rowcount:
            for quota in global_rows:
                c.execute('INSERT OR REPLACE INTO quota_global VALUES(?,?,?,?)',
                          (profile,service,quota['code'],json.dumps(quota | {'service':service,'checked_region':region})))
        if saved.rowcount and data and not region:
            if not data.get('regions_error'):
                active = [r['RegionName'] for r in data['regions'] if r['OptInStatus']!='not-opted-in']
                c.execute("""DELETE FROM quota_scans WHERE profile=? AND region!=''
                             AND region NOT IN (SELECT value FROM json_each(?))""",(profile,json.dumps(active)))
            for r in data['regions']:
                if r['OptInStatus'] != 'not-opted-in':
                    for code in ('ec2', 'vpc'):
                        c.execute('INSERT OR IGNORE INTO quota_scans(profile,region,service,next_at) VALUES(?,?,?,0)',
                                  (profile, r['RegionName'], code))
    return True


def preflight(web,profile,region):
    with web.db() as c:
        row = c.execute("SELECT payload,updated_at FROM quota_scans WHERE profile=? AND region=? AND service='ec2'",
                        (profile,region)).fetchone()
    if not row:
        return None
    standard = next((q for q in json.loads(row['payload']).get('quotas',[]) if q['code']=='L-1216C47A'),None)
    if standard:
        return {'name':standard['name'],'remaining':standard['remaining'],'unit':standard['unit'],
                'checked_at':row['updated_at'],'stale':stale(row['updated_at'])}
