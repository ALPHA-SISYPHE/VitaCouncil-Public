import { useMemo, useRef, useState } from 'react';
import { App as AntdApp } from 'antd';
import { ArrowUpRight, CalendarCheck2, CalendarPlus, Copy, Download } from 'lucide-react';
import { activityChanges, mealScope, planRange, planRows, pastPlan, sceneOf, summarizeDays } from '../planSummary';
import { foodList, planGuard } from '../planFacts';
import { PlanDateBar, PlanOverview } from './PlanOverview';
import { PlanTimeline } from './PlanTimeline';
import { PrepList } from './PrepList';
import type { ExerciseSession, NutritionMeal } from '../types';
import { formatMoney, formatValue, formatDateLabel, localToday } from '../utils';
import { changesFrom, exportPlan, extraMealLabel, mealDescription, mealKind, type Delivery } from '../delivery';

function shortMeal(meal?:NutritionMeal) {
  if (!meal) return '未列入计划';
  return [meal.start_time+'–'+meal.end_time, sceneOf(meal), mealDescription(meal), formatMoney(meal.cost_rmb),
    meal.meal_kcal == null ? '' : formatValue(meal.meal_kcal)+' kcal'].filter(Boolean).join(' · ');
}

function shortActivity(sessions:ExerciseSession[]) {
  return sessions.map(entry => entry.start_time+'–'+entry.end_time+' '+entry.label).join('、') || '没有安排运动';
}

function SeparateMeals({result}:{result:Delivery}) {
  return <>{result.separate.map((row,i) => <section className="info-note separate-meal" key={i}>
    <b>{formatDateLabel(row.date)} · {({breakfast:'早餐',lunch:'午餐',dinner:'晚餐'})[row.meal_slot]}单独估算</b>
    <p>{foodList(row.foods)}</p>
    <p>约 {formatValue(row.meal_kcal)} kcal · {formatMoney(row.cost_rmb)}</p>
    <small>仅供这一餐参考，不计入计划和全天预算。食材按可食部分计重。</small>
    <details><summary>查看估算来源</summary>
      <small>食物目录 · {row.source_ids.join('、')}</small>
      <small>餐费按场景估算{row.price_source_ids?.length ? ' · '+row.price_source_ids.join('、') : ''}</small>
    </details>
  </section>)}</>;
}

