# Periodic inventory, metric and automation worker. Run one process.
import os
import threading
import time
from datetime import datetime, timezone

import app as web
from app import logger
from controlplane import metrics, resources

MONITOR_INTERVAL = max(60, int(os.getenv('MONITOR_INTERVAL_SECONDS', '300')))


def telegram(message):
    from controlplane.telegram import deliver
    return deliver(web, message)


def run_once():
    from controlplane.live_runs import expire
    expire(web)
    if not web.PAUSE_BILLING_SYNC:
        month = datetime.now(timezone.utc).strftime('%Y-%m')
        with web.db() as c:
            c.execute('''INSERT OR IGNORE INTO billing_reports(profile,month,next_at)
                         SELECT DISTINCT profile,?,0 FROM billing_rules''', (month,))
    from controlplane.history import import_monitors
    import_monitors(web)
    with web.db() as c:
        if web.AUTO_REGIONS and not web.PAUSE_QUOTA_SCANS:
            c.executemany("INSERT OR IGNORE INTO quota_scans(profile,region,service,next_at) VALUES(?,'','',0)",
                          [(profile,) for profile in resources.enabled_profiles(web)])
        c.execute("DELETE FROM v2_documents WHERE kind='preview' AND updated_at<?", (datetime.fromtimestamp(time.time()-3600, timezone.utc).isoformat(timespec='seconds'),))
        row = c.execute("SELECT seen_at FROM v2_workers WHERE name='inventory'").fetchone()
    if not row or time.time()-datetime.fromisoformat(row[0]).timestamp() >= 300:
        resources.refresh(web)
    try:
        from controlplane.boot_records import schedule_history
        schedule_history(web)
    except Exception as exc:
        logger.warning('Boot history collection deferred: %s',type(exc).__name__)
    return metrics.run_once(web, web.control_jobs, telegram)


def background_loop(scan_one):
    while True:
        try:
            if scan_one(web):
                continue
        except Exception:
            logger.exception('Background scan failed: %s', scan_one.__module__)
        time.sleep(2)


if __name__ == '__main__':
    from controlplane import quotas, billing
    quota_threads = max(1,min(4,int(os.getenv('QUOTA_SCAN_THREADS','3'))))
    for scan in [quotas.scan_one]*quota_threads + [billing.sync_one]:
        threading.Thread(target=background_loop, args=(scan,), name=scan.__module__, daemon=True).start()
    while True:
        started = time.monotonic()
        try:
            run_once()
        except Exception:
            logger.exception('Monitor pass failed')
        time.sleep(max(10, MONITOR_INTERVAL-(time.monotonic()-started)))
