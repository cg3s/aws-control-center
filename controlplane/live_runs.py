"""Single-instance exercises in the isolated live-test database."""
import json
import time
from uuid import uuid4

from fastapi import HTTPException, Request
from pydantic import Field
from .models import Strict, JobRequest
from .resources import enabled_profiles, identity
from .store import stamp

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
    security_group_id: str = Field(pattern=r'^sg-[0-9a-f]+$')
    instance_profile_arn: str = Field(default='',max_length=256)
    key_pair_name: str = Field(default='',max_length=256)
    public_ip: bool = False
    disk_gib: int = Field(default=20,ge=8,le=100)
    hours: int = Field(default=1,ge=1,le=24)
    auto_cleanup: bool = False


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
                              JOIN v2_items i ON i.job_id=j.id WHERE j.request_key LIKE ? ORDER BY j.created_at''',
                           ('live/'+run['id']+'/%',)):
            steps[r['request_key'].split('/')[-1]] = {'job_id':r['id'],'status':r['status'],'error':r['error'],
                                                      'result':json.loads(r['result'])}
    return steps


def validate_owner(web, run, instance):
    api = web.client(run['profile'],'ec2',run['region'])
    item = api.describe_instances(InstanceIds=[instance])['Reservations'][0]['Instances'][0]
    if item['InstanceId'] != instance or {'Key':'awscc-live-run','Value':run['id']} not in item.get('Tags',[]):
        raise HTTPException(409,'实例与测试运行的归属不一致')
    return item


def prepare(web, run, stage, actor):
    steps = progress(web,run)
    if stage in steps:
        raise HTTPException(409,'此步骤已提交，请查看关联任务')
    options = json.loads(run['settings'])
    if run['profile'] not in enabled_profiles(web) or identity(web,run['profile']) != (run['account_id'],run['partition']):
        raise HTTPException(409,'测试账户身份已变更')
    target = {'service':'ec2','profile':run['profile'],'region':run['region'],'instance':'test-'+run['id'][:12]}
    if stage == 'create':
        if time.time() >= run['expires']:
            raise HTTPException(409,'测试运行已到期')
        args = {k:options[k] for k in ('image_id','instance_type','subnet_id','disk_gib','public_ip','key_pair_name','instance_profile_arn')}
        args.update(security_group_ids=[options['security_group_id']],tags={'awscc-live-run':run['id']},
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
            inventory = {'instance':instance,'volumes':[b['Ebs']['VolumeId'] for b in item.get('BlockDeviceMappings',[]) if 'Ebs' in b],
                         'shared_groups':[g['GroupId'] for g in item.get('SecurityGroups',[])]}
            with web.db() as c:
                c.execute('UPDATE live_runs SET inventory=? WHERE id=?',(json.dumps(inventory),run['id']))
    req = JobRequest(request_key='live/'+run['id']+'/'+stage,items=[{'kind':stage,'target':target,'options':args}])
    preview = web.control_jobs.preview(req,actor)
    req.preview_id = preview['preview_id']
    return req,preview


def register(router, web):
    @router.post('/live-test/runs')
    def create_run(data: Exercise):
        enabled(web)
        web.check_region(data.region)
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
        req, view = prepare(web,load(web,identifier),stage,web.ip_of(request))
        return {'request':req.model_dump(), 'preview':view}

    @router.post('/live-test/runs/{identifier}/inspect')
    def inspect(identifier: str):
        run = load(web,identifier)
        if identity(web,run['profile']) != (run['account_id'],run['partition']):
            raise HTTPException(409,'测试账户身份已变更')
        return inspect_cleanup(web,run)


def inspect_cleanup(web,run):
    from botocore.exceptions import ClientError
    inventory = json.loads(run['inventory'])
    steps = progress(web,run)
    if not inventory or steps.get('delete',{}).get('status')!='succeeded':
        raise HTTPException(409,'终止任务尚未完成')
    api = web.client(run['profile'],'ec2',run['region'])
    remaining = []
    for volume in inventory['volumes']:
        try:
            if api.describe_volumes(VolumeIds=[volume])['Volumes']:
                remaining.append(volume)
        except ClientError as exc:
            if exc.response['Error']['Code']!='InvalidVolume.NotFound':
                raise
    status = '残留磁盘 '+', '.join(remaining) if remaining else '已核实实例终止、附加磁盘已释放'
    with web.db() as c:
        c.execute('UPDATE live_runs SET cleanup=? WHERE id=?',(status,run['id']))
    return {'status':status,'shared_groups':inventory['shared_groups']}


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
                req,_ = prepare(web,row,'delete','live-test-expiry')
                req.confirm = 'DELETE'
                web.control_jobs.submit(req,'live-test-expiry')
            elif steps['delete']['status']=='succeeded':
                if identity(web,row['profile']) == (row['account_id'],row['partition']):
                    inspect_cleanup(web,row)
        except Exception as exc:
            with web.db() as c:
                c.execute('UPDATE live_runs SET cleanup=? WHERE id=?',(web.aws_error(exc),row['id']))
