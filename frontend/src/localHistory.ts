import { ApiError, apiRequest } from './api';
import { WORKSPACE_KEY, currentOwner } from './memoryIdentity';
import { messageFromEvent } from './recovery';
import { publicLastTurn, usesPublication } from './groupPublication';
import { currentReportText } from './report';
import { activityContext, auditOf, delivery, isDeferredChoice, stoppedByUser, visibleAlerts } from './delivery';
import type { ChatMessage, ExpertResult, HistoryRecord, ReplyTarget, SessionSnapshot } from './types';

// The random identifier is private to this origin. It never appears in links,
// exported results or tool inputs. No transcript is serialized by this client.
export { WORKSPACE_KEY };

type Timeline = {
  service_offer?: ExpertResult['service_offer'];
  record: HistoryRecord;
  singleResult?: ExpertResult | null;
  previousSingle?: ExpertResult | null;
  transcript?: {role:'user'|'assistant'; content:string; superseded?:boolean}[];
  turns?: SessionSnapshot[];
  previousSnapshot?: SessionSnapshot | null;
};

// 仅在当前页面等待回执，既不落盘，也不把草稿、引用摘录发回服务端。
export type GroupSubmission = {
  sid:string; text:string; target?:ReplyTarget;
  /** 追问由父轮确认。运行中插话还要核对提交前已有的用户补充数。 */
  before?:number;
};

export function sameReply(a?:ReplyTarget,b?:ReplyTarget) {
  if (!a || !b) return !a && !b;
  return a.session_id===b.session_id && a.kind===b.kind && a.artifact_id===b.artifact_id &&
    a.version===b.version && a.change_index===b.change_index && a.meal_date===b.meal_date && a.meal_slot===b.meal_slot;
}

export function submittedChanges(rows:ChatMessage[],snapshot:SessionSnapshot|null) {
  const start=rows.map(row=>row.role).lastIndexOf('user');
  // 本页刚收到回执的插话可能尚未出现在下一份快照中。澄清和自动提取的条件不占插话位置。
  const visible=rows.slice(start+1).filter(row=>row.role==='condition' && !row.replyTo &&
    (row.submittedHere || row.receiptTimeUnknown===false)).length;
  const thread=snapshot?.group_thread;
  return Math.max(visible,Object.keys(thread?.received ?? {}).length+(thread?.waiting?.length ?? 0));
}

export function confirmsSubmission(request:GroupSubmission,turn:SessionSnapshot) {
  const thread=turn.group_thread;
  if (request.before===undefined) return turn.parent_session_id===request.sid && turn.session_id!==request.sid &&
    turn.profile.raw_text===request.text && sameReply(request.target,thread?.reply);
  if (turn.session_id!==request.sid || !thread) return false;
  // 排队和已纳入共用同一条接收记录。只认唯一新增的位置，绝不只按正文去重。
  const received=Object.keys(thread.received ?? {}).map(Number).sort((a,b)=>a-b);
  const waiting=thread.waiting ?? [];
  if (received.length+waiting.length!==request.before+1) return false;
  if (waiting.length) {
    const i=waiting.length-1;
    return !!waiting[i].received && turn.pending_changes?.length===waiting.length &&
      turn.pending_changes[i]===request.text && sameReply(request.target,waiting[i].reply);
  }
  const i=received[received.length-1];
  const change=turn.condition_changes[i] as {new_condition_text?:string}|undefined;
  return !!thread.received?.[i] && change?.new_condition_text===request.text &&
    sameReply(request.target,thread.change_replies?.[i]);
}

