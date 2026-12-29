import { mealKind, type Audit, type Delivery } from './delivery';
import type { ExerciseSession, NutritionMeal } from './types';
import { addDays, formatDateLabel, weekdayOfDate } from './utils';
import { activityForDates, canteenNote, dayCosts, plannedSleep, planGuard, planWeekday, slotMinutes } from './planFacts';
export { pastPlan } from './delivery';

const scenes: Record<string,string> = {
  home:'在家做', canteen:'食堂', takeaway:'外卖', convenience:'便利店',
};
export function sceneOf(meal:NutritionMeal) {
  if (mealKind(meal) !== 'catalog' || typeof meal.scene !== 'string') return '';
  return Object.hasOwn(scenes,meal.scene) ? scenes[meal.scene] : '';
}

export function planRows(result:Delivery) {
  const {fitness,nutrition} = result;
  const guard = planGuard(result);
  const activity = activityForDates(guard.activityPending ? null : fitness);
  const sleep = plannedSleep(guard.safety || result.activityPaused ? null : fitness,activity);
  return [...new Set(result.dates)].sort().filter(planWeekday).map(date => {
    const weekday = weekdayOfDate(date);
    const day = guard.mealsPending ? undefined : nutrition?.daily_plans?.[date];
    const meals = day?.meals ?? [];
    const external = meals.filter(meal => mealKind(meal) !== 'catalog').length;
    const sessions = activity.get(date) ?? [];
    const fixed:string[] = [];
    for (const slot of result.fixed) {
      if (!slot.is_fixed) continue;
      if (slot.date ? slot.date === date : slot.day_of_week === weekday) {
        fixed.push(slot.start_time + '–' + (slot.end_day_of_week ? '次日 ' : '') + slot.end_time);
      } else if (slot.end_day_of_week === weekday && slot.end_time !== '00:00' &&
                 (!slot.date || slot.date === addDays(date,-1))) {
        fixed.push('00:00–' + slot.end_time + '（前一晚延续）');
      }
    }
    fixed.sort();
    return {date, weekday, day, meals, ...dayCosts(day), external, sessions, fixed:[...new Set(fixed)], sleep:sleep.get(date),
      canteenNotes:meals.map(meal => canteenNote(result,date,meal)),
      logs: guard.activityPending ? [] : (fitness?.activity_log ?? []).filter(item=>item.date === date),
      stats:guard.activityPending ? undefined : fitness?.daily_totals?.[date]};
  }).filter(row => row.meals.length || row.sessions.length || row.logs.length || row.sleep != null);
}

export type PlanDay = ReturnType<typeof planRows>[number];

export function summarizeDays(days: PlanDay[]) {
  const withMeals = days.filter(row => row.meals.length);
  const estimated = withMeals.filter(row => row.subtotal != null);
  const subtotal = estimated.length
    ? estimated.reduce((sum,row) => sum + Math.round(row.subtotal! * 100),0) / 100 : null;
  return {
    subtotal, mealDays:withMeals.length,
    mealSlots:withMeals.reduce((sum,row) => sum+row.meals.length,0),
    catalog:withMeals.reduce((sum,row) => sum+row.meals.length-row.external,0),
    incomplete:withMeals.filter(row => !row.complete).length,
    unknown:withMeals.reduce((sum,row) => sum+row.unknown,0),
    over:withMeals.filter(row => row.day?.budget_passed === false).length,
    trainingDays:days.filter(row => row.sessions.length).length,
    exercises:days.reduce((sum,row) => sum+row.sessions.length,0),
  };
}

export function mealScope(result:Delivery, rows:PlanDay[]) {
  const audit = result.nutrition?.planning_audit as Audit | undefined;
  const summary = audit?.period_summary;
  const days = rows.filter(row => row.meals.length);
  const expected = summary?.period_days ?? result.nutrition?.period_days;
  const slots = Array.isArray(summary?.meal_slots) ? summary.meal_slots : [];
  const labels:Record<string,string> = {breakfast:'早餐', lunch:'午餐', dinner:'晚餐'};
  const valid = slots.length > 0 && slots.every(slot => Object.hasOwn(labels,slot));
  const missing = !!expected && (days.length < expected || (valid && days.some(row =>
    slots.some(slot => !row.meals.some(meal => meal.meal_slot === slot)))));
  // 团队只发布核准后的餐位，不包含工具内部的周期摘要。只在每一天都确有相同餐位时标「仅…」。
  const requested = valid ? slots : days[0]?.meals.map(meal => meal.meal_slot ?? '') ?? [];
  const sameSlots = expected === days.length && requested.length > 0 && requested.length < 3 &&
    requested.every(slot => Object.hasOwn(labels,slot)) && new Set(requested).size === requested.length &&
    days.every(row => row.meals.length === requested.length &&
      requested.every(slot => row.meals.some(meal => meal.meal_slot === slot)));
  const selected = sameSlots ? Object.keys(labels).filter(slot => requested.includes(slot)).map(slot => labels[slot]).join('、') : '';
  return {expected, selected, missing, days:days.length};
}

export function planRange(first:string, last:string) {
  if (first === last) return formatDateLabel(first);
  const year = first.slice(0,4) !== last.slice(0,4);
  const label = (date:string) => (year ? date.slice(0,4) + '年' : '') + formatDateLabel(date);
  return label(first) + ' – ' + label(last);
}

export function activityChanges(result:Delivery, prior?: Delivery | null) {
  const changes: {date:string; from:ExerciseSession[]; to:ExerciseSession[]}[] = [];
  if (!result.fitness || !prior?.fitness || planGuard(result).activityPending || planGuard(prior).activityPending)
    return changes;
  const current = activityForDates(result.fitness);
  const previous = activityForDates(prior.fitness);
  const fingerprint = (entries: ExerciseSession[]) => JSON.stringify(
    entries.map(e => [e.start_time,e.end_time,e.label,e.exercise_kcal]).sort());
  for (const date of [...new Set([...current.keys(),...previous.keys()])].sort()) {
    if (!result.fitness.daily_totals[date] || !prior.fitness.daily_totals[date]) continue;
    const from = previous.get(date) ?? [];
    const to = current.get(date) ?? [];
    if (fingerprint(from) !== fingerprint(to)) changes.push({date,from,to});
  }
  return changes;
}

// A calendar collision can leave a whole training block unscheduled. Offer
// its actual exercises as an editable question only, never an active plan.
export function activityPrompt(result:Delivery, prior:Delivery | undefined, today:string) {
  if (!prior?.fitness || !result.fitness || !result.fixed.length || result.issues.length ||
      planGuard(result).reviewOnly || planGuard(prior).reviewOnly) return null;
  for (const {date,from,to} of activityChanges(result, prior)) {
    if (date < today || to.length || !from.length || from.length > 6) continue;
    const blocked = from.every(row => result.fixed.some(slot => slot.is_fixed &&
      (slot.date ? slot.date === date : slot.day_of_week === row.day_of_week) &&
      slot.start_time < row.end_time && (slot.end_day_of_week || row.start_time < slot.end_time)));
    if (!blocked) continue;
    const steps = from.map(row => row.label + ' ' + slotMinutes(row.start_time,row.end_time) + ' 分钟');
    return {label:'补充' + formatDateLabel(date) + '运动时段',
      draft:'请核对后恢复 ' + date + ' 的' + steps.join('、') + '，其他安排不变。当天我可以运动的时间是 '};
  }
  return null;
}
