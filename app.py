"""AWS Control Center: self-hosted single-admin API."""
import json
import ipaddress
import socket
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.session import get_session
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from controlplane.store import ClosingConnection, enable_wal
from controlplane.resources import enabled_profiles, scan_region_key, scan_regions

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv('DATA_DIR', str(ROOT / 'data')))
LIVE_TEST = os.getenv('AWSCC_LIVE_TEST', '').lower() == 'true'
PAUSE_QUOTA_SCANS = os.getenv('AWSCC_PAUSE_QUOTA_SCANS', '').lower() == 'true'
PAUSE_BILLING_SYNC = os.getenv('AWSCC_PAUSE_BILLING_SYNC', '').lower() == 'true'
PAUSE_INSTANCE_CREATION = os.getenv('AWSCC_PAUSE_INSTANCE_CREATION', '').lower() == 'true'
if LIVE_TEST:
    DATA_DIR = DATA_DIR / 'live-test'
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / 'control.db'
PASSWORD = os.getenv('APP_PASSWORD', '')
if len(PASSWORD) < 16 or PASSWORD == 'CHANGE_ME_TO_A_LONG_RANDOM_PASSWORD':
    raise RuntimeError('APP_PASSWORD must be set to a strong password of at least 16 characters')
COOKIE_SECURE = os.getenv('COOKIE_SECURE', 'true').lower() == 'true'
DEFAULT_REGIONS = (
    'us-east-1', 'us-east-2', 'us-west-1', 'us-west-2', 'ca-central-1', 'sa-east-1',
    'eu-west-1', 'eu-west-2', 'eu-west-3', 'eu-central-1', 'eu-north-1',
    'ap-northeast-1', 'ap-northeast-2', 'ap-northeast-3', 'ap-south-1', 'ap-southeast-1', 'ap-southeast-2',
)
region_setting = os.getenv('AWS_REGIONS', 'auto').strip()
AUTO_REGIONS = region_setting.lower() == 'auto'
REGIONS = list(DEFAULT_REGIONS) if AUTO_REGIONS else list(dict.fromkeys(
    x.strip() for x in region_setting.split(',') if x.strip()))
if not REGIONS:
    raise RuntimeError('AWS_REGIONS must not be empty')
TTL = 8 * 3600
AWS_CONFIG = Config(connect_timeout=5, read_timeout=18, retries={'max_attempts': 2, 'mode': 'standard'})
logger = logging.getLogger('awscc')
logging.basicConfig(level=logging.INFO)
app = FastAPI(title='AWS Control Center', docs_url=None, redoc_url=None)


@app.exception_handler(RequestValidationError)
async def safe_validation_error(request: Request, exc: RequestValidationError):
    if request.url.path.startswith(('/api/key-accounts', '/api/telegram/channel')):
        return JSONResponse(status_code=422, content={'detail': 'Invalid AWS credential form fields'})
    if request.url.path.startswith('/api/tasks') or request.url.path.startswith('/api/configurations'):
        return JSONResponse(status_code=422, content={'detail': 'Invalid request fields; check configuration and task inputs'})
    return JSONResponse(status_code=422, content={'detail': exc.errors()})


def db():
    c = sqlite3.connect(DB_PATH, timeout=10, factory=ClosingConnection)
    c.row_factory = sqlite3.Row
    return c


def initialize_db():
    with db() as c:
        enable_wal(c)
        c.execute('CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, expiry INTEGER NOT NULL)')
        c.execute('CREATE TABLE IF NOT EXISTS attempts (ip TEXT PRIMARY KEY, count INTEGER NOT NULL, window_start INTEGER NOT NULL, locked_until INTEGER NOT NULL)')
        c.execute('''CREATE TABLE IF NOT EXISTS audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, ip TEXT NOT NULL,
            category TEXT NOT NULL, profile TEXT, region TEXT, service TEXT, resource TEXT,
            operation TEXT, result TEXT NOT NULL, detail TEXT NOT NULL)''')
        c.execute('CREATE INDEX IF NOT EXISTS audit_created ON audit(id DESC)')
        c.execute('''CREATE TABLE IF NOT EXISTS monitors (
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL, region TEXT NOT NULL,
            instance TEXT NOT NULL, threshold_gib REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            last_alert_at TEXT, created_at TEXT NOT NULL,
            UNIQUE(profile,region,instance))''')
        c.execute('''CREATE TABLE IF NOT EXISTS monitor_samples (
            monitor_id INTEGER NOT NULL, measured_at TEXT NOT NULL, inbound INTEGER NOT NULL,
            outbound INTEGER NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(monitor_id, measured_at))''')
        c.execute('CREATE INDEX IF NOT EXISTS samples_recent ON monitor_samples(measured_at DESC)')
        c.execute('''CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, monitor_id INTEGER NOT NULL,
            created_at TEXT NOT NULL, level TEXT NOT NULL, detail TEXT NOT NULL,
            delivered INTEGER NOT NULL DEFAULT 0)''')
        c.execute('''CREATE TABLE IF NOT EXISTS ip_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT, checked_at TEXT NOT NULL,
            profile TEXT NOT NULL, region TEXT NOT NULL, instance TEXT NOT NULL,
            address TEXT NOT NULL, port INTEGER NOT NULL, reachable INTEGER NOT NULL,
            latency_ms INTEGER NOT NULL, error TEXT NOT NULL)''')
        c.execute('CREATE INDEX IF NOT EXISTS ip_checks_recent ON ip_checks(id DESC)')
        c.execute('''CREATE TABLE IF NOT EXISTS key_accounts (
            alias TEXT PRIMARY KEY, access_key_id TEXT NOT NULL, secret_encrypted BLOB NOT NULL,
            aws_account_id TEXT NOT NULL, arn TEXT NOT NULL, created_at TEXT NOT NULL)''')
        c.execute('CREATE TABLE IF NOT EXISTS key_verified(alias TEXT PRIMARY KEY, verified_at TEXT NOT NULL)')
        c.execute('''CREATE TABLE IF NOT EXISTS app_settings (
            name TEXT PRIMARY KEY, value TEXT NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS accounts (
            alias TEXT PRIMARY KEY, source_profile TEXT NOT NULL, role_arn TEXT NOT NULL,
            external_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)''')


