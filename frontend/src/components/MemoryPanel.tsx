import { useId, useState } from 'react';
import { Button, Input, Switch } from 'antd';
import { BookmarkPlus, BookOpenCheck, CirclePlus, NotebookPen, Pencil, Trash2 } from 'lucide-react';
import { kinds, scopes, sources, type MemoryController, type MemoryNote, type NoteInput } from '../memory';
import { previousReportRows, reportDraft, rowIssue, REPORT_FIELDS, type ReportField } from '../report';

export function MemoryChoice({memory}:{memory:MemoryController}) {
  const id = useId();
  const {busy,error,page,temporary,write} = memory;
  return <section className="memory-choice" aria-label="长期档案授权">
    <div className="memory-row">
      <label htmlFor={id}><BookOpenCheck size={17}/> 开启长期档案</label>
      <Switch id={id} checked={!!page?.enabled} disabled={!page || busy}
        onChange={enabled=>void write({op:'consent',enabled})}/>
    </div>
    {!page && !error && <p role="status">正在读取设置…</p>}
    <p>开启后，专家会从新的普通对话中整理你本人的情况。单聊和专家团可跨对话参考相关记录，交由当前模型处理。</p>
    {temporary && <p><strong>本次是临时对话，不会读取或更新长期档案。</strong></p>}
    {page && !page.enabled && page.entries.length > 0 &&
      <p>已暂停使用和自动整理。{page.entries.length} 条已有记录保留在本机，可查看或删除。</p>}
    {page?.enabled && <p>记录仅存本机，未加密。可随时更正、删除或关闭。原对话与长期记录分开管理。</p>}
    {error && <p role="alert" className="memory-error">{error} <button onClick={memory.refresh}>重新读取</button></p>}
  </section>;
}

const states = {
  active:'当前参考', today:'仅今天', review:'待核对', previous:'已更新', expired:'已到期', resolved:'已结束',
};
const changes = {new:'',change:'近况变化',correction:'已更正',measurement:'新测量',exception:'今日例外'};
const past = (item:MemoryNote) => ['resolved','expired','previous'].includes(item.state);
const blank:NoteInput = {quote:'',kind:'other',scope:'usual',certainty:'confirmed'};

