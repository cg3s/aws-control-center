import {useState} from 'react';
import {Alert, Button, Card, Select, Space, Table} from 'antd';
import {post, qs} from './api';
import {attempt, ErrorBox, useRemote} from './shared';

type Region = {RegionName:string; OptInStatus:string};
type Quota = {code:string; name:string; unit:string; applied:number|null; default:number|null;
  usage:number|null; remaining:number|null; source:string|null; sampled_at:string|null; usage_error:string|null; global:boolean};
type Scan = {region:string; service:string; pending:boolean; stale:boolean; updated_at?:string; checked_at?:string; error:string; data:{
  account_id?:string; created_at?:string; created_checked_at?:string; account_error?:string; regions_error?:string; regions?:Region[];
  services?:{ServiceCode:string;ServiceName:string}[]; quotas?:Quota[]}};

export function AccountHealth({profile, regions, epoch, refresh}: {
  profile:string; regions:string[]; epoch:number; refresh:()=>Promise<void>;
}) {
  const query = useRemote<{items:Scan[];global_quotas:(Quota & {service:string})[]}>('/account-health?' + qs({profile}),epoch);
  const [selected,setSelected] = useState(''), [service,setService] = useState('ec2');
  const scans = query.data?.items ?? [], root = scans.find(x => !x.region);
  const all = root?.data.regions ?? [];
  const common = (region:string,code:string) => {
    const q = scans.filter(s=>s.region===region).flatMap(s=>s.data.quotas??[]).find(q=>q.code===code);
    return q?.applied ?? '未知';
  };
  const region = selected || all.find(r => regions.includes(r.RegionName))?.RegionName || all[0]?.RegionName;
  const record = scans.find(s => s.region === region && s.service === service);
  const catalog = scans.find(s => s.region === region && !s.service);
  const created = root?.data.created_at && new Date(root.data.created_at);
  const request = (r = '', s = '') => attempt(async () => {
    await post('/account-health/refresh?' + qs({profile,region:r,service:s})); await refresh();
  });
  const enabled = all.find(r => r.RegionName === region)?.OptInStatus !== 'not-opted-in';
  return <Card className="section" title={'账户体检 · '+profile} extra={<Button onClick={() => void request()}>刷新全区</Button>}>
    <ErrorBox error={query.error || root?.error}/>
    {root?.data.account_error && <Alert type="warning" message={root.data.account_error}/>}
    {root?.data.regions_error && <Alert type="warning" message={root.data.regions_error}/>}
    <p>AWS 注册时间　{created ? created.toLocaleString(undefined,{timeZoneName:'short'}) +
      '（' + Math.floor((Date.now()-created.getTime())/86400000) + ' 天）' : '待获取'}　最近核实　{root?.data.created_checked_at ?? '—'}</p>
    <Table size="small" rowKey="RegionName" dataSource={all} columns={[
      {title:'区域',dataIndex:'RegionName'}, {title:'AWS 启用状态',dataIndex:'OptInStatus'},
      ...([['L-1216C47A','按需 vCPU'],['L-34B43A08','Spot vCPU'],['L-0263D0A3','弹性 IP'],['L-F678F1CE','VPC 数']] as const)
        .map(([code,title])=>({title,render:(_:unknown,r:Region)=>common(r.RegionName,code)})),
      {title:'面板允许创建',render:(_,r) => regions.includes(r.RegionName) && r.OptInStatus !== 'not-opted-in' ? '是' : '否'},
      {title:'扫描状态',render:(_,r) => scans.filter(s => s.region===r.RegionName && s.service)
        .map(s => s.service+' · '+(s.pending ? '等待刷新' : s.error ? '读取失败' : '已采集')+(s.stale?'（缓存已过期）':'')).join(' / ') || '—'},
      {title:'操作',render:(_,r) => <Button disabled={r.OptInStatus==='not-opted-in'} onClick={() => setSelected(r.RegionName)}>查看配额</Button>},
    ]}/>
    {region && enabled && <><Space wrap><strong>{region}</strong>
      <Select showSearch optionFilterProp="label" value={service} onChange={setService} style={{minWidth:140}}
        options={catalog?.data.services?.map(s => ({value:s.ServiceCode,label:s.ServiceName})) ??
          ['ec2','vpc'].map(value => ({value,label:value}))}/>
      <Button onClick={() => void request(region,'')}>获取服务列表</Button><Button onClick={() => void request(region,service)}>刷新此项</Button>
      {record?.updated_at && <span>最近成功 {record.updated_at}{record.stale?' · 缓存已过期':''}</span>}
      {record?.error && record.checked_at && <span>最近失败 {record.checked_at}</span>}</Space>
      <ErrorBox error={record?.error || catalog?.error}/>
      <Table size="small" rowKey="code" dataSource={[...(record?.data.quotas ?? []),...(query.data?.global_quotas ?? []).filter(q=>q.service===service)]} columns={[
        {title:'配额',render:(_,q) => q.name+' · '+q.code+(q.global?'（全局）':'')},
        ...([['applied','实际限额'],['default','默认值'],['usage','已用'],['remaining','剩余'],['unit','单位']] as const)
          .map(([key,title]) => ({title,render:(_:unknown,q:Quota) => q[key] ?? '未知'})),
        {title:'用量来源',render:(_,q) => q.usage_error || [q.source,q.sampled_at].filter(Boolean).join(' ') || '—'},
      ]}/></>}
  </Card>;
}
