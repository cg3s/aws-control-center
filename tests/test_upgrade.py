import hashlib
import json
import sqlite3
from controlplane import store
from controlplane.jobs import encode,request_fingerprint
from test_tasks import request


def test_restore_pre_upgrade_database_and_resume_task(control,tmp_path,monkeypatch):
    web,_,_,aws = control
    job = request('stop')
    preview = web.control_jobs.preview(job,'tester')
    job.preview_id,job.confirm = preview['preview_id'],'EXECUTE'
    identifier = web.control_jobs.submit(job,'tester')['id']
    old = job.model_dump(exclude={'confirm','preview_id'})
    for item in old['items']:
        for k in ('remove_key','public_key','interface_id'):
            item.pop(k)
        for k in ('inherit_user_data','open_firewall'):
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
