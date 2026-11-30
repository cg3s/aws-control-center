"""Daily transfer charges and monthly quotes, scoped to a linked account."""
import calendar
import csv
import io
import json
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from botocore.exceptions import ClientError, BotoCoreError
from fastapi import HTTPException, UploadFile
from pydantic import Field

from .models import Strict
from .resources import identity, enabled_profiles
from .store import stamp


class BillingRule(Strict):
    mode: Literal['charge', 'quote']
    category: Literal['internet', 'regional', 'interregion', 'overage', 'unclassified', 'all'] = 'overage'
    service: str = Field(default='', max_length=180)
    region: str = Field(default='', max_length=60)
    usage_type: str = Field(default='', max_length=256)
    allowance: Decimal = Field(default=Decimal(0), ge=0, max_digits=24, decimal_places=10)
    unit_price: Decimal = Field(default=Decimal(0), ge=0, max_digits=24, decimal_places=10)
    amount_threshold: Decimal = Field(default=Decimal(0), ge=0, max_digits=24, decimal_places=10)
    unit: str = Field(default='GB', min_length=1, max_length=32)
    currency: str = Field(default='USD', pattern='^[A-Z]{3}$')
    backfill: bool = False
    repeat_after_hours: int = Field(default=0,ge=0,le=744)
    enabled: bool = True


def month_bounds(month, today):
    try:
        first = date.fromisoformat(month + '-01')
    except ValueError:
        raise HTTPException(400, '账期格式应为 YYYY-MM')
    if first > today:
        raise HTTPException(400, '请选择当前或历史账期')
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    return {'Start': first.isoformat(), 'End': (min(today, last) + timedelta(days=1)).isoformat()}


def classify(service, usage):
    name = usage.lower()
    if not any(s in name for s in ('datatransfer', 'dataxfer', 'aws-out-bytes', 'aws-in-bytes')):
        return None
    if 'lightsail' in service.lower() and ('overage' in name or 'excess' in name):
        return 'overage'
    if 'datatransfer-regional' in name or 'datatransfer-xaz-' in name:
        return 'regional'
    if 'aws-out-bytes' in name or 'aws-in-bytes' in name:
        return 'interregion'
    if 'datatransfer-out-' in name or ('lightsail' in service.lower() and 'totaldataxfer-out-' in name):
        return 'internet'
    return 'unclassified'


def each_page(method, **params):
    while True:
        data = method(**params)
        yield data
        token = data.get('NextPageToken')
        if not token:
            break
        params['NextPageToken'] = token


def collect(web, profile, month):
    account, partition = identity(web, profile)
    api = web.client(profile, 'ce', 'us-east-1')
    period = month_bounds(month, datetime.now(timezone.utc).date())
    scope = {'Dimensions': {'Key': 'LINKED_ACCOUNT', 'Values': [account]}}
    services = {s['Value'] for page in each_page(api.get_dimension_values, TimePeriod=period, Dimension='SERVICE', Filter=scope)
                for s in page['DimensionValues']}
    entries = []
    for service in sorted(services):
        filters = {'And': [scope, {'Dimensions': {'Key': 'SERVICE', 'Values': [service]}}]}
        for page in each_page(api.get_cost_and_usage, TimePeriod=period, Filter=filters, Granularity='DAILY',
                              GroupBy=[{'Type': 'DIMENSION', 'Key': key} for key in ('REGION','USAGE_TYPE')],
                              Metrics=['UnblendedCost','UsageQuantity']):
            for day in page['ResultsByTime']:
                for group in day['Groups']:
                    region, usage = group['Keys']
                    category = classify(service, usage)
                    if not category:
                        continue
                    cost, qty = (group['Metrics'][k] for k in ('UnblendedCost','UsageQuantity'))
                    entries.append({'date': day['TimePeriod']['Start'], 'estimated': day.get('Estimated', False),
                                    'service': service, 'region': region, 'usage_type': usage, 'category': category,
                                    'amount': cost['Amount'], 'currency': cost['Unit'], 'quantity': qty['Amount'], 'unit': qty['Unit']})
    return {'account_id': account, 'partition': partition, 'period': period, 'classification_version': 1, 'items': entries}


