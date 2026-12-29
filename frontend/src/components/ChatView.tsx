import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Dropdown, Tooltip } from 'antd';
import { Check, ListFilter, MessagesSquare, Pause } from 'lucide-react';
import { Citation, GroupStatement, MentionText, ReplyButton, SynthesisLinks, useGroupJump } from './GroupThread';
import { calculationPreview, calculationReading, retryCalculationDraft, cancelledByChange, displayAuthor, draftFor, draftReference, laterState, originKey, originOf, pausedOrigins,
  pendingRiskOpinion, publicReference, referenceCard, referenceOf, repeatsCalculation, resolvedMeal, reviewedOrigins, turnNumbers } from '../group';
import { publicOpinion, publicRows, referenceMeals, usesPublication } from '../groupPublication';
import type { GroupDraft } from '../types';
import type { ReactNode } from 'react';
import { currentReportText, REPORT_MEMORY } from '../report';
import { activityPrompt, pastPlan } from '../planSummary';
import { planGuard } from '../planFacts';
import { ErrorBoundary } from 'react-error-boundary';
import { Bubble, ThoughtChain } from '@ant-design/x';
import { AlertTriangle, ArrowDown, ArrowUpRight, BookOpen, CalendarDays, ChevronDown, ChevronRight, ClipboardCheck, Copy,
  LoaderCircle, MessageCirclePlus, PanelRightClose, PanelRightOpen, RefreshCw, ShieldAlert } from 'lucide-react';
import type { ChatMessage, ServiceOffer, ClarificationRequest, DispatchEvent, ExpertId, ProfileDraft, SessionStatus, DrawerTab } from '../types';
import { getExpertMeta, teamName } from '../constants';
import { ExpertAvatar } from './ExpertAvatar';
import { Composer, focusComposer } from './Composer';
import type { ProfileSummaryTag } from '../utils';
import { formatDateLabel, localToday, makeTitle, weekdayOfDate, WEEKDAY_LABELS } from '../utils';
import { actionText, assignedTask, auditOf, conversationStatus, incompleteSummaryNote, intakeReceipt, summaryFailed, isAlertSummary, readableStep, type Delivery } from '../delivery';
import { expertProgress, teamProgress, waitDisplay, watchProgress, type Progress } from '../turnProgress';

// ChatView is already loaded on demand. Mount formatted text with the transcript
// so jumping to a long reply never exposes raw Markdown or its temporary height.
import Answer from './Answer';
import { AgendaList } from './AgendaPanel';
import { presentEntries, type AgendaEntry } from '../agenda';

const awayFromEnd = (box:HTMLElement) => box.scrollHeight-box.scrollTop-box.clientHeight>=45;

// 从末尾打开群聊时，上一位专家的否定语或署名可能恰好被顶栏遮住。
// 只在本轮结论仍能读完时，把起点移到相邻的完整段落。用户主动滚动不参与对齐。
function groupReadingTop(anchor:Element,box:HTMLElement) {
  const end=Math.max(0,box.scrollHeight-box.clientHeight);
  const base=box.getBoundingClientRect().top-box.scrollTop;
  const top=anchor.getBoundingClientRect().top;
  const turn=anchor.closest('.group-turn');
  const limit=turn && anchor.matches('.entry-summary') &&
    turn.querySelector('.risk-check .risk-limit')?.closest('.risk-check')?.getBoundingClientRect();
  const start=limit && limit.height && limit.bottom<=top && top-limit.bottom<=32 ? limit.top : top;
  const position=Math.max(0,Math.min(end,start-base-16));
  if (!turn || position!==end || !end || !anchor.matches('.entry-summary')) return position;
  const cutoff=base+position;
  const text=anchor.querySelector('.markdown')?.getBoundingClientRect();
  if (!text?.height) return position;
  const spare=Math.min(96,box.clientHeight/6,cutoff+box.clientHeight-text.bottom-12);
  if (spare<=0) return position;
  for (const speaker of turn.querySelectorAll('.group-statement')) {
    const region=speaker.getBoundingClientRect();
    if (region.top>=cutoff || region.bottom<=cutoff) continue;
    const candidates=[speaker,...speaker.querySelectorAll('.group-prose :is(p,li),.group-quote')];
    for (const node of candidates) {
      const rect=node.getBoundingClientRect();
      const shift=cutoff-rect.top+6;
      if (rect.height && rect.top<cutoff && rect.bottom>cutoff && shift<=spare) {
        return Math.max(0,position-shift);
      }
    }
  }
  return position;
}

interface ChatViewProps {
  onAgenda?:()=>void;
  temporaryEntries?:AgendaEntry[];
  reply?:GroupDraft;
  onReplyChange?:(draft?:GroupDraft)=>void;
  local?:boolean;
  temporary?:boolean;
  stopping?:boolean;
  headers?:Record<string,string>;
  title: string;
  turnId?: string;
  messages: ChatMessage[];
  dispatchLogs: DispatchEvent[];
  status: SessionStatus;
  pendingClarification: ClarificationRequest | null;
  draft: string;
  workMode: 'expert' | 'team';
  chatMode: 'dynamic' | 'round_robin';
  selectedExpert: ExpertId;
  profileDraft: ProfileDraft;
  starting: boolean;
  drawerOpen: boolean;
  hasArtifacts: boolean;
  showingPrevious: boolean;
  priorPlan?: {open:boolean; toggle:()=>void};
  sessionId: string | null;
  connectionIssue: string | null;
  onRetrySync: () => void;
  onPauseSync: () => void;
  onDraftChange: (value: string) => void;
  onSubmit: (value: string, restartHere?:boolean, offerId?:string) => void;
  onOpenProfile: () => void;
  onClearTag: (key: ProfileSummaryTag['key']) => void;
  onClearProfile: () => void;
  onChatModeChange: (mode: 'dynamic' | 'round_robin') => void;
  onSkipClarify: () => Promise<void>;
  onNew: () => void;
  onToggleDrawer: () => void;
  delivery: Delivery;
  previous?: Delivery;
  expired: boolean;
  retryAttached: boolean;
  onDetachRetry: () => void;
  onStop: () => void;
  onSuggestion: (text: string) => void;
  onOpenDrawer: (tab?:DrawerTab) => void;
  onReviewTurn?: (sid:string) => Promise<void>;
}


function Steps({logs}: {logs:DispatchEvent[]}) {
  const [open,setOpen] = useState(false);
  if (!logs.some(log => log.target_expert || log.action === 'QUARANTINE_AND_REFOCUS')) return null;
  return <details className="step-summary" open={open} onToggle={event=>setOpen(event.currentTarget.open)}>
    <summary><ClipboardCheck size={15}/>处理过程 · {logs.length} 步<ChevronRight size={14}/></summary>
    {open && <ThoughtChain line="dashed" items={logs.map(log => ({
      key: String(log.step_index),
      title:actionText(log),
      description: assignedTask(log) || (log.reason ? readableStep(log.reason) : undefined),
    }))}/>}
  </details>;
}

function LiveProgress({name, logs, started, expert, turnId, pauseSync, headers, stop, writing, resumed, queued, applied, modern}: {
  modern?:boolean;
  resumed?: boolean;
  queued?:boolean;
  applied?:boolean;
  writing?:boolean;
  headers?:Record<string,string>;stop?:()=>void;
  name:string;logs:DispatchEvent[];started:number;expert?:ExpertId;turnId?:string;pauseSync?:()=>void;
}) {
  const [progress, setProgress] = useState<Progress>();
  const stage = expert ? 0 : logs.at(-1)?.step_index;
  useEffect(() => {
    setProgress(undefined);
    if (turnId) return watchProgress(expert ?? 'team', turnId, setProgress, headers);
  }, [expert,turnId,stage,headers]);
  const [now,setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()),1000);
    return () => clearInterval(timer);
  },[]);
  const elapsed = Math.max(0, Math.floor((now-started)/1000));
  const step = logs.at(-1);
  const note = expert ? expertProgress(name,progress) : teamProgress(step,progress,resumed,modern);
  const task = !expert && !writing && !step?.outcome && assignedTask(step);
  const specialist = task && step?.target_expert &&
    (modern ? teamName(step.target_expert) : getExpertMeta(step.target_expert).name);
  const doing = specialist && step.review_only ? '后台复核 · '+specialist
    : specialist && step.action === 'INVOKE_EXPERT' ? '已邀请'+specialist : note.label;
  const { duration, hint } = waitDisplay(elapsed, expert ? 'expert' : pauseSync ? 'team' : 'connecting');
  return <div className="live-progress">
    <LoaderCircle size={16} className="spin"/>
    <span role="status">{queued ? '等待核对新条件' : writing ? 'VitaCouncil 正在整理答复' : doing}</span>
    <span className="elapsed">{resumed ? '补充后' : '本轮'} {duration}</span>
    {pauseSync && <button className="pause-sync" onClick={pauseSync} title="暂停接收进度，专家团仍会在后台处理">
      <Pause size={13}/>暂停接收</button>}
    {stop && <button className="stop-round" onClick={stop}>停止本轮</button>}
    {applied && <small className="live-task">新条件已纳入本轮核对，结果还在确认。</small>}
    {task && <small className="live-task">{task}</small>}
    {!writing && note.detail && <small>{note.detail}</small>}
    {hint && <small>{hint}</small>}
  </div>;
}

