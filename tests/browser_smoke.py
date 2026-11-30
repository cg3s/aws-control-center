"""Exercise the built UI against the local fake-AWS server in a new browser profile."""
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


def main():
    with closing(socket.socket()) as sock:
        sock.bind(('127.0.0.1',0))
        port = sock.getsockname()[1]
    root = Path(__file__).resolve().parents[1]
    server = subprocess.Popen([sys.executable,str(root/'tests/ui_server.py')],cwd=root,
                              env=os.environ | {'UI_FIXTURE_PORT':str(port),'AWSCC_LIVE_TEST':'true'})
    url = f'http://127.0.0.1:{port}'
    try:
        for _ in range(80):
            if server.poll() is not None:
                raise RuntimeError('Fixture exited during startup')
            try:
                with urlopen(url,timeout=1):
                    break
            except OSError:
                time.sleep(.25)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.getenv('AWSCC_SMOKE_BROWSER') or None)
            page = browser.new_page(viewport={'width':1500,'height':900})
            errors = []
            page.on('pageerror',lambda e: errors.append(str(e)))
            page.goto(url)
            page.get_by_role('textbox',name='管理员密码').or_(page.get_by_label('管理员密码')).fill('ui-smoke-password-1234')
            page.get_by_role('button',name=re.compile(r'^登\s*录$')).click()
            page.get_by_role('menuitem',name='真实 AWS 联调').click()
            expect(page.get_by_text('单台 EC2 启动演练',exact=True)).to_be_visible()
            page.get_by_role('button',name=re.compile(r'^检\s*查$')).first.click()
            expect(page.get_by_text('通过 · 123456789012')).to_be_visible()
            page.get_by_role('menuitem',name='AWS 账户').click()
            page.get_by_role('button',name=re.compile(r'^激\s*活$')).click()
            expect(page.get_by_text('当前账户 default')).to_be_visible()
            page.get_by_role('menuitem',name='实例管理').click()
            page.get_by_role('button',name='网络、密钥与开机记录').click()
            for n in range(1,4):
                expect(page.get_by_text('00000000-0000-0000-0000-'+str(n).zfill(12),exact=True)).to_be_visible()
            page.keyboard.press('Escape')
            page.get_by_role('menuitem',name='创建与初始化').click()
            expect(page.get_by_label('每次开机 Bash 脚本（含首次）')).to_be_visible()
            expect(page.get_by_role('checkbox',name='所有协议 · 公网入站与出站全部放通')).to_be_checked()
            page.get_by_role('menuitem',name='成本分析').click()
            expect(page.get_by_text('流量费用明细',exact=True)).to_be_visible()
            expect(page.get_by_text('月度流量通知与报价',exact=True)).to_be_visible()
            page.get_by_role('button',name='保存规则').click()
            expect(page.get_by_role('button',name=re.compile(r'^暂\s*停$'))).to_be_visible()
            page.get_by_label('频道 ID').fill('@fixture_only')
            page.get_by_label('Bot Token').fill('123456:'+'X'*28)
            page.get_by_role('button',name='保存频道').click()
            page.get_by_role('button',name='发送测试消息').click()
            expect(page.get_by_text('Error: Telegram 投递失败',exact=False)).to_be_visible()
            assert not errors, errors
            browser.close()
            print('Passed browser smoke: live diagnostics, account activation, EC2 defaults and billing rule.')
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__=='__main__':
    main()
