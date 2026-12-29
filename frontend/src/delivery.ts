import { foodList, mealCostLabel, planGuard, planWeekday, slotMinutes } from './planFacts';
import { cancelledByChange } from './group';
import { publicOpinion, publicText, usesPublication } from './groupPublication';
import type { ChatMessage, DispatchEvent, ExpertId, ExpertResult, FitnessArtifact, GroupCard, HistoryRecord, MealCoordination, NutritionArtifact,
  NutritionMeal, RiskArtifact, SessionSnapshot, SessionStatus } from './types';
import { expertLabel, getPlanDates, latestResults, localToday } from './utils';
import { EXPERTS, teamName } from './constants';

export const actionNames: Record<string,string> = {
  INVOKE_EXPERT:'咨询专家', VERIFY_CLAIM:'核对依据', REVISE_ARTIFACT:'调整方案',
  INCREMENTAL_REPLAN:'根据新条件调整', QUARANTINE_AND_REFOCUS:'排除不可靠信息',
  REQUEST_CLARIFICATION:'确认必要信息', SYNTHESIZE_AND_STOP:'汇总本轮意见',
};
export function readableStep(text:string):string {
  return text.replace(/\b(risk_auditor|fitness_schedule|nutritionist)\b/g, id => expertLabel(id as ExpertId))
    .replace(/；剩余调用\s*\d+/g,'')
    .replace(/黑板已有/g,'参考了')
    .replace(/SCHEDULE_COLLISION/g,'餐时与日程冲突')
    .replace(/BUDGET_EXCEEDED/g,'超出预算')
    .replace(/MISSING_CRITICAL_LAB/g,'缺少判断所需的检查信息');
}
export function assignedTask(log?:DispatchEvent) {
  if (log?.target_expert && !log._local && typeof log.assignment === 'string' &&
      ['INVOKE_EXPERT','REVISE_ARTIFACT','INCREMENTAL_REPLAN'].includes(log.action)) {
    return readableStep(log.assignment.trim());
  }
  return '';
}
export function actionText(log: DispatchEvent, publicName=false): string {
  const assigned = assignedTask(log);
  const label = assigned && log.review_only ? '请求后台复核' : actionNames[log.action] ?? '处理请求';
  if (!log.target_expert) return label;
  return (assigned && !publicName ? teamName(log.target_expert) : expertLabel(log.target_expert)) + ' · ' + label;
}
export const toolNames: Record<string,string> = {
  search_health_references:'查阅健康资料', find_care_directory:'查询就医入口',
  lookup_exercises:'查阅动作库',check_exercise_red_flags:'检查停练信号',declare_nutrition_intent:'确认改餐范围',
  validate_nutrition_constraints:'核对配餐要求',explain_planning_limit:'说明计划限制',
  validate_health_observations:'核对症状与指标', report_boundary_signals:'检查资料缺口及相关性',
  calculate_meal_or_plan:'计算餐单', apply_scoped_meal_revision:'局部调整餐单',
  lookup_food_facts:'查阅食材库', estimate_energy_needs:'估算能量需求',
  check_available_slots:'核对可用时段', commit_fitness_plan:'记录运动安排',
  check_red_flags:'核对安全信号', check_exercise_safety:'核对运动风险',
  review_published_activity:'复核已有运动计划', lookup_health_guidance:'查阅本地风险规则',
  build_visit_brief:'整理就诊要点',
  find_activity:'查找活动强度参考', estimate_activity:'核算实际活动',
};

export type HealthReference = {
  previous?: boolean;
  id: string; title: string; organization: string; url: string; summary?: string;
  locator?: string; checked_at?: string; scope?: string; steps?: string;
  status: 'verified' | 'unavailable' | 'changed' | 'directory' | 'excerpt' | 'catalog';
  origin?: string; published_at?: string; quote?: string; support?: string; limitation?: string;
  kind?: 'hospital' | 'doctor' | 'department'; department?: string; specialty?: string;
  hospital?: string; doctor?: string; region?: string;
};

export interface VisitBrief {
  user_concern?: string | null;
  provided_labs?: { name:string; value:number | string; unit:string; reference_range?:string | null; date?:string | null }[];
  provided_medications?: string[]; notes?: string[]; questions_to_clarify?: string[]; boundary?: string;
}

interface ToolActivity {
  tool: string; kind: string; result?: {status?: string; failure_codes?: string[]};
}
export interface SeparateMeal {
  date: string; meal_slot:'breakfast'|'lunch'|'dinner'; scene:string; foods:string[];
  meal_kcal:number; cost_rmb:number|null; source_ids:string[]; price_source_ids?:string[];
  included_in_week:false; status:'checked'; nutrition_type:'catalog_estimate'; price_type:'scenario_synthetic';
}
export interface TrialEstimate {
  scene: string; ingredients: {name:string; grams:number; basis:string; code:string}[];
  energy_kcal:number; protein_g:number|null; cost_rmb:number|null; source_url:string;
}
export interface Audit {
  trial_estimates?: TrialEstimate[];
  collaboration_revision_log?: {
    date:string; meal_index:number; conflict_ids?:string[]; observed_artifact_id?:string;
    before?:NutritionMeal; after?:NutritionMeal;
  }[];
  period_choice_required?: boolean;
  period_summary?: {
    start_date: string; end_date: string; period_days: number; meal_slots: string[]; planned_meals: number;
    catalog_meals: number; unknown_cost_meals: number; known_cost_subtotal_rmb: number;
    total_cost_rmb: number | null; budget_passed: boolean | null;
  };
  visit_brief?: VisitBrief;
  standalone_meals?: SeparateMeal[];
  scope?:string; unresolved_constraints?: unknown[];
  planning_limit?: {kind?:string};
  reason?: string; retained_from?: string; mode?: string; turn_outcome?: string;
  recheck_only?: boolean;
  changed_meals?: unknown[]; changed_dates?: unknown[]; verification_failed?: boolean;
  restrictions?: unknown[]; confirmed_findings?: unknown[];
  based_on?: {session_id?:string;artifact_id?:string;artifact_version?:number};
  pause_reason?: string; pending_emergency?: boolean;
  red_flag_check?: {
    tool?: string; status?: string; level?: string; must_stop_exercise?: boolean;
  };
  validation_status?: string; delivery_verified?: boolean; uncommitted_constraint_update?: boolean;
  daily_budget_rmb?: number; requested_scope?: string;
  tool_trace?: ToolActivity[]; warnings?: string[];
  health_references?: HealthReference[]; care_navigation?: HealthReference[];
}

export function auditOf(item?: ExpertResult | null): Audit {
  const art = item?.structured_artifact;
  return (art?.assessment_metadata ?? art?.planning_audit ?? {}) as Audit;
}

const allowedHosts = new Set([
  'pacompendium.com', 'www.cdc.gov', 'www.nhs.uk', 'www.ars.usda.gov', 'www.nhc.gov.cn', 'fgw.yingkou.gov.cn',
  'www.ncbi.nlm.nih.gov', 'www.canada.ca', 'fdc.nal.usda.gov',
  'www.huashan.org.cn','www.rjh.com.cn','www.bjhmoh.cn','www.bjcyh.com.cn','www.easthospital.cn',
  'cs.medjournals.cn','wjw.fujian.gov.cn','wjw.hubei.gov.cn','wjw.chaoyang.gov.cn','wjw.beijing.gov.cn',
  'wjw.shanxi.gov.cn','www.sport.gov.cn','www.beijing.gov.cn','english.shanghai.gov.cn','app.gjzwfw.gov.cn',
]);
export function trustedLink(value: string): string | null {
  try {
    const url = new URL(value);
    if (url.protocol === 'https:' && !url.username && !url.password && !url.port && allowedHosts.has(url.hostname))
      return url.href;
  } catch { /* Ignore invalid source data. */ }
  return null;
}

