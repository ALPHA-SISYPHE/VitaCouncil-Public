import { useState } from 'react';
import { Input, Modal, Tooltip } from 'antd';
import { Conversations } from '@ant-design/x';
import { BookHeart, CalendarDays, CalendarCheck2, ChevronRight, Ellipsis, LibraryBig, LockKeyhole, MessageCircle,
  PanelLeftClose, PanelLeftOpen, Search, SquarePen, UsersRound, Pin, Settings2 } from 'lucide-react';
import type { ExpertId, HistoryRecord, WorkMode } from '../types';
import { EXPERTS, getExpertMeta } from '../constants';
import { describeHistory, historySafetyCaption } from '../delivery';

interface SidebarProps {
  onAgenda?:()=>void;
  local?:boolean;
  collapsed: boolean;
  workMode: WorkMode;
  selectedExpert: ExpertId;
  histories: HistoryRecord[];
  activeHistoryId: string | null;
  persist: boolean;
  onToggle: () => void;
  onNew: () => void;
  onWorkModeChange: (mode: WorkMode) => void;
  onExpertChange: (expertId: ExpertId) => void;
  onOpenProfile: () => void;
  onResources: () => void;
  onSelectHistory: (record: HistoryRecord, openPlan?: boolean) => void;
  onDeleteHistory: (id: string) => void;
  onPrivacy: () => void;
  onRename: (record: HistoryRecord) => void;
  onPin: (id: string) => void;
}

function revealSelection(label:HTMLSpanElement|null) {
  label?.closest('li')?.scrollIntoView?.({block:'nearest',inline:'nearest'});
}

