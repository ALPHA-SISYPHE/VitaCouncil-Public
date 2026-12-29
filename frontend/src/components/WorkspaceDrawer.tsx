import { useEffect, useState } from 'react';
import { Drawer, Grid, Segmented } from 'antd';
import { BookOpen, Info, NotebookPen, Route, ShieldCheck, X } from 'lucide-react';
import type { DrawerTab, SessionStatus } from '../types';
import type { Delivery } from '../delivery';
import { PlanView } from './PlanView';
import { planGuard } from '../planFacts';
import { SourcePanel } from './EvidencePanel';
import { Activity, Notes } from './ReviewPanels';
import '../evidence.css';

type Props = {
  onAgenda?:()=>void;
  initialTab:DrawerTab;
  result:Delivery;
  previous:Delivery | null;
  historical:boolean;
  status:SessionStatus;
  onClose:()=>void;
  onDraft:(value:string)=>void;
};

export function WorkspaceDrawer({onAgenda,initialTab,result,previous,historical,status,onClose,onDraft}:Props) {
  const [tab,setTab] = useState(initialTab);
  const wide = Grid.useBreakpoint().lg;
  const [focus,setFocus] = useState<{key:string; date:string}>();
  const artifactKey = result.results.map(row => row.artifact_id).join('/');
  const focusedDate = focus?.key === artifactKey ? focus.date : undefined;
  const guard = planGuard(result);
  const state = historical ? '仅供回看' : result.preview ? '餐食预览' : guard.safety ? '先看提醒'
    : guard.reviewOnly ? '待核对' : status !== 'completed' ? '尚未完成'
    : result.issues.length && result.hasSchedule ? '部分可用' : '';
  useEffect(() => { setTab(initialTab); }, [initialTab]);
  useEffect(() => {
    if (!wide) return;
    const close = (event:KeyboardEvent) => {
      if (event.key === 'Escape' && !event.defaultPrevented && !document.querySelector('[aria-modal="true"]')
          && !(event.target instanceof HTMLSelectElement)) onClose();
    };
    window.addEventListener('keydown',close);
    return () => window.removeEventListener('keydown',close);
  },[onClose,wide]);
  const body = <aside className="workspace" aria-label="本轮工作台">
    <header>
      <h2>{historical ? '历史结果' : '本轮工作台'}{state && <small className="workspace-state">{state}</small>}</h2>
      <button className="icon-only" aria-label="关闭工作台" onClick={onClose}><X size={19}/></button>
    </header>
    <Segmented block value={tab} onChange={value => setTab(value as DrawerTab)}
      options={[
        {value:'plan',label:'计划',icon:<NotebookPen size={14}/>},
        {value:'risk',label:'提醒',icon:<ShieldCheck size={14}/>},
        {value:'source',label:'依据',icon:<BookOpen size={14}/>},
        {value:'process',label:'过程',icon:<Route size={14}/>},
      ]}/>
    <div className="panel-scroll" key={tab+artifactKey}>
      {onAgenda && tab==='plan' && <div className="agenda-route">
        <span>{historical ? '这里保留当时的结果。' : '以下为本轮明细。'}</span>
        <button onClick={onAgenda}>查看当前安排与导出</button>
      </div>}
      {historical && <p className="info-note caution"><Info size={14}/>历史结果未按新条件复核，请勿直接沿用。</p>}
      {result.issues.length > 0 && <div className="info-note caution workspace-review">
        <span>{result.issues.join(' · ')}</span>
        {tab !== 'risk' && (guard.conflicts || guard.safety) &&
          <button type="button" onClick={() => setTab('risk')}>查看提醒</button>}
      </div>}
      {tab === 'plan' && <PlanView exportFromAgenda={!!onAgenda} result={result} previous={previous} canEdit={!historical && status === 'completed'} onDraft={onDraft}
        focusedDate={focusedDate} onFocusDate={date => setFocus({key:artifactKey,date})}/>}
      {tab === 'risk' && <Notes result={result}/>}
      {tab === 'source' && <SourcePanel result={result}/>}
      {tab === 'process' && <Activity result={result}/>}
    </div>
  </aside>;
  return wide ? body : <Drawer open placement="right" size="min(100vw, 460px)" closable={false}
    styles={{body:{padding:0}, mask:{backgroundColor:'#0e251f99'}}} onClose={onClose}>{body}</Drawer>;
}
