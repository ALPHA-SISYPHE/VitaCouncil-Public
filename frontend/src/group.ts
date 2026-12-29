import { teamName } from './constants';
import { mentionNames } from './mentions';
import { hasStrike } from './markdownRanges';
import { hasPublication, partialMealNotice, publicOpinion, publicText, referenceMeals, usesPublication } from './groupPublication';
import { planWeekday } from './planFacts';
import { formatDateLabel, WEEKDAY_LABELS } from './utils';
import type { ChatMessage, DispatchEvent, GroupCard, GroupDraft, GroupMealReference, GroupReference, GroupSlot,
  GroupStatus, GroupThread, ReplyTarget } from './types';

const labels:Record<GroupSlot,string> = {breakfast:'早餐',lunch:'午餐',dinner:'晚餐'};
export const groupStatus:Partial<Record<GroupStatus,string>> = {
  draft:'待核对',replaced:'已有新版',withdrawn:'已撤回',held:'已暂停',historical:'历史版本',
};

export function mealName(meal:GroupMealReference, time=true) {
  const week=planWeekday(meal.date);
  return formatDateLabel(meal.date)+' '+(week ? WEEKDAY_LABELS[week] : '')+labels[meal.slot]+
    (!time ? '' : meal.pending ? ' · 餐时待定' : ' '+meal.start+'–'+meal.end);
}

export function shortText(text:string, limit=76) {
  if (text.includes('体检报告（')) return '体检报告 · 打开原消息查看';
  // 截首行前检查原文，避免跨行删除线的结束符被截掉后把撤回内容当成建议。
  if (hasStrike(text)) return '查看原消息';
  // 标题可能限定整张列表。只去掉标记，不跳过标题去摘第一条动作。
  // 旧引用里换行可能已压成空格，表格和工具附录仍不属于原话预览。
  const first=text.split('> **餐单核对记录**')[0].trim().split(/\r?\n/,1)[0]
    .replace(/^(?:>\s*)*(?:#{1,6}\s+|[-*+]\s+)?/,'').split(/\s+\|(?=[^|]*\|)/,1)[0];
  if (/^(?:\||[=-]{3,}\s*$|\x60{3})/.test(first)) return '查看原消息';
  const plain=first.replace(/!?\[([^\]]+)\]\([^)]+\)/g,'$1').replace(/\*\*|__|\x60/g,'')
    .replace(/\s+/g,' ').trim();
  if (!plain) return '查看原消息';
  const chars=Array.from(plain);
  if (chars.length<=limit) return plain;
  const start = chars.slice(0,limit).join('');
  const sentence = start.match(/^.*[。！？!?]/)?.[0];
  return sentence || start.trimEnd()+'…';
}

/** 定位只用原轮次及原始键，不能用姓名、片段、版本号之一替代原件。 */
export function originKey(ref:ReplyTarget) {
  return JSON.stringify([ref.session_id,ref.kind,ref.artifact_id,ref.version,ref.change_index]);
}

/** Display numbers use the same order as the question menu. Never send a
 * number as an identifier, or infer one from the speaker, text or version. */
export function turnNumbers(turns:ChatMessage[][], latest?:string|null) {
  const index=new Map<string,number>();
  let n=0;
  for (const [i,rows] of turns.entries()) {
    const question=rows[0];
    if (question?.role!=='user') continue;
    n++;
    const sid=i===turns.length-1 ? latest ?? question.turnSessionId : question.turnSessionId;
    if (sid) index.set(sid,index.has(sid) ? 0 : n);
  }
  return (target?:ReplyTarget)=>target && index.get(target.session_id) || undefined;
}

export function originOf(row:ChatMessage, sid:string):ReplyTarget | undefined {
  if (row.role==='user') return {kind:'question',session_id:sid};
  if (row.role==='condition' && row.changeIndex!=null)
    return {kind:'condition',session_id:sid,change_index:row.changeIndex};
  if (row.role==='expert' && row.artifactId && row.version)
    return {kind:'expert',session_id:sid,artifact_id:row.artifactId,version:row.version};
}

export function resultName(role:GroupCard['role']) {
  return role==='nutritionist' ? '餐单' : role==='fitness_schedule' ? '日程核算' : '安全核验';
}

export function speakerName(card:GroupCard) {
  return hasPublication(card) ? teamName(card.role) : mentionNames[card.role];
}