function sourcesFor(results: ExpertResult[]) {
  const found = new Map<string, HealthReference>();
  for (const item of results) {
    const audit = auditOf(item);
    for (const source of [...(audit.health_references ?? []), ...(audit.care_navigation ?? [])]) {
      if (source?.id && trustedLink(source.url) && (!source.previous || !found.has(source.id))) found.set(source.id, source);
    }
  }
  return [...found.values()];
}

export function mealKind(meal: NutritionMeal) {
  if (meal.meal_kind) return meal.meal_kind;
  if (meal.foods?.[0] === '未安排餐位') return 'skipped';
  if (meal.foods?.[0] === '外部餐食（详情未知）') return 'external';
  return 'catalog';
}

export function extraMealLabel(meals: NutritionMeal[]) {
  let outside = 0;
  let skipped = 0;
  for (const meal of meals) {
    const kind = mealKind(meal);
    if (kind === 'external') outside++;
    if (kind === 'skipped') skipped++;
  }
  if (outside && skipped) return (outside + skipped) + ' 个外食或留空餐位';
  return outside ? outside + ' 餐外食' : skipped ? skipped + ' 个餐位留空' : '';
}

export function mealLabel(meal: NutritionMeal, index: number, count: number) {
  const labels: Record<string,string> = {breakfast:'早餐',lunch:'午餐',dinner:'晚餐'};
  const slot = meal.meal_slot ?? '';
  return Object.hasOwn(labels, slot) ? labels[slot] : (count === 3 ? ['早餐','午餐','晚餐'][index] : '用餐');
}

export function mealDescription(meal: NutritionMeal): string {
  if (mealKind(meal) === 'skipped') return '此餐留空';
  if (meal.serving?.order) return meal.serving.order;
  if (meal.recorded && mealKind(meal) === 'external') return '已记录外出就餐';
  if (mealKind(meal) === 'external') return '外出就餐，餐食详情待确认';
  return foodList(meal.foods) || '菜品待确认';
}

function unique(items: string[]) { return [...new Set(items.filter(Boolean))]; }

// A separately verified estimate can outlive a failed *weekly* submission.
// It is only usable for this single-expert response, not as a substitute for a withheld team plan.
function hasSeparateReceipt(single:ExpertResult | null, audit:Audit):boolean {
  if (single?.expert_id !== 'nutritionist' || audit.scope !== 'no_plan_yet' ||
      audit.validation_status !== 'incomplete' || audit.delivery_verified !== false ||
      audit.reason === 'red_flag' || audit.turn_outcome || audit.planning_limit ||
      audit.uncommitted_constraint_update || audit.unresolved_constraints?.length ||
      !audit.standalone_meals?.length) return false;
  const days = Object.entries((single.structured_artifact as NutritionArtifact).daily_plans ?? {});
  if (!days.length || days.some(([,day]) => day.meals.length)) return false;
  const today = days.map(([date]) => date).sort()[0];
  if (audit.standalone_meals.some(meal => meal?.date !== today)) return false;
  return single.evidences.some(item => {
    if (item.source_type !== 'TOOL_CALC' || item.verification_status !== 'VERIFIED' ||
        item.created_by !== 'nutritionist' || item.source_ref !== single.artifact_id+'.standalone_delivery') return false;
    try { return JSON.stringify(JSON.parse(item.snippet)) === JSON.stringify(audit.standalone_meals); }
    catch { return false; }
  });
}

const stopExerciseHeading = '请暂停运动，优先处理紧急情况';
export function isAlertSummary(summary:string, alerts:string[]) {
  return alerts.length > 0 && summary.trim().split(/\n+/).every(part => !part.trim() ||
    part.trim() === '**请优先处理紧急情况**' || part.trim() === '**'+stopExerciseHeading+'**'
    || alerts.some(text => text.trim() === part.trim()));
}

// 合并重复的急症摘要时，保留仅出现在标题中的停练提示。
export function visibleAlerts(alerts:string[], summary?:string) {
  return summary?.trimStart().startsWith('**'+stopExerciseHeading+'**') && isAlertSummary(summary,alerts)
    && !alerts.some(line => line.includes('暂停运动')) ? [stopExerciseHeading,...alerts] : alerts;
}

// 代问也可能触发即时提醒。只使用服务端明确标记的本人提醒，不从提问或摘要推断对象。
export function activityContext(turn:SessionSnapshot | null) {
  if (turn?.self_immediate_alert === true && turn.immediate_alerts?.length) return 'stopped';
  if (turn?.group_thread?.protocol===2 && turn.group_thread.activity_hold===true) return 'stopped';
  const plan = turn?.status === 'completed' ? turn.final_plan : null;
  if ((plan?.exercise_stop || turn?._historySafety?.exercisePaused) &&
      !plan?.exercise_and_schedule?.exercise_sessions?.length) return 'stopped';
  if (plan?.reply_source !== 'safety' && plan?.exercise_and_schedule?.exercise_sessions?.length) return 'suggested';
}

// 暂缓回执只有用户原话和一次澄清。专业依据、风险和实际产物仍按原来的核对记录展示。
export function isDeferredChoice(turn:SessionSnapshot | null | undefined) {
  const plan = turn?.final_plan;
  if (turn?.status !== 'completed' || plan?.deferred_choice !== true || plan.reply_source !== 'checked_summary'
      || !plan.summary_markdown?.trim() || turn.condition_changes?.length !== 1) return false;
  const change = turn.condition_changes[0] as {before_profile?:unknown;after_profile?:unknown} | null;
  return !!change && JSON.stringify(change.before_profile) === JSON.stringify(change.after_profile)
    && !turn.pending_clarification && !turn.pending_changes?.length && !turn.activity_paused
    && !turn.self_immediate_alert && !turn.safety_interrupted && !turn.immediate_alerts?.length
    && !plan.exercise_stop && !plan.next_question && !plan.meal_plan && !plan.exercise_and_schedule
    && !plan.risk_redlines?.length && !plan.uncertainty_clinic_list?.length && !plan.quarantine_notes?.length
    && !plan.unresolved_conflicts?.length && !plan.adopted_judgment_ids?.length
    && !turn.artifacts?.length && !turn.judgments?.length && !turn.conflicts?.length
    && !turn.meal_preparation?.length && !turn.available_menu
    && !turn.events?.some(event => ['expert_message','quarantine_alert','error'].includes(event.type))
    && !turn.dispatch_logs?.some(step => step.target_expert || step.result_artifact_id ||
      !['REQUEST_CLARIFICATION','SYNTHESIZE_AND_STOP'].includes(step.action))
    && !turn.evidences?.some(item => item.source_type !== 'USER_INPUT' || item.created_by !== 'user' ||
      !/(?:^|[.:/])(raw_text|clarification)$/.test(item.source_ref));
}

export function stoppedByUser(turn: SessionSnapshot | null) {
  return turn?.status === 'failed' && turn.events.some(event =>
    event.type === 'error' && event.payload?.message === '已停止这一轮。可以接着补充要求，或重新安排。');
}

const intakeCaption = '本轮未完成 · 可重试';

// Issued by the coordinator only after an attempted synthesis failed. A
// clarification, the user's choice to pause, or a stop is not such a failure.
export const incompleteSummaryNote='这次没能完成综合整理。上面保留了可以核对的内容。';

export const summaryFailed=(text:string)=>text.split(/\r?\n\r?\n/).some(p=>p.trim()===incompleteSummaryNote);

/** 旧服务会把接待失败和需求不明的两条系统回执串在一起。仅修正被拒收的空轮展示。 */
export function intakeReceipt(summary: string, rejected: boolean) {
  if (!rejected) return summary;
  const paragraphs = summary.trim().split(/\r?\n\r?\n/);
  const notice = paragraphs[1];
  if (paragraphs.length !== 2 || !/^本轮有请求失败（[^\n]+），未切换到其他模型。请稍后重试。$/.test(notice)) return summary;
  return '这次接待中断了，没有请同事处理，也没有更改安排。重试时可以直接用原话。\n\n'+notice;
}

