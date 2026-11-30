from datetime import datetime, timezone
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs

import pytest
from botocore.exceptions import ClientError
from controlplane import billing, metrics, telegram


def group(usage, quantity, amount, unit='GB'):
    return {'Keys':['us-east-1',usage], 'Metrics':{
        'UsageQuantity':{'Unit':unit,'Amount':quantity}, 'UnblendedCost':{'Unit':'USD','Amount':amount}}}


def test_paginated_bill_quote_and_deduplicated_notifications(control):
    web, client, headers, aws = control
    month = datetime.now(timezone.utc).strftime('%Y-%m')
    aws.get_dimension_values.return_value = {'DimensionValues':[{'Value':'Amazon Lightsail'}]}
    usage = 'USE1-DataXfer-Out-Overage-Bytes'
    def bill(**kwargs):
        assert kwargs['Filter']['And'][0]['Dimensions']['Values'] == ['123456789012']
        second = 'NextPageToken' in kwargs
        rows = [group(usage,'5','0.4'),group('USE1-Instance-Hours','2','1','Hrs')] if second else [group(usage,'100','2')]
        date = month + ('-02' if second else '-01')
        return {'ResultsByTime':[{'TimePeriod':{'Start':date},'Estimated':True,'Groups':rows}],
                **({} if second else {'NextPageToken':'more'})}
    aws.get_cost_and_usage.side_effect = bill
    request = {'mode':'quote','category':'overage','allowance':'100','unit_price':'0.10','backfill':True}
    assert client.post('/api/billing/rules?profile=default',headers=headers,json=request).is_success
    for _ in range(3):
        assert client.post('/api/billing/sync?profile=default&month='+month,headers=headers).is_success
        assert billing.sync_one(web)
    page = client.get('/api/billing/transfers?profile=default&month='+month).json()
    assert len(page['report']['items']) == 2
    assert page['report']['items'][0]['category'] == 'overage'
    assert len(page['events']) == 1 and '0.50 USD' in page['events'][0]['message']


def test_channel_write_only_and_test_requires_explicit_post(control,monkeypatch):
    web,client,headers,_ = control
    token = '123456:'+'X'*28
    assert client.post('/api/telegram/channel',headers=headers,json={'token':token,'chat_id':'@testing'}).is_success
    response = client.get('/api/telegram/channel')
    assert response.json()=={'configured':True,'chat_id':'@testing'} and token not in response.text
    with web.db() as c:
        assert token.encode() not in c.execute("SELECT value FROM app_settings WHERE name='telegram_channel'").fetchone()[0]
    def send(request, timeout):
        assert request.get_method()=='POST' and request.full_url.endswith('/sendMessage')
        assert parse_qs(request.data.decode())['chat_id']==['@testing']
        raise HTTPError(request.full_url,429,'Too Many Requests',{},BytesIO(b'{"parameters":{"retry_after":75}}'))
    monkeypatch.setattr(telegram,'urlopen',send)
    limited = client.post('/api/telegram/channel/test',headers=headers)
    assert limited.status_code==502
    assert 'HTTP 429' in limited.json()['detail'] and '75 秒' in limited.json()['detail'] and token not in limited.text


def test_delivery_is_claimed_once_and_retried_after_telegram_delay(control):
    web,_,_,_ = control
    event_id = 'billing/test/2026-11'
    with web.db() as c:
        c.execute('INSERT INTO v2_deliveries(id,message) VALUES(?,?)',(event_id,'超额报价 USD 0.50'))
    attempts = []
    def sender(message):
        attempts.append(message)
        if len(attempts)==1:
            metrics.deliver_pending(web,lambda _: pytest.fail('An in-flight notification was sent again'))
            return telegram.Delivery(False,'Telegram HTTP 429',75)
        return telegram.Delivery(True)

    started = datetime.now(timezone.utc).timestamp()
    metrics.deliver_pending(web,sender)
    metrics.deliver_pending(web,sender)
    assert len(attempts)==1
    with web.db() as c:
        state = c.execute('SELECT attempts,next_at,delivered FROM v2_deliveries WHERE id=?',(event_id,)).fetchone()
        assert state['attempts']==1 and not state['delivered'] and state['next_at']>=started+75
        assert c.execute('SELECT error FROM delivery_feedback WHERE id=?',(event_id,)).fetchone()[0]=='Telegram HTTP 429'
        c.execute('UPDATE v2_deliveries SET next_at=0 WHERE id=?',(event_id,))
    metrics.deliver_pending(web,sender)
    metrics.deliver_pending(web,sender)
    assert len(attempts)==2
    with web.db() as c:
        assert c.execute('SELECT delivered FROM v2_deliveries WHERE id=?',(event_id,)).fetchone()[0]==1


def test_transfer_revisions_keep_last_complete_month_and_do_not_mix_units(control,monkeypatch):
    web,client,h,_ = control
    month = datetime.now(timezone.utc).strftime('%Y-%m')
    params = {'profile':'default','month':month}
    def entry(quantity,unit,amount):
        return dict(quantity=quantity,unit=unit,amount=amount,currency='USD',category='internet',service='Amazon S3',
                    region='us-east-1',usage_type='USE1-DataTransfer-Out-Bytes',estimated=True)
    rows = [entry('100','GB','1.2'),entry('999','Bytes','0'),entry('-2','GB','-0.2')]
    report = {'account_id':'123456789012','partition':'aws','items':rows,'period':{'End':month+'-02'}}
    monkeypatch.setattr(billing,'collect',lambda *args: report)
    rule = {'mode':'quote','category':'internet','unit':'GB','unit_price':'.25','allowance':'100','backfill':False}
    assert client.post('/api/billing/rules',params={'profile':'default'},headers=h,json=rule).is_success
    billing.sync_one(web)
    assert not client.get('/api/billing/transfers',params=params).json()['events']
    rows.append(entry('6','GB','0.4'))
    client.post('/api/billing/sync',params=params,headers=h)
    billing.sync_one(web)
    result = client.get('/api/billing/transfers',params=params).json()
    assert len(result['events'])==1 and '1.00 USD' in result['events'][0]['message']
    def denied(*args):
        raise ClientError({'Error':{'Code':'AccessDeniedException'}},'GetCostAndUsage')
    monkeypatch.setattr(billing,'collect',denied)
    client.post('/api/billing/sync',params=params,headers=h)
    billing.sync_one(web)
    revised = client.get('/api/billing/transfers',params=params).json()
    assert revised['report']==result['report'] and 'AccessDeniedException' in revised['error']


def test_cur_is_scoped_and_replaces_upload_without_affecting_totals(control):
    _,client,h,_=control
    p={'profile':'default','month':'2025-01'}
    content=('lineItem/UsageAccountId,lineItem/UsageStartDate,lineItem/UsageType,lineItem/UnblendedCost,'
             'lineItem/UsageAmount,lineItem/ProductCode,lineItem/CurrencyCode,lineItem/ResourceId\n'
             '123456789012,2025-01-01,USE1-DataTransfer-Out-Bytes,0.20,2,AmazonEC2,USD,i-test\n'
             '123456789012,2025-02-01,USE1-DataTransfer-Out-Bytes,1,10,AmazonEC2,USD,i-test\n'
             '000000000000,2025-01-01,USE1-DataTransfer-Out-Bytes,9,90,AmazonEC2,USD,i-other\n')
    for _ in range(2):
        assert client.post('/api/billing/cur',params=p,headers=h,files={'file':('test.csv',content)}).json()=={'items':1}
    assert len(client.get('/api/billing/cur',params=p).json()['items'])==1
    assert client.get('/api/billing/transfers',params=p).json()['report'] is None