def evaluate(c, profile, month, report):
    for saved in c.execute('''SELECT r.*,s.month AS start_month FROM billing_rules r
                            LEFT JOIN billing_rule_start s ON s.id=r.id WHERE profile=?''', (profile,)).fetchall():
        rule = BillingRule.model_validate_json(saved['payload'])
        if not rule.enabled:
            continue
        matches = [r for r in report['items'] if (rule.category == 'all' or r['category'] == rule.category)
                   and (not rule.region or r['region'] == rule.region) and (not rule.service or r['service'] == rule.service)
                   and (not rule.usage_type or rule.usage_type == r['usage_type'])]
        if rule.mode == 'quote':
            # Lightsail's TotalDataXfer rows already include its overage subset.
            if rule.category == 'all' and not rule.usage_type:
                matches = [r for r in matches if r['category'] != 'overage']
            quantity = sum((Decimal(r['quantity']) for r in matches if r['unit'] == rule.unit), Decimal(0))
            excess = max(Decimal(0), quantity-rule.allowance)
            amount = excess*rule.unit_price
            hit = excess > 0
            detail = f'超出 {excess} {rule.unit}，单价 {rule.unit_price}，自定义报价 {amount} {rule.currency}'
        else:
            matches = [r for r in matches if r['currency'] == rule.currency]
            amount = sum((Decimal(r['amount']) for r in matches), Decimal(0))
            hit = amount > 0 and amount >= rule.amount_threshold
            quantities = {}
            for r in matches:
                quantities[r['unit']] = quantities.get(r['unit'], Decimal(0)) + Decimal(r['quantity'])
            units = '、'.join(f'{v} {k}' for k,v in sorted(quantities.items()))
            detail = f'账单累计 {amount} {rule.currency}，阈值 {rule.amount_threshold}，用量 {units}'
        previous = c.execute('SELECT hit FROM billing_state WHERE rule_id=? AND month=?', (saved['id'],month)).fetchone()
        c.execute('INSERT OR REPLACE INTO billing_state VALUES(?,?,?)',(saved['id'],month,int(hit)))
        newly_crossed = previous is not None and not previous['hit'] and (not saved['start_month'] or month>=saved['start_month'])
        future_month = saved['start_month'] and month > saved['start_month']
        if hit and (newly_crossed or rule.backfill or future_month):
            event = 'billing/' + saved['id'] + '/' + month
            message = (f"AWS 流量提醒 · {month}\n{profile} · {report['account_id']} · {rule.region or '全部区域'}"
                       f"\n{rule.service or '全部服务'} · {rule.category}\n{detail}\n账单区间截止（不含）{report['period']['End']}")
            if previous is not None and previous['hit']:
                continue
            last = c.execute('SELECT sent_at,sequence FROM billing_alerts WHERE rule_id=? AND month=?',(saved['id'],month)).fetchone()
            if last and (not rule.repeat_after_hours or time.time()-last['sent_at']<rule.repeat_after_hours*3600):
                continue
            sequence = last['sequence']+1 if last else 1
            if sequence>1:
                event += '/'+str(sequence)
            types = ', '.join(sorted({r['usage_type'] for r in matches}))
            message += '\n' + ('AWS 预估' if any(r['estimated'] for r in matches) else '已报告') + ' · ' + types[:400]
            c.execute('INSERT OR IGNORE INTO v2_deliveries(id,message) VALUES(?,?)', (event,message))
            c.execute('INSERT OR REPLACE INTO billing_alerts VALUES(?,?,?,?)',(saved['id'],month,time.time(),sequence))


def sync_one(web):
    if web.PAUSE_BILLING_SYNC:
        return False
    now = time.time()
    with web.db() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT * FROM billing_reports WHERE next_at<=? AND lease<=? ORDER BY next_at LIMIT 1',(now,now)).fetchone()
        if not row:
            return False
        profile, month = row['profile'], row['month']
        lease = now + 3600
        c.execute('UPDATE billing_reports SET lease=? WHERE profile=? AND month=?',(lease,profile,month))
    try:
        if profile not in enabled_profiles(web):
            raise HTTPException(409,'账户未启用')
        report = collect(web, profile, month)
        error = ''
    except (BotoCoreError,ClientError,HTTPException) as exc:
        report = None
        error = exc.detail if isinstance(exc, HTTPException) else web.aws_error(exc)
    today = datetime.now(timezone.utc).date()
    recent = month >= (today.replace(day=1)-timedelta(days=1)).strftime('%Y-%m')
    with web.db() as c:
        changed = c.execute('''UPDATE billing_reports SET lease=0,next_at=?,payload=?,updated_at=?,error=?
                               WHERE profile=? AND month=? AND lease=?''',
                            (time.time()+(3600 if error else 21600 if recent else 31536000),
                             json.dumps(report) if report else row['payload'], stamp() if report else row['updated_at'],
                             error,profile,month,lease))
        if report and changed.rowcount:
            evaluate(c, profile, month, report)
    return True


def queue(c, profile, month):
    c.execute('''INSERT INTO billing_reports(profile,month,next_at) VALUES(?,?,0)
                 ON CONFLICT(profile,month) DO UPDATE SET next_at=0''', (profile,month))