export type PauseRecord = Pick<GroupCard,'role'|'source'|'version'> & {
  kind:'risk'|'stop'|'menu'; meals?:number;
};

// 只给被遮住的当轮发言加事实标签。不产生可回复、可导出或可执行的权限。
function pauseRecord(turn:SessionSnapshot, item:ExpertResult):PauseRecord | undefined {
  const plan = turn.final_plan;
  const card = turn.group_thread?.cards[item.artifact_id];
  if (!card || card.blocked || card.version !== item.artifact_version || card.role !== item.expert_id ||
      !plan?.exercise_stop || plan.reply_source !== 'safety' || plan.exercise_and_schedule ||
      plan.quarantine_notes?.length || turn.pending_changes?.length || turn.writing ||
      turn.artifacts.filter(a => a.artifact_id === item.artifact_id).length !== 1) return;
  const {role,source,version} = card;
  const audit = auditOf(item);
  if (role === 'fitness_schedule' && source === 'tool' && card.status === 'held' &&
      audit.mode === 'safety_check' && audit.reason === 'follow_up_paused' &&
      audit.pause_reason === 'stopped_reference') return {role,source,version,kind:'stop'};
  if (role === 'risk_auditor' && source === 'expert' && card.status === 'opinion') {
    // 采用情况以终版和当前判断表为准，不能用早期草稿中的 PENDING 代替。
    const confirmed = turn.judgments.some(node => node.owner === role && node.artifact_version === version &&
      node.status === 'ADOPTED' && plan.adopted_judgment_ids.includes(node.node_id) &&
      item.judgments.some(j => j.node_id === node.node_id && j.owner === role && j.artifact_version === version) &&
      node.evidence_ids.some(id => turn.evidences.some(e => e.evidence_id === id && e.created_by === role &&
        e.verification_status === 'VERIFIED' && (e.source_type === 'LOCAL_DB' || e.source_type === 'TOOL_CALC') &&
        item.evidences.some(own => own.evidence_id === id && own.source_type === e.source_type &&
          own.source_ref === e.source_ref && own.snippet === e.snippet &&
          own.verification_status === 'VERIFIED' && own.created_by === role))));
    if (confirmed) return {role,source,version,kind:'risk'};
  }
  const origin = card.reviewed_from;
  if (role !== 'nutritionist' || source !== 'review' || card.status !== 'published' ||
      origin?.kind !== 'expert' || !origin.session_id || !origin.artifact_id || !origin.version ||
      origin.session_id === turn.session_id || audit.recheck_only !== true ||
      audit.based_on?.session_id !== origin.session_id || audit.based_on.artifact_id !== origin.artifact_id ||
      audit.based_on.artifact_version !== origin.version || !card.meals?.length || !plan.meal_plan ||
      audit.validation_status !== 'passed' || audit.delivery_verified !== true ||
      audit.uncommitted_constraint_update || audit.unresolved_constraints?.length || plan.unresolved_conflicts.length) return;
  // 终版会省略程序内部配方细节。只核对原件餐次与终版实际公开的字段。
  const menu = plan.meal_plan.daily_plans;
  const original = (item.structured_artifact as NutritionArtifact).daily_plans;
  const rows = card.meals;
  if (Object.values(menu).reduce((n,d) => n+d.meals.length,0) !== rows.length ||
      new Set(rows.map(r => r.date+'/'+r.index)).size !== rows.length) return;
  if (rows.every(r => {
    if (r.index == null || !Number.isInteger(r.index) || r.pending || r.changed) return false;
    const meal = menu[r.date]?.meals[r.index], old = original?.[r.date]?.meals[r.index];
    return !!meal && !!old && meal.meal_kind === 'catalog' && old.meal_kind === 'catalog' &&
      !meal.pending_time && !old.pending_time &&
      meal.meal_slot === r.slot && meal.start_time === r.start && meal.end_time === r.end &&
      meal.cost_rmb === r.cost && meal.cost_rmb === old.cost_rmb && meal.meal_kcal === old.meal_kcal &&
      old.meal_slot === r.slot && old.start_time === r.start && old.end_time === r.end &&
      meal.foods?.length && JSON.stringify(meal.foods) === JSON.stringify(old.foods);
  })) return {role,source,version,kind:'menu',meals:rows.length};
}

// 只在本轮三份原件均已到达、确实按咨询权限核对了指定餐次时，才可合并处理中提示。
// 这不改变任何原件的发布状态，也不能用来解除运动遮挡。
function runningTimeReview(turn:SessionSnapshot) {
  const thread=turn.group_thread, ref=thread?.reply, meal=ref?.meal;
  if (turn.status!=='running' || turn.mode!=='dynamic' || turn.final_plan || !turn.available_menu ||
      !thread || thread.addressed?.length!==1 || thread.addressed[0]!=='fitness_schedule' ||
      ref?.kind!=='expert' || ref.state!=='published' || ref.author!=='nutritionist' || ref.unverified_risk ||
      !ref.session_id || ref.session_id===turn.session_id || !ref.artifact_id || !ref.version ||
      !meal || meal.pending!==false || meal.changed || meal.date!==ref.meal_date || meal.slot!==ref.meal_slot ||
      turn.activity_paused || turn.self_immediate_alert || turn.safety_interrupted || turn.immediate_alerts?.length ||
      turn.pending_clarification || turn.pending_changes?.length || turn.condition_changes?.length ||
      turn.superseded?.length || turn.conflicts?.length || thread.waiting?.length || thread.pending_plan?.length ||
      turn.events?.some(e=>['condition_invalidated','clarification_required','quarantine_alert','error'].includes(e.type)) ||
      [turn.profile.health_flags,turn.profile.labs,turn.profile.medications].some(v=>v && (!Array.isArray(v) || v.length)) ||
      turn.artifacts?.length!==3 || Object.keys(thread.cards).length!==3) return;
  const assignments=turn.dispatch_logs.filter(d=>d.action==='INVOKE_EXPERT');
  if (assignments.length!==3 || turn.dispatch_logs.some(d=>!['INVOKE_EXPERT','VERIFY_CLAIM'].includes(d.action) ||
      d.coordination?.access!=='consult' || d.coordination.change!==0 || d.coordination.disposition ||
      d.triggered_by_conflicts?.length)) return;
  for (const row of turn.artifacts) {
    const card=thread.cards[row.artifact_id], audit=auditOf(row);
    if (!card || card.blocked || card.status!=='draft' || card.version!==row.artifact_version ||
        card.role!==row.expert_id || card.source!==row.message_source || card.links.some(l=>l.relation!=='uses') ||
        row.revised_from || row.conflicts?.length || row.delivery_review_required || audit.verification_failed ||
        audit.reason || audit.pause_reason || audit.pending_emergency || audit.warnings?.length ||
        audit.unresolved_constraints?.length || audit.uncommitted_constraint_update || audit.delivery_verified===false ||
        !assignments.some(d=>d.target_expert===row.expert_id && d.result_artifact_id===row.artifact_id &&
          d.review_only===(row.expert_id!=='fitness_schedule'))) return;
  }
  const risk=turn.artifacts.find(r=>r.expert_id==='risk_auditor');
  const menu=turn.artifacts.find(r=>r.expert_id==='nutritionist');
  const coach=turn.artifacts.find(r=>r.expert_id==='fitness_schedule');
  if (!risk || !menu || !coach) return;
  const safety=risk.structured_artifact as RiskArtifact, check=auditOf(risk);
  if (!thread.cards[risk.artifact_id].background || check.mode!=='model_tool_loop' || risk.judgments.length ||
      risk.uncertainties.length || check.restrictions?.length || check.confirmed_findings?.length ||
      safety.risk_flags?.length || safety.redlines?.length || safety.contraindicated_foods?.length ||
      safety.contraindicated_movements?.length || safety.uncertainty_clinic_list?.length) return;
  const food=thread.cards[menu.artifact_id], review=auditOf(menu), basis=review.based_on;
  if (food.source!=='review' || !food.background || review.scope!=='published_menu_recheck' ||
      !review.recheck_only || review.turn_outcome!=='answer_only' || review.validation_status!=='passed' ||
      !review.delivery_verified || review.changed_meals?.length!==0 || review.changed_dates?.length!==0 ||
      !basis?.session_id || !basis.artifact_id || !basis.artifact_version ||
      (ref.reviewed_unchanged!==true && (ref.session_id!==basis.session_id || ref.artifact_id!==basis.artifact_id ||
        ref.version!==basis.artifact_version)) || food.meals?.some(m=>m.changed || m.pending)) return;
  const selected=food.meals?.filter(m=>m.date===meal.date && m.slot===meal.slot);
  if (selected?.length!==1 || selected[0].start!==meal.start || selected[0].end!==meal.end) return;
  const action=thread.cards[coach.artifact_id], schedule=auditOf(coach);
  const fitness=coach.structured_artifact as FitnessArtifact;
  if (!action.background && action.actions?.length && action.actions.length===fitness.exercise_sessions?.length &&
      !fitness.replaced_exercises?.length && !fitness.activity_log?.length &&
      action.links.some(l=>l.artifact===menu.artifact_id) && schedule.mode==='model_tool_loop' &&
      schedule.turn_outcome==='retained' && schedule.changed_dates?.length===0 &&
      (action.source==='tool' && coach.meal_answer_check==='unverified_intervals_or_claims' ||
       action.source==='expert' && coach.meal_answer_check==='verified')) return coach.artifact_id;
}

