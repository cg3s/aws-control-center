import json

import pytest
from botocore.exceptions import ClientError

from controlplane.live_runs import PUBLIC_IMAGES, expire


def test_live_image_catalog_resolves_only_supported_public_parameters(control, monkeypatch):
    web, client, _, aws = control
    path = '/api/live-test/images?profile=default&region=us-east-1'
    assert client.get(path).status_code == 404
    monkeypatch.setattr(web,'LIVE_TEST',True)
    ubuntu, al2023 = PUBLIC_IMAGES
    aws.get_parameters.return_value = {'Parameters': [
        {'Name': ubuntu, 'Value': 'ami-abcdef'},
        {'Name': al2023, 'Value': 'ami-123456'},
        {'Name': '/unexpected', 'Value': 'do not expose'},
    ]}
    assert client.get(path).json()['items'] == [
        {'id':'ami-abcdef','name':PUBLIC_IMAGES[ubuntu]},
        {'id':'ami-123456','name':PUBLIC_IMAGES[al2023]},
    ]
    aws.get_parameters.assert_called_once_with(Names=list(PUBLIC_IMAGES))


@pytest.fixture
def exercise(control,monkeypatch):
    web,client,h,aws = control
    monkeypatch.setattr(web,'LIVE_TEST',True)
    aws.describe_images.return_value = {'Images':[{'ImageId':'ami-aaa','State':'available','Architecture':'x86_64',
        'RootDeviceName':'/dev/xvda','RootDeviceType':'ebs'}]}
    aws.describe_subnets.return_value = {'Subnets':[{'VpcId':'vpc-a'}]}
    aws.describe_instance_types.return_value = {'InstanceTypes':[{'ProcessorInfo':{'SupportedArchitectures':['x86_64']}}]}
    aws.describe_security_groups.return_value = {'SecurityGroups':[{'GroupId':'sg-a','VpcId':'vpc-a'}]}
    spec = {'profile':'default','region':'us-east-1','image_id':'ami-aaa','instance_type':'t3.micro',
            'subnet_id':'subnet-a','security_group_id':'sg-a'}
    response = client.post('/api/live-test/runs',headers=h,json=spec)
    assert response.is_success,response.text
    return response.json()['id']


@pytest.mark.parametrize('after_queue',[False, True])
def test_live_create_cannot_start_after_expiry(control,exercise,after_queue):
    web,client,h,aws = control
    preview = client.post('/api/live-test/runs/'+exercise+'/preview?stage=create',headers=h)
    req = preview.json()['request'] | {'confirm':'EXECUTE'}
    if after_queue:
        assert client.post('/api/tasks',headers=h,json=req).is_success
    with web.db() as db:
        db.execute('UPDATE live_runs SET expires=0 WHERE id=?',(exercise,))
    if after_queue:
        assert web.control_jobs.run_once()
        steps = client.get('/api/live-test/runs?profile=default').json()['items'][0]['steps']
        assert steps['create']['status']=='failed'
        assert '已到期' in steps['create']['error']
    else:
        assert client.post('/api/tasks',headers=h,json=req).status_code==409
    aws.run_instances.assert_not_called()


