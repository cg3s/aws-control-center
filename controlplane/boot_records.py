import re
import json
import time
from datetime import datetime

from botocore.exceptions import ClientError, BotoCoreError
from fastapi import HTTPException
from . import ssh
from .bootstrap import VERIFY_BOOT
from .store import documents, stamp


def resource_key(target):
    return '/'.join(target[k] for k in ('partition','account_id','region','service','instance'))


def schedule_history(web):
    """Collect recent guest boots for managed running instances, including external reboots."""
    from .models import JobItem
    from .resources import enabled_profiles
    profiles = set(enabled_profiles(web))
    with web.db() as c:
        managed = {r[0] for r in c.execute('SELECT resource FROM boot_versions')}
        cached = c.execute('SELECT profile,items FROM v2_inventory').fetchall() if managed else []
    bucket = int(time.time()//3600)
    for row in cached:
        if row['profile'] not in profiles:
            continue
        for item in json.loads(row['items']):
            key = item['resource_key']
            if key not in managed or item['state']!='running':
                continue
            request_key = f'boot-history/{key}/{bucket}'
            with web.db() as c:
                if c.execute('SELECT 1 FROM v2_jobs WHERE request_key=?',(request_key,)).fetchone():
                    continue
            target = {k:item[k] for k in ('profile','account_id','partition','region','service')}
            target['instance'] = item['id']
            try:
                payload = web.control_jobs.prepare(JobItem(kind='bootstrap_verify',target=target))
            except (HTTPException,ClientError,BotoCoreError):
                continue
            web.control_jobs.enqueue([payload],request_key,request_key,'boot-history')


def verify(web, target, row, payload, result):
    started = datetime.fromisoformat(row['attempted_at']).timestamp()
    expires = time.time() - started > 1800
    region, profile, instance = target['region'], target['profile'], target['instance']
    result.update(verified_at=stamp())
    script = {'body': VERIFY_BOOT, 'timeout': 1000}
    retry = row['kind']=='boot_retry'
    if retry:
        # All three values come from validated records or the queue-generated UUID.
        boot_id,version,attempt = payload['retry_boot_id'],payload['expected_boot_version'],row['id']
        if not (re.fullmatch('[a-f0-9-]{36}',boot_id) and re.fullmatch('[a-f0-9]{64}',version)
                and re.fullmatch('[a-f0-9-]{36}',attempt)):
            raise HTTPException(400,'启动记录格式错误')
        script['body'] = (f'export AWSCC_BOOT_ATTEMPT={attempt}\n'
                          f'/bin/bash /var/lib/awscc/boot-runner.sh {boot_id} {version} {attempt} || true\n'+VERIFY_BOOT)
        script['timeout'] = 1600
    try:
        command = result.get('ssm_command')
        if command:
            invocation = web.client(profile,'ssm',region).get_command_invocation(CommandId=command, InstanceId=instance)
            status = invocation['Status']
            if status in ('Pending','InProgress','Delayed'):
                result['bootstrap_status'] = '核验中'
                return ('unknown' if expires else 'verifying'), result
            if status != 'Success' and invocation.get('ResponseCode', -1) < 0:
                result.pop('ssm_command',None)
                result.update(ssm_error='SSM 核验未完成 · '+status,bootstrap_status='尝试 SSH 核验')
                return ('unknown' if expires else 'verifying'),result
            execution = {'stdout':invocation.get('StandardOutputContent',''), 'stderr':invocation.get('StandardErrorContent',''),
                         'exit_code':invocation['ResponseCode']}
        else:
            if not result.get('ssm_error'):
                try:
                    ssm = web.mutation_client(profile,'ssm',region)
                    reply = ssm.send_command(InstanceIds=[instance], DocumentName='AWS-RunShellScript',
                        Parameters={'commands':["bash <<'AWSCC_VERIFY'\n"+script['body']+'\nAWSCC_VERIFY'],
                                    'executionTimeout':[str(script['timeout'])]},
                        TimeoutSeconds=120)
                    result.update(ssm_command=reply['Command']['CommandId'], bootstrap_status='等待 SSM 核验')
                    return 'verifying', result
                except (BotoCoreError,ClientError) as exc:
                    result['ssm_error'] = web.aws_error(exc)
            connection = payload.get('connection')
            if not connection:
                key = resource_key(target)
                connection = next((d['payload'] for d in documents(web,'connection') if d['payload'].get('resource_key')==key), None)
            if not connection:
                result.update(bootstrap_status='SSM 暂不可用，未绑定 SSH')
                if not expires:
                    result.pop('ssm_error',None)
                return ('unknown' if expires else 'verifying'), result
            execution = ssh.execute(web,target,connection,script)
    except (ClientError,BotoCoreError,HTTPException,OSError) as exc:
        if isinstance(exc,ClientError) and result.get('ssm_command') and exc.response.get('Error',{}).get('Code') in (
                'AccessDenied','AccessDeniedException','InvalidCommandId'):
            result.pop('ssm_command',None)
            result['ssm_error'] = web.aws_error(exc)
        result.update(bootstrap_status='无法读取执行记录', verification_error=web.aws_error(exc))
        return ('unknown' if expires else 'verifying'), result
    payload['execution'] = execution
    result.update(output_available=True, exit_code=execution['exit_code'])
    historical = execution['stdout'].split('boot_id=',1)[0]
    for line in historical.splitlines():
        match = re.fullmatch(r'AWSCC_HISTORY ([a-f0-9-]{36}) ([a-f0-9]{64}) (i-[a-f0-9]+) ([\d:T-]+Z) '
                             r'([\d:T-]+Z|unknown) (succeeded|failed|timeout|interrupted) (-?\d+)',line)
        if match and match[3]==instance:
            with web.db() as c:
                c.execute('INSERT OR REPLACE INTO boot_records VALUES(?,?,?,?,?,?,?)',
                          (resource_key(target),match[1],match[2],match[4],match[5],match[6],int(match[7])))
    header = re.search(r'^boot_id=([a-f0-9-]{36}) version=([a-f0-9]{64}) boot_time=(\d+)\n'
                       r'status=(succeeded|failed|timeout) instance_id=(i-[a-f0-9]+)\n'
                       r'started_at=([\d:T-]+Z) ended_at=([\d:T-]+Z) exit_code=(\d+)$', execution['stdout'], re.M)
    if not header:
        if execution['exit_code'] == 0 and not payload.get('expected_boot_version') and '仅首次初始化' in execution['stdout']:
            return 'succeeded', result | {'bootstrap_status':'仅首次初始化已完成'}
        return 'failed', result | {'bootstrap_status':'未取得完整启动记录'}
    boot, version, boot_time, status, reported, began, ended, code = header.groups()
    if reported != instance or payload.get('expected_boot_version',version) != version:
        return 'unknown', result | {'bootstrap_status':'启动记录的实例或脚本版本不符'}
    if row['kind'] in ('reboot','start') and int(boot_time) < int(started):
        result.pop('ssm_command',None)
        return ('unknown' if expires else 'verifying'), result | {'bootstrap_status':'等待新的开机记录'}
    with web.db() as c:
        values = (resource_key(target),boot,version,began,ended,status,int(code))
        if retry:
            result['attempt_id'] = row['id']
            c.execute('INSERT OR REPLACE INTO boot_attempts VALUES(?,?,?,?,?,?,?,?)',(*values,row['id']))
        else:
            c.execute('INSERT OR REPLACE INTO boot_records VALUES(?,?,?,?,?,?,?)',values)
    result.update(boot_id=boot,boot_version=version,bootstrap_status=status,exit_code=int(code),started_at=began,ended_at=ended)
    return ('succeeded' if status=='succeeded' and execution['exit_code']==0 else 'failed'),result
