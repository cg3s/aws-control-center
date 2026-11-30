import {useState} from 'react';
import {AutoComplete, Button, Card, Checkbox, Form, Input, InputNumber, Select, Space, Table} from 'antd';
import {JobItem, post, qs} from './api';
import {KeyBinding} from './KeyBinding';
import {attempt, ErrorBox, Preview, useRemote, useTaskSubmission} from './shared';
import type {Catalog} from './Tasks';

const checks = [
  ['identity', '账户身份'], ['account', '账户创建日期'], ['quotas', 'EC2 配额'],
  ['catalog', '区域子网'], ['billing', '昨日账单'], ['ssm', 'SSM 节点'],
];
type Result = {ok:boolean; detail:string; request_id?:string; elapsed_ms:number; checked_at:string; action:string};

function Diagnostics({profile, region}: {profile:string; region:string}) {
  const [results, setResults] = useState<Record<string,Result>>({});
  const [busy, setBusy] = useState(''), [error, setError] = useState('');
  const run = async (probes:string[]) => {
    setBusy('running'); setError('');
    try {
      for (const probe of probes) {
        setBusy(probe);
        const result = await post<Result>('/live-test/diagnostics?' + qs({profile,region,probe}));
        setResults(previous => ({...previous, [probe]: result}));
      }
    } catch (e) {setError(String(e));} finally {setBusy('');}
  };
  return <><Button className="section" disabled={!!busy} onClick={() => void run(checks.map(([id]) => id))}>运行全部只读检查</Button>
    <ErrorBox error={error}/><Table pagination={false} rowKey={row => row[0]} dataSource={checks} columns={[
      {title:'检查项',render:(_,row) => row[1]},
      {title:'结果',render:(_, [id]) => results[id] ? (results[id].ok ? '通过 · ' : '失败 · ') + results[id].detail : '待检查'},
      {title:'IAM 操作',render:(_, [id]) => results[id]?.action},
      {title:'请求 ID',render:(_, [id]) => results[id]?.request_id},
      {title:'时间 / 耗时',render:(_, [id]) => results[id] && results[id].checked_at + ' / ' + results[id].elapsed_ms + ' ms'},
      {title:'操作',render:(_, [id]) => <Button disabled={!!busy} loading={busy === id} onClick={() => void run([id])}>检查</Button>},
    ]}/></>;
}

type Run = {id:string;region:string;created_at:string;expires:number;cleanup:string;
  inventory:{volumes?:string[];shared_groups?:string[];owned_group?:{id?:string;name:string;cleanup?:string}};
  steps:Record<string,{job_id:string;status:string;error:string;attempt:number;result:Record<string,unknown>}>};
