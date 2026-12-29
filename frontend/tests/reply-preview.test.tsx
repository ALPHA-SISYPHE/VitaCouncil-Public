// @vitest-environment jsdom
import { useState } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Composer } from '../src/components/Composer';
import { draftReference, referenceOf } from '../src/group';
import type { GroupDraft, GroupMeal } from '../src/types';
import { emptyProfileDraft } from '../src/utils';

const style = window.getComputedStyle;
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('matchMedia', (media:string) => ({
    media, matches:false, addListener:vi.fn(), removeListener:vi.fn(),
    addEventListener:vi.fn(), removeEventListener:vi.fn(),
  }));
  vi.stubGlobal('getComputedStyle', (element:Element) => {
    const result = style.call(window,element);
    if (element instanceof HTMLTextAreaElement) {
      for (const k of ['padding-top','padding-bottom','border-top-width','border-bottom-width']) {
        if (!Number.isFinite(parseFloat(result.getPropertyValue(k)))) result.setProperty(k,'0px');
      }
    }
    return result;
  });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const tue:GroupMeal={date:'2026-12-29',slot:'dinner',start:'18:10',end:'18:40',title:'牛肉面',pending:false};
const wed:GroupMeal={...tue,date:'2026-12-30',title:'蔬菜饭'};
const card:GroupDraft={
  author:'营养师',status:'published',excerpt:'已按组会时间调整两天的晚餐。',meals:[tue,wed],
  target:{kind:'expert',session_id:'turn1',artifact_id:'meal-set',version:3},
};
const box=()=>screen.getByRole('textbox') as HTMLTextAreaElement;
const preview=()=>screen.getByRole('group',{name:'引用预览'});
const picker=()=>screen.getByRole('combobox',{name:'指定餐次'}) as HTMLSelectElement;
const cancel=()=>screen.getByRole('button',{name:'取消引用'}) as HTMLButtonElement;

it('已复核的原件发送后等待回查，快照以前不宣称已确认，明确撤回的版本永远不能提前恢复',()=>{
  const citation=draftReference({...card,status:'historical',reviewed:true});
  expect(citation.state).toBe('draft');
  expect(citation.reviewed_unchanged).toBeUndefined();
  expect(draftReference({...card,status:'withdrawn',reviewed:true}).state).toBe('withdrawn');
  expect(draftReference({...card,status:'historical'}).state).toBe('historical');
  const reply={...citation,state:'published' as const,reviewed_unchanged:true};
  expect(referenceOf({role:'user',content:'帮我复核',citation} as Parameters<typeof referenceOf>[0],
    {reply} as Parameters<typeof referenceOf>[1])).toBe(reply);
});
const select=(name:RegExp)=>{
  const {value}=within(picker()).getByRole('option',{name}) as HTMLOptionElement;
  fireEvent.change(picker(),{target:{value}});
};
function show(initial:GroupDraft=card,disabled=false,reviewedMeals?:GroupMeal[]) {
  const send=vi.fn(),update=vi.fn();
  function Page() {
    const [text,setText]=useState('再早一点可以吗？');
    const [reply,setReply]=useState<GroupDraft|undefined>(initial);
    return <Composer workMode="team" chatMode="dynamic" selectedExpert="nutritionist" allowModeSwitch={false}
      profileDraft={emptyProfileDraft()} onClearTag={vi.fn()} onClearProfile={vi.fn()}
      onOpenProfile={vi.fn()} onChatModeChange={vi.fn()} value={text} onChange={setText} disabled={disabled}
      reply={reply} reviewedMeals={reviewedMeals} onReplyChange={next=>{update(next); setReply(next);}} onSubmit={send}/>;
  }
  render(<Page/>);
  act(()=>{box().focus(); box().setSelectionRange(1,3);});
  return {send,update};
}

it('多餐不默认第一餐，按日期和餐次精确指定，清除定位时保留来源与草稿',()=>{
  const {send,update}=show();
  expect(preview().textContent).toContain('营养师');
  expect(preview().textContent).not.toContain('第3版');
  expect(preview().querySelector('.reply-author')?.getAttribute('title')).toBe('营养师 · 第3版');
  expect(preview().textContent).toContain(card.excerpt);
  expect(picker().value).toBe('');
  expect(update).not.toHaveBeenCalled();
  act(()=>picker().focus());
  select(/12月30日.*周三晚餐/);
  expect(update).toHaveBeenLastCalledWith({...card,target:{...card.target,meal_date:wed.date,meal_slot:'dinner'}});
  expect(preview().textContent).toContain('蔬菜饭');
  expect(document.activeElement).toBe(box());
  expect([box().selectionStart,box().selectionEnd]).toEqual([1,3]);
  select(/不指定/);
  expect(update.mock.calls.at(-1)?.[0]).toStrictEqual(card);
  expect(box().value).toBe('再早一点可以吗？');
  expect(send).not.toHaveBeenCalled();
});

