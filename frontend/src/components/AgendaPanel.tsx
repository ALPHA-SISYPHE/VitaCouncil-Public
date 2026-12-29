import { useCallback, useEffect, useRef, useState } from 'react';
import { App, Button, Drawer, Input } from 'antd';
import { CalendarCheck2, CalendarPlus, Download, Plus, RefreshCw, Utensils, Bike } from 'lucide-react';
import { apiRequest } from '../api';
import { agendaIssue, agendaKind, agendaText, agendaUrl, presentEntries,
  type Agenda, type AgendaEntry, type FixedChange } from '../agenda';
import { currentOwner } from '../memoryIdentity';
import { localToday, weekdayOfDate, WEEKDAY_LABELS } from '../utils';
import { slotMinutes } from '../planFacts';
import './AgendaPanel.css';

type Editor = {revision:number; action:FixedChange['action']; entry?:AgendaEntry};
type Props = {
  headers:Record<string,string>;
  onClose:()=>void;
  onDraft?:(text:string)=>void;
  status:string;
};

// 仅用于填表预览。按当前可见安排找到前后最近的空档，最终仍由服务端核对版本和冲突。
function nearbyTimes(occupied:AgendaEntry[], duration:number, today:boolean) {
  const minutes=(time:string)=>Number(time.slice(0,2))*60+Number(time.slice(3));
  const clock=(value:number)=>[Math.floor(value/60),value%60].map(v=>String(v).padStart(2,'0')).join(':');
  const now=new Date();
  let free=today ? now.getHours()*60+now.getMinutes()+1 : 0;
  const times:number[]=[];
  for (const row of occupied) {
    const stop=minutes(row.start_time);
    if (free+duration<=stop) times.push(stop-duration, free);
    free=Math.max(free,minutes(row.end_time));
  }
  if (free+duration<=1439) times.push(free);
  return [...new Set(times)].sort((a,b)=>a-b).map(start=>[clock(start),clock(start+duration)]);
}

function FixedEditor({editor,busy,rows,warning,onChange,onSave,onClose}:{
  rows:AgendaEntry[]; warning:string; onChange:()=>void; editor:Editor; busy:boolean; onSave:(change:FixedChange)=>void; onClose:()=>void;
}) {
  const {entry,action} = editor;
  const [label,setLabel] = useState(entry?.label ?? '');
  const [date,setDate] = useState(entry?.date ?? localToday());
  const [start,setStart] = useState(entry?.start_time ?? '');
  const [end,setEnd] = useState(entry?.end_time ?? '');
  const removing = action==='cancel';
  const duration=slotMinutes(start,end);
  const occupied=rows.filter(row=>row.date===date && row.id!==entry?.id);
  const conflicts=duration && !removing ? occupied.filter(row=>row.start_time<end && row.end_time>start) : [];
  const choices=conflicts.length && duration ? nearbyTimes(occupied,duration,date===localToday()) : [];
  const alternatives=[choices.filter(([from])=>from<start).at(-1),choices.find(([from])=>from>start)].filter(Boolean);
  const valid = removing || !!label.trim() && date>=localToday() && !!duration && !conflicts.length &&
    (!entry || date!==entry.date || start!==entry.start_time || end!==entry.end_time);
  return <form className="agenda-editor" onChange={onChange} onSubmit={event=>{
    event.preventDefault();
    if (!busy && valid) onSave(removing ? {action,id:entry?.id} : {
      action,id:entry?.id,label:label.trim(),date,start_time:start,end_time:end,
    });
  }}>
    <h3>{removing ? '只取消这一次？' : entry ? '只改这一次的时间' : '添加固定事项'}</h3>
    {entry && <p>{entry.date} · {entry.start_time}–{entry.end_time} · {entry.label}</p>}
    {!removing && <>
      {!entry && <label>事项名称<Input autoFocus value={label} maxLength={80} placeholder="例如，项目组会"
        onChange={event=>setLabel(event.target.value)}/></label>}
      <label>日期<input type="date" min={localToday()} value={date} required onChange={event=>setDate(event.target.value)}/></label>
      <div className="agenda-times">
        <label>开始<input type="time" required value={start} onChange={event=>setStart(event.target.value)}/></label>
        <label>结束<input type="time" required value={end} onChange={event=>setEnd(event.target.value)}/></label>
      </div>
      {start && end && start>=end && <p role="alert">结束时间应晚于同一天的开始时间。</p>}
      {!!conflicts.length && <div className="agenda-clash">
        <p role="alert">这个时间与{conflicts.map(row=>row.label+'（'+row.start_time+'–'+row.end_time+'）').join('、')}重叠。原安排未变。</p>
        {alternatives.length ? <>
          <p>可以换到同一天的空档，时长仍为 {duration} 分钟。请留足转场时间，选好后再保存。</p>
          {alternatives.map(option=>option && <Button key={option[0]} htmlType="button" disabled={busy}
            onClick={()=>{onChange();setStart(option[0]);setEnd(option[1]);}}>{option.join('–')}</Button>)}
        </> : <p>当天没有同等时长的空档。可以换一天或缩短时长。</p>}
      </div>}
      {!!occupied.length && <details className="agenda-day">
        <summary>查看当天其他安排 · {occupied.length} 项</summary>
        {occupied.map(row=><p key={row.id}>{row.start_time}–{row.end_time}　{row.label}</p>)}
      </details>}
    </>}
    {warning && <p role="alert">{warning}</p>}
    <div className="agenda-buttons">
      <Button disabled={busy} onClick={onClose}>返回</Button>
      <Button type="primary" danger={removing} htmlType="submit" loading={busy} disabled={!valid}>
        {removing ? '确认取消这一次' : entry ? '保存这次改期' : '添加到工作台'}
      </Button>
    </div>
  </form>;
}

