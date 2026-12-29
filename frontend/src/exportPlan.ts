/** 文字下载和复制共用一份已发布的计划。没有发布的字段不从聊天、候选或旧版补齐。 */
import { mealDescription, mealKind, mealLabel, trustedLink, type Delivery } from './delivery';
import { activityForDates, canteenNote, dayCosts, foodList, mealCostLabel, plannedSleep, planGuard, planWeekday, reviewPortions, slotMinutes, transitionNote } from './planFacts';
import type { ActivityLog, ExerciseSession, NutritionDay, NutritionMeal } from './types';
import { formatMoney, formatValue, WEEKDAY_LABELS } from './utils';

type Cite = (url?: string, title?: string) => string;
const slotNames: Record<string, string> = {breakfast:'早餐', lunch:'午餐', dinner:'晚餐'};
const kcal = (n:number | null) => Number.isFinite(n) ? formatValue(n, 1) + ' kcal' : '热量未知';
const join = (parts:(string | undefined | false)[]) => parts.filter(Boolean).join(' · ');
const grams = (value:number) => String(Number(value.toFixed(3))) + ' 克';

function mealDetails(meal:NutritionMeal, i:number, day:NutritionDay, cite:Cite, note:string) {
  const grouped = day.payment_groups?.some(g => g.meal_slots.includes(meal.meal_slot ?? ''));
  const paid = meal.recorded || grouped;
  const label = paid ? '已记录' : meal.pending_time || !slotMinutes(meal.start_time, meal.end_time)
    ? '时间待定' : meal.start_time+'–'+meal.end_time;
  const serving = mealKind(meal) === 'catalog' && meal.serving;
  const price = grouped ? '已含在合并实付中' : [
    paid && meal.cost_rmb != null ? '实付' : mealCostLabel(meal), formatMoney(meal.cost_rmb),
  ].filter(Boolean).join(' ');
  const details = [join([label+' '+mealLabel(meal,i,day.meals.length),
    serving && serving.title || mealDescription(meal), kcal(meal.meal_kcal), price,
    meal.budget_rmb != null && '该餐上限 '+formatMoney(meal.budget_rmb),
    meal.budget_passed === false && '超出本餐预算'])];
  if (note) details.push(note);
  if (!serving) return details.join('\n  ');
  const parts = serving.ingredients.map(row => join([row.name+' '+grams(row.grams),row.basis,row.from_stock && '家中已有']));
  if (parts.length) details.push('用量  '+parts.join('，'));
  if (!paid) {
    if (serving.order) details.push(serving.order);
    if (serving.method) details.push(join([serving.method, serving.minutes != null && '约 '+serving.minutes+' 分钟']));
    if (serving.alternative) details.push('备选  '+serving.alternative);
  }
  if (serving.assumptions.length) details.push(serving.assumptions.join(' '));
  for (const s of serving.sources) {
    const ref = cite(s.url, s.title);
    if (ref) details.push(ref+' '+s.support);
  }
  return details.join('\n  ');
}

function sessionDetails(session:ExerciseSession, cite:Cite, transition:string) {
  const minutes = slotMinutes(session.start_time,session.end_time);
  const slot = session.pending_time || !minutes ? '时间待定' : session.start_time+'–'+session.end_time;
  const guide = session.guide;
  const lines = [join([slot+' '+session.label, !!minutes && minutes+' 分钟',
    session.exercise_kcal != null && '预计额外消耗 '+kcal(session.exercise_kcal)])];
  if (guide) {
    lines.push(join([guide.place, guide.equipment, guide.effort]), guide.cue);
    if (transition) lines.push(transition);
    lines.push(guide.fallback, join([guide.met+' MET', guide.assumption, guide.source_code,
      cite(guide.source_url, '成人身体活动纲要')]));
  }
  return lines.join('\n  ');
}

function activityDetails(log:ActivityLog, cite:Cite) {
  const time = (log.active_estimated ? '活动时长估计 ' : '实际活动 ')+log.active_min+' 分钟';
  return [join(['已完成 '+log.label, time, log.elapsed_min != null && '全程 '+log.elapsed_min+' 分钟',
    log.replaces_start_time && '替代原定 '+log.replaces_start_time+' 的训练']),
    join([log.net_kcal == null ? '额外消耗未知' : '额外消耗约 '+kcal(log.net_kcal),
      log.gross_kcal != null && '活动期间总消耗约 '+kcal(log.gross_kcal),
      log.baseline_included && '已包含在日常消耗中，不再重复加算']),
    join([log.reference, log.intensity, log.met+' MET', log.assumption, log.source_code,
      cite(log.source_url,'成人身体活动纲要')])].join('\n  ');
}

