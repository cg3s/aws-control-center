import json
import time
from unittest.mock import patch
import pytest
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi import HTTPException
from controlplane.models import JobRequest
from controlplane import resources


def request(kind='stop', service='lightsail', **options):
    return JobRequest(request_key='request-key-12345', items=[{'kind': kind,
        'target': {'profile': 'default', 'region': 'us-east-1', 'service': service,
                   'instance': 'node' if service == 'lightsail' else 'i-0123456789abcdef0'}, 'options': options}])


def enqueue(web, data):
    preview = web.control_jobs.preview(data, 'tester')
    data.preview_id, data.confirm = preview['preview_id'], preview['confirmation']
    return web.control_jobs.submit(data, 'tester')


def ready(web, identifier):
    with web.db() as c:
        c.execute('UPDATE v2_items SET lease_until=NULL WHERE job_id=?', (identifier,))


def test_bind_public_key_for_linux_user_via_ssm(control):
    web, _, _, aws = control
    key = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    spec = request('bind_key','ec2')
    item = spec.items[0]
    item.public_key, item.key_username = key, 'ubuntu'
    task = enqueue(web,spec)
    aws.send_command.return_value = {'Command':{'CommandId':'cmd-key'}}
    assert web.control_jobs.run_once()
    argv = aws.send_command.call_args.kwargs
    assert argv['InstanceIds'] == [item.target.instance]
    assert 'user=ubuntu' in argv['Parameters']['commands'][0]
    assert 'runuser -u "$user"' in argv['Parameters']['commands'][0]
    ready(web,task['id'])
    aws.get_command_invocation.return_value = {'Status':'InProgress','ResponseCode':-1}
    assert web.control_jobs.run_once()
    ready(web,task['id'])
    aws.get_command_invocation.return_value = {'Status':'Success','ResponseCode':0}
    assert web.control_jobs.run_once()
    recorded = web.control_jobs.detail(task['id'])['items'][0]
    assert recorded['status'] == 'succeeded'
    assert recorded['result']['user'] == 'ubuntu' and recorded['result']['channel'] == 'ssm'
    assert key not in json.dumps(recorded)
    assert aws.send_command.call_count == 1

    item.remove_key = True
    with pytest.raises(HTTPException,match='SSM 仅用于'):
        web.control_jobs.preview(spec,'tester')
    aws.send_command.assert_called_once()


def test_ssm_boot_verification_records_real_exit_code(control):
    web,c,h,aws = control
    task = enqueue(web, request('bootstrap_verify','ec2'))
    aws.send_command.return_value = {'Command':{'CommandId':'cmd-1'}}
    web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['items'][0]['result']['ssm_command']=='cmd-1'
    ready(web,task['id'])
    boot_id = '12345678-1234-1234-1234-123456789012'
    version = '4'*64
    aws.get_command_invocation.return_value = {'Status':'Failed','ResponseCode':42,'StandardOutputContent':
        f'boot_id={boot_id} version={version} boot_time=1000\nstatus=failed instance_id=i-0123456789abcdef0\n'
        'started_at=2026-01-01T00:00:00Z ended_at=2026-01-01T00:00:01Z exit_code=42\n'}
    web.control_jobs.run_once()
    result = web.control_jobs.detail(task['id'])['items'][0]
    assert result['status']=='failed' and result['result']['exit_code']==42
    rows = c.get('/api/boot-records?profile=default&region=us-east-1&instance=i-0123456789abcdef0').json()['items']
    assert len(rows)==1 and rows[0]['boot_id']==boot_id


