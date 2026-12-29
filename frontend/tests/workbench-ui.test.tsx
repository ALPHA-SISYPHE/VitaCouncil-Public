// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import VitaCouncilApp from '../src/App';
import { PROMPTS } from '../src/constants';
import { PlanView } from '../src/components/PlanView';
import { homeIngredients } from '../src/components/PrepList';
import { delivery } from '../src/delivery';
import { calendarFile } from '../src/calendar';
import { exportPlan } from '../src/exportPlan';
import { pastPlan, planRows, sceneOf, summarizeDays } from '../src/planSummary';
import type { ExpertResult, NutritionMeal, SessionSnapshot } from '../src/types';

vi.hoisted(() => {
  // Ant Design X checks for browser notifications when the module is imported.
  if (typeof window !== 'undefined' && !('Notification' in window)) Object.defineProperty(window, 'Notification', {value:class {}});
});
const getStyle = window.getComputedStyle;
beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  vi.stubGlobal('ResizeObserver', class {observe(){} unobserve(){} disconnect(){}});
  vi.stubGlobal('matchMedia', (media:string) => ({
    media, matches:false, addEventListener:vi.fn(),removeEventListener:vi.fn(),
    addListener:vi.fn(),removeListener:vi.fn(),
  }));
  // jsdom does not implement pseudo elements used in Ant Design's scrollbar measurement.
  vi.stubGlobal('getComputedStyle', (node:Element) => {
    const style = getStyle.call(window,node);
    if (node instanceof HTMLTextAreaElement) {
      for (const attr of ['padding-top','padding-bottom','border-top-width','border-bottom-width']) {
        if (!Number.isFinite(parseFloat(style.getPropertyValue(attr)))) style.setProperty(attr,'0px');
      }
    }
    return style;
  });
  vi.stubGlobal('fetch',vi.fn(async (path:string) => {
    if (path === '/api/workspace') return Response.json({model:'离线验证',mode:'custom'});
    return Response.json({detail:'离线未发送'}, {status:503});
  }));
});
afterEach(() => {
  cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals();
});
const openApp = () => render(<ConfigProvider theme={{token:{motion:false}}}><AntdApp><VitaCouncilApp/></AntdApp></ConfigProvider>);
const btn = (name:string|RegExp) => screen.getByRole('button',{name});
const input = () => screen.getByRole('textbox') as HTMLTextAreaElement;

describe('示例只准备草稿，发送需用户主动执行',() => {
  it.each([
    ['budget','营养师','/api/experts/nutritionist/turn'],
    ['injury','行动教练','/api/experts/fitness_schedule/turn'],
    ['misleading','风控专家','/api/experts/risk_auditor/turn'],
    ['comprehensive','健康专家团','/api/chat/start'],
  ])('%s 选择匹配的入口并真正走对应接口',async (key,actor,path) => {
    openApp();
    await screen.findByText('离线验证');
    const item = PROMPTS.find(row => row.key === key)!;
    fireEvent.click(screen.getByText(item.label));
    expect(input().value).toEqual(item.prompt);
    expect(btn('切换专家，当前'+actor)).toBeDefined();
    expect(fetch).toHaveBeenCalledTimes(1);
    fireEvent.click(btn('发送'));
    const requests = vi.mocked(fetch).mock.calls.filter(([,init]) => init?.method === 'POST');
    expect(requests).toHaveLength(1);
    expect(requests[0][0]).toBe(path);
    expect(JSON.parse(String(requests[0][1]?.body)).profile).toEqual({raw_text:item.prompt});
    expect(await screen.findByText(/未收到|未确认|离线未发送|尚未确认/,{}, {timeout:4500})).toBeDefined();
    expect(input().value).toBe(item.prompt);
  },15000);

  it('已有手写内容时必须先明确替换，取消不会改问题、切专家或发送',async () => {
    openApp();
    await screen.findByText('离线验证');
    fireEvent.change(input(),{target:{value:'保留这段草稿'}});
    fireEvent.click(screen.getByText(PROMPTS.find(item => item.key === 'injury')!.label));
    expect(await screen.findByRole('dialog',{name:'用示例替换正在写的问题？'})).toBeDefined();
    fireEvent.click(btn('保留原文'));
    expect(input().value).toBe('保留这段草稿');
    expect(btn('切换专家，当前健康专家团')).toBeDefined();
    expect(fetch).toHaveBeenCalledTimes(1);
  },10000);
});

