import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {calendarFile} from '../src/calendar';
import {delivery} from '../src/delivery';
import {exportPlan} from '../src/exportPlan';
import type {ActivityLog,ExerciseSession,FitnessArtifact,NutritionDay,NutritionMeal} from '../src/types';

const date = '2027-01-01';
const ref = 'https://pacompendium.com/sports/';
function activity() {
  const session:ExerciseSession = {
    date, day_of_week:'Fri', start_time:'10:15', end_time:'11:05', is_fixed:false, label:'羽毛球',
    exercise_kcal:236.3, guide:{place:'球场',equipment:'球拍',effort:'休闲双打',cue:'开局先轻松对拉。',fallback:'下雨就休息。',
      before_min:15,after_min:20,met:5.5,assumption:'按休闲对打估算。',source_code:'15030',source_url:ref},
  };
  const log:ActivityLog = {
    date, label:'羽毛球', id:'private-activity-id', active_min:30, elapsed_min:50,
    met:5.5, intensity:'休闲双打', net_kcal:141.8, gross_kcal:173.3,
    reference:'羽毛球',source_code:'15030',source_url:ref, assumption:'等场时间不计。',
    weight_kg:60, active_estimated:false,baseline_included:false,replaces_start_time:'10:15',
  };
  const plan:FitnessArtifact = {exercise_sessions:[session],daily_totals:{[date]:{
    estimated_exercise_kcal_per_day:141.8,total_tdee_kcal:null,sleep_hours_per_day:null,sleep_guard_passed:null,
  }},activity_log:[log],actual_totals:{[date]:141.8}};
  return {plan,session,log};
}
function meal():NutritionMeal {
  return {meal_slot:'dinner',meal_kind:'catalog',start_time:'18:00',end_time:'18:30',cost_rmb:8.5,
    foods:['豆腐','米饭'],meal_kcal:402,price_type:'scenario_synthetic',
    serving:{title:'豆腐焖饭',order:'点一份豆腐配饭。',alternative:'没有豆腐可换鸡蛋。',method:'盖上锅盖焖。',minutes:15,
      assumptions:['按一小碗熟饭估。'],ingredients:[{food_id:'rice', name:'米饭', grams:150, basis:'熟重'}],
      sources:[{url:'https://unapproved.invalid/private',title:'不受信的来源',support:'不应输出'}]}};
}
function day():NutritionDay {
  return {meals:[meal()],budget_passed:null,total_intake_kcal:402,total_cost_rmb:8.5,daily_budget_rmb:30};
}
function published(nutrition:NutritionDay|null, fitness:FitnessArtifact|null) {
  return {...delivery(null,null),hasSchedule:true,dates:[date],
    nutrition:nutrition ? {daily_plans:{[date]:nutrition}} : null,fitness};
}