const icons = {meal:Utensils,activity:Bike,fixed:CalendarCheck2};

export function AgendaList({rows,onEdit,onDraft}:{
  rows:AgendaEntry[]; onEdit?:(action:'move'|'cancel',entry:AgendaEntry)=>void; onDraft?:(text:string)=>void;
}) {
  const days = new Map<string,AgendaEntry[]>();
  for (const row of rows) {
    if (!days.has(row.date)) days.set(row.date,[]);
    days.get(row.date)!.push(row);
  }
  return <div className="agenda-list">
    {[...days].map(([date,entries])=><section key={date}>
      <h3>{date===localToday() && <b>今天</b>}{date} · {WEEKDAY_LABELS[weekdayOfDate(date)]}</h3>
      {entries.map(row=>{
        const Icon = icons[row.kind];
        const range = row.start_time+'–'+row.end_time;
        return <article key={row.id} data-kind={row.kind}>
          <Icon size={17}/>
          <div>
            <span className="agenda-range">{range}</span>
            <h4>{row.label}</h4>
            {!row.local && <small>来自共享安排</small>}
            {row.details?.map((line,i)=><p key={i}>{line}</p>)}
            {row.kind==='fixed' && onEdit && <div className="agenda-actions">
              <button onClick={()=>onEdit('move',row)}>改期</button>
              <button onClick={()=>onEdit('cancel',row)}>取消这次</button>
            </div>}
            {row.kind!=='fixed' && onDraft && row.local && <div className="agenda-actions">
              <button onClick={()=>onDraft('其他安排不变。'+date+' '+range+' 的'+agendaKind[row.kind]+'我想调整，')}>在对话中调整</button>
            </div>}
          </div>
        </article>;
      })}
    </section>)}
  </div>;
}

