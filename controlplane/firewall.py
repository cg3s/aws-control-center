"""AWS ingress rules for new instances."""
import hashlib
import json
from ipaddress import ip_network
from threading import Lock

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

_group_lock = Lock()


def grouped(rules):
    ranges = {}
    for rule in rules:
        port_range = rule['protocol'], rule['from_port'], rule['to_port']
        ranges.setdefault(port_range, set()).add(rule['cidr'])
    return sorted((protocol, start, end, sorted(cidrs)) for (protocol, start, end), cidrs in ranges.items())


def lightsail_ports(rules):
    return [{'protocol': protocol, 'fromPort': start, 'toPort': end,
             'cidrs': [cidr for cidr in cidrs if ':' not in cidr],
             'ipv6Cidrs': [cidr for cidr in cidrs if ':' in cidr]}
            for protocol, start, end, cidrs in grouped(rules)]


LIGHTSAIL_SOURCES = {'ipv4':'cidrs', 'ipv6':'ipv6Cidrs'}
LIGHTSAIL_ALL = {'ipv4':'0.0.0.0/0', 'ipv6':'::/0'}


def lightsail_port_key(port):
    protocol = port['protocol']
    if protocol == '-1':
        protocol = 'all'
    return protocol, port.get('fromPort',-1), port.get('toPort',-1)


def lightsail_port_rows(ports):
    return {(lightsail_port_key(port),field,value) for port in ports if port.get('state','open')=='open'
            for field in ('cidrs','ipv6Cidrs','cidrListAliases')
            for value in (port.get(field) or [])}


def lightsail_desired_ports(policy, actual):
    ports = {}

    def fields(key):
        protocol, start, end = key
        return ports.setdefault(key, {'protocol':protocol,'fromPort':start,'toPort':end})

    for family, field in LIGHTSAIL_SOURCES.items():
        rules = policy.get(family)
        if rules is None:
            keep = {field, 'cidrListAliases'} if family == 'ipv4' else {field}
            for key, source_field, value in lightsail_port_rows(actual):
                if source_field in keep:
                    fields(key).setdefault(source_field,set()).add(value)
            continue
        for rule in rules:
            entry = fields((rule['protocol'],rule['from_port'],rule['to_port']))
            sources = rule['sources'] or ([] if rule['browser_access'] else [LIGHTSAIL_ALL[family]])
            if sources:
                entry.setdefault(field,set()).update(sources)
            if rule['browser_access']:
                entry.setdefault('cidrListAliases',set()).add('lightsail-connect')
    return [{field: sorted(values) if isinstance(values,set) else values for field,values in ports[key].items()}
            for key in sorted(ports)]


def ec2_permissions(rules):
    return [{'IpProtocol': protocol, 'FromPort': start, 'ToPort': end,
             'IpRanges': [{'CidrIp': cidr} for cidr in cidrs if ':' not in cidr],
             'Ipv6Ranges': [{'CidrIpv6': cidr} for cidr in cidrs if ':' in cidr]}
            for protocol, start, end, cidrs in grouped(rules)]


def ec2_group(read_api, write_api, vpc_id, rules):
    desired = {(rule['protocol'], rule['from_port'], rule['to_port'], rule['cidr']) for rule in rules}
    identifier = hashlib.sha256(json.dumps(sorted(desired)).encode()).hexdigest()[:24]
    name = 'awscc-firewall-' + identifier
    filters = [{'Name': 'vpc-id', 'Values': [vpc_id]}, {'Name': 'group-name', 'Values': [name]}]

    # Inside one worker, batch items using the same rules share one group per VPC.
    with _group_lock:
        groups = read_api.describe_security_groups(Filters=filters)['SecurityGroups']
        if not groups:
            group_id = write_api.create_security_group(
                VpcId=vpc_id, GroupName=name, Description='AWS Control Center initialization firewall',
                TagSpecifications=[{'ResourceType': 'security-group', 'Tags': [{'Key': 'awscc-firewall', 'Value': identifier}]}],
            )['GroupId']
            existing = set()
        else:
            group = groups[0]
            group_id = group['GroupId']
            if not any(tag['Key'] == 'awscc-firewall' and tag['Value'] == identifier for tag in group.get('Tags', [])):
                raise HTTPException(409, '发现同名安全组，无法核实其由 AWS Control Center 创建')
            existing = set()
            for permission in group.get('IpPermissions', []):
                if permission.get('UserIdGroupPairs') or permission.get('PrefixListIds'):
                    raise HTTPException(409, f'初始化安全组 {group_id} 的入站规则已被修改')
                cidrs = [entry['CidrIp'] for entry in permission.get('IpRanges', [])]
                cidrs += [entry['CidrIpv6'] for entry in permission.get('Ipv6Ranges', [])]
                existing.update((permission['IpProtocol'], permission.get('FromPort'), permission.get('ToPort'), cidr)
                                for cidr in cidrs)
            if existing - desired:
                raise HTTPException(409, f'初始化安全组 {group_id} 含有模板之外的入站规则')
        missing = [dict(zip(('protocol', 'from_port', 'to_port', 'cidr'), rule)) for rule in sorted(desired - existing)]
        if missing:
            write_api.authorize_security_group_ingress(GroupId=group_id, IpPermissions=ec2_permissions(missing))
        return group_id


