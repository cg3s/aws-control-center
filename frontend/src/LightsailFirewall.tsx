import {Button, Checkbox, Input, InputNumber, Select, Space, Typography} from 'antd';

type Family = 'ipv4' | 'ipv6';
type Rule = {protocol:'tcp'|'udp'|'all'|'icmp'|'icmpv6'; from_port:number; to_port:number; sources:string[]; browser_access:boolean};
export type LightsailPolicy = Record<Family, Rule[] | null>;
type Draft = {application:string; protocol:'tcp'|'udp'; from:number|null; to:number|null;
  restricted:boolean; sources:string; browser:boolean};
export type LightsailDraft = Record<Family, Draft[] | null>;
export const defaultLightsailFirewall:LightsailDraft = {ipv4:null,ipv6:null};
const applications = [
  ['ssh','SSH'], ['http','HTTP'], ['https','HTTPS'], ['dns','DNS'], ['rdp','RDP'],
  ['mysql','MySQL/Aurora'], ['oracle','Oracle-RDS'], ['ping','Ping'],
  ['tcp','全部 TCP'], ['udp','全部 UDP'], ['icmp','全部 ICMP'], ['all','全部协议'],
  ['custom','自定义 TCP/UDP'], ['custom-icmp','自定义 ICMP'],
].map(([value,label])=>({value,label}));
const standardPorts:Record<string,number> = {ssh:22,http:80,https:443,dns:53,rdp:3389,mysql:3306,oracle:1521};
const defaultRule:Draft = {application:'ssh',protocol:'tcp',from:22,to:22,restricted:false,sources:'',browser:false};

export function legacyLightsailRules(value:unknown):LightsailDraft {
  const result:LightsailDraft = {...defaultLightsailFirewall};
  if (!Array.isArray(value)) return result;
  for (const rule of value) {
    const family = String(rule.cidr).includes(':') ? 'ipv6' : 'ipv4';
    (result[family] ??= []).push({...defaultRule,application:'custom',protocol:rule.protocol,
      from:rule.from_port,to:rule.to_port,restricted:true,sources:rule.cidr});
  }
  return result;
}

function rulePorts(rule:Draft, family:Family):{protocol:Rule['protocol'];from_port:number;to_port:number}[] {
  const app = rule.application, icmp = family==='ipv4' ? 'icmp' : 'icmpv6';
  if (app==='dns') return [{protocol:'tcp',from_port:53,to_port:53},{protocol:'udp',from_port:53,to_port:53}];
  if (app==='ping') return [{protocol:icmp,from_port:family==='ipv4'?8:129,to_port:family==='ipv4'?-1:0}];
  if (app==='icmp') return [{protocol:icmp,from_port:-1,to_port:-1}];
  if (app==='all') return [{protocol:'all',from_port:0,to_port:65535}];
  if (app==='tcp'||app==='udp') return [{protocol:app,from_port:0,to_port:65535}];
  if (app in standardPorts) return [{protocol:'tcp',from_port:standardPorts[app],to_port:standardPorts[app]}];
  if (rule.from===null || rule.to===null) throw new Error('请填写起止端口或 ICMP 类型与代码');
  return [{protocol:app==='custom-icmp'?icmp:rule.protocol,from_port:rule.from,to_port:rule.to}];
}

export function prepareLightsailFirewall(draft:LightsailDraft):LightsailPolicy {
  const familyRules = (family:Family) => draft[family]?.flatMap(rule=>{
    const sources = rule.restricted ? rule.sources.trim().replace(/\s*-\s*/g,'-').split(/[\s,，]+/).filter(Boolean) : [];
    if (rule.restricted && !sources.length && !rule.browser) throw new Error('请填写限制的来源地址，或允许 Lightsail 网页连接');
    return rulePorts(rule,family).map(ports=>({...ports,sources,browser_access:rule.restricted && rule.browser}));
  }) ?? null;
  return {ipv4:familyRules('ipv4'),ipv6:familyRules('ipv6')};
}

