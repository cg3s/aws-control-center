import React, {useEffect, useRef, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  CloudServerOutlined, DashboardOutlined, DollarCircleOutlined, LineChartOutlined, LogoutOutlined, MenuOutlined,
  ReloadOutlined, ScheduleOutlined, TeamOutlined,
} from '@ant-design/icons';
import {Alert, Button, Card, ConfigProvider, Drawer, Input, Layout, Menu, Select, Space, Statistic, Table, Tabs, theme} from 'antd';
import {api, post, qs, setCsrf, Filters, RegionsByService, regionLabel} from './api';
import {useRemote, ErrorBox, attempt} from './shared';
import {Resources, TrafficCenter} from './Resources';
import {Create, Tasks} from './Tasks';
import {Configurations} from './Configurations';
import {Accounts, Cost, Network, Audit, Events} from './Operations';
import {LiveTest} from './LiveTest';
import {AccountHealth} from './AccountHealth';
import {useCompactLayout} from './Responsive';
import {InventoryIssue, InventoryWarnings} from './InventoryWarnings';
import './style.css';
const {Header, Sider, Content} = Layout;

const menuItems = [
  {key:'overview', label:'总览', icon:<DashboardOutlined aria-hidden="true"/>},
  {key:'resources', label:'实例', icon:<CloudServerOutlined aria-hidden="true"/>},
  {key:'traffic', label:'监控与自动化', icon:<LineChartOutlined aria-hidden="true"/>},
  {key:'cost', label:'成本分析', icon:<DollarCircleOutlined aria-hidden="true"/>},
  {key:'accounts', label:'AWS 账户', icon:<TeamOutlined aria-hidden="true"/>},
  {key:'tasks', label:'运维', icon:<ScheduleOutlined aria-hidden="true"/>},
];
const sections: Record<string, {key:string;label:string}[]> = {
  resources:[{key:'resources',label:'实例列表'},{key:'network',label:'网络与 IP'}],
  traffic:[{key:'traffic',label:'流量监控'},{key:'rule',label:'规则配置'},{key:'events',label:'触发与通知'}],
  accounts:[{key:'accounts',label:'账户列表'},{key:'account-health',label:'账户体检'}],
  tasks:[{key:'tasks',label:'任务中心'},{key:'audit',label:'操作审计'},{key:'bootstrap',label:'初始化模板'},
    {key:'script',label:'脚本库'},{key:'connection',label:'SSH 连接'}],
};

type Config = {live_test:boolean;profiles:string[];enabled_profiles?:string[];regions:string[];
  regions_by_service:RegionsByService;active_profile:string|null};
