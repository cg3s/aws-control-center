import pytest
from botocore.exceptions import ClientError
from test_tasks import enqueue, ready, request
from controlplane import firewall, resources
from controlplane.models import LightsailFirewall
from pydantic import ValidationError


RULES = [
    {'protocol': 'tcp', 'from_port': 22, 'to_port': 22, 'cidr': '203.0.113.5/32'},
    {'protocol': 'udp', 'from_port': 2000, 'to_port': 2010, 'cidr': '2001:db8::/64'},
]


def test_open_both_directions_respects_existing_egress(control):
    _,_,_,aws = control
    ipv4 = {'IpProtocol':'-1','IpRanges':[{'CidrIp':'0.0.0.0/0'}]}
    ipv6 = {'IpProtocol':'-1','Ipv6Ranges':[{'CidrIpv6':'::/0'}]}
    aws.create_security_group.return_value = {'GroupId':'sg-open'}
    aws.describe_security_groups.side_effect=[
        {'SecurityGroups':[]}, {'SecurityGroups':[{'IpPermissionsEgress':[ipv4]}]},
        {'SecurityGroups':[{'IpPermissions':[ipv4,ipv6],'IpPermissionsEgress':[ipv4,ipv6]}]}]
    assert firewall.open_group(aws,aws,'vpc-one',['0.0.0.0/0','::/0'])=='sg-open'
    assert aws.authorize_security_group_ingress.call_count==2
    aws.authorize_security_group_egress.assert_called_once_with(GroupId='sg-open',IpPermissions=[ipv6])


@pytest.mark.parametrize('rule', [{**RULES[0], 'cidr': 'not-a-cidr'}, {**RULES[0], 'to_port': 21}])
def test_invalid_firewall_rule_rejected_at_template_save(control, rule):
    _, client, headers, _ = control
    response = client.post('/api/configurations', headers=headers,
                           json={'kind': 'bootstrap', 'name': 'invalid', 'payload': {'firewall_rules': [rule]}})
    assert response.status_code == 400


def test_lightsail_firewall_from_template_is_applied_and_verified(control, monkeypatch):
    web, client, headers, aws = control
    template = client.post('/api/configurations', headers=headers,
                           json={'kind': 'bootstrap', 'name': 'firewall', 'payload': {'firewall_rules': RULES}}).json()
    monkeypatch.setattr(resources, 'catalog', lambda *args: {'bundles': [{'id': 'micro', 'price_usd_per_month': 5}],
                        'blueprints': [{'id': 'debian'}], 'zones': ['us-east-1a']})
    aws.get_instance.side_effect = ClientError({'Error': {'Code': 'NotFoundException'}}, 'GetInstance')
    job = request('create', bundle_id='micro', blueprint_id='debian', bootstrap_id=template['id'])
    preview = web.control_jobs.preview(job, 'tester')
    assert preview['items'][0]['firewall_rules'] == RULES
    aws.put_instance_public_ports.assert_not_called()
    task = enqueue(web, job)

    web.control_jobs.run_once()
    tags = aws.create_instances.call_args.kwargs['tags']
    aws.get_instance.side_effect = None
    aws.get_instance.return_value = {'instance': {'name': 'node', 'state': {'name': 'running'}, 'tags': tags}}
    aws.get_instance_port_states.return_value = {'portStates': []}
    aws.put_instance_public_ports.return_value = {'operation': {'id': 'op-firewall'}}
    ready(web, task['id'])
    web.control_jobs.run_once()
    port_infos = firewall.lightsail_ports(RULES)
    aws.put_instance_public_ports.assert_called_once_with(instanceName='node', portInfos=port_infos)
    assert web.control_jobs.detail(task['id'])['items'][0]['status'] == 'verifying'

    aws.get_instance_port_states.return_value = {'portStates': port_infos}
    ready(web, task['id'])
    web.control_jobs.run_once()
    finished = web.control_jobs.detail(task['id'])
    assert finished['status'] == 'succeeded' and finished['items'][0]['result']['firewall_status'] == 'applied'
    assert aws.put_instance_public_ports.call_count == 1


