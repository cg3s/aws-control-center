import json
import threading
from datetime import datetime, timezone
from fastapi import HTTPException
from .store import heartbeat

_refresh_lock = threading.Lock()
DELETED_STATES = {'terminated', 'deleted'}
DEFAULT_SCAN_REGIONS = {'us-east-1', 'us-west-2', 'ap-northeast-1', 'ap-northeast-2', 'ap-southeast-1', 'eu-west-1'}


def scan_region_key(profile):
    return 'inventory_regions:' + profile


def scan_regions(web, profile, available):
    with web.db() as c:
        saved = c.execute('SELECT value FROM app_settings WHERE name=?', (scan_region_key(profile),)).fetchone()
    if saved is None and not web.AUTO_REGIONS:
        return available
    selected = set(json.loads(saved['value'])) if saved else DEFAULT_SCAN_REGIONS
    return [region for region in available if region in selected]


def enabled_profiles(web, profiles=None):
    with web.db() as c:
        disabled = {r[0] for r in c.execute('SELECT profile FROM v2_account_settings WHERE enabled=0')}
    return [p for p in (web.available_profiles() if profiles is None else profiles) if p not in disabled]


def identity(web, profile):
    data = web.client(profile, 'sts', web.REGIONS[0]).get_caller_identity()
    return data['Account'], data['Arn'].split(':')[1]


def observe(web, target, *, network=False):
    api = web.client(target['profile'], target['service'], target['region'])
    if target['service'] == 'lightsail':
        x = api.get_instance(instanceName=target['instance'])['instance']
        created = x.get('createdAt')
        created = created.isoformat() if isinstance(created, datetime) else str(created or '')
        return {'id': x['name'], 'state': x.get('state', {}).get('name', 'unknown'), 'created_at': created,
                'public': x.get('publicIpAddress', ''), 'private': x.get('privateIpAddress', ''),
                'generation': x.get('arn', '') + '/' + str(x.get('createdAt', '')),
                'bundle_id': x.get('bundleId', '')} | ({'is_static': x.get('isStaticIp')} if network else {})
    x = api.describe_instances(InstanceIds=[target['instance']])['Reservations'][0]['Instances'][0]
    result = {'id': x['InstanceId'], 'state': x['State']['Name'],
            'public': x.get('PublicIpAddress', ''), 'private': x.get('PrivateIpAddress', ''),
            'generation': x['InstanceId'], 'disk_policy': [
                {'DeviceName': b.get('DeviceName'), 'Ebs': {k: v for k,v in b.get('Ebs', {}).items()
                                                           if k in ('VolumeId','Status','DeleteOnTermination')}}
                for b in x.get('BlockDeviceMappings', [])],
            'image_id': x.get('ImageId', ''), 'detailed_monitoring': x.get('Monitoring', {}).get('State') == 'enabled',
            'created_at': next((t['Value'] for t in x.get('Tags', []) if t['Key'] == 'awscc-created-at'), '')}
    if network:
        interfaces = x.get('NetworkInterfaces', [])
        if len(interfaces) == 1 and interfaces[0].get('Attachment', {}).get('DeviceIndex') == 0:
            interface_id = interfaces[0]['NetworkInterfaceId']
            interface = api.describe_network_interfaces(NetworkInterfaceIds=[interface_id])['NetworkInterfaces'][0]
            attachment = interface.get('Attachment', {})
            if attachment.get('InstanceId') == x['InstanceId'] and attachment.get('DeviceIndex') == 0:
                association = interface.get('Association', {})
                result.update(interface_id=interface_id, public=association.get('PublicIp', ''),
                              is_static=any(association.get(key) for key in ('AllocationId', 'CarrierIp', 'CustomerOwnedIp')))
    run_tag = next((t['Value'] for t in x.get('Tags',[]) if t['Key']=='awscc-live-run'),None)
    if run_tag:
        result['live_test_run'] = run_tag
    return result


def assert_identity(web, target):
    if target['profile'] not in enabled_profiles(web):
        raise HTTPException(409, 'AWS account is disabled')
    account, partition = identity(web, target['profile'])
    if account != target['account_id'] or partition != target['partition']:
        raise HTTPException(409, 'Credential now resolves to a different AWS account')


