import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import Answer from '../src/components/Answer';
import { PlanView } from '../src/components/PlanView';
import { changesFrom, delivery, exportPlan, mealDescription, mealKind, trustedLink } from '../src/delivery';
import type {
  ExpertId, ExpertResult, FinalHealthPlan, FitnessArtifact, NutritionArtifact,
  NutritionMeal, SessionSnapshot, StructuredArtifact,
} from '../src/types';

// 仅验证展示逻辑。合成数值用于区分零、未知和已知小计。
const dates = ['2026-12-29', '2026-12-30', '2026-12-31', '2027-01-01', '2027-01-02', '2027-01-03', '2027-01-04'];
const lunch: NutritionMeal = {
  meal_slot: 'lunch', meal_kind: 'catalog', foods: ['豆腐100克（可食部，场景估价）'],
  start_time: '12:00', end_time: '12:30', meal_kcal: 390, cost_rmb: 8.25,
};
const breakfast: NutritionMeal = {
  ...lunch, meal_slot: 'breakfast', foods: ['燕麦'], start_time: '07:30', end_time: '08:00',
};
const dinner: NutritionMeal = {
  ...lunch, meal_slot: 'dinner', foods: ['蔬菜'], start_time: '18:30', end_time: '19:00',
};

function menu(meals: NutritionMeal[], audit: Record<string, unknown> = {}): NutritionArtifact {
  const daily_plans = Object.fromEntries(dates.map(day => [day, {
    meals: day === dates[3] ? meals : [], budget_passed: null, total_intake_kcal: null, total_cost_rmb: null,
  }]));
  return { daily_plans, planning_audit: audit };
}

function exercise(reason?: string): FitnessArtifact {
  return {
    exercise_sessions: [{
      day_of_week: 'Fri', start_time: '17:00', end_time: '17:20',
      label: '快走', is_fixed: false, exercise_kcal: null,
    }],
    daily_totals: Object.fromEntries(dates.map(day => [day, {
      estimated_exercise_kcal_per_day: null, total_tdee_kcal: null, sleep_hours_per_day: null, sleep_guard_passed: null,
    }])),
    planning_audit: { reason },
  };
}

function result(id: ExpertId, artifact: StructuredArtifact, version = 1): ExpertResult {
  return {
    expert_id: id, artifact_id: id + '-' + version, artifact_version: version, chat_message: '本轮答复',
    structured_artifact: artifact, evidences: [], conflicts: [], judgments: [], uncertainties: [],
  };
}

function finished(artifacts: ExpertResult[], plan: Partial<FinalHealthPlan> = {}): SessionSnapshot {
  return {
    session_id: 'demo', mode: 'dynamic', status: 'completed', profile: { raw_text: '原话不应出现在导出中' },
    pending_clarification: null, artifacts, evidences: [], judgments: [], conflicts: [],
    dispatch_logs: [], events: [], condition_changes: [],
    final_plan: {
      meal_plan: null, exercise_and_schedule: null, adopted_judgment_ids: [], summary_markdown: '',
      risk_redlines: [], uncertainty_clinic_list: [], quarantine_notes: [], unresolved_conflicts: [], ...plan,
    },
  };
}

it('计划展示已确认的固定时段，不导出私人日程名称或未确认时段', () => {
  const snapshot = finished([], {meal_plan:menu([lunch])});
  const slot = {day_of_week:'Fri' as const,start_time:'19:00',end_time:'21:00',label:'个人日程',is_fixed:true};
  snapshot.profile.fixed_schedule = [
    slot,
    {...slot, start_time:'22:00', end_time:'03:00', end_day_of_week:'Sat'},
    {...slot,is_fixed:false,start_time:'13:00',end_time:'14:00'},
    {...slot,day_of_week:'Tue',start_time:'04:00',end_time:'05:00'},
  ];
  const value = delivery(snapshot,null);
  const html = renderPlan(value);
  expect(html).toContain('固定日程 · 19:00–21:00、22:00–次日 03:00');
  expect(html).not.toMatch(/个人日程|13:00|04:00/);
  expect(exportPlan(value)).not.toMatch(/个人日程|19:00|22:00/);
  snapshot.safety_interrupted=true;
  expect(delivery(snapshot,null).fixed).toEqual([]);
});