export function displayAuthor(ref:GroupReference, modern=false) {
  if (ref.author==='user') return ref.kind==='condition' ? '你的补充' : '你';
  if (ref.author==='system') return '本轮结果';
  if (ref.author==='coordinator') return 'VitaCouncil';
  if (ref.source==='review' || ref.source==='tool') return resultName(ref.author);
  return modern ? teamName(ref.author) : mentionNames[ref.author];
}
export function draftFor(row:ChatMessage, target:ReplyTarget, card?:GroupCard, historical=false):GroupDraft {
  const author=target.kind==='summary' ? (row.replySource==='team_model'||row.replySource==='coordinator' ? 'VitaCouncil':'本轮结果')
    :card ? card.source==='expert' ? speakerName(card) : resultName(card.role)
    :target.kind==='condition' ? '你的补充' : '你';
  const meals=referenceMeals(card);
  const changed=meals?.filter(m=>m.changed);
  const meal=meals?.length===1 ? meals[0] : changed?.length===1 ? changed[0] : undefined;
  const content=hasPublication(card) ? publicText(card) : row.content;
  const status=historical && !groupStatus[card?.status ?? 'context'] ? 'historical' : card?.status ?? 'context';
  return {author, excerpt:groupStatus[status] || !content ? '' :
      card?.verification==='partial' ? partialMealNotice :
      card?.pending_check ? '部分信息待核实，请查看原消息' : shortText(content), status, meals,
    origin:card?.role ?? (target.kind==='summary' ? author==='VitaCouncil' ? 'coordinator':'system' : 'user'),
    source:card?.source,
    target:meal && !target.meal_date && !target.meal_slot
      ? {...target,meal_date:meal.date,meal_slot:meal.slot} : target};
}

/** 发送后到首次快照间只作界面回显。网络请求始终只携带 target。 */
export function draftReference(draft:GroupDraft):GroupReference {
  const {target,meals}=draft;
  return {...target, author:draft.origin ?? 'system',source:draft.source,
    state:draft.reviewed && draft.status==='historical' ? 'draft' : draft.status, excerpt:draft.excerpt,
    meal:meals?.find(m=>m.date===target.meal_date && m.slot===target.meal_slot)};
}

export function referenceOf(row:ChatMessage, thread:GroupThread) {
  if (row.role==='user') return thread.reply ?? row.citation;
  if (row.role==='condition') return (row.changeIndex!=null ? thread.change_replies?.[row.changeIndex] : undefined) ?? row.citation;
}

// 引用反映发送那一刻。只在同轮同一原件的卡片上读取后续状态，不按角色猜测版本。
export function referenceCard(ref:GroupReference, sid?:string|null, thread?:GroupThread|null) {
  if (!sid || ref.session_id!==sid || ref.kind!=='expert' || !ref.artifact_id || !ref.version) return;
  const card=thread?.cards[ref.artifact_id];
  if (card && card.version===ref.version && card.role===ref.author &&
      (!ref.source || ref.source===card.source)) return card;
}

/** 引用里可能缓存了发送当时的摘录。新协议只从能唯一定位的公开原件重取，
 * 失效或缺失时仍保留点按定位所需的指针，绝不从缓存推断正文或安排。 */
export function publicReference(item:GroupReference,turns:ChatMessage[][],strict:boolean):
  {item:GroupReference;modern:boolean;card?:GroupCard}|undefined {
  if (item.kind!=='expert' && item.kind!=='summary') return;
  const origins=turns.filter(rows=>rows[0]?.turnSessionId===item.session_id);
  const modern=origins.some(rows=>usesPublication(rows[0].thread));
  if (!strict && !modern) return;
  const rows=origins.length===1 ? origins[0] : undefined;
  const question=rows?.[0],thread=question?.thread;
  const pointer={...item,excerpt:undefined,meal:undefined};
  if (!rows || !question || thread?.protocol!==2) return {item:pointer,modern};
  if (item.kind==='summary') {
    // 总答也可能恰好重述一条专业意见。只有独立的本轮总控答复能产生自己的摘要。
    if (item.author!=='coordinator' || !['team_model','coordinator'].includes(question.replySource ?? '') ||
        !question.summary || !item.excerpt || groupStatus[item.state]) return {item:pointer,modern};
    const partial=Object.values(thread.cards).some(card=>card.verification==='partial' &&
      publicText(card).trim()===question.summary!.trim());
    return {item:{...pointer,excerpt:partial ? partialMealNotice : shortText(question.summary)},modern};
  }
  const card=referenceCard(item,question.turnSessionId,thread);
  const source=rows.filter(row=>row.role==='expert' && row.artifactId===item.artifact_id &&
    row.version===item.version && row.expertId===item.author);
  if (!card || item.source!==card.source || source.length!==1 || !source[0].content || source[0].content!==publicText(card) ||
      source[0].superseded || card.status==='replaced' || card.status==='withdrawn' || card.status==='held')
    return {item:pointer,modern};
  const risk=card.role==='risk_auditor' && !!card.background && !card.risk_basis;
  const matches=item.meal && referenceMeals(card)?.filter(m=>m.date===(item.meal_date ?? item.meal?.date) &&
    m.slot===(item.meal_slot ?? item.meal?.slot));
  const original=matches?.length===1 && matches[0];
  const meal=original && item.meal && original.date===item.meal.date && original.slot===item.meal.slot &&
    (card.verification==='partial' && original.pending || original.start===item.meal.start && original.end===item.meal.end) &&
    original.pending===item.meal.pending ? original : undefined;
  return {modern,card,item:{...item,meal,unverified_risk:item.unverified_risk || risk,
    excerpt:card.verification==='partial' ? partialMealNotice
      : card.pending_check ? '部分信息待核实，请查看原消息'
      : item.excerpt && !groupStatus[item.state] ? shortText(source[0].content) : undefined}};
}

