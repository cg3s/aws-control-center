import {useState} from 'react';
import {Button, Form, Input, Select, Space, message} from 'antd';
import {JobItem, Target, post, qs} from './api';
import {attempt, ErrorBox, useRemote} from './shared';

export type GuestFirewall = {
  status:string; error:string;
  result:{guest_firewall?:Record<string,string>;channel?:string;verified_at?:string;bootstrap_status?:string};
};
const firewallState:Record<string,string> = {
  active:'运行中',inactive:'未运行',configured:'检测到规则或规则表',empty:'未检测到规则或规则表',
  missing:'未安装检查工具',unknown:'状态未知',
};
const jobState:Record<string,string> = {queued:'等待核验',running:'核验中',verifying:'核验中',unknown:'核验结果未知',canceled:'已取消'};

export function ImportKey({profile,region,done}: {profile:string;region:string;done:(name:string)=>void}) {
  const [form] = Form.useForm();
  return <Form form={form} layout="vertical" onFinish={v=>void attempt(async()=>{
    const r = await post<{name:string;fingerprint:string}>('/ec2/key-pairs?'+qs({profile,region}),v);
    message.success(r.fingerprint);form.resetFields();done(r.name);
  })}>
    <Form.Item name="name" label="区域密钥对名称" rules={[{required:true}]}><Input/></Form.Item>
    <Form.Item name="public_key" label="SSH 公钥" rules={[{required:true}]}><Input.TextArea rows={3}/></Form.Item>
    <Button htmlType="submit">导入公钥</Button>
  </Form>;
}

export function InstanceNetwork({target,submit,running,probe}: {
  target:Target; submit:(items:JobItem[])=>Promise<void>; running:boolean; probe?:GuestFirewall|null;
}) {
  const [nic,setNic] = useState(''), [groups,setGroups] = useState('');
  const [networkOpen,setNetworkOpen] = useState(false);
  const nets = useRemote<{items:{id:string;vpc:string;groups:string[];cidrs:string[]}[]}>('/ec2/interfaces?'+
    qs({profile:target.profile,region:target.region,instance:target.instance}));
  const selected = nets.data?.items.find(n=>n.id===nic) ?? nets.data?.items[0];
  const network = useRemote<{route_table?:{id:string;association:string;routes:object[]};
    network_acl?:{id:string;entries:object[]};errors:Record<string,string>}>(networkOpen && selected ?
    '/ec2/interfaces/network-context?'+qs({profile:target.profile,region:target.region,instance:target.instance,interface:selected.id}) : null);
  const firewall = (open:boolean) => selected && submit([{kind:'firewall',target,interface_id:selected.id,
    options:{open_firewall:open,security_group_ids:open?[]:groups.trim().split(/[\s,，]+/)}}]);
  return <><ErrorBox error={nets.error}/><Space wrap>
    <Select aria-label="目标网卡" value={selected?.id} onChange={setNic} options={nets.data?.items.map(n=>({value:n.id,label:n.id}))}/>
    <span>当前组　{selected?.groups.join('、')}</span>
    <Button disabled={!selected} onClick={()=>void firewall(true)}>预览双向全协议放通</Button>
    <Input placeholder="替换或恢复的安全组 ID" value={groups} onChange={e=>setGroups(e.target.value)}/>
    <Button disabled={!selected||!groups.trim()} onClick={()=>void firewall(false)}>预览改组</Button>
  </Space><p><Button disabled={!selected} onClick={()=>setNetworkOpen(open=>!open)}>
    {networkOpen?'收起网络检查':'查看路由表和网络 ACL'}</Button></p>
  {networkOpen && <><ErrorBox error={network.error}/>
    {network.loading && <p>正在读取子网网络配置</p>}
    {network.data && <>
      <ErrorBox error={network.data.errors.route_table}/>
      <ErrorBox error={network.data.errors.network_acl}/>
      {network.data.route_table && <details>
        <summary>路由表 {network.data.route_table.id} · {network.data.route_table.association==='main'?'VPC 主路由表':'子网显式关联'}</summary>
        <pre className="detail">{JSON.stringify(network.data.route_table.routes,null,2)}</pre>
      </details>}
      {network.data.network_acl && <details>
        <summary>网络 ACL {network.data.network_acl.id}</summary>
        <pre className="detail">{JSON.stringify(network.data.network_acl.entries,null,2)}</pre>
      </details>}
    </>}
  </>}
  <p><strong>实例系统防火墙</strong>{' '}
    <Button size="small" disabled={!running || ['queued','running','verifying'].includes(probe?.status??'')}
      onClick={()=>void attempt(()=>submit([{kind:'guest_firewall',target}]))}>核验系统防火墙</Button>
  </p>
  <p>{probe ? jobState[probe.status] ?? probe.result.bootstrap_status ?? '核验失败' : '尚未核验'}</p>
  {probe?.error && <ErrorBox error={probe.error}/>}
  {probe?.result.guest_firewall && <>
    <div className="muted">{probe.result.channel?.toUpperCase()} · {probe.result.verified_at}</div>
    <ul>{Object.entries(probe.result.guest_firewall).map(([tool,state])=><li key={tool}>{tool} · {firewallState[state]??state}</li>)}</ul>
  </>}
  </>;
}

export function InstanceKey({target,submit,connection,connections}: {
  target:Target; submit:(items:JobItem[])=>Promise<void>; connection:string;
  connections:{label:string;value:string}[];
}) {
  const [key,setKey] = useState(''), [channel,setChannel] = useState<'ssh'|'ssm'>('ssh');
  const [username,setUsername] = useState(''), [selectedConnection,setSelectedConnection] = useState(connection);
  const manageKey = (remove = false) => void attempt(() => submit([{
    kind:'bind_key',target,public_key:key,remove_key:remove,
    ...(channel==='ssm' ? {key_username:username.trim()} : {connection_id:selectedConnection}),
  }]));
  return <>
  <Form.Item label="管理通道">
    <Select aria-label="管理通道" value={channel} onChange={setChannel} options={[
      {value:'ssh',label:'已校验主机指纹的 SSH'},{value:'ssm',label:'AWS Systems Manager'},
    ]}/>
  </Form.Item>
  {channel==='ssm' && <Form.Item label="目标 Linux 用户">
    <Input aria-label="目标 Linux 用户" value={username} onChange={e=>setUsername(e.target.value)} placeholder="例如 ubuntu"/>
  </Form.Item>}
  {channel==='ssh' && <Form.Item label="SSH 连接">
    <Select aria-label="SSH 连接" value={selectedConnection} onChange={setSelectedConnection}
      options={[{value:'',label:'按实例绑定自动选择'},...connections]}/>
  </Form.Item>}
  <Form.Item label={channel==='ssh'?'绑定至 SSH 连接用户的公钥':'添加至目标 Linux 用户的公钥'}>
    <Input.TextArea aria-label="公钥" value={key} onChange={e=>setKey(e.target.value)}/>
  </Form.Item>
  <Space wrap>
    <Button disabled={!key.trim() || (channel==='ssm' && !/^[a-z_][a-z0-9_-]{0,31}$/.test(username.trim()))}
      onClick={()=>manageKey()}>预览公钥绑定</Button>
    {channel==='ssh' && <Button danger disabled={!key.trim()} onClick={()=>manageKey(true)}>验证另一把私钥并移除此公钥</Button>}
  </Space></>;
}
