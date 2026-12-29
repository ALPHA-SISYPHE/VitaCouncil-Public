import { publicLastTurn, publicRows, usesPublication } from './groupPublication';
import type { ChatMessage, ExpertResult, HistoryRecord, PendingTurn, SessionEvent, SessionSnapshot } from './types';

function expertMessage(sid: string, row: ExpertResult, createdAt: number): ChatMessage {
  return {
    id: `event-${sid}-${row.artifact_id}-v${row.artifact_version}`,
    artifactId: row.artifact_id, reviewOnly: row.review_only === true,
    role: 'expert', content: row.chat_message, expertId: row.expert_id,
    version: row.artifact_version, revised: Boolean(row.revised_from), createdAt,
  };
}

export function messageFromEvent(event: SessionEvent): ChatMessage | null {
  const createdAt = Date.parse(event.timestamp) || Date.now();
  if (event.type === 'expert_message') return expertMessage(event.session_id, event.payload, createdAt);
  if (event.type === 'quarantine_alert') return {
    id: `quarantine-${event.session_id}-${event.event_id}`,
    role: 'system', content: event.payload.quarantine_note, createdAt,
  };
  return null;
}

export function isTerminal(snapshot: SessionSnapshot | null): snapshot is SessionSnapshot & {status: 'completed' | 'failed'} {
  return snapshot?.status === 'completed' || snapshot?.status === 'failed';
}

/** A terminal snapshot can win the race against replay. Keep local questions, notes and past turns intact. */
export function completeTranscript(saved: ChatMessage[], snapshot: SessionSnapshot | null) {
  if (!snapshot) return saved;
  if (!isTerminal(snapshot)) return publicLastTurn(saved,snapshot.group_thread,snapshot.session_id);
  const projected=usesPublication(snapshot.group_thread);
  const rows = snapshot.events.filter(row => row.session_id === snapshot.session_id)
    .sort((a,b) => a.event_id - b.event_id).map(messageFromEvent).filter(row => row !== null);
  // The browser saves the public artifacts but intentionally discards raw events and tool traces.
  if (!rows.length && (!projected || !snapshot.events.length)) {
    for (const item of snapshot.artifacts) rows.push(expertMessage(snapshot.session_id, item, Date.now()));
  }
  // 先验证原始事件唯一性，再按消息 ID 合并，防止重复事件被误当成一件可引用原件。
  const expected=publicRows(rows,snapshot.group_thread,snapshot.session_id);
  const accepted=new Set(expected.map(row=>row.id));
  const last=saved.map(row=>row.role).lastIndexOf('user');
  const messages=projected ? saved.filter((row,i)=>i<=last || row.role!=='expert' || accepted.has(row.id)) : saved.slice();
  let before = messages.length;
  for (const item of expected.reverse()) {
    const index = messages.findIndex(row => row.id === item.id);
    if (index === -1) messages.splice(before, 0, item);
    else before = index;
  }
  return projected ? publicLastTurn(messages,snapshot.group_thread,snapshot.session_id) :
    messages.length===saved.length ? saved : messages;
}

/** A parent session predates a new request. It must never be polled for the new answer. */
export function resumeStrategy(record: HistoryRecord) {
  const team = record.mode === 'team';
  const pending = team ? record.pendingTeam : null;
  const sid = team && !pending ? record.sessionId : undefined;
  const interrupted = record.status === 'running' && !sid;
  const snapshot = sid && record.snapshot?.session_id === sid ? record.snapshot : null;
  const missingFinal = record.status === 'completed' && snapshot?.status !== 'completed';
  const resume = Boolean(sid && !record.expired && (
    record.status === 'running' || record.status === 'waiting_clarification' || missingFinal));
  const question = record.retryTurn?.text ?? pending?.text;
  const last = record.messages.at(-1);
  const draft = record.unsent ?? question ?? (interrupted && last?.role === 'user' ? last.content : '');
  return {sid, snapshot, interrupted, resume, draft,
    status: interrupted ? 'failed' as const : missingFinal && resume ? 'running' as const : record.status,
    clarification: !pending && record.status === 'waiting_clarification'
      ? record.clarification ?? snapshot?.pending_clarification ?? null : null,
  };
}

export function hasAttachment(request?: PendingTurn | null) {
  return !!request && !request.thread_id && (
    request.profile.raw_text !== request.text || Object.keys(request.profile).some(key => key !== 'raw_text'));
}

export function revokeAttachments(records: HistoryRecord[]) {
  return records.map(record => hasAttachment(record.retryTurn)
    ? {...record, unsent:record.unsent ?? record.retryTurn!.text, retryTurn:null}
    : record);
}

export function cleanupTargets(records: HistoryRecord[]) {
  const urls = new Set<string>();
  for (const record of records) {
    if (record.threadId) urls.add('/api/experts/'+record.expertId+'/threads/'+encodeURIComponent(record.threadId));
    const session = record.sessionId ?? record.pendingTeam?.parentId;
    if (session) urls.add('/api/chat/'+encodeURIComponent(session));
  }
  const pending = records.some(record => record.pendingTeam || (!record.threadId && record.retryTurn));
  return {urls:[...urls], pending};
}