export function laterState(ref:GroupReference, card?:GroupCard) {
  if (!card || ref.state==='held' || ref.state==='withdrawn') return;
  const now=card.blocked || hasPublication(card) && !publicText(card) &&
    !['withdrawn','replaced'].includes(card.status) ? 'held' : card.status;
  if (now!==ref.state && (now==='replaced' || now==='withdrawn' || now==='held')) return now;
}

/** A reply to a whole draft has no meal pointer and deliberately has no
 * excerpt. Identify the object without guessing a meal or replaying an old
 * time. Only use a card already matched by session, key, role and version. */
export function draftSubject(item:GroupReference, card?:GroupCard) {
  if (!card || card.blocked || item.state!=='draft' || item.meal || item.meal_date || item.meal_slot ||
      item.kind!=='expert' || item.author!==card.role || item.version!==card.version ||
      item.source && card.source!==item.source || !['draft','replaced','published'].includes(card.status)) return;
  if (card.role==='nutritionist' && card.meals?.length) {
    const unique=new Set(card.meals.map(m=>m.date+'/'+m.slot));
    if (unique.size===card.meals.length) return (card.status==='replaced' ? '原餐单' : '餐单')+'（'+unique.size+' 餐）';
  }
  if (card.role==='fitness_schedule' && card.actions?.length)
    return card.status==='replaced' ? '原活动安排' : '活动安排';
}

// For a single tool-reported overlap, keep the verbatim clause that prompted
// the revision. No shortening for multiple conflicts, shortages or exceptions.
const overlap=/^\d{4}-\d{2}-\d{2} 的(?:早餐|午餐|晚餐|用餐) \d{2}:\d{2}–\d{2}:\d{2} (与固定日程 \d{2}:\d{2}–\d{2}:\d{2} 重叠 \d+ 分钟。)$/;
export const rescheduleNotice='请营养师调整冲突的餐时，尽量保留原菜，我会再核对餐后运动间隔。';
function responseExcerpt(source:string) {
  const report=source.endsWith(rescheduleNotice) ? source.slice(0,-rescheduleNotice.length) : source;
  const match=overlap.exec(report);
  return match && '…'+match[1];
}

// 排期待定时，风控也可能先就活动条件表态。不能仅凭有没有一项已发布的运动来筛选。
export function pendingRiskOpinion(question:ChatMessage,rows:ChatMessage[]) {
  const thread=question.thread;
  return !!thread?.pending_plan?.length && rows.some(row=>{
    if (row.role!=='expert' || row.expertId!=='risk_auditor' || !row.artifactId) return false;
    const card=thread.cards[row.artifactId];
    return card?.role===row.expertId && card.version===row.version && card.source==='expert' && !card.blocked;
  });
}

/** Only an unchanged, published calculation already delivered in this same turn
 * can move underneath the answer. Return the WHOLE original, never first/last lines. */