// The earlier records may refer to a walk, not a particular meal. The
// publication and both audits, rather than a mention, establish retention.
function retainedTimeReview(turn:SessionSnapshot,results:ExpertResult[]) {
  const thread=turn.group_thread, ref=thread?.reply, plan=turn.final_plan;
  if (turn.mode!=='dynamic' || turn.status!=='completed' || !thread || !plan?.meal_plan ||
      !plan.exercise_and_schedule?.exercise_sessions?.length || plan.exercise_stop ||
      plan.unresolved_conflicts?.length || plan.quarantine_notes?.length ||
      turn.condition_changes?.length || turn.superseded?.length || turn.conflicts?.length ||
      turn.pending_changes?.length || thread.pending_plan?.length || thread.waiting?.length ||
      ref?.kind!=='expert' || ref.state!=='published' || ref.unverified_risk || !ref.version ||
      !ref.artifact_id || !ref.session_id || ref.session_id===turn.session_id ||
      !['nutritionist','fitness_schedule'].includes(ref.author) ||
      thread.addressed?.some(name=>name!=='fitness_schedule') ||
      !turn.dispatch_logs?.length || turn.dispatch_logs.some(d=>d.coordination?.access!=='consult' ||
        d.coordination?.change!==0 || d.coordination.disposition || d.triggered_by_conflicts?.length)) return false;
  const menu=results.find(r=>r.expert_id==='nutritionist'), action=results.find(r=>r.expert_id==='fitness_schedule');
  if (!menu || !action || menu.revised_from || action.revised_from ||
      turn.artifacts.filter(a=>a.expert_id===menu.expert_id || a.expert_id===action.expert_id).length!==2) return false;
  const food=thread.cards[menu.artifact_id], clock=thread.cards[action.artifact_id];
  const meal=auditOf(menu), schedule=auditOf(action);
  return food?.role==='nutritionist' && food.status==='published' && food.source==='review' && !food.blocked &&
    food.version===menu.artifact_version && food.reviewed_from?.kind==='expert' && !!food.meals?.length &&
    !food.meals.some(m=>m.changed || m.pending) && meal.scope==='published_menu_recheck' &&
    meal.recheck_only===true && meal.validation_status==='passed' && meal.delivery_verified===true &&
    meal.changed_meals?.length===0 && meal.changed_dates?.length===0 && clock?.role==='fitness_schedule' &&
    clock.status==='published' && clock.version===action.artifact_version && !clock.blocked &&
    !!clock.actions?.length && clock.links.some(l=>l.relation==='uses' && l.artifact===menu.artifact_id) &&
    schedule.turn_outcome==='retained' && schedule.changed_dates?.length===0 && !schedule.reason &&
    (clock.source==='tool' && action.meal_answer_check==='unverified_intervals_or_claims' ||
     clock.source==='expert' && action.meal_answer_check==='verified');
}

// 只有唯一且身份、版本相符的公开事件能代替单独的安全提示。
function publishedEventText(turn?:SessionSnapshot|null, result?:ExpertResult, card?:GroupCard) {
  if (turn?.group_thread?.protocol!==2 || !result || !card || result.expert_id!==card.role ||
      result.artifact_version!==card.version || turn.superseded?.includes(result.artifact_id)) return '';
  const events=turn.events.filter(e=>e.type==='expert_message' && e.session_id===turn.session_id &&
    e.payload?.artifact_id===result.artifact_id);
  const event=events.length===1 ? events[0].payload : undefined;
  return event?.expert_id===card.role && event.artifact_version===card.version ? publicText(card) : '';
}

// 旧缓存缺少服务端的暂缓范围。只按每个原件的只读凭据回看，不借此恢复引用或执行。
function archivedOpinions(turn:SessionSnapshot) {
  const thread=turn.group_thread;
  if (thread?.protocol!==2 || 'activity_hold' in thread || !turn._historySafety?.exercisePaused ||
      turn._historySafety.safetyNotice || turn.status!=='completed' || turn.mode!=='dynamic' ||
      !turn.final_plan || turn.final_plan.exercise_and_schedule || turn.activity_paused || turn.self_immediate_alert ||
      turn.pending_changes?.length || turn.condition_changes?.length || thread.waiting?.length) return;
  const ids=new Set<string>();
  for (const row of turn.artifacts) {
    const card=thread.cards[row.artifact_id], audit=auditOf(row), data=row.structured_artifact as FitnessArtifact;
    if (!publicOpinion(card) || row.message_source!=='expert' || audit.scope!=='no_plan' || audit.verification_failed ||
        data.exercise_sessions?.length!==0 || data.activity_log?.length || data.weekly_schedule_slots?.length ||
        !publishedEventText(turn,row,card)) continue;
    const steps=turn.dispatch_logs.filter(step=>step.result_artifact_id===row.artifact_id);
    if (steps.length===1 && steps[0].target_expert===row.expert_id && steps[0].coordination?.access==='consult' &&
        steps[0].review_only===false) ids.add(row.artifact_id);
  }
  return ids.size ? ids : undefined;
}

// A safety receipt takes effect while the summary is still being written.
// It never grants permission to use a menu, or to resume an earlier activity.
function runningStop(turn:SessionSnapshot, action?:ExpertResult) {
  if (turn.status!=='running' || turn.mode!=='dynamic' || turn.final_plan || !action ||
      turn.pending_changes?.length || turn.group_thread?.waiting?.length || turn.immediate_alerts?.length ||
      turn.safety_interrupted || turn.self_immediate_alert || action.message_source!=='tool' ||
      !action.chat_message?.trim() || turn.superseded?.includes(action.artifact_id)) return;
  const card=turn.group_thread?.cards[action.artifact_id];
  if (!card || card.blocked || card.status!=='draft' || card.source!=='tool' || card.role!=='fitness_schedule' ||
      card.version!==action.artifact_version || card.actions?.length) return;
  const fitness=action.structured_artifact as FitnessArtifact;
  const audit=auditOf(action), check=audit.red_flag_check;
  if (!Array.isArray(fitness?.exercise_sessions) || fitness.exercise_sessions.length ||
      audit.reason!=='red_flag' || audit.verification_failed || check?.tool!=='check_exercise_red_flags' ||
      check.status!=='red_flag' || check.must_stop_exercise!==true ||
      (check.level!=='urgent' && check.level!=='emergency')) return;
  const advice=usesPublication(turn.group_thread) ? publishedEventText(turn,action,card) : action.chat_message;
  if (advice) return {id:action.artifact_id,level:check.level,advice};
}