it('取消引用不清空正文，不吞掉原输入选区',()=>{
  const {send,update}=show();
  act(()=>cancel().focus());
  fireEvent.click(cancel());
  expect(update.mock.calls).toEqual([[undefined]]);
  expect(screen.queryByRole('group',{name:'引用预览'})).toBeNull();
  expect(document.activeElement).toBe(box());
  expect([box().value,box().selectionStart,box().selectionEnd]).toEqual(['再早一点可以吗？',1,3]);
  expect(send).not.toHaveBeenCalled();
});

it('单餐直接显示依据，引用营养师再点名教练不把引文写进正文',()=>{
  const {send,update}=show({...card,meals:[tue]});
  expect(screen.queryByRole('combobox')).toBeNull();
  expect(preview().textContent).toMatch(/12月29日.*周二晚餐.*18:10.*18:40.*牛肉面/);
  fireEvent.change(box(),{target:{value:'@行'}});
  fireEvent.keyDown(box(),{key:'Enter'});
  expect(box().value).toBe('@行动教练 ');
  fireEvent.change(box(),{target:{value:'@行动教练 会影响训练吗？'}});
  fireEvent.keyDown(box(),{key:'Enter'});
  expect(send.mock.calls).toEqual([['@行动教练 会影响训练吗？']]);
  expect(update).not.toHaveBeenCalled();
});

it.each(['held','withdrawn','replaced','draft','historical'] as const)(
  '%s 默认只展示状态和日期餐次，可查原版本，不重放旧建议和时刻',status=>{
    show({...card,status,target:{...card.target,meal_date:tue.date,meal_slot:tue.slot}});
    expect(preview().textContent).toMatch(/营养师.*仅供追问/);
    expect(preview().querySelector('.reply-author')?.getAttribute('title')).toContain('第3版');
    expect(preview().textContent).not.toContain('第3版');
    expect(preview().textContent).toContain('周二晚餐');
    expect(preview().textContent).not.toMatch(/组会|牛肉面|蔬菜饭|18:10|18:40/);
    expect((screen.getByRole('button',{name:'发送'}) as HTMLButtonElement).disabled).toBe(false);
  });

const earlier:GroupDraft={...card,status:'historical',origin:'nutritionist',reviewed:true,
  target:{...card.target,meal_date:tue.date,meal_slot:tue.slot}};
it('复核链上的原餐次要与最新餐单唯一同刻才显示时段，换餐不沿用',()=>{
  const {send}=show(earlier,false,[tue,{...wed,end:'19:00'}]);
  const label=()=>preview().querySelector('.reply-detail')!.textContent;
  expect(label()).toMatch(/周二晚餐.*18:10–18:40.*已复核.*仅供追问/);
  expect(preview().querySelector('.reply-detail .reply-slot')?.textContent).toBe('18:10–18:40');
  expect(label()).not.toContain('牛肉面');
  select(/周三晚餐/);
  expect(label()).not.toMatch(/18:10|19:00/);
  expect(label()).not.toContain('已复核');
  expect(label()).toMatch(/周三晚餐.*历史消息.*仅供追问/);
  expect(send).not.toHaveBeenCalled();
});
it.each(['held','withdrawn','replaced','draft','historical'] as const)('不确定的 %s 原餐次不得因复核提示而复显',status=>{
  show({...earlier,status},false,status==='historical' ? [tue,tue] : [tue]);
  expect(preview().textContent).not.toMatch(/18:10|牛肉面/);
});
it.each([{meals:undefined},{meals:[]},{meals:[{...tue,pending:true}]},{meals:[{...tue,end:'19:30'}]}])(
  '复核餐缺失、待定或时刻变化时不展示旧时段 %#',({meals})=>{
  show(earlier,false,meals);
  expect(preview().textContent).not.toMatch(/18:10|19:30/);
  expect(preview().querySelector('.reply-detail')?.textContent).not.toContain('已复核');
});

it('同一日期和餐别有重复原件，即使最新餐单唯一也不能按时段猜一条',()=>{
  show({...earlier,meals:[tue,{...tue,start:'18:15'}]},false,[tue]);
  expect(preview().querySelector('.reply-detail')?.textContent).toMatch(/餐次已失效/);
  expect(preview().textContent).not.toMatch(/18:10|18:15|已复核/);
  expect((screen.getByRole('button',{name:'发送'}) as HTMLButtonElement).disabled).toBe(true);
});
it('待定餐次只显示定位，不能沿用候选时段',()=>{
  show({...card,meals:[{...tue,pending:true}]});
  expect(preview().textContent).toMatch(/周二晚餐.*待定.*仅供追问/);
  expect(preview().textContent).not.toMatch(/组会|18:10|牛肉面/);
});

