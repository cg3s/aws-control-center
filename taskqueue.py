"""Durable task worker; all Web and CLI tasks share the same executor."""
import os
import signal
from threading import Event
import app as web


def run_once():
    return web.control_jobs.run_once()


def loop(stopping):
    idle_delay = max(1, int(os.getenv('TASK_POLL_SECONDS', '3')))
    while not stopping.is_set():
        try:
            active = run_once()
        except Exception:
            web.logger.exception('Task worker failure')
            active = False
        if not active:
            stopping.wait(idle_delay)


if __name__ == '__main__':
    from concurrent.futures import ThreadPoolExecutor
    stopping = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    size = max(1, min(5, int(os.getenv('TASK_CONCURRENCY', '5'))))
    with ThreadPoolExecutor(max_workers=size) as pool:
        list(pool.map(loop, [stopping]*size))
