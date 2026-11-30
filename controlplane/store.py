import json
import sqlite3
import time
from datetime import datetime, timezone


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def enable_wal(connection):
    # SQLite can return BUSY immediately when several processes try to switch
    # a fresh database from the default journal to WAL at the same time.
    deadline = time.monotonic()+10
    while True:
        try:
            if connection.execute('PRAGMA journal_mode').fetchone()[0]!='wal':
                connection.execute('PRAGMA journal_mode=WAL').fetchone()
            return
        except sqlite3.OperationalError as exc:
            code = getattr(exc,'sqlite_errorcode',0)
            locked = (code & 0xff) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) if code else 'locked' in str(exc).lower()
            if not locked or time.monotonic()>=deadline:
                raise
            time.sleep(0.05)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def migrate(web):
    with web.db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS schema_versions(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS boot_records(resource TEXT NOT NULL,boot_id TEXT NOT NULL,version TEXT NOT NULL,
          started_at TEXT NOT NULL,ended_at TEXT NOT NULL,status TEXT NOT NULL,exit_code INTEGER NOT NULL,
          PRIMARY KEY(resource,boot_id,version));
        CREATE TABLE IF NOT EXISTS boot_versions(resource TEXT PRIMARY KEY,version TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS boot_attempts(resource TEXT NOT NULL,boot_id TEXT NOT NULL,version TEXT NOT NULL,
          started_at TEXT NOT NULL,ended_at TEXT NOT NULL,status TEXT NOT NULL,exit_code INTEGER NOT NULL,attempt TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS live_runs(id TEXT PRIMARY KEY,profile TEXT NOT NULL,account_id TEXT NOT NULL,
          partition TEXT NOT NULL,region TEXT NOT NULL,created_at TEXT NOT NULL,expires REAL NOT NULL,settings TEXT NOT NULL,
          inventory TEXT NOT NULL,cleanup TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS quota_scans(
          profile TEXT NOT NULL, region TEXT NOT NULL, service TEXT NOT NULL, next_at REAL NOT NULL,
          lease REAL NOT NULL DEFAULT 0, payload TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
          checked_at TEXT, updated_at TEXT, PRIMARY KEY(profile,region,service));
        CREATE TABLE IF NOT EXISTS quota_global(profile TEXT NOT NULL,service TEXT NOT NULL,code TEXT NOT NULL,
          payload TEXT NOT NULL,PRIMARY KEY(profile,service,code));
        CREATE TABLE IF NOT EXISTS v2_documents(
          id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
          payload BLOB NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS v2_jobs(
          id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL,
          status TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS v2_items(
          id TEXT PRIMARY KEY, job_id TEXT NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
          payload BLOB NOT NULL, status TEXT NOT NULL, result TEXT NOT NULL DEFAULT '{}',
          error TEXT NOT NULL DEFAULT '', lease_until REAL, lease_owner TEXT,
          attempted_at TEXT, updated_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS v2_pending ON v2_items(status,updated_at);
        CREATE INDEX IF NOT EXISTS v2_job_items ON v2_items(job_id);
        CREATE INDEX IF NOT EXISTS v2_confirmed_deletions ON v2_items(target) WHERE kind='delete' AND status='succeeded';
        CREATE INDEX IF NOT EXISTS v2_confirmed_rotations ON v2_items(updated_at) WHERE kind='rotate_ip' AND status='succeeded';
        CREATE TABLE IF NOT EXISTS v2_workers(name TEXT PRIMARY KEY, seen_at TEXT NOT NULL, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS v2_inventory(
          profile TEXT PRIMARY KEY, account_id TEXT, partition TEXT, fetched_at TEXT NOT NULL,
          items TEXT NOT NULL, errors TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS v2_account_settings(profile TEXT PRIMARY KEY, group_name TEXT NOT NULL, enabled INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS v2_reports(name TEXT PRIMARY KEY, payload TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS billing_reports(profile TEXT NOT NULL,month TEXT NOT NULL,next_at REAL NOT NULL,
          payload TEXT NOT NULL DEFAULT '{}',error TEXT NOT NULL DEFAULT '',updated_at TEXT,lease REAL NOT NULL DEFAULT 0,
          PRIMARY KEY(profile,month));
        CREATE TABLE IF NOT EXISTS billing_rules(id TEXT PRIMARY KEY,profile TEXT NOT NULL,payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS billing_rule_start(id TEXT PRIMARY KEY,month TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS billing_alerts(rule_id TEXT NOT NULL,month TEXT NOT NULL,sent_at REAL NOT NULL,
          sequence INTEGER NOT NULL,PRIMARY KEY(rule_id,month));
        CREATE TABLE IF NOT EXISTS delivery_feedback(id TEXT PRIMARY KEY,error TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS cur_details(profile TEXT NOT NULL,month TEXT NOT NULL,account_id TEXT NOT NULL,
          partition TEXT NOT NULL,updated_at TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(profile,month));
        CREATE TABLE IF NOT EXISTS billing_state(rule_id TEXT NOT NULL,month TEXT NOT NULL,hit INTEGER NOT NULL,
          PRIMARY KEY(rule_id,month));
        CREATE TABLE IF NOT EXISTS v2_rule_state(
          rule_id TEXT NOT NULL, target_key TEXT NOT NULL, streak INTEGER NOT NULL DEFAULT 0,
          active INTEGER NOT NULL DEFAULT 0, last_bucket TEXT, last_trigger TEXT,
          cycle INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(rule_id,target_key));
        CREATE TABLE IF NOT EXISTS v2_rule_flags(rule_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS v2_events(
          id TEXT PRIMARY KEY, rule_id TEXT NOT NULL, target TEXT NOT NULL, created_at TEXT NOT NULL,
          value REAL NOT NULL, job_id TEXT, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS v2_deliveries(
          id TEXT PRIMARY KEY, message TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          next_at REAL NOT NULL DEFAULT 0, delivered INTEGER NOT NULL DEFAULT 0);
        ''')
        c.execute('INSERT OR IGNORE INTO schema_versions VALUES(1,?)', (stamp(),))
        c.execute('INSERT OR IGNORE INTO schema_versions VALUES(2,?)', (stamp(),))
        for row in c.execute("SELECT id,payload FROM v2_documents WHERE kind='rule'").fetchall():
            payload = json.loads(web.vault().decrypt(row['payload']))
            c.execute('INSERT OR IGNORE INTO v2_rule_flags VALUES(?,?)', (row['id'], int(payload['enabled'])))


def heartbeat(web, name, detail=''):
    with web.db() as c:
        c.execute('INSERT OR REPLACE INTO v2_workers VALUES(?,?,?)', (name, stamp(), detail))


def documents(web, kind):
    with web.db() as c:
        rows = c.execute('SELECT * FROM v2_documents WHERE kind=? ORDER BY updated_at DESC', (kind,)).fetchall()
    return [dict(r) | {'payload': json.loads(web.vault().decrypt(r['payload']))} for r in rows]


def document(web, identifier, kind=None):
    from fastapi import HTTPException
    with web.db() as c:
        row = c.execute('SELECT * FROM v2_documents WHERE id=?', (identifier,)).fetchone()
    if row is None or (kind and row['kind'] != kind):
        raise HTTPException(404, 'Configuration not found')
    return dict(row) | {'payload': json.loads(web.vault().decrypt(row['payload']))}