def test_live_run_creates_only_after_confirm_and_pins_ownership(control,exercise):
    web,client,h,aws = control
    run_id = exercise
    path = '/api/live-test/runs/'+run_id+'/preview'
    preview = client.post(path+'?stage=create',headers=h)
    assert preview.is_success,preview.text
    aws.run_instances.assert_not_called()
    req = preview.json()['request']
    assert client.post('/api/tasks',headers=h,json=req).status_code==400
    req['confirm']='EXECUTE'
    generic = client.post('/api/tasks/preview',headers=h,json=req)
    assert generic.is_success
    assert client.post('/api/tasks',headers=h,json=req | {'preview_id':generic.json()['preview_id']}).status_code==409
    submitted = client.post('/api/tasks',headers=h,json=req)
    assert submitted.is_success,submitted.text
    instance = 'i-0123456789abcdef0'
    aws.run_instances.return_value = {'Instances':[{'InstanceId':instance}]}
    web.control_jobs.run_once()
    aws.run_instances.assert_called_once()
    assert client.post(path+'?stage=create',headers=h).status_code==409
    assert client.post(path+'?stage=reboot',headers=h).status_code==409
    assert client.post(path+'?stage=delete',headers=h).status_code==409
    guest = aws.describe_instances.return_value['Reservations'][0]['Instances'][0]
    guest['Tags']=[{'Key':'awscc-live-run','Value':run_id}]
    guest['BlockDeviceMappings']=[{'DeviceName':'/dev/xvda','Ebs':{'VolumeId':'vol-a','DeleteOnTermination':True}}]
    guest['SecurityGroups']=[{'GroupId':'sg-a'}]
    cleanup = client.post(path+'?stage=delete',headers=h)
    assert cleanup.is_success,cleanup.text
    assert cleanup.json()['preview']['confirmation']=='DELETE'
    runs = client.get('/api/live-test/runs?profile=default').json()['items']
    assert runs[0]['steps']['create']['result']['instance_id']==instance
    assert client.post('/api/account-settings',headers=h,json={'profile':'default','enabled':False}).status_code==409

    req = cleanup.json()['request'] | {'confirm':'DELETE'}
    assert client.post('/api/tasks',headers=h,json=req).is_success
    aws.terminate_instances.side_effect = ClientError({'Error':{'Code':'UnauthorizedOperation'}},'TerminateInstances')
    web.control_jobs.run_once()
    guest['BlockDeviceMappings']=[]
    retry = client.post(path+'?stage=delete',headers=h).json()['request'] | {'confirm':'DELETE'}
    assert retry['request_key'].endswith('/delete/2')
    assert retry['items'][0]['target']['instance']==instance
    response = client.post('/api/tasks',headers=h,json=retry)
    assert response.is_success,response.text
    aws.terminate_instances.side_effect = None
    web.control_jobs.run_once()
    guest['State']={'Name':'terminated'}
    with web.db() as db:
        db.execute('UPDATE v2_items SET lease_until=NULL WHERE job_id=?',(response.json()['id'],))
    web.control_jobs.run_once()
    aws.describe_volumes.side_effect = ClientError({'Error':{'Code':'InvalidVolume.NotFound'}},'DescribeVolumes')
    inspect = client.post('/api/live-test/runs/'+run_id+'/inspect',headers=h)
    assert inspect.is_success,inspect.text
    assert inspect.json()['status'].startswith('已核实')
    aws.describe_volumes.assert_called_once_with(VolumeIds=['vol-a'])
    aws.delete_security_group.assert_not_called()
    aws.delete_volume.assert_not_called()


def test_expiry_submits_cleanup_once_only_when_selected(control,exercise):
    web,client,h,aws = control
    path = '/api/live-test/runs/'+exercise+'/preview'
    preview = client.post(path+'?stage=create',headers=h)
    assert client.post('/api/tasks',headers=h,json=preview.json()['request'] | {'confirm':'EXECUTE'}).is_success
    guest = aws.describe_instances.return_value['Reservations'][0]['Instances'][0]
    guest['Tags'] = [{'Key':'awscc-live-run','Value':exercise}]
    aws.run_instances.return_value = {'Instances':[guest]}
    assert web.control_jobs.run_once()
    with web.db() as db:
        db.execute('UPDATE live_runs SET expires=0 WHERE id=?',(exercise,))
    expire(web)
    assert 'delete' not in client.get('/api/live-test/runs?profile=default').json()['items'][0]['steps']

    with web.db() as db:
        db.execute("UPDATE live_runs SET settings=json_set(settings,'$.auto_cleanup',json('true')) WHERE id=?",(exercise,))
    expire(web)
    expire(web)
    with web.db() as db:
        jobs = db.execute('SELECT actor FROM v2_jobs WHERE request_key LIKE ?',
                          ('live/'+exercise+'/delete%',)).fetchall()
    assert [job['actor'] for job in jobs]==['live-test-expiry']
    assert web.control_jobs.run_once()
    aws.terminate_instances.assert_called_once_with(InstanceIds=[guest['InstanceId']])