initialize_db()


def audit(ip, category, *, profile='', region='', service='', resource='', operation='', result='ok', detail=''):
    with db() as c:
        c.execute('''INSERT INTO audit(created_at,ip,category,profile,region,service,resource,operation,result,detail)
        VALUES(?,?,?,?,?,?,?,?,?,?)''', (datetime.now(timezone.utc).isoformat(timespec='seconds'), ip[:128], category,
         profile, region, service, resource[:200], operation, result, detail[:400]))


def digest(token):
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()


def ip_of(request: Request):
    # Never trust X-Forwarded-For from an unauthenticated client.
    return request.client.host if request.client else 'unknown'


def auth(request: Request):
    token = request.cookies.get('awscc_session', '')
    if not token:
        raise HTTPException(401, 'Login required')
    with db() as c:
        record = c.execute('SELECT csrf, expiry FROM sessions WHERE token_hash=?', (digest(token),)).fetchone()
    if not record or record['expiry'] < int(time.time()):
        raise HTTPException(401, 'Session expired')
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        header = request.headers.get('x-awscc-csrf', '')
        if not header or not secrets.compare_digest(header, record['csrf']):
            raise HTTPException(403, 'CSRF token missing or invalid')
    return True


def base_profiles():
    if LIVE_TEST:
        return []
    return list(boto3.Session().available_profiles)


def accounts():
    with db() as c:
        return [dict(r) for r in c.execute('SELECT * FROM accounts ORDER BY alias').fetchall()]


def vault_key():
    # Shared encrypted key used by all API and Worker processes.
    supplied = os.getenv('AWSCC_TEST_ENCRYPTION_KEY' if LIVE_TEST else 'AWSCC_ENCRYPTION_KEY', '').strip()
    if supplied:
        return supplied.encode('ascii')
    key_path = DATA_DIR / 'credential.key'
    # Exclusive create prevents competing workers from replacing an existing key.
    try:
        fd = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, 'wb') as out:
            out.write(Fernet.generate_key())
            out.flush()
            os.fsync(out.fileno())
    return key_path.read_bytes().strip()


def vault():
    try:
        return Fernet(vault_key())
    except (ValueError, InvalidToken) as exc:
        raise RuntimeError('AWSCC_ENCRYPTION_KEY or credential.key is invalid') from exc


def saved_keys():
    with db() as c:
        return [dict(x) for x in c.execute('''SELECT alias,access_key_id,aws_account_id,arn,created_at,
                                          (SELECT verified_at FROM key_verified v WHERE v.alias=key_accounts.alias) AS verified_at
                                          FROM key_accounts ORDER BY alias''').fetchall()]


def active_profile(profiles: list[str] | None = None):
    with db() as c:
        row = c.execute("SELECT value FROM app_settings WHERE name='active_profile'").fetchone()
    if row is None:
        return None
    if profiles is None:
        profiles = enabled_profiles(sys.modules[__name__])
    return row['value'] if row['value'] != 'all' and row['value'] in profiles else None


def require_selected_profile(profile: str | None):
    selected = profile if profile is not None else active_profile()
    if selected is None:
        raise HTTPException(400, 'Select or activate an AWS account first')
    return selected


def available_profiles():
    return list(dict.fromkeys(base_profiles() + [x['alias'] for x in accounts()] +
                              [x['alias'] for x in saved_keys()]))


def valid_profile(profile):
    if profile in base_profiles():
        return ('base', profile)
    stored = next((a for a in saved_keys() if a['alias'] == profile), None)
    if stored is not None:
        return ('key', stored)
    entry = next((a for a in accounts() if a['alias'] == profile), None)
    if entry is None:
        raise HTTPException(400, 'Unknown account/profile')
    return ('role', entry)


def aws_session(profile):
    kind, item = valid_profile(profile)
    if kind == 'base':
        return boto3.Session(profile_name=item)
    if kind == 'key':
        with db() as c:
            row = c.execute('SELECT access_key_id,secret_encrypted FROM key_accounts WHERE alias=?', (profile,)).fetchone()
        if not row:
            raise HTTPException(404, 'Credential entry not found')
        try:
            secret = vault().decrypt(row['secret_encrypted']).decode('utf-8')
        except InvalidToken:
            raise HTTPException(503, 'Credential decryption failed; check encryption key')
        return boto3.Session(aws_access_key_id=row['access_key_id'],
                             aws_secret_access_key=secret)
    source = item['source_profile']
    if source not in base_profiles() + [x['alias'] for x in saved_keys()]:
        raise HTTPException(400, 'Configured source profile no longer exists')
    original = aws_session(source)
    args = {'RoleArn': item['role_arn'], 'RoleSessionName': 'AWSControlCenter'}
    if item['external_id']:
        args['ExternalId'] = item['external_id']
    result = original.client('sts', config=AWS_CONFIG).assume_role(**args)['Credentials']
    return boto3.Session(aws_access_key_id=result['AccessKeyId'], aws_secret_access_key=result['SecretAccessKey'],
                         aws_session_token=result['SessionToken'])


