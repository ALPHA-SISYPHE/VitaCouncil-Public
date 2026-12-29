/** 只消费已发布的结构化计划，不用最后一条回复或未采用的候选补齐空位。 */
import type { Audit, Delivery } from './delivery';
import type { ActivityLog, ExerciseSession, FitnessArtifact, NutritionDay, NutritionMeal, Weekday } from './types';

const days: Weekday[] = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
const clock = /^(?:[01]\d|2[0-3]):[0-5]\d$/;

export function planWeekday(value:string): Weekday | null {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const parsed = new Date(value + 'T00:00:00Z');
  if (!Number.isFinite(parsed.getTime()) || parsed.toISOString().slice(0,10) !== value) return null;
  return days[parsed.getUTCDay()];
}

export function slotMinutes(from:string, to:string): number | null {
  if (!clock.test(from) || !clock.test(to) || from >= to) return null;
  return (Number(to.slice(0,2)) - Number(from.slice(0,2))) * 60 + Number(to.slice(3)) - Number(from.slice(3));
}

/** 开餐提醒仅匹配终版中的同日同餐同时段。旧版备注不能跟到调整后的另一餐。 */
export function canteenNote(result:Delivery, date:string, meal:NutritionMeal) {
  const checks = result.plan?.canteen_checks;
  if (!Array.isArray(checks) || !planWeekday(date) || meal.scene !== 'canteen' ||
      meal.meal_kind !== 'catalog' || !meal.meal_slot || meal.recorded || meal.pending_time ||
      !slotMinutes(meal.start_time, meal.end_time) || result.nutrition?.daily_plans[date]?.payment_groups?.some(
        p => p.meal_slots.includes(meal.meal_slot!))) return '';
  return checks.some(c => c?.date === date && c.meal_slot === meal.meal_slot &&
    c.start_time === meal.start_time && c.end_time === meal.end_time)
    ? '若还没确认，先问问食堂 '+meal.start_time+' 能否打到饭。' : '';
}

export function activityForDates(fitness?: FitnessArtifact | null) {
  const byDate = new Map<string,ExerciseSession[]>();
  if (!Array.isArray(fitness?.exercise_sessions)) return byDate;
  const totals = fitness.daily_totals ?? {};
  const unique = new Map<Weekday, string | null>();
  for (const date of Object.keys(totals)) {
    const dow = planWeekday(date);
    if (dow) unique.set(dow, unique.has(dow) ? null : date);
  }
  for (const item of fitness.exercise_sessions) {
    if (!item || item.is_fixed !== false || item.end_day_of_week != null) continue;
    // 历史行动只有星期。多周日期有歧义时保留待核实，不能假设每周重复。
    const date = item.date ?? unique.get(item.day_of_week);
    if (!date || !totals[date] || planWeekday(date) !== item.day_of_week ||
        !slotMinutes(item.start_time,item.end_time)) continue;
    const entries = byDate.get(date) ?? [];
    entries.push(item);
    byDate.set(date, entries);
  }
  for (const entries of byDate.values()) entries.sort((a,b) => a.start_time.localeCompare(b.start_time));
  return byDate;
}

/** 仅展示已排程产物中确实核算过的作息。候选的七天空表、日期歧义和暂停的运动都不补齐。 */
export function plannedSleep(fitness: FitnessArtifact | null | undefined, activity: ReturnType<typeof activityForDates>) {
  const sleep = new Map<string, number>();
  if (!fitness || !activity.size || paused(fitness.planning_audit) || withheld(fitness.planning_audit)
      || [...activity.values()].reduce((n, rows) => n + rows.length, 0) !== fitness.exercise_sessions.length) return sleep;
  for (const [date, day] of Object.entries(fitness.daily_totals ?? {})) {
    const hours = day?.sleep_hours_per_day;
    if (!planWeekday(date) || typeof hours !== 'number' || !Number.isFinite(hours)
        || hours <= 0 || hours > 24 || day.sleep_guard_passed === false) continue;
    if (activity.has(date) || day.estimated_exercise_kcal_per_day === 0) sleep.set(date,hours);
  }
  return sleep;
}

/** Continuous exercises in the same place share one arrival and one departure. */
export function transitionNote(entry:ExerciseSession, sessions:ExerciseSession[], logs:ActivityLog[]) {
  const guide = entry.guide;
  if (!guide || logs.some(r=>r.replaces_start_time === entry.start_time)) return '';
  const adjacent = sessions.filter(s => !entry.pending_time && !s.pending_time && s.date === entry.date &&
    s.day_of_week === entry.day_of_week && !!guide.place && s.guide?.place === guide.place &&
    !logs.some(r=>r.replaces_start_time === s.start_time));
  const parts = [];
  if (guide.before_min > 0 && !adjacent.some(s=>s.end_time === entry.start_time))
    parts.push('开始前预留 '+guide.before_min+' 分钟');
  if (guide.after_min > 0 && !adjacent.some(s=>s.start_time === entry.end_time))
    parts.push('结束后预留 '+guide.after_min+' 分钟');
  return parts.join('，');
}

