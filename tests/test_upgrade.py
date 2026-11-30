import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from controlplane import billing, quotas, resources, store
from controlplane.jobs import encode,request_fingerprint
from test_tasks import enqueue, ready, request


def test_wal_setup_retries_while_another_connection_holds_a_rollback_journal_reader(tmp_path):
    path = tmp_path/'fresh.db'
    started = Event()

    def enable():
        with closing(sqlite3.connect(path,timeout=0)) as conn:
            started.set()
            store.enable_wal(conn)
            return conn.execute('PRAGMA journal_mode').fetchone()[0]

    with closing(sqlite3.connect(path)) as reader, ThreadPoolExecutor(1) as pool:
        reader.execute('CREATE TABLE marker(id INTEGER)')
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM marker').fetchall()
        operation = pool.submit(enable)
        try:
            assert started.wait(2)
            time.sleep(0.12)
            assert not operation.done()
        finally:
            reader.rollback()
        assert operation.result(timeout=3)=='wal'


def test_rollout_pauses_keep_cached_reads_available(control,monkeypatch):
    web, client, headers, aws = control
    month = '2026-11'
    assert client.post('/api/account-health/refresh?profile=default',headers=headers).is_success
    assert client.post(f'/api/billing/sync?profile=default&month={month}',headers=headers).is_success
    monkeypatch.setattr(web,'PAUSE_QUOTA_SCANS',True)
    monkeypatch.setattr(web,'PAUSE_BILLING_SYNC',True)
    assert client.post('/api/account-health/refresh?profile=default',headers=headers).status_code == 503
    assert client.post(f'/api/billing/sync?profile=default&month={month}',headers=headers).status_code == 503
    assert not quotas.scan_one(web) and not billing.sync_one(web)
    assert client.get('/api/account-health?profile=default').json()['items']
    assert client.get(f'/api/billing/transfers?profile=default&month={month}').json()['pending']
    assert client.get('/api/health').json()['rollout_pauses'] == {'quotas':True,'billing':True,'creation':False}
    aws.describe_regions.assert_not_called()
    aws.get_cost_and_usage.assert_not_called()


def test_creation_pause_blocks_queued_launch_but_not_verification_or_delete(control,monkeypatch):
    web, _, _, aws = control
    monkeypatch.setattr(resources,'catalog',lambda *args:{
        'bundles':[{'id':'micro','price_usd_per_month':5}], 'blueprints':[{'id':'debian'}], 'zones':['us-east-1a'],
    })
    aws.get_instance.side_effect = ClientError({'Error':{'Code':'NotFoundException'}},'GetInstance')
    launch = request('create',bundle_id='micro',blueprint_id='debian')
    submitted = enqueue(web,launch)
    assert web.control_jobs.run_once()
    launch.items[0].target.instance = 'queued-node'
    launch.request_key = 'another-launch'
    pending = enqueue(web,launch)
    monkeypatch.setattr(web,'PAUSE_INSTANCE_CREATION',True)
    with pytest.raises(HTTPException,match='实例创建已暂停'):
        web.control_jobs.preview(launch,'tester')
    aws.get_instance.side_effect = None
    aws.get_instance.return_value = {'instance':{'name':'node','state':{'name':'running'},
        'tags':aws.create_instances.call_args.kwargs['tags']}}
    ready(web,submitted['id'])
    assert web.control_jobs.run_once()
    assert web.control_jobs.detail(submitted['id'])['status'] == 'succeeded'
    assert web.control_jobs.detail(pending['id'])['status'] == 'queued'
    remove = request('delete')
    remove.request_key = 'cleanup-test'
    enqueue(web,remove)
    assert web.control_jobs.run_once()
    aws.delete_instance.assert_called_once_with(instanceName='node')
    assert aws.create_instances.call_count == 1


def test_restore_pre_upgrade_database_and_resume_task(control,tmp_path,monkeypatch):
    web,_,_,aws = control
    job = request('stop')
    preview = web.control_jobs.preview(job,'tester')
    job.preview_id,job.confirm = preview['preview_id'],'EXECUTE'
    identifier = web.control_jobs.submit(job,'tester')['id']
    old = job.model_dump(exclude={'confirm','preview_id'})
    for item in old['items']:
        for k in ('remove_key','public_key','interface_id','key_username'):
            item.pop(k)
        for k in ('inherit_user_data','open_firewall','lightsail_firewall'):
            item['options'].pop(k)
        item['options']['launch'].pop('every_boot')
    assert hashlib.sha256(encode(old).encode()).hexdigest()==request_fingerprint(job)
    # Keep only the old control tables and remove newly introduced payload defaults.
    with web.db() as c:
        c.execute('DELETE FROM schema_versions WHERE version>1')
        for table in ('quota_scans','quota_global','billing_reports','billing_rules','boot_records','live_runs'):
            c.execute('DROP TABLE '+table)
        row = c.execute('SELECT id,payload FROM v2_items WHERE job_id=?',(identifier,)).fetchone()
        payload = json.loads(web.vault().decrypt(row['payload']))
        for k in ('remove_key','public_key','interface_id'):
            payload.pop(k)
        payload['options']=old['items'][0]['options']
        c.execute('UPDATE v2_items SET payload=? WHERE id=?',(web.vault().encrypt(encode(payload).encode()),row['id']))
    backup = tmp_path/'backup.db'
    with web.db() as source,sqlite3.connect(backup) as dest:
        source.backup(dest)
    restored = tmp_path/'restored.db'
    with sqlite3.connect(backup) as source,sqlite3.connect(restored) as dest:
        source.backup(dest)
    monkeypatch.setattr(web,'DB_PATH',restored)
    store.migrate(web)
    store.migrate(web)
    assert web.control_jobs.submit(job,'tester')['id']==identifier
    assert web.control_jobs.run_once()
    aws.stop_instance.assert_called_once()
    with web.db() as c:
        assert c.execute('SELECT MAX(version) FROM schema_versions').fetchone()[0]==2
        assert c.execute('SELECT COUNT(*) FROM billing_reports').fetchone()[0]==0