it('未采纳运动候选时只提示一次，并保留已正式发布的餐单', () => {
  const snapshot = finished([result('fitness_schedule',exercise('model_unavailable'))],{meal_plan:menu([lunch])});
  const value = delivery(snapshot,null);
  expect(value.issues).toEqual(['运动安排仍需核对，本轮未发布']);
  expect(value.schedule).toBe('1 餐');
  expect(value.sessions).toEqual([]);
});

function showMenu(meals: NutritionMeal[], audit?: Record<string, unknown>) {
  return delivery(null, result('nutritionist', menu(meals, audit)));
}

function renderPlan(value: ReturnType<typeof delivery>, previous: ReturnType<typeof delivery> | null = null) {
  return renderToStaticMarkup(<PlanView result={value} previous={previous} canEdit={false} onDraft={() => {}} />);
}

describe('只展示允许交付的结果', () => {
  it('风控专家未返回时仍在对话直显引擎已发布的安全提醒', () => {
    const view = delivery(finished([],{risk_redlines:['请及时求助']}),null);
    expect(view.unvoicedAlerts).toEqual(['请及时求助']);
    expect(view.safetyFirst).toBe(true);
    expect(view.caption).toBe('先关注安全提示');
    expect(view.hasSchedule).toBe(false);
  });

  it('运行中新增的最终提醒不会被先前已回答的风控消息掩盖', () => {
    const earlier = result('risk_auditor',{redlines:['先前的提醒']});
    earlier.chat_message = '先前的提醒';
    const view = delivery(finished([earlier],{risk_redlines:['先前的提醒','新增的本地安全提醒']}),null);
    expect(view.safetyFirst).toBe(true);
    expect(view.unvoicedAlerts).toEqual(['新增的本地安全提醒']);
    expect(view.hasSchedule).toBe(false);
  });

  it('新协议下安全提醒只对当前可见风控意见去重，隐藏、错版或后台原文不能抵消提醒',()=>{
    const health=result('risk_auditor',{redlines:['先前的提醒']});
    health.chat_message='先前的提醒';
    const turn=finished([health],{risk_redlines:['先前的提醒','公开提醒']});
    const base={role:'risk_auditor',version:1,source:'expert',status:'opinion',links:[],
      public_text:'公开提醒',verification:'opinion'} as const;
    const event={type:'expert_message' as const,event_id:1,session_id:'demo',payload:health,timestamp:''};
    turn.events=[event];
    turn.group_thread={protocol:2,cards:{[health.artifact_id]:{...base,links:[]}}};
    expect(delivery(turn,null).unvoicedAlerts).toEqual(['先前的提醒']);
    for (const extra of [{background:true},{blocked:true},{version:2},{public_text:''}]) {
      turn.group_thread.cards[health.artifact_id]={...base,...extra,links:[]};
      expect(delivery(turn,null).unvoicedAlerts).toEqual(['先前的提醒','公开提醒']);
    }
    turn.group_thread.cards[health.artifact_id]={...base,links:[]};
    turn.events=[];
    expect(delivery(turn,null).unvoicedAlerts).toEqual(['先前的提醒','公开提醒']);
  });

  it('紧急插话后不从旧答复复用门诊预约或参考链接，普通复核仍可使用', () => {
    const source = {id:'entry',title:'常规就医入口',organization:'示例机构',status:'directory',
      url:'https://english.shanghai.gov.cn/'};
    const prior = result('risk_auditor',{assessment_metadata:{care_navigation:[source]}});
    const snapshot = finished([prior], {risk_redlines:['需要立即求助']});
    snapshot.safety_interrupted = true;
    const alert = delivery(snapshot,null);
    expect(alert.stopped).toBe(true);
    expect(alert.references).toEqual([]);
    expect(alert.results).toEqual([prior]);
    expect(delivery(finished([prior]),null).references).toEqual([source]);
    const paused = result('fitness_schedule',{exercise_sessions:[],daily_totals:{},
      planning_audit:{pause_reason:'prior_self_emergency'}});
    expect(delivery(finished([prior,paused]),null).references).toEqual([source]);
  });

  it('家属安全核对优先，本人的已核对方案和家属提醒分开', () => {
    const response = result('fitness_schedule',{...exercise(),
      planning_audit:{mode:'safety_check',reason:'consultation',retained_from:'previous'}});
    response.judgments.push({owner:'fitness_schedule',topic:'安全提醒',node_id:'alert',claim:'请家人及时求助',
      artifact_version:1,status:'PENDING',evidence_ids:[]});
    const view = delivery(null,response);
    expect(view.safetyFirst).toBe(true);
    expect(view.redlines).toEqual(['请家人及时求助']);
    expect(view.stopped).toBe(false);
    expect(view.schedule).toBe('1 个训练动作');
    expect(view.caption).not.toContain('沿用');
    expect(exportPlan(view)).not.toContain('请先暂停运动');
  });

  it('终版留空时不从专家草案回填餐单或运动，也不写进导出', () => {
    const snapshot = finished([result('nutritionist', menu([lunch])), result('fitness_schedule', exercise())]);
    const view = delivery(snapshot, null);
    expect(view.nutrition).toBeNull();
    expect(view.fitness).toBeNull();
    expect(view.hasSchedule).toBe(false);
    expect(view.dates).toEqual([]);
    expect(view.issues.join(' ')).toMatch(/餐单.*运动/);
    expect(exportPlan(view)).not.toMatch(/豆腐|快走|原话不应/);
  });

  it.each(['running', 'failed', 'waiting_clarification'] as const)('%s 阶段不把旧快照当作新成果', status => {
    const snapshot = finished([], { meal_plan: menu([lunch]), exercise_and_schedule: exercise() });
    const view = delivery({ ...snapshot, status }, null);
    expect(view.hasSchedule).toBe(false);
    expect(exportPlan(view)).not.toMatch(/豆腐|快走/);
  });

  it.each([
    { validation_status: 'needs_revision' },
    { delivery_verified: false },
    { uncommitted_constraint_update: true },
  ])('单专家未通过核验的草案不可导出 %j', audit => {
    const view = showMenu([lunch], audit);
    expect(view.hasSchedule).toBe(false);
    expect(view.nutrition).toBeNull();
    expect(exportPlan(view)).not.toContain('豆腐');
  });

  it('显示上轮已核验餐单时清楚标明沿用，普通答疑不制造餐位变更', () => {
    const original = showMenu([lunch]);
    const follow = showMenu([lunch], { reason: 'consultation', retained_from: 'nutritionist-1' });
    expect(follow.retained).toBe(true);
    expect(follow.caption).toContain('沿用');
    expect(changesFrom(follow, original)).toEqual([]);
  });

  it('营养安全停止时不显示残留餐位，也不能从导出取回', () => {
    const view = showMenu([lunch], { reason: 'red_flag' });
    expect(view.stopped).toBe(true);
    expect(view.nutrition).toBeNull();
    expect(view.dates).toEqual([]);
    expect(view.hasSchedule).toBe(false);
    expect(exportPlan(view)).not.toContain('豆腐');
  });

  it('改餐被拒时，只在原餐单可以展示的情况下提示仍显示原餐单', () => {
    const rejected = { turn_outcome: 'rejected' };
    const prior = showMenu([lunch], rejected);
    expect(prior.hasSchedule).toBe(true);
    expect(prior.issues.join(' ')).toContain('仍显示原餐单');
    const blocked = showMenu([lunch], { ...rejected, uncommitted_constraint_update: true });
    expect(blocked.hasSchedule).toBe(false);
    expect(blocked.issues.join(' ')).toContain('本轮未发布');
    expect(blocked.issues.join(' ')).not.toContain('仍显示原餐单');
    expect(exportPlan(blocked)).not.toContain('豆腐');
  });

  it('单专家安全停止和模型不可用都不应展示残留训练', () => {
    for (const reason of ['red_flag', 'model_unavailable']) {
      const view = delivery(null, result('fitness_schedule', exercise(reason)));
      expect(view.stopped).toBe(reason === 'red_flag');
      expect(view.hasSchedule).toBe(false);
      expect(exportPlan(view)).not.toContain('快走');
    }
  });

  it('团队按最新版本处理暂停，保留最终核准的餐位和风险提示', () => {
    const old = result('fitness_schedule', exercise());
    const stop = result('fitness_schedule', { ...exercise('red_flag'), exercise_sessions: [] }, 2);
    const view = delivery(finished([stop, old], {
      meal_plan: menu([lunch]), risk_redlines: ['暂停原训练', '暂停原训练'], uncertainty_clinic_list: ['等待复核'],
    }), null);
    expect(view.stopped).toBe(true);
    expect(view.redlines).toEqual(['暂停原训练']);
    expect(view.sessions).toEqual([]);
    const text = exportPlan(view);
    expect(text).toContain('豆腐');
    expect(text).toContain('等待复核');
    expect(text).not.toContain('快走');
  });
});

