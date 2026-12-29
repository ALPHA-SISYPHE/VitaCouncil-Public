import { useState } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { type PlanDay, summarizeDays } from '../planSummary';
import { extraMealLabel } from '../delivery';
import { formatMoney, formatDateLabel, formatValue, localToday, weekdayOfDate, WEEKDAY_LABELS } from '../utils';

type Props = {
  rows:PlanDay[]; changed:Set<string>; budget?:number|null; selected?:string;
  scope?:string; onSelect:(date:string)=>void;
};

export function PlanDateBar({rows,changed,selected,onSelect}:Props) {
  const today = localToday();
  const dates = rows.map(row => row.date);
  const current = Math.max(0,dates.indexOf(selected ?? ''));
  const start = Math.floor(current/7)*7;
  const page = dates.slice(start,start+7);
  const target = dates.includes(today) ? today : dates[0];
  return <>
    {dates.length > 7 && <div className="plan-jump">
      <button type="button" onClick={() => onSelect(dates[start-7])} disabled={start === 0}
        aria-label="上一组日期"><ChevronLeft size={16}/></button>
      <select aria-label="跳到计划日期" value={selected} onChange={e => onSelect(e.target.value)}>
        {dates.map((date,i) => <option key={date} value={date}>
          {date} · {WEEKDAY_LABELS[weekdayOfDate(date)]}{date === today ? ' · 今天' : ''}{changed.has(date) ? ' · 有调整' : ''}
        </option>)}
      </select>
      <button type="button" onClick={() => onSelect(dates[start+7])} disabled={start+7 >= dates.length}
        aria-label="下一组日期"><ChevronRight size={16}/></button>
      <button type="button" onClick={() => onSelect(target)} disabled={selected === target}>
        {target === today ? '今天' : '首日'}
      </button>
    </div>}
    {dates.length > 1 && <div className="day-row" role="group" aria-label="计划日期">
      {page.map((key,index) => <button key={key} aria-label={key} aria-pressed={selected === key}
        aria-current={key === today ? 'date' : undefined} title={key + (changed.has(key) ? ' · 有调整' : '')}
        onClick={() => onSelect(key)}>
        {key === today ? '今天' : WEEKDAY_LABELS[weekdayOfDate(key)]}
        <b>{index > 0 && page[index-1].slice(0,7) !== key.slice(0,7) ? Number(key.slice(5,7))+'/' : ''}{Number(key.slice(-2))}</b>
        {changed.has(key) && <i/>}
      </button>)}
    </div>}
  </>;
}

const monthOf = (value:string) => value.slice(0,7);
const monthLabel = (month:string) => month.slice(0,4)+' 年 '+Number(month.slice(5,7))+' 月';

export function PlanOverview({rows,changed,budget,onSelect,selected,scope}:Props) {
  const stats = summarizeDays(rows);
  const {subtotal,mealDays,incomplete,over,trainingDays,exercises,unknown} = stats;
  const today = localToday();
  const months = [...new Set(rows.map(row => monthOf(row.date)))];
  const [month,setMonth] = useState(monthOf(selected ?? rows[0]?.date ?? ''));
  const paged = rows.length > 20 && months.length > 1;
  const filtered = paged ? rows.filter(row => monthOf(row.date) === month) : rows;
  const section = summarizeDays(filtered);
  const monthIndex = months.indexOf(month);
  return <section aria-label="计划总览" className="plan-overview">
    <div className="day-summary">
      {mealDays > 0 && <div><small>{unknown ? '已知餐费小计' : '预计餐费合计'}</small>
        <b>{formatMoney(subtotal)}</b>
        <span>{scope ? mealDays+' 天 · 仅'+scope : incomplete ? incomplete+' 天未核齐' : mealDays+' 天餐费已计入'}</span></div>}
      {trainingDays > 0 ? <div><small>安排运动</small><b>{trainingDays} 天</b><span>共 {exercises} 个动作</span></div>
        : <div><small>每日预算</small><b>{budget == null ? '未提供' : formatMoney(budget)}</b>
          <span>{over ? over+' 天超出预算' : '按天分别核对'}</span></div>}
      {!mealDays && <div><small>训练动作</small><b>{exercises} 个</b><span>点日期查看时间</span></div>}
    </div>
    {unknown > 0 && <p className="plan-scope">{unknown} 个餐位费用未知，未加入小计。</p>}
    {over > 0 && trainingDays > 0 && <p className="info-note caution">{over} 天超出每日预算，需要调整。</p>}
    {paged && <>
      <div className="plan-jump">
        <button type="button" onClick={() => setMonth(months[monthIndex-1])} disabled={monthIndex <= 0}
          aria-label="上个月"><ChevronLeft size={16}/></button>
        <select aria-label="总览月份" value={month} onChange={e => setMonth(e.target.value)}>
          {months.map(key => <option key={key} value={key}>{monthLabel(key)}</option>)}
        </select>
        <button type="button" onClick={() => setMonth(months[monthIndex+1])} disabled={monthIndex >= months.length-1}
          aria-label="下个月"><ChevronRight size={16}/></button>
      </div>
      <div className="plan-section-stats">
        <span>本月 {filtered.length} 个日期</span>
        {section.mealDays > 0 && <span>{section.unknown ? '已知小计 ' : '预计 '}{formatMoney(section.subtotal)}</span>}
      </div>
    </>}
    <div className="week-lines">
      {filtered.map(row => {
        const {date,weekday,meals,day,sessions,complete,external} = row;
        const descriptions = [
          meals.length > external && (meals.length-external)+' 餐',
          external && extraMealLabel(meals),
          sessions.length && sessions.length+' 个动作',
          !sessions.length && !row.logs.length && !meals.length && row.sleep != null && '未排训练',
          row.logs.length && row.logs.length+' 条实际活动',
          meals.some(meal=>!!meal.pending_time) && '餐时待定',
        ].filter(Boolean).join(' · ');
        return <button key={date} onClick={() => onSelect(date)} aria-label={'查看'+date+'的安排'}>
          <span className="week-date"><b>{WEEKDAY_LABELS[weekday]}</b><small>{formatDateLabel(date)}</small></span>
          <span className="week-activity">{descriptions}
            <small>{date === today ? '今天' : date < today ? '已过' : ''}
              {changed.has(date) && <em>本次调整</em>}
              {!!sessions.length && ' '+sessions[0].start_time+' 起'}</small>
            {!meals.length && row.sleep != null
              ? <small>预计睡眠 {formatValue(row.sleep,1)} 小时</small>
              : !!row.fixed.length && <small>固定日程 · {row.fixed.length} 项</small>}
          </span>
          {!meals.length && row.sleep != null && row.stats?.estimated_exercise_kcal_per_day != null &&
            <span className="week-cost">{formatValue(row.stats.estimated_exercise_kcal_per_day,1)} kcal<small>额外消耗</small></span>}
          {!!meals.length && <span className="week-cost">{formatMoney(row.subtotal)}
            <small>{day?.budget_passed === false ? '超出预算' : complete ? '全天' : row.subtotal != null ? '已知小计' : '待核对'}</small>
          </span>}
          <ChevronRight size={14}/>
        </button>;
      })}
    </div>
    <p className="fine-print">选择日期查看明细。{mealDays > 0 && '只计入所列餐次的已知金额，单独估算的餐次另列。'}</p>
  </section>;
}