describe('已发布计划的文字和日历使用同一份明细',() => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(new Date(2026,11,30,12)); });
  afterEach(() => { vi.useRealTimers(); });
  it('保留制作和运动要点，日历仅含通用标题',() => {
    const {plan} = activity();
    plan.activity_log = [];
    const result = published(day(),plan);
    const text = exportPlan(result);
    for (const part of ['豆腐焖饭','点一份','150 克','熟重','换鸡蛋','盖上锅盖','约 15 分钟','一小碗',
      '10:15–11:05 羽毛球','球拍','50 分钟','轻松对拉','下雨就休息','休闲双打','预留 20 分钟','5.5 MET',ref]) {
      expect(text).toContain(part);
    }
    expect(text).not.toMatch(/unapproved|不受信|不应输出|private-/);
    const file = calendarFile(result);
    expect(file?.match(/BEGIN:VEVENT/g)).toHaveLength(2);
    expect(file).not.toMatch(/羽毛球|豆腐|鸡蛋|球拍|402 kcal|¥|MET|https?:/);
  });
  it('实绩替代同场计划，保留其他训练并去掉重复参考链接',() => {
    const {plan,session} = activity();
    plan.exercise_sessions.push({...session,start_time:'14:00',end_time:'14:10',exercise_kcal:47.3});
    plan.daily_totals[date].estimated_exercise_kcal_per_day = 189.1;
    plan.daily_totals[date].total_tdee_kcal = 2189.1;
    const result = published(null,plan);
    const text = exportPlan(result);
    expect(text).toContain('实际活动 30 分钟');
    expect(text).toContain('全程 50 分钟');
    expect(text).toContain('额外消耗约 141.8 kcal');
    expect(text).toContain('总消耗约 173.3 kcal');
    expect(text).toContain('替代原定 10:15');
    expect(text).toContain('基线以外的活动消耗约 189.1 kcal');
    expect(text).toContain('含基线的全天总消耗约 2189.1 kcal');
    expect(text).not.toMatch(/10:15–11:05|236\.3|private-/);
    expect(text.split(ref)).toHaveLength(2);
    const file = calendarFile(result);
    expect(file).toContain('T140000');
    expect(file).not.toContain('T101500');
  });
  it('同场连续动作只计首尾转场，换场或中断后重新预留',()=>{
    const {plan,session}=activity();
    plan.activity_log=[];
    const middle={...session,start_time:'11:05',end_time:'11:15'};
    const last={...session,start_time:'11:15',end_time:'11:30'};
    plan.exercise_sessions=[last,session,middle];
    const text=()=>exportPlan(published(null,plan));
    expect(text().match(/开始前预留/g)).toHaveLength(1);
    expect(text().match(/结束后预留/g)).toHaveLength(1);
    last.guide={...session.guide!,place:'教室'};
    expect(text().match(/开始前预留/g)).toHaveLength(2);
    middle.start_time='11:08';
    expect(text().match(/结束后预留/g)).toHaveLength(3);
  });
  it('只有实绩也能导出文字，未知值不写成零，基线已含时提示去重',() => {
    const {plan, log} = activity();
    plan.exercise_sessions = [];
    Object.assign(log,{active_estimated:true,baseline_included:true,net_kcal:null,gross_kcal:null});
    plan.daily_totals[date].estimated_exercise_kcal_per_day = null;
    const result = published(null,plan);
    const text = exportPlan(result);
    expect(text).toContain('活动时长估计');
    expect(text).toContain('不再重复加算');
    expect(text).toContain('额外消耗未知');
    expect(text).not.toContain('0 kcal');
    expect(calendarFile(result)).toBeNull();
  });
  it('时间待定与已经付过钱的餐位不产生提醒，其他餐位照常入历',() => {
    const {plan,session} = activity();
    plan.activity_log = [];
    session.pending_time = '冲突待核实';
    const d = day();
    d.meals.push({...meal(),meal_slot:'breakfast',start_time:'07:00',end_time:'07:30',recorded:true},
      {...meal(),meal_slot:'lunch',start_time:'12:00',end_time:'12:30',pending_time:'待定'});
    d.total_cost_rmb = 25.5;
    const result=published(d,plan);
    const text = exportPlan(result);
    expect(text).toContain('时间待定');
    expect(text).not.toMatch(/07:00|12:00|10:15/);
    expect(text).toContain('已记录 早餐');
    expect(text).toContain('实付 ¥8.50');
    const file = calendarFile(result);
    expect(file?.match(/BEGIN:VEVENT/g)).toHaveLength(1);
    expect(file).toContain('SUMMARY:晚餐');
  });
  it('两餐合并支付不拆价、不遗漏、不重复计入，未计热量保持未知',() => {
    const d=day();
    d.meals.unshift(...['breakfast','lunch'].map(meal_slot => ({...meal(),meal_slot,meal_kind:'external' as const,
      foods:['不能输出的个人备注'],cost_rmb:null,meal_kcal:null,recorded:true})));
    Object.assign(d,{total_cost_rmb:27.75,known_cost_subtotal_rmb:27.75,total_intake_kcal:null,
      actual_spend_rmb:19.25,remaining_budget_rmb:2.25,
      payment_groups:[{date,meal_slots:['breakfast','lunch'],amount_rmb:19.25}]});
    const text = exportPlan(published(d,null));
    expect(text).toContain('早餐、午餐合并实付 ¥19.25');
    expect(text).toContain('全天餐费 ¥27.75');
    expect(text).toContain('扣除已知餐费后余 ¥2.25');
    expect(text).toContain('热量未知');
    expect(text).not.toMatch(/个人备注|费用未知|¥9\.6/);
  });
  it('未发布和正在更改的计划不生成日历或泄露预览字段',() => {
    const {plan} = activity();
    for (const flags of [{writing:true},{preview:true},{pendingChanges:['time']}]) {
      const d = {...published(day(),plan), ...flags};
      expect(calendarFile(d)).toBeNull();
      expect(exportPlan(d)).not.toMatch(/豆腐|羽毛球/);
    }
  });
  it('账目与实付不符时不导出冲突的合计，禁止拼接来源查询参数',() => {
    const d = day();
    d.total_cost_rmb = 300;
    d.meals[0].serving!.sources.push({url:ref+'?person=private',title:'个人备注',support:'未公开'});
    const result = published(d,null);
    expect(exportPlan(result)).toContain('餐费合计待核对');
    expect(exportPlan(result)).not.toMatch(/300|所列餐次合计|private|个人备注/);
    expect(calendarFile(result)).toBeNull();
  });
  it('暂停或待验证时不单独恢复训练和消耗',() => {
    const {plan} = activity();
    for (const planning_audit of [{reason:'follow_up_paused'},{delivery_verified:false}]) {
      const result=published(null,{...plan,planning_audit});
      expect(exportPlan(result)).not.toMatch(/羽毛球|141\.8|236\.3/);
      expect(calendarFile(result)).toBeNull();
    }
  });
});