type Summary = {last_success?:Record<string,string|null>;total:number;running:number;stopped:number;errors:InventoryIssue[];automation_paused:boolean;task_counts:Record<string,number>;workers:{name:string;seen_at:string;detail:string}[]};
function Overview({filters, epoch}: {filters: Filters; epoch: number}) {
 const {profile, region, service} = filters;
 const {data,error} = useRemote<Summary>('/dashboard/summary?' + qs({profiles: profile, region, service}), epoch);
 return <><ErrorBox error={error}/><div className="stats">{[['实例总数',data?.total],['运行中',data?.running],['已停止',data?.stopped],['待处理',data?.task_counts.queued]].map(([title,value]) => <Card key={String(title)}><Statistic title={String(title)} value={value ?? '—'}/></Card>)}</div>
 <Card title="后台服务状态" className="section"><Space wrap><Button danger onClick={() => void attempt(async () => {await post('/automation/pause?paused=true'); window.dispatchEvent(new Event('refresh-data'));})}>全局暂停自动化</Button><Button onClick={() => void attempt(async () => {await post('/automation/pause?paused=false'); window.dispatchEvent(new Event('refresh-data'));})}>全局恢复自动化</Button><span>{data?.automation_paused?'自动化已暂停':'自动化正常'}</span></Space><p>最近成功　配额 {data?.last_success?.quotas ?? '待扫描'}　账单 {data?.last_success?.billing ?? '待同步'}　频道投递 {data?.last_success?.telegram ?? '待投递'}</p><Table rowKey="name" dataSource={data?.workers} columns={[{title:'服务',dataIndex:'name'}, {title:'最近心跳 UTC',dataIndex:'seen_at'}, {title:'状态',render:(_,x) => Date.now()-Date.parse(x.seen_at)>900000?'心跳过期':'在线'}]}/></Card>
 <InventoryWarnings issues={data?.errors} region={region} service={service}/></>;
}
function App() {
 const [config,setConfig] = useState<Config>(), [password,setPassword] = useState(''), [error,setError] = useState(''), [loading,setLoading] = useState(false);
 const [tab,setTab] = useState('overview'), [epoch,setEpoch] = useState(0);
 const [region, setRegion] = useState('all'), [service, setService] = useState('all');
 const [createService, setCreateService] = useState('ec2');
 const compactLayout = useCompactLayout();
 const contentRef = useRef<HTMLElement>(null);
 const controlTokens = compactLayout ? {controlHeight:44,controlHeightSM:36,controlHeightLG:48} : {};
 const [menuOpen, setMenuOpen] = useState(false);
  const [switchingAccount,setSwitchingAccount] = useState(false);
 const refresh = () => setEpoch(x => x+1);
 useEffect(() => {const expired=()=>{setCsrf('');setConfig(undefined);setPassword('');setMenuOpen(false);};window.addEventListener('session-expired',expired);window.addEventListener('refresh-data',refresh);return()=>{window.removeEventListener('session-expired',expired);window.removeEventListener('refresh-data',refresh);};},[]);
 useEffect(() => {let active=true;void api<{csrf:string}>('/session').then(s=>{setCsrf(s.csrf);return api<Config>('/config');}).then(c=>{if(active)setConfig(c);}).catch(()=>{});return()=>{active=false;};},[]);
 useEffect(() => {if(!config)return;const id=window.setInterval(()=>{if(!document.hidden)refresh();},15000);return()=>clearInterval(id);},[!!config]);
 useEffect(() => {contentRef.current?.scrollTo(0, 0);}, [tab]);
 useEffect(() => {if (!compactLayout) setMenuOpen(false);}, [compactLayout]);
 const accountRefresh = async () => {
   setConfig(await api<Config>('/config'));
   refresh();
 };
 const login=async()=>{setLoading(true);setError('');try{const s=await post<{csrf:string}>('/login',{password});setCsrf(s.csrf);setPassword('');setConfig(await api<Config>('/config'));}catch(e){setError(String(e));}finally{setLoading(false);}};
 if(!config)return <ConfigProvider theme={{algorithm:theme.darkAlgorithm, token:controlTokens}}><div className="login"><Card title="AWS Control Center"><Space direction="vertical" style={{width:'100%'}}><Input.Password aria-label="管理员密码" value={password} onChange={e=>setPassword(e.target.value)} onPressEnter={()=>void login()}/><ErrorBox error={error}/><Button type="primary" loading={loading} onClick={()=>void login()}>登录</Button></Space></Card></div></ConfigProvider>;
 const profile = config.active_profile;
 const scopedService = tab==='create' ? createService : tab==='network' ? 'lightsail' : service;
 const availableRegions = scopedService==='lightsail' ? config.regions_by_service.lightsail : config.regions;
 const selectedRegion = availableRegions.includes(region) ? region : 'all';
 const filters: Filters | null = profile ? {profile, region:selectedRegion, service:scopedService} : null;
 const hasRegionFilter = ['overview', 'resources', 'traffic', 'create', 'network'].includes(tab);
 const hasServiceFilter = ['overview', 'resources', 'traffic'].includes(tab);
  const accountTabs = config.live_test ? [...sections.accounts,{key:'live-test',label:'真实 AWS 联调'}] : sections.accounts;
  const groupedTabs: typeof sections = {...sections,accounts:accountTabs};
  const selectedTab = tab==='create' ? 'resources' : tab;
  const workspace = Object.entries(groupedTabs).find(([,items])=>items.some(item=>item.key===selectedTab))?.[0] ?? tab;
  const switchAccount = (alias:string) => void attempt(async () => {
    setSwitchingAccount(true);
    try {
      await post('/key-accounts/activate',{alias});
      await accountRefresh();
    } finally {
      setSwitchingAccount(false);
    }
  });
  const panel =
    tab==='live-test' && config.live_test ?
      <LiveTest epoch={epoch} profiles={config.profiles} regions={config.regions} refresh={accountRefresh}/> :
    tab==='accounts' ?
      <Accounts profiles={config.profiles} active={profile} epoch={epoch} refresh={accountRefresh}/> :
    !filters ?
      <Alert type="info" showIcon message="请先激活 AWS 账户" action={<Button onClick={()=>setTab('accounts')}>前往账户管理</Button>}/> :
    <React.Fragment key={filters.profile}>
      {hasRegionFilter && <div className={'filters scope-filters' + (hasServiceFilter ? ' scope-filters-pair' : '')}>
        <Select aria-label="区域" className="region-filter" value={selectedRegion} onChange={setRegion}
          showSearch optionFilterProp="label"
          options={[{value:'all',label:'全部区域'},...availableRegions.map(value=>({value,label:regionLabel(value)}))]}/>
        {hasServiceFilter && <Select aria-label="服务" className="service-filter" value={service} onChange={setService}
          options={['all','ec2','lightsail'].map(value=>({value,label:value==='all'?'全部服务':value}))}/>}
      </div>}
      {tab==='overview' && <Overview filters={filters} epoch={epoch}/>}
      {tab==='traffic' && <TrafficCenter filters={filters} epoch={epoch}/>}
      {tab==='resources' && <Resources filters={filters} epoch={epoch} refresh={refresh}/>}
      {tab==='create' && <Create key={selectedRegion} filters={filters} epoch={epoch}
        onServiceChange={setCreateService} onSubmitted={()=>{refresh();setTab('tasks');}}/>}
      {tab==='tasks' && <Tasks profile={filters.profile} epoch={epoch} refresh={refresh}/>}
      {['rule','bootstrap','script','connection'].includes(tab) &&
        <Configurations key={tab} kind={tab} profile={filters.profile} epoch={epoch} refresh={refresh}
          regionsByService={config.regions_by_service}/>}
      {tab==='network' && <Network key={selectedRegion} filters={filters} epoch={epoch} refresh={refresh}/>}
      {tab==='cost' && <Cost profile={filters.profile} epoch={epoch}/>}
      {tab==='audit' && <Audit profile={filters.profile} epoch={epoch}/>}
      {tab==='events' && <Events profile={filters.profile} epoch={epoch}/>}
      {tab==='account-health' && <AccountHealth profile={filters.profile} regions={config.regions} epoch={epoch} refresh={accountRefresh}/>}
    </React.Fragment>;
  const navigation = <Menu theme="dark" mode="inline" aria-label="控制台菜单" selectedKeys={[workspace]}
    onClick={e=>{setTab(e.key);setMenuOpen(false);}} items={menuItems}/>;
  const resourceAction = workspace==='resources' && filters && (tab==='create' ?
    <Button onClick={()=>setTab('resources')}>返回实例列表</Button> :
    <Button type="primary" onClick={()=>{setCreateService(service==='lightsail'?'lightsail':'ec2');setTab('create');}}>新建实例</Button>);
  const workspaceTabs = groupedTabs[workspace];
  const logout = () => void attempt(async () => {
    await post('/logout');
    setCsrf('');
    setConfig(undefined);
  });
 return <ConfigProvider theme={{algorithm: theme.darkAlgorithm, token: {colorPrimary: '#6389ff', ...controlTokens}}}>
   <Layout className="app">
     {!compactLayout && <Sider width={208}>
       <div className="logo">☁ AWS Control Center</div>
       {navigation}
     </Sider>}
     <Layout className="workspace">
       <Header className="topbar">
         {compactLayout && <Button className="topbar-icon" aria-label="打开菜单" aria-haspopup="dialog" aria-expanded={menuOpen}
           icon={<MenuOutlined/>} onClick={()=>setMenuOpen(true)}/>}
         <Space className="account-switch">
           <span>当前账户</span>
           <Select aria-label="当前 AWS 账户" value={profile ?? undefined} placeholder="选择账户"
             options={(config.enabled_profiles ?? config.profiles).map(value=>({value,label:value}))}
             disabled={switchingAccount} loading={switchingAccount} showSearch onChange={switchAccount}/>
         </Space>
         <Space className="topbar-actions">
           {compactLayout ? <>
             <Button className="topbar-icon" aria-label="刷新" icon={<ReloadOutlined/>} onClick={() => void attempt(accountRefresh)}/>
             <Button className="topbar-icon" aria-label="退出" icon={<LogoutOutlined/>} onClick={logout}/>
           </> : <>
             <Button onClick={() => void attempt(accountRefresh)}>刷新</Button>
             <Button onClick={logout}>退出</Button>
           </>}
         </Space>
       </Header>
       {compactLayout && <Drawer title="AWS Control Center" placement="left" width="min(300px, 88vw)"
         rootClassName="mobile-menu" open={menuOpen} onClose={()=>setMenuOpen(false)}>
         {navigation}
       </Drawer>}
       <Content ref={contentRef} className="workspace-scroll" tabIndex={0}>
         <div className="content">
         {workspaceTabs ? <Tabs id="workspace-tabs" activeKey={selectedTab} onChange={setTab} destroyOnHidden
           items={workspaceTabs.map(item=>({...item,children:item.key===selectedTab ? panel : undefined}))}
           tabBarExtraContent={compactLayout ? undefined : resourceAction}
           renderTabBar={compactLayout ? ()=>
             <nav className="workspace-nav" aria-label="当前分区">
               {workspaceTabs.map(({key,label})=><Button key={key} id={`workspace-tabs-tab-${key}`}
                 type={selectedTab===key?'primary':'text'} aria-current={selectedTab===key ? 'page' : undefined}
                 onClick={()=>setTab(key)}>{label}</Button>)}
               {resourceAction && <div className="workspace-action">{resourceAction}</div>}
             </nav> : undefined}/> : panel}
         </div>
       </Content>
     </Layout>
   </Layout>
 </ConfigProvider>;
}
createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
