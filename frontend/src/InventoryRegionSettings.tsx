import {useState} from 'react';
import {Alert, Button, Checkbox, Empty, Input, Modal, Space, Spin, message} from 'antd';
import {api, qs, regionLabel} from './api';
import {ErrorBox, useRemote} from './shared';

type RegionSettings = {available: string[]; selected: string[]};

export function InventoryRegionSettings({profile, close, onSaved}: {
  profile: string; close: () => void; onSaved: () => void;
}) {
  const path = '/resources/scan-regions?' + qs({profile});
  const {data, error, loading} = useRemote<RegionSettings>(path);
  const [selected, setSelected] = useState<string[]>();
  const [search, setSearch] = useState('');
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');
  const selection = selected ?? data?.selected ?? [];
  const visible = data?.available.filter(region => regionLabel(region).toLowerCase().includes(search.trim().toLowerCase())) ?? [];
  const save = async () => {
    if (!data || saving) return;
    setSaving(true);
    setSaveError('');
    try {
      await api<RegionSettings>(path, {method:'PUT', body:JSON.stringify({regions:selection})});
      onSaved();
      message.success('扫描区域已保存，下次刷新 AWS 清单时生效');
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };
  return <Modal open title="清单扫描区域" onCancel={() => {if (!saving) close();}}
    okText="保存" cancelText="取消" confirmLoading={saving} okButtonProps={{disabled:!data}} onOk={save}>
    <Alert type="info" showIcon message={`账户 ${profile} 的清单仅扫描勾选的区域。按标签选实例的规则也从这份清单匹配。`}/>
    <ErrorBox error={error || saveError}/>
    {loading && <Spin aria-label="正在读取区域"/>}
    {data && <div className="inventory-region-settings">
      <Input aria-label="搜索扫描区域" placeholder="搜索地区或区域代码" value={search}
        onChange={event=>setSearch(event.target.value)} allowClear/>
      <Space wrap>
        <span>已选 {selection.length} / {data.available.length} 个区域</span>
        <Button disabled={saving} onClick={()=>setSelected(data.available)}>全选区域</Button>
        <Button disabled={saving} onClick={()=>setSelected([])}>清空</Button>
      </Space>
      {visible.length ? <div className="inventory-region-options" role="group" aria-label="可扫描区域">
        {visible.map(region=><Checkbox key={region} checked={selection.includes(region)} disabled={saving} onChange={event=>setSelected(event.target.checked ?
          [...selection, region] : selection.filter(value=>value!==region))}>
          {regionLabel(region)}
        </Checkbox>)}
      </div> : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的区域"/>}
    </div>}
  </Modal>;
}