export function PlanView({exportFromAgenda,result,previous,canEdit,onDraft,focusedDate,onFocusDate}: {
  exportFromAgenda?:boolean; result:Delivery; previous:Delivery | null; canEdit:boolean; onDraft:(value:string)=>void;
  focusedDate?:string; onFocusDate?:(date:string)=>void;
}) {
  const {message} = AntdApp.useApp();
  const {fitness,budget} = result;
  const {guard,rows,dates,totals,scope} = useMemo(() => {
    const rows = planRows(result);
    return {guard:planGuard(result),rows,dates:rows.map(row => row.date),
      totals:summarizeDays(rows),scope:mealScope(result,rows)};
  },[result]);
  const today = localToday();
  const {changed,activity,adjustedDates} = useMemo(() => {
    const changed = previous ? changesFrom(result,previous) : [];
    const activity = activityChanges(result,previous);
    const adjustedDates = new Set([...changed,...activity].map(item => item.date).sort());
    return {changed,activity,adjustedDates};
  },[result,previous]);
  const firstChange = dates.find(key => adjustedDates.has(key) && key >= today);
  const [selected,setSelected] = useState(focusedDate ?? firstChange ?? dates.find(day => day >= today) ?? dates[0]);
  const [overview,setOverview] = useState(false);
  const [compared,setCompared] = useState<string>();
  const [loading,setLoading] = useState(false);
  const main = useRef<HTMLDivElement>(null);
  const row = rows.find(item => item.date === selected) ?? rows[0];
  const date = row?.date;
  // 多周大面积改动时，不把所有日期的旧版和新版内容一次性塞入折叠区。
  const groupChanges = adjustedDates.size > 7;
  const changedDay = compared && adjustedDates.has(compared) ? compared
    : adjustedDates.has(date) ? date : adjustedDates.values().next().value;
  if (!date && !result.separate.length) {
    const pending = guard.activityPending || guard.mealsPending || result.sessions.length;
    return <div className="empty-panel"><CalendarCheck2 size={30}/>
      <b>{guard.safety ? '本轮先关注安全提示' : pending ? '安排仍需核对' : '这轮没有可展示的日程'}</b>
      <p>{pending && !guard.safety ? '请确认日期和限制后继续。待核对的时段不会写入日历。'
        : '请查看专家答复和注意事项。需要新安排时，直接在对话中说明。'}</p>
    </div>;
  }
  const expired = pastPlan(result,today);
  const reviewedMeals = guard.safety && guard.reviewOnly && !guard.mealsOnly &&
    [...result.pauseRecords.values()].some(record => record.kind==='menu');
  const publishable = canEdit && !expired && !guard.reviewOnly;
  const editable = canEdit && date >= today && !guard.safety && !result.preview;
  const canCalendar = !exportFromAgenda && publishable && rows.some(item => item.date >= today &&
    (item.meals.some(meal => !meal.pending_time && !meal.recorded && mealKind(meal) === 'catalog' && meal.foods?.length)
      || item.sessions.some(s=>!s.pending_time)));
  const unresolvedActivities = !guard.activityPending && totals.exercises < result.sessions.length;
  const title = [
    totals.mealDays > 1 && totals.mealDays+' 天', totals.catalog && totals.catalog+' 餐',
    totals.mealSlots > totals.catalog && extraMealLabel(rows.flatMap(row => row.meals)),
    totals.exercises && totals.exercises+' 个动作',
    fitness?.activity_log?.length && fitness.activity_log.length + ' 条实际活动',
  ].filter(Boolean).join(' · ') || '单独核算 '+result.separate.length+' 餐';
  function showDay(key:string) {
    setSelected(key);
    setCompared(undefined);
    onFocusDate?.(key);
    setOverview(false);
    const panel = main.current?.closest('.panel-scroll');
    if (panel) panel.scrollTop = 0;
  }
  const download = (value:string, ext:'txt'|'ics') => {
    const mime = ext === 'ics' ? 'text/calendar' : 'text/plain';
    const url = URL.createObjectURL(new Blob([value],{type:mime+';charset=utf-8'}));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'VitaCouncil-'+(dates[0] ?? result.separate[0].date)+'.'+ext;
    a.click();
    window.setTimeout(() => URL.revokeObjectURL(url),1000);
  };
  const calendar = async () => {
    if (!canCalendar || loading) return;
    setLoading(true);
    try {
      const {calendarFile} = await import('../calendar');
      const value = calendarFile(result);
      if (value) download(value,'ics');
      else message.info('没有可导出的已核对时段，请检查日期和提醒。');
    } catch {
      message.warning('暂时无法生成日历文件，请重试或下载文字版。');
    } finally { setLoading(false); }
  };
  const copy = async () => {
    try { await navigator.clipboard.writeText(exportPlan(result)); message.success('已复制计划'); }
    catch { message.warning('无法复制，请使用下载按钮'); }
  };

  return <div ref={main} className="plan-view">
    <div className="plan-title"><b>{title}</b>
      {!exportFromAgenda && publishable && <div>
        <button onClick={copy} aria-label="复制计划" title="复制整份计划"><Copy size={14}/>复制</button>
        <button onClick={() => download(exportPlan(result),'txt')} aria-label="下载计划" title="下载整份计划文字版">
          <Download size={15}/>文字</button>
        {canCalendar && <button onClick={calendar} disabled={loading} aria-label="下载日历文件" title="下载今天起的已核对时段（.ics）">
          <CalendarPlus size={15}/>{loading ? '准备中' : '日历'}</button>}
      </div>}
    </div>
    {result.preview && <p className="info-note">餐食用量已核算，可以先看。日程和转场还在核对，最终时间以会诊结果为准。</p>}
    {guard.safety && <p className="info-note caution">{result.plan?.exercise_stop || '请先核对本轮提醒和适用对象。'}
      {reviewedMeals ? '已复核的餐单仅供回看，暂不能调整或导出。取餐和餐前餐后的出行安排需另行确认。'
        : guard.mealsOnly ? '餐单已单独核对，未安排运动。' : '保留的安排仅供回看，暂不提供调整和导出。'}</p>}
    {guard.conflicts && <p className="info-note caution">有未解决的冲突。请先查看「提醒」，当前计划仅供核对，暂不导出。</p>}
    {guard.costProblem && <p className="info-note caution">部分日期餐费超出预算或明细与合计不符，调整前暂不导出。</p>}
    {guard.mealsPending && <p className="info-note caution">餐单尚未核对，已从计划和导出中移除。</p>}
    {guard.activityPending && <p className="info-note caution">运动尚未核对，已从计划和导出中移除。</p>}
    {unresolvedActivities && <p className="info-note caution">有运动时间或日期仍需确认，未列入日程。</p>}
    {expired && <p className="info-note caution">{date
      ? '计划日期已过，仅供回看。请根据近期情况重新安排。' : '这是过去的单餐估算，仅供回看。'}</p>}
    {result.retained && <p className="info-note">这次继续使用上次的安排。</p>}
    {scope.missing && <p className="info-note caution">已列出 {scope.days} / {scope.expected} 天的餐单，仍有日期或餐位待补。只显示实际已有的内容。</p>}
    {(changed.length > 0 || activity.length > 0) && <details className="change-summary">
      <summary>与上一版相比，{[changed.length && changed.length+' 个餐位变化',
        activity.length && activity.length+' 天运动有调整'].filter(Boolean).join(' · ')}</summary>
      {groupChanges && <label className="plan-jump">查看改动
        <select aria-label="查看改动日期" value={changedDay} onChange={e => setCompared(e.target.value)}>
          {[...adjustedDates].map(key => <option key={key} value={key}>{key}</option>)}
        </select>
      </label>}
      {changed.filter(item => !groupChanges || item.date === changedDay).map((item,index) => <button key={index} onClick={() => showDay(item.date)} disabled={!dates.includes(item.date)}>
        <b>{formatDateLabel(item.date)} · {item.label}<ArrowUpRight size={14}/></b>
        {item.timeOnly && item.from && item.to ?
          <span><del>{item.from.start_time}–{item.from.end_time}</del> → {item.to.start_time}–{item.to.end_time} · 仅调整时间</span> :
          <><del>{shortMeal(item.from)}</del><span>{shortMeal(item.to)}</span></>}
      </button>)}
      {activity.filter(item => !groupChanges || item.date === changedDay).map(item => <button key={item.date} onClick={() => showDay(item.date)} disabled={!dates.includes(item.date)}>
        <b>{formatDateLabel(item.date)} · 运动<ArrowUpRight size={14}/></b>
        <del>{shortActivity(item.from)}</del><span>{shortActivity(item.to)}</span>
      </button>)}
    </details>}
    {!!date && <>
      {rows.length > 1 && <div className="day-mode" role="group" aria-label="计划视图">
        <button aria-pressed={!overview} onClick={() => setOverview(false)}>按日查看</button>
        <button aria-pressed={overview} onClick={() => setOverview(true)}>计划总览</button>
        <span>{planRange(dates[0],dates.at(-1)!)}</span>
      </div>}
      {overview && rows.length > 1 ? <PlanOverview rows={rows} selected={date} changed={adjustedDates}
        budget={budget} scope={scope.selected} onSelect={showDay}/> : <>
        <PlanDateBar rows={rows} selected={date} changed={adjustedDates} onSelect={showDay}/>
        <PlanTimeline row={row} today={today} budget={budget} editable={editable} onDraft={onDraft}/>
        {fitness?.replaced_exercises?.length && !guard.activityPending ? <details className="explain">
          <summary>运动替换原因</summary>
          {fitness.replaced_exercises.map((item,i) => <p key={i}>{item.original} → {item.replacement} · {item.reason}</p>)}
        </details> : null}
      </>}
      {publishable && !guard.mealsPending && result.preparation?.length > 0 && <PrepList
        key={overview ? 'remaining' : date} result={result} today={today} day={overview ? undefined : date}/>}
    </>}
    <SeparateMeals result={result}/>
    {canCalendar && <small className="calendar-tip">文字版包含全部已发布日期。日历只含今天起的用餐和运动时段，标题通用，不含外食、留空餐位或私人日程。请自行导入，重复导入可能产生重复项。</small>}
  </div>;
}
