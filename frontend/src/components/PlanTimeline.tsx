import { Dropdown } from 'antd';
import { ArrowUpRight, Bike, CalendarCheck2, ChevronDown, Utensils, Wallet } from 'lucide-react';
import { mealDescription, mealKind, mealLabel, trustedLink } from '../delivery';
import { mealCostLabel, reviewPortions, slotMinutes, transitionNote } from '../planFacts';
import { sceneOf, type PlanDay } from '../planSummary';
import type { ExerciseSession, NutritionMeal } from '../types';
import { formatDateLabel, formatMoney, formatValue, WEEKDAY_LABELS } from '../utils';

type Props = {
  row:PlanDay; today:string; budget?:number | null; editable:boolean; onDraft:(text:string)=>void;
};

function Reference({url, name}:{url?:string; name:string}) {
  const href = url && trustedLink(url);
  return href ? <a href={href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
    {name}<ArrowUpRight size={13} aria-hidden/></a> : <span>{name}</span>;
}

function Serving({meal}:{meal:NutritionMeal}) {
  const details = meal.serving;
  if (!details) return null;
  return <div className="daily-details">
    {details.method && <p>{details.minutes ? '约 '+details.minutes+' 分钟。' : ''}{details.method}</p>}
    {details.alternative && <p><b>备选</b> {details.alternative}</p>}
    <details>
      <summary>份量、算法和出处</summary>
      <ul>{details.ingredients?.map((p,i)=><li key={i}>
        <strong>{p.name} {formatValue(p.grams,1)} 克</strong><span>{p.from_stock && '家中已有 · '}{p.basis}</span>
      </li>)}</ul>
      {details.assumptions?.map((note,i)=><p key={i}>{note}</p>)}
      {details.sources?.map((source,i)=><p key={i}><Reference name={source.title} url={source.url}/> {source.support}</p>)}
    </details>
  </div>;
}

function MealCard({meal, index, row, editable, onDraft}: Props & {meal:NutritionMeal; index:number}) {
  const label = mealLabel(meal,index,row.meals.length);
  const when = row.date + '（' + WEEKDAY_LABELS[row.weekday] + '）' + label + (label === '用餐' ? meal.start_time : '');
  const kind = mealKind(meal);
  const scene = sceneOf(meal);
  const source = mealCostLabel(meal);
  const bundled = row.day?.payment_groups?.some(p=>p.meal_slots.includes(meal.meal_slot ?? ''));
  const price = bundled ? '已计入合并实付' : meal.cost_rmb == null ? '费用待确认' :
    (source === '场景估价' ? '约' : source + ' ') + formatMoney(meal.cost_rmb);
  return <section className={'day-item meal-' + kind}>
    <i><Utensils size={15}/></i>
    <div>
      <h4>{label}<span>{meal.pending_time ? '时间待定' : meal.start_time+'–'+meal.end_time}</span>
        {editable && kind !== 'catalog' && !meal.recorded && !bundled &&
          <button aria-label={'重新安排'+label} onClick={() => onDraft('其他餐次不变，请重新安排'+when+'。')}>
            重新安排<ArrowUpRight size={12}/></button>}
        {editable && kind === 'catalog' && !meal.recorded && <Dropdown trigger={['click']} menu={{items:[
          {key:'change',label:'更换菜品'}, {key:'quantity',label:'调整份量'}, {key:'time',label:'调整时间'}, {key:'external',label:'留给外出聚餐'}],
          onClick:({key}) => {
            const action = key === 'external' ? '改为外出聚餐，保留用餐时段，菜品和费用待确认。'
              : key === 'time' ? '的时间想改到' : key === 'quantity' ? '只改份量，' : '想换个搭配，';
            onDraft('其他餐次不变，'+when+action);
          }}}>
          <button aria-label={'调整'+label}>调整<ChevronDown size={12}/></button></Dropdown>}
      </h4>
      {meal.pending_time && <p className="caution">原定 {meal.start_time}–{meal.end_time}，{meal.pending_time}。</p>}
      {row.canteenNotes[index] && <p className="caution">{row.canteenNotes[index]}</p>}
      <p>{scene && <span className="meal-scene">{scene}</span>}{mealDescription(meal)}</p>
      {kind === 'skipped' ? <small>留给你自己安排，未计入费用和摄入。</small> :
        <small>{meal.meal_kcal == null ? '热量未知' : formatValue(meal.meal_kcal)+' kcal'} · {price}
          {meal.budget_rmb != null && ' · 本餐限额 '+formatMoney(meal.budget_rmb)}</small>}
      <Serving meal={meal}/>
      {editable && (kind === 'external' || kind === 'catalog' && meal.recorded) && !bundled &&
        <button className="inline-draft" onClick={()=>onDraft(when+(meal.recorded ? '实际吃了多少、花了多少钱，我更正一下，' : '我吃了'))}>
          {meal.recorded ? kind === 'catalog' ? '更正份量或实付' : '更正这笔花费' : '补记吃了什么和实付'}
          <ArrowUpRight size={12}/></button>}
    </div>
  </section>;
}

function ActionCard({entry, row, editable, onDraft}: Props & {entry:ExerciseSession}) {
  const duration = slotMinutes(entry.start_time,entry.end_time);
  const guide = entry.guide;
  const transition = transitionNote(entry,row.sessions,row.logs);
  const done = row.logs.some(log=>log.replaces_start_time === entry.start_time);
  return <section className="day-item workout">
    <i><Bike size={16}/></i>
    <div>
      <h4>{done ? '原计划 · 已用实绩替换' : '运动'}<span>{entry.pending_time ? '时间待定' : entry.start_time+'–'+entry.end_time}</span>
        {editable && !done && <button aria-label={'调整'+entry.start_time+'的运动'} onClick={() =>
          onDraft(row.date+'（'+WEEKDAY_LABELS[row.weekday]+'）'+entry.start_time+' 的运动我想调整，')}>
          调整<ArrowUpRight size={12}/></button>}
      </h4>
      <p>{entry.label}{duration && <b className="plan-duration">{duration} 分钟</b>}</p>
      {!done && entry.exercise_kcal != null && <small>预计额外消耗 {formatValue(entry.exercise_kcal,1)} kcal</small>}
      {entry.pending_time && <p className="caution">{entry.pending_time}</p>}
      {guide && !done && <div className="daily-details">
        <p>{[guide.place,guide.equipment,guide.effort].filter(Boolean).join(' · ')}</p>
        {transition && <p>{transition}。</p>}
        <details><summary>怎么做，临时做不了怎么办</summary>
          <p>{guide.cue}</p><p><b>备选</b> {guide.fallback}</p>
          <p>{guide.assumption} {guide.met && <Reference url={guide.source_url} name={guide.met+' MET · 强度参考'}/>}</p>
        </details>
      </div>}
    </div>
  </section>;
}

export function PlanTimeline(props:Props) {
  const {row,today,budget} = props;
  const {date,weekday,day,meals,sessions,stats,complete,subtotal,fullDay} = row;
  const items = [
    ...meals.map((meal,index) => ({start:meal.start_time,
      card:<MealCard key={'meal'+index} {...props} meal={meal} index={index}/>})),
    ...sessions.map((entry,index) => ({start:entry.start_time,
      card:<ActionCard key={'action'+index} {...props} entry={entry}/>})),
  ].sort((a,b) => a.start.localeCompare(b.start));
  const energy = day?.total_intake_kcal ?? (meals.length === 1 ? meals[0].meal_kcal : null);
  const unknown = row.unknown;
  const dateLabel = formatDateLabel(date) + ' · ' + WEEKDAY_LABELS[weekday];
  return <>
    <h3 className="panel-title plan-day-title">
      <span>{dateLabel}{date === today ? ' · 今天' : date < today ? ' · 已过' : ''}</span>
      {meals.length > 0 && sessions.length > 0 && <small>{meals.length} 个餐位 · {sessions.length} 个动作</small>}
    </h3>
    {!!row.fixed.length && <p className="fixed-times"><CalendarCheck2 size={14} aria-hidden/>
      <span>固定日程 · {row.fixed.join('、')}</span></p>}
    {row.sleep != null && !meals.length && <div className="day-summary">
      <div><small>预计睡眠</small><b>{formatValue(row.sleep,1)} 小时</b><span>按计划时段计算</span></div>
      <div><small>{row.logs.length ? '调整后额外消耗' : '计划额外消耗'}</small>
        <b>{stats?.estimated_exercise_kcal_per_day == null ? '未估算' : formatValue(stats.estimated_exercise_kcal_per_day,1)+' kcal'}</b>
        <span>{!sessions.length && !row.logs.length ? '未排训练' : '已扣除静息消耗'}</span></div>
    </div>}
    {meals.length > 0 && day && <>
      <div className="day-summary">
        <div><small><Wallet size={13}/>{meals.some(m=>mealCostLabel(m)==='食材估值') ? '含余料估值' : complete ? '全天餐费' : '已知餐费小计'}</small>
          <b>{formatMoney(subtotal)}</b>
          <span>{(day.daily_budget_rmb ?? budget) != null ? '预算 '+formatMoney(day.daily_budget_rmb ?? budget)
            : meals.length === 1 && meals[0].budget_rmb != null ? '本餐限额 '+formatMoney(meals[0].budget_rmb) : '未设每日限额'}</span>
        </div>
        <div><small>{meals.every(m=>m.recorded) ? '已吃部分估算' : fullDay ? '预计摄入' : '本次预计摄入'}</small>
          <b>{energy == null ? '待核对' : formatValue(energy)+' kcal'}</b>
          <span>{day.daily_target_kcal == null ? '未设个人能量目标' : '全天目标 '+formatValue(day.daily_target_kcal)+' kcal'}</span>
        </div>
      </div>
      {day.actual_spend_rmb != null && !row.mismatch && <div className="payment-note">
        <b>已实付 {formatMoney(day.actual_spend_rmb)}</b>
        {day.remaining_budget_rmb != null && <span>{day.remaining_budget_rmb >= 0 ? '已知支出后剩余 ' : '已超出 '}
          {formatMoney(Math.abs(day.remaining_budget_rmb))}</span>}
        {day.payment_groups?.map((item,i)=><small key={i}>
          {item.meal_slots.map(slot=>({breakfast:'早餐',lunch:'午餐',dinner:'晚餐'}[slot])).join('、')}合付 {formatMoney(item.amount_rmb)}
        </small>)}
      </div>}
      {reviewPortions(day) && <p className="info-note caution">所列三餐能量偏低，份量仅作示例，请先核对个人需要。</p>}
      {day.budget_passed === false ? <p className="info-note caution">已知餐费超过预算，请调整后再使用。</p>
        : row.mismatch ? <p className="info-note caution">明细与合计不一致，请先核对餐费。</p>
        : unknown > 0 ? <p className="plan-scope">{unknown} 个餐位费用未知，只计入已有金额。</p>
        : !fullDay ? <p className="plan-scope">只统计列出的 {meals.length} 餐，全天预算和摄入尚未核对。</p>
        : null}
    </>}
    <section aria-label={dateLabel + '的安排'} className="plan-timeline">{items.map(item => item.card)}</section>
    {row.logs.map(log=><section className="day-item workout recorded" key={log.id}>
      <i><Bike size={16}/></i><div>
        <h4>实际活动<span>{log.active_estimated ? '约 ' : ''}{log.active_min} 分钟</span>
          {props.editable && <button onClick={()=>props.onDraft(date+' 这次'+log.label+'的实际时间想改成')}>更正<ArrowUpRight size={12}/></button>}
        </h4>
        <p>{log.label}{log.elapsed_min != null && ' · 在场 '+log.elapsed_min+' 分钟'}</p>
        <small>{log.net_kcal == null ? '体重或适用范围未核实，暂不估算个人热量' : '额外消耗约 '+formatValue(log.net_kcal)+' kcal'}
          {log.replaces_start_time ? ' · 已替代原训练' : log.baseline_included ? ' · 已包含在日常活动里' : ''}</small>
        <div className="daily-details"><details><summary>怎么算的</summary>
          <p>{log.assumption}</p>
          {log.gross_kcal != null && <p>含静息的总消耗约 {formatValue(log.gross_kcal)} kcal，额外消耗已扣除静息部分。</p>}
          <Reference url={log.source_url} name={log.met+' MET · '+log.reference}/>
        </details></div>
      </div>
    </section>)}
    {(meals.length > 0 || sessions.length > 0 || stats) && <details className="plan-calculation">
      <summary>查看当日核算与说明</summary>
      {day?.macros_g && <div className="day-macros" aria-label="已安排餐次的营养估算">
        {([['protein_g','蛋白质'],['fat_g','脂肪'],['carbohydrate_g','碳水']] as const).map(([key,label]) => {
          const amount = day.macros_g?.[key];
          return amount != null && Number.isFinite(amount) ? <span key={key}>{label} {formatValue(amount,1)} g</span> : null;
        })}
      </div>}
      {meals.length > 0 && <p className="fine-print">食材按可食部分计重。标有“约”的餐费是场景估价，实际支付可能不同。{unknown > 0 && '未核实的费用不按零元处理。'}</p>}
      {sessions.some(entry => entry.exercise_kcal == null) &&
        <p className="fine-print">没有标出消耗的动作尚未估算热量。</p>}
      {stats && <div className="stat-lines">
        {stats.sleep_hours_per_day != null && <span>预计睡眠 {formatValue(stats.sleep_hours_per_day,1)} 小时</span>}
        {stats.estimated_exercise_kcal_per_day != null && <span>{row.logs.length ? '按实际活动调整后' : '计划运动预计消耗'} {formatValue(stats.estimated_exercise_kcal_per_day,1)} kcal</span>}
        {stats.total_tdee_kcal != null && <span>全天预计消耗 {formatValue(stats.total_tdee_kcal)} kcal</span>}
        {stats.sleep_guard_passed === false && <span className="caution">睡眠时段待核实</span>}
      </div>}
    </details>}
  </>;
}
