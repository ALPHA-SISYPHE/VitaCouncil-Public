import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { agendaCalendar, calendarFile } from '../src/calendar';
import { delivery } from '../src/delivery';
import type { ExerciseSession, ExpertResult, FitnessArtifact, NutritionArtifact, NutritionMeal, SessionSnapshot } from '../src/types';

it('03-E 工作台导出仅含当前安排的有效时段及通用标题',()=>{
  const row={id:'item-1',kind:'fixed' as const,local:false,label:'个人课程',date:'2099-01-02',
    start_time:'13:25',end_time:'14:00',details:['不公开备注'],source:'旧会话'};
  const ics=agendaCalendar([row,{...row,kind:'activity',start_time:'14:30',end_time:'15:00'},
    {...row,kind:'meal',date:'2099-01-03',label:'午餐'}, {...row,date:'2001-01-05'}]);
  expect(ics?.match(/BEGIN:VEVENT/g)).toHaveLength(3);
  expect(ics).toContain('SUMMARY:固定事项');
  expect(ics).toContain('SUMMARY:午餐');
  expect(ics).toContain('SUMMARY:运动');
  expect(ics).not.toMatch(/个人课程|不公开备注|旧会话|20010105|item-1/);
});

const friday = '2027-01-01';
const sunday = '2027-01-03';
const monday = '2027-01-04';
const breakfast: NutritionMeal = {
  meal_slot: 'breakfast', meal_kind: 'catalog', start_time: '07:05', end_time: '07:35',
  foods: ['私密食材 137 克\r\nURL:https://example.invalid'], meal_kcal: 386.2, cost_rmb: 12.91,
};
const workout: ExerciseSession = {
  day_of_week: 'Sun', start_time: '16:05', end_time: '16:25', is_fixed: false,
  label: '私密动作\r\nBEGIN:VALARM', exercise_kcal: 198.8,
};

function menu(rows: NutritionMeal[] = [breakfast], dates = [friday]): NutritionArtifact {
  return { daily_plans: Object.fromEntries(dates.map(date => [date, {
    meals: rows, budget_passed: null, total_intake_kcal: null, total_cost_rmb: null,
  }])) };
}

function activity(sessions = [workout], dates = [sunday]): FitnessArtifact {
  return {
    exercise_sessions: sessions, weekly_schedule_slots: [workout, { ...workout, label: '不导出固定安排', is_fixed: true }],
    daily_totals: Object.fromEntries(dates.map(date => [date, {
      estimated_exercise_kcal_per_day: null, total_tdee_kcal: null, sleep_hours_per_day: null, sleep_guard_passed: null,
    }])),
  };
}

function expert(artifact: NutritionArtifact | FitnessArtifact): ExpertResult {
  return {
    expert_id: 'daily_plans' in artifact ? 'nutritionist' : 'fitness_schedule',
    artifact_id: 'private-artifact', artifact_version: 1, chat_message: '原始答复包含健康信息',
    structured_artifact: artifact, evidences: [], judgments: [], conflicts: [], uncertainties: [],
  };
}

function team(meal_plan: NutritionArtifact | null, exercise_and_schedule: FitnessArtifact | null): SessionSnapshot {
  return {
    session_id: 'private-session', mode: 'dynamic', status: 'completed', pending_clarification: null,
    profile: { raw_text: '私密原话', user_id: 'private-user', daily_budget_rmb: 92.18 },
    artifacts: [expert(menu()), expert(activity())], evidences: [], judgments: [], conflicts: [],
    dispatch_logs: [], events: [], condition_changes: [],
    final_plan: {
      meal_plan, exercise_and_schedule, adopted_judgment_ids: [], summary_markdown: '健康说明',
      risk_redlines: [], uncertainty_clinic_list: ['待核对信息'], quarantine_notes: [], unresolved_conflicts: [],
    },
  };
}

function readEvents(file: string | null) {
  expect(file).toMatch(/^BEGIN:VCALENDAR\r\nVERSION:2\.0\r\n[\s\S]*\r\nEND:VCALENDAR\r\n$/);
  return [...file!.matchAll(/BEGIN:VEVENT\r\n([\s\S]*?)END:VEVENT\r\n/g)].map(([, block]) =>
    Object.fromEntries(block.trim().split('\r\n').map(line => line.split(':'))));
}

