import { createContext, useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { BookmarkCheck, CalendarClock, X } from 'lucide-react';
import { ApiError, apiRequest } from './api';
import type { localHistory } from './localHistory';
import { WORKSPACE_KEY, currentOwner } from './memoryIdentity';
import './memory.css';

export const MemorySharingContext = createContext(false);

export const kinds = {
  baseline:'基础资料', goal:'目标', measurement:'测量记录', injury:'伤情与恢复', health:'健康限制',
  medication:'用药情况', allergy:'过敏', avoid:'忌口', preference:'口味偏好', scene:'就餐条件',
  budget:'餐费', sleep:'作息', schedule:'日程', exercise:'运动', other:'生活情况',
};
export const scopes = {usual:'平时如此',today:'仅限今天',phase:'最近一段时间',measurement:'这次测量'};
export const sources = {
  nutritionist:'营养师', risk_auditor:'健康顾问', fitness_schedule:'行动教练',
  team:'专家团', report:'已核对报告', manual:'本人添加',
};
export type NoteInput = {
  kind:keyof typeof kinds;
  quote:string;
  scope:keyof typeof scopes;
  certainty:'confirmed'|'uncertain';
  observed_on?:string;
  until?:string;
  remind_on?:string;
};
export type MemoryNote = NoteInput & {
  id:string; subject:'self'; recorded_at:string; recorded_on:string;
  source:keyof typeof sources;
  origin?:string; conversation?:string; corrected_on?:string; reminded_on?:string;
  state:'active'|'today'|'review'|'previous'|'expired'|'resolved';
  changed:'new'|'change'|'correction'|'measurement'|'exception';
  exception_of?:string;
};
type Page = {enabled:boolean; revision:string; today:string; entries:MemoryNote[]};
type Command = {op:'consent'; enabled:boolean} | {op:'save'; note:NoteInput; key?:string}
  | {op:'delete'|'shown'|'later'|'dismiss'; key:string};
const base = '/api/local/memory';
type Archive = ReturnType<typeof localHistory>;

// 档案只在对应身份的当前页面内使用。不写 localStorage，不经过对话历史同步。
export function useMemory(archive:Archive, local:boolean, temporary:boolean, status:string,
  conversation:string|null, panelOpen:boolean) {
  const supported = useSyncExternalStore(archive.observeCapabilities, archive.supportsMemory);
  const [page,setPage] = useState<Page>();
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState('');
  const [review,setReview] = useState(false);
  const [changed,setChanged] = useState(0);
  const [retiredReminder,setRetiredReminder] = useState(false);
  const previous = useRef<Page | undefined>(undefined);
  const revision = useRef(0);
  const writing = useRef(false);
  const active = !!(local && supported && page?.enabled && !temporary && !error);
  useLayoutEffect(() => {
    archive.useMemory(active);
    return () => archive.useMemory(false);
  },[archive,active]);

  const load = useCallback(async (reportChanges = false) => {
    if (!local || !supported || writing.current) return;
    const sequence = ++revision.current;
    const headers = archive.ownerHeaders();
    try {
      const value = await apiRequest<Page>(base, {headers,cache:'no-store',signal:AbortSignal.timeout(5000)});
      if (sequence !== revision.current || currentOwner() !== headers['X-Vita-Workspace']) return;
      if (reportChanges && value.enabled && previous.current?.enabled) {
        const pending = new Set(value.entries.filter(r=>r.remind_on && !r.reminded_on).map(r=>r.id));
        setRetiredReminder(previous.current.entries.some(r=>r.remind_on && !r.reminded_on && !pending.has(r.id)));
        const known = new Map(previous.current.entries.map(row=>[row.id,row.quote]));
        setChanged(value.entries.filter(row=>known.get(row.id)!==row.quote && row.conversation === conversation).length);
      }
      previous.current = value;
      setPage(value);
      setError('');
    } catch {
      if (sequence === revision.current) {
        setError('没有读到最新档案，本次不会自动使用。');
        setPage(undefined);
      }
    }
  },[archive,local,supported,conversation]);
  useEffect(() => {
    if (!panelOpen) setReview(false);
    if (!conversation || temporary || status === 'running') { setChanged(0); setRetiredReminder(false); }
    if (panelOpen || !temporary && (!page || status !== 'running')) {
      void load(status === 'completed' && !!conversation && !temporary);
    }
    // 忽略旧索引和上个工作区的迟到响应。
    return () => { revision.current++; };
  },[load,panelOpen,status,conversation,temporary]);
  useEffect(() => {
    const refresh = () => { if (!temporary || panelOpen) void load(); };
    const reset = (event:StorageEvent) => {
      if (local && (event.key === WORKSPACE_KEY || event.key === null) && !archive.ownerHeaders()['X-Vita-Workspace']) {
        setPage(undefined);
        setChanged(0);
        archive.useMemory(false);
        window.location.reload();
      }
    };
    window.addEventListener('focus',refresh);
    window.addEventListener('storage',reset);
    return () => {
      window.removeEventListener('focus',refresh);
      window.removeEventListener('storage',reset);
    };
  },[load,local,temporary,panelOpen,archive]);

  const write = useCallback(async (command:Command) => {
    if (!previous.current || writing.current) return false;
    const headers = archive.ownerHeaders();
    const owner = headers['X-Vita-Workspace'];
    if (!owner) return false;
    revision.current++;
    writing.current = true;
    setBusy(true);
    setError('');
    let conflict = false;
    try {
      const next = await apiRequest<Page>(base,{method:'PATCH',headers,cache:'no-store',
        body:JSON.stringify({...command,revision:previous.current.revision}),signal:AbortSignal.timeout(5000)});
      if (owner !== currentOwner()) return false;
      previous.current = next;
      setPage(next);
      setChanged(0);
      return true;
    } catch (e) {
      conflict = e instanceof ApiError && [404,409].includes(e.status);
      if (!conflict) setError(e instanceof ApiError ? e.message : '尚未确认档案是否已更新，请重新读取。');
      return false;
    } finally {
      writing.current = false;
      setBusy(false);
      if (conflict) {
        await load();
        setError('其他页面已更新档案，请核对最新内容。');
      }
    }
  },[archive,load]);

  const clear = useCallback(async () => {
    revision.current++;
    archive.useMemory(false);
    const headers = archive.ownerHeaders();
    try {
      await apiRequest(base,{method:'DELETE',headers,cache:'no-store',signal:AbortSignal.timeout(5000)});
      const next:Page = {revision:'',entries:[],enabled:false,today:previous.current?.today || ''};
      previous.current = next;
      setPage(next);
      setChanged(0);
      setError('');
    } catch (e) {
      setError('未能确认是否清空，请稍后重新读取。');
      throw e;
    }
  },[archive]);

  return supported && local ? {
    page,active,busy,error,temporary,write,clear,changed,review,setReview,retiredReminder,
    refresh:()=>load(), dismiss:()=>{setChanged(0);setRetiredReminder(false);},
  } : undefined;
}
export type MemoryController = NonNullable<ReturnType<typeof useMemory>>;

type NoticeProps = {memory?:MemoryController; welcome:boolean; onReview:()=>void; onDraft:(text:string)=>void};

export function MemoryNotice({memory, welcome, onReview, onDraft}:NoticeProps) {
  const claimed = useRef(false);
  const [offered,setOffered] = useState('');
  const due = memory?.page?.entries.find(row => row.remind_on && row.remind_on <= memory.page!.today
    && !row.reminded_on && !['resolved','previous'].includes(row.state));
  useEffect(()=>{
    if (!welcome || !memory?.active) { setOffered(''); return; }
    if (claimed.current || !due || memory.busy) return;
    // 每次打开至多一条。服务端原子确认，两个标签页同时打开也不会重复提醒。
    claimed.current = true;
    void memory.write({op:'shown',key:due.id}).then(ok=>{ if(ok) setOffered(due.id); });
  },[memory?.active,memory?.busy,welcome,due?.id]);
  if (!memory?.active) return null;
  const note = memory.page?.entries.find(row=>row.id === offered && row.remind_on && row.reminded_on);
  const inspect = () => { memory.setReview(true); memory.dismiss(); onReview(); };
  if (!welcome && (memory.changed || memory.retiredReminder)) return (
    <div className="memory-notice" role="status">
      <BookmarkCheck size={15}/>
      <button onClick={inspect}>{memory.retiredReminder ? '原提醒已取消' : '已整理 '+memory.changed+' 条长期记录'} · 查看或更正</button>
      <button onClick={memory.dismiss} aria-label="收起档案提示"><X size={15}/></button>
    </div>
  );
  if (!note || !welcome) return null;
  const update = async (op:'later'|'dismiss') => {
    if (await memory.write({op,key:note.id})) setOffered('');
  };
  return (
    <div className="memory-notice due" role="status">
      <CalendarClock size={16}/>
      <button onClick={inspect}>上次约好再看{ kinds[note.kind] }，今天有新情况吗？</button>
      <div>
        <button onClick={()=>{setOffered(''); onDraft('我想补充一下'+kinds[note.kind]+'，');}}>现在补充</button>
        <button disabled={memory.busy} onClick={()=>void update('later')}>两天后再说</button>
        <button disabled={memory.busy} onClick={()=>void update('dismiss')}>不用提醒了</button>
      </div>
    </div>
  );
}