function EntryEditor({memory, record, measurement, close}:{
  memory:MemoryController; record?:MemoryNote; measurement:boolean; close:()=>void;
}) {
  const today = memory.page!.today;
  const [draft,set] = useState<NoteInput>(()=>record ? {
    kind:record.kind, certainty:record.certainty, quote:record.quote, scope:record.scope,
    observed_on:record.observed_on,
    until:record.scope === 'phase' && record.until && record.until >= today ? record.until : undefined,
    remind_on:record.remind_on && record.remind_on > today ? record.remind_on : undefined,
  } : measurement ? {...blank,kind:'measurement',scope:'measurement',observed_on:today} : blank);
  const [metric,setMetric] = useState({name:'',value:'',unit:''});
  const [report,setReport] = useState(()=>record?.source==='report'
    ? previousReportRows('体检报告（已核对）\n'+record.quote)[0] : undefined);
  const changedElsewhere = !!record && JSON.stringify(record) !==
    JSON.stringify(memory.page?.entries.find(entry=>entry.id===record.id));
  const numeric = measurement && !record;
  const patch = (input:Partial<NoteInput>) => set(previous=>({...previous,...input}));
  const quote = report ? reportDraft([{...report,checked:true}],false).split('\n')[1]
    : numeric ? [metric.name, metric.value, metric.unit].map(value=>value.trim()).filter(Boolean).join(' ') : draft.quote.trim();
  const valid = !changedElsewhere && !!quote && (!numeric || !!(metric.name.trim() && metric.value.trim() && metric.unit.trim()));
  const submit = async () => {
    if (!valid) return;
    const ok = await memory.write({op:'save',key:record?.id,note:{...draft,quote}});
    if (ok) close();
  };
  const header = record ? '更正这条记录' : measurement ? '添加一次测量' : '补充我的情况';
  return <form className="memory-edit" aria-label={header} onSubmit={event=>{event.preventDefault();void submit();}}>
    <h3>{header}</h3>
    {changedElsewhere && <p role="alert">这条记录已在其他页面更新。请取消编辑，核对最新内容后再改。</p>}
    {report ? <>
      <p>这里仅更正长期档案。要重新解读报告或更新就诊要点，请回原对话选择「更正上次报告」。</p>
      <div className="memory-edit-fields">
        {(Object.keys(REPORT_FIELDS) as ReportField[]).map(key=><label key={key}>{REPORT_FIELDS[key].label}
          <input type={key==='date'?'date':'text'} max={key==='date'?today:undefined}
            maxLength={REPORT_FIELDS[key].limit} value={report[key]} autoComplete="off"
            onChange={e=>{
              const value=e.target.value;
              setReport({...report,[key]:value});
              if(key==='date') patch({observed_on:value||undefined});
            }}/>
        </label>)}
      </div>
      {rowIssue(report) && <p role="alert">{rowIssue(report)}</p>}
      {(!report.unit || !report.date) && <p>日期或单位为空，这条记录将标为待核对。</p>}
    </> : numeric ? <>
      <label>测量项目<Input placeholder="例如 血压" maxLength={48} autoFocus value={metric.name}
        onChange={e=>setMetric({...metric,name:e.target.value})}/></label>
      <div className="memory-edit-fields">
        <label>结果<Input placeholder="照原始读数填写" maxLength={48} value={metric.value}
          onChange={e=>setMetric({...metric,value:e.target.value})}/></label>
        <label>单位<Input placeholder="照原件填写" maxLength={32} value={metric.unit}
          onChange={e=>setMetric({...metric,unit:e.target.value})}/></label>
      </div>
      <p>只填你本人的读数。结果或单位记不清时，可以直接用自己的话补充，标为“还不确定”。</p>
    </> : <>
      <label>用自己的话说<Input.TextArea autoFocus rows={3} maxLength={300} value={draft.quote}
        placeholder="例如 周五晚回家和家人一起吃饭，没法单独做菜" onChange={e=>patch({quote:e.target.value})}/></label>
      <div className="memory-edit-fields">
        <label>关于<select value={draft.kind}
          onChange={e=>patch({kind:e.target.value as NoteInput['kind']})}>
          {Object.entries(kinds).map(([key,label])=><option key={key} value={key}>{label}</option>)}
        </select></label>
        <label>适用时间<select value={draft.scope}
          onChange={e=>patch({scope:e.target.value as NoteInput['scope'],until:undefined,observed_on:undefined})}>
          {Object.entries(scopes).map(([key,label])=><option key={key} value={key}>{label}</option>)}
        </select></label>
      </div>
    </>}
    <div className="memory-edit-fields">
      {!report && draft.scope==='measurement' && <label>测量日期（可留空）<input type="date" max={today}
        value={draft.observed_on ?? ''} onChange={e=>patch({observed_on:e.target.value || undefined})}/></label>}
      {draft.scope==='phase' && <label>持续到哪天（可留空）<input type="date" min={today}
        value={draft.until ?? ''} onChange={e=>patch({until:e.target.value || undefined})}/></label>}
      {!numeric && <label>把握程度<select value={draft.certainty}
        onChange={e=>patch({certainty:e.target.value as NoteInput['certainty']})}>
        <option value="confirmed">我能确认</option><option value="uncertain">还不确定</option>
      </select></label>}
      {draft.scope !== 'today' && <label>下次打开时提醒我（可选）<input type="date"
        min={today} value={draft.remind_on ?? ''} onChange={e=>patch({remind_on:e.target.value || undefined})}/></label>}
    </div>
    <p>跟进日期请选明天起一年内的某天，只在产品内提醒一次。{draft.scope === 'phase' && ' 未填结束日期时，按最近七天整理。'}</p>
    <div className="memory-actions">
      <Button onClick={close}>取消</Button>
      <Button type="primary" htmlType="submit" disabled={!valid || !memory.page?.enabled} loading={memory.busy}>
        {record ? '保存更正' : '加入长期档案'}
      </Button>
    </div>
  </form>;
}