describe('七天协议与实际计划范围', () => {
  it('七个日期键可以只有一餐或完全空白，不误报一周 21 餐', () => {
    expect(showMenu([]).hasSchedule).toBe(false);
    const view = showMenu([lunch], { daily_budget_rmb: 12 });
    expect(view.dates).toEqual(['2027-01-01']);
    expect(view.schedule).toBe('1 餐');
    expect(view.budget).toBe(12);
    const html = renderPlan(view);
    expect(html).toContain('已知餐费小计');
    expect(html).toContain('¥8.25');
    expect(html).toContain('预算 ¥12');
    expect(html).not.toContain('全天餐费');
    expect(html).toContain('午餐');
    expect(html).not.toContain('早餐');
  });

  it('终版与运动同日只列一次，预算为零不丢失，导出不带原话及审计记录', () => {
    const snapshot = finished([], {
      meal_plan: menu([lunch]), exercise_and_schedule: exercise(), quarantine_notes: ['不应导出的记录'],
    });
    snapshot.profile.daily_budget_rmb = 0;
    const view = delivery(snapshot, null);
    expect(view.budget).toBe(0);
    expect(view.dates).toEqual(['2027-01-01']);
    const text = exportPlan(view);
    expect(text.match(/2027-01-01 周五/g)).toHaveLength(1);
    expect(text).toContain('12:00–12:30 午餐');
    expect(text).toContain('390 kcal');
    expect(text).toContain('¥8.25');
    expect(text).toContain('17:00–17:20 快走');
    expect(text).not.toMatch(/原话不应|不应导出|2026-12-29/);
  });

  it('外食和留空不冒充已配餐，未知费用和热量不写成零', () => {
    const unknown = { meal_kcal: null, cost_rmb: null, foods: ['外食私有备注'] };
    const view = showMenu([
      breakfast, { ...lunch, ...unknown, meal_kind: 'external' }, { ...dinner, ...unknown, meal_kind: 'skipped' },
    ]);
    expect(view.schedule).toContain('1 餐');
    expect(view.schedule).toContain('2 个外食或留空餐位');
    const text = exportPlan(view);
    expect(text).toContain('外出就餐');
    expect(text).toContain('此餐留空');
    expect(text).toContain('费用未知');
    expect(text).toContain('热量未知');
    expect(text).not.toMatch(/外食私有备注|¥0|· 0 kcal/);
    expect(mealKind({ ...lunch, meal_kind: undefined, foods: ['未安排餐位'] })).toBe('skipped');
    expect(mealDescription({ ...lunch, meal_kind: undefined, foods: ['外部餐食（详情未知）'] })).toContain('外出就餐');
  });

  it('按日期和餐位匹配局部变化，顺序变化、未涉及日期不计入', () => {
    const original = menu([breakfast, lunch, dinner]);
    original.daily_plans[dates[1]].meals = [lunch];
    const modified = structuredClone(original);
    const replacement = { ...lunch, foods: ['豆腐200克'], cost_rmb: 10.5 };
    modified.daily_plans[dates[3]].meals = [dinner, replacement, breakfast];
    const before = delivery(null, result('nutritionist', original));
    const after = delivery(null, result('nutritionist', modified, 2));
    expect(changesFrom(after, before)).toEqual([{ date: dates[3], label: '午餐', from: lunch, to: replacement }]);
    const html = renderPlan(after, before);
    expect(html).toContain('1 个餐位变化');
    expect(html).toContain('<del>');
    expect(html).toContain('豆腐200克');
  });

  it('没有餐次扩展的终版，仍可定位三餐中仅时间变动的一餐', () => {
    const meals = [breakfast, lunch, dinner].map(meal => ({ ...meal, meal_slot: undefined }));
    const prior = showMenu(meals);
    const next = showMenu([meals[0], { ...meals[1], start_time: '12:05' }, meals[2]]);
    expect(changesFrom(next, prior).map(item => item.label)).toEqual(['午餐']);
  });
});