/** 将当前轮的失效标记带入历史。只处理本轮，另一轮可能采用相同的产物名。 */
export function retainTurnStatus(rows:ChatMessage[], turn:SessionSnapshot | null, previous=true) {
  if (!turn) return rows.slice();
  const last = rows.map(item=>item.role).lastIndexOf('user');
  const invalid = new Set(turn.superseded);
  // 打开未结束的轮次时，暂停是暂时状态。后端确认仍有效的发言应能重新显示。
  const held = previous || turn.status === 'failed';
  const pending = held && !!turn.pending_changes?.length;
  const safety = !!turn.immediate_alerts?.length || turn.safety_interrupted;
  const kept = rows.map((row,i) => i>last && row.role==='expert' &&
    (safety || pending || (held && turn.activity_paused && row.expertId==='fitness_schedule')
      || (row.artifactId && invalid.has(row.artifactId)))
    ? {...row,superseded:true} : row);
  if (last >= 0 && turn.group_thread) {
    kept[last] = {...kept[last],turnSessionId:turn.session_id,thread:turn.group_thread};
  }
  if (previous && last >= 0 && isDeferredChoice(turn)) kept[last] = {...kept[last],deferredChoice:true};
  const activity = previous && activityContext(turn);
  if (activity && last >= 0) kept[last] = {...kept[last],activityContext:activity};
  // 老记录可能只剩摘要。只从本轮完整证据还原时段和角色，不从相邻轮或发言补齐。
  if (previous && last >= 0 && turn.status === 'completed' && turn.final_plan?.meal_plan &&
      turn.conflicts?.length && turn.artifacts?.length && turn.dispatch_logs?.length) {
    const {coordination} = delivery(turn,null);
    if (coordination.length) kept[last] = {...kept[last],mealAdjustments:coordination};
  }
  if (previous && turn.status === 'failed') {
    const id = 'failed-'+turn.session_id;
    const stopped = stoppedByUser(turn);
    const message = stopped ? '你已停止这一轮。' : '这一轮中断了。';
    if (!kept.some(row=>row.id===id)) kept.push({
      id, role:'system', createdAt:Date.parse(turn.events.at(-1)?.timestamp ?? '') || rows.at(-1)?.createdAt || 0,
      content:message+(turn.activity_paused ? '运动建议尚未重新核对，暂时不要沿用。' : '没有发布新方案。'),
    });
  }
  return publicLastTurn(kept,turn.group_thread,turn.session_id);
}

/** 保留用户原话。只撤下已失效的专家回复，不把上一个报告版本混入新判断。 */
export function retainSingleStatus(rows:ChatMessage[], current:ExpertResult) {
  const last = rows.map(row=>row.role).lastIndexOf('user');
  if (last <= 0) return rows;
  const audit = auditOf(current);
  const paused = audit.reason==='red_flag' || audit.reason==='follow_up_paused'
    || audit.reason==='follow_up_unconfirmed' || audit.pause_reason==='prior_self_emergency' || audit.pending_emergency;
  let first = 0;
  if (!paused) {
    // 只认服务端已核实的相邻同份报告更正。数值变化本身也可能来自另一日期或另一人。
    if (current.expert_id==='risk_auditor' && current.supersedes_previous_report===true) {
      const before = rows.slice(0,last);
      const prior = before.map(row=>row.role).lastIndexOf('expert');
      if (prior<0 || before[prior].expertId!=='risk_auditor' ||
          prior<before.map(row=>row.role).lastIndexOf('user')) return rows;
      return rows.map((row,i)=>i===prior ? {...row,superseded:true,reportReplaced:true} : row);
    }
    if (!rows[last].content.includes('体检报告（')) return rows;
    const inputs = rows.slice(0,last).filter(row=>row.role==='user' || row.role==='condition').map(row=>row.content);
    const prior = currentReportText(inputs);
    if (!prior) return rows;
    const updated = new Set(currentReportText([prior, rows[last].content]).split('\n'));
    if (prior.split('\n').slice(1).every(line=>updated.has(line))) return rows;
    first = rows.findIndex(row=>row.role==='user' && !!currentReportText([row.content]));
  }
  return rows.map((row,i)=>i>=first && i<last && row.role==='expert' ? {...row,superseded:true} : row);
}

