import {useState} from 'react';
import {Alert, Button, Card, Checkbox, Form, Input, InputNumber, Select, Space, Table, message} from 'antd';
import {api, post, qs} from './api';
import {attempt, ErrorBox, useRemote} from './shared';

const labels:Record<string,string> = {overage:'套餐超额',internet:'公网出站',regional:'区域内',interregion:'跨区域',unclassified:'待分类',all:'全部类别'};
const categories = Object.entries(labels).map(([value,label]) => ({value,label}));
type Entry = {date:string; service:string; region:string; usage_type:string; category:string; quantity:string;
  unit:string; amount:string; currency:string; estimated:boolean};
type Rule = {id:string;mode:string;category:string;unit:string;unit_price:string;allowance:string;currency:string;amount_threshold:string;enabled:boolean};
type Data = {report?:{items?:Entry[]; account_id:string}; updated_at?:string; error?:string; pending:boolean; rules:Rule[];
  events:{id:string;message:string;delivered:number;attempts:number;error?:string}[]};

export function TransferCosts({profile,epoch}: {profile:string;epoch:number}) {
  const [month,setMonth] = useState(new Date().toISOString().slice(0,7)), [category,setCategory] = useState('all');
  const [rev,setRev] = useState(0), [region,setRegion] = useState(''), [service,setService] = useState('');
  const [ruleForm] = Form.useForm(), [channelForm] = Form.useForm();
  const mode = Form.useWatch('mode',ruleForm);
  const query = qs({profile,month});
  const {data,error} = useRemote<Data>(month ? '/billing/transfers?'+query : null, epoch+rev);
  const channel = useRemote<{chat_id:string;configured:boolean}>('/telegram/channel',rev);
  const [curOpen,setCurOpen] = useState(false);
  const cur = useRemote<{items:(Entry & {resource:string;source:string;destination:string;rate:string})[]}>(
    curOpen && month ? '/billing/cur?'+query : null,rev);
  const entries = data?.report?.items ?? [];
  const filtered = entries.filter(r => (category==='all'||r.category===category) && (!region||r.region===region) && (!service||r.service===service));
  const options = (field:'region'|'service') => [...new Set(entries.map(r => r[field]))].map(value => ({value,label:value||'未知'}));
  const refresh = () => setRev(v => v+1);
  return <><Card className="section" title="流量费用明细">
    <Space wrap><Input type="month" aria-label="账期" value={month} onChange={e=>setMonth(e.target.value)}/>
      <Select aria-label="费用类别" options={categories} value={category} onChange={setCategory}/>
      <Select allowClear placeholder="服务" options={options('service')} value={service||undefined} onChange={v=>setService(v||'')}/>
      <Select allowClear placeholder="区域" options={options('region')} value={region||undefined} onChange={v=>setRegion(v||'')}/>
      <Button disabled={!month||data?.pending} onClick={()=>void attempt(async()=>{await post('/billing/sync?'+query);refresh();})}>同步账单</Button></Space>
    <p>{data?.pending?'已排队，等待后台同步':data?.updated_at?'最近同步 '+data.updated_at:'请选择账期并同步'}　{data?.report?.account_id}</p>
    <ErrorBox error={error || data?.error}/>
    <Table size="small" rowKey={r=>JSON.stringify([r.date,r.service,r.region,r.usage_type])} dataSource={filtered} columns={[
      {title:'日期 UTC',dataIndex:'date'},{title:'服务',dataIndex:'service'},{title:'区域',dataIndex:'region'},
      {title:'类型',render:(_,r)=>labels[r.category]},{title:'AWS 用量类型',dataIndex:'usage_type'},
      {title:'用量',render:(_,r)=>r.quantity+' '+r.unit},{title:'账单费用',render:(_,r)=>r.amount+' '+r.currency},
      {title:'账单状态',render:(_,r)=>r.estimated?'AWS 预估':'已报告'},
    ]}/>
    <Button onClick={()=>setCurOpen(v=>!v)}>CUR 原始费用明细</Button>
    {curOpen && <><p>导入标准 CUR CSV 后可查资源、费率及传输地点。每份文件替换该账户同账期的明细，CE 汇总单独计算。</p>
      <input type="file" accept=".csv" aria-label="导入 CUR CSV" onChange={e=>{
        const f=e.target.files?.[0];e.target.value='';if(!f)return;
        void attempt(async()=>{const body=new FormData();body.append('file',f);await api('/billing/cur?'+query,{method:'POST',body});refresh();});
      }}/><ErrorBox error={cur.error}/><Table size="small" rowKey={(_,i)=>String(i)} dataSource={cur.data?.items} columns={[
        {title:'用量类型',dataIndex:'usage_type'},{title:'资源',dataIndex:'resource'},{title:'来源',dataIndex:'source'},
        {title:'目的地',dataIndex:'destination'},{title:'单价',dataIndex:'rate'},{title:'费用',render:(_,r)=>r.amount+' '+r.currency},
      ]}/></>}
  </Card><Card className="section" title="月度流量通知与报价">
    <Form form={ruleForm} layout="inline" initialValues={{mode:'charge',category:'overage',currency:'USD',unit:'GB',amount_threshold:0,allowance:0,unit_price:0}}
      onFinish={v=>void attempt(async()=>{await post('/billing/rules?'+qs({profile}),v);refresh();message.success('规则已保存');})}>
      <Form.Item name="mode" label="触发方式"><Select options={[{value:'charge',label:'账单收费'},{value:'quote',label:'按额度报价'}]}/></Form.Item>
      <Form.Item name="category" label="类别"><Select options={categories}/></Form.Item>
      <Form.Item name="region" label="区域"><Input placeholder="留空表示全部"/></Form.Item>
      <Form.Item name="service" label="服务"><Input placeholder="AWS 账单服务名称"/></Form.Item>
      <Form.Item name="usage_type" label="用量类型"><Input placeholder="留空表示全部"/></Form.Item>
      {mode==='quote'?<>
        <Form.Item name="allowance" label="月额度"><InputNumber min={0} stringMode/></Form.Item>
        <Form.Item name="unit" label="用量单位"><Input style={{width:65}}/></Form.Item>
        <Form.Item name="unit_price" label="超额单价"><InputNumber min={0} stringMode/></Form.Item>
      </>:<Form.Item name="amount_threshold" label="金额阈值（0 为首次收费）"><InputNumber min={0} stringMode/></Form.Item>}
      <Form.Item name="currency" label="币种"><Input maxLength={3} style={{width:64}}/></Form.Item>
      <Form.Item name="backfill" valuePropName="checked"><Checkbox>首次同步补报已超额费用</Checkbox></Form.Item>
      <Form.Item name="repeat_after_hours" label="再次越线冷却小时（0 为每月一次）" initialValue={0}><InputNumber min={0} max={744}/></Form.Item>
      <Button htmlType="submit">保存规则</Button>
    </Form>
    <Table rowKey="id" dataSource={data?.rules} columns={[
      {title:'范围',render:(_,r)=>labels[r.category]}, {title:'条件',render:(_,r)=>r.mode==='charge'?
        '账单阈值 '+r.amount_threshold+' '+r.currency:'额度 '+r.allowance+' '+r.unit+'，单价 '+r.unit_price+' '+r.currency},
      {title:'操作',render:(_,r)=><Button onClick={()=>void attempt(async()=>{await post('/billing/rules/'+r.id+'/enabled?'+qs({profile,enabled:String(!r.enabled)}));refresh();})}>{r.enabled?'暂停':'启用'}</Button>},
    ]}/>
    <Table rowKey="id" dataSource={data?.events} columns={[{title:'频道消息',dataIndex:'message'},
      {title:'投递状态',render:(_,r)=>r.delivered?'已发送':r.attempts>=5?'发送失败':'等待发送（已尝试 '+r.attempts+' 次）'},
      {title:'最近投递错误',dataIndex:'error'}]}/>
  </Card><Card className="section" title="Telegram 通知频道">
    {channel.data?.configured && <Alert type="info" message={'当前频道 '+channel.data.chat_id}/>}
    <ErrorBox error={channel.error}/><Form layout="inline" form={channelForm} onFinish={v=>void attempt(async()=>{
      await post('/telegram/channel',v);channelForm.resetFields();refresh();
    })}>
      <Form.Item name="chat_id" label="频道 ID" rules={[{required:true}]}><Input placeholder="@channel 或 -100…"/></Form.Item>
      <Form.Item name="token" label="Bot Token"><Input.Password autoComplete="new-password" placeholder="已配置时可留空"/></Form.Item>
      <Button htmlType="submit">保存频道</Button><Button disabled={!channel.data?.configured} onClick={()=>void attempt(async()=>{
        await post('/telegram/channel/test');message.success('测试消息已送达');
      })}>发送测试消息</Button>
    </Form></Card></>;
}
