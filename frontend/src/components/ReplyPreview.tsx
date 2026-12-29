import { useRef } from 'react';
import { ChevronDown, X } from 'lucide-react';
import { planWeekday, slotMinutes } from '../planFacts';
import type { GroupDraft, GroupMeal, GroupSlot, GroupStatus } from '../types';
import { formatDateLabel, WEEKDAY_LABELS } from '../utils';

const slots:Record<GroupSlot,string> = {breakfast:'早餐',lunch:'午餐',dinner:'晚餐'};
const readOnly:Partial<Record<GroupStatus,string>> = {
  held:'已暂停',withdrawn:'已撤回',replaced:'已有新版',draft:'尚未采用',historical:'历史消息',
};
const keyOf = (meal:GroupMeal) => meal.date + '/' + meal.slot;

export function replyMeals({target,meals}:GroupDraft) {
  // 服务端只认日期和餐次，不能按数组序号区分同一天重复的餐位。
  const rows = target.kind === 'expert' ? meals ?? [] : [];
  const counts = new Map<string,number>();
  for (const meal of rows) counts.set(keyOf(meal), (counts.get(keyOf(meal)) ?? 0) + 1);
  const choices = rows.filter(m=>counts.get(keyOf(m)) === 1 && planWeekday(m.date) && slots[m.slot]);
  const chosen = choices.find(m=>m.date === target.meal_date && m.slot === target.meal_slot);
  const invalid = !!(target.meal_date || target.meal_slot) && !chosen;
  // 与原消息的默认指向保持一致，不把列表第一餐写入用户请求。
  const defaults = rows.length === 1 ? rows : rows.filter(m=>m.changed);
  const implicit = defaults.length === 1 && choices.includes(defaults[0]) ? defaults[0] : undefined;
  return {choices, chosen, implicit, invalid, multiple:rows.length > 1};
}

interface Props {
  reply: GroupDraft;
  round?: number;
  reviewedMeals?: GroupMeal[];
  meals: ReturnType<typeof replyMeals>;
  disabled?: boolean;
  onChange?: (next?:GroupDraft)=>void;
}

export function ReplyPreview({reply,round,meals,reviewedMeals,disabled,onChange}:Props) {
  const root = useRef<HTMLDivElement>(null);
  const navigating = useRef(false);
  const {choices,chosen,implicit,invalid,multiple} = meals;
  const {target,author,excerpt,status} = reply;
  const reason = readOnly[status];
  const focus = invalid ? undefined : chosen ?? implicit;
  const calendar = status==='draft' && reply.origin==='nutritionist' && reply.source==='expert'
    && target.kind==='expert' && multiple && !focus && !invalid;
  const canPick = multiple && choices.length > 0;
  const showYear = !!reason || new Set(choices.map(m=>m.date.slice(0,4))).size > 1;
  const labelOf = (meal:GroupMeal) => (showYear ? meal.date.slice(0,4) + '年' : '') +
    formatDateLabel(meal.date) + ' ' + WEEKDAY_LABELS[planWeekday(meal.date)!] + slots[meal.slot];
  const showTime = (meal:GroupMeal) => {
    if (meal.pending!==false || slotMinutes(meal.start,meal.end)===null) return '';
    if (status!=='published') {
      if (!reply.reviewed || status!=='historical' || reply.origin!=='nutritionist') return '';
      const current=reviewedMeals?.filter(m=>keyOf(m)===keyOf(meal));
      if (current?.length!==1 || current[0].pending!==false ||
          current[0].start!==meal.start || current[0].end!==meal.end) return '';
    }
    return meal.start+'–'+meal.end;
  };
  // 复核链指向餐单，用户当前选中的是某一餐。只有该餐仍唯一同刻才显示已复核。
  const time=focus && showTime(focus);
  const detail = invalid ? '餐次已失效，请' + (canPick ? '重新选择或取消引用' : '取消引用')
    : calendar ? '餐单待核对 · 可补充日程，请写明调整要求'
    : reason ? <>{focus && labelOf(focus)+' · '}
        {time ? <><span className="reply-slot">{time}</span> · 已复核</> : reason} · 仅供追问</>
    : focus?.pending ? labelOf(focus) + ' · 时间待定，仅供追问'
    : focus ? [labelOf(focus),time,status === 'published' && focus.title].filter(Boolean).join(' · ')
    : excerpt.includes('体检报告（') ? '体检报告' : excerpt || '引用原消息';

  function restoreFocus() {
    root.current?.closest('.composer')?.querySelector<HTMLTextAreaElement>('textarea')?.focus({preventScroll:true});
  }
  function choose(value:string) {
    if (!onChange || disabled) return;
    const meal = choices.find(item=>keyOf(item) === value);
    if (value && !meal) return;
    const {meal_date,meal_slot,...origin} = target;
    onChange({...reply,target:meal ? {...origin,meal_date:meal.date,meal_slot:meal.slot} : origin});
    // 原生下拉框用方向键浏览时每次都会触发 change，让键盘用户继续挑选。
    if (!navigating.current) restoreFocus();
  }

  return <div ref={root} role="group" aria-label="引用预览" className="reply-preview"
    data-warning={invalid || !!reason || focus?.pending || undefined}>
    <div className="reply-author" title={[author,round && '第'+round+'轮',target.version && '第'+target.version+'版'].filter(Boolean).join(' · ')}>
      回复 {author}{round && reason && <span> · 第{round}轮</span>}
    </div>
    <div className="reply-detail" aria-live="polite">{detail}</div>
    {canPick && <label className="reply-picker">
      <span aria-hidden>{focus ? '换一餐' : '指定餐次'}</span><ChevronDown size={14} aria-hidden/>
      <select aria-label="指定餐次" value={invalid ? 'missing' : focus ? keyOf(focus) : ''} disabled={disabled || !onChange}
        onPointerDown={()=>{ navigating.current=false; }}
        onKeyDown={event=>{ navigating.current = ['ArrowUp','ArrowDown','Home','End','PageUp','PageDown'].includes(event.key); }}
        onChange={event=>choose(event.currentTarget.value)}>
        {invalid && <option value="missing" disabled>原餐次已失效</option>}
        {!implicit && <option value="">不指定餐次</option>}
        {choices.map(meal=><option key={keyOf(meal)} value={keyOf(meal)}>
          {[labelOf(meal),meal.changed && '有调整',meal.pending && !reason ? '时间待定' : showTime(meal)].filter(Boolean).join(' · ')}
        </option>)}
      </select>
    </label>}
    <button type="button" className="reply-cancel" aria-label="取消引用" title="取消引用" disabled={disabled || !onChange}
      onMouseDown={e=>e.preventDefault()} onClick={()=>{ restoreFocus(); onChange?.(undefined); }}>
      <X size={17} aria-hidden/>
    </button>
  </div>;
}