export function groupMessages(turn:SessionSnapshot, prior:boolean, created:number): ChatMessage[] {
  const at = (stamp?:string) => stamp ? Date.parse(stamp) || created : created;
  const rows:ChatMessage[] = [{
    id:'question-'+turn.session_id, role:'user', content:turn.profile.raw_text,
    createdAt:at(turn.events[0]?.timestamp), turnSessionId:turn.session_id,
    steps:prior ? turn.dispatch_logs : undefined, summary:prior ? turn.final_plan?.summary_markdown : undefined,
    replySource:prior ? turn.final_plan?.reply_source : undefined,
  }];
  // 相同的补充可以真实出现多次。按后端队列位置匹配已登记事件，不按整条文字去重。
  const changes = (turn.condition_changes || []).map(c => (c as {new_condition_text?:string}).new_condition_text);
  let cursor = 0;
  let replyTo:string|undefined;
  const addCondition = (value:unknown, when?:string, changeIndex?:number, waitingIndex?:number) => {
    const queued=waitingIndex!=null ? turn.group_thread?.waiting?.[waitingIndex] : undefined;
    const received=changeIndex!=null ? turn.group_thread?.received?.[changeIndex] : queued?.received;
    if (typeof value !== 'string' || !value || !received && value === turn.profile.raw_text &&
        (changeIndex === 0 || changeIndex === undefined)) return;
    rows.push({id:'change-'+turn.session_id+'-'+rows.length,role:'condition',content:value,createdAt:at(received ?? when),changeIndex,
      citation:queued?.reply,receiptTimeUnknown:!!turn.group_thread && !received,
      replyTo:replyTo && !value.startsWith(replyTo) ? replyTo : undefined});
    replyTo = undefined;
  };
  const projected=usesPublication(turn.group_thread);
  for (const event of turn.events) {
    if (projected && event.session_id!==turn.session_id) continue;
    if (event.type==='clarification_required' && Array.isArray(event.payload?.questions) &&
        event.payload.questions.every((q:unknown)=>typeof q==='string')) replyTo = event.payload.questions.join(' ');
    const item = messageFromEvent(event);
    if (item) rows.push(item);
    if (event.type === 'condition_invalidated') {
      const value = event.payload?.new_condition_text;
      const index = changes.indexOf(value,cursor);
      if (index >= 0) {
        while (cursor < index) { addCondition(changes[cursor], undefined, cursor); cursor++; }
        cursor++;
      }
      addCondition(value, event.timestamp, index >= 0 ? index : undefined);
    }
  }
  for (; cursor < changes.length; cursor++) addCondition(changes[cursor], undefined, cursor);
  turn.pending_changes?.forEach((change,i)=>addCondition(change,undefined,undefined,i));
  if (prior && turn.immediate_alerts?.length) rows.push({
    id:'safety-'+turn.session_id,role:'system',createdAt:created,
    content:visibleAlerts(turn.immediate_alerts,turn.final_plan?.summary_markdown).join('\n'),
  });
  return retainTurnStatus(rows,turn,prior);
}

/** 实时和终态均以快照的事件顺序为准，保留用户气泡的标识与正在阅读的位置。 */
export function syncGroupRows(saved:ChatMessage[], turn:SessionSnapshot) {
  const last = saved.map(m => m.role).lastIndexOf('user');
  if (last < 0 || !turn.group_thread || saved[last].content !== turn.profile.raw_text)
    return publicLastTurn(saved,turn.group_thread,turn.session_id);
  const old = saved.slice(last+1);
  const localChanges = old.filter(m=>m.role==='condition');
  const rows = groupMessages(turn,false,saved[last].createdAt);
  rows[0] = {...saved[last],turnSessionId:turn.session_id,thread:turn.group_thread};
  let i=0;
  for (let n=1; n<rows.length; n++) {
    if (rows[n].role!=='condition') continue;
    const sent = localChanges[i++];
    if (sent && sent.content === rows[n].content) {
      const received = rows[n];
      rows[n] = {...sent,changeIndex:received.changeIndex,replyTo:sent.replyTo ?? received.replyTo,
        citation:received.citation ?? sent.citation,
        ...(!received.receiptTimeUnknown ? {createdAt:received.createdAt,receiptTimeUnknown:false} : {})};
    }
  }
  // 先到的用户补充和界面提示仍要保留。核对失败、被取消及中途停练时亦然。
  rows.push(...localChanges.slice(i),...old.filter(m=>m.role==='system' && !rows.some(row=>row.id===m.id)));
  return [...saved.slice(0,last), ...rows];
}