describe('本地日历只导出已发布的通用日程', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 30, 12, 0));
  });
  afterEach(() => { vi.useRealTimers(); });

  it('跨年、周日及周一以实际日期匹配动作，保持分钟并按时间排列', () => {
    const sessions: ExerciseSession[] = [
      { ...workout, day_of_week: 'Mon', start_time: '00:00', end_time: '00:15' },
      workout, { ...workout, day_of_week: 'Fri', start_time: '20:10', end_time: '20:45' },
    ];
    const view = delivery(team(menu(), activity(sessions, [monday, friday, sunday])), null);
    const events = readEvents(calendarFile(view));
    expect(events.map(({ SUMMARY, DTSTART, DTEND }) => [SUMMARY, DTSTART, DTEND])).toEqual([
      ['早餐', '20270101T070500', '20270101T073500'],
      ['运动', '20270101T201000', '20270101T204500'],
      ['运动', '20270103T160500', '20270103T162500'],
      ['运动', '20270104T000000', '20270104T001500'],
    ]);
    expect(events.every(e => /^\d{8}T\d{6}Z$/.test(e.DTSTAMP))).toBe(true);
  });

  it('不输出身份、健康、来源、动作、食材、计量、价格、链接或闹钟，UID 每次独立生成', () => {
    const view = delivery(team(menu(), activity()), null);
    const file = calendarFile(view);
    const events = readEvents(file);
    expect(events).toHaveLength(2);
    for (const event of events) {
      expect(Object.keys(event).sort()).toEqual(['CLASS', 'DTEND', 'DTSTAMP', 'DTSTART', 'SUMMARY', 'UID']);
      expect(event.CLASS).toBe('PRIVATE');
      expect(event.UID).toMatch(/^[\w-]+$/);
    }
    const again = readEvents(calendarFile(view));
    expect(new Set([...events, ...again].map(event => event.UID)).size).toBe(4);
    expect(file).not.toMatch(/private-|私密|健康|原始|待核对|137 克|386\.2|12\.91|92\.18|198\.8|https?:|URL:|VALARM|TZID|METHOD:|nutritionist|fitness_schedule/i);
  });

  it('按原始三餐位置恢复通用标题，排除正式投影中的留空和外食', () => {
    const row = { ...breakfast, meal_kind: undefined, meal_slot: undefined };
    const lunch = { ...row, start_time: '12:00', end_time: '12:30' };
    const dinner = { ...row, start_time: '18:00', end_time: '18:45' };
    const published = menu([row, lunch, dinner]);
    Object.assign(published.daily_plans, menu([
      { ...row, foods: ['未安排餐位'] }, lunch, { ...dinner, foods: ['外部餐食（详情未知）'] },
    ], [sunday]).daily_plans);
    expect(readEvents(calendarFile(delivery(team(published, null), null))).map(event => event.SUMMARY))
      .toEqual(['早餐', '午餐', '晚餐', '午餐']);
  });

  it('只按已发布单餐时段导出，未命名餐次不会泄露任意文本', () => {
    const rows: NutritionMeal[] = [
      { ...breakfast, meal_kind: 'skipped' }, { ...breakfast, meal_kind: 'external' },
      { ...breakfast, foods: [] }, { ...breakfast, meal_slot: '__proto__' },
    ];
    const single = expert({ ...menu(rows), planning_audit: { validation_status: 'incomplete', delivery_verified: true } });
    const events = readEvents(calendarFile(delivery(null, single)));
    expect(events.map(e => e.SUMMARY)).toEqual(['用餐']);
  });

  it('本地日期临界点过滤昨天，今天和将来均保留浮动时间', () => {
    for (const hour of [0, 23]) {
      vi.setSystemTime(new Date(2027, 0, 1, hour, 30));
      const plan = menu([breakfast], ['2026-12-31', friday, sunday]);
      expect(readEvents(calendarFile(delivery(null, expert(plan)))).map(e => e.DTSTART))
        .toEqual(['20270101T070500', '20270103T070500']);
    }
    vi.setSystemTime(new Date(2027, 0, 4));
    expect(calendarFile(delivery(team(menu(), activity()), null))).toBeNull();
  });

  it('夏令时跳转日也直接输出计划中的钟点，不加时区或 UTC 后缀', () => {
    const slot = { ...workout, start_time: '02:10', end_time: '02:40' };
    const plan = activity([slot], ['2027-03-14']);
    const [event] = readEvents(calendarFile(delivery(null, expert(plan))));
    expect([event.DTSTART, event.DTEND]).toEqual(['20270314T021000', '20270314T024000']);
  });

  it('同一时段、重复日期和周表副本仅导出一次，相邻运动各自保留', () => {
    const plan = activity([workout, { ...workout, label: '同段另一个动作' },
      { ...workout, start_time: '16:25', end_time: '16:45' }]);
    const view = delivery(team(menu([breakfast, breakfast]), plan), null);
    view.dates.push(sunday, friday);
    expect(readEvents(calendarFile(view)).map(e => e.DTSTART))
      .toEqual(['20270101T070500', '20270103T160500', '20270103T162500']);
  });

  it('同一时段的冲突餐名只保留通用单条，餐位占位符不会因错误分类而入历', () => {
    const rows = [breakfast, { ...breakfast, meal_slot: 'lunch' },
      { ...breakfast, start_time: '06:15', foods: ['未安排餐位'] },
      { ...breakfast, start_time: '06:20', foods: ['外部餐食（详情未知）'] }];
    const events = readEvents(calendarFile(delivery(team(menu(rows), null), null)));
    expect(events.map(event => [event.SUMMARY, event.DTSTART])).toEqual([['用餐', '20270101T070500']]);
  });

  it('无关的未发布餐单不会回填，也不遮蔽已核验的运动', () => {
    const snapshot = team(null, activity());
    snapshot.artifacts[0] = expert({ ...menu(), planning_audit: { delivery_verified: false } });
    expect(readEvents(calendarFile(delivery(snapshot, null))).map(event => event.SUMMARY)).toEqual(['运动']);
  });

  it('运动只使用已发布周内对应日期，不从餐单或歧义的第二周猜测', () => {
    const otherWeek = '2027-01-10';
    const published = team(menu([breakfast], [otherWeek]), activity());
    expect(readEvents(calendarFile(delivery(published, null))).map(e => e.DTSTART))
      .toEqual(['20270103T160500', '20270110T070500']);
    const ambiguous = activity([workout], [sunday, otherWeek]);
    expect(calendarFile(delivery(null, expert(ambiguous)))).toBeNull();
    const view = delivery(published, null);
    view.dates = [otherWeek];
    expect(readEvents(calendarFile(view)).map(e => e.SUMMARY)).toEqual(['早餐']);
  });

  it.each(['', '2027-2-03', '2027-02-29', '2027-04-31', '2027-13-04', '2027-01-01\r\nURL:bad'])(
    '日期非法不能滚到另一日 %j', date => {
      expect(calendarFile(delivery(null, expert(menu([breakfast], [date]))))).toBeNull();
    });

  it.each([
    ['7:30', '08:00'], ['00:00', '24:00'], ['23:45', '00:15'], ['08:00', '08:00'],
    ['07:60', '08:30'], ['', '08:30'], ['07:00', '08:00\r\nURL:bad'],
  ])('拒绝无效或跨日时段 %j 至 %j', (start_time, end_time) => {
    const plan = team(menu([{ ...breakfast, start_time, end_time }]), activity([{ ...workout, start_time, end_time }]));
    expect(calendarFile(delivery(plan, null))).toBeNull();
  });

  it('不移植固定时段，不猜测有跨日标记的结束日', () => {
    const plan = activity([{ ...workout, is_fixed: true }, { ...workout, end_day_of_week: 'Mon' }]);
    expect(calendarFile(delivery(null, expert(plan)))).toBeNull();
  });

  it('没有计划、候选被留空、未完成或仅有单独估算时均不产生文件', () => {
    expect(calendarFile(delivery(null, null))).toBeNull();
    expect(calendarFile(delivery(team(null, null), null))).toBeNull();
    for (const status of ['running', 'failed', 'waiting_clarification'] as const) {
      expect(calendarFile(delivery({ ...team(menu(), activity()), status }, null))).toBeNull();
    }
    const estimate = delivery(null, null);
    estimate.hasSchedule = true;
    estimate.separate = [{ date: friday, meal_slot: 'lunch', scene: '食堂', foods: ['私密食材'], meal_kcal: 320,
      cost_rmb: 10, source_ids: ['source'], included_in_week: false, status: 'checked',
      nutrition_type: 'catalog_estimate', price_type: 'scenario_synthetic' }];
    expect(calendarFile(estimate)).toBeNull();
  });

  it.each([
    { reason: 'follow_up_paused' }, { reason: 'follow_up_unconfirmed' }, { reason: 'red_flag' },
    { mode: 'safety_check' }, { mode: 'offline_fallback' }, { reason: 'model_unavailable' },
    { delivery_verified: false }, { validation_status: 'needs_revision' },
    { validation_status: 'unverified' }, { uncommitted_constraint_update: true },
  ])('有残留时段也拒绝暂停、回退或未核验候选 %j', planning_audit => {
    for (const artifact of [menu(), activity()]) {
      expect(calendarFile(delivery(null, expert({ ...artifact, planning_audit })))).toBeNull();
    }
  });

  it('团队有安全提醒或暂停标记时不沿用残留计划，正常复核通过后才可导出', () => {
    const snapshot = team(menu(), activity());
    snapshot.final_plan!.risk_redlines = ['安全提醒'];
    expect(calendarFile(delivery(snapshot, null))).toBeNull();
    snapshot.final_plan!.risk_redlines = [];
    snapshot.artifacts = [expert({ ...activity(), planning_audit: { reason: 'follow_up_paused' } })];
    expect(calendarFile(delivery(snapshot, null))).toBeNull();
    const directPause = team(menu(), { ...activity(), planning_audit: { reason: 'follow_up_paused' } });
    expect(calendarFile(delivery(directPause, null))).toBeNull();
    const verified = expert({ ...activity(), planning_audit: { retained_from: 'private-artifact', reason: 'follow_up_retained' } });
    expect(readEvents(calendarFile(delivery(null, verified))).map(e => e.SUMMARY)).toEqual(['运动']);
  });
});
