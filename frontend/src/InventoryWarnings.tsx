import {Alert} from 'antd';
import {regionLabel} from './api';

export type InventoryIssue = {profile?: string; region?: string; service?: string; message: string};

function issueMessage(message: string) {
  const code = message.split(':', 1)[0];
  if (code === 'RegionSetupInProgressException') {
    return 'Lightsail 正在初始化此区域。等几分钟后再刷新 AWS 清单。';
  }
  if (code === 'ConnectTimeoutError') {
    return '连接 AWS 区域接口超时。若反复出现，请检查面板服务器到该接口的网络。';
  }
  return message === 'Inventory not collected yet' ? '正在等待首次清单扫描。' : message;
}

export function InventoryWarnings({issues, region, service}: {
  issues?: InventoryIssue[]; region: string; service: string;
}) {
  const relevant = issues?.filter(issue =>
    (!issue.region || region === 'all' || issue.region === region) &&
    (!issue.service || issue.service === 'all' || service === 'all' || issue.service === service));
  if (!relevant?.length) return null;
  return <Alert type="warning" showIcon message="部分 AWS 清单暂不可用" description={
    <ul className="inventory-issues">
      {relevant.map(({profile, region, service, message}, index) => {
        const location = [profile, region && regionLabel(region),
          service === 'ec2' ? 'EC2' : service === 'lightsail' ? 'Lightsail' : undefined].filter(Boolean).join(' · ');
        return <li key={index}>{location && <><strong>{location}</strong><br/></>}{issueMessage(message)}</li>;
      })}
    </ul>
  }/>;
}