def test_ec2_firewall_group_is_attached_without_editing_existing_groups(control):
    web, _, _, aws = control
    aws.describe_images.return_value = {'Images': [{'State': 'available', 'Architecture': 'x86_64',
                                                   'RootDeviceName': '/dev/sda1', 'RootDeviceType': 'ebs'}]}
    aws.describe_instance_types.return_value = {'InstanceTypes': [{'ProcessorInfo': {'SupportedArchitectures': ['x86_64']}}]}
    aws.describe_subnets.return_value = {'Subnets': [{'VpcId': 'vpc-1'}]}
    aws.describe_security_groups.return_value = {'SecurityGroups': []}
    aws.create_security_group.return_value = {'GroupId': 'sg-managed'}
    aws.run_instances.return_value = {'Instances': [{'InstanceId': 'i-0123456789abcdef0'}]}
    job = request('create', image_id='ami-1', instance_type='t3.micro', subnet_id='subnet-1',
                  security_group_ids=['sg-existing'], launch={'firewall_rules': RULES})
    job.items[0].target.service = 'ec2'
    task = enqueue(web, job)
    aws.create_security_group.assert_not_called()
    web.control_jobs.run_once()
    assert aws.create_security_group.call_args.kwargs['VpcId'] == 'vpc-1'
    aws.authorize_security_group_ingress.assert_called_once_with(GroupId='sg-managed', IpPermissions=firewall.ec2_permissions(RULES))
    assert aws.run_instances.call_args.kwargs['NetworkInterfaces'][0]['Groups'] == ['sg-managed']
    assert web.control_jobs.detail(task['id'])['items'][0]['result']['firewall_group_id'] == 'sg-managed'


def test_lightsail_ambiguous_firewall_update_is_read_back_without_resending(control):
    _, _, _, aws = control
    result = {}
    aws.get_instance_port_states.return_value = {'portStates': []}
    aws.put_instance_public_ports.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        firewall.lightsail_state(aws, aws, 'node', RULES, result)
    assert result == {'firewall_status': 'unknown'}
    assert firewall.lightsail_state(aws, aws, 'node', RULES, result) == 'verifying'
    aws.get_instance_port_states.return_value = {'portStates': firewall.lightsail_ports(RULES)}
    assert firewall.lightsail_state(aws, aws, 'node', RULES, result) == 'succeeded'
    assert aws.put_instance_public_ports.call_count == 1


def test_lightsail_native_creation_keeps_other_family_and_maps_sources(control,monkeypatch):
    web,_,_,aws = control
    monkeypatch.setattr(resources, 'catalog', lambda *args: {'bundles': [{'id':'micro','price_usd_per_month':5}],
                        'blueprints': [{'id':'debian'}], 'zones':['us-east-1a']})
    aws.get_instance.side_effect = ClientError({'Error':{'Code':'NotFoundException'}},'GetInstance')
    job = request('create',bundle_id='micro',blueprint_id='debian',lightsail_firewall={'ipv4':[
        {'protocol':'tcp','from_port':22,'to_port':22,'browser_access':True,
         'sources':['192.0.2.4-192.0.2.7']},
        {'protocol':'icmp','from_port':8,'to_port':-1},
        {'protocol':'all','from_port':0,'to_port':65535,'sources':['203.0.113.5']},
    ]})
    preview = web.control_jobs.preview(job,'tester')['items'][0]['lightsail_firewall']
    assert preview['ipv4'][0]['sources'] == ['192.0.2.4/30'] and preview['ipv6'] is None
    task = enqueue(web,job)
    assert web.control_jobs.run_once()
    aws.get_instance.side_effect = None
    aws.get_instance.return_value = {'instance':{'name':'node','state':{'name':'running'},
        'tags':aws.create_instances.call_args.kwargs['tags']}}
    aws.get_instance_port_states.return_value = {'portStates':[
        {'protocol':'tcp','fromPort':80,'toPort':80,'cidrs':['0.0.0.0/0'],'ipv6Cidrs':['::/0']},
    ]}
    aws.put_instance_public_ports.return_value = {'operation':{'id':'firewall-op'}}
    ready(web,task['id'])
    assert web.control_jobs.run_once()
    expected = [
        {'protocol':'all','fromPort':0,'toPort':65535,'cidrs':['203.0.113.5/32']},
        {'protocol':'icmp','fromPort':8,'toPort':-1,'cidrs':['0.0.0.0/0']},
        {'protocol':'tcp','fromPort':22,'toPort':22,'cidrs':['192.0.2.4/30'],'cidrListAliases':['lightsail-connect']},
        {'protocol':'tcp','fromPort':80,'toPort':80,'ipv6Cidrs':['::/0']},
    ]
    aws.put_instance_public_ports.assert_called_once_with(instanceName='node',portInfos=expected)
    readback = [dict(port,protocol='-1') if port['protocol']=='all' else port for port in expected]
    aws.get_instance_port_states.return_value = {'portStates':readback}
    ready(web,task['id'])
    assert web.control_jobs.run_once()
    item = web.control_jobs.detail(task['id'])['items'][0]
    assert item['status'] == 'succeeded' and item['result']['firewall_status'] == 'applied'


