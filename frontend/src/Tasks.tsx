import {useEffect, useState} from 'react';
import {Alert, Button, Card, Checkbox, Descriptions, Form, Input, InputNumber, Modal, Select, Space, Table, Tag} from 'antd';
import {api, post, qs, Filters, Target, Task, TaskItem, Configuration} from './api';
import {attempt, ErrorBox, taskKindLabel, useRemote, useTaskSubmission} from './shared';
import {CompactDetails, CompactFields, CompactList, useCompactLayout} from './Responsive';
import {ImportKey} from './InstanceAccess';
import {FirewallFields} from './FirewallFields';
import {defaultLightsailFirewall, legacyLightsailRules, LightsailDraft, LightsailFirewallFields, prepareLightsailFirewall} from './LightsailFirewall';

export type Catalog = {bundles?: {id: string; name: string; price_usd_per_month: number; public_ipv4?:number}[]; blueprints?: {id: string; name: string}[]; zones?: string[];
  subnets?: {SubnetId: string; VpcId: string; AvailabilityZone: string}[]; security_groups?: {GroupId: string; GroupName: string; VpcId: string}[];
  instance_types?: {InstanceType: string}[]; images?: {ImageId: string; Name: string}[]; key_pairs?: {KeyName: string}[]; launch_templates?: {LaunchTemplateId: string; LaunchTemplateName: string}[]};
