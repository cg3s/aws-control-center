def test_live_run_creates_only_after_confirm_and_pins_ownership(control,monkeypatch):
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
    run_id = response.json()['id']
    path = '/api/live-test/runs/'+run_id+'/preview'
    preview = client.post(path+'?stage=create',headers=h)
    assert preview.is_success,preview.text
    aws.run_instances.assert_not_called()
    req = preview.json()['request']
    assert client.post('/api/tasks',headers=h,json=req).status_code==400
    req['confirm']='EXECUTE'
    submitted = client.post('/api/tasks',headers=h,json=req)
    assert submitted.is_success,submitted.text
    instance = 'i-0123456789abcdef0'
    aws.run_instances.return_value = {'Instances':[{'InstanceId':instance}]}
    web.control_jobs.run_once()
    aws.run_instances.assert_called_once()
    assert client.post(path+'?stage=create',headers=h).status_code==409
    assert client.post(path+'?stage=reboot',headers=h).status_code==409
    assert client.post(path+'?stage=delete',headers=h).status_code==409
    aws.describe_instances.return_value['Reservations'][0]['Instances'][0]['Tags']=[{'Key':'awscc-live-run','Value':run_id}]
    cleanup = client.post(path+'?stage=delete',headers=h)
    assert cleanup.is_success,cleanup.text
    assert cleanup.json()['preview']['confirmation']=='DELETE'
    runs = client.get('/api/live-test/runs?profile=default').json()['items']
    assert runs[0]['steps']['create']['result']['instance_id']==instance
    assert client.post('/api/account-settings',headers=h,json={'profile':'default','enabled':False}).status_code==409
