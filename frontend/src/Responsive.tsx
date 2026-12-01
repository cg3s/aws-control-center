import {useState, useSyncExternalStore} from 'react';
import type {Key, ReactNode} from 'react';
import {Empty, Pagination, Spin} from 'antd';

const compactViewport = window.matchMedia('(max-width: 991px)');
const subscribe = (update: () => void) => {
  compactViewport.addEventListener('change', update);
  return () => compactViewport.removeEventListener('change', update);
};

export function useCompactLayout() {
  return useSyncExternalStore(subscribe, () => compactViewport.matches);
}

export function CompactList<T>({items = [], rowKey, renderItem, pageSize, loading, toolbar}: {
  items?: T[];
  rowKey: (item: T) => Key;
  renderItem: (item: T) => ReactNode;
  pageSize: number;
  loading?: boolean;
  toolbar?: (visible: T[]) => ReactNode;
}) {
  const [page, setPage] = useState(1);
  const current = Math.min(page, Math.max(1, Math.ceil(items.length / pageSize)));
  const visible = items.slice((current - 1) * pageSize, current * pageSize);
  if (!visible.length) {
    return <div className="compact-empty">{loading ? <Spin aria-label="正在加载"/> :
      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无数据"/>}</div>;
  }
  return <div className="compact-list">
    {toolbar?.(visible)}
    <ul className="compact-rows">
      {visible.map(item => <li key={rowKey(item)} className="compact-row">{renderItem(item)}</li>)}
    </ul>
    {items.length > pageSize && <Pagination simple={{readOnly:true}} current={current} pageSize={pageSize}
      total={items.length} onChange={setPage}/>}
  </div>;
}

export function CompactFields({items}: {items: {label: string; value: ReactNode}[]}) {
  return <dl className="compact-fields">
    {items.map(({label, value}) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
  </dl>;
}

export function CompactDetails({label, children}: {label: string; children: ReactNode}) {
  const [open, setOpen] = useState(false);
  return <details className="compact-details" onToggle={event=>setOpen(event.currentTarget.open)}>
    <summary>{label}</summary>
    {open && children}
  </details>;
}