def register(router, web):
    def check(profile, month):
        if profile not in enabled_profiles(web):
            raise HTTPException(400,'请选择已启用的账户')
        month_bounds(month, datetime.now(timezone.utc).date())

    @router.get('/billing/transfers')
    def details(profile: str, month: str):
        check(profile,month)
        with web.db() as c:
            row = c.execute('SELECT * FROM billing_reports WHERE profile=? AND month=?',(profile,month)).fetchone()
            rules = c.execute('SELECT id,payload FROM billing_rules WHERE profile=? ORDER BY rowid DESC',(profile,)).fetchall()
            events = c.execute('''SELECT d.id,d.message,d.delivered,d.attempts,f.error FROM v2_deliveries d JOIN billing_rules r
                                  ON (d.id='billing/'||r.id||'/'||? OR d.id LIKE 'billing/'||r.id||'/'||?||'/%') LEFT JOIN delivery_feedback f ON f.id=d.id
                                  WHERE r.profile=? ORDER BY d.rowid DESC''',(month,month,profile)).fetchall()
        return {'report': json.loads(row['payload']) if row else None, 'updated_at': row['updated_at'] if row else None,
                'pending': bool(row and row['next_at'] <= time.time()), 'error': row['error'] if row else '',
                'rules': [dict(id=r['id'], **json.loads(r['payload'])) for r in rules], 'events': [dict(e) for e in events]}

    @router.post('/billing/sync')
    def sync(profile: str, month: str):
        if web.PAUSE_BILLING_SYNC:
            raise HTTPException(503,'账单同步已暂停，可查看上次同步结果')
        check(profile,month)
        with web.db() as c:
            queue(c, profile, month)
        return {'queued': True}

    @router.post('/billing/cur')
    def import_cur(profile: str, month: str, file: UploadFile):
        check(profile,month)
        account,partition = identity(web,profile)
        raw = file.file.read(12*1024*1024+1)
        if len(raw)>12*1024*1024:
            raise HTTPException(413,'请按账期和成员账户拆分 CSV，每份上限 12 MiB')
        try:
            reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'),newline=''),strict=True)
            required = {'lineItem/UsageAccountId','lineItem/UsageStartDate','lineItem/UsageType','lineItem/UnblendedCost',
                        'lineItem/UsageAmount','lineItem/ProductCode','lineItem/CurrencyCode'}
            if not required.issubset(reader.fieldnames or []):
                raise HTTPException(400,'缺少标准 AWS CUR CSV 的用量、费用或账户列')
            rows = []
            for r in reader:
                if r['lineItem/UsageAccountId']!=account or not r['lineItem/UsageStartDate'].startswith(month+'-'):
                    continue
                service,usage = r['lineItem/ProductCode'],r['lineItem/UsageType']
                category = classify(service,usage)
                if category:
                    amounts = [Decimal(r[k]) for k in ('lineItem/UsageAmount','lineItem/UnblendedCost')]
                    if not all(d.is_finite() for d in amounts):
                        raise ValueError()
                    rows.append({'date':r['lineItem/UsageStartDate'],'usage_type':usage,'category':category,
                                 'quantity':str(amounts[0]),'amount':str(amounts[1]),'currency':r['lineItem/CurrencyCode'],
                                 'unit':r.get('pricing/unit'),'rate':r.get('lineItem/UnblendedRate'),
                                 'resource':r.get('lineItem/ResourceId'),'source':r.get('product/fromLocation'),
                                 'destination':r.get('product/toLocation'),'region':r.get('product/regionCode'),'service':service})
        except (UnicodeError,csv.Error,ValueError,ArithmeticError,TypeError):
            raise HTTPException(400,'CSV 编码、列或费用数据无效') from None
        with web.db() as c:
            c.execute('INSERT OR REPLACE INTO cur_details VALUES(?,?,?,?,?,?)',
                      (profile,month,account,partition,stamp(),json.dumps(rows)))
        return {'items':len(rows)}

    @router.get('/billing/cur')
    def cur_details(profile:str,month:str):
        check(profile,month)
        with web.db() as c:
            row = c.execute('SELECT updated_at,payload FROM cur_details WHERE profile=? AND month=?',(profile,month)).fetchone()
        return {'items':json.loads(row['payload']) if row else [],'updated_at':row['updated_at'] if row else None}

    @router.post('/billing/rules')
    def save_rule(profile: str, rule: BillingRule):
        month = datetime.now(timezone.utc).strftime('%Y-%m')
        check(profile,month)
        identifier = str(uuid4())
        with web.db() as c:
            c.execute('INSERT INTO billing_rules VALUES(?,?,?)',(identifier,profile,rule.model_dump_json()))
            c.execute('INSERT INTO billing_rule_start VALUES(?,?)',(identifier,month))
            queue(c,profile,month)
        return {'id':identifier}

    @router.post('/billing/rules/{identifier}/enabled')
    def toggle_rule(identifier: str, profile: str, enabled: bool):
        with web.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT payload FROM billing_rules WHERE id=? AND profile=?',(identifier,profile)).fetchone()
            if not row:
                raise HTTPException(404,'找不到报价规则')
            rule = BillingRule.model_validate_json(row[0])
            rule.enabled = enabled
            c.execute('UPDATE billing_rules SET payload=? WHERE id=?',(rule.model_dump_json(),identifier))
        return {'enabled': enabled}
