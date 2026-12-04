import {useEffect, useState} from 'react';
import {Alert, Button, Descriptions, Empty, Modal, Spin, Table, Tag} from 'antd';
import {api, Configuration, Resource, Target} from './api';
import {CompactFields, CompactList, useCompactLayout} from './Responsive';
import {ErrorBox} from './shared';

const metrics = {
  total: {label:'入站 + 出站流量', unit:'GiB'},
  inbound: {label:'入站流量', unit:'GiB'},
  outbound: {label:'出站流量', unit:'GiB'},
  rate_mbps: {label:'平均总速率', unit:'Mbps'},
};
const numbers = new Intl.NumberFormat('zh-CN', {maximumSignificantDigits: 8});

type SimulationItem = {
  target: Target | Target[];
  value: number;
  complete: boolean;
  would_exceed: boolean;
  covered_buckets: number;
  expected_buckets: number;
};
type Simulation = {
  start: number;
  end: number;
  timezone: string;
  metric: keyof typeof metrics;
  threshold: number;
  items: SimulationItem[];
};

function targetKey(target: Target) {
  return JSON.stringify([target.profile, target.region, target.service, target.instance]);
}

function windowLabel({start,end,timezone}: Simulation) {
  const options: Intl.DateTimeFormatOptions = {
    year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23',
  };
  let formatter: Intl.DateTimeFormat;
  let zone = timezone;
  try {
    formatter = new Intl.DateTimeFormat('zh-CN', {...options,timeZone:zone});
  } catch {
    zone = 'UTC';
    formatter = new Intl.DateTimeFormat('zh-CN', {...options,timeZone:zone});
  }
  return `${formatter.format(start*1000)} 至 ${formatter.format(end*1000)}（${zone}）`;
}

function judgment(item: SimulationItem) {
  if (!item.complete) return <Tag color="gold">数据不足</Tag>;
  return item.would_exceed ? <Tag color="volcano">达到阈值</Tag> : <Tag color="green">未达到阈值</Tag>;
}

export function RuleSimulation({rule, resources, close}: {
  rule: Configuration; resources?: Resource[]; close: () => void;
}) {
  const compactLayout = useCompactLayout();
  const [result, setResult] = useState<Simulation>();
  const [error, setError] = useState('');
  useEffect(() => {
    const request = new AbortController();
    void api<Simulation>(`/rules/${rule.id}/simulate`, {method:'POST',signal:request.signal})
      .then(setResult)
      .catch(e=>{if (!request.signal.aborted) setError(String(e));});
    return () => request.abort();
  }, [rule.id]);

  const names = new Map(resources?.map(resource=>[targetKey({...resource,instance:resource.id}),resource.name]));
  const instance = (target: Target) => {
    const name = names.get(targetKey(target)) || target.instance;
    const identity = [target.profile, target.region, target.service];
    if (name !== target.instance) identity.push(target.instance);
    return <><strong>{name}</strong><small className="simulation-target-meta">{identity.join(' · ')}</small></>;
  };
  const targetLabel = ({target}: SimulationItem) => Array.isArray(target) ?
    <details className="simulation-group"><summary>合计 · {target.length} 台实例</summary>
      <ul>{target.map(member=><li key={targetKey(member)}>{instance(member)}</li>)}</ul>
    </details> : instance(target);
  const rowKey = ({target}: SimulationItem) => Array.isArray(target) ? 'group' : targetKey(target);
  const coverage = (item: SimulationItem) => `${item.covered_buckets} / ${item.expected_buckets}`;
  const unit = result ? metrics[result.metric].unit : '';
  const observed = (item: SimulationItem) => item.covered_buckets || item.value > 0 ?
    `${numbers.format(item.value)} ${unit}` : '—';

  return <Modal open title="历史模拟结果" width={760} className="simulation-review" onCancel={close}
    footer={<Button onClick={close}>关闭</Button>}>
    <div className="simulation-content">
      <div><strong>{rule.name}</strong> <Tag>v{rule.version}</Tag></div>
      <ErrorBox error={error}/>
      {!result && !error && <div role="status"><Spin size="small"/> 正在读取历史采样</div>}
      {result && <>
        <Descriptions size="small" column={1} items={[
          {key:'range',label:'统计时段',children:windowLabel(result)},
          {key:'metric',label:'监控指标',children:metrics[result.metric].label},
          {key:'threshold',label:'触发阈值',children:`${numbers.format(result.threshold)} ${unit}`},
        ]}/>
        <Alert type="info" showIcon message="模拟仅比较这个时段的采样值与阈值。实际触发还受连续超限次数、冷却时间等条件影响。"/>
        {!result.items.length ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的监控实例"/> :
          compactLayout ? <CompactList items={result.items} rowKey={rowKey} pageSize={8} renderItem={item=><>
            <div className="simulation-result-header"><div>{targetLabel(item)}</div>{judgment(item)}</div>
            <CompactFields items={[
              {label:'观测值',value:observed(item)},
              {label:'完整采样 / 应有采样',value:coverage(item)},
            ]}/>
          </>}/> : <Table size="small" rowKey={rowKey} dataSource={result.items} pagination={{pageSize:8,hideOnSinglePage:true}} columns={[
            {title:'监控目标',render:(_,item)=>targetLabel(item)},
            {title:'观测值',render:(_,item)=>observed(item)},
            {title:'完整采样 / 应有采样',render:(_,item)=>coverage(item)},
            {title:'判断',render:(_,item)=>judgment(item)},
          ]}/>}
      </>}
    </div>
  </Modal>;
}
