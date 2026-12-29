import type { ChatMessage, GroupCard, GroupThread } from './types';

// 缺了一部分发布字段的快照也不能按旧协议回退到事件原文。
export function hasPublication(card?:GroupCard) {
  return !!card && ('public_text' in card || 'verification' in card || 'pending_check' in card || 'discussion' in card);
}

export function usesPublication(thread?:GroupThread|null) {
  return !!thread && ('protocol' in thread || Object.values(thread.cards).some(hasPublication));
}

export const partialMealNotice='餐食已核对，部分餐时待定';

/** 服务端只允许按成对的状态和核验结果展示。空白是明确的不可展示状态。 */
export function publicText(card?:GroupCard) {
  if (!card || card.blocked || typeof card.public_text!=='string' || !card.public_text.trim() ||
      !['expert','review','tool'].includes(card.source)) return '';
  const pending=Array.isArray(card.meals) && card.meals.some(meal=>meal?.pending===true);
  const allowed=card.status==='opinion' && card.verification==='opinion' ||
    card.status==='published' && (card.verification==='verified' && !pending ||
      card.verification==='timing' && card.role==='nutritionist' && !card.actions?.length && !!card.meals?.length &&
      card.meals.every(meal=>meal?.pending===false && meal.cost==null && !meal.title) ||
      card.verification==='partial' && card.role==='nutritionist' && pending && !card.actions?.length &&
      card.meals?.every(meal=>typeof meal?.pending==='boolean')) ||
    (card.status==='draft' || card.status==='replaced') && card.verification==='draft';
  return allowed ? card.public_text : '';
}

// 只确认可读的专业意见，不能据此恢复安排或把原话当作已核实的事实。
export function publicOpinion(card?:GroupCard) {
  return card?.status==='opinion' && card.source==='expert' && !card.background &&
    !card.actions?.length && !card.meals?.length && !!publicText(card);
}

// 原件可以带候选时刻。待定餐次的回复与引文只保留日期、餐位及状态。
export function referenceMeals(card?:GroupCard) {
  if (card?.verification!=='partial') return card?.meals;
  if (!publicText(card)) return;
  return card.meals?.map(meal=>meal.pending
    ? {...meal,start:'',end:'',title:undefined} : meal);
}

/** 保留用户插话和原始事件顺序。每条发言必须能回到本轮唯一的一张同作者同版本卡片。 */
export function publicRows(rows:ChatMessage[], thread?:GroupThread|null, sid?:string|null):ChatMessage[] {
  if (!thread || !usesPublication(thread)) return rows;
  const counts=new Map<string,number>();
  for (const row of rows) if (row.role==='expert' && row.artifactId)
    counts.set(row.artifactId,(counts.get(row.artifactId) ?? 0)+1);
  const question=rows[0];
  const sameTurn=!!sid && (!question?.turnSessionId || question.turnSessionId===sid) && thread.protocol===2;
  return rows.flatMap(row=>{
    if (row.role!=='expert') return [row];
    const key=row.artifactId, card=key && thread.cards[key];
    if (!sameTurn || !key || !card || counts.get(key)!==1 || row.turnSessionId && row.turnSessionId!==sid ||
        card.role!==row.expertId || card.version!==row.version || !Number.isInteger(card.version) || card.version<1) return [];
    const content=row.superseded && card.status!=='replaced' ? '' : publicText(card);
    return [row.content===content ? row : {...row,content}];
  });
}

// 载入最新快照时只能重新投影本轮。历史轮次可能使用同样的产物名或版本号。
export function publicLastTurn(rows:ChatMessage[],thread:GroupThread|null|undefined,sid:string) {
  if (!usesPublication(thread)) return rows;
  const start=Math.max(0,rows.map(row=>row.role).lastIndexOf('user'));
  return [...rows.slice(0,start),...publicRows(rows.slice(start),thread,sid)];
}