// The server publishes the verified emergency condition separately. No
// other sentence from a held activity (including a routine) can surface.
function currentStopDetail(turn:SessionSnapshot,action?:ExpertResult) {
  const plan=turn.final_plan;
  if (!action || turn.status!=='completed' || !plan?.exercise_stop || plan.quarantine_notes?.length ||
      plan.unresolved_conflicts?.length || turn.pending_changes?.length || turn.self_immediate_alert ||
      turn.superseded?.includes(action.artifact_id) || action.message_source!=='tool' ||
      plan.exercise_and_schedule?.exercise_sessions?.length) return;
  const card=turn.group_thread?.cards[action.artifact_id];
  if (!card || card.status!=='held' || card.source!=='tool' || card.role!=='fitness_schedule' || card.blocked ||
      card.version!==action.artifact_version || !card.urgent_notice?.trim() ||
      !action.chat_message?.endsWith(card.urgent_notice) ||
      !turn.judgments.some(node=>node.owner===action.expert_id && node.topic==='运动安全红旗' &&
        node.status==='ADOPTED' && !node.superseded_by && node.artifact_version===action.artifact_version &&
        plan.adopted_judgment_ids.includes(node.node_id))) return;
  const reference=sourcesFor([action]).find(r=>r.id==='activity-sprain' && !r.previous && r.status==='catalog');
  return {notice:card.urgent_notice,id:action.artifact_id,reference};
}

