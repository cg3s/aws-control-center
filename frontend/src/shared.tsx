import {useEffect, useState, useRef} from 'react';
import {Alert, Button, Checkbox, Input, Modal, Space, Table, Typography, message} from 'antd';
import {api, post, JobItem, Task} from './api';
import type {LightsailPolicy} from './LightsailFirewall';

export async function attempt(work: () => Promise<unknown>) {
  try { await work(); } catch (e) { message.error(String(e)); }
}
export function useRemote<T>(path: string | null, epoch = 0) {
  const [data, setData] = useState<T>(), [error, setError] = useState(''), [loading, setLoading] = useState(false);
  const previousPath = useRef(path);
  useEffect(() => {
    let active = true; setLoading(true); setError('');
    if(previousPath.current!==path){setData(undefined);previousPath.current=path;}
    if (path === null) {
      setLoading(false);
      return;
    }
    void api<T>(path).then(d => {if (active) setData(d);}).catch(e => {if (active) setError(String(e));}).finally(() => {if (active) setLoading(false);});
    return () => {active = false;};
  }, [path, epoch]);
  return {data, error, loading};
}
export function ErrorBox({error}: {error?: string}) { return error ? <Alert type="error" showIcon message={error} className="section"/> : null; }

export function taskKindLabel(kind: string) {
  return ({rotate_ip: '更换动态公网 IPv4', guest_firewall: '核验系统防火墙',
    bind_key:'管理 SSH 公钥'} as Record<string,string>)[kind] ?? kind;
}