def test_reboot_waits_for_new_guest_id_even_with_same_boot_timestamp(control):
    web, client, _, aws = control
    instance = 'i-0123456789abcdef0'
    version = '4'*64
    old_boot = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
    new_boot = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
    resource = 'aws/123456789012/us-east-1/ec2/'+instance
    with web.db() as db:
        db.execute('INSERT INTO boot_versions VALUES(?,?)',(resource,version))
        db.execute('INSERT INTO boot_records VALUES(?,?,?,?,?,?,?)',
                   (resource,old_boot,version,'2026-01-01T00:00:00Z','2026-01-01T00:00:01Z','failed',42))
    task = enqueue(web, request('reboot','ec2'))
    assert web.control_jobs.run_once()
    aws.reboot_instances.assert_called_once_with(InstanceIds=[instance])
    aws.send_command.return_value = {'Command':{'CommandId':'cmd-old'}}
    ready(web,task['id'])
    assert web.control_jobs.run_once()
    now = int(time.time())+1
    aws.get_command_invocation.return_value = {'Status':'Failed','ResponseCode':1,'StandardOutputContent':
        f'AWSCC_GUEST_BOOT {old_boot} {now}\nstatus: error\nAWSCC_INIT_FAILED\n'}
    ready(web,task['id'])
    assert web.control_jobs.run_once()
    item = web.control_jobs.detail(task['id'])['items'][0]
    assert item['status']=='verifying' and 'ssm_command' not in item['result']

    aws.send_command.return_value = {'Command':{'CommandId':'cmd-new'}}
    ready(web,task['id'])
    assert web.control_jobs.run_once()
    aws.get_command_invocation.return_value = {'Status':'Success','ResponseCode':0,'StandardOutputContent':
        f'AWSCC_GUEST_BOOT {new_boot} {now}\n'
        f'boot_id={new_boot} version={version} boot_time={now}\nstatus=succeeded instance_id={instance}\n'
        'started_at=2026-01-01T00:00:02Z ended_at=2026-01-01T00:00:03Z exit_code=0\n'}
    ready(web,task['id'])
    assert web.control_jobs.run_once()
    item = web.control_jobs.detail(task['id'])['items'][0]
    assert item['status']=='succeeded' and item['result']['boot_id']==new_boot
    aws.reboot_instances.assert_called_once()
    result = client.get('/api/boot-records?profile=default&region=us-east-1&instance='+instance)
    assert {r['boot_id'] for r in result.json()['items']}=={old_boot,new_boot}


def test_boot_verification_reports_cloud_init_failure(control):
    web, _, _, aws = control
    task = enqueue(web, request('bootstrap_verify','ec2'))
    aws.send_command.return_value = {'Command':{'CommandId':'cmd-1'}}
    assert web.control_jobs.run_once()
    ready(web,task['id'])
    aws.get_command_invocation.return_value = {'Status':'Failed','ResponseCode':1,'StandardOutputContent':
        'AWSCC_GUEST_BOOT aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa 1000\nstatus: error\nAWSCC_INIT_FAILED\n'}
    assert web.control_jobs.run_once()
    result = web.control_jobs.detail(task['id'])['items'][0]
    assert result['status']=='failed'
    assert result['result']['bootstrap_status']=='cloud-init 首次初始化失败'


def test_boot_verification_stops_if_instance_terminates_after_enqueue(control):
    web, _, _, aws = control
    task = enqueue(web, request('bootstrap_verify','ec2'))
    guest = aws.describe_instances.return_value['Reservations'][0]['Instances'][0]
    guest['State']['Name'] = 'terminated'
    assert web.control_jobs.run_once()
    result = web.control_jobs.detail(task['id'])['items'][0]
    assert result['status']=='failed' and result['result']['state']=='terminated'
    aws.send_command.assert_not_called()


def test_preview_confirmation_idempotency_and_eventual_state(control):
    web, c, h, aws = control
    data = request()
    assert c.post('/api/tasks/preview', json=data.model_dump()).status_code == 403
    preview = c.post('/api/tasks/preview', json=data.model_dump(), headers=h).json()
    data.preview_id = preview['preview_id']
    assert c.post('/api/tasks', json=data.model_dump(), headers=h).status_code == 400
    data.confirm = 'EXECUTE'
    first = c.post('/api/tasks', json=data.model_dump(), headers=h)
    assert first.status_code == 200, first.text
    identifier = first.json()['id']
    assert c.post('/api/tasks', json=data.model_dump(), headers=h).json()['id'] == identifier
    assert web.control_jobs.run_once()
    aws.stop_instance.assert_called_once_with(instanceName='node')
    assert web.control_jobs.detail(identifier)['items'][0]['status'] == 'submitted'
    aws.get_instance.return_value['instance']['state']['name'] = 'stopped'
    ready(web, identifier)
    assert web.control_jobs.run_once()
    assert web.control_jobs.detail(identifier)['status'] == 'succeeded'
    assert aws.stop_instance.call_count == 1