type Values = {names: string; launch: object; tags_json?: string; [key: string]: unknown};
export function Create({filters, onServiceChange, onSubmitted, epoch}: {
  filters: Filters; onServiceChange: (service:string)=>void; onSubmitted: () => void; epoch: number;
}) {
  const {service} = filters;
  const [mode, setMode] = useState('form'), [catalog, setCatalog] = useState<Catalog>(), [error, setError] = useState(''), [loading, setLoading] = useState(false), [reload, setReload] = useState(0);
  const [form] = Form.useForm();
  const [importOpen,setImportOpen] = useState(false);
  const [lightsailFirewall,setLightsailFirewall] = useState<LightsailDraft>(defaultLightsailFirewall);
  const templates = useRemote<{items: Configuration[]}>('/configurations?kind=bootstrap', epoch);
  const jobs = useTaskSubmission(onSubmitted);
  const specific = filters.region !== 'all';
  const rootLogin = Form.useWatch(['launch', 'root_login'], form);
  const firewallRules = Form.useWatch(['launch', 'firewall_rules'], form);
  const openFirewall = Form.useWatch('open_firewall', form);
  const hasFirewall = !!firewallRules?.length || openFirewall;
  const bundleId = Form.useWatch('bundle_id', form);
  const publicIpv4 = catalog?.bundles?.find(bundle=>bundle.id===bundleId)?.public_ipv4 !== 0;
  const subnet = Form.useWatch('subnet_id', form), vpc = catalog?.subnets?.find(x => x.SubnetId === subnet)?.VpcId;
  const applyTemplate = (id?: string) => {
    const template = templates.data?.items.find(x => x.id === id);
    if (id) form.setFieldValue('open_firewall', false);
    if (service==='lightsail') setLightsailFirewall(legacyLightsailRules(template?.payload.firewall_rules));
    const rootPassword = form.getFieldValue(['launch', 'root_password']);
    form.setFieldValue('launch', {
      root_login: 'disabled', password_auth: false, firewall_rules: [], ...template?.payload, root_password: rootPassword,
    });
  };
  useEffect(() => {
    let current = true;
    setError(''); setCatalog(undefined); setLoading(specific);
    if (specific) void api<Catalog>('/catalog?' + qs({profile: filters.profile, region: filters.region, service}))
      .then(next => {if (current) setCatalog(next);})
      .catch(e => {if (current) setError(String(e));})
      .finally(() => {if (current) setLoading(false);});
    return () => {current = false;};
  }, [filters.profile, filters.region, service, specific, reload]);
  return <Card title="创建实例与 DIY 初始化"><Alert type="info" message="选择具体区域后加载选项。启动模板版本必须固定；root 配置适用于 Linux。"/><Space wrap className="section"><Select aria-label="云服务" value={service} onChange={s => {onServiceChange(s); setCatalog(undefined); form.resetFields();setLightsailFirewall(defaultLightsailFirewall);}} options={['lightsail', 'ec2'].map(value => ({value, label: value}))}/><Button disabled={!specific} loading={loading} onClick={() => setReload(x => x+1)}>刷新区域选项</Button></Space><ErrorBox error={error}/>
    <Form form={form} layout="vertical" scrollToFirstError className="section" initialValues={{open_firewall:true, disk_gib: 20, public_ip: false, launch: {root_login: 'disabled', password_auth: false}}}
      onFinish={(values: Values) => void attempt(async () => {
        const {names, tags_json, ...options} = values;
        options.open_firewall = service === 'ec2' && !!options.open_firewall;
        options.inherit_user_data = service === 'ec2' && mode === 'template' && !!options.inherit_user_data;
        if (service === 'lightsail') options.lightsail_firewall = prepareLightsailFirewall({
          ...lightsailFirewall,ipv4:publicIpv4 ? lightsailFirewall.ipv4 : null,
        });
        const tags = tags_json ? JSON.parse(tags_json) as Record<string, string> : {};
        const targets = names.split(/[\s,，]+/).filter(Boolean).map(instance => ({profile: filters.profile, region: filters.region, service, instance} as Target));
        if (targets.length > 100) throw new Error('每批最多 100 台');
        await jobs.submit(targets.map(target => ({kind: 'create', target, options: {...options, tags}})));
      })}>
      <Form.Item name="names" label="实例名称（逗号或换行分隔，最多 100 台）" rules={[{required: true}]}><Input.TextArea rows={2}/></Form.Item>
      {service === 'lightsail' ? <><Form.Item name="bundle_id" label="套餐" rules={[{required: true}]}><Select options={catalog?.bundles?.map(x => ({value: x.id, label: `${x.name} · $${x.price_usd_per_month}/月`}))}/></Form.Item><Form.Item name="blueprint_id" label="Linux 镜像" rules={[{required: true}]}><Select showSearch optionFilterProp="label" options={catalog?.blueprints?.map(x => ({value: x.id, label: x.name + ' · ' + x.id}))}/></Form.Item><Form.Item name="availability_zone" label="可用区"><Select allowClear options={catalog?.zones?.map(value => ({value, label: value}))}/></Form.Item></> : <>
        <Form.Item name="open_firewall" valuePropName="checked"><Checkbox onChange={e => {if (e.target.checked) form.setFieldValue(['launch','firewall_rules'], []);}}>所有协议 · 公网入站与出站全部放通</Checkbox></Form.Item>
        <Space wrap><Button onClick={()=>{
          form.setFieldValue('open_firewall',false);
          form.setFieldValue(['launch','firewall_rules'],[{protocol:'tcp',from_port:22,to_port:22,cidr:''}]);
        }}>仅 SSH（填写来源 CIDR）</Button>
        <Button onClick={()=>{form.setFieldValue('open_firewall',false);form.setFieldValue(['launch','firewall_rules'],[]);}}>使用已有安全组</Button></Space>
        <Form.Item label="创建模式"><Select value={mode} onChange={v => {setMode(v); form.resetFields(['launch_template_id', 'launch_template_version', 'image_id', 'instance_type', 'subnet_id', 'security_group_ids']);}} options={[{value: 'form', label: '参数表单'}, {value: 'template', label: 'AWS Launch Template'}]}/></Form.Item>
        {mode === 'template' ? <><Form.Item name="launch_template_id" label="启动模板" rules={[{required: true}]}><Select options={catalog?.launch_templates?.map(x => ({value: x.LaunchTemplateId, label: x.LaunchTemplateName}))}/></Form.Item><Form.Item name="launch_template_version" label="固定版本号" rules={[{required: true}]}><Input placeholder="1"/></Form.Item></> : <>
          <Form.Item name="image_id" label="Linux AMI ID（可输入公开 AMI）" rules={[{required: true}]}><Input placeholder="ami-..." list="owned-amis"/></Form.Item><datalist id="owned-amis">{catalog?.images?.map(x => <option key={x.ImageId} value={x.ImageId}>{x.Name}</option>)}</datalist>
          <Form.Item name="instance_type" label="实例规格" rules={[{required: true}]}><Select showSearch options={catalog?.instance_types?.map(x => ({value: x.InstanceType, label: x.InstanceType}))}/></Form.Item>
          <Form.Item name="subnet_id" label="现有子网 / VPC" rules={[{required: true}]}><Select onChange={() => form.resetFields(['security_group_ids'])} options={catalog?.subnets?.map(x => ({value: x.SubnetId, label: `${x.SubnetId} · ${x.VpcId} · ${x.AvailabilityZone}`}))}/></Form.Item>
          {hasFirewall ? <Alert type="info" message="此实例将使用按入站规则创建的专用 EC2 安全组。"/>
            : <Form.Item name="security_group_ids" label="安全组" rules={[{required: true}]}><Select mode="multiple" options={catalog?.security_groups?.filter(x => x.VpcId === vpc).map(x => ({value: x.GroupId, label: `${x.GroupName} · ${x.GroupId}`}))}/></Form.Item>}
          <Form.Item name="disk_gib" label="根磁盘 GiB"><InputNumber min={8} max={16384}/></Form.Item><Form.Item name="instance_profile_arn" label="实例 IAM Profile ARN（可选）"><Input/></Form.Item>
        </>}
        {mode==='form'?<Form.Item name="public_ip" valuePropName="checked"><Checkbox>分配公网 IPv4</Checkbox></Form.Item>:<Form.Item name="inherit_user_data" valuePropName="checked"><Checkbox>沿用固定模板 UserData（请清空 SSH 和脚本覆盖项）</Checkbox></Form.Item>}
      </>}
      <Form.Item name="tags_json" label="实例标签 JSON（可选，也可用于自动化规则匹配）"><Input.TextArea placeholder={'{"environment":"dev"}'}/></Form.Item>
      <Form.Item name="key_pair_name" label="AWS 区域密钥对（可选）">{service === 'ec2'
        ? <Select showSearch allowClear options={catalog?.key_pairs?.map(x => ({value:x.KeyName, label:x.KeyName}))}/>
        : <Input/>}</Form.Item>
      {specific && service==='ec2' && <Button onClick={()=>setImportOpen(true)}>导入区域公钥</Button>}
      <Form.Item name="bootstrap_id" label="初始化模板（选择后可继续修改下方设置）">
        <Select allowClear onChange={applyTemplate} options={templates.data?.items.map(x => ({value: x.id, label: `${x.name} v${x.version}`}))}/>
      </Form.Item>
      <Form.Item name={['launch', 'username']} label="额外普通用户（可选）"><Input/></Form.Item><Form.Item name={['launch', 'ssh_public_key']} label="SSH 公钥，每行一条"><Input.TextArea rows={3}/></Form.Item>
      <Form.Item name={['launch', 'root_login']} label="root SSH 登录" extra="通过 SSH 使用 root 密码登录，请选择「允许密码」。">
        <Select onChange={value => {if (value === 'password') form.setFieldValue(['launch', 'password_auth'], true);}}
          options={[{value: 'disabled', label: '禁止'}, {value: 'key', label: '仅密钥'}, {value: 'password', label: '允许密码'}]}/>
      </Form.Item>
      <Form.Item name={['launch', 'root_password']} label="root 初始密码（至少 16 位）"
        rules={[{required: rootLogin === 'password', message: '请填写 root 初始密码'}, {min: 16, message: '至少输入 16 位'}]}>
        <Input.Password autoComplete="new-password"/>
      </Form.Item>
      <Form.Item name={['launch', 'password_auth']} valuePropName="checked"><Checkbox>启用 SSH 密码认证</Checkbox></Form.Item>
      <Form.Item name={['launch', 'every_boot']} label="每次开机 Bash 脚本（含首次）"
        extra={<>适用于安装了 cloud-init 和 systemd 的 Linux 镜像。用 <code>"$AWSCC_INSTANCE_NAME"</code> 读取当前实例名称。</>}>
        <Input.TextArea rows={7}/>
      </Form.Item>
      <Form.Item name={['launch', 'user_data']} label="首次启动 Bash 脚本"
        extra={<>用 <code>"$AWSCC_INSTANCE_NAME"</code> 读取当前实例名称。批量创建时，每台实例读取自己的名称。</>}>
        <Input.TextArea rows={7} placeholder={'#!/bin/bash\nset -e\n'}/>
      </Form.Item>
      {service==='lightsail' ? <LightsailFirewallFields value={lightsailFirewall} onChange={setLightsailFirewall} publicIpv4={publicIpv4}/> :
        !openFirewall && <FirewallFields name={['launch', 'firewall_rules']}/>}
      <Button type="primary" htmlType="submit" className="form-submit" disabled={!specific || !catalog} loading={jobs.busy}>预览目标与配置</Button>
    </Form>{jobs.modal}<Modal open={importOpen} footer={null} destroyOnHidden title="导入区域公钥" onCancel={()=>setImportOpen(false)}>
      <ImportKey profile={filters.profile} region={filters.region} done={name=>{setImportOpen(false);form.setFieldValue('key_pair_name',name);setReload(v=>v+1);}}/>
    </Modal></Card>;
}

