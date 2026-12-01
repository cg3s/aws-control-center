import base64
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from controlplane.models import Launch
from controlplane.bootstrap import BOOT_RUNNER, BOOT_UNIT, lightsail_shell, render
from passlib.hash import sha512_crypt


def public_key():
    return Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()


def test_password_is_hashed_and_ssh_options_are_independent():
    source = render(Launch(root_password='a-strong-password-1234'), 'ec2')
    assert 'a-strong-password-1234' not in source
    config = json.loads(source.split('\n', 1)[1])
    script = config['write_files'][0]
    assert script['permissions'] == '0700' and config['runcmd'] == [['/bin/bash', script['path']]]
    assert config['disable_root'] is True and config['users'] == ['default']
    assert 'PermitRootLogin no' in script['content'] and 'PasswordAuthentication no' in script['content']


@pytest.mark.parametrize('launch', [dict(root_password='short'), dict(ssh_public_key='private-key'), dict(root_login='key'),
    dict(root_login='password',root_password='a-strong-password-1234'), dict(root_login='password', password_auth=True),
    dict(root_password='a-strong-password-1234', password_auth=True)])
def test_invalid_initialization_rejected(launch):
    with pytest.raises(HTTPException): render(Launch(**launch), 'ec2')


def test_default_and_regular_user_public_keys():
    key = public_key()
    data = json.loads(render(Launch(ssh_public_key=key), 'ec2').split('\n',1)[1])
    assert data['ssh_authorized_keys'] == [key]
    data = json.loads(render(Launch(ssh_public_key=key,username='operator'), 'ec2').split('\n',1)[1])
    assert data['users'][1]['name'] == 'operator'
    assert data['users'][1]['ssh_authorized_keys'] == [key]
    assert f'login_keys={shlex.quote(key)}' in render(Launch(ssh_public_key=key), 'lightsail')
    assert 'extra_user=operator' in render(Launch(ssh_public_key=key, username='operator'), 'lightsail')


def test_ec2_userdata_size_is_checked_after_encoding():
    with pytest.raises(HTTPException): render(Launch(user_data='x'*20000), 'ec2')
    assert render(Launch(user_data='x'*20000), 'lightsail')


def test_recurring_script_installed_after_first_initialization():
    launch = Launch(user_data='echo first', every_boot='echo recurring\r\n')
    config = json.loads(render(launch, 'ec2').split('\n',1)[1])
    files = {entry['path']: entry['content'] for entry in config['write_files']}
    assert files['/var/lib/awscc/every-boot.sh'] == 'echo recurring\n'
    init = files['/var/lib/cloud/awscc-init.sh']
    assert init.index('bash /var/lib/awscc/launch.sh') < init.index('touch /var/lib/awscc/ready')
    assert 'systemctl start --no-block awscc-boot.service' in init
    assert 'WantedBy=multi-user.target' in files['/etc/systemd/system/awscc-boot.service']
    with pytest.raises(HTTPException): render(Launch(every_boot='if true; then'), 'ec2')


def test_lightsail_installs_recurring_files_before_enabling_the_service():
    launch = Launch(user_data='echo first', every_boot='echo "$AWSCC_INSTANCE_NAME"\r\n')
    init = render(launch, 'lightsail', instance_name='web-01')
    paths = ['/var/lib/awscc/every-boot.sh', '/var/lib/awscc/boot-runner.sh', '/etc/systemd/system/awscc-boot.service']
    contents = ['echo "$AWSCC_INSTANCE_NAME"\n', BOOT_RUNNER, BOOT_UNIT]
    last = init.index('bash /var/lib/awscc/launch.sh')
    for path, body, mode in zip(paths, contents, ['0700', '0700', '0644']):
        data = base64.b64encode(body.encode()).decode()
        written = init.index(f'printf %s {data} | base64 -d > {path}\nchmod {mode} {path}')
        assert written > last
        last = written
    name = init.index("printf '%s\\n' web-01 > /var/lib/awscc/instance-name")
    assert last < name < init.index('systemctl enable awscc-boot.service')
    assert init.index('touch /var/lib/awscc/ready') < init.index('systemctl start --no-block awscc-boot.service')


