import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { HistoryRecord, ProfileDraft } from '../src/types';
import {
  ACTIVITY_STATEMENTS, clearProfileTag, createWorkspaceStore, emptyProfileDraft, mergeProfileDraft, profileTags,
} from '../src/utils';

// 两个相互隔离的内存存储替身。测试不访问浏览器里现有的健康档案。
function storage(): Storage {
  const values = new Map<string, string>();
  return {
    get length() { return values.size; },
    clear: () => values.clear(),
    key: i => Array.from(values.keys())[i] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
    removeItem: key => { values.delete(key); },
  };
}

const prefix = 'vitacouncil.next.v1.';
function otherTab() {
  vi.stubGlobal('sessionStorage', storage());
  return createWorkspaceStore();
}

function change(key: string | null, storageArea: Storage = localStorage) {
  return { key, storageArea } as StorageEvent;
}

const archive: HistoryRecord = {
  id: 'record', title: '示例咨询', mode: 'expert', chatMode: 'dynamic', expertId: 'nutritionist',
  status: 'completed', messages: [{ id: 'msg', role: 'expert', content: '公开回复', createdAt: 1 }],
  createdAt: 1, updatedAt: 2,
};

function profile(): ProfileDraft {
  return {
    ...emptyProfileDraft(), age: '28', sex: 'female', daily_budget_rmb: '0', height_cm: '165.5',
    weight_kg: '60', plan_start_date: '2026-12-29', activity_level: 'low_active', sleep_window: '23:30-07:30',
    fixed_schedule: [{ id: 'meeting', day_of_week: 'Wed', start_time: '09:00', end_time: '10:00', label: ' 例会 ' }],
  };
}