export function delivery(snapshot: SessionSnapshot | null, single: ExpertResult | null, acknowledged: string[] = [], selfAlert=false) {
  const plan = snapshot?.status === 'completed' ? snapshot.final_plan : null;
  const results = single ? [single] : latestResults(snapshot).filter(r => !snapshot?.superseded?.includes(r.artifact_id));
  const audit = auditOf(single);
  const blocked = audit.validation_status === 'needs_revision' || audit.delivery_verified === false
    || audit.uncommitted_constraint_update === true;
  const priorEmergency = results.some(item => auditOf(item).pause_reason === 'prior_self_emergency');
  const pendingEmergency = results.some(item => auditOf(item).pending_emergency === true);
  const stoppedReference = results.some(item => auditOf(item).pause_reason === 'stopped_reference');
  const paused = priorEmergency || pendingEmergency || stoppedReference;
  const stopped = audit.reason === 'red_flag' || (single?.expert_id === 'fitness_schedule' && paused);
  // A candidate may have been withheld by the engine. Never use it to fill a null published field.
  const preview = !!(!single && snapshot?.status === 'running' && snapshot.available_menu &&
    !snapshot.pending_changes?.length && !snapshot.immediate_alerts?.length && !acknowledged.length);
  const nutrition = single?.expert_id === 'nutritionist' && !blocked && !stopped
    ? single.structured_artifact as NutritionArtifact : preview ? snapshot?.available_menu ?? null : plan?.meal_plan ?? null;
  const fitness = single?.expert_id === 'fitness_schedule' && !stopped && audit.reason !== 'model_unavailable'
    ? single.structured_artifact as FitnessArtifact : plan?.exercise_and_schedule ?? null;
  const risk = single?.expert_id === 'risk_auditor' ? single.structured_artifact as RiskArtifact : null;
  const safetyCheck = audit.mode === 'safety_check';
  const localAlerts = safetyCheck && single ? single.judgments.filter(node =>
    node.topic === '安全提醒' && !['REJECTED','STALE'].includes(node.status)).map(node => node.claim) : [];
  // A condition can be accepted while an earlier expert request is still in flight.
  const immediate = single ? [] : unique([...(snapshot?.immediate_alerts ?? []), ...acknowledged]);
  const redlines = unique([...(plan?.risk_redlines ?? risk?.redlines ?? []), ...localAlerts, ...immediate]);
  const clinic = unique(plan?.uncertainty_clinic_list ?? risk?.uncertainty_clinic_list ?? []);
  const conflicts = plan?.unresolved_conflicts ?? single?.conflicts?.filter(item => item.status !== 'RESOLVED') ?? [];
  const evidence = single?.evidences ?? snapshot?.evidences ?? [];
  const judgments = single?.judgments ?? snapshot?.judgments ?? [];

  const sessions = fitness?.exercise_sessions ?? [];
  const dates = getPlanDates(null, plan, snapshot, nutrition, fitness);
  const days = Object.entries(nutrition?.daily_plans ?? {}).filter(([,day]) => day.meals?.length);
  const meals = days.flatMap(([,day]) => day.meals);
  const scheduled = meals.filter(meal => mealKind(meal) === 'catalog').length;
  const planned = [scheduled && ((days.length > 1 ? days.length + ' 天 ' : '') + scheduled + ' 餐'),
    meals.length > scheduled && extraMealLabel(meals),
    sessions.length && sessions.length + ' 个训练动作',
    fitness?.activity_log?.length && fitness.activity_log.length + ' 条实际活动'].filter(Boolean).join(' · ');
  // The extra meal has its own catalog check, outside the published weekly window.
  // Do not recover a meal from a candidate that the team withheld.
  const mealAudit = single?.expert_id === 'nutritionist' ? audit :
    (nutrition?.planning_audit ?? {}) as Audit;
  const onlyEstimate = !nutrition && hasSeparateReceipt(single, mealAudit);
  const separate = (!stopped && (nutrition || onlyEstimate) && Array.isArray(mealAudit.standalone_meals)
    ? mealAudit.standalone_meals : []).filter(row =>
      row?.status === 'checked' && row.included_in_week === false &&
      row.nutrition_type === 'catalog_estimate' && row.price_type === 'scenario_synthetic' &&
      Number.isFinite(row.meal_kcal) && row.meal_kcal > 0 && (row.cost_rmb === null ||
        (Number.isFinite(row.cost_rmb) && row.cost_rmb >= 0)) &&
      /^\d{4}-\d{2}-\d{2}$/.test(row.date) && (!nutrition || !(row.date in nutrition.daily_plans)) &&
      ['breakfast','lunch','dinner'].includes(row.meal_slot) &&
      row.foods?.length && row.source_ids?.length);
  const schedule = planned || (separate.length ? '单独核算 '+separate.length+' 餐' : '');
  const missing = new Set<ExpertId>();
  for (const step of snapshot?.dispatch_logs ?? []) {
    if (!step.target_expert || !['INVOKE_EXPERT','INCREMENTAL_REPLAN','REVISE_ARTIFACT'].includes(step.action)) continue;
    if (step.result_artifact_id) missing.delete(step.target_expert);
    else if (step.outcome) missing.add(step.target_expert);
  }
  const menuBlocked = Boolean(plan && !nutrition && results.some(item => item.expert_id === 'nutritionist'
    && Object.values((item.structured_artifact as NutritionArtifact).daily_plans ?? {}).some(day => day.meals.length)));
  const exerciseBlocked = Boolean(plan && !fitness && results.some(item => item.expert_id === 'fitness_schedule'
    && (item.structured_artifact as FitnessArtifact).exercise_sessions?.length));
  // 暂停标记也可能在总控接待时到达。旧候选只能用于决定是否提醒暂停，不能用于恢复计划。
  const hadActivity = !!snapshot?.artifacts?.some(item => item.expert_id === 'fitness_schedule'
    && (item.structured_artifact as FitnessArtifact)?.exercise_sessions?.length);
  const noMenu = (plan || single) && !meals.length && results.some(item => {
    if (item.expert_id !== 'nutritionist') return false;
    const check = auditOf(item);
    if (check.period_choice_required || check.reason === 'red_flag' || check.reason === 'consultation' ||
        ['consultation_only','out_of_scope'].includes(check.planning_limit?.kind ?? '')) return false;
    return check.planning_limit || check.validation_status === 'needs_revision' ||
      (check.validation_status === 'incomplete' && check.delivery_verified === false &&
        check.turn_outcome !== 'answer_only' && check.turn_outcome !== 'rejected');
  });
  const action = results.find(item => item.expert_id === 'fitness_schedule');
  const actionStatus = auditOf(action).reason;
  const lastRisk = results.find(item => item.expert_id === 'risk_auditor');
  // 不可见、已改版或仅后台核验的原文不能算作向用户发出的安全提醒。
  const riskCard=lastRisk && snapshot?.group_thread?.cards[lastRisk.artifact_id];
  const visibleRisk=!snapshot?.pending_changes?.length && !snapshot?.safety_interrupted &&
    plan?.reply_source!=='safety' && riskCard?.source==='expert' && !riskCard.background && riskCard.status==='opinion';
  const spokenRisk=!usesPublication(snapshot?.group_thread) ? lastRisk?.chat_message :
    visibleRisk ? publishedEventText(snapshot,lastRisk,riskCard) : '';
  const unvoicedAlerts = plan && (!lastRisk || (!plan.meal_plan && !plan.exercise_and_schedule))
    ? redlines.filter(line => !spokenRisk?.includes(line)) : immediate;
  const interrupted = immediate.length > 0 || snapshot?.safety_interrupted === true ||
    (!nutrition && !fitness && !!plan && unvoicedAlerts.length > 0 && !plan.adopted_judgment_ids.length);
  const stoppedTeam = !!plan?.exercise_stop || (!!plan && !sessions.length && results.some(item => auditOf(item).reason === 'red_flag'));
  // 紧急插话之前查到的常规门诊资料仅作过程记录，不再作为当前处置入口。
  const references = interrupted || stoppedTeam || audit.reason === 'red_flag' ? [] : sourcesFor(results);
  const visitBrief = interrupted || stoppedTeam || audit.reason === 'red_flag' ? undefined : auditOf(lastRisk).visit_brief;
  const choosePeriod = !interrupted && !stoppedTeam && !stopped && !meals.length &&
    !!auditOf(results.find(item => item.expert_id === 'nutritionist')).period_choice_required;
  const pendingPlan = !single && plan && !nutrition && !fitness && !immediate.length && !stoppedTeam &&
    !redlines.length && snapshot?.group_thread?.pending_plan;
  const issues = [
    pendingPlan && pendingPlan.length > 0 && '安排尚未发布，请确认'+pendingPlan.join('、'),
    ...(interrupted ? [] : [...missing]).map(id => expertLabel(id) + '未返回可用结果'),
    priorEmergency ? '此前有紧急提醒，运动安排已暂停' : pendingEmergency ? '请先核对安全提醒，运动安排已暂停'
      : stoppedReference && '引用的运动安排已暂停，请勿沿用',
    audit.turn_outcome === 'rejected' && (nutrition ? '本次调整未生效，仍显示原餐单' : '本次调整未生效'),
    (menuBlocked || (blocked && (audit.validation_status === 'needs_revision' || audit.uncommitted_constraint_update))) && '餐单仍需核对，本轮未发布',
    !menuBlocked && noMenu && !blocked && '本轮未生成餐单',
    noMenu && blocked && !audit.uncommitted_constraint_update && audit.validation_status === 'incomplete' &&
      (onlyEstimate && separate.length ? '仅完成单餐估算，七日餐单尚未生成' : '本轮未生成餐单'),
    exerciseBlocked && '运动安排仍需核对，本轮未发布',
    (single || plan) && !sessions.length && actionStatus === 'follow_up_unconfirmed' && '原运动安排尚未复核',
    (single || plan) && !exerciseBlocked && !sessions.length && actionStatus === 'model_unavailable' && '运动安排暂不可用',
    conflicts.length > 0 && conflicts.length + ' 项待处理',
  ].filter((item): item is string => !!item);
  const stopExercise = stopped || stoppedTeam || interrupted;
  // 本地紧急提醒可能在前一位专家发言后产生，要在对话正文优先显示。
  const safetyFirst = stopExercise || safetyCheck || paused || plan?.reply_source === 'safety' || unvoicedAlerts.length > 0;
  const stopCheck = snapshot && !single && !acknowledged.length && !safetyFirst ? runningStop(snapshot,action) : undefined;
  const awaitingStop=!!(!single && snapshot?.status==='running' && usesPublication(snapshot.group_thread) &&
    actionStatus==='red_flag');
  const stopDetail = snapshot && !single && !interrupted && !paused && stoppedTeam
    ? currentStopDetail(snapshot,action) : undefined;
  // The movement check can finish before the writer. Advice from before a
  // safety change (including walking directions in a menu) stays withheld.
  const recheckingSafety=!!(!single && snapshot?.status==='running' && (actionStatus==='red_flag' ||
    snapshot.condition_changes?.some(change=>{
      const targets=(change as {target_experts?:unknown} | null)?.target_experts;
      return Array.isArray(targets) && targets.includes('risk_auditor');
    })));
  const answerAudit = auditOf(results.find(item => item.expert_id === 'nutritionist'));
  const estimates = !safetyFirst && !menuBlocked && (single || plan) && answerAudit.turn_outcome === 'answer_only'
    && Array.isArray(answerAudit.trial_estimates) ? answerAudit.trial_estimates.filter(row =>
      Number.isFinite(row?.energy_kcal) && Array.isArray(row.ingredients) && row.ingredients.length &&
      row.ingredients.every(i => typeof i?.name === 'string' && Number.isFinite(i.grams) && i.grams > 0)) : [];
  const hasSchedule = dates.length > 0 || separate.length > 0;
  const retained = Boolean(audit.retained_from || audit.turn_outcome === 'retained');
  // A coordinator reply can close a real graph turn without producing a
  // professional deliverable. A stop event by itself is not a consultation.
  const noWork = !single && !safetyFirst && !hasSchedule && !results.length && !snapshot?.dispatch_logs.some(row => row.target_expert);
  const direct = noWork && plan?.reply_source === 'coordinator';
  const noteOnly = noWork && plan?.reply_source === 'checked_summary' && !clinic.length && !redlines.length
    && !issues.length && !judgments.length && !evidence.length;
  const deferredChoice = noWork && isDeferredChoice(snapshot);
  const intakeIncomplete = noWork && !deferredChoice && plan?.reply_source === 'checked_summary'
    && snapshot?.dispatch_logs.at(-1)?.coordination?.adoption === 'rejected';
  // completed 只说明处理结束。保留已核准的计划入口，避免把核对记录当成完整综合答复。
  const checkedRecord = !single && !noWork && plan?.reply_source === 'checked_summary'
    && !issues.length && !clinic.length && !redlines.length;
  const incomplete = !single && plan?.reply_source==='checked_summary' && summaryFailed(plan.summary_markdown ?? '');
  const needsPlanConfirmation = pendingPlan && pendingPlan.length > 0;
  const caption = safetyFirst ? '先关注安全提示' : needsPlanConfirmation ? '计划条件待确认' : issues.length ? '有待核对项'
    : incomplete ? '团队汇总未完成'+(schedule ? ' · '+schedule : '')
    : checkedRecord ? (schedule ? '已核对 · '+schedule : '查看已核对的结果')
    : hasSchedule ? (retained ? '沿用上次安排' : schedule) : clinic.length ? '有待核实信息'
    : redlines.length ? '查看风险提示' : intakeIncomplete ? intakeCaption : deferredChoice ? '本轮已暂缓'
    : single?.chat_message || plan?.summary_markdown ? '已回复' : '本轮未生成计划';
  const outcomeLabel = safetyFirst || needsPlanConfirmation || checkedRecord || incomplete || intakeIncomplete || deferredChoice
    ? caption : undefined;
  const hasDetails = !direct && !noteOnly && !deferredChoice && !!(single || plan || preview || results.length || judgments.length || evidence.length
    || snapshot?.dispatch_logs.some(step => step.action !== 'SYNTHESIZE_AND_STOP'));
  const budget = snapshot?.profile.daily_budget_rmb ?? audit.daily_budget_rmb;
  const preparation = !nutrition || interrupted || conflicts.some(c=>!c.localized) ? [] :
    (single ? single.meal_preparation : snapshot?.meal_preparation) ?? [];
  const independentMeals = !single && !interrupted && !paused && !!plan?.exercise_stop &&
    plan.independent_meals === true && !!nutrition && !sessions.length && !fitness?.activity_log?.length;
  // 只有服务端确实保存了本次前后条件，才把「已收到」推进到「已纳入核对」。
  const change = snapshot?.condition_changes?.at(-1) as
    {new_condition_text?:unknown; before_profile?:unknown; after_profile?:unknown} | null;
  const appliedChange = snapshot?.status === 'running' && !snapshot.pending_changes?.length
    && change?.before_profile && change.after_profile && typeof change.new_condition_text === 'string'
    ? change.new_condition_text : undefined;
  const pauseRecords = new Map<string, PauseRecord>();
  if (snapshot && !single && stoppedReference && !priorEmergency && !pendingEmergency && !interrupted &&
      plan?.exercise_stop && !plan.independent_meals && !snapshot.self_immediate_alert) {
    for (const item of results) {
      const record = pauseRecord(snapshot,item);
      if (record) pauseRecords.set(item.artifact_id,record);
    }
    if (![...pauseRecords.values()].some(record => record.kind==='stop')) pauseRecords.clear();
  }
  return {caption, outcomeLabel, nutrition, fitness, risk, stopped:stopExercise, safetyFirst, independentMeals, pauseRecords,
    stopCheck, stopDetail, recheckingSafety, awaitingStop,
    archivedOpinion:!single && snapshot && !safetyFirst ? archivedOpinions(snapshot) : undefined,
    snapshotId:snapshot?.session_id, thread:snapshot?.group_thread,
    retainedTime:!!(!single && snapshot && plan && !safetyFirst && !issues.length && retainedTimeReview(snapshot,results)),
    timeReview:preview && !safetyFirst && !issues.length && snapshot ? runningTimeReview(snapshot) : undefined,
    unvoicedAlerts:visibleAlerts(unvoicedAlerts,plan?.summary_markdown), schedule, sessions, dates, hasSchedule,
    preview, writing: !!snapshot?.writing, activityPaused: !!snapshot?.activity_paused, hadActivity,
    activityContext:!single && selfAlert && acknowledged.length ? 'stopped' as const : activityContext(snapshot),
    holdAfterChange:!!snapshot?.activity_paused && !snapshot.pending_changes?.length,
    pendingChanges: snapshot?.pending_changes ?? [], appliedChange, superseded: snapshot?.superseded ?? [],
    preparation, visitBrief, choosePeriod, coordination: safetyFirst || single ? [] : mealCoordination(snapshot,results),
    cancelled: stoppedByUser(snapshot),
    fixed: safetyFirst || !hasSchedule ? [] :
      (snapshot?.profile.fixed_schedule ?? fitness?.weekly_schedule_slots ?? []).filter(slot => slot.is_fixed === true),
    separate, estimates, issues, redlines, clinic, conflicts, results, references, evidence, judgments, hasDetails, plan, budget,
    direct, deferredChoice, intakeIncomplete, retained, logs:snapshot?.dispatch_logs ?? [], usage:single?.token_usage ?? snapshot?.total_token_usage};
}

