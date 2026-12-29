import { describe, expect, it } from 'vitest';
import { delivery, describeHistory } from '../src/delivery';
import { cleanupTargets, completeTranscript, hasAttachment, resumeStrategy, revokeAttachments } from '../src/recovery';
import type { ClarificationRequest, HistoryRecord, PendingTurn, SessionSnapshot } from '../src/types';
import { ACTIVITY_STATEMENTS } from '../src/utils';

const question = '只调整第二天的午餐';
const clarification: ClarificationRequest = {
  questions: ['每天预算多少？'], reason: '还缺预算', default_assumptions: ['按场景估价'],
};

function snapshot(session_id: string, status: SessionSnapshot['status'] = 'completed'): SessionSnapshot {
  return {
    session_id, status, mode: 'dynamic', profile: { raw_text: '先前问题' },
    artifacts: [], evidences: [], judgments: [], conflicts: [], dispatch_logs: [], events: [], condition_changes: [],
    pending_clarification: status === 'waiting_clarification' ? clarification : null,
    final_plan: status !== 'completed' ? null : {
      risk_redlines: [], adopted_judgment_ids: [], uncertainty_clinic_list: [], quarantine_notes: [],
      meal_plan: null, exercise_and_schedule: null, unresolved_conflicts: [], summary_markdown: '本轮已核对',
    },
  };
}

function record(overrides: Partial<HistoryRecord> = {}): HistoryRecord {
  return {
    id: 'browser-record', title: '合成对话', mode: 'team', chatMode: 'dynamic', expertId: 'nutritionist',
    status: 'running', messages: [{ id: 'msg', role: 'user', content: question, createdAt: 1 }],
    createdAt: 1, updatedAt: 2, ...overrides,
  };
}

function pending(text = question): PendingTurn {
  return { text, profile: { raw_text: text }, turn_id: '10000000-0000-4000-8000-000000000007' };
}

describe('刷新或切换对话后恢复团队会诊', () => {
  it('追问尚未获新会话确认，即使残留父轮标识和快照，也不能重连或发布父轮', () => {
    const prior = snapshot('parent');
    const state = resumeStrategy(record({
      sessionId: 'parent', snapshot: prior, lastEventId: 27, previousSnapshot: prior,
      pendingTeam: { text: question, parentId: 'parent' },
    }));
    expect(state).toMatchObject({
      interrupted: true, resume: false, status: 'failed', draft: question, sid: undefined, snapshot: null,
    });
    expect(delivery(state.snapshot, null).plan).toBeNull();
    expect(delivery(prior, null).plan?.summary_markdown).toBe('本轮已核对');
  });

  it('首问等待确认与失败信息分开恢复，优先保留用户已经修改的内容', () => {
    const waiting = record({ pendingTeam: { text: question } });
    expect(resumeStrategy(waiting)).toMatchObject({ interrupted: true, draft: question, resume: false });
    expect(resumeStrategy({ ...waiting, status: 'failed', unsent: '只解释，不要改动' })).toMatchObject({
      interrupted: false, draft: '只解释，不要改动', status: 'failed', resume: false,
    });
  });

  it.each([null, snapshot('new', 'running'), snapshot('old')])(
    '收到结束事件但缺少本轮终版时，必须向当前会话补取快照 %#', saved => {
      const state = resumeStrategy(record({ status: 'completed', sessionId: 'new', snapshot: saved }));
      expect(state).toMatchObject({ sid: 'new', resume: true, status: 'running', interrupted: false });
      expect(delivery(state.snapshot, null).plan).toBeNull();
    });

  it('完成且快照匹配时沿用本轮内容，已过期会话不自动重连', () => {
    const complete = snapshot('new');
    const current = record({ status: 'completed', sessionId: 'new', snapshot: complete });
    expect(resumeStrategy(current)).toMatchObject({ resume: false, snapshot: complete, status: 'completed' });
    expect(resumeStrategy({ ...current, expired: true, status: 'running' }).resume).toBe(false);
    expect(resumeStrategy({ ...current, status: 'failed', snapshot: null }).resume).toBe(false);
  });

  it('游标已超过澄清事件时优先用独立保存的提问，也支持从快照恢复', () => {
    const waiting = record({ status: 'waiting_clarification', lastEventId: 19, sessionId: 'new' });
    const fromEvent = resumeStrategy({ ...waiting, snapshot: snapshot('new', 'running'), clarification });
    expect(fromEvent).toMatchObject({ sid: 'new', resume: true, status: 'waiting_clarification', clarification });
    const fromServer = resumeStrategy({ ...waiting, snapshot: snapshot('new', 'waiting_clarification') });
    expect(fromServer.clarification).toEqual(clarification);
    const unrelated = resumeStrategy({ ...waiting, snapshot: snapshot('old', 'waiting_clarification') });
    expect(unrelated.clarification).toBeNull();
    expect(unrelated.resume).toBe(true);
  });
});

