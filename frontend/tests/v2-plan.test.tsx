// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { App, ConfigProvider } from 'antd';
import { PlanView } from '../src/components/PlanView';
import { WorkspaceDrawer } from '../src/components/WorkspaceDrawer';
import { calendarFile } from '../src/calendar';
import { changesFrom, delivery, exportPlan, mealDescription, type Delivery } from '../src/delivery';
import { activityForDates, dayCosts, foodList, mealCostLabel, planGuard } from '../src/planFacts';
import { activityChanges, activityPrompt, mealScope, planRows, summarizeDays } from '../src/planSummary';
import { addDays, weekdayOfDate } from '../src/utils';
import type { ExerciseSession, FitnessArtifact, NutritionArtifact, NutritionMeal, SessionSnapshot } from '../src/types';

const originalStyle = window.getComputedStyle;
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class {observe(){} unobserve(){} disconnect(){}});
  vi.stubGlobal('matchMedia', (media:string) => ({
    media, matches:true, addEventListener:vi.fn(),removeEventListener:vi.fn(),
    addListener:vi.fn(),removeListener:vi.fn(),
  }));
  vi.stubGlobal('getComputedStyle',(node:Element) => originalStyle.call(window,node));
  vi.stubGlobal('fetch',vi.fn(() => {throw Error('offline');}));
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const first = '2099-12-25';
const second = addDays(first,7);
const third = addDays(first,14);

function meal(which = 2, day = 0):NutritionMeal {
  return {
    start_time:['07:00','12:30','18:30'][which], end_time:['07:25','13:05','19:00'][which],
    meal_slot:['breakfast','lunch','dinner'][which], meal_kind:'catalog', scene:'home',
    foods:['谷物'+(100+day)+'克（可食部，场景估价）','豆腐150克（可食部）'],
    meal_kcal:400+day, cost_rmb:5.05+which,
  };
}
function menu(count:number, slots = [0,1,2], start = first): NutritionArtifact {
  return {period_days:count, daily_plans:Object.fromEntries(Array.from({length:count},(_,i) => {
    const meals = slots.map(slot => meal(slot,i));
    return [addDays(start,i),{meals,total_cost_rmb:meals.reduce((sum,item) => sum+item.cost_rmb!,0),
      total_intake_kcal:meals.reduce((sum,item) => sum+item.meal_kcal!,0),budget_passed:slots.length===3?true:null}];
  })),planning_audit:{delivery_verified:true,period_summary:{
    period_days:count,meal_slots:slots.map(slot => meal(slot).meal_slot),
  }}};
}
function workout(date:string, title:string, start='15:20'):ExerciseSession {
  return {date,label:title,start_time:start,end_time:'16:00',day_of_week:weekdayOfDate(date),
    is_fixed:false,exercise_kcal:98.1};
}

function activity():FitnessArtifact {
  return {
    daily_totals:Object.fromEntries([first,second,third].map(date => [date,{
      estimated_exercise_kcal_per_day:98.1,total_tdee_kcal:null,sleep_hours_per_day:null,sleep_guard_passed:null,
    }])),
    exercise_sessions:[workout(first,'第一个动作'),workout(second,'第二个动作','15:10')],
    planning_audit:{mode:'model_tool_loop'},
  };
}

function team(meals:NutritionArtifact | null,fitness:FitnessArtifact | null = null):Delivery {
  const state:SessionSnapshot = {
    status:'completed',session_id:'private',mode:'dynamic',profile:{raw_text:'私人原话',daily_budget_rmb:25,
      fixed_schedule:[{date:second,day_of_week:weekdayOfDate(second),start_time:'09:00',end_time:'10:00',
        is_fixed:true,label:'私人安排'}]},
    pending_clarification:null,artifacts:[],evidences:[],judgments:[],conflicts:[],dispatch_logs:[],
    events:[],condition_changes:[],
    final_plan:{meal_plan:meals,exercise_and_schedule:fitness,risk_redlines:[],adopted_judgment_ids:[],
      uncertainty_clinic_list:[],quarantine_notes:[],summary_markdown:'',unresolved_conflicts:[]},
  };
  return delivery(state,null);
}

function show(result:Delivery,previous:Delivery|null = null) {
  const onDraft = vi.fn();
  const view = render(<ConfigProvider theme={{token:{motion:false}}}><App>
    <PlanView result={result} previous={previous} canEdit onDraft={onDraft}/>
  </App></ConfigProvider>);
  return {...view,onDraft};
}
const button = (name:string) => screen.getByRole('button',{name});
const click = (name:string) => fireEvent.click(button(name));