export function dayCosts(day?: NutritionDay) {
  const meals = day?.meals ?? [];
  const cost = meals.filter(meal => Number.isFinite(meal.cost_rmb));
  const included = new Set<string>();
  let cents = cost.reduce((sum,meal) => sum + Math.round(meal.cost_rmb! * 100), 0);
  let mismatch = false;
  for (const payment of day?.payment_groups ?? []) {
    if (!Number.isFinite(payment.amount_rmb) || payment.amount_rmb < 0 || !payment.meal_slots?.length) {
      mismatch = true;
      continue;
    }
    for (const slot of payment.meal_slots) {
      if (included.has(slot) || cost.some(m => m.meal_slot === slot)) mismatch = true;
      included.add(slot);
    }
    cents += Math.round(payment.amount_rmb * 100);
  }
  const subtotal = cost.length || included.size ? cents / 100 : null;
  const slots = new Set(meals.map(meal => meal.meal_slot));
  const fullDay = meals.length === 3 && (meals.every(meal => !meal.meal_slot)
    || ['breakfast','lunch','dinner'].every(slot => slots.has(slot)));
  const unknown = meals.filter(m => !Number.isFinite(m.cost_rmb) && !included.has(m.meal_slot ?? '')).length;
  const allPriced = meals.length > 0 && unknown === 0;
  mismatch ||= (allPriced && Number.isFinite(day?.total_cost_rmb) &&
    Math.round(day!.total_cost_rmb! * 100) !== cents) ||
    (Number.isFinite(day?.known_cost_subtotal_rmb) && Math.round(day!.known_cost_subtotal_rmb! * 100) !== cents);
  const complete = fullDay && allPriced && !mismatch && Number.isFinite(day?.total_cost_rmb);
  return {subtotal, complete, fullDay, allPriced, mismatch, unknown};
}

export function mealCostLabel(meal: NutritionMeal): string {
  if (!Number.isFinite(meal.cost_rmb)) return '';
  if (meal.price_type === 'user_reported') return meal.recorded ? '实付' : '本人提供';
  if (meal.price_type === 'model_estimate') return '外食估价';
  if (!meal.recorded && meal.scene === 'home' && meal.serving?.ingredients?.some(p=>p.from_stock)) return '食材估值';
  const metadata = meal.nutrition as {price_type?:string} | undefined;
  if (metadata?.price_type === 'user_reported') return '本人提供';
  if (metadata?.price_type === 'model_estimate') return '外食估价';
  return meal.meal_kind === 'external' || meal.foods?.[0] === '外部餐食（详情未知）' ? '外食估价' : '场景估价';
}

// 与 tools/nutrition_period 的完整三餐提醒相同。餐费通过不代表份量适合本人。
export function reviewPortions(day: NutritionDay) {
  return day.meals.length === 3 && day.meals.every(m => !m.meal_kind || m.meal_kind === 'catalog') &&
    day.total_intake_kcal != null && day.total_intake_kcal <= 1200;
}

export function foodList(foods:string[]) {
  // 这些说明属于一整份食材表，保留名称中的品种、做法等其他括注。
  return foods.map(food => food.replace(/(?:[（(]可食部(?:[，,]场景估价)?[）)]\s*)+$/g,'').trim())
    .filter(Boolean).join('、');
}

function paused(audit?: Audit | null) {
  return audit?.mode === 'safety_check' || audit?.reason === 'red_flag' ||
    audit?.reason === 'follow_up_paused' || audit?.reason === 'follow_up_unconfirmed';
}

function withheld(audit?: Audit | null) {
  return !!audit && (audit.mode === 'offline_fallback' ||
    audit.reason === 'model_unavailable' || audit.delivery_verified === false ||
    audit.validation_status === 'needs_revision' || audit.uncommitted_constraint_update === true ||
    (['unverified', 'incomplete'].includes(audit.validation_status ?? '') && audit.delivery_verified !== true));
}

export function planGuard(result: Delivery) {
  const nutrition = result.nutrition?.planning_audit as Audit | undefined;
  const activity = result.fitness?.planning_audit as Audit | undefined;
  const safety = result.safetyFirst || result.stopped || paused(nutrition) || paused(activity) ||
    result.results.some(item => paused((item.structured_artifact?.assessment_metadata ??
      item.structured_artifact?.planning_audit) as Audit | undefined));
  const timings = Object.values(result.nutrition?.daily_plans ?? {}).flatMap(d=>d.meals).filter(m=>!!m.pending_time);
  const conflicts = result.conflicts.some(item => item.status !== 'RESOLVED' &&
    !(timings.length && item.code === 'SCHEDULE_COLLISION' && item.localized === true));
  const mealsPending = withheld(nutrition);
  const activityPending = withheld(activity);
  const days = Object.values(result.nutrition?.daily_plans ?? {});
  const costProblem = !mealsPending && days.some(day => day.budget_passed === false || dayCosts(day).mismatch);
  const mealsOnly = result.independentMeals && safety && !paused(nutrition) && !mealsPending &&
    !result.redlines.length && !result.conflicts.length && !result.plan?.quarantine_notes.length &&
    !result.pendingChanges.length && !result.writing && !result.preview && !costProblem && !timings.length;
  const reviewOnly = (safety && !mealsOnly) || conflicts || costProblem || result.preview;
  return {safety, conflicts, mealsPending, activityPending, costProblem, reviewOnly, mealsOnly};
}