def test_password_template_applies_auth_policy_on_launch(control, monkeypatch):
    from botocore.exceptions import ClientError
    from controlplane import resources
    from test_tasks import enqueue, request

    web, client, headers, aws = control
    key = public_key()
    password = 'test-instance-password-123'
    template = client.post('/api/configurations', headers=headers, json={'kind': 'bootstrap', 'name': 'root-ssh', 'payload': {
        'root_login': 'password', 'password_auth': True, 'ssh_public_key': key,
    }})
    assert template.status_code == 200, template.text
    assert 'root_password' not in template.json()['payload']
    monkeypatch.setattr(resources, 'catalog', lambda *args: {'bundles': [{'id': 'micro', 'price_usd_per_month': 5}],
                        'blueprints': [{'id': 'debian'}], 'zones': ['us-east-1a']})
    aws.get_instance.side_effect = ClientError({'Error': {'Code': 'NotFoundException'}}, 'GetInstance')

    job = request('create', bundle_id='micro', blueprint_id='debian', bootstrap_id=template.json()['id'])
    missing = client.post('/api/tasks/preview', headers=headers, json=job.model_dump(exclude_unset=True))
    assert missing.status_code == 400
    job.items[0].options.launch = Launch(root_password=password)
    # Simulate the HTTP request including only the per-launch password override.
    preview = client.post('/api/tasks/preview', headers=headers, json=job.model_dump(exclude_unset=True))
    assert preview.json()['items'][0]['ssh_policy'] == {'root_login': 'password', 'password_auth': True, 'root_password_set': True}
    assert password not in preview.text
    enqueue(web, job)
    assert web.control_jobs.run_once()
    user_data = aws.create_instances.call_args.kwargs['userData']
    assert password not in user_data
    assert user_data.startswith('#!/bin/sh\nset +x\n/bin/bash -s <<\'AWSCC_LIGHTSAIL_BASH\'')
    assert f'root_keys={shlex.quote(key)}' in user_data
    password_assignment = next(line for line in user_data.splitlines() if line.startswith('root_password_hash='))
    assert sha512_crypt.verify(password, shlex.split(password_assignment)[0].split('=', 1)[1])
    assert 'PermitRootLogin yes' in user_data and 'AuthenticationMethods any' in user_data


@pytest.mark.parametrize('service', ['ec2', 'lightsail'])
@pytest.mark.parametrize('password_applied', [True, False])
def test_bootstrap_applies_root_password_and_key_before_ssh_reload(tmp_path, service, password_applied):
    bash = shutil.which('bash')
    if os.name == 'nt':
        git = shutil.which('git')
        git_bash = Path(git).parent.parent / 'bin' / 'bash.exe' if git else None
        bash = str(git_bash) if git_bash and git_bash.is_file() else None
    if not bash:
        pytest.skip('Linux Bash or Git Bash is required to execute the launch script')

    root = tmp_path / 'root'
    (root / '.ssh').mkdir(parents=True)
    key = public_key()
    vendor_key = f'command="echo vendor redirect" {key}'
    keys = root / '.ssh' / 'authorized_keys'
    keys.write_text(vendor_key + '\n', encoding='utf-8')
    sshd_config = tmp_path / 'sshd_config'
    sshd_config.write_text('PermitRootLogin no\nAuthenticationMethods publickey\n', encoding='utf-8')
    password = '  Test! $root:pass  '
    launch = Launch(root_password=password, root_login='password', password_auth=True, ssh_public_key=key)
    source = render(launch, service)
    script = json.loads(source.split('\n', 1)[1])['write_files'][0]['content'] if service == 'ec2' else source
    script = script.replace('/etc/ssh/sshd_config', './sshd_config').replace('/run/sshd', './run/sshd')
    system_commands = r'''
chpasswd() {
    test "$1" = -e
    cut -d: -f2 > root-hash
}
getent() {
    if [ "$1" = passwd ]; then
        printf 'root:x:0:0:root:%s/root:/bin/bash\n' "$PWD"
    else
        printf 'root:%s:20500:0:99999:7:::\n' "$(cat root-hash)"
    fi
}
runuser() { shift 3; "$@"; }
sshd() {
    grep -qx 'PermitRootLogin yes' "$3"
    grep -qx '    AuthenticationMethods any' "$3"
    if [ "$1" = -T ]; then
        printf '%s\n' 'permitrootlogin yes' 'passwordauthentication yes' 'pubkeyauthentication yes' 'authenticationmethods any'
    fi
}
systemctl() {
    if [ "$1" = reload ]; then
        test -s root-hash
        echo reloaded > ssh-result
    fi
}
'''
    if not password_applied:
        system_commands += "chpasswd() { cat >/dev/null; printf '!\\n' > root-hash; }\n"
    system_commands += 'export -f chpasswd getent runuser sshd systemctl\n'
    result = subprocess.run([bash, '--noprofile', '--norc', '-s'], input=system_commands + script,
                            cwd=tmp_path, encoding='utf-8', capture_output=True, timeout=15)
    output = result.stdout + result.stderr
    installed_hash = (tmp_path / 'root-hash').read_text(encoding='utf-8').strip()
    assert password not in output
    if password_applied:
        assert result.returncode == 0, result.stderr
        assert installed_hash not in output and sha512_crypt.verify(password, installed_hash)
        assert keys.read_text(encoding='utf-8').splitlines() == [key, vendor_key]
        assert (tmp_path / 'ssh-result').exists()
        assert 'AWSCC: Initialization complete' in result.stdout
    else:
        assert result.returncode != 0
        assert 'Root password hash was not applied' in result.stderr
        assert not (tmp_path / 'ssh-result').exists()