it('食堂供餐提醒与日期、餐次和时段同时绑定，复制和工作台一致，日历无私人信息', () => {
  const nutrition = menu(2);
  for (const day of Object.values(nutrition.daily_plans)) day.meals[2].scene = 'canteen';
  const result = team(nutrition);
  expect(exportPlan(result)).not.toContain('问问食堂');
  const check = {date:first,meal_slot:'dinner',start_time:'18:30',end_time:'19:00'};
  result.plan!.canteen_checks = [check];
  show(result);
  const note = '若还没确认，先问问食堂 18:30 能否打到饭。';
  expect(screen.getByText(note)).toBeTruthy();
  expect(exportPlan(result).split(note)).toHaveLength(2);
  expect(calendarFile(result)).not.toMatch(/能否打到饭|食堂|私人安排/);
  for (const override of [{date:second},{meal_slot:'lunch'},{start_time:'18:15'},{end_time:'19:15'}]) {
    result.plan!.canteen_checks = [{...check,...override}];
    expect(exportPlan(result)).not.toContain('问问食堂');
  }
  result.plan!.canteen_checks = [check];
  const slot = nutrition.daily_plans[first].meals[2];
  for (const field of [{recorded:true},{pending_time:'时间待核对'},{scene:'home'},{meal_kind:'external' as const}]) {
    nutrition.daily_plans[first].meals[2] = {...slot,...field};
    expect(exportPlan(result)).not.toContain('问问食堂');
  }
});

it('未排训练的作息日有真实睡眠和零额外消耗。文字保留七天，日历不含睡眠或私人日程',() => {
  const dates = Array.from({length:7},(_,i) => addDays(first,i));
  const fitness:FitnessArtifact = {
    daily_totals:Object.fromEntries(dates.map((day,i)=>[day,{
      estimated_exercise_kcal_per_day:i%2 ? 98.1 : 0,sleep_hours_per_day:8,
      sleep_guard_passed:true,total_tdee_kcal:null,
    }])),
    exercise_sessions:dates.filter((_,i)=>i%2).map(day=>workout(day,'步行')),
    planning_audit:{mode:'model_tool_loop',scope:'partial_week'},
  };
  const result = team(null,fitness);
  expect(planRows(result).map(r=>r.date)).toEqual(dates);
  expect(summarizeDays(planRows(result))).toMatchObject({exercises:3,trainingDays:3});
  const text = exportPlan(result);
  expect(text.match(/预计睡眠 8 小时/g)).toHaveLength(7);
  expect(text.match(/未排训练/g)).toHaveLength(4);
  expect(text.match(/当天计入基线以外的活动消耗约 0 kcal/g)).toHaveLength(4);
  expect(text).not.toMatch(/私人|组会/);
  const calendar = calendarFile(result)!;
  expect(calendar.match(/BEGIN:VEVENT/g)).toHaveLength(3);
  expect(calendar).not.toMatch(/睡眠|未排训练|私人|组会/);
  show(result);
  for (const date of dates) expect(button(date)).toBeDefined();
  expect(screen.getByText('未排训练')).toBeDefined();
  click('计划总览');
  expect(screen.getAllByText('未排训练')).toHaveLength(4);
  expect(screen.getAllByText('预计睡眠 8 小时')).toHaveLength(7);
  click('查看'+dates[1]+'的安排');
  expect(screen.getByText('预计额外消耗 98.1 kcal')).toBeDefined();
});

it('敏感或缺少校验的作息汇总不产生空白日，不从总量推测动作',()=>{
  const fitness = activity();
  Object.assign(fitness.daily_totals[third],{sleep_hours_per_day:8, estimated_exercise_kcal_per_day:0});
  const visible = () => planRows(team(null,fitness)).some(row=>row.date===third);
  expect(visible()).toBe(true);
  fitness.daily_totals[third].sleep_guard_passed = false;
  expect(visible()).toBe(false);
  fitness.daily_totals[third].sleep_guard_passed = true;
  for (const audit of [{mode:'safety_check'}, {reason:'red_flag'}, {reason:'model_unavailable'},
                        {delivery_verified:false}, {validation_status:'needs_revision'}]) {
    fitness.planning_audit=audit;
    expect(visible()).toBe(false);
    expect(exportPlan(team(null,fitness))).not.toContain('预计睡眠');
  }
  fitness.planning_audit={mode:'model_tool_loop'};
  fitness.exercise_sessions[0].date=undefined;
  expect(visible()).toBe(false);
  fitness.exercise_sessions=[];
  expect(visible()).toBe(false);
});