function ReplyBody({content, discussion=false}:{content:string;discussion?:boolean}) {
  // This delimiter is emitted by the nutrition tool. Never shorten a model
  // paragraph or bury a safety warning based on a keyword.
  const delimiter = '\n\n> **餐单核对记录**\n>\n';
  const split = discussion ? content.indexOf(delimiter) : -1;
  if (split <= 0) return <Answer content={content}/>;
  return <>
    <Answer content={content.slice(0,split)}/>
    <details className="calculation-receipt"><summary>查看餐单核对记录</summary>
      <Answer content={content.slice(split + delimiter.length)}/>
    </details>
  </>;
}

function GroupBody({content}:{content:string}) {
  return <ErrorBoundary fallback={<span className="plain-answer">{content}</span>}>
    <ReplyBody content={content} discussion/>
  </ErrorBoundary>;
}

const Response = memo(function Response({entry, current, onSource, team=false, onReview, discussion, task, pastActivity, checkingActivity, action, contributions, controls, calculation, full}: {
  calculation?:ChatMessage;
  full?:boolean;
  action?:ReactNode;
  controls?:ReactNode;
  contributions?:ReactNode;
  team?:boolean;
  pastActivity?:boolean;
  checkingActivity?:boolean;
  discussion?:boolean;
  task?:string;
  onReview?:()=>void;
  entry:ChatMessage; current:boolean; onSource:()=>void;
}) {
  const {message} = AntdApp.useApp();
  const copy = async () => {
    try { await navigator.clipboard.writeText(entry.content); message.success('已复制回复'); }
    catch { message.warning('无法访问剪贴板，请手动选择文字'); }
  };
  const meta = getExpertMeta(entry.expertId);
  const source = team && entry.replySource;
  const fallback = source === 'checked_summary';
  const safety = source === 'safety';
  const clipboard=!checkingActivity && <Tooltip title="复制回复"><button className="icon-only" aria-label="复制回复" onClick={copy}><Copy size={14}/></button></Tooltip>;
  const actions=<div className="response-actions">
    {!controls && clipboard}
    {current && !discussion && (!calculation || full) && <button onClick={onSource}><BookOpen size={14}/>本轮依据</button>}
    {!current && onReview && <button className="review-turn" onClick={onReview}><BookOpen size={14}/>回看这轮工作台</button>}
    {controls}
    {controls ? <span className="response-utilities">{action}{clipboard}</span> : action}
  </div>;
  if (fallback || safety || team && source!=='team_model' && source!=='coordinator') {
    const incomplete=fallback && summaryFailed(entry.content);
    const raw=incomplete ? entry.content.split(/\r?\n\r?\n/).filter(p=>p.trim()!==incompleteSummaryNote)
      .join('\n\n') : entry.content;
    const reading=incomplete && calculation ? calculationReading(calculation,raw,full) : undefined;
    const content=reading ?? (incomplete ? raw.replace(/^\*\*日程工具核对结果\*\*\n\n/,'**日程核算**\n\n') : raw);
    return <aside role={safety ? 'alert':'note'} className={'team-result'+(safety ? ' safety' : '')}>
      {safety && <strong><ShieldAlert size={16}/>安全提醒</strong>}
      {incomplete && <strong>团队汇总未完成{reading!==undefined ? '，已保留日程核算' : content.trim() && '，以下是已核对的结果'}</strong>}
      {pastActivity && <p className="past-activity">过往答复 · 后续有安全提醒，这里的运动建议已暂停，请勿沿用。</p>}
      {checkingActivity && <p className="past-activity">上轮记录 · 正在核对新消息，请先别照旧运动。</p>}
      {content.trim() && <div className="markdown"><GroupBody content={content}/></div>}
      {actions}
    </aside>;
  }
  const title = team ? 'VitaCouncil' : discussion ? teamName(meta.id) : meta.name;
  return <Bubble className="expert-bubble" variant="borderless" content={entry.content}
    avatar={team ? <img className="answer-brand" src="/static/vitacouncil.jpg" alt=""/> : <ExpertAvatar expertId={meta.id} size={32} muted ring={false}/>}
    header={<><div className="answer-byline">
      <div className="answer-heading">{title}{entry.revised && <small>{discussion ? '修订意见' : '继续回复'}</small>}</div>
    </div>
      {pastActivity && <p className="past-activity">过往答复 · 后续有安全提醒，这里的运动建议已暂停，请勿沿用。</p>}
      {checkingActivity && <p className="past-activity">上轮记录 · 正在核对新消息，请先别照旧运动。</p>}
      {task && <div className="assigned-task">{task}</div>}</>}
    contentRender={content => <div className="markdown">
      <ErrorBoundary fallback={<span className="plain-answer">{String(content)}</span>}>
        <ReplyBody content={String(content)} discussion={entry.expertId === 'nutritionist' || discussion}/>
      </ErrorBoundary></div>}
    footer={<>{actions}{contributions}</>}/>;
});

type QuickReplyActions = {
  send:(value:string)=>void; skip:()=>void; disabled:boolean; consult?:boolean;
};

function OtherReplies({send, skip, disabled, consult, hasChoices=true}:QuickReplyActions & {hasChoices?:boolean}) {
  return <>
    <button disabled={disabled} onClick={focusComposer}>{hasChoices ? '我自己说' : '在下方输入'}</button>
    {consult && <button disabled={disabled}
      onClick={()=>send('请先按一般情况给我安全参考，仅作咨询，不要制定、修改或执行计划。')}>
      按一般情况参考（不改计划）
    </button>}
    <button className="not-now" disabled={disabled} onClick={skip}>稍后再说</button>
  </>;
}

function PeriodPicker(actions:QuickReplyActions) {
  const {send:onChoose,disabled}=actions;
  const [custom, setCustom] = useState(false);
  const [days,setDays] = useState('');
  const valid = /^\d+$/.test(days) && Number(days) >= 1 && Number(days) <= 366;
  return <div className="period-picker" role="group" aria-label="选择排餐周期">
    {['一天','一周','一个月','三个月'].map(value => <button key={value} disabled={disabled}
      onClick={() => onChoose('请安排未来'+value+'的餐单。')}>{value}</button>)}
    <button disabled={disabled} aria-expanded={custom} onClick={() => setCustom(v => !v)}>自定义</button>
    {custom && <form onSubmit={event=>{ event.preventDefault(); if (!disabled && valid) onChoose('请安排未来'+Number(days)+'天的餐单。'); }}>
      <input autoFocus disabled={disabled} type="number" inputMode="numeric" aria-label="排餐天数" min={1} max={366}
        placeholder="1–366" value={days} onChange={e=>setDays(e.target.value)}/> 天
      <button type="submit" disabled={disabled || !valid}>开始排餐</button><span>也可以直接输入日期和餐次</span>
    </form>}
    <div className="quick-actions"><OtherReplies {...actions}/></div>
  </div>;
}

function turnsOf(rows:ChatMessage[]) {
  const groups:ChatMessage[][] = [];
  for (const row of rows) {
    if (row.role === 'user' || !groups.length) groups.push([]);
    groups[groups.length-1].push(row);
  }
  return groups;
}

function beforeExerciseStop(turns:ChatMessage[][], current:Delivery['activityContext']) {
  const earlier = new Set<string>();
  let stopped = current === 'stopped';
  for (let i=turns.length-2; i>=0; i--) {
    const rows = turns[i];
    if (rows.some(row => row.role === 'system' && row.id.startsWith('context-'))) stopped = false;
    if (rows[0].activityContext === 'stopped') stopped = true;
    else if (stopped) earlier.add(rows[0].id);
  }
  return earlier;
}

function Question({entry,mention,citation}:{entry:ChatMessage;mention?:boolean;citation?:ReactNode}) {
  const report = /^体检报告（(?:已核对|更正|撤回)）/m.exec(entry.content);
  return <>
    {entry.replyTo && <p className="clarified-question"><span>刚才的问题</span>{entry.replyTo}</p>}
    <Bubble placement="end" content={entry.content} className="user-bubble"
    contentRender={content => <div>
      {entry.role === 'condition' && !entry.replyTo && <small>补充信息</small>}
      {report
        ? <div>{entry.content.slice(0,report.index).trim()}
          <details className="question-report">
            <summary>{report[0]} · 查看原文</summary>
            {String(content).slice(report.index)}
          </details></div>
        : <span>{mention ? <MentionText text={String(content)}/> : String(content)}</span>}
    </div>}/>
    {citation}
  </>;
}

// The role can be invited again after a change. Match the specific output,
// never the first or latest dispatch to the same person.
function taskFor(logs:DispatchEvent[], entry:ChatMessage) {
  return entry.artifactId ? assignedTask(logs.find(log => log.target_expert === entry.expertId
    && log.result_artifact_id === entry.artifactId && assignedTask(log))) : '';
}

