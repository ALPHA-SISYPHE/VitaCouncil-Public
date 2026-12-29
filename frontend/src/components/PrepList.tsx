import { useState } from 'react';
import { App as AntdApp, Checkbox } from 'antd';
import { ChevronDown, ClipboardList, Copy } from 'lucide-react';
import { mealKind, type Delivery } from '../delivery';
import { planGuard } from '../planFacts';
import { formatDateLabel } from '../utils';
import type { HomeMeal } from '../types';

type Ingredient = HomeMeal['ingredients'][number];
type Props = {result:Delivery; today:string; day?:string};

export function homeIngredients({result, today, day}:Props) {
  const slots = new Set<string>();
  const totals = new Map<string, Ingredient>();
  const dates = new Set<string>();
  if (!result.nutrition || (result.safetyFirst && !planGuard(result).mealsOnly) || !Array.isArray(result.preparation)) return null;
  for (const row of result.preparation) {
    if (!row || typeof row.date !== 'string') return null;
    if (row.date < today || (day && row.date !== day)) continue;
    const visible = result.nutrition.daily_plans[row.date]?.meals?.[row.meal_index];
    const slot = row.date + '/' + row.meal_index;
    // 仅使用服务端复算后的结构化明细，不从回复、菜品文字或未发布候选猜测重量。
    if (!visible || mealKind(visible) !== 'catalog' || (visible.scene && visible.scene !== 'home') ||
        (visible.meal_slot && visible.meal_slot !== row.meal_slot) ||
        !Array.isArray(row.ingredients) || !row.ingredients.length || slots.has(slot)) return null;
    slots.add(slot);
    dates.add(row.date);
    for (const part of row.ingredients) {
      if (!part?.food_id || !part.name || !part.basis || !Number.isFinite(part.grams) || part.grams <= 0) return null;
      const prev = totals.get(part.food_id);
      if (prev && (prev.name !== part.name || prev.basis !== part.basis || !!prev.from_stock !== !!part.from_stock)) return null;
      totals.set(part.food_id, {...part, grams:(prev?.grams ?? 0) + part.grams});
    }
  }
  return totals.size ? {items:[...totals.values()], meals:slots.size, dates:[...dates].sort()} : null;
}

const grams = (value:number) => value < 0.01 ? '不足 0.01 克' : Number(value.toFixed(2))+' 克';

export function PrepList(props:Props) {
  const {message} = AntdApp.useApp();
  const [ready,setReady] = useState(new Set<string>());
  const data = homeIngredients(props);
  if (!data) return null;
  const {items,meals,dates} = data;
  const scope = props.day ? formatDateLabel(props.day) : dates.length+' 天';
  const inKitchen = items.filter(item => item.from_stock);
  const remaining = items.filter(item => !item.from_stock && !ready.has(item.food_id));
  const copy = async () => {
    const lines = ['居家备餐 · '+dates.join('、'), '只计已核对的居家餐，按可食部分估算。'];
    for (const item of remaining) lines.push(item.name+' '+grams(item.grams)+' · '+item.basis);
    try {
      await navigator.clipboard.writeText(lines.join('\n'));
      message.success('已复制待准备的 '+remaining.length+' 项食材');
    } catch { message.warning('未能访问剪贴板，可选中文字手动复制。'); }
  };
  return <details className="prep-list">
    <summary><ClipboardList size={15}/>备餐清单 <small>{scope} · {meals} 顿居家餐</small><ChevronDown size={13}/></summary>
    <p>按可食部分估算，不含食堂、外卖和外食。勾选仅保留在当前视图。</p>
    {inKitchen.length > 0 && <p>家中已有 · {inKitchen.map(i=>i.name+' '+grams(i.grams)).join('、')}。按这次用量估算，未列入待备项。</p>}
    {items.filter(item=>!item.from_stock).map(item => <Checkbox key={item.food_id} checked={ready.has(item.food_id)}
      onChange={event => {
        const next = new Set(ready);
        if (event.target.checked) next.add(item.food_id); else next.delete(item.food_id);
        setReady(next);
      }}>
      <b>{item.name}</b> {grams(item.grams)}<small>{item.basis}</small>
    </Checkbox>)}
    <div>
      <span role="status">{remaining.length ? '还需准备 '+remaining.length+' 项' :
        inKitchen.length===items.length ? '按现有食材够用，不用另买' : '全部已备好'}</span>
      {ready.size > 0 && <button onClick={() => setReady(new Set())}>重置勾选</button>}
      {!!remaining.length && <button onClick={copy}><Copy size={13}/>复制待备项</button>}
    </div>
  </details>;
}