def test_lightsail_native_firewall_distinguishes_unset_and_empty():
    actual = [{'protocol':'tcp','fromPort':22,'toPort':22,'cidrs':['0.0.0.0/0'],
               'ipv6Cidrs':['::/0'],'cidrListAliases':['lightsail-connect']}]
    rules = LightsailFirewall(ipv6=[]).model_dump()
    assert firewall.lightsail_desired_ports(rules,actual) == [
        {'protocol':'tcp','fromPort':22,'toPort':22,'cidrs':['0.0.0.0/0'],'cidrListAliases':['lightsail-connect']},
    ]
    rules = LightsailFirewall(ipv4=[],ipv6=[{'protocol':'icmpv6','from_port':128,'to_port':0}]).model_dump()
    assert firewall.lightsail_desired_ports(rules,actual) == [
        {'protocol':'icmpv6','fromPort':128,'toPort':0,'ipv6Cidrs':['::/0']},
    ]
    with pytest.raises(ValidationError,match='firewall IP family'):
        LightsailFirewall(ipv6=[{'protocol':'tcp','from_port':443,'to_port':443,'sources':['203.0.113.1']}])
    with pytest.raises(ValidationError,match='0–65535'):
        LightsailFirewall(ipv4=[{'protocol':'all','from_port':22,'to_port':22}])


def test_network_context_uses_main_route_table_and_reports_acl_denial(control):
    _,client,_,aws = control
    instance = 'i-0123456789abcdef0'
    aws.describe_network_interfaces.return_value = {'NetworkInterfaces':[
        {'NetworkInterfaceId':'eni-1','VpcId':'vpc-1','SubnetId':'subnet-1','Groups':[],
         'Attachment':{'InstanceId':instance}}
    ]}
    aws.describe_route_tables.side_effect = [{'RouteTables':[]},{'RouteTables':[
        {'RouteTableId':'rtb-1','Routes':[{'DestinationCidrBlock':'0.0.0.0/0','GatewayId':'igw-1','State':'active'}]}
    ]}]
    aws.describe_network_acls.side_effect = ClientError({'Error':{'Code':'UnauthorizedOperation'}},'DescribeNetworkAcls')
    url = '/api/ec2/interfaces/network-context?profile=default&region=us-east-1&instance='+instance
    assert client.get(url+'&interface=eni-no-match').status_code == 409
    data = client.get(url+'&interface=eni-1').json()
    assert data['route_table']['id']=='rtb-1' and data['route_table']['association']=='main'
    assert data['network_acl'] is None and 'UnauthorizedOperation' in data['errors']['network_acl']
    assert aws.describe_route_tables.call_args_list[0].kwargs['Filters'][1] == {'Name':'association.subnet-id','Values':['subnet-1']}
    assert aws.describe_route_tables.call_args.kwargs['Filters'][1] == {'Name':'association.main','Values':['true']}