def open_group(read_api, write_api, vpc_id, cidrs):
    """One owned group per VPC and address-family combination."""
    owned = 'all-dualstack' if '::/0' in cidrs else 'all-ipv4'
    name = 'awscc-firewall-' + owned
    filters = [{'Name': 'vpc-id', 'Values': [vpc_id]}, {'Name': 'group-name', 'Values': [name]}]
    with _group_lock:
        groups = read_api.describe_security_groups(Filters=filters)['SecurityGroups']
        if groups:
            group = groups[0]
            if {'Key': 'awscc-firewall', 'Value': owned} not in group.get('Tags', []):
                raise HTTPException(409, '同名安全组归属无法核实')
            group_id = group['GroupId']
        else:
            group_id = write_api.create_security_group(VpcId=vpc_id, GroupName=name, Description='AWSCC all traffic',
                TagSpecifications=[{'ResourceType': 'security-group', 'Tags': [{'Key': 'awscc-firewall', 'Value': owned}]}])['GroupId']

        def missing(group, field):
            present = set()
            for perm in group.get(field, []):
                if perm['IpProtocol'] == '-1':
                    present.update(r['CidrIp'] for r in perm.get('IpRanges', []))
                    present.update(r['CidrIpv6'] for r in perm.get('Ipv6Ranges', []))
            return set(cidrs) - present

        group = read_api.describe_security_groups(GroupIds=[group_id])['SecurityGroups'][0]
        for field, authorize in [('IpPermissions', write_api.authorize_security_group_ingress),
                                 ('IpPermissionsEgress', write_api.authorize_security_group_egress)]:
            for cidr in sorted(missing(group, field)):
                address = {'Ipv6Ranges': [{'CidrIpv6': cidr}]} if ':' in cidr else {'IpRanges': [{'CidrIp': cidr}]}
                try:
                    authorize(GroupId=group_id, IpPermissions=[{'IpProtocol': '-1', **address}])
                except ClientError as exc:
                    if exc.response['Error']['Code'] != 'InvalidPermission.Duplicate':
                        raise
        final = read_api.describe_security_groups(GroupIds=[group_id])['SecurityGroups'][0]
        if any(missing(final, field) for field in ('IpPermissions', 'IpPermissionsEgress')):
            raise HTTPException(409, '双向放通规则尚未核实，请重新预览')
        return group_id


