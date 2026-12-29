import { useEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { App as AntdApp } from 'antd';
import { ArrowLeft, ArrowUpRight, ChevronDown, ClipboardCheck, Copy, History, Reply, ShieldAlert, Utensils, CalendarDays } from 'lucide-react';
import { contributionLinks, displayAuthor, distinctOpinion, draftFor, draftSubject, groupStatus, mealName, originKey, originOf,
  relatedRows, rescheduleNotice, resultName, shortText, speakerName, timeChanges, timeReviewReading } from '../group';
import { mentionParts } from '../mentions';
import { teamName } from '../constants';
import { partialMealNotice, publicText, usesPublication } from '../groupPublication';
import { formatDateLabel } from '../utils';
import type { PauseRecord } from '../delivery';
import type { ChatMessage, GroupCard, GroupDraft, GroupReference, GroupThread, ReplyTarget } from '../types';
import { ExpertAvatar } from './ExpertAvatar';
import './GroupThread.css';

type Jump = (target:ReplyTarget, from:HTMLElement)=>void;
type Respond = (draft:GroupDraft)=>void;
type Location = {button:HTMLElement; top:number; message?:string; target?:string};

const jumpKey=(ref:ReplyTarget)=>JSON.stringify([originKey(ref),ref.meal_date,ref.meal_slot]);

export function useGroupJump(scroll:RefObject<HTMLDivElement|null>, follow:RefObject<boolean>) {
  const {message} = AntdApp.useApp();
  const [locations,setLocations] = useState<Location[]>([]);
  const timer = useRef<number|undefined>(undefined);
  const frame = useRef<number|undefined>(undefined);
  const autoExpand = useRef(false);
  const lit = useRef<HTMLElement|null>(null);
  const cancelJump=()=>{
    if (frame.current!=null) window.cancelAnimationFrame(frame.current);
    frame.current=undefined;
  };
  useEffect(()=>()=>{cancelJump();window.clearTimeout(timer.current);},[]);

  const flash = (node:HTMLElement) => {
    window.clearTimeout(timer.current);
    if (lit.current) delete lit.current.dataset.highlight;
    node.dataset.highlight='true';
    lit.current=node;
    timer.current=window.setTimeout(()=>{delete node.dataset.highlight;},2250);
  };
  function remember(from:HTMLElement,box:HTMLElement,top=from.getBoundingClientRect().top-box.getBoundingClientRect().top) {
    const row=from.closest<HTMLElement>('[data-message]');
    setLocations(items=>[...items.slice(-7),{button:from,top,message:row?.dataset.message,target:from.dataset.target}]);
  }
  // The disclosure sits at the END of a turn. Browser scroll anchoring can
  // otherwise leave all newly revealed material above the viewport. Only
  // direct disclosure clicks enter this reading position, never a quote jump.
  const toggleReading=(button:HTMLElement, opening:boolean)=>{
    const box=scroll.current, turn=button.closest('.turn-block');
    if (!box || !turn || autoExpand.current) return;
    cancelJump();
    follow.current=false;
    const offset=button.getBoundingClientRect().top-box.getBoundingClientRect().top;
    if (!opening) setLocations(items=>items.filter(item=>item.button!==button));
    frame.current=window.requestAnimationFrame(()=>{
      frame.current=undefined;
      if (!box.contains(button) || !box.clientHeight || button.getAttribute('aria-expanded')!==String(opening)) return;
      const boxTop=box.getBoundingClientRect().top;
      const top=button.getBoundingClientRect().top-boxTop;
      const first=turn.querySelector<HTMLElement>('.entry-expert:not(:empty)');
      if (opening && first && first.getBoundingClientRect().top<boxTop-4) {
        remember(button,box,offset);
        first.focus({preventScroll:true});
        first.scrollIntoView({block:'start',behavior:'instant'});
      } else if (!opening || top>box.clientHeight-button.offsetHeight) {
        box.scrollTop+=top-Math.max(0,Math.min(offset,box.clientHeight-button.offsetHeight-8));
      }
    });
  };
  const jump:Jump = (target,from) => {
    const box = scroll.current;
    const key=originKey(target);
    const pointsTo=(node:HTMLElement)=>node.dataset.origin===key || node.dataset.summaryOrigin===key;
    const matches=[...(box?.querySelectorAll<HTMLElement>('[data-origin]') ?? [])]
      .filter(pointsTo);
    if (matches.length!==1 || !box) { void message.info('原消息暂时无法打开，已保留引用位置。'); return; }
    const [original]=matches;
    cancelJump();
    follow.current=false;
    remember(from,box);
    // Routine checks may be absent in the reading view. Reveal this exact
    // turn, not a same-named speaker in another turn.
    if (!original.childElementCount) {
      autoExpand.current=true;
      try { original.closest('.turn-block')?.querySelector<HTMLButtonElement>('.group-expand[aria-expanded="false"]')?.click(); }
      finally { autoExpand.current=false; }
    }
    const show=original.querySelector<HTMLButtonElement>('button[data-expand="true"]');
    show?.click();
    frame.current=window.requestAnimationFrame(()=>{
      frame.current=undefined;
      if (!box.contains(original) || !pointsTo(original) || !original.childElementCount) {
        void message.info('原消息暂时无法打开，已保留引用位置。'); return;
      }
      for (const details of original.querySelectorAll<HTMLDetailsElement>('details[data-version],details[data-original]')) details.open=true;
      const matches=target.meal_date ? [...original.querySelectorAll<HTMLElement>('[data-meal]')]
        .filter(t=>t.dataset.meal===target.meal_date+'/'+target.meal_slot) : [];
      const meal=matches.length===1 ? matches[0] : undefined;
      if (target.meal_date && !meal) void message.info('未能定位到唯一餐次，已打开对应的原消息。');
      const focus=meal || original;
      follow.current=false;
      focus.focus({preventScroll:true});
      flash(focus);
      focus.scrollIntoView({block:meal ? 'center':'start',behavior:'instant'});
    });
  };
  const back = () => {
    const box = scroll.current;
    const prev = locations.at(-1);
    if (!prev || !box) return;
    cancelJump();
    setLocations(items=>items.slice(0,-1));
    // The final snapshot can remount a bubble. Only reattach to the exact
    // source message and destination, never to the first similar quote.
    let button=prev.button;
    if (!box.contains(button) || button.dataset.target!==prev.target) {
      const matches=prev.message && prev.target ? [...box.querySelectorAll<HTMLElement>('[data-target]')]
        .filter(node=>node.dataset.target===prev.target &&
          node.closest<HTMLElement>('[data-message]')?.dataset.message===prev.message) : [];
      if (matches.length!==1) { void message.info('上次的位置已改变，可返回最新消息。'); return; }
      button=matches[0];
    }
    follow.current=false;
    // Removing the previous highlight can hide a historical meal's caption.
    // Measure after focus and highlight have settled, including that change.
    for (const parent of box.querySelectorAll<HTMLDetailsElement>('details:not([open])'))
      if (parent.contains(button)) parent.open=true;
    button.focus({preventScroll:true});
    flash(button);
    // On return the viewport may be shorter (soft keyboard or resized pane).
    // Keep the source visible without moving it when the old offset still fits.
    const rect=button.getBoundingClientRect();
    const maxTop=box.clientHeight-rect.height-8;
    // 展开原件会改变降级结果的高度。两者能同屏时，不让失败说明滚到顶栏后面。
    const heading=button.closest('.team-result')?.querySelector(':scope > strong')?.getBoundingClientRect();
    const minTop=heading && heading.height ? rect.top-heading.top+8 : 0;
    const offset=Number.isFinite(maxTop) && box.clientHeight>0
      ? Math.max(0,minTop<=maxTop ? minTop : 0,Math.min(prev.top,maxTop)) : prev.top;
    box.scrollTop+=rect.top-box.getBoundingClientRect().top-offset;
  };
  const clear=()=>{
    cancelJump();
    window.clearTimeout(timer.current);
    if (lit.current) delete lit.current.dataset.highlight;
    lit.current=null;
    if (locations.length) setLocations([]);
  };
  return {jump, clear, toggleReading, back:locations.length>0 && <button type="button" onClick={back}
    className="outline-btn group-back" aria-label="返回刚才的位置" title="返回刚才的位置">
    <ArrowLeft size={16} aria-hidden/><span>返回</span></button>};
}

export function MentionText({text}:{text:string}) {
  return <>{mentionParts(text).map((part,i)=>part.expert
    ? <strong key={i} className="group-mention">{part.text}</strong>:part.text)}</>;
}

export function Citation({item,jump,later,round,original,modern}:{item:GroupReference;jump:Jump;later?:GroupCard['status'];round?:number;original?:GroupCard;modern?:boolean}) {
  const author=displayAuthor(item,modern);
  const state=groupStatus[item.state];
  const now=later && groupStatus[later];
  const status=now ? (state ? '发送时'+state+' · ' : '')+'现'+now : state;
  const subject=!item.unverified_risk && (!later || later==='replaced') && draftSubject(item,original);
  const label=[round && '第'+round+'轮',author,item.version && '第'+item.version+'版',subject && status,
    item.reviewed_unchanged && '已复核未改动'].filter(Boolean).join(' · ');
  const summary=item.unverified_risk ? '待核实 · 不能作为运动许可'
    : item.meal ? mealName(item.meal,!state && !now)
    : !state && !now && item.excerpt ? shortText(item.excerpt) : '查看原消息';
  return <button className="group-quote own-quote" data-target={jumpKey(item)} type="button"
    title={label+' · 定位原消息'} onClick={e=>jump(item,e.currentTarget)}>
    <span>{author}：{subject ? <>{subject} · {later==='replaced' ? '已调整' : '当时待核对'}</>
      : <>{status && <em>{status} · </em>}{summary}</>}</span>
  </button>;
}

export function SynthesisLinks({rows,thread,sid,jump}:{rows:ChatMessage[];thread:GroupThread;sid:string;jump:Jump}) {
  const links=contributionLinks(rows,thread,sid);
  if (links.length<2) return null;
  return <span className="summary-links" role="group" aria-label="本轮讨论，点按查看原消息">
    {links.map(({card,target,label})=>
      <button key={card.role} type="button" data-target={jumpKey(target)} onClick={e=>jump(target,e.currentTarget)}
        title={'查看'+label+'的原消息'} aria-label={'查看本轮'+label+'，第'+card.version+'版'}>
        {card.source==='expert' ? <ExpertAvatar expertId={card.role} size={21} muted ring={false}/>
          : <ClipboardCheck size={14} aria-hidden/>}
        {label}<ArrowUpRight size={12} aria-hidden/>
      </button>)}
  </span>;
}

export function ReplyButton({draft,send}:{draft:GroupDraft;send?:Respond}) {
  if (!send) return null;
  const name=draft.author+(draft.target.version ? '第'+draft.target.version+'版':'');
  return <button className="group-reply" type="button" aria-label={'回复'+name} onClick={()=>send(draft)}>
    <Reply size={14} aria-hidden/>回复</button>;
}

function Versions({card,archived,send,draft,detail}:{card:GroupCard;archived:boolean;send?:Respond;draft:GroupDraft;detail?:ReactNode}) {
  const {meals=[],actions=[]}=card;
  if (!(meals.length || actions.length) || ['held','withdrawn'].includes(card.status)) return null;
  return <details className="group-version" data-version={card.version}>
    <summary>{meals.length ? <Utensils size={14}/> : <CalendarDays size={14}/>}
      {meals.length ? '餐单 · '+meals.length+' 餐' : '行动安排 · '+actions.length+' 项'}
      {archived ? card.status!=='replaced' && <small>仅供回看</small>
        : card.status==='draft' && <small>尚未发布</small>}
      <ChevronDown size={15}/></summary>
    <div className="group-version-body">
      <small>第{card.version}版</small>
      {archived && <p>这份记录仅供回看，现行安排请查看最近核对的工作台。</p>}
      {meals.map((meal,index)=><div key={index} tabIndex={-1} data-meal={meal.date+'/'+meal.slot}
        className={'group-version-row'+(meal.changed && !meal.pending ? ' changed':'')}>
        <div><b>{mealName(meal)}</b>{meal.changed && !meal.pending && <strong>有调整</strong>}
          {meal.title && <span>{meal.title}</span>}
          {archived && <span className="meal-origin">{card.status==='replaced' ? '旧餐单 · 已有新版'
            : draft.reviewed ? '原餐单 · 后续已复核' : '历史餐单 · 仅供回看'}</span>}</div>
        {send && <button type="button" aria-label={'回复'+mealName(meal,false)} onClick={()=>send({...draft,
          target:{...draft.target,meal_date:meal.date,meal_slot:meal.slot}})}><Reply size={14}/>{meal.pending ? '追问' : '这餐'}</button>}
      </div>)}
      {actions.map((action,i)=><div key={i} className="group-version-row">
        <div><b>{action.date ? formatDateLabel(action.date)+' ' : ''}{action.start}–{action.end}</b><span>{action.title}</span></div>
      </div>)}
      {detail}
    </div>
  </details>;
}

export function GroupStatement({entry,card,sid,rows,thread,full,jump,send,body,hold,old,reviewed,task,sole,onSource,onReview,onMeals,pausedHistory,stopReceipt,pauseRecord,checking,stoppedLinks,roundOf,summary,covered,inProgress,timeReview,stopLevel,menuPreview,showPending}:{
  entry:ChatMessage;card:GroupCard;sid:string;rows:ChatMessage[];thread:GroupThread;full:boolean;
  jump:Jump;send?:Respond;body:ReactNode|((content:string)=>ReactNode);summary?:string;covered?:boolean;hold:boolean;old:boolean;reviewed?:boolean;task?:string;sole?:boolean;
  onSource?:()=>void;onReview?:()=>void;onMeals?:()=>void;pausedHistory?:boolean;stopReceipt?:boolean;checking?:boolean;
  pauseRecord?:PauseRecord;
  inProgress?:boolean;timeReview?:boolean;
  stopLevel?:string;menuPreview?:boolean;showPending?:boolean;
  stoppedLinks?:ReadonlyMap<string,'held'|'historical'>;
  roundOf?:(target?:ReplyTarget)=>number|undefined;
}) {
  const [open,setOpen]=useState(false);
  const {message}=AntdApp.useApp();
  const target=originOf(entry,sid)!;
  const author=speakerName(card);
  const review=card.source==='review';
  const historical=old || card.status==='replaced' || card.status==='withdrawn' || card.status==='historical';
  const projected=usesPublication(thread);
  const partial=projected && card.verification==='partial';
  const withheld=hold || card.status==='held' || card.status==='withdrawn' || card.blocked ||
    projected && (!entry.content || entry.content!==publicText(card));
  const receipt=review && card.role==='nutritionist' && card.status==='published' && card.reviewed_from;
  const cited=receipt && thread.reply?.state==='published' && originKey(receipt)===originKey(thread.reply)
    ? thread.reply.meal : undefined;
  const matchesMeal=cited && card.meals?.filter(m=>m.date===cited.date && m.slot===cited.slot);
  const focus=matchesMeal && matchesMeal.length===1 ? matchesMeal[0] : undefined;
  const fromRound=receipt && roundOf?.(receipt);
  const draft=draftFor(entry,focus ? {...target,meal_date:focus.date,meal_slot:focus.slot}:target,card,old);
  if (reviewed) draft.reviewed=true;
  const relations=relatedRows(card,rows,thread,sid,stoppedLinks);
  const changes=timeChanges(card,thread);
  const collision=relations.some(r=>r.relation==='conflict');
  const answer=relations.some(r=>r.relation==='response');
  const automated=card.source!=='expert';
  const label=automated ? resultName(card.role) : author;
  const caption=projected && card.discussion && !changes.length
    ? answer || entry.revised ? '回应' : '' : answer || entry.revised || changes.length ? '已调整' : '';
  if (stopLevel && !withheld && !historical && inProgress && card.role==='fitness_schedule' && card.source==='tool')
    return <aside role="alert" className="team-result safety">
      <strong><ShieldAlert size={16} aria-hidden/>{stopLevel==='emergency' ? '紧急安全提醒' : '运动已暂停'}</strong>
      <div className="markdown">{typeof body==='function' ? body(entry.content) : body}</div>
    </aside>;
  if (withheld && inProgress && !old && !card.blocked && card.role==='nutritionist' &&
      card.status==='draft' && !!card.meals?.length)
    return <div className="group-hold" role="note"><Utensils size={15}/>
      <span>{menuPreview ? '餐食可预览，餐时和出行安排仍待确认' : '原餐单待按新情况核对，先别照旧执行'}</span>
    </div>;
  // 未通过安全检查的文字不因展开或跳转而复现。替换过的早期方案保留可追溯的原件。
  // 饮食可以单独发布，插话前的原文仍可能包含运动建议。只链接本轮核准餐单。
  if (withheld && onMeals && !old && card.role==='nutritionist' && card.status==='published'
      && !card.blocked && !!card.meals?.length)
    return <button type="button" className="group-check" onClick={onMeals}>
      <Utensils size={15}/><span>餐食已单独核对，查看餐单</span><ArrowUpRight size={14}/>
    </button>;
  // 旧的有效行动可以被定位和追问，不能把动作、通勤时间或计划原文重新带进消息。
  if (pausedHistory && old && card.role==='fitness_schedule' && !card.blocked
      && (card.status==='published' || card.status==='opinion') && !review)
    return <div className="group-hold paused-history" role="note">
      <History size={15}/><span>{draft.author}的安排已暂停，请勿沿用</span>
      {send && <button className="group-reply" type="button" aria-label={'追问已暂停的'+draft.author+'第'+card.version+'版'}
        onClick={()=>send({...draft,status:'held',excerpt:'',meals:undefined,target})}><Reply size={14}/>追问</button>}
    </div>;
  // 多专业的旧发言可能同时包含去教室、取餐等步行指引。只保留可追溯的餐位与版本。
  if (pausedHistory && old && !withheld && card.role!=='fitness_schedule')
    return <div className="paused-record">
      <div className="group-hold" role="note"><History size={15}/>
        <span>{label} · {card.meals?.length
          ? '仅回看当时餐次，出行需另行确认' : '当时意见，后续运动条件已变'}</span>
      </div>
      {card.meals?.length ? <Versions card={card} archived draft={draft} send={review && !receipt ? undefined:send}/> : null}
    </div>;
  if (withheld && !historical && !card.blocked && stopReceipt && pauseRecord
      && pauseRecord.version===card.version && pauseRecord.role===card.role && pauseRecord.source===card.source) {
    const title = label;
    const note = pauseRecord.kind==='menu' ? pauseRecord.meals+' 餐已复核，仅供回看'
      : pauseRecord.kind==='risk' ? '本轮已采纳风险判断，依据见工作台' : '运动已暂停，详见本轮安全提醒';
    return <div className="group-hold" role="note">
      <ClipboardCheck size={15}/><span>{title} · {note}</span>
    </div>;
  }
  if (withheld) return <div className="group-hold" role="note">
    <History size={15}/><span>{label} · {card.blocked ? '原答复未通过核对，不予展示'
      : card.status==='withdrawn' ? '已撤回，请勿沿用'
      : card.role==='risk_auditor' && card.status==='replaced' ? '旧判断已修订，请勿沿用'
      : card.status==='replaced' ? '第'+card.version+'版已被修订，请看后续版本'
      : stopReceipt && card.role==='fitness_schedule'
        ? '运动已暂停，详见本轮安全提醒' : '相关建议已暂停，请勿沿用'}</span>
  </div>;
  const riskCheck=card.role==='risk_auditor' && card.background;
  const unverified=riskCheck && card.risk_basis!==true;
  if (unverified) draft.excerpt='【待核实】仅供回看，不能作为运动许可。';
  const background=riskCheck && !entry.revised && !relations.length && ['opinion','draft'].includes(card.status);
  const routine=review && !collision && !answer && !checking && !pausedHistory &&
    (card.status==='published' || card.status==='draft' && inProgress && !old) &&
    ((card.role==='nutritionist' && (!!receipt || card.status==='draft') &&
        entry.content.trim()==='已按当前条件复算上轮餐单，餐次未改动。') ||
      (card.role==='fitness_schedule' && /^已按新餐时复核，原有 \d+ 个训练动作和时间全部保留。$/.test(entry.content.trim())));
  if (!full && !partial && (routine || covered)) return null;
  // Keep the safety limit visible. An unverified background opinion is
  // never a new instruction, including when opened via a quote.
  if (background && !full && !open) return <button type="button" className="group-check risk-check"
    aria-expanded={false} data-expand="true" onClick={()=>setOpen(true)}>
    <ClipboardCheck size={14}/><span>{unverified ? '安全条件待核实' : '已核对所引依据'}
      {unverified && timeReview && <> · 仅核对时间，<span className="risk-limit">不能据此判断运动安全</span></>}
    </span>
    <ChevronDown size={13}/>
  </button>;
  const copy=async()=>{
    try {await navigator.clipboard.writeText(entry.content); void message.success('已复制回复');}
    catch {void message.warning('无法访问剪贴板，请手动选择文字');}
  };
  const selected=!sole && !checking && !historical && summary
    ? distinctOpinion(entry,card,rows,thread,summary) : undefined;
  const foldedOriginal=card.status==='replaced' && !card.discussion && !collision && !automated && card.role!=='risk_auditor'
    && !!(card.actions?.length || card.meals?.length);
  const collapsed=!full && !open && !!(selected || foldedOriginal);
  const primary=relations.filter(r=>r.relevant>0).sort((a,b)=>b.relevant-a.relevant)[0];
  const other=relations.filter(r=>r!==primary);
  const quote=primary && <button className="group-quote" type="button" data-relation={primary.relation}
    title={primary.title+' '+primary.name+' · 定位原消息'} data-target={jumpKey(primary.target)}
    onClick={e=>jump(primary.target,e.currentTarget)}>
    <span>{primary.author}：{!full && primary.excerpt || primary.hint}</span>
  </button>;
  const receiptTarget=receipt && (focus ? {...receipt,meal_date:focus.date,meal_slot:focus.slot}:receipt);
  const provenance=full && <div className="group-provenance">
    <span>{label} · 第{card.version}版{automated ? review ? ' · 后台复核' : ' · 工具计算' : ''}
      {reviewed && ' · 已复核原餐单'}{historical && ' · 仅供回看'}</span>
    {task && !stoppedLinks?.size && <p className="group-task">{task}</p>}
    {receiptTarget && <button type="button" data-relation="review" data-target={jumpKey(receiptTarget)}
      onClick={e=>jump(receiptTarget,e.currentTarget)}>
      复核自 {fromRound ? '第'+fromRound+'轮' : '上轮'}餐单 · 第{receiptTarget.version}版
      {focus && ' · '+mealName(focus)}<ArrowUpRight size={13} aria-hidden/>
    </button>}
    {other.map(({target,title,name,hint,relation},i)=><button type="button" key={i}
      data-relation={relation} data-target={jumpKey(target)} onClick={e=>jump(target,e.currentTarget)}>
      {title} {name} · {hint}<ArrowUpRight size={13} aria-hidden/>
    </button>)}
  </div>;
  const controls=<div className="response-actions">
    {(selected || foldedOriginal || background) && !full && !sole &&
      <button type="button" className="show-original" aria-expanded={open} data-expand={collapsed}
        onClick={()=>setOpen(value=>!value)}>{open ? '收起原文' : '展开原文'}<ChevronDown size={13}/></button>}
    {(!review || receipt) && <ReplyButton send={send} draft={draft}/>}
    {!review && onSource && <button type="button" onClick={onSource}>本轮依据</button>}
    {!review && onReview && <button type="button" onClick={onReview}>回看这轮工作台</button>}
    {!review && !checking && !unverified && !partial && !(projected && (historical || card.pending_check || card.status==='draft')) &&
      <button type="button" className="icon-only"
      aria-label={automated ? '复制'+label+'结果' : '复制'+author+'回复'} onClick={copy}><Copy size={13}/></button>}
  </div>;
  // Only omit the known tool handoff instruction in the main transcript.
  // Its original wording and every unresolved condition remain inspectable.
  const handoff=rescheduleNotice;
  // 只合并工具自动附加的同义尾句。保留核算过程、限制和专家原话，完整讨论仍展示草稿。
  const compact=timeReview && inProgress && !full && !checking && !historical && !pausedHistory &&
    card.role==='fitness_schedule' && card.status==='draft' && !collision && !answer;
  const text=automated && collision && !full && entry.content.endsWith(handoff) && entry.content.length>handoff.length
    ? entry.content.slice(0,-handoff.length)
    : compact && card.source==='tool' ? timeReviewReading(entry.content,true) : collapsed && selected || entry.content;
  const separator='\n\n> **餐单核对记录**\n>\n';
  const cut=card.role==='nutritionist' && typeof body==='function' ? text.indexOf(separator) : -1;
  const prose=<div className="markdown group-prose">{typeof body==='function' ? body(cut>0 ? text.slice(0,cut) : text) : body}</div>;
  const detail=cut>0 && typeof body==='function' && !(foldedOriginal && collapsed) && <details className="calculation-receipt">
    <summary>查看餐单核对记录</summary><div className="markdown">{body(text.slice(cut+separator.length))}</div>
  </details>;
  // A completed time-only revision already shows the before/after row.
  // Keep its redundant receipt in the meal details. Never fold an unknown
  // price, different food, other notice, or an unresolved condition with it.
  const attach=!!detail && !full && !automated && !!changes.length && card.status==='published' &&
    text.slice(cut+separator.length).trim().split('\n').every(line=>changes.some(change=>
      change.index!=null && line==='> - '+change.date+' 第 '+(change.index+1)+' 餐从 '+change.before+
        ' 调整为 '+change.after+'，费用不变。原餐食保留。'));
  const content=<>
    {partial && <div className="group-unverified" role="note">
      <strong>{partialMealNotice}</strong>
      待定餐次的候选时间请勿照用，其他餐次请查看餐单。
    </div>}
    {riskCheck && !unverified && <p className="group-task">只核对了所引依据，不代表所有活动都安全。</p>}
    {unverified ? <div className="group-unverified" role="note">
      <strong>待核实 · 仅供回看，不能作为运动许可</strong>
      <p className="group-task">这次查看未形成可独立核实的新结论，不能据此判断运动安全。</p>
      {prose}
    </div> : !(foldedOriginal && collapsed) && prose}
    {!(foldedOriginal && collapsed) && quote}
    {changes.length>0 && <div className="meal-changes">
      {changes.map((item,i)=><div key={i}>
        <span>{item.label}</span><span>{item.before} → <b>{item.after}</b></span></div>)}
    </div>}
    {!compact && (partial || !automated || full || !review && !collision && !summary) &&
      <Versions card={card} archived={historical} draft={draft} detail={attach && detail}
        send={review && !receipt ? undefined:send}/>}
    {!attach && detail}
    {provenance}
    {controls}
  </>;
  const inline=collision && !full && automated && !review && !checking && !unverified &&
    !text.includes('\n') && text.length<=90 && !/[#|>*]/.test(text);
  if (automated || background) return <aside className={'group-result'+(collision ? ' collision':'')+(inline ? ' inline-conflict':'')} role="note">
    <div className="result-title">{compact ? label+' · 待确认' : automated ? label+(collision ? '发现冲突' :
      review && card.role==='nutritionist' ? '核对' : '结果') : author+'的核对意见'}
      {card.status==='draft' && !compact && ' · 尚未发布'}
      {checking ? ' · 上轮运动待核对' : historical && !collision && ' · 仅供回看'}
    </div>
    {content}
  </aside>;
  const supporting=!projected && !!summary && !sole && card.status==='opinion' && card.role!=='risk_auditor' && !full;
  return <article aria-label={author+'第'+card.version+'版'} className={'group-statement'+(supporting ? ' supporting' : '')}>
    <ExpertAvatar expertId={card.role} size={32} muted ring={false}/>
    <div className="group-speech">
      <div className="group-heading">
        <b>{author}</b>
        {projected && card.mention && card.mention!==card.role &&
          <span className="peer-mention">@{teamName(card.mention)}</span>}
        {card.status==='replaced' ? <em>原建议已调整，请勿沿用</em>
          : checking ? <em>上轮运动待核对</em>
          : card.status==='draft' && !compact ? <em>{projected ? '草稿 · 尚未发布' : '待核对'}</em>
          : projected && historical ? <em>历史消息 · 仅供回看</em>
          : partial ? null
          : projected && card.verification==='timing' ? <span>仅核对外食时段，菜品和费用未知</span>
          : projected && card.verification==='verified' ? <span>已核对发布</span>
          : caption && <span>{caption}</span>}
        {showPending && <em>部分信息待核实</em>}
        {card.reference_only && <em>一般参考 · 未发布计划</em>}
      </div>
      {content}
    </div>
  </article>;
}