export type Delivery = ReturnType<typeof delivery>;
export function statusText(status: SessionStatus, cancelled = false, stopping = false) {
  if (status === 'running' && stopping) return '正在停止本轮';
  if (status === 'failed' && cancelled) return '本轮已停止';
  return {running:'正在处理',waiting_clarification:'等你补充',failed:'未完成，可重试',idle:'准备中',completed:'可继续追问'}[status];
}

/** 标题与读屏共用。开始下一轮后不沿用上次回执，过期与连接提示由外层优先展示。 */
export function conversationStatus(status:SessionStatus, result:Delivery, stopping=false, messages:ChatMessage[]=[]):string {
  if (status === 'completed' && result.outcomeLabel) return result.outcomeLabel;
  if (status === 'failed' && result.cancelled && result.thread) {
    // 不跨轮借用同序号的旧补充。普通停止回执没有明确的撤回决策。
    const latest = messages.map(row=>row.role).lastIndexOf('user');
    if (latest >= 0 && cancelledByChange(result.logs,messages.slice(latest))) return '本轮请求已撤回';
  }
  return statusText(status, result.cancelled, stopping);
}

export function pastPlan(result: Delivery, today = localToday()) {
  const dates = [...result.dates, ...result.separate.map(item => item.date)];
  return dates.length > 0 && dates.every(date => date < today);
}

/** The server identifies a usable ancestor. Never infer it from the adjacent turn or a sibling tab. */
export function priorPlanId(record:Pick<HistoryRecord,'archived'|'mode'|'status'|'expired'|'snapshot'|'sessionId'|'immediateAlerts'|'messages'>) {
  const turn = record.snapshot;
  const plan = turn?.final_plan;
  const id = plan?.prior_plan_session_id;
  // 纯暂缓会留下一次澄清回执，只有服务端明确确认未改条件时才可沿原指向回看。
  const unchanged = plan?.deferred_choice === true ? isDeferredChoice(turn) : !turn?.condition_changes?.length;
  if (record.archived && record.mode === 'team' && record.status === 'completed' && !record.expired
      && turn?.status === 'completed' && turn.session_id === record.sessionId
      && activityContext(turn)!=='stopped' && !turn._historySafety?.exercisePaused && !turn._historySafety?.safetyNotice
      && !turn.safety_interrupted && !turn.self_immediate_alert && !turn.activity_paused && !turn.immediate_alerts?.length && !record.immediateAlerts?.length
      && !turn.pending_changes?.length && unchanged && !turn.pending_clarification
      && (plan?.reply_source === 'coordinator' || plan?.reply_source === 'checked_summary')
      && !plan.exercise_stop && !plan.risk_redlines?.length && !plan.meal_plan && !plan.exercise_and_schedule
      && !plan.unresolved_conflicts?.length && !plan.quarantine_notes?.length
      && typeof id === 'string' && /^[a-zA-Z0-9_-]+$/.test(id) && id !== turn.session_id) {
    const index = record.messages.findIndex(row => row.role === 'user' && row.turnSessionId === id && row.replySource !== 'coordinator');
    if (index >= 0 && !record.messages.slice(index).some(row => row.replySource === 'safety' || row.activityContext === 'stopped' ||
        (row.role === 'system' && (row.id.startsWith('safety-') || row.id.startsWith('context-'))))) return id;
  }
}

/** 最近对话、计划列表和首页共用。代问和主体未定的安全提醒不能写成本人停练。 */
export function historySafetyCaption(record:HistoryRecord, showSchedule=false) {
  const turn = record.snapshot;
  const single = record.singleResult;
  const index = turn || single ? (turn ?? single)?._historySafety : record;
  const audit = auditOf(single);
  const held = audit.pause_reason === 'prior_self_emergency';
  const redFlag = audit.reason === 'red_flag';
  const paused = index?.exercisePaused || record.selfImmediateAlert===true && !!record.immediateAlerts?.length ||
    activityContext(turn ?? null) === 'stopped'
    || (single?.expert_id === 'fitness_schedule' && (held || redFlag || audit.reason === 'follow_up_paused'));
  const notice = index?.safetyNotice || record.immediateAlerts?.length || turn?.immediate_alerts?.length
    || turn?.safety_interrupted || turn?.final_plan?.reply_source === 'safety'
    || held || redFlag || audit.mode === 'safety_check' || audit.pending_emergency;
  if (notice) return paused ? '运动已暂停 · 先看安全提示' : '先关注安全提示';
  if (paused) return showSchedule ? '运动已暂停 · 查看安排' : '运动已暂停';
}

