"""Read-only probes for an isolated live-test deployment."""
import time
from datetime import datetime, timedelta, timezone

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from .resources import enabled_profiles
from .store import stamp


def diagnose(web, profile, region, probe):
    if not web.LIVE_TEST:
        raise HTTPException(404, '开发测试环境未开启')
    web.check_region(region, profile)
    if profile not in enabled_profiles(web):
        raise HTTPException(400, '请选择已启用的测试账户')
    today = datetime.now(timezone.utc).date()
    checks = {
        'identity': ('sts', region, 'get_caller_identity', 'sts:GetCallerIdentity', {}),
        'account': ('account', 'us-east-1', 'get_account_information', 'account:GetAccountInformation', {}),
        'quotas': ('service-quotas', region, 'list_service_quotas', 'servicequotas:ListServiceQuotas',
                   {'ServiceCode': 'ec2', 'MaxResults': 1}),
        'catalog': ('ec2', region, 'describe_subnets', 'ec2:DescribeSubnets', {'MaxResults': 5}),
        'billing': ('ce', 'us-east-1', 'get_cost_and_usage', 'ce:GetCostAndUsage', {
            'TimePeriod': {'Start': (today - timedelta(days=1)).isoformat(), 'End': today.isoformat()},
            'Granularity': 'DAILY', 'Metrics': ['UnblendedCost']}),
        'ssm': ('ssm', region, 'describe_instance_information', 'ssm:DescribeInstanceInformation', {'MaxResults': 5}),
    }
    if probe not in checks:
        raise HTTPException(400, '未知诊断项目')
    service, endpoint, operation, action, arguments = checks[probe]
    result = {'probe': probe, 'profile': profile, 'region': endpoint, 'action': action, 'checked_at': stamp()}
    started = time.monotonic()
    try:
        api = web.client(profile, service, endpoint)
        if not hasattr(api, operation):
            raise HTTPException(503, '当前 AWS SDK 缺少此接口，请升级 boto3 与 botocore')
        data = getattr(api, operation)(**arguments)
        summary = {
            'identity': lambda: data['Account'],
            'account': lambda: data['AccountCreatedDate'].isoformat(),
            'quotas': lambda: f"返回 {len(data['Quotas'])} 条配额样本",
            'catalog': lambda: f"返回 {len(data['Subnets'])} 个子网样本",
            'billing': lambda: f"返回 {len(data['ResultsByTime'])} 个账单日期桶",
            'ssm': lambda: f"返回 {len(data['InstanceInformationList'])} 台受管节点样本",
        }
        result.update(ok=True, detail=summary[probe](), request_id=data.get('ResponseMetadata', {}).get('RequestId'))
    except (ClientError, BotoCoreError, HTTPException) as exc:
        metadata = exc.response.get('ResponseMetadata', {}) if isinstance(exc, ClientError) else {}
        result.update(ok=False, detail=exc.detail if isinstance(exc, HTTPException) else web.aws_error(exc),
                      request_id=metadata.get('RequestId'))
    result['elapsed_ms'] = round((time.monotonic() - started) * 1000)
    return result