def client(profile, service, region):
    return aws_session(profile).client(service, region_name=region, config=AWS_CONFIG)


@lru_cache(maxsize=1)
def lightsail_regions():
    return frozenset(get_session().get_available_regions('lightsail'))


def regional_options(profile=None):
    regions = REGIONS
    if AUTO_REGIONS and profile:
        with db() as c:
            row = c.execute("SELECT payload FROM quota_scans WHERE profile=? AND region='' AND service=''",
                            (profile,)).fetchone()
        discovery = json.loads(row['payload']) if row else {}
        known = sorted({r['RegionName'] for r in discovery.get('regions', [])
                        if r.get('OptInStatus') in ('opted-in', 'opt-in-not-required')})
        if known or ('regions' in discovery and not discovery.get('regions_error')):
            regions = known
    return {'ec2': regions, 'lightsail': [region for region in regions if region in lightsail_regions()]}


def check_region(region, profile=None, service='ec2'):
    if region not in regional_options(profile).get(service, []):
        raise HTTPException(400, f'区域 {region} 未启用或不支持 {service}')


def aws_error(exc):
    if isinstance(exc, ClientError):
        return exc.response.get('Error', {}).get('Code', 'AWS API failure') + ': AWS request failed (permissions, service or region)'
    return type(exc).__name__ + ': AWS request failed'


def sts_error(exc, region):
    code = exc.response.get('Error',{}).get('Code','ClientError') if isinstance(exc,ClientError) else type(exc).__name__
    if code in ('EndpointConnectionError','ConnectTimeoutError','ReadTimeoutError','ProxyConnectionError','SSLError'):
        return 502, f'控制台服务器连接 AWS STS 失败（{region} · {code}）。请检查服务进程的出站 HTTPS、代理及证书。'
    if code in ('InvalidClientTokenId','UnrecognizedClientException','ExpiredToken','ExpiredTokenException'):
        return 400, f'AWS STS 拒绝此凭据（{code}）。请核对 Access Key 状态，临时凭据还需 Session Token。'
    if code in ('SignatureDoesNotMatch','InvalidSignatureException','RequestExpired','SignatureExpired'):
        return 400, f'AWS STS 签名校验失败（{code}）。请核对 Secret Access Key 和服务器时间。'
    return 400, f'AWS STS 验证失败（{region} · {code}）'


class Login(BaseModel):
    password: str


class RoleAccount(BaseModel):
    alias: str = Field(min_length=2, max_length=40)
    source_profile: str
    role_arn: str
    external_id: str = Field(default='', max_length=200)


class KeyAccountIn(BaseModel):
    alias: str = Field(min_length=2, max_length=40)
    access_key_id: str = Field(min_length=16, max_length=128)
    secret_access_key: str = Field(min_length=20, max_length=256)
    expected_account_id: str | None = Field(default=None, pattern=r'^[0-9]{12}$')


class ActivateAccountIn(BaseModel):
    alias: str = Field(min_length=1, max_length=80)


class StaticIpAction(BaseModel):
    profile: str = Field(min_length=1, max_length=80)
    region: str
    name: str = Field(min_length=1, max_length=200)
    action: str
    instance: str = Field(default='', max_length=200)
    confirm: str = Field(default='', max_length=200)


class IpCheck(BaseModel):
    profile: str
    region: str
    instance: str = Field(min_length=1, max_length=200)
    port: int


@app.get('/')
def home():
    modern = ROOT / 'static' / 'app' / 'index.html'
    if not modern.is_file():
        return JSONResponse(status_code=503, content={'detail': 'Build the frontend before starting the control center'})
    return FileResponse(modern, headers={'Cache-Control': 'no-store'})


@app.get('/assets/{filename}')
def modern_asset(filename: str):
    # Only serve hashed build products from the fixed directory, never arbitrary paths.
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+\.(?:js|css|svg|png)', filename):
        raise HTTPException(404, 'Not found')
    target = ROOT / 'static' / 'app' / 'assets' / filename
    if not target.is_file():
        raise HTTPException(404, 'Not found')
    return FileResponse(target)


@app.post('/api/login')
def login(data: Login, request: Request, response: Response):
    ip = ip_of(request)
    now = int(time.time())
    with db() as c:
        old = c.execute('SELECT * FROM attempts WHERE ip=?', (ip,)).fetchone()
        if old and old['locked_until'] > now:
            raise HTTPException(429, 'Too many attempts. Try again later')
        if not secrets.compare_digest(data.password.encode(), PASSWORD.encode()):
            count = 1 if not old or now - old['window_start'] > 900 else old['count'] + 1
            start = now if count == 1 else old['window_start']
            locked = now + 900 if count >= 5 else 0
            c.execute('INSERT OR REPLACE INTO attempts VALUES(?,?,?,?)', (ip, count, start, locked))
            c.commit()  # HTTPException otherwise rolls back the failed-attempt counter.
            raise HTTPException(401, 'Invalid password')
        c.execute('DELETE FROM attempts WHERE ip=?', (ip,))
        c.execute('DELETE FROM sessions WHERE expiry<?', (now,))
        token, csrf = secrets.token_urlsafe(36), secrets.token_urlsafe(32)
        c.execute('INSERT INTO sessions VALUES(?,?,?)', (digest(token), csrf, now + TTL))
    response.set_cookie('awscc_session', token, max_age=TTL, httponly=True, secure=COOKIE_SECURE, samesite='strict', path='/')
    audit(ip, 'login', detail='Login accepted')
    return {'ok': True, 'csrf': csrf}