export function LightsailFirewallFields({value,onChange,publicIpv4}:{
  value:LightsailDraft; onChange:(value:LightsailDraft)=>void; publicIpv4:boolean;
}) {
  return <section className="section">
    <Typography.Title level={5}>Lightsail 公网入站防火墙</Typography.Title>
    <Typography.Paragraph type="secondary">按地址族配置。自定义规则会替换这一侧的默认规则，出站始终放行。</Typography.Paragraph>
    {(['ipv4','ipv6'] as const).map(family=>{
      const rules = value[family], title = family==='ipv4'?'IPv4':'IPv6';
      const setRules = (next:Draft[]|null) => onChange({...value,[family]:next});
      const edit = (index:number,next:Partial<Draft>) => setRules(rules!.map((rule,i)=>i===index?{...rule,...next}:rule));
      if (family==='ipv4' && !publicIpv4) return <p key={family}>所选套餐没有公网 IPv4</p>;
      return <fieldset className="section" key={family}>
        <legend>{title} 防火墙</legend>
        <Checkbox checked={rules!==null} onChange={e=>setRules(e.target.checked?[{...defaultRule}]:null)}>
          自定义 {title} 入站规则
        </Checkbox>
        {rules===null && <p className="muted">沿用镜像的 AWS 默认规则</p>}
        {rules?.map((rule,index)=>{
          const isIcmp = rule.application==='custom-icmp', display = rule.application==='custom'||isIcmp;
          const browser = family==='ipv4' && rule.restricted && ['ssh','rdp'].includes(rule.application);
          return <div className="section" key={index}>
            <Space wrap>
              <Select aria-label={title+' 应用'} value={rule.application} options={applications} virtual={false} style={{minWidth:160}}
                onChange={application=>edit(index,{application,from:application==='custom-icmp'?-1:22,
                  to:application==='custom-icmp'?-1:22,browser:false})}/>
              {rule.application==='custom' && <Select aria-label={title+' 协议'} value={rule.protocol}
                onChange={protocol=>edit(index,{protocol})} options={[{value:'tcp',label:'TCP'},{value:'udp',label:'UDP'}]}/>}
              {display && <>
                <InputNumber aria-label={isIcmp?'ICMP 类型':'起始端口'} min={isIcmp?-1:0} max={isIcmp?255:65535}
                  value={rule.from} precision={0} onChange={from=>edit(index,{from})}/>
                <InputNumber aria-label={isIcmp?'ICMP 代码':'结束端口'} min={isIcmp?-1:0} max={isIcmp?255:65535}
                  value={rule.to} precision={0} onChange={to=>edit(index,{to})}/>
              </>}
              <Button danger onClick={()=>setRules(rules.filter((_,i)=>i!==index))}>移除规则</Button>
            </Space>
            {isIcmp && <div className="muted">-1 表示任意类型或代码</div>}
            <div><Checkbox checked={rule.restricted} onChange={e=>edit(index,{restricted:e.target.checked,browser:false})}>
              限制来源地址
            </Checkbox>{!rule.restricted && <span className="muted">所有 {title} 来源</span>}</div>
            {rule.restricted && <Input.TextArea aria-label={title+' 来源地址'} value={rule.sources} rows={2}
              placeholder={family==='ipv4'?'IP、CIDR 或范围，例如 203.0.113.1-203.0.113.5':'IPv6 或 CIDR，例如 2001:db8::/64'}
              onChange={e=>edit(index,{sources:e.target.value})}/>}
            {browser && <Checkbox checked={rule.browser} onChange={e=>edit(index,{browser:e.target.checked})}>
              允许 Lightsail 网页 {rule.application.toUpperCase()}
            </Checkbox>}
          </div>;
        })}
        {rules && <Space wrap className="section">
          <Button disabled={rules.length>=60} onClick={()=>setRules([...rules,{...defaultRule}])}>添加 {title} 规则</Button>
          {!rules.length && <span>该地址族将关闭全部公网入站。</span>}
        </Space>}
      </fieldset>;
    })}
  </section>;
}
