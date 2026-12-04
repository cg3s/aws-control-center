"""Single-instance exercises in the isolated live-test database."""
import json
import re
import time
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException, Request
from pydantic import Field, model_validator
from .models import Strict, JobRequest
from .resources import enabled_profiles, identity
from .store import stamp

PUBLIC_IMAGES = {
    '/aws/service/canonical/ubuntu/server/noble/stable/current/amd64/hvm/ebs-gp3/ami-id': 'Ubuntu 24.04 LTS x86_64',
    '/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64': 'Amazon Linux 2023 x86_64',
}
RETRYABLE_CLEANUP = {'failed', 'canceled', 'unknown'}

EXERCISE_SCRIPT = """set -eu
cd /var/lib/awscc
boot=$(cat /proc/sys/kernel/random/boot_id)
printf '%s %s v1\n' "$boot" "$(date -u +%FT%TZ)" >> boot-exercise
first=$(wc -l < first-exercise)
count=$(wc -l < boot-exercise)
unique=$(cut -d ' ' -f1 boot-exercise | sort -u | wc -l)
printf 'first_runs=%s boot_runs=%s unique_boots=%s\n' "$first" "$count" "$unique"
test "$first" -eq 1 && test "$count" -eq "$unique"
"""


class Exercise(Strict):
    profile: str
    region: str
    image_id: str = Field(pattern=r'^ami-[0-9a-f]+$')
    instance_type: str = Field(min_length=1, max_length=64)
    subnet_id: str = Field(pattern=r'^subnet-[0-9a-f]+$')
    security_group_id: str = Field(default='',pattern=r'^(?:sg-[0-9a-f]+)?$')
    dedicated_group: bool = False
    instance_profile_arn: str = Field(default='',max_length=256)
    key_pair_name: str = Field(default='',max_length=256)
    public_ip: bool = False
    disk_gib: int = Field(default=20,ge=8,le=100)
    hours: int = Field(default=1,ge=1,le=24)
    auto_cleanup: bool = False

    @model_validator(mode='after')
    def validate_group_choice(self):
        if self.dedicated_group == bool(self.security_group_id):
            raise ValueError('请选择已有安全组或为本次演练创建专用安全组')
        return self


def enabled(web):
    if not web.LIVE_TEST:
        raise HTTPException(404,'真实联调仅在开发测试环境启用')


def load(web, run_id):
    enabled(web)
    with web.db() as c:
        row = c.execute('SELECT * FROM live_runs WHERE id=?',(run_id,)).fetchone()
    if not row:
        raise HTTPException(404,'测试运行不存在')
    return dict(row)


def progress(web, run):
    steps = {}
    with web.db() as c:
        for r in c.execute('''SELECT j.request_key,j.id,i.status,i.error,i.result FROM v2_jobs j
                              JOIN v2_items i ON i.job_id=j.id WHERE j.request_key LIKE ? ORDER BY j.rowid''',
                           ('live/'+run['id']+'/%',)):
            parts = r['request_key'].split('/')
            if len(parts) not in (3,4) or (len(parts)==4 and not parts[3].isdigit()):
                continue
            steps[parts[2]] = {'job_id':r['id'],'status':r['status'],'error':r['error'],
                              'attempt':int(parts[3]) if len(parts)==4 else 1,'result':json.loads(r['result'])}
    return steps


def ensure_create_window(c, run_id):
    row = c.execute('SELECT expires FROM live_runs WHERE id=?',(run_id,)).fetchone()
    if not row or row['expires'] <= time.time():
        raise HTTPException(409,'测试运行已到期，禁止再创建实例')


def validate_submission(c, request_key, items):
    if not request_key.startswith('live/'):
        return
    parts = request_key.split('/')
    if len(parts) not in (3,4) or len(items)!=1 or items[0].get('live_run_id')!=parts[1] or items[0]['kind']!=parts[2]:
        raise HTTPException(409,'请在真实联调页预览此操作')
    run = c.execute('SELECT * FROM live_runs WHERE id=?',(parts[1],)).fetchone()
    target = items[0]['target']
    if not run or any(run[field]!=target[field] for field in ('profile','region','account_id','partition')):
        raise HTTPException(409,'测试运行的目标账户或区域已变更')
    if parts[2]=='create':
        ensure_create_window(c,parts[1])
        if bool(items[0].get('live_group')) != bool(json.loads(run['settings']).get('dedicated_group')):
            raise HTTPException(409,'演练的安全组配置已变更，请重新预览')
    elif len(parts)==4:
        previous = int(parts[3])-1
        prior_key = '/'.join(parts[:3]) + ('/'+str(previous) if previous>1 else '')
        prior = c.execute('SELECT i.status FROM v2_jobs j JOIN v2_items i ON i.job_id=j.id WHERE j.request_key=?',
                          (prior_key,)).fetchone()
        if not prior or prior['status'] not in RETRYABLE_CLEANUP:
            raise HTTPException(409,'上一条清理任务的状态已变更，请核对任务后重新预览')