type PreviewItem = {
  kind: string;
  target: {profile: string; region: string; instance: string};
  before?: {public?: string};
  estimate_usd_month?: number;
  ssh_policy?: {root_login: 'disabled' | 'key' | 'password'; password_auth: boolean; root_password_set: boolean};
  open_cidrs?: string[];
  template_userdata?: string;
  launch_summary?: Record<string,unknown>;
  quota_check?: {name:string;remaining:number|null;unit:string;checked_at:string;stale?:boolean};
  firewall_rules?: {protocol: string; from_port: number; to_port: number; cidr: string}[];
  lightsail_firewall?: LightsailPolicy|null;
};
export type Preview = {preview_id: string; confirmation: string; items: PreviewItem[]; note: string};
const rootLoginLabels = {disabled: '禁止', key: '仅密钥', password: '允许密码'};
export function useTaskSubmission(done: () => void) {
  const [pending, setPending] = useState<{request: {request_key: string; items: JobItem[]}; preview: Preview}>(), [busy, setBusy] = useState(false), [confirm, setConfirm] = useState('');
  const rotatingIp = pending?.preview.items.every(item => item.kind === 'rotate_ip');
  const deleting = pending?.preview.items.some(item=>item.kind==='delete');
  const checkbox = deleting || pending?.preview.items.some(item=>item.kind==='create');
  const submit = async (items: JobItem[]) => {
    if (!items.length) return;
    setBusy(true);
    try {
      const request = {request_key: crypto.randomUUID(), items};
      const preview = await post<Preview>('/tasks/preview', request);
      setPending({request, preview}); setConfirm('');
    } catch (e) {message.error(String(e));} finally {setBusy(false);}
  };
  const modal = <Modal open={!!pending} title="核对操作目标" width={850} confirmLoading={busy} maskClosable={false}
    onCancel={() => {if (!busy) setPending(undefined);}} okText={rotatingIp ? '确认更换' : '提交任务'}
    okButtonProps={{danger: true, disabled: !rotatingIp && confirm !== pending?.preview.confirmation}}
    onOk={async () => {
      if (!pending || busy || (!rotatingIp && confirm !== pending.preview.confirmation)) return;
      setBusy(true);
      try {
        const task = await post<Task>('/tasks', {...pending.request, preview_id: pending.preview.preview_id,
          confirm: rotatingIp ? pending.preview.confirmation : confirm});
        message.success('任务已入队：' + task.id); setPending(undefined); done();
      } catch (e) {message.error(String(e) + '。结果不明确时请保留此窗口并检查任务中心，重试将复用同一请求标识。');} finally {setBusy(false);}
    }}>
    <Alert type="warning" message={rotatingIp ? '更换期间公网连接会中断，现有 SSH 会话可能断开。AWS 分配新地址后可在任务中心查看结果。' : '操作将修改 AWS 资源，并可能产生费用。删除不会自动释放独立 IP、磁盘或快照。'}/>
    <Table size="small" pagination={{pageSize: 5}} rowKey={(_, i) => String(i)} dataSource={pending?.preview.items} columns={[
      {title: '操作', dataIndex: 'kind', render: taskKindLabel}, {title: '账户', render: (_, x) => x.target.profile}, {title: '区域', render: (_, x) => x.target.region},
      {title: '实例', render: (_, x) => x.target.instance},
      ...(rotatingIp ? [{title: '原公网 IPv4', render: (_: unknown, x: PreviewItem) => x.before?.public ?? '—'}] :
        [{title: '月费估算 USD', render: (_: unknown, x: PreviewItem) => x.estimate_usd_month ?? '未估算'}]),
      ...(pending?.preview.items.some(item => item.open_cidrs?.length) ? [{title:'全协议入站与出站',render:(_:unknown,x:PreviewItem) => x.open_cidrs?.join('、')}] : []),
      ...(pending?.preview.items.some(item => item.template_userdata) ? [{title:'模板 UserData',dataIndex:'template_userdata'}] : []),
      ...(pending?.preview.items.some(item => item.ssh_policy) ? [{title: 'root SSH', render: (_: unknown, {ssh_policy}: PreviewItem) => ssh_policy
        ? `${rootLoginLabels[ssh_policy.root_login]} · SSH 密码认证${ssh_policy.password_auth ? '启用' : '关闭'}` : '—'}] : []),
    ]} expandable={{
      rowExpandable: x => !!(x.before || x.firewall_rules?.length || x.quota_check || x.launch_summary || x.lightsail_firewall),
      expandedRowRender: x => <>
        {x.launch_summary && <pre className="detail">{JSON.stringify(x.launch_summary,null,2)}</pre>}
        {x.quota_check && <div>{x.quota_check.name} · 剩余 {x.quota_check.remaining ?? '未知'} {x.quota_check.unit} · {x.quota_check.checked_at}
          {x.quota_check.stale?' · 缓存已过期，以 AWS 响应为准':''}</div>}
        {x.before != null && <pre className="detail">{JSON.stringify(x.before, null, 2)}</pre>}
        {x.firewall_rules?.map((rule, index) => <div key={index}>
          {rule.protocol.toUpperCase()} {rule.from_port}{rule.to_port !== rule.from_port ? `–${rule.to_port}` : ''} · {rule.cidr}
        </div>)}
        {x.lightsail_firewall && (['ipv4','ipv6'] as const).map(family=>{
          const rules=x.lightsail_firewall?.[family];
          return <div key={family}><strong>{family==='ipv4'?'IPv4':'IPv6'} 防火墙</strong>
            {rules==null?<div>沿用 AWS 默认规则</div>:!rules.length?<div>关闭全部公网入站</div>:
              rules.map((rule,index)=><div key={index}>{rule.protocol.toUpperCase()} {rule.from_port} / {rule.to_port} · {
                [...rule.sources,...(rule.browser_access?['Lightsail 网页连接']:[])].join('、') || '所有来源'}</div>)}
          </div>;
        })}
      </>,
    }}/>
    {pending?.preview.items.some(x => x.firewall_rules?.length) &&
      <Alert type="info" message="已配置 AWS 入站防火墙。展开实例行可核对将应用的端口和来源。"/>}
    {!rotatingIp && <Typography.Paragraph>{pending?.preview.note}</Typography.Paragraph>}
    {checkbox && <Checkbox checked={confirm===pending?.preview.confirmation}
      onChange={e=>setConfirm(e.target.checked ? pending!.preview.confirmation : '')}>
      {deleting?'我已核对目标并确认删除':'我已核对目标并确认创建'}
    </Checkbox>}
    {!rotatingIp && !checkbox && <Space direction="vertical"><Typography.Text>输入 {pending?.preview.confirmation} 确认以上固定目标清单</Typography.Text><Input value={confirm} onChange={e => setConfirm(e.target.value)}/></Space>}
  </Modal>;
  const review = (request:{request_key:string;items:JobItem[]},preview:Preview) => {
    setPending({request,preview}); setConfirm('');
  };
  return {submit, review, modal, busy};
}
export function Refresh({onClick}: {onClick: () => void}) {return <Button onClick={onClick}>刷新</Button>;}