export function calculationPreview(entry:ChatMessage,card:GroupCard,thread:GroupThread,summary?:string) {
  const reply=thread.reply;
  if (!summary || !reply || reply.kind!=='expert' || reply.state!=='published' || reply.unverified_risk ||
      (reply.author!=='nutritionist' && reply.author!=='fitness_schedule') ||
      card.role!=='fitness_schedule' || card.source!=='tool' || card.status!=='published' ||
      card.blocked || card.background || !card.actions?.length || entry.revised || entry.superseded ||
      card.links.some(link=>link.relation!=='uses') || !card.links.some(link=>{
        const other=link.artifact && thread.cards[link.artifact];
        return other && !other.blocked && other.role==='nutritionist' && other.source==='review' &&
          other.status==='published' && other.reviewed_from?.kind==='expert';
      })) return;
  // 限定只读核时的结构。正文必须已经交付实际间隔，且没有丢掉关键限制。
  const text=entry.content.trim();
  if (!text.endsWith('原安排没改。') || /[|#>]|待核|无法|不能|暂停|不适|风险|就医|警告|禁止|尚未|异常|勿|不得|不宜/.test(text)) return;
  const durations=[...text.matchAll(/(\d+)\s*分钟/g)].map(m=>Number(m[1]));
  const reported=[...summary.replaceAll('**','').matchAll(/(\d+)\s*分钟/g)].map(m=>Number(m[1]));
  if (!durations.length || !reported.includes(Math.max(...durations)) ||
      text.includes('间隔不等于休息') && !/(?:不|非|没)[^。！？\n]{0,18}(?:休息|空闲|能歇)/.test(summary)) return;
  return text;
}

/** 后备摘要有时逐行携带相同的核算结果。仅凭数值相同不能判定为重复。 */
export function repeatsCalculation(entry:ChatMessage,summary:string) {
  const text=entry.content.trim().replace(/\r?\n/g,'\n\n');
  return !!text && (summary.trim()+'\n\n').startsWith('**日程工具核对结果**\n\n'+text+'\n\n');
}

// 仅整理已逐字匹配的工具回执。金额超支、待确认项及其他未知段落一律原样保留。
const unchangedLine=/^(?:原有 \d+ 个餐位均保留。|\d+ 个训练动作的时间和内容都保留了。|餐费估计共 \*\*\d+(?:\.\d+)? 元\*\*，每天均在 \d+(?:\.\d+)? 元以内。)$/;
const marginLine=/^(.+?，(?:结束后 (\d+) 分钟开饭|[早午晚]餐结束 (\d+) 分钟后开始)。)((?:(?:运动前准备|运动后转场|餐前准备|餐后转场)(?:按计划|按你给的时间)预留 \d+ 分钟，扣除后最多剩 \d+ 分钟。){1,2})$/;
function finalMargin(line:string) {
  const found=marginLine.exec(line);
  if (!found) return line;
  const steps=[...found[4].matchAll(/([^。]+预留 (\d+) 分钟)，(扣除后最多剩 (\d+) 分钟。)/g)];
  let rest=Number(found[2] ?? found[3]);
  // 旧存档的各步余量必须逐笔相符，才能将中间值留给“查看计算依据”。
  for (const step of steps) {
    rest-=Number(step[2]);
    if (rest!==Number(step[4])) return line;
  }
  const last=steps.at(-1);
  return last ? found[1]+steps.map(s=>s[1].replace('按计划预留','按计划估计预留')).join('，')+'，**'+last[3]+'**' : line;
}

// 仅对确定性核算原句应用。正在处理的预览不声称计划已发布。
export function timeReviewReading(text:string,pending=false) {
  const lines=text.split(/\r?\n/);
  const last=lines.at(-1) ?? '';
  const comparison=last.match(/^饭[前后]的间隔更紧。(?=实际能歇多久、能否赶到还要看路程和准备时间。原安排没改。$)/)?.[0];
  if (comparison) lines[lines.length-1]=last.slice(comparison.length);
  const body=[...(comparison ? ['**'+comparison+'**'] : []),...lines.map(finalMargin)].join(pending && !comparison ? '\n':'\n\n');
  return pending ? body.replace(/。原安排没改。$/,'。') : body;
}

/** 摘要须来自本轮唯一已发布的核算，而且有直达完整原文的入口。 */
export function calculationReading(entry:ChatMessage,content:string,originalVisible=false) {
  if (!repeatsCalculation(entry,content)) return;
  const text=entry.content.trim().replace(/\r?\n/g,'\n\n');
  const extra=content.trim().slice(('**日程工具核对结果**\n\n'+text).length).trim().split(/\r?\n\r?\n/);
  // 展开时完整核算已在原件内。只去掉逐字相同的部分，保留费用和任何附加限制。
  if (originalVisible) return extra.join('\n\n');
  const keep=extra.filter(p=>p && !unchangedLine.test(p));
  return [timeReviewReading(entry.content.trim()),...keep].join('\n\n');
}

/** 仅恢复本轮实际引用的已发布原件，不推算同名活动或替用户换到更新的一版。 */
export function retryCalculationDraft(turns:ChatMessage[][], latest:GroupThread, reviewed:ReadonlySet<string>,
  stopped:ReadonlyMap<string,'held'|'historical'>):GroupDraft|undefined {
  const ref=latest.reply;
  if (!ref || ref.kind!=='expert' || ref.state!=='published' || ref.unverified_risk || !ref.source ||
      !ref.artifact_id || !ref.version || stopped.has(originKey(ref)) || latest.pending_plan?.length ||
      !['nutritionist','fitness_schedule'].includes(ref.author)) return;
  const matches=turns.slice(0,-1).filter(rows=>rows[0]?.turnSessionId===ref.session_id);
  if (matches.length!==1) return;
  const rows=matches[0];
  const card=referenceCard(ref,rows[0].turnSessionId,rows[0].thread);
  const entries=rows.filter(m=>m.role==='expert' && m.artifactId===ref.artifact_id);
  if (entries.length!==1 || entries[0].expertId!==ref.author || entries[0].version!==ref.version ||
      entries[0].superseded || card?.status!=='published' || card.blocked ||
      turns.slice(turns.indexOf(rows)).some(t=>t.some(m=>m.id.startsWith('context-') || m.id.startsWith('safety-')))) return;
  const target:ReplyTarget={kind:ref.kind,session_id:ref.session_id,artifact_id:ref.artifact_id,version:ref.version};
  if (ref.author==='nutritionist') {
    const meals=card.meals?.filter(m=>m.date===ref.meal_date && m.slot===ref.meal_slot);
    if (!reviewed.has(originKey(ref)) || meals?.length!==1 || meals[0].pending || ref.meal?.pending!==false ||
        ref.meal.date!==meals[0].date || ref.meal.slot!==meals[0].slot ||
        ref.meal.start!==meals[0].start || ref.meal.end!==meals[0].end) return;
    target.meal_date=ref.meal_date;
    target.meal_slot=ref.meal_slot;
  } else if (turns.at(-2)!==rows || !card.actions?.length || ref.meal || ref.meal_slot || ref.meal_date) return;
  return {...draftFor(entries[0],target,card,true),reviewed:ref.author==='nutritionist'};
}

const riskOrException=/就医|停[止练药]|疼|肿|胸|病|症|晕|医[院生嘱]|用药|过敏|风险|不适|受伤|禁[忌止]|(?<!能)不能|不可|不宜|不得|切勿|务必|除非|前提|尚未|待确认|不确定|警告|无效|失效|安全|没有|未能|无法|暂[缓停]|取消|调整[前后]|更正/;

/**
 * Older multi-person consultations often open with the same decision. Show
 * a whole actionable paragraph/list instead, only when a shared opening is
 * proven. Do not excerpt plans, risk, corrections, sole or short answers.
 * This is selection of original Markdown, not a generated paraphrase.
 */
export function distinctOpinion(entry:ChatMessage,card:GroupCard,rows:ChatMessage[],thread:GroupThread,summary:string) {
  if (usesPublication(thread) || card.source!=='expert' || card.background || card.blocked || card.status!=='opinion' ||
      card.role==='risk_auditor' || card.links.length || entry.revised || entry.superseded ||
      card.meals?.length || card.actions?.length || entry.content.length<160 || !summary ||
      rows.some(r=>r.role==='condition' || r.role==='system') || thread.pending_plan?.length ||
      riskOrException.test(entry.content) || hasStrike(entry.content) || /[|#>\x60]/.test(entry.content)) return;
  const peers=rows.filter(r=>{
    const peer=r.artifactId && thread.cards[r.artifactId];
    return r.role==='expert' && r!==entry && r.expertId!==entry.expertId && !r.reviewOnly && !r.superseded &&
      peer && peer.role===r.expertId && peer.version===r.version && peer.source==='expert' &&
      peer.status==='opinion' && !peer.blocked;
  });
  if (!peers.length) return;
  const parts=entry.content.trim().split(/\r?\n\s*\r?\n/);
  if (parts.length<3 || parts.some(p=>(p.match(/\*\*/g)?.length ?? 0)%2)) return;
  const clean=(s:string)=>s.replace(/[\p{P}\p{Z}*\s]/gu,'');
  const opening=clean(parts[0]);
  const shared=(s:string)=>{
    const text=clean(s),pieces=new Set<string>();
    for(let i=0;i<=opening.length-3;i++) {
      const gram=opening.slice(i,i+3);
      if(text.includes(gram)) pieces.add(gram);
    }
    return pieces.size>=4;
  };
  if (!shared(summary) && !peers.some(r=>shared(r.content))) return;
  // Prefer concrete steps or quantities over generic recommendations. Keep
  // provisos, corrections and all unique numeric facts with their context.
  const action=parts.slice(1).find(p=>/(?:^|\n)(?:[-*+] |\d+[.)] )/.test(p)) ??
    parts.slice(1).find(p=>/\d+\s*(?:分钟|小时|[千公毫]?克|次|组|米|份|元)/.test(p));
  if (!action || !/[。！？!]$/.test(action.replaceAll('**','').trim()) ||
      /^(?:不过|但是|相反|否则|也就是|而是|所以|因此|那样|后者|前者)/.test(action)) return;
  // Markdown often separates the lead-in from its list with a blank line.
  // Keep the entire sequence, including any conditions in the lead-in.
  const lead=parts[parts.indexOf(action)-1];
  const keepLead=/^(?:[-*+] |\d+[.)] )/.test(action) && /[：:]$/.test(lead.replaceAll('**','').trim());
  const selected=parts.filter(p=>p===action || keepLead && p===lead ||
    /\d|如果|若|否则|但[是要]|仅限|需确认|尚|待核|不应|不要|别|勿|切记|不建议|不推荐|必须|只能|避免|不用再/.test(p)).join('\n\n');
  if (selected.length<entry.content.length-45 && !selected.startsWith(parts[0])) return selected;
}

/** 停练可以发生在引用之后。只有父链内能定位到的原版才受影响，旧会话的同名作者不算。 */
export function pausedOrigins(turns:ChatMessage[][], beforeStop:Set<string>,
  current?:{sid?:string|null;thread?:GroupThread|null;stopped:boolean;reviewBeforeChange?:boolean}) {
  const stages=new Map<string,'held'|'historical'>();
  for (const [question,...rows] of turns) {
    const live=question===turns.at(-1)?.[0] ? current : undefined;
    const sid=live?.sid ?? question?.turnSessionId, thread=live?.thread ?? question?.thread;
    if (!question || !sid || !thread) continue;
    const previous=beforeStop.has(question.id) && (question.activityContext==='suggested' || pendingRiskOpinion(question,rows) ||
      rows.some(row=>row.role==='expert' && row.expertId==='fitness_schedule' && !row.reviewOnly));
    // 同轮停练后，补充之前的旧建议也不能经由引文重新出现。保留补充本身和新判断。
    const stopped=live ? live.stopped : question.activityContext==='stopped';
    if (!previous && !stopped && !live?.reviewBeforeChange) continue;
    const changedAt=rows.map(row=>row.role).lastIndexOf('condition');
    if (previous && question.summary) stages.set(originKey({kind:'summary',session_id:sid}),'held');
    for (const [index,row] of rows.entries()) {
      if (row.role!=='expert' || !row.artifactId || !row.version) continue;
      if (live?.reviewBeforeChange && !stopped && index>=changedAt) continue;
      const card=thread.cards[row.artifactId];
      if (!card || card.version!==row.version || card.role!==row.expertId) continue;
      if (!previous && index>changedAt && thread.activity_hold===true && publicOpinion(card) &&
          !row.superseded && !card.pending_check) continue;
      if (!previous && index>=changedAt && card.role!=='fitness_schedule') continue;
      stages.set(originKey(originOf(row,sid)!),card.role==='fitness_schedule' ||
        (stopped && card.role==='risk_auditor') ? 'held':'historical');
    }
  }
  return stages;
}

// 口头撤销和停止按钮共用一个停止回执。必须另有末次调度的明确撤销记录。
export function cancelledByChange(logs:DispatchEvent[], rows:ChatMessage[]) {
  const step=logs.at(-1), decision=step?.coordination;
  const index=decision?.change;
  return step?.action==='SYNTHESIZE_AND_STOP' && !step._local && !step.target_expert &&
    decision?.adoption==='cancelled' && decision.disposition==='cancel' &&
    typeof index==='number' && Number.isInteger(index) && index>0 &&
    rows.some(row=>row.role==='condition' && row.changeIndex===index-1);
}

/** 只沿相邻的真实复核指针标记原餐单。中间曾重做的餐单即使名字相同也不会相连。 */
export function reviewedOrigins(turns:ChatMessage[][], latest:GroupThread|undefined) {
  const found=new Set<string>();
  const menu=(thread?:GroupThread)=>{
    const all=Object.entries(thread?.cards ?? {}).filter(([,c])=>c.role==='nutritionist'
      && !c.blocked && c.status==='published' && c.meals?.length);
    return all.length===1 ? all[0] : undefined;
  };
  let current=menu(latest);
  for (let i=turns.length-2; i>=0 && current?.[1].source==='review' && found.size<23; i--) {
    const parent=turns[i][0];
    const old=menu(parent?.thread);
    const link=current[1].reviewed_from;
    if (!link || link.kind!=='expert' || !old || !parent.turnSessionId || link.session_id!==parent.turnSessionId
        || link.artifact_id!==old[0] || link.version!==old[1].version
        || turns[i].some(r=>r.id.startsWith('context-') || r.id.startsWith('safety-'))) break;
    found.add(originKey(link));
    current=old;
  }
  return found;
}

/** 只有完全相符的原始事件能产生关系预览。无原件的旧会话保留可读内容。 */
export function relatedRows(card:GroupCard, rows:ChatMessage[], thread:GroupThread, sid:string,
  stopped?:ReadonlyMap<string,'held'|'historical'>) {
  const projected=usesPublication(thread);
  return card.links.flatMap(link=>{
    const matches = link.relation==='change' ? rows.filter(m=>m.role==='condition' && m.changeIndex===link.change_index)
      : rows.filter(m=>m.role==='expert' && m.artifactId===link.artifact);
    const source=matches.length===1 ? matches[0] : undefined;
    if (!source) return [];
    const target = originOf(source,sid);
    if (!target) return [];
    const other = link.artifact ? thread.cards[link.artifact] : undefined;
    if (link.artifact && (!other || other.blocked || other.version!==source.version || other.role!==source.expertId)) return [];
    const author=other ? other.source==='expert' ? speakerName(other) : resultName(other.role) : '你';
    const name=other ? author+
      ' · 第'+other.version+'版'+(other.status==='replaced' ? ' · 已有新版' : '') : '你的补充';
    const pendingRisk=other?.background && other.role==='risk_auditor' && !other.risk_basis;
    const title=({conflict:'核对冲突',response:link.resolved ? '已回应' : '回应',uses:pendingRisk || other?.pending_check ||
      other?.verification==='partial' ? '参考' : '依据',revision:'修订自',change:'根据'} as const)[link.relation];
    const edits=card.meals?.filter(m=>m.changed && other?.meals?.some(o=>o.date===m.date && o.slot===m.slot));
    const changed=other?.meals?.filter(m=>m.changed);
    const point=thread.reply?.state==='published' && other?.reviewed_from &&
      (originKey(thread.reply)===originKey(other.reviewed_from) || thread.reply.reviewed_unchanged)
      ? thread.reply.meal : undefined;
    const focus=link.meal ?? (edits?.length===1 ? edits[0] : undefined)
      ?? (link.relation==='uses' ? point ?? (changed?.length===1 ? changed[0] : undefined) : undefined);
    const matchesMeal=focus && other?.meals?.filter(m=>m.date===focus.date && m.slot===focus.slot);
    const content=projected && other ? (source.content===publicText(other) ? source.content : '') : source.content;
    const retired=projected && other && (!content || other.status==='replaced');
    const original=!retired && matchesMeal?.length===1 ? matchesMeal[0] : undefined;
    // 修订关系独立于引用正文。旧版只交代冲突和版本，不复述被替换的建议或时刻。
    const revised=projected && other?.status==='replaced' && !other.pending_check &&
      !other.background && other.role!=='risk_auditor' && !stopped?.has(originKey(target)) &&
      !card.blocked && !!publicText(card);
    const topic=revised && link.relation==='conflict' && matchesMeal?.length===1 && !matchesMeal[0].pending
      ? mealName(matchesMeal[0],false)+'的时间冲突' : undefined;
    const history=revised && (link.relation==='conflict' ? (topic || '当时发现的冲突')+' · 原稿已修订'
      : link.relation==='response' ? (link.resolved && card.status==='published' ? '本次修订已解决当时的冲突' : '回应第'+other.version+'版意见')
      : link.relation==='revision' && card.role===other.role && card.version===other.version+1 ?
        '由第'+other.version+'版修订为第'+card.version+'版' : undefined);
    const hint=other?.role==='risk_auditor' && other.status==='replaced' ? '旧判断已修订，请勿沿用'
      :history ? history
      :retired || other && (stopped?.has(originKey(target)) || ['held','withdrawn'].includes(other.status)) ? '仅供回看，请勿沿用'
      :other?.pending_check ? '待核实，查看原消息'
      :original ? mealName(original) : other?.verification==='partial' ? partialMealNotice
      :other?.background && other.role==='risk_auditor'
        ? pendingRisk ? '安全条件待核实' : '查看所引依据' : shortText(content,56) || '查看当时记录';
    // A verified dependency is not necessarily a reply. Prefer real challenges and
    // responses, then changes from the user. Never promote routine review links.
    const inactive=other && (stopped?.has(originKey(target)) || ['held','withdrawn'].includes(other.status) ||
      projected && !content);
    const relevant=history && link.relation!=='revision' ? 4 : inactive || pendingRisk || other?.source==='review' || other?.background ||
      other?.role==='risk_auditor' && other.status==='replaced' ? 0
      : link.relation==='response' || link.relation==='conflict' ? 4 : link.relation==='change' ? 3
      : link.relation==='revision' && original ? 2
      : link.relation==='uses' && other?.source==='expert' && (original || card.discussion) ? 1 : 0;
    const excerpt=relevant && link.relation==='response' && other?.source==='tool' &&
      other.role==='fitness_schedule' && !original && !retired && !other.pending_check && responseExcerpt(content);
    return [{target:original ? {...target,meal_date:original.date,meal_slot:original.slot} : target,
      title, name, hint, excerpt:excerpt || undefined, author, relevant, relation:link.relation}];
  });
}

/** 时间对照仅来自明确的修订指针和两版同一餐位，不根据概要猜测。 */
export function timeChanges(card:GroupCard,thread:GroupThread) {
  const key=card.links.find(link=>link.relation==='revision')?.artifact;
  const before=key && thread.cards[key];
  if (!before || before.blocked || before.role!==card.role || before.version+1!==card.version ||
      before.status!=='replaced' || card.status!=='published') return [];
  return (card.meals ?? []).flatMap(m=>{
    if (!m.changed || m.pending) return [];
    const originals=before.meals?.filter(o=>o.date===m.date && o.slot===m.slot);
    const old=originals?.length===1 && originals[0];
    if (!old || old.pending || old.start===m.start && old.end===m.end) return [];
    return [{label:mealName(m,false),date:m.date,index:m.index,before:old.start+'–'+old.end,after:m.start+'–'+m.end}];
  });
}

/** Links alongside a synthesis describe work done, never the roster or an
 * inferred endorsement. Each destination must exist once in this turn. */
export function contributionLinks(rows:ChatMessage[],thread:GroupThread,sid:string) {
  const counts=new Map<string,number>();
  for (const row of rows) if (row.role==='expert' && row.artifactId)
    counts.set(row.artifactId,(counts.get(row.artifactId) ?? 0)+1);
  const links=new Map<GroupCard['role'],{target:ReplyTarget; label:string; card:GroupCard}>();
  for (const row of rows) {
    if (row.role!=='expert' || !row.artifactId || !row.content.trim() || row.superseded ||
        counts.get(row.artifactId)!==1) continue;
    const card=thread.cards[row.artifactId],target=originOf(row,sid);
    if (!card || !target || !Number.isInteger(card.version) || card.version<1 ||
        card.role!==row.expertId || card.version!==row.version || card.blocked ||
        !['published','opinion'].includes(card.status)) continue;
    const expert=card.source==='expert';
    if (expert && (row.reviewOnly || card.background)) continue;
    if (!expert && (card.status!=='published' || (card.source!=='tool' && card.source!=='review'))) continue;
    const prior=links.get(card.role);
    if (prior && prior.card.source==='expert' && !expert) continue;
    const changed=card.role==='nutritionist' && expert && timeChanges(card,thread).length;
    const label=expert ? speakerName(card)+(changed ? '改餐' : row.revised ? '修订' : '')
      : card.role==='nutritionist' ? '餐单程序复核' : card.role==='fitness_schedule' ? '日程工具核对' : '风险程序复核';
    links.set(card.role,{target,label,card});
  }
  return [...links.values()];
}

/** One direct route from the decision to a resolved, single-meal handoff.
 * The changed slot and the conflict must refer to the same original meal. */
export function resolvedMeal(rows:ChatMessage[],thread:GroupThread,sid:string) {
  const links=contributionLinks(rows,thread,sid).filter(l=>l.card.role==='nutritionist' &&
    l.card.source==='expert' && l.card.status==='published');
  if (links.length!==1 || Object.values(thread.cards).filter(c=>c.role==='nutritionist' && c.status==='published').length!==1) return;
  const {card,target}=links[0];
  const changed=card.meals?.filter(m=>m.changed);
  const changes=timeChanges(card,thread);
  if (changed?.length!==1 || changes.length!==1) return;
  const [meal]=changed;
  const replies=card.links.filter(l=>l.relation==='response' && l.resolved && l.artifact);
  const originals=card.links.filter(l=>l.relation==='revision' && l.artifact);
  if (replies.length!==1 || originals.length!==1) return;
  const conflict=thread.cards[replies[0].artifact!];
  if (!conflict || conflict.role!=='fitness_schedule' || conflict.blocked || conflict.status!=='replaced' ||
      rows.filter(r=>r.artifactId===replies[0].artifact && r.version===conflict.version &&
        r.expertId===conflict.role).length!==1 || !conflict.links.some(l=>l.relation==='conflict' &&
        l.artifact===originals[0].artifact && l.meal?.date===meal.date && l.meal.slot===meal.slot &&
        !l.meal.pending && l.meal.start+'–'+l.meal.end===changes[0].before)) return;
  return {target,label:speakerName(card)+'调整了'+labels[meal.slot]+'时间'};
}