export function MemoryPanel({memory,onOpenSource}:{memory:MemoryController;onOpenSource?:(id:string)=>void}) {
  const [editor,setEditor] = useState<'new'|'measurement'|MemoryNote>();
  const [deleting,setDeleting] = useState<MemoryNote>();
  const [search,setSearch] = useState('');
  const {page,busy,write} = memory;
  if (!page) return null;
  const entries = page.entries.filter(entry=>
    [entry.quote,kinds[entry.kind],entry.origin,entry.observed_on].some(text=>text?.includes(search.trim())));
  const current = entries.filter(row=>!past(row));
  const old = entries.filter(past);
  const hidden = new Set(current.filter(note=>note.state === 'today').map(row=>row.exception_of));
  const remove = async (key:string) => {
    if (await write({op:'delete',key})) setDeleting(undefined);
  };
  const list = (records:MemoryNote[]) => <ul className="memory-list">{records.map(note=>(
    <li key={note.id}>
      <div className="memory-item-top">
        <strong>{kinds[note.kind]}</strong>
        <span data-state={note.state}>{hidden.has(note.id) ? '今天另有安排' : states[note.state]}</span>
      </div>
      <p className="memory-quote">{note.quote}</p>
      <p className="memory-detail">{[
        note.observed_on && '测量于 '+note.observed_on,
        note.certainty==='uncertain' ? '本人回忆，尚不确定' : '本人确认',
        note.certainty !== 'uncertain' && !note.corrected_on && changes[note.changed], note.corrected_on && note.corrected_on+' 已更正',
        note.until && !past(note) && note.scope!=='today' && (note.kind==='injury' ? '近况核对期至 ' : '参考至 ')+note.until,
      ].filter(Boolean).join(' · ')}</p>
      <p className="memory-detail">{sources[note.source]} · {note.recorded_on} {note.recorded_at.slice(11,16)} 记录
        {note.source !== 'manual' && !note.conversation && ' · 原对话已删除'}</p>
      {note.origin && note.conversation && onOpenSource ?
        <button className="memory-source" onClick={()=>onOpenSource(note.conversation!)}>查看对话「{note.origin}」</button>
        : note.origin && <p className="memory-detail">来自「{note.origin}」</p>}
      {note.remind_on && <p className="memory-detail">{note.reminded_on ? note.reminded_on+' 已提醒' : '约好 '+note.remind_on+' 再看'}</p>}
      {deleting?.id === note.id && deleting.quote === note.quote ? <>
        <p>删除后，专家不会再跨对话参考这条记录。原消息仍保留在历史里。</p>
        <div className="memory-actions">
          <Button onClick={()=>setDeleting(undefined)}>取消</Button>
          <Button danger disabled={busy} onClick={()=>void remove(note.id)}>确认删除</Button>
        </div>
      </> : <div className="memory-actions">
        {!past(note) && page.enabled && note.remind_on && !note.reminded_on &&
          <Button type="text" disabled={busy} onClick={()=>void write({op:'dismiss',key:note.id})}>取消提醒</Button>}
        {!past(note) && page.enabled &&
          <Button type="text" icon={<Pencil size={14}/>} disabled={busy}
            onClick={()=>{setDeleting(undefined); setEditor(note);}}>更正</Button>}
        <Button type="text" danger icon={<Trash2 size={14}/>} disabled={busy} onClick={()=>setDeleting(note)}>删除</Button>
      </div>}
    </li>
  ))}</ul>;
  return <section className="memory-panel" aria-label="我的长期记录">
    {editor && page.enabled ? <EntryEditor memory={memory} record={typeof editor==='object' ? editor : undefined}
      measurement={editor==='measurement'} close={()=>setEditor(undefined)}/> : <>
      <div className="memory-toolbar">
        <h3>专家了解的我 · {page.entries.filter(row=>!past(row)).length} 条</h3>
        {page.enabled && <div className="memory-actions">
          <Button icon={<CirclePlus size={15}/>} onClick={()=>setEditor('measurement')}>记一次测量</Button>
          <Button type="primary" icon={<BookmarkPlus size={15}/>} onClick={()=>setEditor('new')}>补充情况</Button>
        </div>}
      </div>
      {page.entries.length > 4 && <Input allowClear aria-label="查找长期记录" placeholder="搜索内容、类别或测量日期"
        value={search} onChange={e=>setSearch(e.target.value)}/>}
      {!entries.length && <div className="memory-empty">
        <NotebookPen size={24}/>
        <h3>{search ? '没有找到匹配的记录' : '先聊聊，随时再补充'}</h3>
        {!search && <p>{page.enabled ? '下次聊到你的习惯或近况时，专家会尝试整理到这里。' : '开启后，专家只从新的普通对话中整理你的情况。'}</p>}
      </div>}
      {!!current.length && list(current)}
      {!!old.length && <details className="memory-history" open={!!search || undefined}>
        <summary>过去的情况 · {old.length} 条，已不再使用</summary>{list(old)}
      </details>}
      {!!entries.length && <p>“待核对”只作线索。伤情过了跟进期也不代表已经恢复。要清理原消息，请另行删除对应对话。</p>}
    </>}
  </section>;
}