export function exportPlan(result:Delivery) {
  const guard = planGuard(result);
  if (result.preview || result.writing || result.pendingChanges?.length) {
    return '计划还在核对，暂未导出。';
  }
  const lines = ['VitaCouncil · 健康计划', 'AI 建议仅供参考。食材按可食部分计重，场景估价不等于实际消费。', ...result.issues];
  const sources = new Map<string,string>();
  const cite:Cite = (url,title) => {
    const link = url && trustedLink(url);
    if (!link || /[?#]/.test(link)) return '';
    if (!sources.has(link)) sources.set(link, '['+(sources.size+1)+'] '+title);
    return sources.get(link)!;
  };
  if (guard.safety) lines.push(result.plan?.exercise_stop || '请先核对本轮安全提示和适用对象。');
  if (guard.mealsOnly) lines.push('仅导出单独核对过的餐单，未安排运动。');
  if (guard.reviewOnly) lines.push('仅供核对，当前安排暂不宜直接执行。');
  if (guard.mealsPending || guard.activityPending) lines.push('尚未核对的安排未导出。');
  for (const note of [...result.redlines, ...result.clinic]) lines.push('- ' + note);
  for (const meal of result.separate) {
    const scope = result.nutrition?.period_days && result.nutrition.period_days !== 7 ? '本期餐单' : '周餐单';
    lines.push('',meal.date+' · 单独估算，不计入'+scope,
      join([foodList(meal.foods), kcal(meal.meal_kcal),formatMoney(meal.cost_rmb)]));
  }
  const fitness = guard.activityPending || guard.safety || result.activityPaused ? null : result.fitness;
  const activity = activityForDates(fitness);
  const sleep = plannedSleep(fitness,activity);
  const logs = fitness?.activity_log?.filter(r => planWeekday(r.date)) ?? [];
  const plans = guard.mealsPending ? undefined : result.nutrition?.daily_plans;
  const dates = [...new Set([...result.dates,...logs.map(r => r.date)])].sort().filter(date =>
    planWeekday(date) && (plans?.[date]?.meals.length || activity.has(date) || sleep.has(date) || logs.some(r => r.date === date)));
  const days = dates.flatMap(date => plans?.[date]?.meals.length ? [dayCosts(plans[date])] : []);
  if (dates.length > 1) lines.push('', dates[0]+' 至 '+dates.at(-1)+' · 共 '+dates.length+' 个有安排或记录的日期');
  if (days.length) {
    if (plans && dates.some(date => plans[date] && reviewPortions(plans[date]))) {
      lines.push('有的日期三餐所列能量偏低。份量仅作搭配示例，请先核对个人需要，勿按此长期限量进食。');
    } else if (dates.some(date => plans?.[date]?.meals.length && plans[date].daily_target_kcal == null)) {
      lines.push('未设个人能量目标的日期，份量仅作搭配示例。');
    }
    const known = days.filter(row => row.subtotal != null);
    const total = known.length ? known.reduce((sum,row) => sum + Math.round(row.subtotal! * 100),0) / 100 : null;
    const unknown = days.reduce((sum,row) => sum + row.unknown,0);
    if (days.some(d => d.mismatch)) lines.push('餐费明细和合计不一致，请先核对，暂不合计全期餐费。');
    else lines.push((unknown ? '全期已知餐费小计 ' : '所列餐次合计 ') + formatMoney(total) +
      (unknown ? '，'+unknown+' 个餐位费用未知' : ''));
    if (result.budget != null) lines.push('每日预算 '+formatMoney(result.budget)+'，按天核对。');
  }
  for (const date of dates) {
    const day = plans?.[date];
    const records = logs.filter(row => row.date === date);
    lines.push('',date+' '+WEEKDAY_LABELS[planWeekday(date)!]);
    const items = (day?.meals ?? []).map((meal,i) =>
      ({time:meal.pending_time ? '' : meal.start_time, text:mealDetails(meal,i,day!,cite,canteenNote(result,date,meal))}));
    const sessions = activity.get(date) ?? [];
    if (sleep.has(date)) lines.push('预计睡眠 '+formatValue(sleep.get(date)!,1)+' 小时'+
      (!sessions.length && !records.length ? ' · 未排训练' : ''));
    for (const entry of sessions) {
      if (!records.some(r => r.replaces_start_time === entry.start_time)) {
        items.push({time:entry.pending_time ? '' : entry.start_time,
          text:sessionDetails(entry,cite,transitionNote(entry,sessions,records))});
      }
    }
    lines.push(...items.sort((a,b) => (a.time || '待定').localeCompare(b.time || '待定')).map(row => row.text));
    for (const row of records) lines.push(activityDetails(row, cite));
    if (records.length > 1) {
      const net = fitness?.actual_totals?.[date];
      lines.push(net != null ? '已完成活动额外消耗合计约 '+kcal(net) : '已完成活动的额外消耗尚未核齐。');
    }
    const stats = fitness?.daily_totals?.[date];
    if (stats && (records.length || sessions.length || sleep.has(date)) && !sessions.some(s => s.pending_time)) {
      const extra = stats.estimated_exercise_kcal_per_day;
      const total = stats.total_tdee_kcal;
      if (extra != null || total != null) lines.push(join([
        extra != null && '当天计入基线以外的活动消耗约 '+kcal(extra),
        total != null && '含基线的全天总消耗约 '+kcal(total)]));
    }
    if (day?.meals.length) {
      for (const group of day.payment_groups ?? []) {
        lines.push(group.meal_slots.map(slot => slotNames[slot]).join('、')+'合并实付 '+formatMoney(group.amount_rmb));
      }
      const row = dayCosts(day);
      if (row.mismatch) {
        lines.push('这天的餐费合计待核对。');
        continue;
      }
      lines.push(join([(row.complete ? '全天餐费 ' : '已知餐费小计 ') + formatMoney(row.subtotal),
        day.actual_spend_rmb != null && '其中实付 '+formatMoney(day.actual_spend_rmb),
        day.daily_budget_rmb != null && '当日预算 '+formatMoney(day.daily_budget_rmb),
        day.remaining_budget_rmb != null && row.subtotal != null &&
          (day.remaining_budget_rmb < 0 ? '超支 ' : '扣除已知餐费后余 ')+formatMoney(Math.abs(day.remaining_budget_rmb)),
        day.budget_passed === false && '超出预算',
        day.total_intake_kcal != null && '所列餐次约 '+kcal(day.total_intake_kcal)]));
    }
  }
  if (sources.size) lines.push('', '参考资料', ...[...sources].map(([url,title]) => title+' '+url));
  return lines.join('\n');
}