@pytest.mark.parametrize('exit_code', [0, 17])
def test_lightsail_launch_switches_to_bash_when_provider_prepends_posix_shell(exit_code):
    dash = shutil.which('dash')
    if not dash or not Path('/bin/bash').is_file():
        pytest.skip('Dash and Bash are required to reproduce the Lightsail Debian launch')
    provider_script = '#!/bin/sh\n: Lightsail provider setup\n'
    body = ("#!/bin/bash\nset -Eeuo pipefail\n"
            "[[ -n $BASH_VERSION ]] && printf 'Bash initialization\\n'\n"
            f'exit {exit_code}\n')
    simulated = provider_script + lightsail_shell(body)
    result = subprocess.run([dash], input=simulated, text=True, capture_output=True, timeout=10)
    assert result.returncode == exit_code
    assert result.stdout == 'Bash initialization\n'


def test_bootstrap_template_edit_updates_original_and_rejects_stale_writes(control):
    _, client, headers, _ = control
    key = public_key()
    saved = client.post('/api/configurations', headers=headers, json={
        'kind': 'bootstrap', 'name': 'original', 'payload': {'username': 'operator', 'ssh_public_key': key},
    }).json()
    path = '/api/configurations/' + saved['id']
    changes = {'name': 'edited', 'version': saved['version'], 'payload': {
        'ssh_public_key': key, 'root_login': 'password', 'password_auth': True, 'user_data': 'echo ready',
        'firewall_rules': [{'protocol': 'tcp', 'from_port': 22, 'to_port': 22, 'cidr': '203.0.113.5/32'}],
    }}
    rejected = client.put(path, headers=headers, json={**changes, 'payload': {
        **changes['payload'], 'root_password': 'instance-only-password',
    }})
    assert rejected.status_code == 400 and 'instance-only-password' not in rejected.text
    response = client.put(path, headers=headers, json=changes)
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited['id'] == saved['id'] and edited['created_at'] == saved['created_at']
    assert edited['version'] == saved['version'] + 1 and edited['name'] == 'edited'
    assert edited['payload'] == {**changes['payload'], 'username': ''}
    assert client.put(path, headers=headers, json={**changes, 'name': 'stale'}).status_code == 409
    assert client.get('/api/configurations?kind=bootstrap').json()['items'] == [edited]


def test_bootstrap_template_edit_preserves_prepared_task(control, monkeypatch):
    from botocore.exceptions import ClientError
    from controlplane import firewall, resources
    from test_tasks import ready, request

    web, client, headers, aws = control
    original_rule = {'protocol': 'tcp', 'from_port': 22, 'to_port': 22, 'cidr': '203.0.113.5/32'}
    saved = client.post('/api/configurations', headers=headers, json={
        'kind': 'bootstrap', 'name': 'initial', 'payload': {
            'user_data': 'echo original', 'every_boot': 'echo recurring', 'firewall_rules': [original_rule],
        },
    }).json()
    assert saved['payload']['every_boot'] == 'echo recurring'
    monkeypatch.setattr(resources, 'catalog', lambda *args: {'bundles': [{'id': 'micro', 'price_usd_per_month': 5}],
                        'blueprints': [{'id': 'debian'}], 'zones': ['us-east-1a']})
    aws.get_instance.side_effect = ClientError({'Error': {'Code': 'NotFoundException'}}, 'GetInstance')
    job = request('create', bundle_id='micro', blueprint_id='debian', bootstrap_id=saved['id'])
    preview = web.control_jobs.preview(job, 'tester')
    updated_rule = {**original_rule, 'cidr': '203.0.113.8/32'}
    edited = client.put('/api/configurations/' + saved['id'], headers=headers, json={
        'name': saved['name'], 'version': saved['version'], 'payload': {'user_data': 'echo updated', 'firewall_rules': [updated_rule]},
    })
    assert edited.status_code == 200, edited.text
    assert preview['items'][0]['firewall_rules'] == [original_rule]
    assert web.control_jobs.preview(job, 'tester')['items'][0]['firewall_rules'] == [updated_rule]

    job.preview_id, job.confirm = preview['preview_id'], preview['confirmation']
    task = web.control_jobs.submit(job, 'tester')
    assert web.control_jobs.run_once()
    user_data = aws.create_instances.call_args.kwargs['userData']
    assert base64.b64encode(b'echo original').decode() in user_data
    assert base64.b64encode(b'echo updated').decode() not in user_data
    assert base64.b64encode(b'echo recurring').decode() in user_data
    assert 'systemctl enable awscc-boot.service' in user_data

    args = aws.create_instances.call_args.kwargs
    aws.get_instance.side_effect = None
    aws.get_instance.return_value = {'instance': {'name': 'node', 'state': {'name': 'running'}, 'tags': args['tags']}}
    aws.get_instance_port_states.return_value = {'portStates': firewall.lightsail_ports([original_rule])}
    ready(web, task['id'])
    assert web.control_jobs.run_once()
    finished = web.control_jobs.detail(task['id'])
    assert finished['status'] == 'succeeded'
    assert finished['items'][0]['result']['firewall_status'] == 'applied'
    aws.send_command.assert_not_called()