@app.get('/api/session', dependencies=[Depends(auth)])
def session(request: Request):
    with db() as c:
        row = c.execute('SELECT csrf FROM sessions WHERE token_hash=?', (digest(request.cookies['awscc_session']),)).fetchone()
    return {'csrf': row['csrf']}


@app.post('/api/logout', dependencies=[Depends(auth)])
def logout(request: Request, response: Response):
    with db() as c:
        c.execute('DELETE FROM sessions WHERE token_hash=?', (digest(request.cookies['awscc_session']),))
    response.delete_cookie('awscc_session', path='/')
    return {'ok': True}


@app.get('/api/config', dependencies=[Depends(auth)])
def config():
    profiles = available_profiles()
    enabled = enabled_profiles(sys.modules[__name__], profiles)
    profile = active_profile(enabled)
    regions = regional_options(profile)
    return {'profiles': profiles, 'enabled_profiles': enabled, 'active_profile': profile,
            'regions': regions['ec2'], 'regions_by_service': regions, 'live_test': LIVE_TEST}


@app.get('/api/accounts', dependencies=[Depends(auth)])
def list_accounts():
    return {'items': [{'alias': x['alias'], 'source_profile': x['source_profile'], 'role_arn': x['role_arn']} for x in accounts()]}


@app.post('/api/accounts', dependencies=[Depends(auth)])
def create_account(item: RoleAccount, request: Request):
    if item.alias == 'all' or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]{1,39}', item.alias):
        raise HTTPException(400, 'Invalid alias')
    if item.alias in available_profiles():
        raise HTTPException(409, 'Alias conflicts with an AWS profile')
    if item.source_profile not in base_profiles() + [x['alias'] for x in saved_keys()]:
        raise HTTPException(400, 'Source profile must exist')
    if not re.fullmatch(r'arn:aws[a-zA-Z-]*:iam::\d{12}:role/[\w+=,.@/-]+', item.role_arn):
        raise HTTPException(400, 'Invalid IAM role ARN')
    try:
        with db() as c:
            c.execute('INSERT INTO accounts VALUES(?,?,?,?,?)', (item.alias, item.source_profile,
                      item.role_arn, item.external_id, datetime.now(timezone.utc).isoformat()))
    except sqlite3.IntegrityError:
        raise HTTPException(409, 'Account alias already exists')
    audit(ip_of(request), 'account', profile=item.alias, operation='create')
    return {'ok': True}


@app.delete('/api/accounts/{alias}', dependencies=[Depends(auth)])
def remove_account(alias: str, request: Request):
    check_account_dependencies(alias)
    with db() as c:
        count = c.execute('DELETE FROM accounts WHERE alias=?', (alias,)).rowcount
        if count:
            forget_account_reports(c, alias)
            c.execute("DELETE FROM app_settings WHERE name='active_profile' AND value=?", (alias,))
    if not count:
        raise HTTPException(404, 'Account not found')
    audit(ip_of(request), 'account', profile=alias, operation='delete')
    return {'ok': True}


@app.get('/api/key-accounts', dependencies=[Depends(auth)])
def list_key_accounts():
    # Deliberately never expose full keys or encrypted secrets.
    return {'items': [{**{k: x[k] for k in ('alias','aws_account_id','arn','created_at','verified_at')},
                      'access_key_tail': x['access_key_id'][-4:]} for x in saved_keys()],
            'active_profile': active_profile()}


@app.post('/api/key-accounts', dependencies=[Depends(auth)])
def create_key_account(item: KeyAccountIn, request: Request):
    if item.alias == 'all' or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{1,39}', item.alias):
        raise HTTPException(400, 'Invalid account alias')
    if item.alias in available_profiles():
        raise HTTPException(409, 'Account alias already exists')
    identity = validate_credentials(item, request)
    return save_new_credentials(item, identity, request)


def validate_credentials(item, request):
    if not re.fullmatch(r'[A-Z0-9]{16,128}', item.access_key_id):
        raise HTTPException(400, 'Invalid Access Key ID format')
    # Validate keys with AWS STS before saving them; only mask errors to avoid leakage.
    try:
        identity = boto3.Session(aws_access_key_id=item.access_key_id,
                                 aws_secret_access_key=item.secret_access_key).client(
                                     'sts', region_name=REGIONS[0], config=AWS_CONFIG).get_caller_identity()
    except (ClientError, BotoCoreError, OSError) as exc:
        audit(ip_of(request), 'credential', profile=item.alias, operation='create', result='failed',
              detail=aws_error(exc))
        status,detail = sts_error(exc,REGIONS[0])
        raise HTTPException(status, detail) from None
    if item.expected_account_id and item.expected_account_id != identity['Account']:
        raise HTTPException(409, 'AWS 账户 ID 与预期不一致')
    return identity


