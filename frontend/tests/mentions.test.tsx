// @vitest-environment jsdom
import { useState, type ComponentProps } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Composer } from '../src/components/Composer';
import { emptyProfileDraft } from '../src/utils';
import { mentionParts } from '../src/mentions';

const style = window.getComputedStyle;
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('matchMedia', (media:string) => ({
    media, matches:false, addListener:vi.fn(), removeListener:vi.fn(),
    addEventListener:vi.fn(), removeEventListener:vi.fn(),
  }));
  vi.stubGlobal('getComputedStyle', (element: Element) => {
    const result = style.call(window,element);
    if (element instanceof HTMLTextAreaElement) {
      for (const k of ['padding-top','padding-bottom','border-top-width','border-bottom-width']) {
        if (!Number.isFinite(parseFloat(result.getPropertyValue(k)))) result.setProperty(k,'0px');
      }
    }
    return result;
  });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

const field = () => screen.getByRole('textbox') as HTMLTextAreaElement;
const choices = () => screen.queryAllByRole('option');
const button = () => screen.getByRole('button',{name:'点名专家'});
const type = (value:string, caret=value.length) =>
  fireEvent.change(field(), {target:{value,selectionStart:caret,selectionEnd:caret}});
const press = (key:string, extra:KeyboardEventInit={}) =>
  fireEvent.keyDown(field(), {key,code:key,...extra});
function show(overrides:Partial<ComponentProps<typeof Composer>>={}) {
  const send = vi.fn();
  function Page() {
    const [text,set] = useState('');
    return <Composer workMode="team" chatMode="dynamic" selectedExpert="risk_auditor"
      profileDraft={emptyProfileDraft()} onClearTag={vi.fn()} onClearProfile={vi.fn()}
      onOpenProfile={vi.fn()} onChatModeChange={vi.fn()} value={text} onChange={set}
      onSubmit={send} {...overrides}/>;
  }
  render(<Page/>);
  act(()=>field().focus());
  return send;
}

it('空查询默认健康顾问，明确输入旧称时保留风控专家',()=>{
  show();
  type('@');
  expect(choices()).toHaveLength(3);
  expect(choices()[0].querySelector('span')?.textContent).toBe('健康顾问');
  press('Enter');
  expect(field().value).toBe('@健康顾问 ');
  type('@风控');
  press('Enter');
  expect(field().value).toBe('@风控专家 ');
});

it('健康顾问与风控专家点名同一人，半全角原文照发，候选不增加第四个人',()=>{
  const send=show();
  type('@');
  expect(choices()).toHaveLength(3);
  type('＠健康');
  expect(choices()).toHaveLength(1);
  expect(choices()[0].textContent).toContain('风控专家');
  press('Enter');
  expect(field().value).toBe('@健康顾问 ');
  type('＠健康顾问');
  expect(choices()).toHaveLength(0);
  press('Enter');
  expect(send).not.toHaveBeenCalled();
  type('@健康顾问 能解释一下吗？');
  press('Enter');
  expect(send.mock.calls).toEqual([['@健康顾问 能解释一下吗？']]);
  expect(mentionParts('＠健康顾问，@风控专家 a@健康顾问.org “@健康顾问”').filter(p=>p.expert))
    .toEqual([{expert:'risk_auditor',text:'＠健康顾问'},{expert:'risk_auditor',text:'@风控专家'}]);
});

it('原样切分半全角和重复点名，保留换行和普通标点，忽略邮箱、引号、代码与未知成员', () => {
  const text='@营养师晚饭，＠行动教练 冲突吗？\n @营养师，@风控专家\nuser@营养师.com “@风控专家” @行动教练_2 @他';
  const parts=mentionParts(text);
  expect(parts.map(s=>s.text).join('')).toBe(text);
  expect(parts.filter(s=>s.expert)).toEqual([
    {text:'@营养师',expert:'nutritionist'}, {text:'＠行动教练',expert:'fitness_schedule'},
    {text:'@营养师',expert:'nutritionist'}, {text:'@风控专家',expert:'risk_auditor'},
  ]);
});

it.each([true,false])('欢迎页或聊天页内按键选人只改写草稿，第二次确认才发送正文。首页 %s',home=>{
  const send=show({allowModeSwitch:home});
  type('@');
  expect(choices()).toHaveLength(3);
  expect(field().getAttribute('aria-controls')).toBe(screen.getByRole('listbox').id);
  expect(press('ArrowDown')).toBe(false);
  expect(choices()[1].getAttribute('aria-selected')).toBe('true');
  expect(field().getAttribute('aria-activedescendant')).toBe(choices()[1].id);
  expect(press('Enter')).toBe(false);
  expect(field().value).toBe('@营养师 ');
  expect(choices()).toHaveLength(0);
  expect(field().hasAttribute('aria-activedescendant')).toBe(false);
  expect(field().selectionStart).toBe(field().value.length);
  press('Enter');
  expect((screen.getByRole('button',{name:'发送'}) as HTMLButtonElement).disabled).toBe(true);
  type('@营养师 ，@风控专家？');
  press('Enter');
  expect(send).not.toHaveBeenCalled();
  type('@营养师 午餐吃什么？');
  expect(press('Enter',{shiftKey:true})).toBe(true);
  press('Enter');
  expect(send.mock.calls).toEqual([['@营养师 午餐吃什么？']]);
});