// Only people who actually spoke are shown in the avatar stack. A request
// to review is separate from an event confirming a background check.
function Discussion({logs, rows, reviews, adjustments, beforeChange, interrupted, current, onSource, pastActivity}:{
  beforeChange:Set<string>; interrupted:boolean; adjustments:Delivery['coordination']; pastActivity:boolean;
  logs:DispatchEvent[]; rows:ChatMessage[]; reviews:ChatMessage[]; current:boolean; onSource:()=>void;
}) {
  const [open,setOpen] = useState(false);
  const people = [...new Set(rows.map(e => e.expertId!))];
  // 冲突的提出者可以参与协作，旧版发言和头像仍不恢复。已标明的复核只展示一次。
  const contributors = new Set(people);
  for (const change of adjustments) {
    if (change.raisedBy !== 'engine') contributors.add(change.raisedBy);
    contributors.add(change.changedBy);
  }
  const names = [...contributors].map(teamName);
  const otherReviews = reviews.filter(entry => !adjustments.some(change =>
    change.review && change.review.artifactId === entry.artifactId && change.review.expertId === entry.expertId));
  if (!rows.length && !reviews.length && !adjustments.length && !logs.some(log => log.target_expert)) return null;
  return <details className="discussion" open={open} onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>{people.length ? <span className="participants">{people.map(id =>
      <ExpertAvatar key={id} expertId={id} size={23} muted ring={false}/>)}</span> : <ClipboardCheck size={16}/>}
      <span>
        <span>{names.length > 1 ? names.join('、')+' · 协作记录' :
          adjustments.length ? names[0]+' · 餐时调整' : names.length ? names[0]+' · 专业意见' :
            reviews.length ? '后台复核' : '查看处理过程'}</span>
        {!!otherReviews.length && !!names.length && <span className="review-tag">另有后台复核</span>}
      </span>
      <ChevronRight size={15}/></summary>
    {open && <div className="discussion-body">
      {!!adjustments.length && <section className="review-tasks meal-adjustments" aria-label="餐时调整记录">
        {adjustments.map(change => <div key={change.id}>
          <h4><CalendarDays size={15}/>{formatDateLabel(change.date)}（{WEEKDAY_LABELS[weekdayOfDate(change.date)]}）{change.label}</h4>
          <p>{change.raisedBy === 'engine' ? '系统' : teamName(change.raisedBy)}发现原餐时与日程冲突，
            {teamName(change.changedBy)}将餐时从 <span>{change.from}</span> 调整到 <span>{change.to}</span>。</p>
          {change.review && <p>{teamName(change.review.expertId)}随后按新餐单复核了活动安排{change.review.automated && '（程序复核）'}。</p>}
        </div>)}
      </section>}
      {!!rows.length && <p className="history-note">{interrupted
        ? '本轮未完成，以下意见仅供回看，请勿照此执行。'
        : pastActivity ? '以下是当时的讨论，运动建议仅供回看。'
        : '按发言顺序查看。实际安排以本轮答复和工作台为准。'}</p>}
      {rows.map(entry => beforeChange.has(entry.id)
        ? <details key={entry.id} className="prior-opinion">
            <summary>补充前的{teamName(entry.expertId!)}意见 · 仅供回看</summary>
            {!interrupted && !pastActivity && <p>后续条件有变化，请以本轮最终答复和工作台为准。</p>}
            <Response entry={entry} current={false} onSource={onSource} discussion task={taskFor(logs,entry)}/>
          </details>
        : <div key={entry.id} className="entry entry-expert">
            <Response entry={entry} current={current} onSource={onSource} discussion task={taskFor(logs,entry)}/>
          </div>)}
      {!!otherReviews.length && <section className="review-tasks" aria-label="后台复核记录">
        <h4><ClipboardCheck size={15}/>后台复核</h4>
        {otherReviews.map(entry => <p key={entry.id}>
          <b>{teamName(entry.expertId!)}{beforeChange.has(entry.id) && '（补充前）'}</b>
          {taskFor(logs,entry) || getExpertMeta(entry.expertId).role+'，未另作发言'}
        </p>)}
      </section>}
      {!!logs.length && <Steps logs={logs}/>}
    </div>}
  </details>;
}

function LiveStatement({entry}:{entry:ChatMessage}) {
  return <div className="live-statement">
    <div><ExpertAvatar expertId={entry.expertId!} size={27} muted ring={false}/>
      <b>{teamName(entry.expertId!)}</b><small>{entry.revised ? '修订意见' : '专业意见'}</small></div>
    <div className="markdown"><GroupBody content={entry.content}/></div>
  </div>;
}

function EasyQuestion({title, reason, choices, spoken, author, help, decline, uncertain, ...actions}:QuickReplyActions & {
  author?: ExpertId; help?:string; decline?:string; uncertain?:boolean;
  title:string; reason:string; choices?:string[]; spoken?:boolean;
}) {
  return <div className="quick-question clarification-card" role="group" aria-label={title}>
    {author && <div className="quick-author"><ExpertAvatar expertId={author} size={23} ring={false}/>{teamName(author)}</div>}
    {help && <div className="quick-help">{help}</div>}
    {!spoken && <div><strong>{title}</strong>{reason && <p>{reason}</p>}</div>}
    <div className="quick-actions">
      {choices?.map(option=><button key={option} disabled={actions.disabled} onClick={()=>actions.send(option)}>{option}</button>)}
      {uncertain && !choices?.includes('不确定') && <button disabled={actions.disabled}
        onClick={()=>actions.send('不确定')}>不确定</button>}
      {decline ? <>
        <button onClick={focusComposer}>我自己说</button>
        <button className="not-now" disabled={actions.disabled} onClick={()=>actions.send(decline)}>{decline}</button>
      </> : <OtherReplies {...actions} hasChoices={!!choices?.length}/>}
    </div>
  </div>;
}

