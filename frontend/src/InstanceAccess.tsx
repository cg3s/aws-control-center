import {useState} from 'react';
import {Button, Form, Input, Select, Space, message} from 'antd';
import {JobItem, Target, post, qs} from './api';
import {attempt, ErrorBox, useRemote} from './shared';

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

export function InstanceAccess({target,submit,connection}: {target:Target;submit:(items:JobItem[])=>Promise<void>;connection:string}) {
  const [nic,setNic] = useState(''), [groups,setGroups] = useState(''), [key,setKey] = useState('');
  const nets = useRemote<{items:{id:string;vpc:string;groups:string[];cidrs:string[]}[]}>('/ec2/interfaces?'+
    qs({profile:target.profile,region:target.region,instance:target.instance}));
  const selected = nets.data?.items.find(n=>n.id===nic) ?? nets.data?.items[0];
  const firewall = (open:boolean) => selected && submit([{kind:'firewall',target,interface_id:selected.id,
    options:{open_firewall:open,security_group_ids:open?[]:groups.trim().split(/[\s,，]+/)}}]);
  return <><ErrorBox error={nets.error}/><Space wrap>
    <Select aria-label="目标网卡" value={selected?.id} onChange={setNic} options={nets.data?.items.map(n=>({value:n.id,label:n.id}))}/>
    <span>当前组　{selected?.groups.join('、')}</span>
    <Button disabled={!selected} onClick={()=>void firewall(true)}>预览双向全协议放通</Button>
    <Input placeholder="替换或恢复的安全组 ID" value={groups} onChange={e=>setGroups(e.target.value)}/>
    <Button disabled={!selected||!groups.trim()} onClick={()=>void firewall(false)}>预览改组</Button>
  </Space><Form.Item label="绑定至 SSH 连接用户的公钥"><Input.TextArea value={key} onChange={e=>setKey(e.target.value)}/></Form.Item>
  <Button disabled={!key.trim()} onClick={()=>void submit([{kind:'bind_key',target,connection_id:connection,public_key:key}])}>预览公钥绑定</Button>
  <Button danger disabled={!key.trim()} onClick={()=>void submit([{kind:'bind_key',target,connection_id:connection,public_key:key,remove_key:true}])}>验证另一把私钥并移除此公钥</Button></>;
}