export function Tasks({profile, epoch, refresh}: {profile: string; epoch: number; refresh: () => void}) {
  const {data, error, loading} = useRemote<{items: Task[]}>('/tasks?'+qs({profile}), epoch);
  const [output, setOutput] = useState('');
  const compactLayout = useCompactLayout();
  const actions = (x: Task) => <Space wrap>
    <Button onClick={() => void attempt(async () => {await post('/tasks/'+x.id+'/verify?'+qs({profile})); refresh();})}>核验</Button>
    <Button danger onClick={() => void attempt(async () => {await post('/tasks/'+x.id+'/cancel?'+qs({profile})); refresh();})}>取消未提交项</Button>
  </Space>;
  const targetLabel = (i: TaskItem) => `${i.target.profile}/${i.target.region}/${i.target.instance}`;
  const result = (i: TaskItem) => <Descriptions column={1} items={Object.entries(i.result).map(([k, v]) => ({key: k,
    label: k === 'old_ip' ? '原公网 IPv4' : k === 'new_ip' ? '新公网 IPv4' : k,
    children: typeof v==='object' ? <pre className="detail">{JSON.stringify(v,null,2)}</pre> : String(v)}))}/>;
  const outputButton = (i: TaskItem) => i.result.output_available ?
    <Button onClick={() => void attempt(async () => setOutput(JSON.stringify(await api('/task-items/'+i.id+'/output?'+qs({profile})), null, 2)))}>查看输出</Button> : null;
  return <><Card title="任务中心"><ErrorBox error={error}/>{compactLayout ?
    <CompactList items={data?.items} pageSize={10} loading={loading} rowKey={x=>x.id} renderItem={x=><>
      <div className="compact-row-header"><strong>{x.id}</strong><Tag>{x.status}</Tag></div>
      <CompactFields items={[{label:'来源',value:x.actor},{label:'创建时间',value:x.created_at}]}/>
      {actions(x)}
      <CompactDetails label="查看任务详情">
        {x.items.map(i=><div className="compact-task-item" key={i.id}>
          <div className="compact-row-header"><strong>{taskKindLabel(i.kind)}</strong><Tag>{i.status}</Tag></div>
          <p>{targetLabel(i)}</p>
          {i.error && <ErrorBox error={i.error}/>}
          {result(i)}
          {outputButton(i)}
        </div>)}
      </CompactDetails>
    </>}/> : <Table loading={loading} rowKey="id" pagination={{pageSize: 15}} dataSource={data?.items} columns={[
    {title: '任务', dataIndex: 'id'}, {title: '状态', dataIndex: 'status', render: v => <Tag>{v}</Tag>}, {title: '来源', dataIndex: 'actor'}, {title: '创建时间', dataIndex: 'created_at'},
    {title: '操作', render: (_, x) => actions(x)},
  ]} expandable={{expandedRowRender: x => <Table rowKey="id" size="small" pagination={false} dataSource={x.items} columns={[
    {title: '操作', dataIndex: 'kind', render: taskKindLabel}, {title: '目标', render: (_, i) => targetLabel(i)}, {title: '状态', dataIndex: 'status'}, {title: '错误', dataIndex: 'error'},
    {title: '结果', render: (_, i) => result(i)},
    {title: '输出', render: (_, i) => outputButton(i)},
  ]}/>}}/>}</Card>
  {output && (compactLayout ? <Modal open title="脚本输出" footer={null} onCancel={()=>setOutput('')}>
    <Alert type="info" message="输出最多各 32 KiB，可能包含脚本输出的秘密。"/><pre className="detail">{output}</pre>
  </Modal> : <Card title="脚本输出（最多各 32 KiB，可能包含脚本输出的秘密）" className="section" extra={<Button onClick={() => setOutput('')}>关闭</Button>}><pre className="detail">{output}</pre></Card>)}</>;
}