def lightsail_state(read_api, write_api, name, rules, result, *, policy=None):
    def unscoped(port):
        return port.get('state','open') == 'open' and not any(port.get(field)
            for field in ('cidrs','ipv6Cidrs','cidrListAliases'))

    def normalize(ports):
        rows = {(key,field,str(ip_network(source,strict=False)) if field!='cidrListAliases' else source)
                for key,field,source in lightsail_port_rows(ports)}
        return rows | {(lightsail_port_key(port),'unscoped','') for port in ports if unscoped(port)}

    actual = read_api.get_instance_port_states(instanceName=name)['portStates']
    if policy is None:
        requested = lightsail_ports(rules)
    else:
        if 'firewall_expected' not in result:
            if any(policy.get(family) is None for family in LIGHTSAIL_SOURCES):
                if not actual:
                    return 'verifying'
                if any(unscoped(port) for port in actual):
                    raise HTTPException(409,'AWS 返回了无来源的默认规则，无法安全保留另一地址族')
            result['firewall_expected'] = lightsail_desired_ports(policy,actual)
        requested = result['firewall_expected']
    if normalize(actual) == normalize(requested):
        result['firewall_status'] = 'applied'
        result.pop('firewall_error', None)
        return 'succeeded'
    operation_id = result.get('firewall_operation_id')
    if operation_id:
        operation = read_api.get_operation(operationId=operation_id)['operation']
        if operation.get('status') == 'Failed':
            result['firewall_status'] = 'failed'
            result['firewall_error'] = operation.get('errorCode') or 'Lightsail rejected firewall rules'
            return 'failed'
    elif 'firewall_status' not in result:
        # A timeout is ambiguous. Verify the port state without sending a second write.
        result['firewall_status'] = 'unknown'
        try:
            operation = write_api.put_instance_public_ports(instanceName=name, portInfos=requested)['operation']
        except ClientError as exc:
            if exc.response.get('ResponseMetadata', {}).get('HTTPStatusCode', 500) < 500:
                result['firewall_status'] = 'failed'
                result['firewall_error'] = exc.response.get('Error', {}).get('Code', 'Lightsail API error')
                return 'failed'
            raise
        result['firewall_operation_id'] = operation['id']
        result['firewall_status'] = 'submitted'
    return 'verifying' if result.get('firewall_status') != 'failed' else 'failed'


def interfaces(api, instance):
    data = api.describe_network_interfaces(Filters=[{'Name':'attachment.instance-id','Values':[instance]}])
    return [{'id':n['NetworkInterfaceId'], 'vpc':n['VpcId'], 'subnet':n.get('SubnetId',''),
             'groups':sorted(g['GroupId'] for g in n['Groups']),
             'cidrs':['0.0.0.0/0'] + (['::/0'] if n.get('Ipv6Addresses') else [])}
            for n in data['NetworkInterfaces'] if n.get('Attachment',{}).get('InstanceId')==instance]


def interface_state(api, instance, interface):
    net = next((n for n in interfaces(api,instance) if n['id']==interface),None)
    if net is None:
        raise HTTPException(409,'目标网卡未连接到此实例')
    return net


def validate_groups(api, groups, vpc):
    found = api.describe_security_groups(GroupIds=groups)['SecurityGroups']
    if {g['GroupId'] for g in found if g['VpcId']==vpc} != set(groups):
        raise HTTPException(409,'目标安全组与网卡 VPC 不一致')
    return found


def group_rules(groups):
    def normalize(rules):
        return sorted([
            {key: sorted(value,key=lambda entry:json.dumps(entry,sort_keys=True)) if isinstance(value,list) else value
             for key,value in rule.items()}
            for rule in rules
        ],key=lambda rule:json.dumps(rule,sort_keys=True))
    return [{'group':g['GroupId'],'ingress':normalize(g.get('IpPermissions',[])),
             'egress':normalize(g.get('IpPermissionsEgress',[]))} for g in sorted(groups,key=lambda g:g['GroupId'])]


def network_context(web, api, net):
    if not net['subnet']:
        raise HTTPException(409,'网卡未返回子网信息')
    vpc = {'Name':'vpc-id','Values':[net['vpc']]}
    subnet = {'Name':'association.subnet-id','Values':[net['subnet']]}
    result = {'route_table':None,'network_acl':None,'errors':{}}
    try:
        tables = api.describe_route_tables(Filters=[vpc,subnet])['RouteTables']
        association = 'subnet'
        if not tables:
            association = 'main'
            tables = api.describe_route_tables(Filters=[vpc,{'Name':'association.main','Values':['true']}])['RouteTables']
        if len(tables)==1:
            result['route_table'] = {'id':tables[0]['RouteTableId'],'association':association,'routes':tables[0]['Routes']}
        else:
            result['errors']['route_table'] = '无法唯一确认子网路由表'
    except (BotoCoreError,ClientError) as exc:
        result['errors']['route_table'] = 'ec2:DescribeRouteTables · '+web.aws_error(exc)
    try:
        acls = api.describe_network_acls(Filters=[vpc,subnet])['NetworkAcls']
        if len(acls)==1:
            result['network_acl'] = {'id':acls[0]['NetworkAclId'],'entries':acls[0]['Entries']}
        else:
            result['errors']['network_acl'] = '无法唯一确认子网网络 ACL'
    except (BotoCoreError,ClientError) as exc:
        result['errors']['network_acl'] = 'ec2:DescribeNetworkAcls · '+web.aws_error(exc)
    return result
