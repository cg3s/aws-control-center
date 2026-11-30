"""Run the isolated web, task and monitoring processes for local development."""
import argparse
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', default=8766, type=int)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    data = Path(os.environ.get('DATA_DIR', root / 'data')).resolve()
    test_dir = data / 'live-test'
    test_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    password = os.environ.get('AWSCC_TEST_PASSWORD')
    if not password:
        login = test_dir / 'local-login.txt'
        try:
            fd = os.open(login, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'w', encoding='utf-8') as output:
                output.write(secrets.token_urlsafe(24))
        password = login.read_text(encoding='utf-8').strip()
        print(f'Local administrator password file: {login}', flush=True)
    env = os.environ | {'AWSCC_LIVE_TEST':'true','COOKIE_SECURE':'false','DATA_DIR':str(data),
                        'APP_PASSWORD':password,'AWS_EC2_METADATA_DISABLED':'true'}
    commands = [['-m','uvicorn','app:app','--host','127.0.0.1','--port',str(args.port)],['taskqueue.py'],['worker.py']]
    children = []
    try:
        for command in commands:
            children.append(subprocess.Popen([sys.executable,*command],env=env,cwd=root))
        while all(p.poll() is None for p in children):
            time.sleep(1)
        return next((p.returncode for p in children if p.returncode is not None), 1)
    except KeyboardInterrupt:
        return 0
    finally:
        for p in children:
            if p.poll() is None:
                p.terminate()
        for p in children:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


if __name__ == '__main__':
    sys.exit(main())