describe('浏览器工作区与 v0.8 数据隔离', () => {
  beforeEach(() => {
    vi.stubGlobal('localStorage', storage());
    vi.stubGlobal('sessionStorage', storage());
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('默认只使用会话存储。启用、撤回和清空都不读取或覆盖旧版记录', () => {
    const oldHistory = JSON.stringify([{ ...archive, title: '旧版咨询' }]);
    const oldProfile = JSON.stringify({ ...profile(), age: '37' });
    localStorage.setItem('vitacouncil.history.v2', oldHistory);
    localStorage.setItem('vitacouncil.profile.v2', oldProfile);
    const workspace = createWorkspaceStore();
    expect(workspace.initial).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    for (const persist of [false, true, false]) {
      expect(workspace.migrate([archive], profile(), persist)).toBe('ok');
      expect(workspace.persist).toBe(persist);
      expect(createWorkspaceStore().initial).toEqual({ persist, records: [archive], profile: profile() });
      const other = persist ? sessionStorage : localStorage;
      expect(other.getItem(prefix + 'history')).toBeNull();
      expect(other.getItem(prefix + 'profile')).toBeNull();
    }
    expect(workspace.clear()).toBe('ok');
    expect(createWorkspaceStore().initial).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    expect(localStorage.getItem('vitacouncil.history.v2')).toBe(oldHistory);
    expect(localStorage.getItem('vitacouncil.profile.v2')).toBe(oldProfile);
    expect(localStorage.length).toBe(2);
    expect(sessionStorage.length).toBe(0);
  });

  it.each([true, false])('持久模式为 %s 时均省略工具原文与冗余事件，保留显示所需证据', persist => {
    const record: HistoryRecord = {
      ...archive,
      singleResult: {
        expert_id: 'risk_auditor', artifact_id: 'risk-v1', artifact_version: 1, chat_message: '公开回复',
        structured_artifact: { assessment_metadata: {
          tool_trace: [{ arguments: '不应保存的工具入参' }], events: [{ payload: '原始事件载荷' }],
        } },
        evidences: [{
          evidence_id: 'ev-1', created_by: 'risk_auditor', verification_status: 'VERIFIED',
          source_type: 'LOCAL_DB', source_ref: 'local-rule', snippet: '来源摘要',
        }],
        judgments: [], conflicts: [], uncertainties: [],
      },
    };
    expect(createWorkspaceStore().migrate([record], emptyProfileDraft(), persist)).toBe('ok');
    const stored = (persist ? localStorage : sessionStorage).getItem(prefix + 'history');
    expect(stored).toContain('来源摘要');
    expect(stored).not.toMatch(/工具入参|原始事件载荷/);
    expect(createWorkspaceStore().initial.records[0].messages).toEqual(archive.messages);
    expect(record.singleResult?.structured_artifact.assessment_metadata).toMatchObject({
      tool_trace: [{ arguments: '不应保存的工具入参' }],
    });
  });

  it('持久写入中途失败时保留原标签页副本，清理半写入的本地记录', () => {
    const workspace = createWorkspaceStore();
    expect(workspace.save([archive], profile(), false)).toBe('ok');
    const original = localStorage.setItem;
    vi.spyOn(localStorage, 'setItem').mockImplementation((key, value) => {
      if (key === prefix + 'profile') throw new DOMException('quota', 'QuotaExceededError');
      original(key, value);
    });
    expect(workspace.migrate([archive], profile(), true)).toBe('error');
    expect(workspace.persist).toBe(false);
    expect(createWorkspaceStore().initial).toEqual({ persist: false, records: [archive], profile: profile() });
    expect(localStorage.length).toBe(0);
  });

  it('即使标签页存储已满，撤回持久保存时仍清除本地副本', () => {
    const workspace = createWorkspaceStore();
    expect(workspace.migrate([archive], profile(), true)).toBe('ok');
    vi.spyOn(sessionStorage, 'setItem').mockImplementation(() => { throw new Error('quota'); });
    expect(workspace.migrate([archive], profile(), false)).toBe('error');
    expect(workspace.persist).toBe(false);
    expect(localStorage.length).toBe(0);
  });

  it('开启持久保存时若临时副本删除失败，撤销迁移且保留原标签页数据', () => {
    const workspace = createWorkspaceStore();
    expect(workspace.save([archive], profile(), false)).toBe('ok');
    const original = sessionStorage.removeItem;
    vi.spyOn(sessionStorage, 'removeItem').mockImplementation(key => {
      if (key === prefix + 'profile') throw new DOMException('blocked', 'SecurityError');
      original(key);
    });
    expect(workspace.migrate([archive], profile(), true)).toBe('error');
    expect(workspace.persist).toBe(false);
    expect(localStorage.length).toBe(0);
    expect(createWorkspaceStore().initial).toEqual({ persist: false, records: [archive], profile: profile() });
  });

  it('浏览器禁止存储时，读取回到安全默认值，保存明确返回失败', () => {
    const denied = () => { throw new DOMException('blocked', 'SecurityError'); };
    for (const target of [localStorage, sessionStorage]) {
      vi.spyOn(target, 'getItem').mockImplementation(denied);
      vi.spyOn(target, 'setItem').mockImplementation(denied);
      vi.spyOn(target, 'removeItem').mockImplementation(denied);
    }
    const workspace = createWorkspaceStore();
    expect(workspace.initial).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    expect(workspace.save([archive], profile(), false)).toBe('error');
    expect(workspace.migrate([archive], profile(), true)).toBe('error');
    expect(workspace.clear()).toBe('error');
  });

  it('普通更新只动选定的存储，不能通过旧状态打开或撤回持久保存', () => {
    const workspace = createWorkspaceStore();
    expect(workspace.save([archive], profile(), true)).toBe('stale');
    expect(localStorage.length).toBe(0);
    expect(workspace.migrate([archive], profile(), true)).toBe('ok');
    const set = vi.spyOn(localStorage, 'setItem');
    const remove = vi.spyOn(localStorage, 'removeItem');
    expect(workspace.save([{ ...archive, title: '新标题' }], profile(), true)).toBe('ok');
    expect(workspace.save([], emptyProfileDraft(), false)).toBe('stale');
    expect(set.mock.calls.map(([key]) => key)).toEqual([prefix + 'history']);
    expect(remove).not.toHaveBeenCalled();
    expect(workspace.persist).toBe(true);
  });

  it('事件尚未送达时，另一页删除单条记录后旧页的整表写回也会被拒绝', () => {
    const first = createWorkspaceStore();
    const keep = { ...archive, id: 'second', title: '另一条' };
    expect(first.migrate([archive, keep], profile(), true)).toBe('ok');
    const second = otherTab();
    expect(second.initial.records).toEqual([archive, keep]);
    expect(first.save([keep], profile(), true)).toBe('ok');
    expect(second.save([archive, { ...keep, pinned: true }], profile(), true)).toBe('stale');
    expect(second.migrate([archive, keep], profile(), false)).toBe('stale');
    expect(second.changed(change('vitacouncil.history.v2'))).toBe(false);
    expect(second.changed(change(prefix + 'history', sessionStorage))).toBe(false);
    expect(second.changed(change(prefix + 'history'))).toBe(true);
    expect(second.reload()).toEqual({ persist: true, records: [keep], profile: profile() });
    expect(second.changed(change(prefix + 'history'))).toBe(false);
    expect(second.save([archive, keep], profile(), true)).toBe('stale');
    expect(second.migrate([archive, keep], profile(), false)).toBe('stale');
    expect(second.save([keep], profile(), true)).toBe('ok');
    expect(first.changed(change(prefix + 'history'))).toBe(false);
  });

  it('另一页撤回后只在发起的标签页继续，旧页无法重建已撤回的健康档案', () => {
    const first = createWorkspaceStore();
    expect(first.migrate([archive], profile(), true)).toBe('ok');
    const second = otherTab();
    expect(first.migrate([archive], profile(), false)).toBe('ok');
    expect(second.save([archive], profile(), true)).toBe('stale');
    expect(second.changed(change(prefix + 'optIn'))).toBe(true);
    expect(second.reload()).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    expect(first.reload()).toEqual({ persist: false, records: [archive], profile: profile() });
    expect(localStorage.length).toBe(0);
  });

  it('关闭后以相同内容重新开启，也不会接受上一轮授权中的旧页写回', () => {
    const first = createWorkspaceStore();
    expect(first.migrate([archive], profile(), true)).toBe('ok');
    const second = otherTab();
    expect(first.migrate([archive], profile(), false)).toBe('ok');
    expect(first.migrate([archive], profile(), true)).toBe('ok');
    expect(second.save([], emptyProfileDraft(), true)).toBe('stale');
    expect(second.reload().records).toEqual([archive]);
  });

  it('仅清空健康档案后，旧页排队中的档案更新不能把旧数据写回', () => {
    const first = createWorkspaceStore();
    expect(first.migrate([archive], profile(), true)).toBe('ok');
    const second = otherTab();
    const prior = second.initial.profile;
    expect(first.save([archive], emptyProfileDraft(), true)).toBe('ok');
    expect(second.save([archive], prior, true)).toBe('stale');
    const next = second.reload();
    expect(next.profile).toEqual(emptyProfileDraft());
    expect(second.save([archive], prior, true)).toBe('stale');
    expect(second.save([archive], next.profile, true)).toBe('ok');
    expect(localStorage.getItem(prefix + 'profile')).toBeNull();
  });

  it('另一个页面在保存期间撤回持久授权时不留下迟到的记录', () => {
    const first = createWorkspaceStore();
    expect(first.migrate([archive], profile(), true)).toBe('ok');
    const second = otherTab();
    const original = localStorage.setItem;
    vi.spyOn(localStorage, 'setItem').mockImplementationOnce((key, value) => {
      expect(first.clear()).toBe('ok');
      original(key, value);
    });
    expect(second.save([{ ...archive, title: '排队中的修改' }], profile(), true)).toBe('stale');
    expect(localStorage.length).toBe(0);
    expect(second.reload()).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
  });

  it('从未启用持久保存的旧标签不覆盖其他标签，明确全部清除时覆盖本标签和共享副本', () => {
    const first = createWorkspaceStore();
    const own = { ...archive, id: 'local-tab', threadId: 'tab-only' };
    const shared = { ...archive, threadId: 'shared' };
    expect(first.save([own], profile(), false)).toBe('ok');
    const second = otherTab();
    expect(second.migrate([shared], profile(), true)).toBe('ok');
    expect(first.changed(change(prefix + 'optIn'))).toBe(false);
    expect(first.save([own], emptyProfileDraft(), false)).toBe('ok');
    expect(first.reload()).toEqual({ persist: false, records: [own], profile: emptyProfileDraft() });
    expect(first.migrate([own], profile(), true)).toBe('stale');
    expect(second.reload().records).toEqual([shared]);
    expect(first.allRecords()).toEqual([own, shared]);
    expect(first.clear()).toBe('ok');
    expect(first.initial).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    expect(first.save([own], profile(), false)).toBe('stale');
    expect(first.allRecords()).toEqual([]);
    expect(second.save([shared], profile(), true)).toBe('stale');
    expect(second.changed(change(null))).toBe(true);
    expect(second.reload()).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    expect(localStorage.length).toBe(0);
  });

  it('不能读取共享存储时仍可仅保存在本标签，不会在权限恢复后静默覆盖共享记录', () => {
    const first = createWorkspaceStore();
    expect(first.migrate([archive], profile(), true)).toBe('ok');
    const shared = localStorage;
    vi.stubGlobal('localStorage', undefined);
    const second = otherTab();
    expect(second.initial).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    const own = { ...archive, id: 'temp' };
    expect(second.save([own], emptyProfileDraft(), false)).toBe('ok');
    expect(second.migrate([own], emptyProfileDraft(), true)).toBe('error');
    vi.stubGlobal('localStorage', shared);
    expect(createWorkspaceStore().initial.records).toEqual([own]);
    expect(first.reload().records).toEqual([archive]);
  });

  it('持久保存中途超过配额时回滚本次修改，原记录和开关可继续使用', () => {
    const workspace = createWorkspaceStore();
    expect(workspace.migrate([archive], profile(), true)).toBe('ok');
    const original = localStorage.setItem;
    const spy = vi.spyOn(localStorage, 'setItem').mockImplementation((key, value) => {
      if (key === prefix + 'profile') throw new DOMException('quota', 'QuotaExceededError');
      original(key, value);
    });
    const edited = [{ ...archive, title: '修改后' }];
    expect(workspace.save(edited, { ...profile(), age: '29' }, true)).toBe('error');
    expect(workspace.persist).toBe(true);
    expect(createWorkspaceStore().initial).toEqual({ persist: true, records: [archive], profile: profile() });
    spy.mockRestore();
    expect(workspace.save(edited, profile(), true)).toBe('ok');
  });

  it('读取旧版授权值且不改写它，对其他前缀的清空事件不触发恢复', () => {
    localStorage.setItem(prefix + 'optIn', 'yes');
    localStorage.setItem(prefix + 'history', JSON.stringify([archive]));
    const workspace = createWorkspaceStore();
    expect(workspace.initial).toEqual({ persist: true, records: [archive], profile: emptyProfileDraft() });
    expect(workspace.save([archive], profile(), true)).toBe('ok');
    expect(localStorage.getItem(prefix + 'optIn')).toBe('yes');
    expect(workspace.changed(change('unrelated'))).toBe(false);
    localStorage.clear();
    expect(workspace.changed(change(null))).toBe(true);
    expect(workspace.reload().persist).toBe(false);
  });

  it('损坏的 JSON 和未知专家不会妨碍其他有效记录恢复', () => {
    sessionStorage.setItem(prefix + 'history', '{');
    sessionStorage.setItem(prefix + 'profile', 'null');
    expect(createWorkspaceStore().initial).toEqual({ persist: false, records: [], profile: emptyProfileDraft() });
    sessionStorage.setItem(prefix + 'history', JSON.stringify([
      null, { ...archive, expertId: 'wrong' }, { ...archive, messages: null }, { ...archive, messages: [null] }, archive,
    ]));
    const row = profile().fixed_schedule[0];
    sessionStorage.setItem(prefix + 'profile', JSON.stringify({
      age: 34, sex: 'unknown', activity_level: 'bad', daily_budget_rmb: '30',
      fixed_schedule: [
        null, { ...row, day_of_week: 'Wrong' }, { ...row, id: '' }, { ...row, id: 17 },
        { ...row, start_time: '09:60' }, { ...row, end_time: '24:00' }, { ...row, start_time: null }, row,
      ],
    }));
    const loaded = createWorkspaceStore().initial;
    expect(loaded.records).toEqual([archive]);
    expect(loaded.profile).toEqual({
      ...emptyProfileDraft(), daily_budget_rmb: '30', fixed_schedule: profile().fixed_schedule,
    });
  });
});

describe('用户主动附上的档案', () => {
  it('没有资料时只发当前问题，不自动加活动假设和规划任务', () => {
    expect(mergeProfileDraft(emptyProfileDraft(), '  请解释这份记录  ')).toEqual({ raw_text: '请解释这份记录' });
  });

  it('数值保留 0 和小数，日常活动口径与固定安排均能撤回，不修改原档案', () => {
    const draft = profile();
    expect(mergeProfileDraft(draft, '本轮问题')).toEqual({
      raw_text: '本轮问题\n\n' + ACTIVITY_STATEMENTS.low_active,
      age: 28, sex: 'female', height_cm: 165.5, weight_kg: 60, daily_budget_rmb: 0,
      sleep_window: '23:30-07:30', plan_start_date: '2026-12-29',
      fixed_schedule: [{ day_of_week: 'Wed', start_time: '09:00', end_time: '10:00', label: '例会', is_fixed: true }],
    });
    expect(profileTags(draft).map(item => item.key)).toContain('daily_budget_rmb');
    const changed = clearProfileTag(clearProfileTag(draft, 'schedule'), 'activity_level');
    const message = mergeProfileDraft(changed, '只看当前问题');
    expect(message.raw_text).toBe('只看当前问题');
    expect(message).not.toHaveProperty('fixed_schedule');
    expect(draft).toEqual(profile());
  });

  it.each([
    { age: '18.5' }, { age: '151' }, { weight_kg: '0' }, { height_cm: '-1' },
    { daily_budget_rmb: '-1' }, { daily_budget_rmb: 'Infinity' }, { sleep_window: '25:00-07:00' },
  ])('不带入无法提交的数值或作息 %j', fields => {
    expect(() => mergeProfileDraft({ ...emptyProfileDraft(), ...fields }, '问题')).toThrow();
  });

  it.each([{ label: ' ' }, { end_time: '' }, { end_time: '09:00' }, { end_time: '08:00' }])(
    '拦截未完成、零长度或反向的固定安排 %j', invalid => {
      const draft = profile();
      Object.assign(draft.fixed_schedule[0], invalid);
      expect(() => mergeProfileDraft(draft, '问题')).toThrow(/固定安排/);
    });
});
