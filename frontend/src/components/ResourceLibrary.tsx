import { useEffect, useState } from 'react';
import { Button, Input, Modal } from 'antd';
import { ArrowUpRight, BookOpen, Hospital, LibraryBig, LoaderCircle, RefreshCw, Search } from 'lucide-react';
import { apiRequest } from '../api';
import { trustedLink } from '../delivery';
import './ResourceLibrary.css';
import { CareBrowser } from './DiscoverySources';

// Pin paths as well as hosts. A catalog response cannot supply a new destination or append user data.
const directories = [
  ['全国', 'https://app.gjzwfw.gov.cn/jmopen/webapp/html5/zwfwunitsearch/index.html'],
  ['全国', 'https://app.gjzwfw.gov.cn/jmopen/webapp/html5/zwfwdoctorsearch/index.html?login=false'],
  ['全国', 'https://app.gjzwfw.gov.cn/jmopen/webapp/html5/ydddyljgcx/index.html'],
  ['北京', 'https://www.beijing.gov.cn/fuwu/bmfw/bmjy/202109/t20210918_2496958.html'],
  ['上海', 'https://english.shanghai.gov.cn/en-Individuals-Healthcare-Medicalconsultation/20260805/d57788398d424f318a5d18610ee035db.html'],
] as const;

const sources = [
  ['glucose', '血糖监测', 'https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202411/t20241114_6566112.htm'],
  ['anemia', '缺铁与贫血', 'https://wjw.hubei.gov.cn/bmdt/jkhb/spyy/202503/t20250317_5576709.shtml'],
  ['dizziness', '头晕与眩晕', 'https://wjw.beijing.gov.cn/jyt2023/jytjksh/202601/t20260127_4468555.html'],
  ['hypoglycemia', '低血糖', 'https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202605/t20260520_7149840.htm'],
  ['medication_safety', '用药安全', 'https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202302/t20230227_6121467.htm'],
  ['sleep', '睡眠', 'https://wjw.hubei.gov.cn/bmdt/ztzl/fkxxgzbdgrfyyq/jkkp/202003/t20200327_2194114.shtml'],
  ['weight_management', '体重管理', 'https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202202/t20220224_5844485.htm'],
  ['protein_supplements', '蛋白粉', 'https://www.sport.gov.cn/n20001280/n20001265/n20067664/c28055734/content.html'],
  ['balanced_diet', '均衡膳食', 'https://wjw.fujian.gov.cn/ztzl/jkjy/jkzgxd/202206/t20220615_5930367.htm'],
  ['salt_and_sugar', '控盐控糖', 'https://wjw.fujian.gov.cn/ztzl/jkjy/jkzgxd/202206/t20220615_5930367.htm'],
  ['diabetes_diet', '糖尿病饮食', 'https://wjw.fujian.gov.cn/ztzl/jkjy/jksh/202512/t20251210_7044793.htm'],
  ['blood_lipids', '血脂', 'https://wjw.hubei.gov.cn/bmdt/jkhb/spyy/202305/t20230516_4664184.shtml'],
  ['uric_acid', '尿酸', 'https://cs.medjournals.cn/article/en/doi/full/10.3760/cma.j.cn311282-20250806-00392'],
  ['gout_diet', '痛风饮食', 'https://wjw.chaoyang.gov.cn/html/CYWSJ/202602/0177215221469846.html'],
  ['blood_pressure', '血压', 'https://cs.medjournals.cn/article/doi/full/10.3760/cma.j.cn112148-20250401-00234'],
  ['knee', '膝关节', 'https://www.sport.gov.cn/n20001280/n20001265/n20066978/c28835055/content.html'],
  ['ankle', '踝关节扭伤', 'https://wjw.shanxi.gov.cn/zfxxgk/fdzdgknr/jkzx/202208/t20220828_7020488.shtml'],
] as const;

type Category = '就医入口' | '健康资料';
type Resource = {
  category: Category;
  label: string;
  title: string;
  organization: string;
  detail: string;
  url: string;
};
type State = 'loading' | 'error' | Resource[];

function plain(value: unknown): value is string {
  return typeof value === 'string' && !!value.trim() && value.length <= 280;
}