it('only drafts an affected day from published workouts after a real fixed conflict', () => {
  const before = team(menu(15),activity());
  const after = structuredClone(before);
  after.fitness!.exercise_sessions.pop();
  expect(activityPrompt(after,before,first)).toBeNull();
  after.fixed[0].start_time = '15:10';
  after.fixed[0].end_time = '16:00';
  const draft = activityPrompt(after,before,first)!.draft;
  expect(draft).toContain(second + ' 的第二个动作 50 分钟');
  expect(draft).not.toContain('私人安排');
  expect(draft).not.toContain('第一个动作');
  expect(activityPrompt(after,before,third)).toBeNull();
  expect(activityPrompt(after,undefined,first)).toBeNull();
  expect(activityPrompt({...after,safetyFirst:true},before,first)).toBeNull();
  expect(activityPrompt({...after,issues:['待核对']},before,first)).toBeNull();
  after.fitness!.exercise_sessions.push(workout(second,'新动作'));
  expect(activityPrompt(after,before,first)).toBeNull();
});

describe('跨周行动归属和多种导出',() => {
  it('同星期的两次不同运动只出现一次，固定日程使用其日期，旧星期歧义不猜测',() => {
    const fitness = activity();
    const result = team(menu(21),fitness);
    const rows = planRows(result);
    expect(rows[0].sessions.map(s => s.label)).toEqual(['第一个动作']);
    expect(rows[7].sessions.map(s => s.label)).toEqual(['第二个动作']);
    expect(rows[14].sessions).toHaveLength(0);
    expect(rows.filter(r => r.fixed.length).map(r => r.date)).toEqual([second]);
    expect(summarizeDays(rows)).toMatchObject({exercises:2,trainingDays:2,mealDays:21,subtotal:381.15});
    const text = exportPlan(result);
    expect(text.match(/第一个动作/g)).toHaveLength(1);
    expect(text.match(/第二个动作/g)).toHaveLength(1);
    expect(text).not.toMatch(/私人原话|私人安排|（可食部|场景估价）/);
    expect(text.indexOf('12:30–13:05')).toBeLessThan(text.indexOf('15:20–16:00'));
    expect(text.indexOf('15:20–16:00')).toBeLessThan(text.indexOf('18:30–19:00'));
    const file = calendarFile(result)!;
    expect(file.match(/BEGIN:VEVENT/g)).toHaveLength(65);
    expect(file.match(/SUMMARY:运动/g)).toHaveLength(2);
    expect(file).toContain('DTSTART:'+first.replaceAll('-','')+'T152000');
    expect(file).toContain('DTSTART:'+second.replaceAll('-','')+'T151000');
    expect(file).not.toMatch(/私人|动作|谷物|豆腐|¥|private/);
    for (const entry of fitness.exercise_sessions) entry.date = undefined;
    expect(activityForDates(fitness).size).toBe(0);
    expect(team(null,fitness).dates).toEqual([]);
    expect(exportPlan(team(menu(21),fitness))).not.toContain('第一个动作');
    expect(calendarFile(team(null,fitness))).toBeNull();
  });

  it('固定安排跨午夜时，只在实际覆盖的次日补上凌晨时段',() => {
    const d = team(menu(16));
    const next = addDays(first,1);
    d.fixed = [{date:first,day_of_week:weekdayOfDate(first),end_day_of_week:weekdayOfDate(next),
      start_time:'23:20', end_time:'06:40', is_fixed:true, label:'不公开的固定安排'}];
    const rows = planRows(d);
    expect(rows[0].fixed).toEqual(['23:20–次日 06:40']);
    expect(rows[1].fixed).toEqual(['00:00–06:40（前一晚延续）']);
    expect(rows[8].fixed).toEqual([]);
    d.fixed[0].date = null;
    expect(planRows(d)[8].fixed).toEqual(rows[1].fixed);
    expect(exportPlan(d)).not.toMatch(/23:20|06:40|不公开的固定安排/);
  });

  it('日期、星期、行动汇总不一致的记录不会迁移到其他周',() => {
    const plan = activity();
    plan.exercise_sessions[0].date = addDays(first,1);
    plan.exercise_sessions[1].day_of_week = weekdayOfDate(addDays(second,2));
    expect(activityForDates(plan).size).toBe(0);
    expect(calendarFile(team(null,plan))).toBeNull();
  });

  it.each([1,5,7,31,90,366])('%i 天逐日导出，不截为七天也不复制第一周',count => {
    const result = team(menu(count));
    const rows = planRows(result);
    expect(rows).toHaveLength(count);
    expect(summarizeDays(rows)).toMatchObject({subtotal:count*1815/100,mealSlots:count*3});
    const text = exportPlan(result);
    expect(text.match(/^\d{4}-\d{2}-\d{2} 周/gm)).toHaveLength(count);
    expect(text).toContain('谷物'+(99+count)+'克');
    const ics = calendarFile(result)!;
    expect(ics.match(/^BEGIN:VEVENT/gm)).toHaveLength(count*3);
    expect(ics).toContain('DTSTART:'+addDays(first,count-1).replaceAll('-','')+'T183000');
    expect(ics).not.toMatch(/私人|谷物|费用|¥/);
  },15000);
});