describe('会诊按本轮进度恢复', () => {
  it.each(['completed', 'failed'] as const)('终态 %s 只补当前会话的有效事件，重复回放不增加消息', status => {
    const value = snapshot('current', status);
    const base = {session_id:'current', timestamp:'2026-12-25T10:00:00+08:00'};
    const warning = {...base,event_id:3,type:'quarantine_alert' as const, payload:{quarantine_note:'已隔离'}};
    value.events = [
      warning,
      {...base,event_id:1,type:'expert_message',payload:{expert_id:'risk_auditor',artifact_id:'risk1',
        artifact_version:1,chat_message:'请先核对'}},
      {...base,event_id:2,type:'clarification_required',payload:clarification},
      {...warning,session_id:'different',payload:{quarantine_note:'另一段问答'}},
      warning,
    ];
    const saved = record().messages;
    const recovered = completeTranscript(saved,value);
    expect(recovered.map(item => item.content)).toEqual([question,'请先核对','已隔离']);
    expect(completeTranscript(recovered,value)).toBe(recovered);
    expect(completeTranscript(saved,{...value,status:'running'})).toBe(saved);
    const stale = resumeStrategy(record({status,sessionId:'other',snapshot:value}));
    expect(completeTranscript(saved,stale.snapshot)).toBe(saved);
  });

  it('历史状态随当前提醒变化，安全插话优先于普通等待，开新一轮后不显示上轮提醒', () => {
    const active = record({sessionId:'sid',immediateAlerts:['注意安全']});
    expect(describeHistory(active)).toEqual({caption:'先关注安全提示',hasSchedule:false});
    const previousSnapshot = {...snapshot('sid'),safety_interrupted:true,immediate_alerts:active.immediateAlerts};
    expect(describeHistory(record({sessionId:'next',previousSnapshot})).caption).toBe('正在处理');
    expect(describeHistory(record({sessionId:'sid',snapshot:previousSnapshot,status:'failed'})).caption).toBe('先关注安全提示');
  });

  it('安全中断后单靠快照也能显示即时提醒，已投递的回执不重复', () => {
    const running = snapshot('current','running');
    running.safety_interrupted = true;
    running.immediate_alerts = ['本人提醒', '亲属提醒'];
    for (const view of [delivery(running,null), delivery(running,null,['本人提醒']), delivery(null,null,running.immediate_alerts)]) {
      expect(view.safetyFirst).toBe(true);
      expect(view.unvoicedAlerts).toEqual(running.immediate_alerts);
      expect(view.redlines).toEqual(running.immediate_alerts);
      expect(view.hasSchedule).toBe(false);
    }
  });
});

describe('单专家重试和档案撤回', () => {
  it('专家线程没有团队事件流。中断时只恢复本轮原问题，保留原重试标识', () => {
    const request = { ...pending(), thread_id: 'thread' };
    const saved = record({ mode: 'expert', threadId: 'thread', retryTurn: request });
    expect(resumeStrategy(saved)).toMatchObject({
      interrupted: true, resume: false, sid: undefined, draft: question, status: 'failed',
    });
    expect(revokeAttachments([saved])[0].retryTurn).toEqual(request);
  });

  it('旧记录没有发送快照时，只从用户消息恢复草稿，不能重发专家答复', () => {
    const old = record({ mode: 'expert' });
    expect(resumeStrategy(old).draft).toBe(question);
    const assistant = { ...old.messages[0], role: 'expert' as const, content: '这是一条专家答复' };
    expect(resumeStrategy({ ...old, messages: [assistant] }).draft).toBe('');
  });

  it.each([
    { raw_text: question, daily_budget_rmb: 0 },
    { raw_text: question, weight_kg: 62.5 },
    { raw_text: question + '\n\n' + ACTIVITY_STATEMENTS.low_active },
  ])('清空档案时撤回所有失败首问的附档，保留可编辑的用户问题 %#', profile => {
    const request = { ...pending(), profile };
    const saved = record({ mode: 'expert', status: 'failed', retryTurn: request });
    const changed = record({ ...saved, id: 'other', unsent: '只解释费用' });
    const ordinary = record({ ...saved, id: 'plain', retryTurn: pending() });
    expect(hasAttachment(request)).toBe(true);
    expect(hasAttachment(ordinary.retryTurn)).toBe(false);
    const [a, b, c] = revokeAttachments([saved, changed, ordinary]);
    expect(a.retryTurn).toBeNull();
    expect(b.retryTurn).toBeNull();
    expect(resumeStrategy(a).draft).toBe(question);
    expect(resumeStrategy(b).draft).toBe('只解释费用');
    expect(c.retryTurn).toEqual(pending());
    expect(saved.retryTurn).toEqual(request);
  });
});

describe('清除对应的服务端上下文', () => {
  it('同一浏览器记录的不同轮次均纳入清理，相同目标只请求一次，保留路径边界', () => {
    const one = record({ sessionId: 'first' });
    const two = record({ ...one, sessionId: 'new/round' });
    const single = record({ mode: 'expert', threadId: 't?x#1' });
    const { urls, pending } = cleanupTargets([one, two, one, single, single]);
    expect(pending).toBe(false);
    expect(urls).toEqual([
      '/api/chat/first', '/api/chat/new%2Fround', '/api/experts/nutritionist/threads/t%3Fx%231',
    ]);
  });

  it('追问未收到确认时仍尝试清理已知父轮，无标识的首问必须告知可能残留', () => {
    const follow = record({ pendingTeam: { text: question, parentId: 'parent' } });
    expect(cleanupTargets([follow])).toEqual({ urls: ['/api/chat/parent'], pending: true });
    const first = record({ mode: 'expert', retryTurn: pending() });
    expect(cleanupTargets([first])).toEqual({ urls: [], pending: true });
    expect(cleanupTargets([])).toEqual({ urls: [], pending: false });
  });
});