export async function loadResources(signal: AbortSignal): Promise<Resource[]> {
  const response = await apiRequest<{ directories: unknown[]; sources: unknown[] }>(
    '/api/workspace/resources',
    { method: 'GET', cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error', signal },
  );
  if (!Array.isArray(response?.directories) || !Array.isArray(response.sources)) {
    throw new Error('无法读取目录');
  }
  const result: Resource[] = [];
  const add = (category: Category, label: string, url: string, topic?: string) => {
    if (trustedLink(url) !== url) return;
    const rows = topic ? response.sources : response.directories;
    for (const entry of rows) {
      if (!entry || typeof entry !== 'object') continue;
      const row = entry as Record<string, unknown>;
      if (row.url !== url || (topic ? row.topic !== topic : row.region !== label)) continue;
      const detail = topic ? row.locator : row.steps;
      if (!plain(row.title) || !plain(row.organization) || !plain(detail)) continue;
      result.push({ category, label, url, title: row.title, organization: row.organization, detail });
      return;
    }
  };
  for (const [region, url] of directories) add('就医入口', region, url);
  for (const [topic, label, url] of sources) add('健康资料', label, url, topic);
  return result;
}

export function searchResources(items: Resource[], query: string) {
  const words = query.normalize('NFKC').trim().toLowerCase().replaceAll('医生', '医师').split(/\s+/);
  return items.filter(item => {
    const text = [item.category, item.label, item.title, item.organization, item.detail].join(' ')
      .normalize('NFKC').toLowerCase();
    return words.every(word => text.includes(word));
  });
}

export function ResourceContent({ state, retry, directoryOnly = false }: {
  state: State; retry: () => void; directoryOnly?: boolean;
}) {
  const [query, setQuery] = useState('');
  const [category, setCategory] = useState<'全部' | Category>(directoryOnly ? '就医入口' : '全部');
  if (state === 'loading') {
    return <div className="resource-status" role="status"><LoaderCircle className="spin" aria-hidden/>正在读取目录…</div>;
  }
  if (state === 'error' || !state.length) {
    return <div className="resource-status" role={state === 'error' ? 'alert' : 'status'}>
      {state === 'error' ? '暂时无法加载目录，请稍后重试。' : '暂无可用的资料或就医入口。'}
      <Button onClick={retry} icon={<RefreshCw size={15} aria-hidden/>}>重新加载</Button>
    </div>;
  }
  const matches = searchResources(state, query);
  const visible = matches.filter(item => category === '全部' || category === item.category);
  return <>
    <Input prefix={<Search size={16} aria-hidden/>} allowClear value={query} autoComplete="off" spellCheck={false}
      aria-label="搜索主题、机构或地区" placeholder="搜索主题、机构或地区" onChange={event => setQuery(event.target.value)}/>
    <div role="group" aria-label="筛选目录" className="resource-filters">
      {(['全部', '就医入口', '健康资料'] as const).map(name =>
        <button key={name} type="button" aria-pressed={category === name} onClick={() => setCategory(name)}>
          {name}<span>{name === '全部' ? matches.length : matches.filter(item => item.category === name).length}</span>
        </button>)}
    </div>
    <span className="sr-only" role="status">找到 {visible.length} 条结果</span>
    <div key={category + ':' + query} className="resource-results" role="region" aria-label="目录结果" tabIndex={0}>
      {!visible.length && <div className="resource-status">没有匹配的条目
        <Button onClick={() => { setQuery(''); setCategory('全部'); }}>清除筛选</Button>
      </div>}
      {(['就医入口', '健康资料'] as const).map(name => {
        const group = visible.filter(item => item.category === name);
        if (!group.length) return null;
        const Icon = name === '就医入口' ? Hospital : BookOpen;
        return <section key={name}>
          <h3><Icon size={16} aria-hidden/>{name}</h3>
          <ul>{group.map(item => <li key={item.label + item.url}>
            <a href={item.url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
              <span className="resource-heading">
                <small>{item.label}</small><strong>{item.title}</strong><ArrowUpRight size={17} aria-hidden/>
              </span>
              <span className="resource-org">{item.organization}</span>
              <span className="resource-detail">{name === '健康资料' && <b>原文定位</b>}{item.detail}</span>
              <span className="sr-only">在新标签页打开外部网站</span>
            </a>
          </li>)}</ul>
        </section>;
      })}
    </div>
  </>;
}

export function ResourceLibrary({ onClose }: { onClose: () => void }) {
  const [state, setState] = useState<State>('loading');
  const [attempt, setAttempt] = useState(0);
  const [view, setView] = useState<'all' | 'compare' | 'national'>('all');
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      controller.abort();
      setState('error');
    }, 10000);
    loadResources(controller.signal).then(
      items => { if (!controller.signal.aborted) setState(items); },
      () => { if (!controller.signal.aborted) setState('error'); },
    ).finally(() => window.clearTimeout(timer));
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [attempt]);
  return <Modal open centered keyboard onCancel={onClose} footer={null} width={700} className="resource-library"
    title={<div className="resource-title"><LibraryBig size={21} aria-hidden/>资料与就医</div>}>
    <div className="resource-tabs" role="group" aria-label="选择资料类型">
      <button type="button" aria-pressed={view !== 'compare'} onClick={() => setView('all')}>资料与入口</button>
      <button type="button" aria-pressed={view === 'compare'} onClick={() => setView('compare')}>比较医院与医师</button>
    </div>
    <p className="resource-note">{view === 'compare'
      ? '只在本机筛选。本站不查询号源，也不代为预约。'
      : '仅在本页搜索。想核对最新原文，可在对话中请风控专家或营养师查阅。'}</p>
    {view !== 'compare' && <ResourceContent key={view} state={state} directoryOnly={view === 'national'}
      retry={() => { setState('loading'); setAttempt(value => value + 1); }}/>}
    <CareBrowser active={view === 'compare'} onMore={() => setView('national')}/>
    <p className="resource-note">目录未实时核对网页内容。打开外链后，对方可能获取你的 IP 地址及所访问的页面。</p>
  </Modal>;
}