export function ChatView(props: ChatViewProps) {
  const { title,messages,dispatchLogs,status,pendingClarification,draft,workMode,selectedExpert,starting,
    drawerOpen,hasArtifacts,showingPrevious,sessionId,connectionIssue,delivery:result,expired } = props;
  const sessionReady = Boolean(sessionId);
  const [restartHere, setRestartHere] = useState(false);
  const [dismissed, setDismissed] = useState<string>();
  useEffect(() => { if (!expired) setRestartHere(false); },[expired]);
  const scroll = useRef<HTMLDivElement>(null);
  const [away,setAway] = useState(false);
  const follow = useRef(true);
  const manualScrollUntil = useRef(0);
  const origins = useGroupJump(scroll,follow);
  const [expanded,setExpanded]=useState<Set<string>>(()=>new Set());
  const latestId = messages.at(-1)?.id;
  const lastQuestion = useRef<string | undefined>(undefined);
  const lastSubmission = useRef<string | undefined>(undefined);
  const reading = useRef<HTMLDivElement>(null);
  const isWaiting = status === 'waiting_clarification';
  const running = status === 'running';
  const team = workMode === 'team';
  const inGroup=team && props.chatMode==='dynamic';
  const actor = team ? props.chatMode === 'dynamic' ? 'VitaCouncil' : '专家团' : getExpertMeta(selectedExpert).name;
  const latestIndex = messages.map(item => item.role).lastIndexOf('user');
  const lastUser = messages[latestIndex];
  const latestChange = messages.slice(latestIndex+1).filter(m=>m.role==='condition').at(-1);
  // 旧存档和流式更新可能同时带有未审查的事件正文。整个阅读视图（含引用、复制和收口）
  // 必须使用同一份公开内容。正在切换的快照不得借上一轮的同名产物恢复发言。
  const turns = turnsOf(messages).map((rows,index,all)=>{
    const latest=index===all.length-1,question=rows[0];
    const thread=latest ? result.thread ?? question.thread : question.thread;
    if (!inGroup || !thread || !usesPublication(thread)) return rows;
    const sid=latest ? sessionId : question.turnSessionId;
    const current=!latest || !!result.thread && (!result.snapshotId || result.snapshotId===sid);
    const checked=latest && result.superseded.length ? rows.map(row=>
      row.artifactId && result.superseded.includes(row.artifactId) ? {...row,superseded:true} : row) : rows;
    const [first,...rest]=publicRows(checked,thread,current ? sid : undefined);
    const closing=latest && current && status==='completed' && result.plan ? {
      summary:result.plan.summary_markdown,replySource:result.plan.reply_source,
    } : undefined;
    return [{...first,...closing,thread,turnSessionId:sid ?? undefined},...rest];
  });
  const roundOf=turnNumbers(turns,sessionId);
  const beforeStop = beforeExerciseStop(turns,result.activityContext);
  const stoppedLinks = pausedOrigins(turns,beforeStop,{sid:sessionId,thread:result.thread,
    reviewBeforeChange:running && (result.recheckingSafety || result.pendingChanges.length>0),
    stopped:result.activityContext==='stopped' || result.safetyFirst});
  const previousReport = currentReportText(messages.filter(m => m.role === 'user' || m.role === 'condition').map(m => m.content));
  const questions = messages.filter(item => item.role === 'user');
  const outOfDate = pastPlan(result);
  const reviewed = reviewedOrigins(turns, !outOfDate && !result.safetyFirst && status==='completed'
    ? result.thread ?? undefined : undefined);
  const jumpTo = (id:string) => {
    const target = [...(scroll.current?.querySelectorAll<HTMLElement>('[data-message]') ?? [])]
      .find(element => element.dataset.message === id);
    if (!target) return;
    follow.current = false;
    target.scrollIntoView({block:'start',behavior:'instant'});
    target.focus({preventScroll:true});
  };
  const atEnd = () => {
    if (scroll.current) scroll.current.scrollTop = scroll.current.scrollHeight;
    manualScrollUntil.current=0;
    follow.current = true;
    setAway(false);
  };
  useLayoutEffect(() => {
    const box = scroll.current;
    const container = box?.firstElementChild;
    if (!box || !container) return;
    const latest = messages.at(-1);
    // 同一条补充由排队变为已生效时会补写服务端字段，不属于用户再次发送。
    const newQuestion = lastQuestion.current !== lastUser?.id ||
      (latestChange?.submittedHere && latestChange.id !== lastSubmission.current);
    if (latestChange?.submittedHere) lastSubmission.current = latestChange.id;
    lastQuestion.current = lastUser?.id;
    if (newQuestion) {
      origins.clear();
      manualScrollUntil.current=0;
      follow.current = true;
    }
    const align = () => {
      // The transcript can grow while the reader stays still. Its position
      // belongs to the reader, but the latest-message affordance must refresh.
      if (!follow.current) { setAway(awayFromEnd(box)); return; }
      const anchor = isWaiting ? container.querySelector('.clarification-card') :
        status === 'completed' || latest?.role === 'expert' ? reading.current : null;
      if (!anchor) { atEnd(); return; }
      box.scrollTop = groupReadingTop(anchor,box);
      // 展示长消息的开头是自动定位。只有读者主动回看，才应停止跟随下一条消息。
      setAway(awayFromEnd(box));
    };
    align();
    const observer = new ResizeObserver(align);
    observer.observe(container);
    observer.observe(box);
    return () => observer.disconnect();
  }, [messages,dispatchLogs.length,status,pendingClarification,lastUser?.id,isWaiting,latestId]);
  const safetyNotice = result.safetyFirst && !expired && (status === 'completed' || result.unvoicedAlerts.length > 0);
  const mealsWhileStopped = safetyNotice && result.independentMeals && planGuard(result).mealsOnly;
  const latestRows=turns.at(-1) ?? [];
  const helpSpoken=!!pendingClarification?.help && latestRows.some(row=>row.role==='expert' &&
    !row.superseded && !row.reviewOnly && row.content.trim()===pendingClarification.help!.trim());
  const receipt=result.stopCheck;
  const stopCheck=running && !safetyNotice && sessionId===result.snapshotId && !showingPrevious &&
    !expired && !result.pendingChanges.length && receipt &&
    latestRows.slice(latestRows.map(m=>m.role).lastIndexOf('condition')+1).some(row=>row.role==='expert' &&
      row.artifactId===receipt.id && !row.superseded && row.content===receipt.advice)
    ? receipt : undefined;
  const urgent = safetyNotice && !showingPrevious && sessionId===result.snapshotId ? result.stopDetail : undefined;
  const checkingMovement=team && running && !safetyNotice && !stopCheck && (result.awaitingStop ||
    result.activityPaused && (result.recheckingSafety || result.pendingChanges.length>0 && dispatchLogs.some(d=>
      !d._local && d.target_expert==='fitness_schedule' && d.action==='INVOKE_EXPERT')));
  const hadActivity = result.hadActivity || !!props.previous?.sessions.length;
  const placeholder = expired ? '重新说明这次的问题、限制和最新情况…'
    : mealsWhileStopped ? '运动已暂停，可以继续追问或补充情况…'
    : safetyNotice ? '请先查看并处理本轮安全提醒…'
    : connectionIssue && running ? '重新连接后可以继续补充…' : isWaiting ? '直接说你的情况，几个条件可以一起说…'
    : team && running ? '有新情况？处理时也可以补充条件…'
      : running ? '可以先写下一个问题…' : '继续提问，或告诉我想调整什么…';
  const completed = status === 'completed';
  const today = localToday();
  const resume = useMemo(() => team && completed && !expired && !showingPrevious && !outOfDate
    ? activityPrompt(result,props.previous,today) : null,
    [team,completed,expired,showingPrevious,outOfDate,result,props.previous,today]);
  // 未确认的局部调整只能交回用户编辑。保留这一轮原话和补充，不重发报告或档案授权。
  const retryActivity = team && completed && !result.fitness && result.results.some(item =>
    item.expert_id === 'fitness_schedule' && auditOf(item).reason === 'follow_up_unconfirmed');
  const retryText = retryActivity ? messages.slice(latestIndex).filter(row => row.role === 'user' || row.role === 'condition')
    .map(row => row.content).join('\n') : '';
  const retryLabel = '重新编辑这次要求';
  const reviewingActivity=inGroup && running && !result.safetyFirst && !result.activityPaused &&
    (!!props.previous?.sessions?.length || turns.at(-2)?.[0].activityContext==='suggested');
  // SSE 回执、临时暂停与连接状态可能比产物快照更新。原建议仍按 checking 遮挡。
  const timeReview=inGroup && running && result.timeReview && result.snapshotId===sessionId &&
    (!lastUser?.turnSessionId || lastUser.turnSessionId===sessionId) && !outOfDate && !expired &&
    !starting && !props.stopping && !connectionIssue && !pendingClarification && !showingPrevious &&
    !result.safetyFirst && !result.activityPaused && !result.pendingChanges.length && !latestChange &&
    !props.previous?.safetyFirst && !props.previous?.activityPaused && props.previous?.activityContext!=='stopped' &&
    !dispatchLogs.some(d=>!['INVOKE_EXPERT','VERIFY_CLAIM'].includes(d.action) || d.coordination?.change ||
      d.coordination?.access!=='consult') &&
    !turns.at(-1)?.some(m=>m.role==='system' || m.superseded || m.revised) &&
    turns.at(-1)?.some(m=>m.role==='expert' && m.artifactId===result.timeReview &&
      m.expertId==='fitness_schedule' && m.version===result.thread?.cards[result.timeReview!]?.version);
  const withdrawn=inGroup && status==='failed' && result.cancelled &&
    cancelledByChange(dispatchLogs,turns.at(-1) ?? []);
  const savedPreview=props.reply && draftReference(props.reply);
  const projection=savedPreview && publicReference(savedPreview,turns,usesPublication(result.thread));
  const preview=projection?.item ?? savedPreview;
  const original=preview && referenceCard(preview,sessionId,result.thread);
  const inactive=preview && (laterState(preview,original) ?? stoppedLinks.get(originKey(preview)));
  const staleDraft=props.reply?.status==='draft' && (!running || original?.status!=='draft' || outOfDate || !!latestChange);
  const pausedDraft=props.reply?.status==='draft' && (result.pendingChanges.length>0 || safetyNotice || result.recheckingSafety);
  const sanitized:GroupDraft|undefined=props.reply && projection
    ? {...props.reply,author:displayAuthor(projection.item,projection.modern),excerpt:projection.item.excerpt ?? '',
      meals:referenceMeals(projection.card),status:projection.item.kind==='expert' && !projection.card &&
        ['published','opinion','draft'].includes(props.reply.status) ? 'held' : props.reply.status} : props.reply;
  const reply:GroupDraft|undefined=sanitized && (inactive || staleDraft || pausedDraft)
    ? {...sanitized,status:inactive ?? (pausedDraft ? 'held':'historical')} : sanitized;
  // 跨轮引用仅用本次仍有效、能沿复核链回到原件的餐单确认时间。不要将当前时刻写回草稿。
  const reviewedMeals=reply?.status==='historical' && reply.reviewed && reply.origin==='nutritionist' &&
    !inactive && !expired && !showingPrevious && !result.activityPaused && !result.pendingChanges.length &&
    !result.issues.length && !result.thread?.pending_plan?.length && reviewed.has(originKey(reply.target))
      ? Object.values(result.thread?.cards ?? {}).find(c=>c.role==='nutritionist' &&
        c.status==='published' && !c.blocked && c.source==='review' && c.meals?.length)?.meals : undefined;
  const send = inGroup && props.onReplyChange && !expired && !isWaiting && !props.stopping && !starting && sessionReady
    ? (selection:GroupDraft)=>{props.onReplyChange?.(selection);focusComposer();} : undefined;
  const nextQuestion = result.plan?.next_question ??
    (!team ? result.results[0]?.next_question as import('../types').QuickQuestion | undefined : undefined);
  const offer:ServiceOffer|undefined = completed && !expired && !connectionIssue && !pendingClarification &&
    !showingPrevious && !result.pendingChanges.length && (!team || sessionId && result.snapshotId===sessionId)
      ? (team ? result.plan?.service_offer : result.results[0]?.service_offer) : undefined;
  const canAsk = !offer && !result.direct && !result.safetyFirst && !pendingClarification && !result.pendingChanges.length &&
    !showingPrevious && (!result.snapshotId || result.snapshotId===sessionId) && dismissed !== lastUser?.id;
  const ask = canAsk && !result.choosePeriod ? nextQuestion : undefined;
  const choose = (value:string) => draft.trim() || props.reply ? props.onSuggestion(value) : props.onSubmit(value);
  // 已结束的轮次只能发起新的追问。稍后再说只收起选项，不提交默认回答或排餐授权。
  const followUp = {send:choose, disabled:starting || !!props.stopping, skip:()=>setDismissed(lastUser?.id),
    consult:inGroup && !nextQuestion?.blocking};
  const disabled = props.stopping || (team && running && (!sessionReady || !!connectionIssue));
  const sendBusy = starting && !team;
  const canShowClock=inGroup && completed && !expired && !showingPrevious && !outOfDate && !safetyNotice &&
    !result.safetyFirst && !result.activityPaused && !result.issues.length && !result.redlines.length &&
    !result.clinic.length && !result.pendingChanges.length && !result.thread?.pending_plan?.length;
  const incompleteClock=canShowClock &&
    result.plan?.reply_source==='checked_summary' && result.plan.summary_markdown?.startsWith('**日程工具核对结果**\n\n') &&
    summaryFailed(result.plan.summary_markdown);
  const retainedClock=canShowClock && !latestChange && result.retainedTime && sessionId===result.snapshotId;
  const answeredConsult=inGroup && !!result.thread && !result.hasSchedule && !result.issues.length &&
    !result.clinic.length && !result.redlines.length && !result.estimates.length &&
    (result.plan?.reply_source==='team_model' || result.plan?.reply_source==='expert');
  const topics = offer || result.direct || result.intakeIncomplete || answeredConsult || incompleteClock || retainedClock || !hasArtifacts || result.safetyFirst || result.choosePeriod || nextQuestion ? []
    : outOfDate ? ['想重新安排下周的计划，','帮我回顾一下上次的安排。']
    : retryActivity ? [retryText && !retryText.includes('体检报告（') && !retryText.includes(REPORT_MEMORY)
      ? retryLabel : '只重新核对上次没完成的运动调整，其他安排不变。', '还需要我补充什么信息？']
    : result.issues.some(issue => issue.includes('餐单')) ? ['请继续核对餐单，保留已确认的要求。','还需要我补充什么信息？']
    : result.issues.some(issue => issue.includes('运动') || issue.includes('行动教练') || issue.includes('行动专家'))
      ? ['请接着安排运动，保留已确认的其他安排。', '还需要我补充什么信息？']
    : resume ? [resume.label, '哪些安排需要特别注意？']
    : result.hasSchedule ? ['哪些安排需要特别注意？', '帮我调整一下计划，']
    : ['能解释一下依据吗？','还有哪些信息需要补充？'];
  return <div className="chat-view">
    <header className="chat-topbar">
      <div>
        <h2 title={title}>{title}</h2>
        {safetyNotice ? <span className="safety-status" role={result.unvoicedAlerts.length ? undefined : 'alert'}>
          <ShieldAlert size={14} aria-hidden/>{mealsWhileStopped ? '运动已暂停 · 请及时就医' : '请先处理安全提醒'}</span>
          : <span className={inGroup ? 'group-subtitle' : undefined}>
            {inGroup && <span className="group-members" title={'团队成员 · '+
              (result.thread?.protocol===2 ? teamName('risk_auditor') : getExpertMeta('risk_auditor').name)+'、营养师、行动教练，按需参与'}>
              <ExpertAvatar expertId="risk_auditor" size={19} muted ring={false}/>
              <ExpertAvatar expertId="nutritionist" size={19} muted ring={false}/>
              <ExpertAvatar expertId="fitness_schedule" size={19} muted ring={false}/>
            </span>}
            {actor}{inGroup && <span className="group-title"> 健康专家团</span>} · {props.temporary ? '临时对话 · ' : ''}{expired ? '历史对话' : connectionIssue ? '等待重新连接'
            : withdrawn ? '本轮请求已撤回' : conversationStatus(status, result, props.stopping)}</span>}
      </div>
      {origins.back}
      {away && <button className="outline-btn jump" onClick={()=>{origins.clear();atEnd();}} aria-label="返回最新消息" title="返回最新消息">
        <ArrowDown size={16}/><span>最新</span>
      </button>}
      {questions.length > 1 && <Dropdown trigger={['click']} menu={{
        items:questions.map((item,i) => ({key:item.id, label:<span className="question-title">{i+1} · {makeTitle(item.content)}</span>})),
        selectedKeys:lastUser ? [lastUser.id] : [], onClick:({key}) => jumpTo(key),
      }}>
        <button className="outline-btn questions" aria-label="跳转到之前的问题" title="跳转到之前的问题">
          <ListFilter size={16}/><span>{questions.length} 轮</span>
        </button>
      </Dropdown>}
      {props.onAgenda && <button className="outline-btn agenda-shortcut" onClick={props.onAgenda} aria-label="安排工作台" title="查看当前安排">
        <CalendarDays size={16}/><span>工作台</span>
      </button>}
      {hasArtifacts && <button className="outline-btn" onClick={props.onToggleDrawer} aria-expanded={drawerOpen}>
        {drawerOpen ? <PanelRightClose size={16}/> : <PanelRightOpen size={16}/>}
        {showingPrevious ? '上轮结果' : props.onAgenda ? '本轮详情' : '工作台'}
      </button>}
      {props.priorPlan && <button className="outline-btn" onClick={props.priorPlan.toggle}
        aria-expanded={props.priorPlan.open} title="仅供回看，未按新条件复核">
        <CalendarDays size={16}/>回看原计划
      </button>}
    </header>
    {safetyNotice && result.unvoicedAlerts.length > 0 && <div className="notice safety-alerts" role="alert" tabIndex={0}>
      <ShieldAlert size={18}/><div>{result.unvoicedAlerts.map(line => <p key={line}>{line}</p>)}</div>
    </div>}
    <div className="chat-scroll" ref={scroll} onWheel={e=>{
      manualScrollUntil.current=Date.now()+550;
      if (e.deltaY < 0 && e.currentTarget.scrollTop > 0) follow.current=false;
    }} onTouchMove={()=>{manualScrollUntil.current=Date.now()+1200;follow.current=false;}}
    onPointerDown={e=>{
      if (e.currentTarget===e.target || e.button===1) manualScrollUntil.current=Number.POSITIVE_INFINITY;
    }} onPointerUp={()=>{if (manualScrollUntil.current===Number.POSITIVE_INFINITY) manualScrollUntil.current=Date.now()+250;}}
    onKeyDown={e=>{
      if (['ArrowDown','ArrowUp','PageDown','PageUp','Home','End',' '].includes(e.key)) manualScrollUntil.current=Date.now()+600;
    }} onClickCapture={event => {
      // Expanding a discussion is an explicit request to stay at this point
      // in the transcript, including while long Markdown finishes mounting.
      if ((event.target as Element).closest('summary,.group-expand,.group-quote,[data-target],.summary-links,[data-expand],.group-reply')) {
        follow.current = false;
        manualScrollUntil.current=0;
      }
    }} onScroll={event => {
      const node = event.currentTarget;
      // 收起引用输入区、动态加载正文、浏览器滚动锚定也会触发 scroll。
      // 它们不应被当成用户上滑。手指、滚轮、滚动条和键盘阅读保留当前位置。
      const bottom=!awayFromEnd(node);
      if (Date.now()<=manualScrollUntil.current) follow.current=bottom;
      setAway(!bottom);
    }}>
      <div className="thread">
        {turns.map((rows,turnIndex) => {
          const question = rows[0];
          const latest = turnIndex === turns.length - 1;
          // 未完成的意见只供回看。旧轮即便曾收到待确认的摘要，也不能在重开后把它当正式回复。
          const interrupted = team && (latest ? status === 'failed' && sessionReady
            : rows.some(row => row.role === 'system' && row.id.startsWith('failed-')));
          const replySource = latest ? result.plan?.reply_source : question.replySource;
          const logs = (latest ? dispatchLogs : question.steps ?? []).filter(log => !log._local);
          const simple = latest ? !hasArtifacts : (replySource === 'coordinator' || replySource === 'checked_summary')
            && !logs.some(log => log.target_expert) && !rows.some(row => row.role === 'expert');
          const rawSummary = team && !interrupted && (latest ? (completed && result.plan?.summary_markdown) : question.summary);
          const alerts = latest ? result.unvoicedAlerts : rows.filter(row => row.id.startsWith('safety-')).flatMap(row => row.content.split(/\n+/));
          const duplicateAlert = rawSummary && isAlertSummary(rawSummary,alerts);
          const summaryText = rawSummary && !duplicateAlert ? intakeReceipt(rawSummary, !alerts.length &&
            (latest ? result.intakeIncomplete : simple && replySource==='checked_summary'
              && logs.at(-1)?.coordination?.adoption==='rejected')) : '';
          const deferred = simple && replySource === 'checked_summary' && !alerts.length
            && (latest ? result.deferredChoice : question.deferredChoice);
          // An accepted change can also affect advice from a different expert
          // (for example, walking time inside a dietary suggestion). Only the
          // independently checked preview survives above the last change.
          const changedAt = rows.map(entry => entry.role).lastIndexOf('condition');
          const contributions = rows.filter(row => row.role === 'expert' && !!row.expertId && !row.superseded
            && !(latest && row.artifactId && result.superseded.includes(row.artifactId))
            && !(latest && interrupted && (safetyNotice || result.pendingChanges.length ||
              result.activityPaused && row.expertId === 'fitness_schedule')));
          const adjustments = interrupted || alerts.length || result.safetyFirst || result.activityPaused ||
            result.pendingChanges.length ? [] : latest ? result.coordination : question.mealAdjustments ?? [];
          const statements = contributions.filter(row => !row.reviewOnly);
          const riskBeforeStop=beforeStop.has(question.id) && pendingRiskOpinion(question,rows);
          const pastActivity = team && !latest && !interrupted && !alerts.length && replySource !== 'safety'
            && beforeStop.has(question.id) && (riskBeforeStop || question.activityContext === 'suggested'
              || statements.some(row => row.expertId === 'fitness_schedule'));
          const checking=!!reviewingActivity && turnIndex===turns.length-2 && !pastActivity && !interrupted;
          const solo = latest && result.plan?.reply_source === 'expert' && statements.length === 1 && !result.safetyFirst
            && !result.issues.length ? statements[0].expertId : undefined;
          const source = () => props.onOpenDrawer('source');
          const current = latest && !showingPrevious && hasArtifacts;
          const pastId = !latest && !simple && props.onReviewTurn && question.turnSessionId;
          const sid = latest ? sessionId : question.turnSessionId;
          const thread = inGroup && sid && (latest ? result.thread : question.thread);
          const projected=!!thread && usesPublication(thread);
          const cancelled=inGroup && !latest && interrupted && !!sid && cancelledByChange(logs,rows);
          const full = expanded.has(question.id);
          const cards = thread && rows.filter(row=>!!row.artifactId && thread.cards[row.artifactId]);
          const speakers=cards && thread ? cards.filter(r=>!thread.cards[r.artifactId!].background) : [];
          const stopped=latest ? result.activityContext==='stopped' : question.activityContext==='stopped';
          // 可读意见按本轮版本和最近一次插话判断。行动、旧版引用和写入权仍各自受限。
          const ordinaryHold=stopped && projected && thread && !interrupted && !pastActivity &&
            !alerts.length && replySource!=='safety' && !(latest && (safetyNotice || result.pendingChanges.length ||
              result.activityPaused || result.snapshotId!==sid));
          const heldOpinions=new Set(ordinaryHold && thread
            ? speakers.filter(row=>row.artifactId && !!row.content && !row.reviewOnly && !row.superseded &&
              rows.indexOf(row)>changedAt && publicOpinion(thread.cards[row.artifactId]) &&
              (thread.activity_hold===true || latest && result.archivedOpinion?.has(row.artifactId))) : []);
          // 同一条待核实信息会标记多位发言者。只在本轮可见的原件中提示一次，引用和复制仍逐卡检查。
          const pending=projected && thread && !interrupted && !pastActivity &&
            !(latest && (result.pendingChanges.length || safetyNotice && replySource==='safety'))
            ? speakers.filter(row=>{
              const card=thread.cards[row.artifactId!];
              return card.pending_check && card.source==='expert' && !!row.content && !row.superseded &&
                card.status!=='replaced' && rows.indexOf(row)>changedAt &&
                (!stopped || heldOpinions.has(row) || publicOpinion(card) && card.role!=='fitness_schedule') &&
                !(latest && (result.activityPaused || safetyNotice) && card.role==='fitness_schedule');
            }) : [];
          const pendingSpeaker=pending.find(row=>row.expertId==='risk_auditor') ?? pending[0];
          // 只有与一条当前公开发言逐字一致的收口才合并。多轮回应按原顺序保留。
          const repeated=thread && summaryText && projected && !pastActivity && !interrupted &&
            (replySource==='expert' || replySource==='team_model' && !alerts.length && !safetyNotice) &&
            speakers.slice().reverse().find(row=>{
              const card=thread.cards[row.artifactId!];
              return card.source==='expert' && (card.status==='opinion' || card.status==='published') &&
                !!row.content && row.content.trim()===summaryText.trim() && !row.superseded;
            });
          // 新协议的专家直答没有独立于该卡的第二份发言权限，不能从摘要重新展示原文。
          const summary=projected && replySource==='expert' && !repeated ? '' : summaryText;
          const missingAnswer=projected && thread && replySource==='expert' && (latest ? completed : !!rawSummary) &&
            !interrupted && !alerts.length && !safetyNotice && !speakers.some(row=>thread.cards[row.artifactId!].source==='expert');
          const folded = summary || duplicateAlert || (interrupted && contributions.length > 0);
          const groupSolo = !!repeated || !projected && !!thread && replySource==='expert' && !!summary && speakers.length===1
            && speakers[0].content.trim()===summary.trim() && thread.cards[speakers[0].artifactId!].source==='expert';
          const summaryTarget = {kind:'summary',session_id:sid ?? ''} as const;
          const response:ChatMessage = {id:question.id+'-summary',role:'expert',expertId:solo,createdAt:question.createdAt,
            content:summary,replySource};
          const allowed = !rows.some(r=>r.id.startsWith('context-')) && !turns.slice(turnIndex+1)
            .some(turn=>turn.some(r=>r.id.startsWith('context-'))) ? send : undefined;
          const transfer = logs.find(log=>typeof log.coordination?.transfer==='string')?.coordination?.transfer;
          const integrated=!!summary && !interrupted && !pastActivity && !checking && !safetyNotice &&
            !alerts.length && !outOfDate && !(thread && thread.pending_plan?.length) &&
            !(latest && (result.pendingChanges.length || result.activityPaused || result.issues.length));
          const calculations=integrated && cards && thread ? cards.filter(row=>{
            const card=thread.cards[row.artifactId!];
            return card.version===row.version && card.role===row.expertId && card.status==='published' &&
              card.role==='fitness_schedule' && card.source==='tool' && !card.blocked && !row.superseded &&
              (replySource==='team_model' && calculationPreview(row,card,thread,summary) ||
               replySource==='checked_summary' && !deferred && repeatsCalculation(row,summary));
          }) : [];
          const calculation=calculations.length===1 && sid && originOf(calculations[0],sid);
          const adjustment=integrated && !full && !calculation && thread && sid && replySource==='team_model' &&
            !result.activityPaused && !result.pendingChanges.length && resolvedMeal(rows,thread,sid);
          const showRecords=cards && cards.length>0 && (!groupSolo || cards.length>1) &&
            (!safetyNotice || !latest || !interrupted && result.activityContext==='stopped' &&
              !alerts.length && replySource==='team_model' && !result.pendingChanges.length);
          const controls=showRecords && <div className="discussion-controls" data-message={question.id+'-discussion'}>
              {adjustment && <button type="button" className="group-expand meal-decision" data-target={originKey(adjustment.target)}
                onClick={e=>origins.jump(adjustment.target,e.currentTarget)}>{adjustment.label}<ArrowUpRight size={13} aria-hidden/></button>}
              {calculation && <button type="button" className="group-expand" data-target={originKey(calculation)}
                onClick={e=>origins.jump(calculation,e.currentTarget)}><BookOpen size={14}/>查看计算依据</button>}
              <button type="button" className="group-expand" aria-expanded={full} onClick={event=>{
                origins.toggleReading(event.currentTarget,!full);
                const next=new Set(expanded);
                if (full) next.delete(question.id); else next.add(question.id);
                setExpanded(next);
              }}><MessagesSquare size={14}/>{full ? '收起完整讨论':'展开完整讨论'}</button>
          </div>;
          const answered=!!summary && !groupSolo && !deferred && !(pastActivity && thread);
          return <section key={question.id} className={'turn-block'+(thread ? ' group-turn':'')}>
            {rows.map((entry, entryIndex) => {
              const target = sid && originOf(entry,sid);
              const card = thread && entry.artifactId && thread.cards[entry.artifactId];
              const ref = thread ? referenceOf(entry,thread) : inGroup && entry.citation;
              const reference = ref ? publicReference(ref,turns,projected) : undefined;
              const item = reference?.item ?? ref;
              const stage=item ? stoppedLinks.get(originKey(item)) : undefined;
              const cited=item ? referenceCard(item,sid,thread || undefined) : undefined;
              const stale=item ? (laterState(item,cited) ??
                (stage!==item.state && !['held','withdrawn','replaced'].includes(item.state) ? stage:undefined)) : undefined;
              if (thread && card && sid && target && card.role===entry.expertId && card.version===entry.version) {
                // 紧急提示来自程序安全检查。不要给同一提醒再加“风控建议已暂停”的相反状态。
                if (replySource==='safety' && card.role==='risk_auditor' && card.source==='review'
                    && card.status==='held' && (summary || duplicateAlert)) return null;
                if (latest && summary && urgent && entry.artifactId===urgent.id && !full) return null;
                // 中止后没有正式交付。完整讨论仍能核对哪些发言已作废。
                if (interrupted && !full && card.status==='held') return null;
                const pauseStage=stoppedLinks.get(originKey(target));
                const stopLevel=latest && stopCheck && entry.artifactId===stopCheck.id && !entry.superseded &&
                  entry.content===stopCheck.advice && entryIndex>changedAt ? stopCheck.level : undefined;
                const readOnly=heldOpinions.has(entry) && pauseStage==='held';
                const checkedDuringHold=ordinaryHold && thread.activity_hold && entryIndex>changedAt &&
                  (card.status==='published' && card.meals?.length || card.background && card.status==='opinion');
                const retained=interrupted && projected && card.interrupted && publicOpinion(card) &&
                  !card.pending_check && entryIndex>changedAt && !entry.superseded && !alerts.length;
                const paused = !!(interrupted && !retained || pastActivity && entry.expertId==='fitness_schedule'
                  || !heldOpinions.has(entry) && (pauseStage==='held' ||
                    projected && stopped && !checkedDuringHold &&
                      (!publicOpinion(card) || card.role==='fitness_schedule'))
                  || latest && (result.pendingChanges.length || result.recheckingSafety && entryIndex<changedAt
                    || result.activityPaused && entry.expertId==='fitness_schedule' && !stopLevel
                    || safetyNotice && (entryIndex<changedAt || entry.expertId==='fitness_schedule' || replySource==='safety')));
                const sole=groupSolo && (repeated || speakers[0])===entry;
                return <div className="entry entry-expert" key={entry.id} data-message={entry.id} tabIndex={-1}
                  data-summary-origin={repeated===entry ? originKey(summaryTarget) : undefined}
                  data-origin={originKey(target)} ref={latest && (sole || !folded && entry.id===messages.at(-1)?.id) ? reading : null}>
                  <GroupStatement entry={entry} card={card} sid={sid} rows={rows} thread={thread} full={full} roundOf={roundOf}
                    onMeals={latest && paused && completed && !interrupted && !outOfDate && result.independentMeals
                      && planGuard(result).mealsOnly ? ()=>props.onOpenDrawer('plan') : undefined}
                    hold={paused || projected && !entry.content} old={!latest || outOfDate || readOnly || !!retained} reviewed={reviewed.has(originKey(target))} task={taskFor(logs,entry)} sole={sole}
                    pausedHistory={pastActivity || pauseStage==='historical'}
                    stopReceipt={latest && !!result.plan?.exercise_stop} stoppedLinks={stoppedLinks}
                    pauseRecord={latest && completed && !interrupted && !outOfDate && entry.artifactId
                      ? result.pauseRecords?.get(entry.artifactId) : undefined}
                    checking={checking && card.role==='fitness_schedule'} inProgress={latest && running}
                    stopLevel={stopLevel} menuPreview={result.preview && !safetyNotice} showPending={entry===pendingSpeaker}
                    timeReview={card.role==='risk_auditor' ? !!calculation || (latest && (!!timeReview || !!retainedClock || !!incompleteClock)) :
                        latest && !!timeReview && entry.artifactId===result.timeReview}
                    jump={origins.jump} send={readOnly || retained ? undefined : allowed} onSource={sole && current ? source : undefined}
                    onReview={sole && pastId ? ()=>void props.onReviewTurn!(pastId) : undefined}
                    body={content=><GroupBody content={content}/>}
                    summary={integrated && replySource==='team_model' ? summary : undefined}
                    covered={!!calculation && entry===calculations[0] && !paused}/>
                </div>;
              }
              if (!team && entry.role==='expert' && entry.superseded && entry.reportReplaced)
                return <div key={entry.id} className="history-note" role="note">同一份报告的读数已更正。上一次答复已失效，请看更正后的判断。</div>;
              // A stream event does not carry provenance or publication status.
              // Leave the progress line in place until this same row's verified
              // snapshot arrives. Do not flash an unverified expert identity.
              if (inGroup && entry.role==='expert' && (thread || running && result.snapshotId!==sid)) return null;
              if (entry.role === 'expert' && (folded || !statements.includes(entry)
                  || (latest && team && (entryIndex < changedAt || result.activityPaused && entry.expertId === 'fitness_schedule'
                    || result.pendingChanges.length > 0 || safetyNotice)))) return null;
              return <div key={entry.id} data-message={entry.id} tabIndex={-1}
                data-origin={target ? originKey(target) : undefined}
                ref={!summary && latest && entry === messages.at(-1) ? reading : null}
                className={'entry entry-'+entry.role}>
                {entry.role === 'user' || entry.role === 'condition'
                  ? <>
                    <Question entry={entry} mention={inGroup} citation={item && <Citation item={item} later={stale} modern={reference?.modern}
                      original={stage || safetyNotice ? undefined : cited}
                      round={item.session_id!==sid ? roundOf(item) : undefined} jump={origins.jump}/>}/>
                    {thread && target && !safetyNotice && <div className="group-question-actions">
                      <ReplyButton draft={draftFor(entry,target,undefined,!latest)} send={allowed}/>
                    </div>}
                  </>
                  : entry.role === 'expert' && entry.expertId
                    ? latest && running && team
                      ? inGroup ? <div className="markdown"><GroupBody content={entry.content}/></div> : <LiveStatement entry={entry}/>
                      : <Response entry={entry} current={current} onSource={source}
                          pastActivity={pastActivity && entry.expertId === 'fitness_schedule'}/>
                    : <div className="notice" role="status"><ShieldAlert size={16}/>
                      {cancelled && entry.id==='failed-'+sid
                        ? entry.content.replace(/^你已停止这一轮。/,'已按你的补充撤回本轮请求。') : entry.content}</div>}
                {entry === question && !thread && !folded && team && logs.length > 0 && <Steps logs={logs}/>}
                {entry === question && thread && typeof transfer==='string' && <div className="group-transfer">
                  <b>VitaCouncil</b>{transfer}</div>}
              </div>;
            })}
            {missingAnswer && <p className="history-note" role="status">本轮没有可核对的公开原答，请勿沿用先前的候选建议。</p>}
            {folded && !groupSolo && <div ref={latest ? reading : null} className="entry entry-summary" tabIndex={-1} data-message={response.id}
              data-origin={sid && summary ? originKey(summaryTarget) : undefined}>
              {latest && urgent && <div role="alert" className="urgent-signs">
                <ShieldAlert size={18} aria-hidden/><span>{urgent.notice}</span>
              </div>}
              {!projected && (!thread || !cards || cards.length===0) && (!simple || interrupted) && replySource !== 'safety' && (!solo || statements[0].content.trim() !== summary.trim()) &&
                <Discussion interrupted={interrupted} pastActivity={pastActivity}
                  rows={statements} adjustments={adjustments} reviews={contributions.filter(row => row.reviewOnly)}
                  beforeChange={new Set(rows.slice(0,Math.max(0,changedAt)).map(row=>row.id))}
                  logs={logs} current={current} onSource={source}/>}
              {summary && (pastActivity && thread
                ? <div className="group-hold paused-history" role="note"><ShieldAlert size={16}/>
                    <span>{riskBeforeStop
                      ? '当时排期还在确认，未发布计划。后续运动条件已变，请勿沿用当时的判断。'
                      : '这轮答复涉及已暂停的运动。请勿沿用原来的活动或步行安排。'}</span>
                  </div>
                : deferred
                ? <p className="choice-receipt"><Check size={17} aria-hidden/>{summary}</p>
                : <Response entry={response} controls={controls} full={full}
                    calculation={calculation && (replySource==='team_model' || replySource==='checked_summary' && summaryFailed(summary))
                      ? calculations[0] : undefined}
                    contributions={full && thread && sid && replySource==='team_model' && !solo && !interrupted && !checking &&
                      !pastActivity && !alerts.length && !safetyNotice && !result.activityPaused && !outOfDate &&
                      !result.pendingChanges.length && !result.issues.length && !thread.pending_plan?.length &&
                      <SynthesisLinks rows={rows} thread={thread} sid={sid} jump={origins.jump}/>}
                    action={thread && !safetyNotice && replySource!=='safety' && <ReplyButton
                      draft={draftFor(response,summaryTarget,undefined,!latest)} send={allowed}/>}
                    current={current} team={!solo} onSource={source} pastActivity={pastActivity} checkingActivity={checking}
                    onReview={pastId ? () => void props.onReviewTurn!(pastId) : undefined}/>)}
            </div>}
            {!answered && controls}
            {showRecords && full && !safetyNotice && <Steps logs={logs}/>}
          </section>;
        })}
        {isWaiting && pendingClarification && !expired && <EasyQuestion
          author={pendingClarification.asked_by} help={helpSpoken ? undefined : pendingClarification.help}
          title={pendingClarification.questions.join(' ')}
          reason={pendingClarification.reason} choices={pendingClarification.options}
          uncertain={!!pendingClarification.clarification_id}
          consult={!!pendingClarification.clarification_id}
          send={choose} disabled={starting || !!props.stopping} skip={()=>void props.onSkipClarify()}/>}
        {running && props.stopping && !safetyNotice && <p className="history-note" role="status">正在确认停止结果…</p>}
        {running && !props.stopping && (result.activityPaused || checkingMovement) && !safetyNotice && !stopCheck && (checkingMovement
          ? <p className="held-activity" role="status"><Pause size={16}/>核对期间先别运动，等新的安全判断。</p>
          : hadActivity && result.holdAfterChange
          ? <div className="held-activity" role="status">
              <Pause size={16}/><div><b>补充已收到，原运动建议先暂停</b>
              <span>只在重新核对后显示运动安排。</span></div>
            </div>
          : <p className="history-note" role="status">{hadActivity ? '补充已收到，正在核对受影响的安排。' : '补充已收到。'}</p>)}
        {running && result.preview && !safetyNotice && !timeReview && <button className="delivery-card live-receipt"
          onClick={()=>props.onOpenDrawer('plan')}><i><CalendarDays/></i>
          <span><b>{result.schedule} · 先看已核算的餐食</b><small>可查看菜品和用量，具体餐时等会诊完成后再确认</small></span>
          <ChevronRight size={17}/></button>}
        {connectionIssue && <div className="notice" role="alert">{connectionIssue}
          <button onClick={props.onRetrySync}><RefreshCw size={14}/>重新连接</button>
        </div>}
        {running && !props.stopping && !connectionIssue && !safetyNotice && <LiveProgress name={actor} headers={props.headers} writing={result.writing && !result.pendingChanges.length}
          stop={props.local && team && sessionReady && !starting ? props.onStop : undefined}
          queued={team && result.pendingChanges.length > 0} modern={inGroup && result.thread?.protocol===2}
          applied={team && !!latestChange && !latestChange.replyTo && latestChange.content === result.appliedChange}
          logs={result.pendingChanges.length ? [] : dispatchLogs} resumed={!!latestChange && !latestChange.receiptTimeUnknown}
          started={(!latestChange?.receiptTimeUnknown ? latestChange?.createdAt : undefined) ?? lastUser?.createdAt ?? Date.now()}
          expert={team ? undefined : selectedExpert} turnId={team ? sessionId ?? undefined : props.turnId}
          pauseSync={team && sessionReady && !starting ? props.onPauseSync : undefined}/>}
        {timeReview ? <p className="history-note" role="status">本轮只核对时间，原安排未改。核算结果还在确认。</p>
          : reviewingActivity ? <p className="history-note" role="status">正在核对新要求。上轮安排仅供回看，请先别照旧运动。</p>
          : showingPrevious && <p className="history-note">右上角保留了上轮结果，尚未应用本轮新信息。</p>}
        {status === 'failed' && team && sessionReady && lastUser && !expired && !connectionIssue && <div className="notice">
          {withdrawn ? '已按你的补充撤回本轮请求。没有发布新方案。' :
            result.cancelled ? '已停止这一轮。可以继续提问。' :
            result.thread?.protocol===2 ? '这轮处理意外中断，未发布新方案。可以从原问题继续。' :
            '本轮未完成，请检查输入或稍后重试。'}
          <button onClick={() => props.onSuggestion(lastUser.content)}>重新编辑问题</button>
        </div>}
        {completed && !expired && <>
          {(result.intakeIncomplete || result.plan?.reply_source==='checked_summary' && summaryFailed(result.plan.summary_markdown ?? '')
              && !result.safetyFirst && !props.reply) && lastUser && !latestChange && !nextQuestion && !result.choosePeriod && !connectionIssue && !draft.trim()
            && !lastUser.content.includes('体检报告（') && !lastUser.content.includes(REPORT_MEMORY) &&
            <div className="follow-prompts"><button onClick={() => {
              const prior=incompleteClock && send && result.thread &&
                retryCalculationDraft(turns,result.thread,reviewed,stoppedLinks);
              if (prior) props.onReplyChange?.(prior);
              props.onSuggestion(lastUser.content);
            }}>
              重新编辑问题<MessageCirclePlus size={13}/></button></div>}
          {props.temporary && props.temporaryEntries?.some(row=>row.kind==='fixed') &&
            <details><summary>临时固定事项 · 离开后不保留</summary>
              <AgendaList rows={presentEntries(props.temporaryEntries.filter(row=>row.kind==='fixed'))}/>
            </details>}
          {offer && <EasyQuestion title={offer.question} author={offer.expert_id} choices={offer.options}
            decline={offer.decline} disabled={starting || !!props.stopping || !!draft.trim() || !!props.reply}
            reason={draft.trim() || props.reply ? '可直接在下方改范围。清空草稿和引用后可用快捷选项。' : ''}
            send={text=>props.onSubmit(text,false,offer.id)} skip={followUp.skip}/>}
          {ask && <EasyQuestion title={ask.question} reason={ask.why} choices={ask.options}
            spoken={ask.spoken} {...followUp}/>}
          {canAsk && result.choosePeriod && <PeriodPicker {...followUp}/>}
          {hasArtifacts && (!result.choosePeriod || result.safetyFirst || !!result.issues.length || !!result.references.length) &&
          !(inGroup && result.thread && result.plan?.reply_source==='team_model' && !result.hasSchedule &&
            !result.redlines.length && !result.clinic.length && !result.issues.length && !result.safetyFirst &&
            !result.estimates.length && !result.pendingChanges.length) &&
          (result.safetyFirst || result.hasSchedule || result.issues.length || result.redlines.length || result.clinic.length ||
            result.references.length || result.evidence.length || result.estimates.length || result.judgments.length) ? <button className={'delivery-card' + (result.issues.length || result.safetyFirst ? ' caution' : '')}
            onClick={() => props.onOpenDrawer(!result.safetyFirst && !result.hasSchedule && !result.issues.length
              && !result.redlines.length && !result.clinic.length ? 'source' : undefined)}>
            <i>{result.safetyFirst || result.issues.length ? <AlertTriangle/> : result.hasSchedule ? <CalendarDays/> : <BookOpen/>}</i>
            <span><b>{result.safetyFirst ? result.caption : outOfDate ? '这份计划的日期已过' :
              (incompleteClock || retainedClock) && result.hasSchedule ? '查看原计划 · '+result.schedule : result.caption}</b>
              <small>{mealsWhileStopped ? '查看就医提醒与依据' : result.safetyFirst ? '查看本轮提醒与依据' : outOfDate ? '仅供回看，重新安排前请核实近期变化' :
                result.issues.length ? result.issues.join(' · ') : result.hasSchedule ?
                '按日查看与调整' : result.redlines.length || result.clinic.length ? '查看本轮提醒与依据' :
                result.estimates.length ? '看食材份量、热量与估价' : '查看依据与适用范围'}</small>
            </span><ChevronRight size={17}/>
          </button> : null}
          {result.independentMeals && planGuard(result).mealsOnly && <button className="delivery-card"
            onClick={() => props.onOpenDrawer('plan')}>
            <i><CalendarDays/></i><span><b>{result.schedule} · 查看餐单</b>
            <small>{outOfDate ? '计划日期已过，仅供回看' : '餐食已单独核对，运动先暂停'}</small></span><ChevronRight size={17}/>
          </button>}
          {topics.length > 0 && <div className="follow-prompts">{topics.filter(text => text !== lastUser?.content.trim())
            .map(text => <button key={text} onClick={() => props.onSuggestion(
              text === retryLabel ? retryText : resume?.label === text ? resume.draft : text)}>{text}<MessageCirclePlus size={13}/></button>)}</div>}
        </>}
      </div>
    </div>
    <div className="compose-lane">
      {props.retryAttached && !expired && <div className="notice" role="status">原样重试会附带上次发送的档案。
        <button onClick={props.onDetachRetry}>移除本次档案</button>
      </div>}
      {expired && <div className="restore-note" role="status">
        {restartHere ? <span>只发送输入框里的内容。旧消息、计划和档案不会自动发送，请重新说明重要情况。</span>
          : <>
            <span>后台上下文已失效。旧消息仍可回看，继续时请重新说明重要的健康情况。</span>
            <div className="restore-actions">
              <Button type="primary" onClick={() => {setRestartHere(true); focusComposer();}}>在这里继续</Button>
              <Button onClick={() => props.onSuggestion(draft || lastUser?.content || '')}>带上问题新建</Button>
            </div>
          </>}
      </div>}
      {(!expired || restartHere) && <Composer workMode={workMode} chatMode={props.chatMode} selectedExpert={selectedExpert}
          reply={inGroup && !expired && !isWaiting ? reply : undefined} onReplyChange={props.onReplyChange}
          reviewedMeals={reviewedMeals}
          replyTurn={reply && reply.target.session_id!==sessionId ? roundOf(reply.target) : undefined}
          disableMentions={isWaiting && !pendingClarification?.clarification_id}
          previousReport={previousReport} canCancel={props.local} profileDraft={props.profileDraft} value={draft} allowModeSwitch={false} placeholder={placeholder}
          onChange={props.onDraftChange} onSubmit={value => props.onSubmit(value, expired && restartHere)} onCancel={sendBusy ? props.onStop : undefined}
          onOpenProfile={props.onOpenProfile} onClearTag={props.onClearTag} onClearProfile={props.onClearProfile}
          onChatModeChange={props.onChatModeChange} disabled={disabled} loading={starting}/>}
      <footer>AI 建议仅供参考，不能替代医生诊断</footer>
    </div>
  </div>;
}