function Exercises({profile,region,epoch}: {profile:string;region:string;epoch:number}) {
  const [form] = Form.useForm();
  const [revision,setRevision] = useState(0);
  const [catalogRevision,reloadCatalog] = useState(0);
  const update = () => setRevision(v=>v+1);
  const {data,error} = useRemote<{items:Run[]}>('/live-test/runs?'+qs({profile}),epoch+revision);
  const catalog = useRemote<Catalog>('/catalog?'+qs({profile,region,service:'ec2'}),catalogRevision);
  const images = useRemote<{items:{id:string;name:string}[]}>('/live-test/images?'+qs({profile,region}),catalogRevision);
  const subnet = Form.useWatch('subnet_id',form);
  const dedicated = Form.useWatch('dedicated_group',form);
  const vpc = catalog.data?.subnets?.find(x => x.SubnetId===subnet)?.VpcId;
  const options = {
    image_id:images.data?.items.map(x => ({value:x.id,label:x.name+' · '+x.id})),
    instance_type:catalog.data?.instance_types?.map(x => ({value:x.InstanceType,label:x.InstanceType})),
    subnet_id:catalog.data?.subnets?.map(x => ({value:x.SubnetId,label:`${x.SubnetId} · ${x.VpcId} · ${x.AvailabilityZone}`})),
    security_group_id:catalog.data?.security_groups?.filter(x => vpc && x.VpcId===vpc)
      .map(x => ({value:x.GroupId,label:x.GroupName+' · '+x.GroupId})),
    key_pair_name:catalog.data?.key_pairs?.map(x => ({value:x.KeyName,label:x.KeyName})),
  };
  const jobs = useTaskSubmission(update);
  const preview = async (run:Run,stage:string) => {
    const p = await post<{request:{request_key:string;items:JobItem[]};preview:Preview}>('/live-test/runs/'+run.id+'/preview?'+qs({stage}));
    jobs.review(p.request,p.preview);
  };
  return <Card title="单台 EC2 启动演练" className="section"><p>{profile} · {region}。选择已有安全组，或创建仅允许出站的演练专用组。实例、根盘及可选公网 IPv4 按 AWS 账单收费。</p>
    <p>如用 SSM 核验，请为实例选角色并确保实例可访问 SSM。也可在创建后绑定已核对主机指纹的 SSH 连接。目录项支持手动填写。</p>
    <Button className="section" loading={catalog.loading || images.loading} onClick={() => reloadCatalog(v=>v+1)}>刷新区域目录</Button>
    <ErrorBox error={catalog.error}/><ErrorBox error={images.error}/>
    <Form form={form} layout="inline" initialValues={{instance_type:'t3.micro',hours:1,disk_gib:20}} onFinish={v=>void attempt(async()=>{
      await post('/live-test/runs',{profile,region,...v});update();
    })}>
      {([['image_id','Linux AMI'],['instance_type','实例规格'],['subnet_id','子网 ID'],['security_group_id','安全组 ID'],
        ['key_pair_name','区域 Key Pair']] as const).map(([name,label],i)=>
        (name!=='security_group_id' || !dedicated) &&
        <Form.Item key={name} name={name} label={label} preserve={name!=='security_group_id'} rules={[{required:i<4}]}>
          <AutoComplete options={options[name]} style={{minWidth:190}}
            filterOption={(value,option) => String(option?.label??'').toLowerCase().includes(value.toLowerCase())}
            onChange={name==='subnet_id' ? () => form.setFieldValue('security_group_id',undefined) : undefined}/>
        </Form.Item>)}
      <Form.Item name="dedicated_group" valuePropName="checked"><Checkbox>创建演练专用安全组（仅出站）</Checkbox></Form.Item>
      <Form.Item name="instance_profile_arn" label="SSM 实例 Profile ARN"><Input/></Form.Item>
      <Form.Item name="disk_gib" label="根盘 GiB"><InputNumber min={8} max={100}/></Form.Item>
      <Form.Item name="hours" label="有效小时"><InputNumber min={1} max={24}/></Form.Item>
      <Form.Item name="public_ip" valuePropName="checked"><Checkbox>公网 IPv4</Checkbox></Form.Item>
      <Form.Item name="auto_cleanup" valuePropName="checked"><Checkbox>到期自动清理本次资源</Checkbox></Form.Item>
      <Button htmlType="submit">登记演练</Button>
    </Form><ErrorBox error={error}/>
    <Table rowKey="id" dataSource={data?.items} columns={[
      {title:'运行 ID',dataIndex:'id'},{title:'区域',dataIndex:'region'},
      {title:'到期',render:(_,r)=>new Date(r.expires*1000).toLocaleString()},
      {title:'清理结果',dataIndex:'cleanup'},
      {title:'操作',render:(_,r)=><Space wrap>{['create','reboot','stop','start'].map((s,i)=>
        <Button key={s} disabled={!!r.steps[s] || (i===0 ? r.expires*1000<=Date.now() :
          r.steps[['create','reboot','stop'][i-1]]?.status!=='succeeded')} onClick={()=>void attempt(()=>preview(r,s))}>
          {['预览创建','重启','关机','开机'][i]}</Button>)}
        {r.steps.create?.status==='unknown' && <Button onClick={()=>void attempt(async()=>{
          await post('/tasks/'+r.steps.create.job_id+'/verify?'+qs({profile}));update();
        })}>核验创建</Button>}
        <Button disabled={!r.steps.create?.result.instance_id || (!!r.steps.delete &&
          !['failed','canceled','unknown'].includes(r.steps.delete.status))} onClick={()=>void attempt(()=>preview(r,'delete'))}>
          {r.steps.delete ? '重新预览清理' : '预览清理'}</Button>
        <Button disabled={r.steps.delete?.status!=='succeeded' && !(r.inventory.owned_group &&
          ['failed','unknown'].includes(r.steps.create?.status) && !r.steps.create.result.instance_id)}
          onClick={()=>void attempt(async()=>{await post('/live-test/runs/'+r.id+'/inspect');update();})}>
          {r.inventory.owned_group ? '清理专用安全组并复查' : '复查磁盘'}</Button></Space>},
    ]} expandable={{expandedRowRender:r=><pre className="detail">{JSON.stringify({steps:r.steps,inventory:r.inventory},null,2)}</pre>}}/>
    {jobs.modal}</Card>;
}
export function LiveTest({profiles, regions, epoch, refresh}: {profiles:string[]; regions:string[]; epoch:number; refresh:()=>Promise<void>}) {
  const [profile, setProfile] = useState(profiles[0]), [region, setRegion] = useState(regions[0]);
  return <><Card title="绑定真实 AWS 测试账户"><KeyBinding requireAccount onSaved={async name => {
    await refresh(); setProfile(name);
  }}/></Card><Card className="section" title="只读联调">
    <Space><Select aria-label="测试账户" placeholder="选择测试账户" value={profile} onChange={setProfile}
      options={profiles.map(value => ({value, label:value}))}/>
    <Select aria-label="测试区域" value={region} onChange={setRegion} options={regions.map(value => ({value, label:value}))}/></Space>
    {profile && region && <Diagnostics key={profile + '/' + region} profile={profile} region={region}/>}
  </Card>{profile && region && <Exercises key={profile+'/'+region} profile={profile} region={region} epoch={epoch}/>}</>;
}
