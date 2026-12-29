import { useEffect, useState } from 'react';
import { Button } from 'antd';
import { Hospital, LoaderCircle, RefreshCw } from 'lucide-react';
import { apiRequest } from '../api';
import type { HealthReference } from '../delivery';
import { ClinicOptions, referenceLink } from './CareEvidence';

type Catalog = Map<string, Map<string, HealthReference[]>>;
const record = (value: unknown): value is Record<string,unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value);
const label = (value: unknown): value is string =>
  typeof value === 'string' && value.trim().length > 0 && value.length < 100;

function validClinic(value: unknown, city: string): value is HealthReference {
  if (!record(value) || value.region !== city || value.status !== 'directory' ||
    ![value.id, value.title, value.organization, value.hospital, value.department].every(label) ||
    !label(value.checked_at) || !/^\d{4}-\d{2}-\d{2}$/.test(value.checked_at) ||
    typeof value.url !== 'string' || !referenceLink(value as HealthReference)) return false;
  return value.kind === 'department' ||
    value.kind === 'doctor' && label(value.doctor) && label(value.specialty);
}

// Download the same public snapshot for everyone. City and department remain in component state.
export async function loadClinics(signal: AbortSignal): Promise<Catalog> {
  const payload = await apiRequest<unknown>('/api/workspace/care', {
    method: 'GET', cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error', signal,
  });
  const catalog: Catalog = new Map();
  if (record(payload)) for (const city of ['北京', '上海']) {
    const rows = payload[city];
    if (!record(rows)) continue;
    const departments = new Map<string, HealthReference[]>();
    for (const [name, options] of Object.entries(rows)) {
      if (!label(name) || !Array.isArray(options)) continue;
      const items = options.filter((row): row is HealthReference => validClinic(row, city));
      if (items.some(row => row.kind === 'department')) departments.set(name, items);
    }
    if (departments.size) catalog.set(city, departments);
  }
  if (!catalog.size) throw new Error('暂无可用的医院目录');
  return catalog;
}

export function CareBrowser({active, onMore}: {active: boolean; onMore: () => void}) {
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [failed, setFailed] = useState(false);
  const [city, setCity] = useState('');
  const [department, setDepartment] = useState('');
  const [showDoctors, setShowDoctors] = useState(false);
  useEffect(() => {
    if (!active || catalog || failed) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      controller.abort();
      setFailed(true);
    }, 10000);
    loadClinics(controller.signal).then(
      data => { if (!controller.signal.aborted) setCatalog(data); },
      () => { if (!controller.signal.aborted) setFailed(true); },
    ).finally(() => window.clearTimeout(timer));
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [active, catalog, failed]);
  if (!active) return null;
  if (failed) return <div className="resource-status" role="alert">
    暂时无法加载医院目录，可先使用全国查询入口。
    <Button onClick={() => setFailed(false)} icon={<RefreshCw size={15} aria-hidden/>}>重新加载</Button>
    <Button onClick={onMore}>查看全国入口</Button>
  </div>;
  if (!catalog) return <div className="resource-status" role="status">
    <LoaderCircle className="spin" aria-hidden/>正在读取本机医院目录…
  </div>;
  const departments = catalog.get(city);
  const options = departments?.get(department) ?? [];
  const clinics = options.filter(row => row.kind === 'department');
  const canCompareDoctors = options.some(row => row.kind === 'doctor');
  return <div className="care-browser">
    <div className="care-selectors">
      <label>就医城市
        <select value={city} onChange={event => {
          setCity(event.target.value); setDepartment(''); setShowDoctors(false);
        }}>
          <option value="">选择城市</option>
          {Array.from(catalog.keys()).map(name => <option key={name}>{name}</option>)}
        </select>
      </label>
      <label>门诊方向
        <select value={department} disabled={!city} onChange={event => {
          setDepartment(event.target.value); setShowDoctors(false);
        }}>
          <option value="">选择科室</option>
          {departments && Array.from(departments.keys()).map(name => <option key={name}>{name}</option>)}
        </select>
      </label>
    </div>
    <div className="care-scroll" role="region" aria-label="候选医院" tabIndex={0} key={city + ':' + department}>
      {!clinics.length ? <div className="care-prompt">
        <Hospital size={25} aria-hidden/>
        <strong>{city ? '选择科室，查看院方介绍' : '选择城市和科室，比较门诊方向'}</strong>
        <span>当前收录北京、上海部分医院。还不确定该看哪个科室，可以先问风控专家。</span>
      </div> : <>
        <div className="care-summary">
          <span role="status">{city} · 收录 {clinics.length} 家医院</span>
          {canCompareDoctors && <button type="button" aria-pressed={showDoctors}
            onClick={() => setShowDoctors(open => !open)}>
            {showDoctors ? '收起医师专长' : '比较医师专长'}
          </button>}
        </div>
        <ClinicOptions items={showDoctors ? options : clinics}/>
        {!canCompareDoctors && <p className="resource-note">暂未收录这个方向的医师资料，可在官方科室页继续查找。</p>}
      </>}
      <button type="button" onClick={onMore}>其他城市或预约指引 · 查看全国入口</button>
    </div>
  </div>;
}
