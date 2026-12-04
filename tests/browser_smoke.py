"""Exercise the built UI against the local fake-AWS server in a new browser profile."""
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


def check_workspace_scroll(page, *, sidebar=False):
    pane = page.get_by_role('main')
    header = page.get_by_role('banner')
    anchors = [header]
    if sidebar:
        anchors.append(page.get_by_role('menu', name='控制台菜单'))
    positions = [anchor.bounding_box()['y'] for anchor in anchors]
    scroll_top = pane.evaluate("""element => {
        if (getComputedStyle(element).overflowY !== 'auto') return 0;
        element.scrollTop = 280;
        return element.scrollTop;
    }""")
    assert scroll_top > 0, 'The workspace should scroll independently'
    assert [anchor.bounding_box()['y'] for anchor in anchors] == positions
    assert page.evaluate('window.scrollY') == 0
    assert page.evaluate('document.scrollingElement.scrollHeight <= innerHeight + 1')
    pane.evaluate('element => { element.scrollTop = 0; }')


def mobile_smoke(browser, url):
    page = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))

    def fits():
        viewport = page.viewport_size['width']
        document = page.evaluate('document.documentElement.scrollWidth')
        assert document <= viewport + 1, f'Mobile page overflows: {document}px for {viewport}px viewport'

    def navigate(name):
        page.get_by_role('button', name='打开菜单').tap()
        menu = page.get_by_role('dialog', name='AWS Control Center')
        menu.get_by_role('menuitem', name=name, exact=True).tap()
        expect(menu).to_be_hidden()
        fits()

    def select(field, option):
        page.locator('.ant-select-selector').filter(has=field).tap()
        page.get_by_text(option, exact=True).last.tap()

    page.goto(url)
    page.get_by_label('管理员密码').fill('ui-smoke-password-1234')
    page.get_by_role('button', name=re.compile(r'^登\s*录$')).tap()
    select(page.get_by_role('combobox', name='当前 AWS 账户'), 'default')
    expect(page.get_by_role('banner').get_by_text('default', exact=True)).to_be_visible()
    expect(page.get_by_text('后台服务状态', exact=True)).to_be_visible()
    warning = page.get_by_role('alert').filter(has_text='部分 AWS 清单暂不可用')
    expect(warning.get_by_text('Lightsail 正在初始化此区域', exact=False)).to_have_count(2)
    expect(warning.get_by_text('连接 AWS 区域接口超时', exact=False)).to_be_visible()
    fits()

    navigate('实例')
    expect(warning.get_by_text('eu-south-2 · 西班牙 · Lightsail', exact=True)).to_be_visible()
    service_filter = page.get_by_role('combobox', name='服务', exact=True)
    select(service_filter, 'ec2')
    expect(warning.get_by_text('Lightsail 正在初始化此区域', exact=False)).to_have_count(0)
    expect(warning.get_by_text('me-south-1 · 巴林 · EC2', exact=True)).to_be_visible()
    select(service_filter, '全部服务')
    page.get_by_role('button', name='扫描区域').tap()
    scan_regions = page.get_by_role('dialog', name='清单扫描区域')
    expect(scan_regions.get_by_role('checkbox', name='ap-southeast-5 · 马来西亚')).to_be_checked()
    scan_regions.get_by_role('button', name=re.compile(r'^清\s*空$')).tap()
    scan_regions.get_by_role('textbox', name='搜索扫描区域').fill('弗吉尼亚')
    scan_regions.get_by_role('checkbox', name=re.compile('us-east-1')).check()
    expect(scan_regions.get_by_text('已选 1 / 6 个区域', exact=True)).to_be_visible()
    fits()
    with page.expect_response(lambda r: '/api/resources/scan-regions?' in r.url and r.request.method == 'PUT') as saved_scope:
        scan_regions.get_by_role('button', name=re.compile(r'^保\s*存$')).tap()
    assert saved_scope.value.json()['selected'] == ['us-east-1']
    expect(warning).to_be_hidden()
    instance = page.get_by_role('listitem').filter(has_text='demo-ec2')
    expect(instance).to_be_visible()
    instance.get_by_role('checkbox', name='选择 demo-ec2').check()
    expect(page.get_by_role('button', name='批量操作（1）')).to_be_enabled()
    page.get_by_role('checkbox', name='选择本页实例').check()
    expect(page.get_by_role('button', name='批量操作（2）')).to_be_enabled()
    instance.get_by_role('button', name=re.compile(r'^更\s*多$')).tap()
    expect(page.get_by_role('menuitem', name='停止', exact=True)).to_be_visible()
    page.keyboard.press('Escape')
    instance.get_by_role('button', name=re.compile(r'^详\s*情$')).tap()
    details = page.get_by_role('dialog', name=re.compile('实例详情'))
    details.get_by_role('tab', name='开机记录').tap()
    expect(details.get_by_text('succeeded', exact=True).first).to_be_visible()
    fits()
    details.get_by_role('button', name='Close').tap()

    page.set_viewport_size({'width': 320, 'height': 720})
    page.get_by_role('button', name='新建实例').tap()
    region = page.get_by_role('combobox', name='区域', exact=True)
    region.fill('大阪')
    page.get_by_text('ap-northeast-3 · 日本（大阪）', exact=True).last.tap()
    select(page.get_by_role('combobox', name='云服务'), 'lightsail')
    expect(page.get_by_text('全部区域', exact=True)).to_be_visible()
    page.locator('.ant-select-selector').filter(has=region).tap()
    expect(page.get_by_text('ap-northeast-3 · 日本（大阪）', exact=True)).to_have_count(0)
    page.get_by_text('us-east-1 · 美国（弗吉尼亚）', exact=True).last.tap()
    check_workspace_scroll(page)
    names = ('mobile-test-with-a-long-lightsail-instance-name', 'mobile-test-02')
    names_field = page.get_by_label(re.compile('实例名称'))
    names_field.fill(', '.join(names))
    page.set_viewport_size({'width': 1024, 'height': 720})
    expect(page.get_by_role('menu', name='控制台菜单')).to_be_visible()
    page.set_viewport_size({'width': 320, 'height': 720})
    expect(page.get_by_role('button', name='打开菜单')).to_be_visible()
    expect(names_field).to_have_value(', '.join(names))
    select(page.get_by_label('套餐', exact=True), 'Micro · $5/月')
    select(page.get_by_label('Linux 镜像', exact=True), 'Debian · debian')
    fits()
    page.get_by_role('button', name='预览目标与配置').tap()
    review = page.get_by_role('dialog', name='核对操作目标')
    for name in names:
        expect(review.get_by_text(name, exact=True)).to_be_visible()
    review.get_by_text('查看配置详情', exact=True).first.tap()
    expect(review.get_by_text('IPv4 防火墙', exact=True).first).to_be_visible()
    submit = review.get_by_role('button', name='提交任务')
    expect(submit).to_be_disabled()
    review.get_by_role('checkbox', name='我已核对目标并确认创建').check()
    expect(submit).to_be_in_viewport()
    fits()
    with page.expect_response(lambda r: r.url.endswith('/api/tasks') and r.request.method == 'POST') as created:
        submit.tap()
    assert created.value.ok, created.value.text()
    task = page.get_by_role('listitem').filter(has_text=created.value.json()['id'])
    task.get_by_text('查看任务详情').tap()
    expect(task.get_by_text(re.compile(names[0]))).to_be_visible()
    fits()

    session = page.request.get(url + '/api/session').json()
    for n in range(1, 12):
        saved = page.request.post(url + '/api/configurations', headers={'X-AWSCC-CSRF': session['csrf']}, data={
            'kind': 'rule', 'name': f'手机流量规则 {n:02}', 'payload': {'threshold': 1,
                'targets': [{'profile': 'default', 'region': 'us-east-1', 'service': 'lightsail', 'instance': 'demo-lightsail'}]},
        })
        assert saved.ok, saved.text()
    rules = page.request.get(url + '/api/configurations?kind=rule&profile=default').json()['items']
    navigate('监控与自动化')
    page.get_by_role('button', name='规则配置', exact=True).tap()
    rule = page.get_by_role('listitem').filter(has_text=rules[0]['name'])
    expect(rule).to_be_visible()
    rule.get_by_role('button', name='历史模拟').tap()
    simulation = page.get_by_role('dialog', name='历史模拟结果')
    for label in ('统计时段', '触发阈值', '1 GiB', 'demo-lightsail', '数据不足', '0 / 12'):
        expect(simulation.get_by_text(label, exact=True)).to_be_visible()
    fits()
    page.set_viewport_size({'width': 1024, 'height': 720})
    expect(simulation.get_by_role('columnheader', name='监控目标')).to_be_visible()
    expect(simulation.get_by_text('数据不足', exact=True)).to_be_visible()
    page.set_viewport_size({'width': 320, 'height': 720})
    simulation.get_by_role('button', name=re.compile(r'^关\s*闭$')).tap()
    with page.expect_response(lambda r: '/enabled?enabled=false' in r.url) as paused:
        rule.get_by_role('button', name=re.compile(r'^暂\s*停$')).tap()
    assert paused.value.ok, paused.value.text()
    expect(rule.get_by_role('button', name=re.compile(r'^启\s*用$'))).to_be_visible()
    page.locator('li.ant-pagination-next button').tap()
    expect(page.get_by_role('listitem').filter(has_text=rules[-1]['name'])).to_be_visible()
    page.get_by_role('checkbox', name='根据 AWS 标签动态选择实例').check()
    select(page.get_by_label('限制区域', exact=True), 'ap-northeast-3 · 日本（大阪）')
    select(page.get_by_label('限制服务', exact=True), 'lightsail')
    expect(page.get_by_text('选择区域范围', exact=True)).to_be_visible()
    fits()

    page.set_viewport_size({'width': 768, 'height': 960})
    navigate('成本分析')
    expect(page.get_by_text('流量费用明细', exact=True)).to_be_visible()
    fits()
    navigate('AWS 账户')
    page.get_by_role('button', name='账户体检', exact=True).tap()
    expect(page.get_by_text('账户体检 · default', exact=True)).to_be_visible()
    fits()
    assert not errors, errors
    page.close()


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
            expect(page.get_by_role('menu',name='控制台菜单').get_by_role('menuitem')).to_have_count(6)
            page.get_by_role('menuitem',name='AWS 账户').click()
            page.get_by_role('tab',name='真实 AWS 联调').click()
            expect(page.get_by_text('单台 EC2 启动演练',exact=True)).to_be_visible()
            page.get_by_role('button',name=re.compile(r'^检\s*查$')).first.click()
            expect(page.get_by_text('通过 · 123456789012')).to_be_visible()
            page.get_by_role('combobox',name='Linux AMI').click()
            page.get_by_text('Ubuntu 24.04 LTS x86_64 · ami-0001',exact=True).last.click()
            expect(page.get_by_role('combobox',name='Linux AMI')).to_have_value('ami-0001')
            page.get_by_role('combobox',name='子网 ID').click()
            page.get_by_text('subnet-a · vpc-a · us-east-1a',exact=True).last.click()
            page.get_by_role('combobox',name='安全组 ID').click()
            expect(page.get_by_text('Other VPC · sg-b',exact=True)).to_have_count(0)
            page.get_by_text('Test SSH · sg-a',exact=True).last.click()
            expect(page.get_by_role('combobox',name='安全组 ID')).to_have_value('sg-a')
            page.get_by_role('checkbox',name='创建演练专用安全组（仅出站）').check()
            expect(page.get_by_role('combobox',name='安全组 ID')).to_have_count(0)
            with page.expect_response(lambda r:r.url.endswith('/api/live-test/runs') and r.request.method=='POST') as registered:
                page.get_by_role('button',name='登记演练').click()
            assert registered.value.ok, registered.value.text()
            expect(page.get_by_role('button',name='预览创建')).to_be_visible()
            page.get_by_role('menuitem',name='AWS 账户').click()
            def activate(profile):
                row = page.get_by_role('row').filter(has=page.get_by_text(profile,exact=True))
                row.get_by_role('button',name=re.compile(r'^激\s*活$')).click()
                expect(page.get_by_role('banner').get_by_text(profile,exact=True)).to_be_visible()
            activate('default')
            page.get_by_role('tab',name='账户体检').click()
            expect(page.get_by_text('账户体检 · default',exact=True)).to_be_visible()
            page.get_by_role('menuitem',name='实例',exact=True).click()
            expect(page.get_by_role('button',name='批量操作',exact=True)).to_be_disabled()
            page.get_by_role('row').filter(has_text='demo-ec2').get_by_role('checkbox').check()
            page.get_by_role('button',name='批量操作（1）').click()
            expect(page.get_by_role('menuitem',name='核验初始化')).to_be_visible()
            page.keyboard.press('Escape')
            row = page.get_by_role('row').filter(has_text='demo-ec2')
            row.get_by_role('button',name=re.compile(r'^更\s*多$')).click()
            expect(page.get_by_role('menuitem',name='核验初始化')).to_be_hidden()
            expect(page.get_by_role('menuitem',name='停止')).to_be_visible()
            expect(page.get_by_role('menuitem',name='删除')).to_be_visible()
            page.keyboard.press('Escape')
            page.get_by_role('row').filter(has_text='demo-ec2').get_by_role('button',name=re.compile(r'^详\s*情$')).click()
            expect(page.get_by_role('tab',name='网络',exact=True)).to_be_visible()
            page.get_by_role('button',name='查看路由表和网络 ACL').click()
            expect(page.get_by_text('路由表 rtb-a · 子网显式关联',exact=True)).to_be_visible()
            expect(page.get_by_text('网络 ACL acl-a',exact=True)).to_be_visible()
            expect(page.get_by_text('ufw · 运行中',exact=True)).to_be_visible()
            page.get_by_role('tab',name='SSH 密钥',exact=True).click()
            expect(page.get_by_text('绑定至 SSH 连接用户的公钥',exact=True)).to_be_visible()
            expect(page.get_by_text('ufw · 运行中',exact=True)).to_be_hidden()
            page.get_by_text('已校验主机指纹的 SSH',exact=True).click()
            page.get_by_text('AWS Systems Manager',exact=True).last.click()
            expect(page.get_by_role('textbox',name='目标 Linux 用户')).to_be_visible()
            expect(page.get_by_role('button',name='验证另一把私钥并移除此公钥')).to_have_count(0)
            page.get_by_role('tab',name='开机记录',exact=True).click()
            for n in range(1,4):
                expect(page.get_by_text('00000000-0000-0000-0000-'+str(n).zfill(12),exact=True)).to_be_visible()
            page.keyboard.press('Escape')
            page.get_by_role('row').filter(has_text='demo-lightsail').get_by_role('button',name=re.compile(r'^更\s*多$')).click()
            page.get_by_role('menuitem',name='删除').click()
            delete = page.get_by_role('dialog',name='核对操作目标')
            expect(delete.get_by_role('textbox')).to_have_count(0)
            expect(delete.get_by_role('button',name='提交任务')).to_be_disabled()
            delete.get_by_role('checkbox',name='我已核对目标并确认删除').check()
            expect(delete.get_by_role('button',name='提交任务')).to_be_enabled()
            delete.get_by_role('button',name='提交任务').click()
            expect(delete).to_be_hidden()
            page.get_by_role('tab',name='网络与 IP').click()
            expect(page.get_by_text('Lightsail 静态 IP',exact=True)).to_be_visible()
            page.get_by_role('button',name='新建实例').click()
            expect(page.get_by_label('每次开机 Bash 脚本（含首次）')).to_be_visible()
            expect(page.get_by_role('checkbox',name='所有协议 · 公网入站与出站全部放通')).to_be_checked()
            old_catalog = []
            def hold_previous_account_catalog(route):
                query = parse_qs(urlsplit(route.request.url).query)
                if query.get('profile')==['default']:
                    old_catalog.append(route)
                else:
                    route.continue_()
            page.route(re.compile(r'/api/catalog\?'),hold_previous_account_catalog)
            page.get_by_text('全部区域',exact=True).click()
            with page.expect_request(lambda r:'profile=default' in r.url and '/api/catalog?' in r.url):
                page.get_by_text('us-east-1 · 美国（弗吉尼亚）',exact=True).last.click()
            page.get_by_label(re.compile('实例名称')).fill('old-account-name')
            page.get_by_role('banner').get_by_text('default',exact=True).click()
            page.get_by_text('alternate',exact=True).last.click()
            expect(page.get_by_role('banner').get_by_text('alternate',exact=True)).to_be_visible()
            expect(page.get_by_role('button',name='预览目标与配置')).to_be_enabled()
            assert old_catalog, 'The test must hold an earlier account response'
            for route in old_catalog:
                route.fulfill(json={'launch_templates':[{'LaunchTemplateId':'lt-stale','LaunchTemplateName':'Stale account template'}]})
            name = page.get_by_label(re.compile('实例名称'))
            expect(name).to_have_value('')
            name.fill('template-probe')
            page.get_by_text('参数表单',exact=True).click()
            page.get_by_text('AWS Launch Template',exact=True).last.click()
            page.get_by_label('启动模板',exact=True).click()
            expect(page.get_by_text('Stale account template',exact=True)).to_have_count(0)
            page.get_by_text('Fixture Linux v1',exact=True).last.click()
            page.get_by_label('固定版本号').fill('1')
            page.get_by_role('button',name='预览目标与配置').click()
            expect(page.get_by_text('由本次初始化替换',exact=True)).to_be_visible()
            page.get_by_role('dialog',name='核对操作目标').get_by_role('button',name=re.compile(r'^(?:Cancel|取\s*消)$')).click()
            page.get_by_role('checkbox',name=re.compile('沿用固定模板 UserData')).check()
            page.get_by_role('button',name='预览目标与配置').click()
            expect(page.get_by_text('沿用固定版本',exact=True)).to_be_visible()
            dialog = page.get_by_role('dialog',name='核对操作目标')
            expect(dialog.get_by_role('textbox')).to_have_count(0)
            expect(dialog.get_by_role('button',name='提交任务')).to_be_disabled()
            dialog.get_by_role('checkbox',name='我已核对目标并确认创建').check()
            dialog.get_by_role('button',name='提交任务').click()
            expect(page.get_by_role('tab',name='任务中心')).to_have_attribute('aria-selected','true')
            expect(page.get_by_text('queued',exact=True).first).to_be_visible()
            session = page.request.get(url + '/api/session').json()
            template = page.request.post(url + '/api/configurations', headers={'X-AWSCC-CSRF': session['csrf']}, data={
                'kind': 'bootstrap', 'name': '混合启动脚本',
                'payload': {'user_data': 'echo "$AWSCC_INSTANCE_NAME"', 'every_boot': 'echo recurring'},
            })
            assert template.ok, template.text()
            page.get_by_role('menuitem',name='实例',exact=True).click()
            page.get_by_role('button',name='新建实例').click()
            page.get_by_role('combobox',name='云服务').press('ArrowDown')
            page.get_by_text('lightsail',exact=True).last.click()
            page.get_by_label(re.compile('实例名称')).fill('lightsail-firewall-probe, lightsail-batch-probe')
            expect(page.get_by_text('"$AWSCC_INSTANCE_NAME"', exact=True)).to_have_count(2)
            page.get_by_label(re.compile('初始化模板')).click()
            page.get_by_text('混合启动脚本 v1',exact=True).last.click()
            expect(page.get_by_label('首次启动 Bash 脚本')).to_have_value('echo "$AWSCC_INSTANCE_NAME"')
            expect(page.get_by_label('每次开机 Bash 脚本（含首次）')).to_have_value('echo recurring')
            page.get_by_label('套餐',exact=True).click()
            page.get_by_text('Micro · $5/月',exact=True).last.click()
            page.get_by_label('Linux 镜像',exact=True).click()
            page.get_by_text('Debian · debian',exact=True).last.click()
            page.get_by_role('checkbox',name='自定义 IPv4 入站规则').check()
            expect(page.get_by_role('checkbox',name='自定义 IPv6 入站规则')).not_to_be_checked()
            v4 = page.locator('fieldset').filter(has_text='IPv4 防火墙')
            v4.get_by_text('SSH',exact=True).click()
            expect(page.get_by_text('全部协议',exact=True).last).to_be_visible()
            expect(page.get_by_text('全部 ICMP',exact=True).last).to_be_visible()
            page.get_by_text('DNS',exact=True).last.click()
            v4.get_by_role('button',name='添加 IPv4 规则').click()
            v4.get_by_text('SSH',exact=True).click()
            page.get_by_text('全部协议',exact=True).last.click()
            with page.expect_response(lambda r:r.url.endswith('/tasks/preview')) as native_preview:
                page.get_by_role('button',name='预览目标与配置').click()
            for item in native_preview.value.request.post_data_json['items']:
                assert item['options']['bootstrap_id'] == template.json()['id']
                assert item['options']['launch']['every_boot'] == 'echo recurring'
            items = native_preview.value.json()['items']
            assert [item['target']['instance'] for item in items] == ['lightsail-firewall-probe', 'lightsail-batch-probe']
            native_rules = items[0]['lightsail_firewall']
            assert native_rules['ipv6'] is None
            assert [(rule['protocol'],rule['from_port'],rule['to_port']) for rule in native_rules['ipv4']]==[
                ('tcp',53,53),('udp',53,53),('all',0,65535)]
            page.get_by_role('dialog',name='核对操作目标').get_by_role('button',name=re.compile(r'^(?:Cancel|取\s*消)$')).click()
            page.get_by_role('menuitem',name='运维').click()
            page.get_by_role('tab',name='操作审计').click()
            expect(page.get_by_role('tab',name='操作审计')).to_have_attribute('aria-selected','true')
            page.get_by_role('menuitem',name='监控与自动化').click()
            expect(page.get_by_role('tab',name='流量监控')).to_have_attribute('aria-selected','true')
            expect(page.get_by_role('tab',name='触发与通知')).to_be_visible()
            page.get_by_role('tab',name='规则配置').click()
            check_workspace_scroll(page, sidebar=True)
            page.get_by_role('menuitem',name='成本分析').click()
            expect(page.get_by_text('流量费用明细',exact=True)).to_be_visible()
            expect(page.get_by_text('请选择账期并同步',exact=False)).to_be_visible()
            expect(page.get_by_text('月度流量通知与报价',exact=True)).to_be_visible()
            page.get_by_role('button',name='保存规则').click()
            expect(page.get_by_role('button',name=re.compile(r'^暂\s*停$'))).to_be_visible()
            page.get_by_label('频道 ID').fill('@fixture_only')
            page.get_by_label('Bot Token').fill('123456:'+'X'*28)
            page.get_by_role('button',name='保存频道').click()
            page.get_by_role('button',name='发送测试消息').click()
            expect(page.get_by_text('Error: Telegram 投递失败',exact=False)).to_be_visible()
            assert not errors, errors
            page.close()
            mobile_smoke(browser, url)
            browser.close()
            print('Passed browser smoke: desktop workflows and mobile navigation, creation, tasks and rules.')
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__=='__main__':
    main()