def deletion_inventory(web, api, target, current):
    from botocore.exceptions import BotoCoreError, ClientError
    disks = [b['Ebs'] for b in current.get('disk_policy',[]) if b.get('Ebs',{}).get('VolumeId')]
    inventory = {'retained_volumes':[d['VolumeId'] for d in disks if not d.get('DeleteOnTermination')],
                 'elastic_ips':[], 'snapshots':[], 'errors':[]}
    try:
        addresses = api.describe_addresses(Filters=[{'Name':'instance-id','Values':[target['instance']]}])
        inventory['elastic_ips'] = [a['AllocationId'] for a in addresses.get('Addresses',[]) if a.get('AllocationId')]
    except (ClientError,BotoCoreError) as exc:
        inventory['errors'].append('DescribeAddresses · '+web.aws_error(exc))
    if disks:
        try:
            snapshots = pages(api,'describe_snapshots','Snapshots',OwnerIds=['self'],
                              Filters=[{'Name':'volume-id','Values':[d['VolumeId'] for d in disks]}])
            inventory['snapshots'] = [s['SnapshotId'] for s in snapshots]
        except (ClientError,BotoCoreError) as exc:
            inventory['errors'].append('DescribeSnapshots · '+web.aws_error(exc))
    return inventory


def refresh_profile(web, profile):
    # A slow periodic scan must not overwrite a newer manual scan of the same account.
    fetched_at = datetime.now(timezone.utc).isoformat()
    try:
        account, partition = identity(web, profile)
        data = web.instances(profile=profile, region='all', service='all')
    except Exception as exc:
        errors = json.dumps([{'profile': profile, 'message': web.aws_error(exc)}])
        with web.db() as c:
            c.execute('''INSERT INTO v2_inventory VALUES(?,?,?,?,?,?) ON CONFLICT(profile) DO UPDATE SET
                errors=excluded.errors WHERE v2_inventory.fetched_at<=excluded.fetched_at''',
                (profile, '', '', fetched_at, '[]', errors))
        return False
    items = []
    for item in data['items']:
        if item['state'] in DELETED_STATES:
            continue
        key = '/'.join([partition, account, item['region'], item['service'], item['id']])
        items.append(item | {'account_id': account, 'partition': partition, 'resource_key': key})
    with web.db() as c:
        c.execute('''INSERT INTO v2_inventory VALUES(?,?,?,?,?,?) ON CONFLICT(profile) DO UPDATE SET
            account_id=excluded.account_id, partition=excluded.partition, fetched_at=excluded.fetched_at,
            items=excluded.items, errors=excluded.errors WHERE v2_inventory.fetched_at<=excluded.fetched_at''',
            (profile, account, partition, fetched_at, json.dumps(items), json.dumps(data['errors'])))
    return True


def refresh(web):
    if not _refresh_lock.acquire(blocking=False):
        return False
    try:
        for profile in enabled_profiles(web):
            refresh_profile(web, profile)
        heartbeat(web, 'inventory')
        return True
    finally:
        _refresh_lock.release()


def inventory(web, profiles='', region='all', service='all', search='', offset=0, limit=50, group=''):
    allowed = set(enabled_profiles(web))
    chosen = set(profiles.split(',')) if profiles else allowed
    if not chosen <= allowed:
        raise HTTPException(400, 'Unknown account/profile')
    with web.db() as c:
        if group:
            chosen &= {r[0] for r in c.execute('SELECT profile FROM v2_account_settings WHERE group_name=?', (group,))}
        rows = c.execute('SELECT * FROM v2_inventory').fetchall()
        deleted = set()
        for record in c.execute("SELECT DISTINCT target FROM v2_items WHERE kind='delete' AND status='succeeded'"):
            target = json.loads(record['target'])
            key = '/'.join(target[field] for field in ('partition', 'account_id', 'region', 'service', 'instance'))
            # EC2 IDs cannot be reused. Lightsail names can, so match the generation too.
            generation = target.get('generation') if target['service'] == 'lightsail' else None
            if target['service'] != 'lightsail' or generation:
                deleted.add((key, generation))
        rotated = {}
        oldest = min((row['fetched_at'] for row in rows if row['profile'] in chosen), default=None)
        if oldest is not None:
            for record in c.execute("""SELECT target, result FROM v2_items
                WHERE kind='rotate_ip' AND status='succeeded' AND updated_at>=?""", (oldest[:19] + '+00:00',)):
                target, rotation = json.loads(record['target']), json.loads(record['result'])
                key = '/'.join(target[field] for field in ('partition', 'account_id', 'region', 'service', 'instance'))
                generation = target['generation'] if target['service'] == 'lightsail' else None
                if rotation['verified_at'] > rotated.get((key, generation), {}).get('verified_at', ''):
                    rotated[key, generation] = rotation
    result, errors, seen, updates = [], [], set(), {}
    for row in rows:
        if row['profile'] not in chosen:
            continue
        regions = set(scan_regions(web, row['profile'], web.regional_options(row['profile'])['ec2']))
        updates[row['profile']] = row['fetched_at']
        errors.extend(error for error in json.loads(row['errors']) if not error.get('region') or error['region'] in regions)
        for x in json.loads(row['items']):
            if x['region'] not in regions:
                continue
            key = x['resource_key']
            generation = x.get('generation') if x['service'] == 'lightsail' else None
            if x['state'] in DELETED_STATES or (key, generation) in deleted:
                continue
            if key in seen or (region != 'all' and x['region'] != region) or (service != 'all' and x['service'] != service):
                continue
            seen.add(key)
            rotation = rotated.get((key, generation))
            if rotation and rotation['verified_at'] > row['fetched_at']:
                x['ip'] = rotation['new_ip']
            if search.lower() not in json.dumps(x, ensure_ascii=False).lower():
                continue
            result.append(x)
    missing = chosen - updates.keys()
    errors.extend({'profile': p, 'message': 'Inventory not collected yet'} for p in sorted(missing))
    result.sort(key=lambda x: x['resource_key'])
    return {'items': result[offset:offset+limit], 'total': len(result), 'errors': errors, 'updated_at': updates}