def save_new_credentials(item, identity, request):
    encrypted = vault().encrypt(item.secret_access_key.encode('utf-8'))
    try:
        with db() as c:
            c.execute('''INSERT INTO key_accounts(alias,access_key_id,secret_encrypted,aws_account_id,arn,created_at)
                         VALUES(?,?,?,?,?,?)''', (item.alias,item.access_key_id,encrypted,
                          identity['Account'],identity['Arn'],datetime.now(timezone.utc).isoformat()))
            c.execute('INSERT INTO key_verified SELECT alias,created_at FROM key_accounts WHERE alias=?', (item.alias,))
            from controlplane.quotas import enqueue
            enqueue(c, item.alias)
    except sqlite3.IntegrityError:
        raise HTTPException(409, 'Account alias already exists')
    audit(ip_of(request), 'credential', profile=item.alias, operation='create',
          detail='Saved encrypted key; STS verified account '+identity['Account'])
    return {'ok':True, 'alias':item.alias, 'aws_account_id':identity['Account'], 'arn':identity['Arn']}


@app.put('/api/key-accounts/{alias}', dependencies=[Depends(auth)])
def rotate_key_account(alias: str, item: KeyAccountIn, request: Request):
    if item.alias != alias:
        raise HTTPException(400, '账户别名不一致')
    with db() as c:
        previous = c.execute('SELECT * FROM key_accounts WHERE alias=?', (alias,)).fetchone()
    if not previous:
        raise HTTPException(404, 'Saved credential not found')
    identity = validate_credentials(item, request)
    if identity['Account'] != previous['aws_account_id'] or identity['Arn'].split(':')[1] != previous['arn'].split(':')[1]:
        raise HTTPException(409, '密钥必须属于原 AWS 账户和分区')
    encrypted = vault().encrypt(item.secret_access_key.encode())
    with db() as c:
        updated = c.execute('UPDATE key_accounts SET access_key_id=?,secret_encrypted=?,arn=? WHERE alias=? AND secret_encrypted=?',
                            (item.access_key_id, encrypted, identity['Arn'], alias, previous['secret_encrypted']))
        if not updated.rowcount:
            raise HTTPException(409, '凭据已变更，请刷新')
        c.execute("UPDATE quota_scans SET payload='{}',error='',updated_at=NULL,next_at=0,lease=0 WHERE profile=?",(alias,))
        c.execute('DELETE FROM quota_global WHERE profile=?',(alias,))
        c.execute("UPDATE billing_reports SET payload='{}',error='',updated_at=NULL,next_at=0,lease=0 WHERE profile=?",(alias,))
        c.execute("DELETE FROM v2_reports WHERE name IN (?, 'cost/all')",('cost/'+alias,))
        c.execute('INSERT OR REPLACE INTO key_verified VALUES(?,?)', (alias, datetime.now(timezone.utc).isoformat()))
    audit(ip_of(request), 'credential', profile=alias, operation='rotate')
    return {'alias': alias, 'aws_account_id': identity['Account']}


@app.post('/api/key-accounts/{alias}/verify', dependencies=[Depends(auth)])
def verify_key_account(alias: str, request: Request):
    if alias not in {x['alias'] for x in saved_keys()}:
        raise HTTPException(404, 'Saved credential not found')
    try:
        identity = aws_session(alias).client('sts',region_name=REGIONS[0],config=AWS_CONFIG).get_caller_identity()
    except (ClientError, BotoCoreError, OSError) as exc:
        audit(ip_of(request), 'credential', profile=alias, operation='verify', result='failed', detail=aws_error(exc))
        status,detail = sts_error(exc,REGIONS[0])
        raise HTTPException(status,detail) from None
    with db() as c:
        c.execute('INSERT OR REPLACE INTO key_verified SELECT alias,? FROM key_accounts WHERE alias=? AND aws_account_id=?',
                  (datetime.now(timezone.utc).isoformat(), alias, identity['Account']))
    audit(ip_of(request), 'credential', profile=alias, operation='verify')
    return {'alias':alias, 'aws_account_id':identity['Account'],'arn':identity['Arn']}


@app.post('/api/key-accounts/activate', dependencies=[Depends(auth)])
def activate_key_account(item: ActivateAccountIn, request: Request):
    # Activation is server-persisted; existing in-flight operations keep their explicit profile.
    if item.alias == 'all':
        raise HTTPException(400, 'Select an individual AWS account')
    valid_profile(item.alias)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        disabled = c.execute('SELECT 1 FROM v2_account_settings WHERE profile=? AND enabled=0', (item.alias,)).fetchone()
        if disabled:
            raise HTTPException(409, 'Enable this AWS account before activating it')
        c.execute('''INSERT INTO app_settings(name,value) VALUES('active_profile',?)
                     ON CONFLICT(name) DO UPDATE SET value=excluded.value''',(item.alias,))
    audit(ip_of(request), 'account', profile=item.alias, operation='activate')
    return {'ok':True,'active_profile':item.alias}


@app.delete('/api/key-accounts/{alias}', dependencies=[Depends(auth)])
def delete_key_account(alias: str, request: Request):
    check_account_dependencies(alias)
    with db() as c:
        count = c.execute('DELETE FROM key_accounts WHERE alias=?',(alias,)).rowcount
        c.execute('DELETE FROM key_verified WHERE alias=?', (alias,))
        if not count:
            raise HTTPException(404, 'Saved credential not found')
        forget_account_reports(c, alias)
        c.execute("DELETE FROM app_settings WHERE name='active_profile' AND value=?",(alias,))
    audit(ip_of(request), 'credential', profile=alias, operation='delete')
    return {'ok':True, 'active_profile':active_profile()}