const date1 = '2099-01-01', date2 = '2099-01-02';
const meal: NutritionMeal = {meal_slot:'lunch',scene:'canteen',meal_kind:'catalog',foods:['目录食材'],
  start_time:'11:30',end_time:'12:00',meal_kcal:381,cost_rmb:8.71};
const extra: NutritionMeal = {...meal,meal_slot:'dinner',scene:'external',meal_kind:'external',foods:['个人备注'],
  start_time:'18:00',end_time:'18:30',meal_kcal:null,cost_rmb:null};
function meals() {
  const common = {total_cost_rmb:null, total_intake_kcal:null,budget_passed:null};
  const artifact = {daily_plans:{
    [date1]:{...common,meals:[meal],macros_g:{protein_g:17.2, fat_g:0}},
    [date2]:{...common,meals:[meal,extra]},
  }, planning_audit:{delivery_verified:true,daily_budget_rmb:42}};
  const result:ExpertResult = {expert_id:'nutritionist',artifact_id:'demo',artifact_version:1,chat_message:'示意',
    structured_artifact:artifact,conflicts:[],evidences:[],judgments:[],uncertainties:[]};
  return delivery(null,result);
}
describe('从汇总回到同一天的实际计划', () => {
  it('已吃的目录餐支持补记实付，不能重新排餐或自动把更正发出去', () => {
    const onDraft = vi.fn();
    const result = meals();
    result.nutrition!.daily_plans[date1].meals[0] = {...meal,recorded:true,cost_rmb:null};
    render(<PlanView result={result} previous={null} canEdit onDraft={onDraft}/>);
    expect(screen.queryByRole('button',{name:'调整午餐'})).toBeNull();
    fireEvent.click(btn('更正份量或实付'));
    expect(onDraft).toHaveBeenCalledWith(expect.stringContaining(date1));
    expect(onDraft).toHaveBeenCalledWith(expect.stringContaining('午餐'));
    expect(fetch).not.toHaveBeenCalled();
  });
  it('用餐费按分合计，外食不作为零元，未知金额整日保留未知', () => {
    const value=meals();
    const rows=planRows(value);
    expect(summarizeDays(rows)).toMatchObject({subtotal:17.42,mealDays:2,incomplete:2});
    expect(rows[1]).toMatchObject({subtotal:8.71,external:1,complete:false});
    const reduced = {...value,nutrition:{daily_plans:{[date2]:{...value.nutrition!.daily_plans[date2],meals:[extra]}}},dates:[date2]};
    expect(summarizeDays(planRows(reduced)).subtotal).toBeNull();
    expect(sceneOf({...meal,scene:'__proto__'})).toBe('');
    expect(pastPlan(value,'2099-01-02')).toBe(false);
    expect(pastPlan(value,'2099-01-03')).toBe(true);
  });
  it('总览展示天数和已知费用，选择后打开明细且不改草稿', () => {
    const onDraft=vi.fn();
    render(<PlanView result={meals()} previous={null} canEdit onDraft={onDraft}/>);
    expect(screen.getByText('蛋白质 17.2 g')).toBeDefined();
    expect(screen.getByText('脂肪 0 g')).toBeDefined();
    expect(screen.getByText('食堂')).toBeDefined();
    fireEvent.click(btn('计划总览'));
    const panel=within(screen.getByRole('region',{name:'计划总览'}));
    expect(panel.getByText('¥17.42')).toBeDefined();
    expect(panel.getByText('2 天未核齐')).toBeDefined();
    fireEvent.click(btn('查看'+date2+'的安排'));
    expect(btn(date2).getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByText(/外出就餐/)).toBeDefined();
    expect(screen.queryByText(/个人备注/)).toBeNull();
    expect(onDraft).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });
  it.each(['external','skipped'] as const)('空餐位 %s 只能起草重新安排，不能修改不存在的菜品',kind => {
    const onDraft=vi.fn();
    const result=meals();
    result.nutrition!.daily_plans[date2].meals[1]={...extra,meal_kind:kind};
    render(<PlanView result={result} previous={null} canEdit onDraft={onDraft}/>);
    fireEvent.click(btn(date2));
    expect(screen.queryByRole('button',{name:'调整晚餐'})).toBeNull();
    expect(btn('调整午餐')).toBeDefined();
    fireEvent.click(btn('重新安排晚餐'));
    expect(onDraft).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(/^其他餐次不变，请重新安排2099-01-02.*晚餐。$/));
    expect(fetch).not.toHaveBeenCalled();
  });
  it('日历在本地生成，格式和文件名可用于导入',async () => {
    const save = vi.fn(() => 'blob:test');
    const urls: string[] = [];
    vi.stubGlobal('URL',class extends URL {static createObjectURL=save; static revokeObjectURL=vi.fn();});
    vi.spyOn(HTMLAnchorElement.prototype,'click').mockImplementation(function(this:HTMLAnchorElement){urls.push(this.download);});
    render(<PlanView result={meals()} previous={null} canEdit onDraft={vi.fn()}/>);
    fireEvent.click(btn('下载日历文件'));
    await waitFor(()=>expect(urls).toEqual(['VitaCouncil-'+date1+'.ics']),{timeout:4000});
    expect(save).toHaveBeenCalledWith(expect.objectContaining({type:'text/calendar;charset=utf-8'}));
    expect(fetch).not.toHaveBeenCalled();
  });
  it('历史状态和运动安全暂停不提供日历及调整入口', () => {
    const result = meals();
    const {rerender}=render(<PlanView result={result} previous={null} canEdit={false} onDraft={vi.fn()}/>);
    expect(screen.queryByRole('button',{name:'下载日历文件'})).toBeNull();
    expect(screen.queryByRole('button',{name:'调整午餐'})).toBeNull();
    rerender(<PlanView result={{...result,safetyFirst:true}} previous={null} canEdit onDraft={vi.fn()}/>);
    expect(screen.getByText(/保留的安排仅供回看/)).toBeTruthy();
    expect(screen.queryByRole('button',{name:'复制计划'})).toBeNull();
    expect(screen.queryByRole('button',{name:'下载计划'})).toBeNull();
    expect(screen.queryByRole('button',{name:'下载日历文件'})).toBeNull();
    expect(screen.queryByRole('button',{name:'调整午餐'})).toBeNull();
  });
  it('运动停练不吞掉同版单独复核过的餐单，导出保留提醒，日历仅有餐次', () => {
    const meal_plan = meals().nutrition!;
    const stop = '请暂停运动并及时就医。';
    const snapshot = {session_id:'exercise-hold',mode:'dynamic',status:'completed',pending_clarification:null,
      artifacts:[],evidences:[],judgments:[],events:[],dispatch_logs:[],condition_changes:[],conflicts:[],
      profile:{raw_text:'活动暂停，饮食照旧'}, final_plan:{
      exercise_stop:stop, independent_meals:true, meal_plan, exercise_and_schedule:null, summary_markdown:stop,
      risk_redlines:[], adopted_judgment_ids:[], quarantine_notes:[], unresolved_conflicts:[], uncertainty_clinic_list:[],
    }} as SessionSnapshot;
    const result = delivery(snapshot,null);
    const {rerender} = render(<PlanView result={result} previous={null} canEdit onDraft={vi.fn()}/>);
    expect(screen.getByText(/请暂停运动并及时就医。餐单已单独核对/)).toBeTruthy();
    expect(btn('下载计划')).toBeTruthy();
    expect(btn('下载日历文件')).toBeTruthy();
    expect(screen.queryByRole('button',{name:'调整午餐'})).toBeNull();
    expect(exportPlan(result)).toContain(stop);
    expect(exportPlan(result)).toContain('目录食材');
    expect(calendarFile(result)?.match(/SUMMARY:午餐/g)).toHaveLength(2);
    expect(calendarFile(result)).not.toMatch(/运动|暂停|就医/);
    for (const change of [{immediate_alerts:['立即处理']},{safety_interrupted:true},{pending_changes:['等等']},
      {writing:true},{final_plan:{...snapshot.final_plan!,independent_meals:undefined}},
      {final_plan:{...snapshot.final_plan!,risk_redlines:['勿进食']}},
      {final_plan:{...snapshot.final_plan!,quarantine_notes:['尚未核实']}}]) {
      const blocked = delivery({...snapshot,...change},null);
      rerender(<PlanView result={blocked} previous={null} canEdit onDraft={vi.fn()}/>);
      expect(screen.queryByRole('button',{name:'下载计划'})).toBeNull();
      expect(calendarFile(blocked)).toBeNull();
    }
    rerender(<PlanView result={result} previous={null} canEdit={false} onDraft={vi.fn()}/>);
    expect(screen.queryByRole('button',{name:'下载计划'})).toBeNull();
  });
  it.each([false,true])('已有余料不再列入待备，缺一项时只提示该项 %s', addRice => {
    const result = meals();
    result.nutrition!.daily_plans[date1].meals[0] = {...meal,scene:'home'};
    result.preparation = [{date:date1,meal_slot:'lunch',meal_index:0,ingredients:[
      {name:'鸡蛋',food_id:'egg',grams:100,basis:'原料生重',from_stock:true},
      ...addRice ? [{name:'大米',food_id:'rice',grams:60,basis:'原料生重'}] : [],
    ]}];
    render(<PlanView result={result} previous={null} canEdit onDraft={vi.fn()}/>);
    fireEvent.click(screen.getByText('备餐清单'));
    expect(screen.getByText(/家中已有 · 鸡蛋 100 克/)).toBeTruthy();
    expect(screen.queryByRole('checkbox',{name:/鸡蛋/})).toBeNull();
    expect(screen.queryAllByRole('checkbox')).toHaveLength(Number(addRice));
    expect(screen.getByText(addRice ? '还需准备 1 项' : '按现有食材够用，不用另买')).toBeTruthy();
  });
  it('只合并已确认的居家用量，排除过去日期和外食，切换时按所选范围显示', () => {
    const result = meals();
    for (const date of result.dates) result.nutrition!.daily_plans[date].meals[0] = {...meal, scene:'home'};
    result.preparation = result.dates.map(date => ({date,meal_slot:'lunch',meal_index:0,ingredients:[
      {name:'大米',food_id:'rice',grams:90.5,basis:'原料生重'}]}));
    expect(homeIngredients({result,today:date1})?.items[0].grams).toBe(181);
    expect(homeIngredients({result,today:date2})?.items[0].grams).toBe(90.5);
    expect(homeIngredients({result,today:'2100-01-01'})).toBeNull();
    expect(homeIngredients({result:{...result,nutrition:null},today:date1})).toBeNull();
    expect(homeIngredients({result:{...result,safetyFirst:true},today:date1})).toBeNull();
    const misplaced = {...result.preparation[1],meal_index:1,meal_slot:'dinner' as const};
    expect(homeIngredients({result:{...result,preparation:[misplaced]},today:date1})).toBeNull();
    const {rerender} = render(<PlanView result={result} previous={null} canEdit onDraft={vi.fn()}/>);
    fireEvent.click(screen.getByText('备餐清单'));
    expect(screen.getByText(/90.5 克/)).toBeDefined();
    fireEvent.click(screen.getByRole('checkbox'));
    expect(screen.getByText('全部已备好')).toBeDefined();
    fireEvent.click(btn('计划总览'));
    expect(screen.getByText(/181 克/)).toBeDefined();
    expect(screen.getByText('还需准备 1 项')).toBeDefined();
    rerender(<PlanView result={result} previous={null} canEdit={false} onDraft={vi.fn()}/>);
    expect(screen.queryByText('备餐清单')).toBeNull();
  });

  it('优先说明紧急中断，不把中途失效的候选说成专家故障', () => {
    const state: SessionSnapshot={session_id:'demo',status:'completed',mode:'dynamic',profile:{raw_text:'示例'},
      artifacts:[],judgments:[],evidences:[],conflicts:[],events:[],condition_changes:[],pending_clarification:null,
      dispatch_logs:[{step_index:1,action:'INVOKE_EXPERT',target_expert:'nutritionist',reason:'',timestamp:'',outcome:'已中断'}],
      final_plan:{risk_redlines:['已停止'],meal_plan:null,exercise_and_schedule:null,adopted_judgment_ids:[],
        uncertainty_clinic_list:[],unresolved_conflicts:[],quarantine_notes:[],summary_markdown:''}};
    const view = delivery(state,null);
    expect(view.safetyFirst).toBe(true);
    expect(view.issues).toEqual([]);
    state.final_plan!.risk_redlines=[];
    expect(delivery(state,null).issues.join('')).toContain('营养师未返回可用结果');
  });
});