def test_guest_firewall_reports_ssm_results_without_exposing_other_output(control):
    web, client, _, aws = control
    spec = request('guest_firewall','ec2')
    instance = spec.items[0].target.instance
    task = enqueue(web,spec)
    aws.send_command.return_value = {'Command':{'CommandId':'cmd-firewall'}}
    assert web.control_jobs.run_once()
    assert aws.send_command.call_args.kwargs['InstanceIds'] == [instance]
    assert 'nft list tables' in aws.send_command.call_args.kwargs['Parameters']['commands'][0]
    ready(web,task['id'])
    aws.get_command_invocation.side_effect = ClientError({'Error':{'Code':'InvocationDoesNotExist'}},'GetCommandInvocation')
    assert web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['status'] == 'running'
    ready(web,task['id'])
    aws.get_command_invocation.side_effect = None
    aws.get_command_invocation.return_value = {'Status':'Success','ResponseCode':0,'StandardOutputContent':
        'AWSCC_FIREWALL ufw active\nAWSCC_FIREWALL firewalld missing\nAWSCC_FIREWALL nftables configured\n'
        'AWSCC_FIREWALL iptables unknown\nAWSCC_FIREWALL ip6tables empty\nUnexpected private detail\n'}
    assert web.control_jobs.run_once()
    assert aws.send_command.call_count == 1
    response = client.get('/api/boot-records?profile=default&region=us-east-1&instance='+instance)
    assert 'Unexpected private detail' not in response.text
    probe = response.json()['guest_firewall']
    assert probe['status'] == 'succeeded'
    assert probe['result']['channel'] == 'ssm'
    assert probe['result']['guest_firewall'] == {
        'ufw':'active','firewalld':'missing','nftables':'configured','iptables':'unknown','ip6tables':'empty',
    }


def test_guest_firewall_without_authorized_channel_preserves_unknown_state(control):
    web, _, _, aws = control
    task = enqueue(web,request('guest_firewall','ec2'))
    aws.send_command.side_effect = ClientError({'Error':{'Code':'AccessDeniedException'}},'SendCommand')
    assert web.control_jobs.run_once()
    item = web.control_jobs.detail(task['id'])['items'][0]
    assert item['status'] == 'failed'
    assert '未绑定 SSH' in item['result']['bootstrap_status']
    assert 'guest_firewall' not in item['result']


def test_firewall_preview_rejects_target_rule_changes(control):
    web,_,_,aws = control
    spec = request('firewall','ec2',security_group_ids=['sg-2'])
    item = spec.items[0]
    item.interface_id = 'eni-1'
    aws.describe_network_interfaces.return_value = {'NetworkInterfaces':[
        {'NetworkInterfaceId':'eni-1','VpcId':'vpc-1','SubnetId':'subnet-1','Groups':[{'GroupId':'sg-1'}],
         'Attachment':{'InstanceId':item.target.instance}}
    ]}
    group = {'GroupId':'sg-2','VpcId':'vpc-1','IpPermissions':firewall.ec2_permissions(RULES)}
    aws.describe_security_groups.return_value = {'SecurityGroups':[group]}
    view = web.control_jobs.preview(spec,'tester')
    assert view['items'][0]['before']['requested_group_rules'][0]['ingress']==firewall.group_rules([group])[0]['ingress']
    spec.preview_id,spec.confirm = view['preview_id'],view['confirmation']
    task = web.control_jobs.submit(spec,'tester')
    group['IpPermissions'] = []
    assert web.control_jobs.run_once()
    assert web.control_jobs.detail(task['id'])['items'][0]['status']=='failed'
    aws.modify_network_interface_attribute.assert_not_called()