@app.get('/api/identity', dependencies=[Depends(auth)])
def identity(profile: str | None = None):
    try:
        return aws_session(require_selected_profile(profile)).client('sts', config=AWS_CONFIG).get_caller_identity()
    except (ClientError, BotoCoreError) as e:
        raise HTTPException(502, aws_error(e))


def scan_one(session, profile, region, service):
    rows = []
    failures = []
    if service in ('all', 'lightsail'):
        try:
            api = session.client('lightsail', region_name=region, config=AWS_CONFIG)
            token = None
            while True:
                data = api.get_instances(**({'pageToken': token} if token else {}))
                for x in data.get('instances', []):
                    rows.append({'service': 'lightsail', 'profile': profile, 'region': region,
                                 'id': x['name'], 'name': x['name'], 'state': x.get('state', {}).get('name', 'unknown'),
                                 'ip': x.get('publicIpAddress', ''), 'private_ip': x.get('privateIpAddress', ''),
                                 'tags': {t['key']: t.get('value','') for t in x.get('tags', [])},
                                 'generation': x.get('arn', '')+'/'+str(x.get('createdAt', '')),
                                 'created_at': x['createdAt'].isoformat() if isinstance(x.get('createdAt'), datetime) else str(x.get('createdAt', '')),
                                 'type': x.get('bundleId', ''), 'zone': x.get('location', {}).get('availabilityZone', '')})
                token = data.get('nextPageToken')
                if not token:
                    break
        except (ClientError, BotoCoreError) as e:
            failures.append({'region': region, 'service': 'lightsail', 'message': aws_error(e)})
    if service in ('all', 'ec2'):
        try:
            api = session.client('ec2', region_name=region, config=AWS_CONFIG)
            for page in api.get_paginator('describe_instances').paginate():
                for reservation in page.get('Reservations', []):
                    for x in reservation.get('Instances', []):
                        name = next((tag['Value'] for tag in x.get('Tags', []) if tag.get('Key') == 'Name'), x['InstanceId'])
                        rows.append({'service': 'ec2', 'profile': profile, 'region': region,
                                     'id': x['InstanceId'], 'name': name, 'state': x.get('State', {}).get('Name', 'unknown'),
                                     'ip': x.get('PublicIpAddress', ''), 'private_ip': x.get('PrivateIpAddress', ''),
                                     'tags': {t['Key']: t.get('Value','') for t in x.get('Tags', [])}, 'generation': x['InstanceId'],
                                     'created_at': next((t['Value'] for t in x.get('Tags', []) if t['Key']=='awscc-created-at'), ''),
                                     'detailed_monitoring': x.get('Monitoring', {}).get('State') == 'enabled',
                                     'type': x.get('InstanceType', ''), 'zone': x.get('Placement', {}).get('AvailabilityZone', '')})
        except (ClientError, BotoCoreError) as e:
            failures.append({'region': region, 'service': 'ec2', 'message': aws_error(e)})
    return rows, failures


def instances(profile: str, service: str = 'all', region: str = 'all'):
    if service not in ('all', 'lightsail', 'ec2'):
        raise HTTPException(400, 'Unsupported service')
    options = regional_options(profile)
    chosen = options['ec2' if service == 'all' else service]
    if region == 'all':
        chosen = scan_regions(sys.modules[__name__], profile, chosen)
    else:
        if region not in chosen:
            raise HTTPException(400, 'Region is not enabled for the selected service')
        chosen = [region]
    if not chosen:
        return {'items': [], 'errors': []}
    try:
        session = aws_session(profile)  # AssumeRole once per inventory request.
        rows, failures = [], []
        with ThreadPoolExecutor(max_workers=min(6, len(chosen))) as pool:
            jobs = {pool.submit(scan_one, session, profile, r,
                                'ec2' if service == 'all' and r not in options['lightsail'] else service): r for r in chosen}
            for job in as_completed(jobs):
                try:
                    result, errs = job.result()
                    rows.extend(result)
                    failures.extend(errs)
                except Exception as e:
                    logger.exception('Unexpected inventory error')
                    failures.append({'region': jobs[job], 'service': service, 'message': aws_error(e)})
        return {'items': sorted(rows, key=lambda x: (x['region'], x['service'], x['name'])), 'errors': failures}
    except (ClientError, BotoCoreError) as e:
        raise HTTPException(502, aws_error(e))


@app.get('/api/audit', dependencies=[Depends(auth)])
def audit_list(limit: int = 100, profile: str | None = None):
    if not 1 <= limit <= 500:
        raise HTTPException(400, 'Limit must be 1..500')
    with db() as c:
        return {'items': [dict(r) for r in c.execute('''SELECT * FROM audit WHERE (? IS NULL OR profile=?)
                    ORDER BY id DESC LIMIT ?''', (profile, profile, limit))]}


@app.get('/api/cost', dependencies=[Depends(auth)])
def costs(profile: str | None = None):
    from controlplane.reports import costs as report
    selected = profile if profile is not None else active_profile() or 'all'
    return report(sys.modules[__name__], selected, _fetch_costs)