describe('范围、金额和有效计划',() => {
  it('每餐保留估价标记，重复的费用与未知运动消耗说明只出现一次',() => {
    const fitness = activity();
    fitness.exercise_sessions = ['10:00','15:20'].map(time =>
      ({...workout(first,'动作'+time,time),exercise_kcal:null}));
    fitness.daily_totals[first].estimated_exercise_kcal_per_day = null;
    const {container} = show(team(menu(1),fitness));
    const list = container.querySelector('.plan-timeline')!;
    expect(list.textContent?.match(/约/g)).toHaveLength(3);
    expect(list.textContent).not.toMatch(/消耗未知|场景估价/);
    expect(container.textContent?.match(/尚未估算热量/g)).toHaveLength(1);
    expect(container.textContent?.match(/场景估价/g)).toHaveLength(1);
  });

  it('只排晚餐时呈现实际范围，不拿晚餐当全天，也不把空餐当成零元',() => {
    const plan = menu(5,[2]);
    const result = team(plan);
    expect(mealScope(result,planRows(result))).toMatchObject({selected:'晚餐',missing:false,expected:5});
    expect(dayCosts(plan.daily_plans[first])).toMatchObject({allPriced:true,complete:false,subtotal:7.05});
    show(result);
    expect(screen.getByText(/只统计列出的 1 餐/)).toBeTruthy();
    expect(screen.queryByText('全天餐费')).toBeNull();
    expect(screen.queryByText('早餐')).toBeNull();
    click('计划总览');
    expect(screen.getByText('5 天 · 仅晚餐')).toBeTruthy();
    expect(screen.getByText('¥35.25')).toBeTruthy();
    expect(screen.queryByText('5 天未核齐')).toBeNull();
  });

  it('团队结果只保留餐位白名单时，按实际日期核对范围，混合不同餐位不做统一推断',() => {
    const meals = menu(5,[2]);
    delete meals.planning_audit;
    const result = team(meals);
    expect(mealScope(result,planRows(result))).toMatchObject({selected:'晚餐',missing:false,expected:5});
    meals.daily_plans[first].meals[0] = meal(1);
    expect(mealScope(result,planRows(result)).selected).toBe('');
    meals.daily_plans[first].meals = [];
    expect(mealScope(result,planRows(result))).toMatchObject({selected:'',missing:true,days:4});
  });

  it('明细只移除模板化说明，保留品种与份量，区别估价、本人提供和未知',() => {
    const m = {...meal(), foods:['苹果（带皮）120克（可食部，场景估价）（可食部）']};
    expect(mealDescription(m)).toBe('苹果（带皮）120克');
    expect(foodList(['豆腐150克（可食部）'])).toBe('豆腐150克');
    expect(mealCostLabel(m)).toBe('场景估价');
    expect(mealCostLabel({...m,meal_kind:'external',nutrition:{price_type:'model_estimate'}})).toBe('外食估价');
    expect(mealCostLabel({...m,meal_kind:'external',nutrition:{price_type:'user_reported'}})).toBe('本人提供');
    expect(mealCostLabel({...m,meal_kind:'external',cost_rmb:null})).toBe('');
    const result = team(menu(1,[2]));
    const day = result.nutrition!.daily_plans[first];
    day.meals[0] = {...day.meals[0],meal_kind:'external',cost_rmb:null,meal_kcal:null,foods:['隐藏私人备注']};
    day.total_cost_rmb = null; day.total_intake_kcal = null;
    const text = exportPlan(result);
    expect(text).not.toMatch(/隐藏私人备注|¥0/);
    expect(text).toContain('费用未知');
    expect(calendarFile(result)).toBeNull();
  });

  it('未核实的行动不会冒充正式日程，保留可用餐单',() => {
    const fitness = activity();
    fitness.planning_audit = {validation_status:'unverified',delivery_verified:false};
    const d = team(menu(1),fitness);
    expect(planRows(d)[0].sessions).toHaveLength(0);
    expect(planRows(d)).toHaveLength(1);
    expect(exportPlan(d)).not.toContain('第一个动作');
    expect(calendarFile(d)?.match(/BEGIN:VEVENT/g)).toHaveLength(3);
    show(d);
    expect(screen.getByText(/运动尚未核对/)).toBeTruthy();
    expect(screen.queryByText(/第一个动作/)).toBeNull();
    expect(button('调整午餐')).toBeTruthy();
  });

  it('冲突或日合计不一致时明确暂停导出',() => {
    const result = team(menu(1));
    result.conflicts.push({conflict_id:'private',code:'SCHEDULE_COLLISION',severity:'HIGH',
      raised_by:'engine',description:'时段有冲突',suggested_resolution:'调整',status:'OPEN'});
    expect(planGuard(result).reviewOnly).toBe(true);
    expect(calendarFile(result)).toBeNull();
    show(result);
    expect(screen.getByText(/有未解决的冲突/)).toBeTruthy();
    expect(screen.queryByRole('button',{name:'下载计划'})).toBeNull();
    expect(screen.queryByRole('button',{name:'复制计划'})).toBeNull();
    expect(screen.queryByRole('button',{name:'下载日历文件'})).toBeNull();
    result.conflicts = [];
    result.nutrition!.daily_plans[first].total_cost_rmb = 1;
    expect(planGuard(result).costProblem).toBe(true);
    expect(calendarFile(result)).toBeNull();
  });
});