describe('复合任务与部分结果', () => {
  const side = {date:'2026-12-25', meal_slot:'dinner', scene:'home', foods:['单餐豆腐120克'],
    meal_kcal:162.7, cost_rmb:1.48, status:'checked', included_in_week:false, nutrition_type:'catalog_estimate',
    price_type:'scenario_synthetic', source_ids:['FOOD'], price_source_ids:['PRICE']};

  function estimateOnly() {
    const item = result('nutritionist',menu([], {
      scope:'no_plan_yet', delivery_verified:false, validation_status:'incomplete', standalone_meals:[side],
    }));
    const day = (item.structured_artifact as NutritionArtifact).daily_plans;
    day[side.date] = day[dates[0]];
    delete day[dates[0]];
    item.evidences.push({source_type:'TOOL_CALC', verification_status:'VERIFIED',
      created_by:'nutritionist', source_ref:item.artifact_id+'.standalone_delivery',
      snippet:JSON.stringify([side]), evidence_id:'s1'});
    return item;
  }
  it('当日单餐另有本轮计算依据而周单未完成时，可回看和导出已核算一餐', () => {
    const view = delivery(null,estimateOnly());
    expect(view.separate).toEqual([side]);
    expect(view.hasSchedule).toBe(true);
    expect(view.nutrition).toBeNull();
    expect(view.issues).toEqual(['仅完成单餐估算，七日餐单尚未生成']);
    expect(view.dates).toEqual([]);
    const html = renderPlan(view);
    expect(html).toContain('晚餐单独估算');
    expect(html).not.toMatch(/计划日期|全天餐费|这轮没有可展示的日程/);
    const text = exportPlan(view);
    expect(text).toContain('七日餐单尚未生成');
    expect(text).toContain('单餐豆腐120克');
    expect(text).not.toContain('2027-01-01');
  });
  it.each(['wrong_version','pending','bad_json','mismatch','other_day','conflict','red_flag','rejected','withheld'])(
    '部分交付没有一致、有效的本轮回执时不展示单餐 %s',reason => {
      const item = estimateOnly(), ev = item.evidences[0];
      const audit = item.structured_artifact.planning_audit as Record<string,unknown>;
      if (reason === 'wrong_version') ev.source_ref = 'old.standalone_delivery';
      if (reason === 'pending') ev.verification_status = 'PENDING';
      if (reason === 'bad_json') ev.snippet = '[';
      if (reason === 'mismatch') ev.snippet = JSON.stringify([{...side,cost_rmb:2}]);
      if (reason === 'other_day') {
        audit.standalone_meals = [{...side,date:dates[3]}];ev.snippet=JSON.stringify(audit.standalone_meals);
      }
      if (reason === 'conflict') audit.unresolved_constraints = ['x'];
      if (reason === 'red_flag') audit.reason='red_flag';
      if (reason === 'rejected') audit.turn_outcome='rejected';
      const view = reason === 'withheld' ? delivery(finished([item]),null) : delivery(null,item);
      expect(view.hasSchedule).toBe(false);
      expect(exportPlan(view)).not.toContain('单餐豆腐');
    });

  it('单独核算不混入周餐单与周内日费用', () => {
    const view = showMenu([lunch], {standalone_meals:[side]});
    expect(view.dates).toEqual([dates[3]]);
    expect(view.schedule).toBe('1 餐');
    const html = renderPlan(view);
    expect(html).toContain('晚餐单独估算');
    expect(html).toContain('FOOD');
    expect(html).toContain('PRICE');
    expect(html).toContain('¥8.25');
    expect(html).toContain('¥1.48');
    expect(exportPlan(view)).toContain('单独估算，不计入周餐单');
  });

  it('未核算、重复日期或已撤下的临时餐不能展示', () => {
    const view = showMenu([lunch], {standalone_meals:[{...side,status:'unverified'},
      {...side,date:dates[0]}, {...side,source_ids:[]}, {...side,included_in_week:true},
      {...side,meal_kcal:null}]});
    expect(view.separate).toEqual([]);
    const pending = menu([lunch], {standalone_meals:[side]});
    const withheld = delivery(finished([result('nutritionist',pending)]),null);
    expect(withheld.separate).toEqual([]);
    expect(exportPlan(withheld)).not.toContain('单餐豆腐');
  });

  it('有运动也必须说明失败的配餐请求', () => {
    const attempt = menu([], {planning_limit:{kind:'physically_infeasible'},
      validation_status:'incomplete', delivery_verified:false});
    const view = delivery(finished([result('nutritionist',attempt)], {exercise_and_schedule:exercise()}),null);
    expect(view.hasSchedule).toBe(true);
    expect(view.issues).toContain('本轮未生成餐单');
    expect(exportPlan(view)).toContain('本轮未生成餐单');
    expect(view.sessions).toHaveLength(1);
  });

  it('正常咨询没有周餐时不报排餐失败', () => {
    expect(showMenu([], {validation_status:'incomplete', delivery_verified:false,
      planning_limit:{kind:'consultation_only'}}).issues).toEqual([]);
  });

  it('旧运动未经复核应警示，用户主动暂停不报失败', () => {
    const view = (reason:string) => delivery(null, result('fitness_schedule',
      {...exercise(reason),exercise_sessions:[]}));
    expect(view('follow_up_unconfirmed').issues).toContain('原运动安排尚未复核');
    expect(view('follow_up_paused').issues).toEqual([]);
  });
});