export function Sidebar(props: SidebarProps) {
  const { collapsed, histories, workMode, selectedExpert, activeHistoryId } = props;
  const [library, setLibrary] = useState<'all' | 'plans' | null>(null);
  const [search, setSearch] = useState('');
  const sorted = [...histories].sort((a,b) => Number(!!b.pinned) - Number(!!a.pinned) || b.updatedAt - a.updatedAt);
  const select = (record: HistoryRecord) => {
    props.onSelectHistory(record, library === 'plans');
    setLibrary(null);
  };
  const open = (filter: 'all' | 'plans') => { setLibrary(filter); setSearch(''); };
  const nav = [
    {label:'新对话', Icon:SquarePen, action:props.onNew},
    {label:'搜索对话', Icon:Search, action:() => open('all')},
    ...(props.onAgenda ? [{label:'安排工作台', Icon:CalendarCheck2, action:props.onAgenda}] : []),
    {label:props.onAgenda ? '计划回看' : '我的计划', Icon:CalendarDays, action:() => open('plans')},
    {label:'健康档案', Icon:BookHeart, action:props.onOpenProfile},
    {label:'资料与就医', Icon:LibraryBig, action:props.onResources},
  ];
  const experts = [{id:'team' as const, name:'健康专家团', Icon:UsersRound, color:'#118064', description:'协调饮食、运动和健康风险'},...EXPERTS];
  const matching = sorted.filter(record => {
    if (library === 'plans' && !describeHistory(record).hasSchedule) return false;
    const q = search.trim().toLowerCase();
    const expert = record.mode === 'expert' ? getExpertMeta(record.expertId) : undefined;
    return !q || [record.title, expert?.name ?? '健康专家团', expert?.teamAlias, expert?.previousName, ...record.messages.map(item => item.content)]
      .some(text => text?.toLowerCase().includes(q));
  });
  return (
    <aside className={'sidebar' + (collapsed ? ' collapsed' : '')} aria-label="工作台导航">
      <div className="brand-row">
        {!collapsed && <button className="brand" onClick={props.onNew}><span className="brand-symbol"><img alt="" src="/static/vitacouncil.jpg"/></span>VitaCouncil<small aria-hidden="true">3.2</small></button>}
        <button className="icon-only collapse-btn" aria-label={collapsed ? '展开侧栏' : '收起侧栏'} onClick={props.onToggle}>
          {collapsed ? <PanelLeftOpen size={18}/> : <PanelLeftClose size={18}/>}
        </button>
      </div>
      <div className="side-scroll">
        <nav>
          {nav.map(item => <Tooltip key={item.label} title={collapsed ? item.label : undefined} placement="right">
            <button className="side-item" aria-label={item.label} onClick={item.action}>
              <item.Icon/>{!collapsed && item.label}
            </button>
          </Tooltip>)}
        </nav>
        <div className="side-section">
          {!collapsed && <h2>咨询对象</h2>}
          {experts.map(item => {
            const active = workMode === 'team' ? item.id === 'team' : selectedExpert === item.id;
            const alias = item.id === 'team' ? undefined : item.teamAlias;
            const label = alias ? item.name+'（'+alias+'）' : item.name;
            return <Tooltip title={collapsed ? label : undefined} key={item.id} placement="right">
              <button className="side-item specialist" aria-label={item.name} aria-pressed={active}
                aria-description={alias && '群聊中称为'+alias}
                onClick={() => item.id === 'team' ? props.onWorkModeChange('team') : props.onExpertChange(item.id)}>
                <span className="icon-dot" style={{color:item.color}}><item.Icon/></span>
                {!collapsed && <>{item.name}{item.id==='team' && <small>协作</small>}
                  {alias && <span className="expert-alias">{alias}</span>}{active && <i/>}</>}
              </button>
            </Tooltip>;
          })}
        </div>
        {!collapsed && <section className="side-section history">
          <h2>最近对话{histories.length > 0 && <button onClick={() => open('all')} aria-label="查看全部对话"><Ellipsis size={17}/></button>}</h2>
          {histories.length ?
            <Conversations className="records" classNames={{item:'record'}} activeKey={activeHistoryId ?? undefined}
              items={sorted.map(record => {
                const Icon = record.pinned ? Pin : record.mode === 'team' ? UsersRound : getExpertMeta(record.expertId).Icon;
                const active = record.id === activeHistoryId;
                const { caption } = describeHistory(record);
                const safety = Boolean(historySafetyCaption(record));
                return {key:record.id, icon:<Icon size={15}/>, title:record.title, label:
                  <span className="record-content" data-safety={safety || undefined} aria-current={active || undefined} ref={active ? revealSelection : undefined}>
                    <span>{record.title}</span><small>{caption}</small>
                  </span>};
              })}
              onActiveChange={key => { const record = histories.find(item => item.id === key); if (record) select(record); }}
              menu={item => ({
                items:[{key:'pin',label:histories.find(record => record.id === item.key)?.pinned ? '取消置顶' : '置顶'},
                  {key:'rename',label:'重命名'}, {key:'delete',label:'删除记录',danger:true}],
                onClick:({key,domEvent}) => {
                  domEvent.stopPropagation();
                  if (key==='delete') props.onDeleteHistory(item.key);
                  if (key==='rename') props.onRename(histories.find(record => record.id===item.key)!);
                  if (key==='pin') props.onPin(item.key);
                }
              })}/>
            : <button className="side-item history-empty" onClick={props.onNew}><MessageCircle/> 开始第一次对话</button>}
        </section>}
      </div>
      <button className="side-privacy" onClick={props.onPrivacy} aria-label="数据与隐私设置">
        <span><LockKeyhole size={17}/></span>
        {!collapsed && <><div>数据与隐私<small>{props.local ? '管理本机记录' : props.persist ? '保存在此浏览器' : '仅保留在此标签页'}</small></div><Settings2 size={16}/></>}
      </button>
      <Modal title={library === 'plans' ? '我的计划' : '搜索对话'} open={Boolean(library)} onCancel={() => setLibrary(null)}
        footer={null} destroyOnHidden centered width={580}>
        <Input autoFocus prefix={<Search size={16}/>} value={search} allowClear placeholder={props.local ? '搜索标题或专家' : '搜索标题、专家或对话内容'}
          onChange={event => setSearch(event.target.value)}/>
        <div className="library-list">
          {matching.map(record => <button key={record.id} onClick={() => select(record)}>
            <span><b>{record.title}</b><small>{record.mode === 'team' ? '健康专家团' : getExpertMeta(record.expertId).name} · {describeHistory(record).caption} · {new Date(record.updatedAt).toLocaleDateString()}</small></span><ChevronRight size={16}/>
          </button>)}
          {!matching.length && <p>{search ? '没有匹配的对话，试试其他关键词。'
            : library === 'plans' ? '有了餐单或运动安排，就能从这里回看。' : '发送第一条消息后，可以在这里找回对话。'}</p>}
        </div>
      </Modal>
    </aside>
  );
}