def validate_owner(web, run, instance):
    api = web.client(run['profile'],'ec2',run['region'])
    item = api.describe_instances(InstanceIds=[instance])['Reservations'][0]['Instances'][0]
    if item['InstanceId'] != instance or {'Key':'awscc-live-run','Value':run['id']} not in item.get('Tags',[]):
        raise HTTPException(409,'实例与测试运行的归属不一致')
    return item


def find_owned_group(api, scope, run_id):
    filters = [{'Name':'vpc-id','Values':[scope['vpc']]},{'Name':'group-name','Values':[scope['name']]}]
    if scope.get('id'):
        filters.append({'Name':'group-id','Values':[scope['id']]})
    groups = api.describe_security_groups(Filters=filters)['SecurityGroups']
    if not groups:
        return None
    group = groups[0]
    if (len(groups)!=1 or group['GroupName']!=scope['name'] or group['VpcId']!=scope['vpc']
            or (scope.get('id') and group['GroupId']!=scope['id'])
            or {'Key':'awscc-live-run','Value':run_id} not in group.get('Tags',[])):
        raise HTTPException(409,'无法核实专用安全组归属')
    return group


def record_owned_group(web, run_id, scope):
    with web.db() as c:
        c.execute("UPDATE live_runs SET inventory=json_set(inventory,'$.owned_group',json(?)) WHERE id=?",
                  (json.dumps(scope),run_id))


def attach_owned_group(web, read, write, run_id, scope):
    group = find_owned_group(read,scope,run_id)
    if group:
        if group.get('IpPermissions'):
            raise HTTPException(409,'演练专用安全组出现入站规则，请清理后重新演练')
        group_id = group['GroupId']
    else:
        record_owned_group(web,run_id,scope)
        group_id = write.create_security_group(GroupName=scope['name'],VpcId=scope['vpc'],
            Description='AWSCC temporary live exercise security group',
            TagSpecifications=[{'ResourceType':'security-group','Tags':[{'Key':'awscc-live-run','Value':run_id}]}],
        )['GroupId']
    record_owned_group(web,run_id,scope | {'id':group_id})
    return group_id


def cleanup_group(web, run, api, scope):
    scope = {key:value for key,value in scope.items() if key!='interfaces'}
    group = find_owned_group(api,scope,run['id'])
    if not group:
        return scope | {'cleanup':'已确认不存在'}
    group_id = group['GroupId']
    scope = scope | {'id':group_id}
    attached = api.describe_network_interfaces(Filters=[{'Name':'group-id','Values':[group_id]}])['NetworkInterfaces']
    if attached:
        return scope | {'cleanup':'仍有关联的网卡','interfaces':[x['NetworkInterfaceId'] for x in attached]}
    try:
        write = web.mutation_client(run['profile'],'ec2',run['region'])
        write.delete_security_group(GroupId=group_id)
    except ClientError as exc:
        if exc.response['Error']['Code']!='InvalidGroup.NotFound':
            raise
        return scope | {'cleanup':'已确认不存在'}
    state = '等待 AWS 确认删除' if find_owned_group(api,scope,run['id']) else '已确认不存在'
    return scope | {'cleanup':state}


