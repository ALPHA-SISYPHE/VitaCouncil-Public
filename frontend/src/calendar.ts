import { createEvents } from 'ics';
import { agendaKind, presentEntries, type AgendaEntry } from './agenda';
import { mealKind, mealLabel, type Delivery } from './delivery';
import { localToday } from './utils';
import { activityForDates, planGuard, planWeekday, slotMinutes } from './planFacts';

const mealTitles = new Set(['早餐','午餐','晚餐','用餐']);
type Entry = { start: string; end: string; title: string; classification: 'PRIVATE' };

/** 日历只带已发布的日期、时段和通用标题，不带健康资料、菜品或动作。 */
export function calendarFile(result: Delivery): string | null {
  if (!result?.hasSchedule || !Array.isArray(result.dates) || !Array.isArray(result.results)) return null;
  const guard = planGuard(result);
  if (guard.reviewOnly || result.writing || result.pendingChanges?.length) return null;
  const meals = guard.mealsPending ? null : result.nutrition?.daily_plans;
  const fitness = guard.safety || guard.activityPending || result.activityPaused ? null : result.fitness;
  const actions = activityForDates(fitness);
  const completed = new Set((fitness?.activity_log ?? []).filter(r => r.replaces_start_time)
    .map(r => r.date+' '+r.replaces_start_time));
  const today = localToday();
  const entries = new Map<string,Entry>();

  function add(date:string, from:string, to:string, title:string) {
    if (typeof from !== 'string' || typeof to !== 'string' || !slotMinutes(from,to)) return;
    // 保留本地钟点，避免自动时区转换在夏令时切换日改变原计划。
    const prefix = date.replaceAll('-','') + 'T';
    const start = prefix + from.replace(':','') + '00';
    const end = prefix + to.replace(':','') + '00';
    const key = start + end + (title === '运动' ? 'exercise' : 'meal');
    const prior = entries.get(key);
    if (prior && prior.title !== title) title = '用餐';
    entries.set(key,{start,end,title,classification:'PRIVATE'});
  }

  for (const date of new Set(result.dates)) {
    if (!planWeekday(date) || date < today) continue;
    const rows = meals?.[date]?.meals;
    if (Array.isArray(rows)) rows.forEach((meal,i) => {
      if (!meal || meal.pending_time || meal.recorded || mealKind(meal) !== 'catalog' || !Array.isArray(meal.foods) ||
          meals?.[date]?.payment_groups?.some(g => g.meal_slots.includes(meal.meal_slot ?? '')) ||
          meal.foods[0] === '未安排餐位' || meal.foods[0] === '外部餐食（详情未知）' ||
          !meal.foods.some(food => typeof food === 'string' && food.trim())) return;
      const title = mealLabel(meal,i,rows.length);
      add(date,meal.start_time,meal.end_time,mealTitles.has(title) ? title : '用餐');
    });
    for (const session of actions.get(date) ?? []) {
      if (session.pending_time || completed.has(date+' '+session.start_time)) continue;
      add(date,session.start_time,session.end_time,'运动');
    }
  }

  return calendarEvents([...entries.values()].sort((a,b) => a.start.localeCompare(b.start)));
}

export function agendaCalendar(entries:AgendaEntry[]) {
  return calendarEvents(presentEntries(entries).map(row=>{
    const time = (value:string) => row.date.replaceAll('-','')+'T'+value.replace(':','')+'00';
    const title = row.kind==='meal' && mealTitles.has(row.label) ? row.label : agendaKind[row.kind];
    return {start:time(row.start_time),end:time(row.end_time),title,classification:'PRIVATE'};
  }));
}

function calendarEvents(events:Entry[]) {
  if (!events.length) return null;
  const {error,value} = createEvents(events,{productId:'-//Local Calendar//Planner//ZH',method:''});
  return error ? null : value;
}