@pytest.mark.parametrize('change', ['items', 'expired', 'actor'])
def test_preview_is_bound_and_expires(control, change):
    web, _, _, _ = control
    data = request()
    preview = web.control_jobs.preview(data, 'tester')
    data.preview_id, data.confirm = preview['preview_id'], 'EXECUTE'
    actor = 'other' if change == 'actor' else 'tester'
    if change == 'items':
        data.items[0].target.instance = 'other'
    if change == 'expired':
        with patch('controlplane.jobs.time.time', return_value=time.time()+1000):
            with pytest.raises(HTTPException): web.control_jobs.submit(data, actor)
        return
    with pytest.raises(HTTPException): web.control_jobs.submit(data, actor)


def test_duplicate_and_oversize_batches_rejected(control):
    web, _, _, _ = control
    data = request()
    data.items.append(data.items[0])
    with pytest.raises(HTTPException): web.control_jobs.preview(data, 'tester')


def test_ambiguous_write_never_retried(control):
    web, _, _, aws = control
    task = enqueue(web, request())
    aws.stop_instance.side_effect = TimeoutError()
    assert web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'unknown'
    assert not web.control_jobs.run_once()
    assert aws.stop_instance.call_count == 1


def test_worker_crash_requires_verification(control):
    web, _, _, aws = control
    task = enqueue(web, request())
    with web.db() as c:
        c.execute("UPDATE v2_items SET status='running',lease_until=0 WHERE job_id=?", (task['id'],))
    assert not web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'unknown'
    aws.stop_instance.assert_not_called()


def test_generation_and_identity_changes_block_mutations(control):
    web, _, _, aws = control
    task = enqueue(web, request())
    aws.get_instance.return_value['instance']['createdAt'] = 'replacement'
    web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'failed'
    aws.stop_instance.assert_not_called()


def test_cancel_only_unsubmitted(control):
    web, _, _, aws = control
    task = enqueue(web, request())
    assert web.control_jobs.cancel(task['id'], 'tester')['status'] == 'canceled'
    assert not web.control_jobs.run_once()
    aws.stop_instance.assert_not_called()


def test_delete_protection_and_confirmation(control):
    web, c, h, aws = control
    aws.describe_instance_attribute.return_value = {'DisableApiTermination': {'Value': True}}
    assert c.post('/api/tasks/preview', json=request('delete', 'ec2').model_dump(), headers=h).status_code == 409
    aws.describe_instance_attribute.return_value = {'DisableApiTermination': {'Value': False}}
    task = enqueue(web, request('delete', 'ec2'))
    web.control_jobs.run_once()
    aws.terminate_instances.assert_called_once_with(InstanceIds=['i-0123456789abcdef0'])
    aws.describe_instances.side_effect = ClientError({'Error': {'Code': 'InvalidInstanceID.NotFound'}}, 'DescribeInstances')
    ready(web, task['id']); web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'succeeded'


@pytest.mark.parametrize('service', ['ec2', 'lightsail'])
def test_confirmed_deletion_hides_stale_inventory_but_keeps_replacements(control, monkeypatch, service):
    web, client, _, aws = control
    job = request('delete', service)
    instance = job.items[0].target.instance
    instance_generation = instance if service == 'ec2' else 'arn:node/2026-11-01'
    cached = {'id': instance, 'profile': 'default', 'name': instance, 'region': 'us-east-1',
              'service': service, 'state': 'running', 'generation': instance_generation}
    monkeypatch.setattr(web, 'instances', lambda **kwargs: {'items': [cached], 'errors': []})
    resources.refresh_profile(web, 'default')

    queued = enqueue(web, job)
    identifier = queued['id']
    web.control_jobs.run_once()
    assert client.get('/api/resources').json()['total'] == 1

    if service == 'ec2':
        aws.describe_instances.return_value['Reservations'][0]['Instances'][0]['State']['Name'] = 'terminated'
    else:
        aws.get_instance.side_effect = ClientError({'Error': {'Code': 'NotFoundException'}}, 'GetInstance')
    ready(web, identifier)
    web.control_jobs.run_once()
    assert web.control_jobs.detail(identifier)['status'] == 'succeeded'

    # Both the existing cache and a scan that still returns stale AWS data hide the deleted instance.
    assert client.get('/api/resources').json()['items'] == []
    resources.refresh_profile(web, 'default')
    assert client.get('/api/dashboard/summary').json()['total'] == 0
    if service == 'lightsail':
        cached['generation'] = 'arn:node/2026-11-02'
        resources.refresh_profile(web, 'default')
        assert client.get('/api/resources').json()['items'][0]['generation'] == cached['generation']