def prepare(web, run, stage, actor):
    steps = progress(web,run)
    prior = steps.get(stage)
    if prior and (stage!='delete' or prior['status'] not in RETRYABLE_CLEANUP):
        raise HTTPException(409,'此步骤已提交，请查看关联任务')
    options = json.loads(run['settings'])
    if run['profile'] not in enabled_profiles(web) or identity(web,run['profile']) != (run['account_id'],run['partition']):
        raise HTTPException(409,'测试账户身份已变更')
    target = {'service':'ec2','profile':run['profile'],'region':run['region'],'instance':'test-'+run['id'][:12]}
    if stage == 'create':
        if time.time() >= run['expires']:
            raise HTTPException(409,'测试运行已到期')
        args = {k:options[k] for k in ('image_id','instance_type','subnet_id','disk_gib','public_ip','key_pair_name','instance_profile_arn')}
        args.update(security_group_ids=[] if options.get('dedicated_group') else [options['security_group_id']],
                    tags={'awscc-live-run':run['id']},
                    launch={'user_data':'install -d -m 0700 /var/lib/awscc\ndate -u >> /var/lib/awscc/first-exercise',
                            'every_boot':EXERCISE_SCRIPT})
    else:
        previous = {'reboot':'create','stop':'reboot','start':'stop','delete':'create'}.get(stage)
        if not previous or previous not in steps:
            raise HTTPException(409,'请先完成前一步骤')
        if stage != 'delete' and steps[previous]['status'] != 'succeeded':
            raise HTTPException(409,'前一步尚未核验成功')
        instance = steps['create']['result'].get('instance_id')
        if not instance:
            raise HTTPException(409,'尚未确认实例 ID，请先核验创建任务')
        item = validate_owner(web,run,instance)
        target['instance'] = instance
        args = {}
        if stage=='delete':
            with web.db() as c:
                c.execute('BEGIN IMMEDIATE')
                inventory = json.loads(c.execute('SELECT inventory FROM live_runs WHERE id=?',(run['id'],)).fetchone()[0])
                volumes = [b['Ebs']['VolumeId'] for b in item.get('BlockDeviceMappings',[]) if 'Ebs' in b]
                owned = inventory.get('owned_group',{}).get('id')
                groups = [g['GroupId'] for g in item.get('SecurityGroups',[]) if g['GroupId']!=owned]
                inventory.update(instance=instance,volumes=sorted(set(inventory.get('volumes',[])+volumes)),
                                 shared_groups=sorted(set(inventory.get('shared_groups',[])+groups)))
                c.execute('UPDATE live_runs SET inventory=? WHERE id=?',(json.dumps(inventory),run['id']))
    request_key = 'live/'+run['id']+'/'+stage
    if prior:
        request_key += '/'+str(prior['attempt']+1)
    req = JobRequest(request_key=request_key,items=[{'kind':stage,'target':target,'options':args}])
    preview = web.control_jobs.preview(req,actor,live_run_id=run['id'],
        dedicated_group=stage=='create' and options.get('dedicated_group',False),
        live_inventory=inventory if stage=='delete' else None)
    req.preview_id = preview['preview_id']
    return req,preview


def register(router, web):
    @router.get('/live-test/images')
    def images(profile: str, region: str):
        enabled(web)
        web.check_region(region, profile)
        if profile not in enabled_profiles(web):
            raise HTTPException(400,'请选择已启用的测试账户')
        try:
            ssm = web.client(profile,'ssm',region)
            values = ssm.get_parameters(Names=list(PUBLIC_IMAGES)).get('Parameters',[])
        except (ClientError,BotoCoreError) as exc:
            raise HTTPException(502,'读取区域公开镜像失败（ssm:GetParameters） · '+web.aws_error(exc)) from None
        return {'items': [{'id':p['Value'],'name':PUBLIC_IMAGES[p['Name']]} for p in values
                          if p['Name'] in PUBLIC_IMAGES and re.fullmatch(r'ami-[0-9a-f]+',p['Value'])]}

    @router.post('/live-test/runs')
    def create_run(data: Exercise):
        enabled(web)
        web.check_region(data.region, data.profile)
        if data.profile not in enabled_profiles(web):
            raise HTTPException(400,'请选择已启用的测试账户')
        account, partition = identity(web,data.profile)
        identifier = str(uuid4())
        with web.db() as c:
            c.execute('INSERT INTO live_runs VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (identifier,data.profile,account,partition,data.region,stamp(),time.time()+3600*data.hours,
                       data.model_dump_json(),'{}',''))
        return {'id':identifier}

    @router.get('/live-test/runs')
    def runs(profile: str):
        enabled(web)
        with web.db() as c:
            rows = c.execute('SELECT * FROM live_runs WHERE profile=? ORDER BY created_at DESC',(profile,)).fetchall()
        return {'items':[{'id':r['id'],'region':r['region'],'expires':r['expires'],'created_at':r['created_at'],
                          'steps':progress(web,r),'inventory':json.loads(r['inventory']),'cleanup':r['cleanup']} for r in rows]}

    @router.post('/live-test/runs/{identifier}/preview')
    def preview(identifier: str, stage: str, request: Request):
        try:
            req, view = prepare(web,load(web,identifier),stage,web.ip_of(request))
        except (ClientError,BotoCoreError) as exc:
            raise HTTPException(502,web.aws_error(exc)) from None
        return {'request':req.model_dump(), 'preview':view}

    @router.post('/live-test/runs/{identifier}/inspect')
    def inspect(identifier: str):
        run = load(web,identifier)
        if identity(web,run['profile']) != (run['account_id'],run['partition']):
            raise HTTPException(409,'测试账户身份已变更')
        try:
            return inspect_cleanup(web,run)
        except (ClientError,BotoCoreError) as exc:
            raise HTTPException(502,web.aws_error(exc)) from None