@pytest.mark.parametrize('launch_status',['submitted','failed','unknown'])
def test_dedicated_group_is_tracked_and_cleaned_after_instance_or_launch_failure(control,exercise,launch_status):
    web,client,h,aws = control
    path = '/api/live-test/runs/'+exercise
    with web.db() as db:
        db.execute("""UPDATE live_runs SET settings=json_set(settings,'$.dedicated_group',json('true'),
                     '$.security_group_id','') WHERE id=?""",(exercise,))
    response = client.post(path+'/preview?stage=create',headers=h)
    assert response.is_success,response.text
    view = response.json()
    name = 'awscc-live-'+exercise
    assert name in view['preview']['items'][0]['launch_summary']['安全组']
    aws.create_security_group.assert_not_called()
    req = view['request'] | {'confirm':'EXECUTE'}
    assert client.post('/api/tasks',headers=h,json=req).is_success
    group = {'GroupId':'sg-b','VpcId':'vpc-a','GroupName':name,
             'Tags':[{'Key':'awscc-live-run','Value':exercise}],'IpPermissions':[]}
    aws.create_security_group.return_value = {'GroupId':group['GroupId']}
    guest = aws.describe_instances.return_value['Reservations'][0]['Instances'][0]
    guest.update(Tags=group['Tags'],SecurityGroups=[{'GroupId':'sg-b'},{'GroupId':'sg-a'}])
    aws.run_instances.return_value = {'Instances':[guest]}
    if launch_status=='failed':
        aws.run_instances.side_effect = ClientError({'Error':{'Code':'InsufficientInstanceCapacity'}},'RunInstances')
    elif launch_status=='unknown':
        aws.run_instances.side_effect = TimeoutError('lost AWS response')
    aws.describe_security_groups.return_value = {'SecurityGroups':[]}
    assert web.control_jobs.run_once()
    aws.create_security_group.assert_called_once()
    assert aws.run_instances.call_args.kwargs['NetworkInterfaces'][0]['Groups']==['sg-b']
    assert client.post('/api/account-settings',headers=h,json={'profile':'default','enabled':False}).status_code==409
    if launch_status=='unknown':
        assert client.post(path+'/inspect',headers=h).status_code==409
        aws.delete_security_group.assert_not_called()
        aws.describe_instances.return_value = {'Reservations':[]}
    if launch_status=='submitted':
        assert client.post(path+'/inspect',headers=h).status_code==409
        pending = client.post(path+'/preview?stage=delete',headers=h).json()
        inventory = pending['preview']['items'][0]['before']['live_inventory']
        assert inventory['owned_group']['id']=='sg-b'
        assert inventory['shared_groups']==['sg-a']
        task = client.post('/api/tasks',headers=h,json=pending['request']|{'confirm':'DELETE'}).json()
        assert web.control_jobs.run_once()
        guest['State'] = {'Name':'terminated'}
        with web.db() as db:
            db.execute('UPDATE v2_items SET lease_until=NULL WHERE job_id=?',(task['id'],))
        assert web.control_jobs.run_once()
    aws.describe_security_groups.return_value = {'SecurityGroups':[group]}
    aws.describe_network_interfaces.return_value = {'NetworkInterfaces':[{'NetworkInterfaceId':'eni-left'}]}
    pending = client.post(path+'/inspect',headers=h).json()
    assert pending['owned_group']['interfaces']==['eni-left']
    assert '仍有关联' in pending['status']
    aws.delete_security_group.assert_not_called()
    aws.describe_security_groups.return_value = {'SecurityGroups':[group | {'Tags':[]}]}
    mismatch = client.post(path+'/inspect',headers=h).json()
    assert '无法核实专用安全组归属' in mismatch['status']
    aws.delete_security_group.assert_not_called()
    aws.describe_network_interfaces.return_value = {'NetworkInterfaces':[]}
    aws.describe_security_groups.side_effect = [{'SecurityGroups':[group]}, {'SecurityGroups':[]}]
    complete = client.post(path+'/inspect',headers=h).json()
    assert complete['status'].startswith('已核实')
    assert complete['owned_group']['cleanup']=='已确认不存在'
    aws.delete_security_group.assert_called_once_with(GroupId='sg-b')
    with web.db() as db:
        stored = json.loads(db.execute('SELECT inventory FROM live_runs WHERE id=?',(exercise,)).fetchone()[0])
    assert stored['owned_group']['cleanup']=='已确认不存在'