def test_lightsail_create_encryption_and_ownership(control, monkeypatch):
    web, _, _, aws = control
    monkeypatch.setattr(resources, 'catalog', lambda *a: {'bundles': [{'id': 'micro', 'price_usd_per_month': 5}],
                  'blueprints': [{'id': 'debian'}], 'zones': ['us-east-1a']})
    aws.get_instance.side_effect = ClientError({'Error': {'Code': 'NotFoundException'}}, 'GetInstance')
    data = request('create', bundle_id='micro', blueprint_id='debian', launch={'root_password': 'very-secret-root-password', 'user_data': 'echo bootstrap-secret'})
    task = enqueue(web, data)
    assert 'very-secret-root-password' not in json.dumps(task)
    assert 'bootstrap-secret' not in json.dumps(task)
    with web.db() as c:
        row = c.execute('SELECT payload FROM v2_items').fetchone()
        assert b'bootstrap-secret' not in row[0]
        assert 'very-secret-root-password' not in web.vault().decrypt(row[0]).decode()
    web.control_jobs.run_once()
    args = aws.create_instances.call_args.kwargs
    assert 'userData' in args and 'very-secret-root-password' not in args['userData']
    assert args['tags'][0]['key'] == 'awscc-task'
    aws.get_instance.side_effect = None
    aws.get_instance.return_value = {'instance': {'name': 'node', 'state': {'name': 'running'}, 'tags': args['tags']}}
    ready(web, task['id']); web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'succeeded'


def test_ec2_create_uses_fixed_client_token(control):
    web, _, _, aws = control
    aws.describe_images.return_value = {'Images': [{'ImageId': 'ami-1', 'State': 'available', 'Architecture': 'x86_64', 'RootDeviceName': '/dev/sda1', 'RootDeviceType': 'ebs'}]}
    aws.describe_instance_types.return_value = {'InstanceTypes': [{'ProcessorInfo': {'SupportedArchitectures': ['x86_64']}}]}
    aws.describe_subnets.return_value = {'Subnets': [{'VpcId': 'vpc-1'}]}
    aws.describe_security_groups.return_value = {'SecurityGroups': [{'VpcId': 'vpc-1'}]}
    aws.run_instances.return_value = {'Instances': [{'InstanceId': 'i-0123456789abcdef0'}]}
    data = request('create', image_id='ami-1', instance_type='t3.micro', subnet_id='subnet-1', security_group_ids=['sg-1'])
    data.items[0].target.service = 'ec2'
    task = enqueue(web, data)
    web.control_jobs.run_once()
    args = aws.run_instances.call_args.kwargs
    assert args['ClientToken'] == task['items'][0]['id']
    assert args['NetworkInterfaces'][0]['Groups'] == ['sg-1']
    assert args['MetadataOptions']['HttpTokens'] == 'required'
    ready(web, task['id']); web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'succeeded'


@pytest.mark.parametrize('service', ['ec2', 'lightsail'])
def test_batch_create_passes_each_instance_name_to_first_boot_script(control, monkeypatch, service):
    web, _, _, aws = control
    launch = {'user_data': 'printf "%s\\n" "$AWSCC_INSTANCE_NAME"'}
    if service == 'ec2':
        aws.describe_images.return_value = {'Images': [{
            'State': 'available', 'Architecture': 'x86_64', 'RootDeviceName': '/dev/sda1', 'RootDeviceType': 'ebs',
        }]}
        aws.describe_instance_types.return_value = {'InstanceTypes': [{'ProcessorInfo': {'SupportedArchitectures': ['x86_64']}}]}
        aws.describe_subnets.return_value = {'Subnets': [{'VpcId': 'vpc-1'}]}
        aws.describe_security_groups.return_value = {'SecurityGroups': [{'VpcId': 'vpc-1'}]}
        aws.run_instances.side_effect = [
            {'Instances': [{'InstanceId': instance}]} for instance in ('i-00000000000000001', 'i-00000000000000002')
        ]
        job = request('create', service, image_id='ami-1', instance_type='t3.micro',
                      subnet_id='subnet-1', security_group_ids=['sg-1'], launch=launch)
    else:
        monkeypatch.setattr(resources, 'catalog', lambda *args: {
            'bundles': [{'id': 'micro', 'price_usd_per_month': 5}], 'blueprints': [{'id': 'debian'}], 'zones': ['us-east-1a'],
        })
        aws.get_instance.side_effect = ClientError({'Error': {'Code': 'NotFoundException'}}, 'GetInstance')
        job = request('create', service, bundle_id='micro', blueprint_id='debian', launch=launch)

    job.items[0].target.instance = 'web-01'
    second = job.items[0].model_copy(deep=True)
    second.target.instance = 'web-02'
    job.items.append(second)
    enqueue(web, job)
    assert web.control_jobs.run_once()
    assert web.control_jobs.run_once()

    calls = aws.run_instances.call_args_list if service == 'ec2' else aws.create_instances.call_args_list
    assert len(calls) == 2
    for call, expected in zip(calls, ('web-01', 'web-02')):
        if service == 'ec2':
            tags = {tag['Key']: tag['Value'] for tag in call.kwargs['TagSpecifications'][0]['Tags']}
            assert tags['Name'] == expected
            script = json.loads(call.kwargs['UserData'].split('\n', 1)[1])['write_files'][0]['content']
        else:
            assert call.kwargs['instanceNames'] == [expected]
            script = call.kwargs['userData']
        assert f'AWSCC_INSTANCE_NAME={expected} bash /var/lib/awscc/launch.sh\n' in script