describe('来源链接和模型答复', () => {
  it('资料只接受允许的 HTTPS 来源，按引用编号去重', () => {
    const url = 'https://www.sport.gov.cn/guide';
    expect(trustedLink(url)).toBe(url);
    for (const invalid of [
      'http://www.sport.gov.cn/guide', 'https://www.sport.gov.cn.example.org/', 'https://example.org/',
      'https://www.sport.gov.cn:8443/guide', 'https://demo@www.sport.gov.cn/', '/guide', 'about:blank',
    ]) expect(trustedLink(invalid)).toBeNull();
    const source = { id: 'ref-1', title: '演示资料', organization: '演示机构', status: 'verified', url };
    const view = delivery(null, result('risk_auditor', { assessment_metadata: {
      health_references: [source, { ...source, id: 'unknown', url: 'https://example.org/' }], care_navigation: [source],
    } }));
    expect(view.references).toEqual([source]);
  });

  it('Markdown 支持可横向查看的表格，同时不主动加载图片或创建跳转链接', () => {
    const text = '| 周五 | 费用 |\n| --- | --- |\n| 午餐 | **8 元** |\n\n' +
      '[点击查看](https://www.sport.gov.cn/) ![示意](https://example.org/image.png) <img src="/hidden.png">';
    const html = renderToStaticMarkup(<Answer content={text} />);
    expect(html).toContain('aria-label="回复表格"');
    expect(html).toContain('<table>');
    expect(html).toContain('<strong>8 元</strong>');
    expect(html).toContain('点击查看');
    expect(html).not.toMatch(/<a\b|<img\b|<link\b|href=|src=/);
  });
});