def pages(api, operation, field, **kwargs):
    return [x for p in api.get_paginator(operation).paginate(**kwargs) for x in p.get(field, [])]


def select_targets(web, selector, period=300):
    profiles = selector.get('profiles', [])
    data = inventory(web, ','.join(profiles), selector.get('region', 'all'), selector.get('service', 'all'), limit=500)
    if data['errors']:
        raise HTTPException(409, 'Selector inventory is incomplete; wait for a successful refresh')
    result = []
    for item in data['items']:
        if not all(item.get('tags', {}).get(k) == v for k,v in selector['tags'].items()):
            continue
        if period == 60 and (item['service'] != 'ec2' or not item.get('detailed_monitoring')):
            raise HTTPException(400, 'Selector includes resources without EC2 detailed monitoring')
        if not item.get('generation'):
            raise HTTPException(409, 'Refresh inventory before using tag selectors')
        result.append({k: item.get(k, '') for k in ('profile','region','service','account_id','partition','generation','created_at')} |
                      {'instance': item['id'], 'period': period})
    if len(result) > 100:
        raise HTTPException(400, 'Selector exceeds 100 targets; narrow its tags or account scope')
    return result


def catalog(web, profile, region, service):
    web.valid_profile(profile)
    web.check_region(region, profile, service)
    if service == 'lightsail':
        api = web.client(profile, 'lightsail', region)
        def all_pages(method, field, **kwargs):
            values, token = [], None
            for _ in range(100):
                page = method(**kwargs, **({'pageToken': token} if token else {}))
                values.extend(page.get(field, []))
                token = page.get('nextPageToken')
                if not token:
                    return values
            raise HTTPException(502, 'Catalog pagination limit exceeded')
        bundles = all_pages(api.get_bundles, 'bundles', includeInactive=False)
        blueprints = all_pages(api.get_blueprints, 'blueprints', includeInactive=False)
        selected = next((r for r in api.get_regions(includeAvailabilityZones=True).get('regions', []) if r['name'] == region), {})
        return {'bundles': [{'id': b['bundleId'], 'name': b.get('name', ''), 'price_usd_per_month': b.get('price'),
                 'ram_gb': b.get('ramSizeInGb'), 'public_ipv4':b.get('publicIpv4AddressCount')}
                 for b in bundles if b.get('isActive', True)],
                'blueprints': [{'id': b['blueprintId'], 'name': b.get('name', ''), 'version': b.get('version', '')}
                  for b in blueprints if b.get('isActive', True) and b.get('platform') != 'WINDOWS' and 'windows' not in b['blueprintId'].lower()],
                'zones': [z['zoneName'] for z in selected.get('availabilityZones', []) if z.get('state', 'available') == 'available']}
    api = web.client(profile, 'ec2', region)
    return {
        'subnets': pages(api, 'describe_subnets', 'Subnets'),
        'security_groups': pages(api, 'describe_security_groups', 'SecurityGroups'),
        'vpcs': pages(api, 'describe_vpcs', 'Vpcs'),
        'key_pairs': api.describe_key_pairs().get('KeyPairs', []),
        'launch_templates': pages(api, 'describe_launch_templates', 'LaunchTemplates'),
        'instance_types': pages(api, 'describe_instance_types', 'InstanceTypes'),
        'images': api.describe_images(Owners=['self'], Filters=[{'Name': 'state', 'Values': ['available']},
                                   {'Name': 'platform-details', 'Values': ['Linux/UNIX']}]).get('Images', []),
        'note': 'Images include owned AMIs. An explicit public Linux AMI ID can also be validated at preview.',
    }