def test_automation_pause_blocks_queued_mutations(control):
    web, c, h, aws = control
    prepared = web.control_jobs.prepare(request().items[0])
    task = web.control_jobs.enqueue([prepared], 'event-test-key', 'event-test', 'automation')
    assert c.post('/api/automation/pause?paused=true', headers=h).status_code == 200
    assert not web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'queued'
    aws.stop_instance.assert_not_called()
    c.post('/api/automation/pause?paused=false', headers=h)
    web.control_jobs.run_once()
    aws.stop_instance.assert_called_once()


def test_idempotency_conflict_is_enforced_inside_transaction(control):
    web,_,_,_=control
    prepared=web.control_jobs.prepare(request().items[0])
    web.control_jobs.enqueue([prepared],'same-key','original','tester')
    with pytest.raises(HTTPException) as exc:
        web.control_jobs.enqueue([prepared],'same-key','different','tester')
    assert exc.value.status_code==409


def test_concurrent_workers_never_submit_same_item_twice(control):
    from concurrent.futures import ThreadPoolExecutor
    web,_,_,aws=control
    task=enqueue(web,request())
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _:web.control_jobs.run_once(),range(4)))
    assert web.control_jobs.detail(task['id'])['items'][0]['status']=='submitted'
    aws.stop_instance.assert_called_once()


def test_aws_server_error_is_ambiguous_not_safe_to_retry(control):
    web,_,_,aws=control
    task=enqueue(web,request())
    aws.stop_instance.side_effect=ClientError({'Error':{'Code':'InternalError'},'ResponseMetadata':{'HTTPStatusCode':500}},'StopInstance')
    web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status']=='unknown'
    assert not web.control_jobs.run_once()
    aws.stop_instance.assert_called_once()


@pytest.mark.parametrize('code,http,status',[('NotFoundException',400,200),('ServiceException',404,200),('ServiceException',400,502)])
def test_lightsail_not_found_formats_are_handled_precisely(control,monkeypatch,code,http,status):
    web,c,h,aws=control
    monkeypatch.setattr(resources,'catalog',lambda *args:{'bundles':[{'id':'micro','price_usd_per_month':5}],'blueprints':[{'id':'debian'}],'zones':['us-east-1a']})
    aws.get_instance.side_effect=ClientError({'Error':{'Code':code},'ResponseMetadata':{'HTTPStatusCode':http}},'GetInstance')
    data=request('create',bundle_id='micro',blueprint_id='debian')
    assert c.post('/api/tasks/preview',headers=h,json=data.model_dump()).status_code==status
    aws.create_instances.assert_not_called()


def test_duplicate_aliases_cannot_create_duplicate_resource_operations(control,monkeypatch):
    web,_,_,_=control
    monkeypatch.setattr(web,'base_profiles',lambda:['default','alias'])
    data=request()
    other=data.items[0].model_copy(deep=True)
    other.target.profile='alias'
    data.items.append(other)
    with pytest.raises(HTTPException) as exc:
        web.control_jobs.preview(data,'tester')
    assert exc.value.status_code==400