it('点名按钮可取消，按光标在原内容中插入，不覆盖右侧草稿',()=>{
  const send=show();
  type('请问晚饭',2);
  fireEvent.click(button());
  expect(choices()).toHaveLength(3);
  press('Escape');
  expect(choices()).toHaveLength(0);
  expect(field().value).toBe('请问晚饭');
  fireEvent.click(button());
  fireEvent.click(screen.getByRole('option',{name:/行动教练/}));
  expect(field().value).toBe('请问 @行动教练 晚饭');
  expect(field().selectionStart).toBe('请问 @行动教练 '.length);
  expect(document.activeElement).toBe(field());
  expect(send).not.toHaveBeenCalled();
});

it('候选支持全角和中文输入法，组字中的回车和 229 不选人也不发送',()=>{
  const send=show();
  type('还想问，＠');
  fireEvent.compositionStart(field());
  type('还想问，＠行');
  expect(choices()).toHaveLength(0);
  press('Enter',{isComposing:true});
  fireEvent.compositionEnd(field());
  expect(choices()).toHaveLength(1);
  press('Enter',{keyCode:229});
  expect(field().value).toBe('还想问，＠行');
  press('Enter');
  expect(field().value).toBe('还想问，@行动教练 ');
  expect(send).not.toHaveBeenCalled();
});

it('退格或删除完整点名只移除该成员，已有选区和普通编辑交给文本框',()=>{
  const send=show();
  type('@营养师 请看看');
  act(()=>field().setSelectionRange(0,2));
  expect(press('Backspace')).toBe(true);
  act(()=>field().setSelectionRange(0,0));
  expect(press('Delete')).toBe(false);
  expect(field().value).toBe('请看看');
  type('@风控专家 @营养师 ');
  expect(press('Backspace')).toBe(false);
  expect(field().value).toBe('@风控专家 ');
  type('@风控专家 我想改一下');
  expect(press('Backspace')).toBe(true);
  expect(send).not.toHaveBeenCalled();
});

it('点名按钮可替换光标所在的姓名，前后正文保持完整',()=>{
  const send=show();
  type('问下 @行动教练 这顿可以么？',6);
  fireEvent.click(button());
  fireEvent.click(screen.getByRole('option',{name:/营养师/}));
  expect(field().value).toBe('问下 @营养师 这顿可以么？');
  expect(send).not.toHaveBeenCalled();
});

it('手机软键盘未派发按键时可直接退格，组字时不截获删除',()=>{
  const send=show();
  type('先问下 @营养师 ');
  const erase = () => fireEvent(field(),new InputEvent('beforeinput',{
    bubbles:true,cancelable:true,inputType:'deleteContentBackward',
  }));
  fireEvent.compositionStart(field());
  expect(erase()).toBe(true);
  fireEvent.compositionEnd(field());
  expect(erase()).toBe(false);
  expect(field().value).toBe('先问下 ');
  expect(send).not.toHaveBeenCalled();
});

it('按键选人后点击发送只提交一次，保留点名、正文和光标后的换行',()=>{
  const send=show();
  type('请问：@\n需要提前吗？',4);
  press('ArrowUp');
  press('Enter');
  fireEvent.click(screen.getByRole('button',{name:'发送'}));
  expect(send.mock.calls).toEqual([['请问：@行动教练 \n需要提前吗？']]);
});

it('移动光标、收起和失焦不会把旧候选插进其他位置',()=>{
  const send=show();
  type('早餐，@');
  press('Escape');
  expect(field().value).toBe('早餐，@');
  expect(choices()).toHaveLength(0);
  type('早餐，@营');
  expect(choices()).toHaveLength(1);
  fireEvent.select(field(),{target:{selectionStart:0,selectionEnd:0}});
  expect(choices()).toHaveLength(0);
  type('@风');
  expect(choices()).toHaveLength(1);
  fireEvent.blur(field());
  expect(choices()).toHaveLength(0);
  expect(send).not.toHaveBeenCalled();
});

it('输入框上方空间不足时在下方展开，软键盘挤压下方后回到上方',()=>{
  show();
  const box=field().closest('.composer')!;
  const view= new EventTarget() as EventTarget & {offsetTop:number; height:number};
  view.offsetTop=0;
  view.height=600;
  vi.stubGlobal('visualViewport',view);
  const position=vi.spyOn(box,'getBoundingClientRect').mockReturnValue(new DOMRect(12,0,340,132));
  type('@');
  const list=screen.getByRole('listbox');
  expect(list.hasAttribute('data-below')).toBe(true);
  view.height=350;
  position.mockReturnValue(new DOMRect(12,215,340,132));
  act(()=>{ view.dispatchEvent(new Event('resize')); });
  expect(list.hasAttribute('data-below')).toBe(false);
});

it.each(['我的地址是 me@', '今晚 @同学', '我说的是“@营养师”', '@行动教练运动怎么排'])(
  '原文发送不受候选劫持，%s', text=>{
    const send=show();
    type(text);
    expect(choices()).toHaveLength(0);
    press('Enter');
    expect(send.mock.calls).toEqual([[text]]);
  });

it.each([{workMode:'expert' as const},{chatMode:'round_robin' as const},{disableMentions:true}])(
  '单聊、轮询和显式关闭均保持原有文字输入 %j',props=>{
    const send=show(props);
    expect(screen.queryByRole('button',{name:'点名专家'})).toBeNull();
    type('@');
    expect(choices()).toHaveLength(0);
    type('@营养师 可以问吗');
    press('Enter');
    expect(send.mock.calls).toEqual([['@营养师 可以问吗']]);
  });