it('同餐位有两个候选时不能猜测，原定位失效时可重新选择',()=>{
  const {update}=show({...card,meals:[tue,{...tue,index:2},wed],
    target:{...card.target,meal_date:tue.date,meal_slot:tue.slot}});
  const send=()=>screen.getByRole('button',{name:'发送'}) as HTMLButtonElement;
  expect(preview().textContent).toContain('请重新选择');
  expect(within(picker()).queryByRole('option',{name:/周二晚餐/})).toBeNull();
  expect(send().disabled).toBe(true);
  select(/周三晚餐/);
  expect(update.mock.calls.at(-1)?.[0].target.meal_date).toBe(wed.date);
  expect(send().disabled).toBe(false);
});

it('明确传入的唯一修订餐次会选中该日期，不会按列表位置覆盖',()=>{
  const {update}=show({...card,meals:[tue,{...wed,changed:true}],
    target:{...card.target,meal_date:wed.date,meal_slot:wed.slot}});
  expect(picker().selectedOptions[0].textContent).toContain('周三晚餐');
  expect(within(picker()).getAllByRole('option',{name:/周三晚餐/})).toHaveLength(1);
  expect(update).not.toHaveBeenCalled();
});

it('跨年区分日期，同一天区分餐次，键盘浏览不提前抢走焦点',()=>{
  const lunch:GroupMeal={...wed,date:'2027-01-01',slot:'lunch',start:'12:20',end:'12:45'};
  const {update,send}=show({...card,meals:[tue,lunch,{...wed,date:lunch.date}]});
  act(()=>picker().focus());
  fireEvent.keyDown(picker(),{key:'ArrowDown'});
  select(/2027年1月1日.*周五午餐/);
  expect(document.activeElement).toBe(picker());
  expect(update.mock.calls.at(-1)?.[0].target).toStrictEqual({...card.target,meal_date:lunch.date,meal_slot:'lunch'});
  fireEvent.pointerDown(picker());
  select(/2027年1月1日.*周五晚餐/);
  expect(update.mock.calls.at(-1)?.[0].target).toStrictEqual({...card.target,meal_date:lunch.date,meal_slot:'dinner'});
  expect(document.activeElement).toBe(box());
  expect(send).not.toHaveBeenCalled();
});

it('定位餐次已不存在时回车也不能发送，可以解除餐位保留整条引用',()=>{
  const {send,update}=show({...card,target:{...card.target,meal_date:'2026-12-27',meal_slot:'lunch'}});
  expect(picker().selectedOptions[0].disabled).toBe(true);
  fireEvent.keyDown(box(),{key:'Enter'});
  expect(send).not.toHaveBeenCalled();
  select(/不指定/);
  expect(update.mock.calls.at(-1)?.[0]).toStrictEqual(card);
  fireEvent.keyDown(box(),{key:'Enter'});
  expect(send).toHaveBeenCalledOnce();
});

it('恢复的草稿中原餐位已不存在且没有其他选项时说明如何取消',()=>{
  show({...card,meals:[],target:{...card.target,meal_date:wed.date,meal_slot:wed.slot}});
  expect(preview().textContent).toContain('请取消引用');
  expect(preview().textContent).not.toContain('重新选择');
  expect(screen.queryByRole('combobox')).toBeNull();
  fireEvent.click(cancel());
  expect((screen.getByRole('button',{name:'发送'}) as HTMLButtonElement).disabled).toBe(false);
});

it.each([['summary','VitaCouncil'],['question','我'],['condition','我']] as const)(
  '%s 普通消息展示原文短摘，无假版本或餐位',(kind,author)=>{
    show({target:{session_id:'turn2',kind,...(kind==='condition'?{change_index:0}:{})},
      status:'context',author,excerpt:'这周三需要提前出门。'});
    expect(preview().textContent).toContain(author);
    expect(preview().textContent).toContain('这周三需要提前出门。');
    expect(preview().textContent).not.toMatch(/第\d+版|turn2/);
    expect(screen.queryByRole('combobox')).toBeNull();
  });

it('报告不在引用框内重复展示，禁用态不允许改动指定对象',()=>{
  show({...card,excerpt:'体检报告（已核对）\n· 项目 检测值｜结果 9876'},true);
  expect(preview().textContent).not.toContain('9876');
  expect(cancel().disabled).toBe(true);
  expect(picker().disabled).toBe(true);
});
