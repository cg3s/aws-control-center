"""Local browser smoke-test fixture. Never connects to AWS or uses production data."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.update(APP_PASSWORD='ui-smoke-password-1234', COOKIE_SECURE='false',
                  DATA_DIR=tempfile.mkdtemp(prefix='awscc-ui-'),
                  AWS_REGIONS='us-east-1,ap-northeast-3,eu-north-1,ap-southeast-5,eu-south-2,me-south-1',
                  AWS_EC2_METADATA_DISABLED='true')
import app
from controlplane import telegram
from controlplane.live_runs import PUBLIC_IMAGES
from controlplane.store import stamp
telegram.deliver = lambda *args: telegram.Delivery(False,'Telegram HTTP 403')
aws = MagicMock()
aws.get_caller_identity.return_value = {'Account': '123456789012', 'Arn': 'arn:aws:iam::123456789012:user/test'}
aws.get_parameters.return_value = {'Parameters': [{'Name':name,'Value':f'ami-000{i}'} for i,name in enumerate(PUBLIC_IMAGES,1)]}
aws.describe_subnets.return_value = {'Subnets':[{'SubnetId':'subnet-a','VpcId':'vpc-a','AvailabilityZone':'us-east-1a'}]}
aws.describe_security_groups.return_value = {'SecurityGroups':[
    {'GroupId':'sg-a','GroupName':'Test SSH','VpcId':'vpc-a'},
    {'GroupId':'sg-b','GroupName':'Other VPC','VpcId':'vpc-b'},
]}
aws.describe_network_interfaces.return_value = {'NetworkInterfaces':[
    {'NetworkInterfaceId':'eni-a','VpcId':'vpc-a','SubnetId':'subnet-a','Groups':[{'GroupId':'sg-a'}],
     'Attachment':{'InstanceId':'i-0123456789abcdef0'}},
]}
aws.describe_route_tables.return_value = {'RouteTables':[{'RouteTableId':'rtb-a','Routes':[]}]}
aws.describe_network_acls.return_value = {'NetworkAcls':[{'NetworkAclId':'acl-a','Entries':[]}]}
aws.describe_instance_types.return_value = {'InstanceTypes':[{'InstanceType':'t3.micro'}]}
aws.describe_vpcs.return_value = {'Vpcs':[]}
aws.describe_launch_templates.return_value = {'LaunchTemplates':[
    {'LaunchTemplateId':'lt-fixture','LaunchTemplateName':'Fixture Linux v1'}
]}
aws.describe_launch_template_versions.return_value = {'LaunchTemplateVersions':[{'LaunchTemplateData': {
    'ImageId':'ami-0001', 'InstanceType':'t3.micro', 'UserData':'ZWNobyBmaXh0dXJl',
    'NetworkInterfaces':[{'DeviceIndex':0, 'SubnetId':'subnet-a', 'Groups':['sg-a']}],
}}]}
aws.describe_key_pairs.return_value = {'KeyPairs':[]}
aws.describe_images.side_effect = lambda **args: {'Images':([
    {'ImageId':'ami-0001','Architecture':'x86_64','State':'available','RootDeviceType':'ebs','RootDeviceName':'/dev/sda1'}
] if 'ImageIds' in args else [])}
aws.describe_instance_types.return_value['InstanceTypes'][0]['ProcessorInfo'] = {'SupportedArchitectures':['x86_64']}
def paginator(operation):
    page_stream = MagicMock()
    page_stream.paginate.side_effect = lambda **args: [getattr(aws,operation)(**args)]
    return page_stream
aws.get_paginator.side_effect = paginator
aws.get_instance.return_value = {'instance': {'name': 'demo-lightsail', 'arn': 'arn:demo', 'createdAt': '2026-11-01', 'state': {'name': 'running'}, 'publicIpAddress': '1.1.1.1'}}
lightsail_fixture = aws.get_instance.return_value
def get_fixture_instance(instanceName):
    if instanceName == 'demo-lightsail':
        return lightsail_fixture
    raise app.ClientError({'Error':{'Code':'NotFoundException'}},'GetInstance')
aws.get_instance.side_effect = get_fixture_instance
aws.get_bundles.return_value = {'bundles': [{'bundleId': 'micro', 'name': 'Micro', 'price': 5, 'transferPerMonthInGb': 1024}]}
aws.get_blueprints.return_value = {'blueprints': [{'blueprintId': 'debian', 'name': 'Debian', 'platform': 'LINUX_UNIX'}]}
aws.get_regions.return_value = {'regions': [{'name': 'us-east-1', 'availabilityZones': [{'zoneName': 'us-east-1a'}]}]}
aws.get_static_ips.return_value = {'staticIps': []}
aws.get_cost_and_usage.return_value = {'ResultsByTime': [{'Groups': [{'Keys': ['Amazon Lightsail'], 'Metrics': {'UnblendedCost': {'Amount': '5'}}}]}]}
app.base_profiles = lambda: ['default','alternate']
app.client = lambda *args: aws
def fixture_session(**kwargs):
    if kwargs.get('aws_access_key_id') != 'AKIAIOSFODNN7EXAMPLE':
        raise app.ClientError({'Error':{'Code':'InvalidClientTokenId'}},'GetCallerIdentity')
    session = MagicMock()
    session.client.return_value = aws
    return session
app.boto3.Session = fixture_session
app.mutation_client = lambda *args: (_ for _ in ()).throw(AssertionError('UI fixture cannot modify AWS'))
with app.db() as c:
    items = [dict(id='demo-lightsail', name='demo-lightsail', profile='default', region='us-east-1', service='lightsail',
                  state='running', ip='1.1.1.1', type='micro', account_id='123456789012', partition='aws',
                  resource_key='aws/123456789012/us-east-1/lightsail/demo-lightsail')]
    ec2_key = 'aws/123456789012/us-east-1/ec2/i-0123456789abcdef0'
    items.append(dict(id='i-0123456789abcdef0', name='demo-ec2', profile='default', region='us-east-1',service='ec2',
                      state='running',type='t3.micro',account_id='123456789012',partition='aws',resource_key=ec2_key))
    issues = [
        {'region': 'ap-southeast-5', 'service': 'lightsail',
         'message': 'RegionSetupInProgressException: AWS request failed (permissions, service or region)'},
        {'region': 'eu-south-2', 'service': 'lightsail',
         'message': 'RegionSetupInProgressException: AWS request failed (permissions, service or region)'},
        {'region': 'me-south-1', 'service': 'ec2', 'message': 'ConnectTimeoutError: AWS request failed'},
    ]
    c.execute('INSERT INTO v2_inventory VALUES(?,?,?,?,?,?)', ('default','123456789012','aws',stamp(),json.dumps(items),json.dumps(issues)))
    for n in range(1,4):
        c.execute('INSERT INTO boot_records VALUES(?,?,?,?,?,?,?)',(ec2_key,'00000000-0000-0000-0000-'+str(n).zfill(12),
                  '4'*64,f'2026-11-0{n}T00:00:00Z',f'2026-11-0{n}T00:00:01Z','succeeded',0))
    c.execute('INSERT INTO v2_items(id,job_id,kind,target,payload,status,result,updated_at) VALUES(?,?,?,?,?,?,?,?)',
              ('fixture-probe','fixture','guest_firewall',json.dumps({'profile':'default','partition':'aws',
              'account_id':'123456789012','region':'us-east-1','instance':'i-0123456789abcdef0'}),
              b'', 'succeeded',json.dumps({'guest_firewall':{'ufw':'active'},'channel':'ssm','verified_at':stamp()}),stamp()))
if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app.app, host='127.0.0.1', port=int(os.getenv('UI_FIXTURE_PORT','8765')))