describe('计划日期与改动',() => {
  it('只改时间时只展示起止变化；改了餐费也要完整展示两版',() => {
    const before = team(menu(7));
    const after = structuredClone(before);
    const supper = after.nutrition!.daily_plans[first].meals[2];
    supper.start_time = '20:15';
    supper.end_time = '20:45';
    const {container} = show(after,before);
    const card = container.querySelector('.change-summary')!;
    expect(card.textContent).toContain('20:15–20:45 · 仅调整时间');
    expect(card.textContent).not.toContain('豆腐');
    supper.cost_rmb = 8;
    expect(changesFrom(after,before)[0].timeOnly).toBe(false);
  });

  it('季度按七个日期浏览，直接跳到最后一天后可换月，选中日期准确带入调整草稿',async () => {
    const result = team(menu(90),activity());
    const {onDraft} = show(result);
    const group = () => within(screen.getByRole('group',{name:'计划日期'}));
    expect(group().getAllByRole('button')).toHaveLength(7);
    click('下一组日期');
    expect(button(second).getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByText(/第二个动作/)).toBeTruthy();
    expect(screen.queryByText(/第一个动作/)).toBeNull();
    const last = result.dates.at(-1)!;
    fireEvent.change(screen.getByLabelText('跳到计划日期'),{target:{value:last}});
    expect(button(last).getAttribute('aria-pressed')).toBe('true');
    expect(screen.getAllByText(/谷物189克/)).toHaveLength(3);
    click('计划总览');
    expect((screen.getByLabelText('总览月份') as HTMLSelectElement).value).toBe(last.slice(0,7));
    fireEvent.change(screen.getByLabelText('总览月份'),{target:{value:first.slice(0,7)}});
    click('查看'+first+'的安排');
    expect(button(first).getAttribute('aria-pressed')).toBe('true');
    click('调整15:20的运动');
    expect(onDraft).toHaveBeenCalledExactlyOnceWith(expect.stringContaining(first));
    expect(fetch).not.toHaveBeenCalled();
  });

  it('完整三餐的低能量提醒和预算分开展示，导出提醒一次，不误判部分餐位或外食',() => {
    const planned = menu(5);
    const result = team(planned);
    show(result);
    expect(screen.getByText(/三餐能量偏低/)).toBeTruthy();
    expect(exportPlan(result).match(/能量偏低/g)).toHaveLength(1);
    expect(exportPlan(team(menu(5,[0,1])))).not.toContain('能量偏低');
    planned.daily_plans[first].meals[2].meal_kind = 'external';
    expect(exportPlan(team(planned))).not.toContain('能量偏低');
  });

  it.each([['external','1 餐外食'],['skipped','1 个餐位留空']] as const)('只出现一种例外时明确显示 %s', (kind,label) => {
    const meals = menu(5);
    const day = meals.daily_plans[first];
    Object.assign(day.meals[2], {meal_kind:kind, scene:'external', meal_kcal:null, cost_rmb:null, foods:[]});
    Object.assign(day, {total_cost_rmb:null,total_intake_kcal:null});
    const result = team(meals);
    expect(result.schedule).toContain(label);
    const {container} = show(result);
    expect(container.querySelector('.plan-title')!.textContent).toContain(label);
    expect(container.textContent).not.toContain('外食外出就餐');
    click('计划总览');
    expect(button('查看'+first+'的安排').textContent).toContain(label);
  });

  it('末日晚餐改聚餐只起草一次，保留真实用餐时段，不把外出说成跳餐',async () => {
    const result = team(menu(90),activity());
    const {onDraft} = show(result);
    const date = result.dates.at(-1)!;
    fireEvent.change(screen.getByLabelText('跳到计划日期'),{target:{value:date}});
    click('调整晚餐');
    fireEvent.click(await screen.findByRole('menuitem',{name:'留给外出聚餐'}));
    expect(onDraft).toHaveBeenCalledExactlyOnceWith(expect.stringContaining(date));
    expect(onDraft.mock.calls[0][0]).toContain('晚餐改为外出聚餐，保留用餐时段，菜品和费用待确认');
    expect(onDraft.mock.calls[0][0]).not.toMatch(/不排餐|留空|跳过/);
    expect(fetch).not.toHaveBeenCalled();
  });

  it('修改第 74 天晚餐后只定位到对应一个餐位，行动按实际日期比较',() => {
    const before = team(menu(90),activity());
    const after = structuredClone(before);
    const date = after.dates[73];
    after.nutrition!.daily_plans[date].meals[2].foods = ['本次更新150克'];
    expect(changesFrom(after,before).map(c => [c.date,c.label])).toEqual([[date,'晚餐']]);
    expect(activityChanges(after,before)).toEqual([]);
    show(after,before);
    expect(button(date).getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByText(/1 个餐位变化/)).toBeTruthy();
    expect(screen.getAllByText(/本次更新150克/)).toHaveLength(2);
    after.fitness!.exercise_sessions[1].start_time = '15:05';
    expect(activityChanges(after,before).map(c => c.date)).toEqual([second]);
  });

  it('长计划批量修改时按所选日期查看旧版和新版，避免一次铺开全年内容',() => {
    const before = team(menu(366));
    const after = structuredClone(before);
    for (const day of Object.values(after.nutrition!.daily_plans)) day.meals[2].foods = ['替换食材120克'];
    const {container} = show(after,before);
    const panel = container.querySelector('.change-summary')!;
    expect(panel.querySelectorAll('del')).toHaveLength(1);
    expect(panel.textContent).toContain('366 个餐位变化');
    fireEvent.click(panel.querySelector('summary')!);
    const last = after.dates.at(-1)!;
    fireEvent.change(screen.getByLabelText('查看改动日期'),{target:{value:last}});
    expect(panel.querySelector('del')?.textContent).toContain('谷物465克');
    fireEvent.click(panel.querySelector('button')!);
    expect(button(last).getAttribute('aria-pressed')).toBe('true');
  });

  it('日期覆盖包含今天时优先进入今天，跳至末日后可一键回来',() => {
    vi.useFakeTimers({toFake:['Date']});
    vi.setSystemTime(new Date(second+'T14:00:00'));
    const result = team(menu(15));
    show(result);
    expect(button(second).getAttribute('aria-current')).toBe('date');
    expect(button(second).getAttribute('aria-pressed')).toBe('true');
    click('下一组日期');
    expect(button(third).getAttribute('aria-pressed')).toBe('true');
    click('今天');
    expect(button(second).getAttribute('aria-pressed')).toBe('true');
  });

  it('切换提醒和计划页签后保留工作台浏览日期', async () => {
    render(<ConfigProvider theme={{token:{motion:false}}}><App>
      <WorkspaceDrawer result={team(menu(15))} previous={null} status="completed" historical={false}
        initialTab="plan" onDraft={vi.fn()} onClose={vi.fn()}/>
    </App></ConfigProvider>);
    click('下一组日期');
    fireEvent.click(screen.getByText('提醒'));
    fireEvent.click(screen.getByText('计划'));
    expect(button(second).getAttribute('aria-pressed')).toBe('true');
  });
});