export function unpackHistory(data:Timeline):HistoryRecord {
  const {record,transcript,turns} = data;
  // 既往本人紧急提醒可能仍需复评，但本轮没有新的紧急插话。仅关联服务端确认的当前轮，
  // 不改写原快照、不伪造新的提醒，也不让上一轮标记跟随新回复。
  const {exercisePaused,safetyNotice} = record;
  const withSafety = <T extends ExpertResult | SessionSnapshot>(turn:T):T =>
    exercisePaused || safetyNotice ? {...turn,_historySafety:{exercisePaused,safetyNotice}} : turn;
  if (record.mode === 'team') {
    const current = turns?.at(-1);
    if (!turns || !current || record.sessionId !== current.session_id) throw new Error('未能读取本轮结果');
    // Two tabs can follow up from the same turn. A sibling is not a comparison baseline.
    const previousSnapshot = 'previousSnapshot' in data ? data.previousSnapshot ?? null : turns.at(-2) ?? null;
    return {...record, snapshot:withSafety(current), previousSnapshot,
      lastEventId:current.events.at(-1)?.event_id ?? 0, clarification:current.pending_clarification,
      messages:turns.flatMap(t => groupMessages(t, t !== current, record.createdAt))};
  }
  if (!transcript?.length || data.singleResult?.expert_id !== record.expertId) throw new Error('未能确认专家回复');
  const messages = retainSingleStatus(transcript.map(({role,content,superseded},index) => ({
      id:record.id+'-'+index, content, createdAt:record.createdAt+index,
      ...(role === 'assistant' && superseded ? {superseded:true} : {}),
      role:role === 'user' ? 'user' : 'expert', expertId:role === 'assistant' ? record.expertId : undefined,
    })),data.singleResult);
  return {...record, singleResult:withSafety(data.service_offer ? {...data.singleResult,service_offer:data.service_offer} : data.singleResult), messages,
    previousSingle:data.singleResult.supersedes_previous_report || messages.at(-3)?.superseded ? null : data.previousSingle};
}

export function localHistory() {
  let owner = '';
  let conversation = '';
  let active = false;
  let memory = false;
  let supported = false;
  let agenda = false;
  const listeners = new Set<() => void>();
  const headers = (id?:string):Record<string,string> => {
    if (!owner || currentOwner() !== owner) return {};
    return {'X-Vita-Workspace':owner, ...(id ? {'X-Vita-Conversation':id} : {}),
      ...(id && memory && supported ? {'X-Vita-Memory':'1'} : {})};
  };
  const base = '/api/local/history';
  const list = async (signal?:AbortSignal) => {
    // 功能发现与原有索引共用一次请求。旧服务不发能力头，不会收到档案请求。
    const response = await fetch(base, {signal, headers:headers(), cache:'no-store'});
    if (!response.ok) throw new ApiError(response.status, '暂时无法读取本机历史');
    const rows = await response.json() as HistoryRecord[];
    if (signal?.aborted || currentOwner() !== owner) throw new DOMException('工作区已变更','AbortError');
    const available = response.headers.get('X-Vita-Memory') === 'supported';
    const withAgenda = response.headers.get('X-Vita-Agenda') === 'supported';
    if (available !== supported || withAgenda !== agenda) {
      agenda = withAgenda;
      supported = available;
      listeners.forEach(listener => listener());
    }
    return rows;
  };
  return {
    supportsMemory:() => supported,
    supportsAgenda:() => agenda,
    observeCapabilities(listener:() => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    useMemory(enabled:boolean) { memory = enabled; },
    connect() {
      try {
        const prior = localStorage.getItem(WORKSPACE_KEY);
        const key = prior && /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/.test(prior)
          ? prior : crypto.randomUUID();
        if (key !== prior) localStorage.setItem(WORKSPACE_KEY,key);
        owner = key;
        memory = false;
        return true;
      } catch {
        return false;
      }
    },
    list,
    activate(id:string|null, temporary = false) {
      active = !!owner && !!id && !temporary;
      conversation = active ? id! : '';
    },
    headers:() => active ? headers(conversation) : {},
    ownerHeaders:headers,
    async open(id:string, signal?:AbortSignal) {
      const data = await apiRequest<Timeline>(base+'/'+encodeURIComponent(id), {signal,headers:headers(),cache:'no-store'});
      if (data.record.id !== id) throw new Error('对话不匹配');
      return unpackHistory(data);
    },
    async annotate(id:string, body:{title?:string;pinned?:boolean}) {
      await apiRequest(base+'/'+encodeURIComponent(id), {method:'PATCH',headers:headers(),body:JSON.stringify(body)});
    },
  };
}