def inspect_cleanup(web,run):
    inventory = json.loads(run['inventory'])
    steps = progress(web,run)
    scope = inventory.get('owned_group')
    created = steps.get('create',{})
    partial_create = created.get('status') in ('failed','unknown') and not created['result'].get('instance_id')
    if not inventory or (steps.get('delete',{}).get('status')!='succeeded' and not (scope and partial_create)):
        raise HTTPException(409,'终止任务尚未完成')
    api = web.client(run['profile'],'ec2',run['region'])
    if partial_create and created['status']=='unknown':
        matches = api.describe_instances(Filters=[
            {'Name':'tag:awscc-live-run','Values':[run['id']]},
            {'Name':'instance-state-name','Values':['pending','running','shutting-down','stopping','stopped']},
        ])
        if any(r['Instances'] for r in matches['Reservations']) or matches.get('NextToken'):
            raise HTTPException(409,'AWS 仍有本次演练的实例，请先核验创建任务以确认实例 ID')
    remaining = []
    for volume in inventory.get('volumes',[]):
        try:
            if api.describe_volumes(VolumeIds=[volume])['Volumes']:
                remaining.append(volume)
        except ClientError as exc:
            if exc.response['Error']['Code']!='InvalidVolume.NotFound':
                raise
    problems = ['残留磁盘 '+', '.join(remaining)] if remaining else []
    if scope:
        try:
            scope = cleanup_group(web,run,api,scope)
        except (BotoCoreError,ClientError,HTTPException) as exc:
            scope = scope | {'cleanup':exc.detail if isinstance(exc,HTTPException) else web.aws_error(exc)}
        inventory['owned_group'] = scope
        if scope['cleanup']!='已确认不存在':
            problems.append('专用安全组 '+scope.get('id',scope['name'])+' · '+scope['cleanup'])
    inventory['remaining_volumes'] = remaining
    status = '；'.join(problems) if problems else '已核实本次演练无残留资源'
    with web.db() as c:
        c.execute('UPDATE live_runs SET inventory=?,cleanup=? WHERE id=?',(json.dumps(inventory),status,run['id']))
    return {'status':status,'shared_groups':inventory.get('shared_groups',[]),'owned_group':scope}


def expire(web):
    """Submit only the cleanup explicitly selected for this run."""
    if not web.LIVE_TEST:
        return
    with web.db() as c:
        rows = c.execute("SELECT * FROM live_runs WHERE expires<=? AND json_extract(settings,'$.auto_cleanup')=1 AND cleanup NOT LIKE '已核实%'",
                         (time.time(),)).fetchall()
    for row in rows:
        steps = progress(web,row)
        if 'create' not in steps:
            continue
        try:
            if 'delete' not in steps:
                if steps['create']['status'] in ('failed','unknown') and not steps['create']['result'].get('instance_id'):
                    if json.loads(row['inventory']).get('owned_group') and identity(web,row['profile']) == (row['account_id'],row['partition']):
                        inspect_cleanup(web,row)
                    continue
                req,_ = prepare(web,row,'delete','live-test-expiry')
                req.confirm = 'DELETE'
                web.control_jobs.submit(req,'live-test-expiry')
            elif steps['delete']['status']=='succeeded':
                if identity(web,row['profile']) == (row['account_id'],row['partition']):
                    inspect_cleanup(web,row)
            elif steps['delete']['status'] in RETRYABLE_CLEANUP:
                with web.db() as c:
                    c.execute('UPDATE live_runs SET cleanup=? WHERE id=?',
                              ('到期清理尚未核实，可重新预览清理',row['id']))
        except Exception as exc:
            with web.db() as c:
                error = exc.detail if isinstance(exc,HTTPException) else web.aws_error(exc)
                c.execute('UPDATE live_runs SET cleanup=? WHERE id=?',(error,row['id']))