export function describeHistory(record: HistoryRecord) {
  if (record.archived && !record.snapshot && !record.singleResult) {
    const hasSchedule = record.status === 'completed' && !!record.planned;
    const caption = historySafetyCaption(record,hasSchedule) ?? (record.status === 'failed'
      ? record.stoppedByUser ? '本轮已停止' : '查看上轮记录'
      : record.status !== 'completed' ? statusText(record.status) : record.intakeIncomplete ? intakeCaption
      : hasSchedule ? '查看安排与提醒' : record.mode === 'team' ? '查看本轮记录' : '继续对话');
    return {caption,hasSchedule};
  }
  const result = delivery(record.snapshot ?? null, record.singleResult ?? null, record.immediateAlerts);
  const label = !result.safetyFirst && pastPlan(result) ? '计划日期已过 · 仅供回看' : result.caption;
  const hasSchedule = result.hasSchedule && record.status === 'completed' || !!priorPlanId(record);
  const caption = record.expired ? '上下文已失效' : historySafetyCaption(record,hasSchedule) ??
    (result.safetyFirst || record.status === 'completed' ? label
    : record.retryTurn && record.status === 'running' ? '查看发送状态'
    : conversationStatus(record.status, result, false, record.messages));
  return {caption, hasSchedule};
}

// 调度时的复核请求不能证明已经使用新餐单。核对返回事件、派单时的餐单版本和判断依赖。
function scheduleReview(turn:SessionSnapshot, activity:ExpertResult | undefined, menu:ExpertResult, revision:DispatchEvent) {
  if (!activity || !turn.final_plan?.exercise_and_schedule || !activity.judgments?.some(node =>
    node.owner === activity.expert_id && !['STALE','REJECTED'].includes(node.status) &&
    node.depends_on_constraints?.some(key => key === 'nutritionist.daily_plans' || key.startsWith('nutritionist.daily_plans.')))) return;
  const linked = turn.dispatch_logs.some(step => !step._local && step.step_index > revision.step_index &&
    step.target_expert === activity.expert_id && step.result_artifact_id === activity.artifact_id &&
    ['INVOKE_EXPERT','INCREMENTAL_REPLAN','REVISE_ARTIFACT'].includes(step.action) &&
    step.coordination?.versions?.nutritionist === menu.artifact_version);
  const returned = linked && turn.events?.some(event => event.session_id === turn.session_id && event.type === 'expert_message'
    && event.payload?.review_only === true && event.payload.expert_id === activity.expert_id
    && event.payload.artifact_id === activity.artifact_id && event.payload.artifact_version === activity.artifact_version);
  if (!returned) return;
  const usage = activity.token_usage as {llm_calls?:number} | undefined;
  return {artifactId:activity.artifact_id, expertId:activity.expert_id, automated:usage?.llm_calls === 0};
}

// Only a resolved conflict with a matching dispatch, a real edit receipt and the
// same published meal can explain a time change. Do not infer it from prose.
function mealCoordination(snapshot:SessionSnapshot|null, results:ExpertResult[]):MealCoordination[] {
  const plan = snapshot?.status === 'completed' && snapshot.final_plan?.meal_plan;
  if (!plan || !snapshot?.conflicts?.length || snapshot.activity_paused || snapshot.pending_changes?.length ||
      snapshot.final_plan?.reply_source === 'safety' || snapshot.final_plan?.unresolved_conflicts?.length) return [];
  const activity = results.find(item => item.expert_id === 'fitness_schedule');
  const changes:MealCoordination[] = [];
  for (const conflict of snapshot.conflicts) {
    const id = conflict.resolution_artifact_id;
    if (conflict.code !== 'SCHEDULE_COLLISION' || conflict.status !== 'RESOLVED' || !id) continue;
    if (conflict.raised_by !== 'engine' && !EXPERTS.some(item => item.id === conflict.raised_by)) continue;
    const request = snapshot.dispatch_logs.find(row => !row._local && row.result_artifact_id === id &&
      (row.action === 'REVISE_ARTIFACT' || row.action === 'INCREMENTAL_REPLAN') &&
      row.triggered_by_conflicts?.includes(conflict.conflict_id));
    const updated = results.find(item => item.artifact_id === id);
    if (!request || !updated?.revised_from || updated.expert_id !== 'nutritionist' ||
        updated.expert_id !== request.target_expert ||
        (conflict.target_artifact_id && conflict.target_artifact_id !== updated.revised_from)) continue;
    const log = auditOf(updated).collaboration_revision_log;
    if (!Array.isArray(log)) continue;
    const edit = log.find(row => row?.observed_artifact_id === updated.revised_from &&
      Array.isArray(row.conflict_ids) && row.conflict_ids.includes(conflict.conflict_id));
    if (!edit?.before || !edit.after || !planWeekday(edit.date)) continue;
    const daily = plan.daily_plans?.[edit.date];
    const meal = daily?.meals?.[edit.meal_index];
    const revised = (updated.structured_artifact as NutritionArtifact).daily_plans?.[edit.date]?.meals?.[edit.meal_index];
    const old = snapshot.artifacts.find(item => item.artifact_id === updated.revised_from);
    const prior = (old?.structured_artifact as NutritionArtifact)?.daily_plans?.[edit.date]?.meals?.[edit.meal_index];
    if (!meal || !prior || !revised || old?.expert_id !== updated.expert_id || meal.pending_time ||
        !slotMinutes(meal.start_time,meal.end_time) || !slotMinutes(prior.start_time,prior.end_time) ||
        (meal.meal_slot && revised.meal_slot && meal.meal_slot !== revised.meal_slot) ||
        meal.start_time !== revised.start_time || meal.end_time !== revised.end_time ||
        meal.start_time !== edit.after.start_time || meal.end_time !== edit.after.end_time ||
        prior.start_time !== edit.before.start_time || prior.end_time !== edit.before.end_time ||
        (meal.start_time === prior.start_time && meal.end_time === prior.end_time)) continue;
    changes.push({id:conflict.conflict_id, date:edit.date, label:mealLabel(meal,edit.meal_index,daily.meals.length),
      raisedBy:conflict.raised_by, changedBy:updated.expert_id, review:scheduleReview(snapshot,activity,updated,request),
      from:prior.start_time+'–'+prior.end_time, to:meal.start_time+'–'+meal.end_time});
  }
  return changes;
}

const mealContents = (m:NutritionMeal) => JSON.stringify([mealKind(m), m.scene,
  mealDescription(m), m.meal_kcal, m.cost_rmb, mealCostLabel(m)]);

export function changesFrom(result: Delivery, previous: Delivery) {
  const current = result.nutrition?.daily_plans;
  const before = previous.nutrition?.daily_plans;
  const changes: {date:string; label:string; from?:NutritionMeal; to?:NutritionMeal; timeOnly?:boolean}[] = [];
  if (!current || !before || planGuard(result).mealsPending || planGuard(previous).mealsPending) return changes;
  const positions = (meals:NutritionMeal[]) => {
    const bySlot = new Map<string,{meal:NutritionMeal; label:string}>();
    meals.forEach((meal,index) => {
      const label = mealLabel(meal,index,meals.length);
      const key = label === '用餐' && meals.length > 1 ? label + meal.start_time : label;
      bySlot.set(key,{meal,label});
    });
    return bySlot;
  };
  // 仅在两个计划重叠的日期里比同一餐位，延长周期不等于替换了每顿饭。
  for (const date of Object.keys(current).sort()) {
    if (!before[date]) continue;
    const prior = positions(before[date].meals);
    const next = positions(current[date].meals);
    for (const key of new Set([...prior.keys(),...next.keys()])) {
      const old = prior.get(key);
      const now = next.get(key);
      const sameContents = !!old && !!now && mealContents(old.meal) === mealContents(now.meal);
      const moved = old && now && (old.meal.start_time !== now.meal.start_time || old.meal.end_time !== now.meal.end_time);
      if (!sameContents || moved) {
        changes.push({date,label:(now ?? old)!.label,from:old?.meal,to:now?.meal,
          ...(moved ? {timeOnly:sameContents} : {})});
      }
    }
  }
  return changes;
}

export { exportPlan } from './exportPlan';