def _fetch_costs(profile):
    today = datetime.now(timezone.utc).date()
    start = today.replace(day=1).isoformat()
    end = (today + timedelta(days=1)).isoformat()
    try:
        api = client(profile, 'ce', 'us-east-1')
        from controlplane.billing import each_page
        account = client(profile,'sts',REGIONS[0]).get_caller_identity()['Account']
        amounts = {}
        for page in each_page(api.get_cost_and_usage, TimePeriod={'Start': start,'End': end}, Granularity='MONTHLY',
                              Filter={'Dimensions':{'Key':'LINKED_ACCOUNT','Values':[account]}},
                              Metrics=['UnblendedCost'], GroupBy=[{'Type':'DIMENSION','Key':'SERVICE'}]):
            for period in page['ResultsByTime']:
                for group in period['Groups']:
                    name = group['Keys'][0]
                    amounts[name] = amounts.get(name,Decimal(0)) + Decimal(group['Metrics']['UnblendedCost']['Amount'])
        items = [{'name':name,'amount':float(amount)} for name,amount in amounts.items()]
        return {'currency': 'USD', 'month': start[:7], 'items': sorted(items, key=lambda x: -x['amount']),
                'total': round(sum(x['amount'] for x in items), 4)}
    except (ClientError, BotoCoreError) as e:
        raise HTTPException(502, aws_error(e))


# V3 monitor configuration is intentionally explicit, to avoid billing and API surprises.


@app.post('/api/ip/check', dependencies=[Depends(auth)])
def ip_check(data: IpCheck, request: Request):
    # Resolve the destination only through AWS inventory. Never accept arbitrary hosts/ports.
    check_region(data.region, data.profile, 'lightsail')
    if data.port not in (22, 80, 443):
        raise HTTPException(400, 'Port must be 22, 80 or 443')
    try:
        instance = client(data.profile, 'lightsail', data.region).get_instance(
            instanceName=data.instance)['instance']
    except (ClientError, BotoCoreError) as e:
        raise HTTPException(502, aws_error(e))
    address = instance.get('publicIpAddress', '')
    try:
        parsed = ipaddress.ip_address(address)
        if not parsed.is_global or parsed.version != 4:
            raise ValueError('Not public IPv4')
    except ValueError:
        raise HTTPException(400, 'Instance has no globally routable public IPv4')
    began = time.monotonic()
    try:
        with socket.create_connection((address, data.port), timeout=2.5):
            reachable = True
            error = ''
    except OSError as e:
        reachable = False
        error = type(e).__name__
    elapsed = round((time.monotonic() - began) * 1000)
    with db() as conn:
        conn.execute('''INSERT INTO ip_checks(checked_at,profile,region,instance,address,port,reachable,latency_ms,error)
                        VALUES(?,?,?,?,?,?,?,?,?)''',
                     (datetime.now(timezone.utc).isoformat(timespec='seconds'), data.profile, data.region,
                      data.instance, address, data.port, int(reachable), elapsed, error))
    audit(ip_of(request), 'ipcheck', profile=data.profile, region=data.region,
          service='lightsail', resource=data.instance, operation=str(data.port),
          result='open' if reachable else 'closed', detail=error)
    return {'address': address, 'port': data.port, 'tcp_reachable': reachable,
            'latency_ms': elapsed, 'error': error,
            'note': 'TCP connect from panel server only; not an ICMP or geo-distributed reachability test.'}


# V4: Lightsail static IP operations. Explicit confirmation for destructive release.
@app.get('/api/lightsail/static-ips', dependencies=[Depends(auth)])
def static_ips(profile: str | None = None, region: str = ''):
    selected = require_selected_profile(profile)
    check_region(region, selected, 'lightsail')
    try:
        api = client(selected, 'lightsail', region)
        items, token = [], None
        for _ in range(30):
            kw = {'pageToken': token} if token else {}
            result = api.get_static_ips(**kw)
            for x in result.get('staticIps', []):
                items.append({'name': x.get('name', ''), 'ip': x.get('ipAddress', ''),
                              'attached_to': x.get('attachedTo', ''), 'is_attached': bool(x.get('isAttached', False))})
            token = result.get('nextPageToken')
            if not token:
                break
        else:
            raise HTTPException(502, 'Static IP pagination exceeded 30 pages')
        return {'items': items}
    except (ClientError, BotoCoreError) as e:
        raise HTTPException(502, aws_error(e))


@app.post('/api/lightsail/static-ip/action', dependencies=[Depends(auth)])
def static_ip_action(data: StaticIpAction, request: Request):
    check_region(data.region, data.profile, 'lightsail')
    if data.action not in ('allocate', 'attach', 'detach', 'release'):
        raise HTTPException(400, 'Invalid static IP action')
    if data.action == 'attach' and not data.instance:
        raise HTTPException(400, 'Attach requires instance')
    # A release is destructive; refuse unless exact resource name supplied twice.
    if data.action == 'release' and data.confirm != data.name:
        raise HTTPException(400, 'Release requires exact static IP name confirmation')
    # Name is an AWS name, never a user-supplied destination address.
    try:
        api = client(data.profile, 'lightsail', data.region)
        if data.action == 'allocate':
            api.allocate_static_ip(staticIpName=data.name)
        elif data.action == 'attach':
            # Validate target exists in same account/region before attaching.
            api.get_instance(instanceName=data.instance)
            api.attach_static_ip(staticIpName=data.name, instanceName=data.instance)
        elif data.action == 'detach':
            api.detach_static_ip(staticIpName=data.name)
        else:
            # Never silently detach/release an in-use address.
            current = api.get_static_ip(staticIpName=data.name)['staticIp']
            if current.get('isAttached') or current.get('attachedTo'):
                raise HTTPException(409, 'Static IP is still attached; detach it first')
            api.release_static_ip(staticIpName=data.name)
    except (ClientError, BotoCoreError) as e:
        audit(ip_of(request), 'static_ip', profile=data.profile, region=data.region,
              service='lightsail', resource=data.name, operation=data.action,
              result='failed', detail=aws_error(e))
        raise HTTPException(502, aws_error(e))
    audit(ip_of(request), 'static_ip', profile=data.profile, region=data.region,
          service='lightsail', resource=data.name, operation=data.action,
          detail=('target='+data.instance if data.instance else 'submitted'))
    return {'ok': True, 'submitted': True, 'action': data.action, 'name': data.name}