export function AgendaPanel({headers,status,onClose,onDraft}:Props) {
  const {message} = App.useApp();
  const [page,setPage] = useState<Agenda>();
  const [busy,setBusy] = useState(false);
  const [warning,setWarning] = useState('');
  const [editor,setEditor] = useState<Editor>();
  const owner = headers['X-Vita-Workspace'];
  const seq = useRef(0);
  const writing = useRef(false);
  const load = useCallback(async () => {
    if (writing.current || !owner || currentOwner()!==owner) return;
    const request = ++seq.current;
    try {
      const value = await apiRequest<Agenda>(agendaUrl,{headers,cache:'no-store',signal:AbortSignal.timeout(7000)});
      if (request!==seq.current || currentOwner()!==owner) return;
      setPage(value);
      setWarning('');
      return value;
    } catch {
      if (request!==seq.current) return;
      setPage(undefined);
      setWarning('还没读到最新安排，请稍后刷新。');
    }
  },[headers,owner]);
  useEffect(()=>{
    const refresh = () => { void load(); };
    refresh();
    window.addEventListener('focus',refresh);
    return ()=>{ window.removeEventListener('focus',refresh); };
  },[load,status]);
  useEffect(()=>()=>{seq.current++;},[]);
  useEffect(()=>{
    if (editor && page && editor.revision!==page.revision) {
      setEditor(undefined);
      setWarning('安排已经更新。请在新列表里选择需要修改的那一次。');
    }
  },[editor,page]);

  const save = async (command:FixedChange) => {
    if (!page || writing.current || currentOwner()!==owner || editor?.revision!==page.revision) return;
    const request = ++seq.current;
    writing.current = true;
    setBusy(true);
    try {
      const value = await apiRequest<Agenda>(agendaUrl+'/fixed', {
        headers,method:'POST',signal:AbortSignal.timeout(8000),
        body:JSON.stringify({revision:page.revision,changes:[command]}),
      });
      if (request!==seq.current || currentOwner()!==owner) return;
      setPage(value);
      setEditor(undefined);
      setWarning('');
      message.success(command.action==='cancel' ? '已取消这一次' : command.action==='move' ? '已更新这一次' : '已添加到工作台');
    } catch (error) {
      if (request!==seq.current || currentOwner()!==owner) return;
      writing.current = false;
      const latest=await load();
      if (latest) setWarning(agendaIssue(error));
    } finally {
      writing.current = false;
      setBusy(false);
    }
  };
  const rows = presentEntries(page?.entries ?? []);
  const download = async (ext:'txt'|'ics') => {
    if (busy || !page) return;
    setBusy(true);
    try {
      const calendar = ext==='ics' ? await import('../calendar') : undefined;
      const fresh = await load();
      if (!fresh) return;
      if (fresh.revision!==page.revision) {
        setWarning('安排有更新，请确认后再导出。');
        return;
      }
      const entries=presentEntries(fresh.entries);
      const value = calendar ? calendar.agendaCalendar(entries) : agendaText(entries);
      if (!value) { setWarning('当前没有可导出的有效安排。'); return; }
      const url=URL.createObjectURL(new Blob([value],{type:(calendar?'text/calendar':'text/plain')+';charset=utf-8'}));
      const anchor=document.createElement('a');
      anchor.href=url;
      anchor.download='VitaCouncil-'+localToday()+'.'+ext;
      anchor.click();
      window.setTimeout(()=>URL.revokeObjectURL(url),1000);
    } catch { setWarning('暂时无法导出，请刷新后重试。'); }
    finally { setBusy(false); }
  };
  return <Drawer open onClose={onClose} title="安排工作台" size="min(100vw, 480px)"
    extra={<Button size="small" type="text" disabled={busy} icon={<RefreshCw size={15}/>} onClick={()=>void load()}>刷新</Button>}>
    <div className="agenda-panel">
      {warning && (!editor || !page) && <p className="agenda-alert" role="alert">{warning}</p>}
      {!page && !warning && <p role="status">正在读取当前安排…</p>}
      {page && (editor && editor.revision===page.revision
        ? <FixedEditor editor={editor} rows={rows} warning={warning} onChange={()=>setWarning('')} busy={busy} onSave={change=>void save(change)} onClose={()=>{setEditor(undefined);setWarning('');}}/>
        : <>
          <div className="agenda-bar"><h3>已生效安排</h3>
            <Button icon={<Plus size={15}/>} disabled={busy} onClick={()=>setEditor({action:'add',revision:page.revision})}>添加固定事项</Button>
          </div>
          <p>{page.enabled ? '本机普通对话共用这些安排，临时对话除外。' : '按原有隐私设置，安排仅在这里可见。'}</p>
          {rows.length ? <>
            <div className="agenda-download">
              <Button disabled={busy} size="small" icon={<Download size={14}/>} onClick={()=>void download('txt')}>下载文字</Button>
              <Button disabled={busy} size="small" icon={<CalendarPlus size={14}/>} onClick={()=>void download('ics')}>下载日历</Button>
              <p>仅导出今天起已生效的安排。文字含细节，日历只含时间与通用标题。</p>
            </div>
            <AgendaList rows={rows} onEdit={(action,entry)=>setEditor({entry,action,revision:page.revision})}
              onDraft={onDraft}/>
          </> : <p className="agenda-empty">今天起还没有生效的安排。</p>}
        </>)}
    </div>
  </Drawer>;
}