@app.get('/api/ip/history', dependencies=[Depends(auth)])
def ip_history(profile: str = '', region: str = '', instance: str = '', limit: int = 100):
    if not 1 <= limit <= 500:
        raise HTTPException(400, 'Limit must be 1..500')
    query = 'SELECT * FROM ip_checks WHERE 1=1'
    params = []
    for col, val in [('profile', profile), ('region', region), ('instance', instance)]:
        if val:
            query += f' AND {col}=?'
            params.append(val)
    with db() as c:
        rows = [dict(r) for r in c.execute(query+' ORDER BY id DESC LIMIT ?', [*params, limit])]
    for item in rows:
        item['reachable'] = bool(item.pop('reachable'))
    return {'items': rows}


@app.get('/api/lightsail/allowance', dependencies=[Depends(auth)])
def lightsail_allowance(profile: str, region: str, instance: str):
    check_region(region, profile, 'lightsail')
    try:
        api = client(profile, 'lightsail', region)
        inst = api.get_instance(instanceName=instance)['instance']
        bundle_id = inst.get('bundleId')
        if not bundle_id:
            raise HTTPException(404, 'Instance bundle ID unavailable')
        token, bundle = None, None
        for _ in range(30):
            kw = {'pageToken': token} if token else {}
            result = api.get_bundles(**kw)
            bundle = next((b for b in result.get('bundles', []) if b.get('bundleId') == bundle_id), None)
            if bundle or not result.get('nextPageToken'):
                break
            token = result['nextPageToken']
        if not bundle:
            raise HTTPException(404, 'Bundle metadata unavailable or retired')
        return {'instance': instance, 'bundle_id': bundle_id,
                'transfer_per_month_gb': bundle.get('transferPerMonthInGb'),
                'monthly_price_usd': bundle.get('price'),
                'note': 'Plan metadata only. NOT actual AWS billable transfer, usage or remaining allowance. Region-dependent charging and Lightsail rules may apply.'}
    except (ClientError, BotoCoreError) as e:
        raise HTTPException(502, aws_error(e))




def mutation_client(profile, service, region):
    # SDK retries must not replay ambiguous paid-resource writes or remote actions.
    return aws_session(profile).client(service, region_name=region,
        config=Config(connect_timeout=5, read_timeout=18, retries={'total_max_attempts': 1, 'mode': 'standard'}))


def forget_account_reports(c, alias):
    c.execute('DELETE FROM quota_global WHERE profile=?',(alias,))
    c.execute('DELETE FROM quota_scans WHERE profile=?',(alias,))
    c.execute('DELETE FROM billing_reports WHERE profile=?',(alias,))
    c.execute('DELETE FROM cur_details WHERE profile=?',(alias,))
    c.execute("DELETE FROM v2_reports WHERE name IN (?, 'cost/all')",('cost/'+alias,))
    c.execute('DELETE FROM v2_inventory WHERE profile=?',(alias,))
    c.execute('DELETE FROM app_settings WHERE name=?', (scan_region_key(alias),))
    c.execute("DELETE FROM v2_deliveries WHERE EXISTS (SELECT 1 FROM billing_rules r WHERE r.profile=? AND v2_deliveries.id LIKE 'billing/'||r.id||'/%')",(alias,))
    for table,field in [('billing_rule_start','id'),('billing_state','rule_id'),('billing_alerts','rule_id')]:
        c.execute(f'DELETE FROM {table} WHERE {field} IN (SELECT id FROM billing_rules WHERE profile=?)',(alias,))
    c.execute('DELETE FROM billing_rules WHERE profile=?',(alias,))


def pending_live_runs(c, alias):
    return c.execute("""SELECT r.id FROM live_runs r JOIN v2_jobs j ON j.request_key='live/'||r.id||'/create'
                        JOIN v2_items i ON i.job_id=j.id AND (i.status NOT IN ('failed','canceled') OR
                          json_extract(i.result,'$.instance_id') IS NOT NULL OR
                          json_extract(r.inventory,'$.owned_group') IS NOT NULL)
                        WHERE r.profile=? AND r.cleanup NOT LIKE '已核实%' LIMIT 1""",(alias,)).fetchone()


def check_account_dependencies(alias):
    from controlplane.store import documents
    with db() as c:
        if pending_live_runs(c,alias):
            raise HTTPException(409,'此账户有尚未完成资源清点的真实测试运行')
        if c.execute("SELECT 1 FROM accounts WHERE source_profile=?", (alias,)).fetchone():
            raise HTTPException(409, 'Account is used as an AssumeRole source')
        if c.execute("SELECT 1 FROM v2_items WHERE json_extract(target,'$.profile')=? AND status NOT IN ('succeeded','failed','unknown','canceled')", (alias,)).fetchone():
            raise HTTPException(409, 'Cancel or finish account tasks first')
    for rule in documents(__import__(__name__), 'rule'):
        if any(t['profile'] == alias for t in rule['payload']['targets']):
            raise HTTPException(409, 'Remove account monitoring rules first')

from controlplane.api import register as _register_controlplane
_register_controlplane(sys.modules[__name__])
