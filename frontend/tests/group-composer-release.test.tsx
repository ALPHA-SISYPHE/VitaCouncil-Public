// @vitest-environment jsdom
import { useState, type ComponentProps } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Composer } from '../src/components/Composer';
import { emptyProfileDraft } from '../src/utils';

const style = window.getComputedStyle;
const resized = new Map<Element, () => void>();
beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class {
    constructor(private callback:()=>void) {}
    observe(target:Element) { resized.set(target,this.callback); }
    unobserve(target:Element) { resized.delete(target); }
    disconnect() { for (const [target,cb] of resized) if (cb === this.callback) resized.delete(target); }
  });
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
afterEach(() => { cleanup(); resized.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

function open(props:Partial<ComponentProps<typeof Composer>>={}) {
  const send=vi.fn();
  function Page() {
    const [draft,setDraft]=useState('');
    const [reply,setReply]=useState(props.reply);
    return <Composer workMode="team" chatMode="dynamic" selectedExpert="risk_auditor"
      profileDraft={emptyProfileDraft()} onClearTag={vi.fn()} onClearProfile={vi.fn()}
      onOpenProfile={vi.fn()} onChatModeChange={vi.fn()} allowModeSwitch={false}
      value={draft} onChange={setDraft} onSubmit={send} {...props} reply={reply}
      onReplyChange={next=>{ setReply(next); props.onReplyChange?.(next); }}/>;
  }
  render(<Page/>);
  const field=screen.getByRole('textbox') as HTMLTextAreaElement;
  act(()=>field.focus());
  const type=(value:string,isComposing=false)=>fireEvent.input(field,{
    target:{value,selectionStart:value.length,selectionEnd:value.length},
    inputType:isComposing?'insertCompositionText':'insertText',isComposing,
  });
  const enter=(extra:KeyboardEventInit={})=>fireEvent.keyDown(field,{key:'Enter',code:'Enter',...extra});
  const release=()=>fireEvent.keyUp(field,{key:'Enter',code:'Enter'});
  const submit=screen.getByRole('button',{name:'发送'}) as HTMLButtonElement;
  return {field,send,type,enter,release,submit};
}

it.each([{},{workMode:'expert' as const},{chatMode:'round_robin' as const}])(
  '拼音预编辑时点发送和回车都不提交，先上屏再结束后可明确发送 %j',props=>{
    const {field,send,type,enter,release,submit}=open(props);
    type('晚饭吃');
    fireEvent.compositionStart(field);
    fireEvent.compositionUpdate(field,{data:'shenme'});
    type('晚饭吃shenme',true);
    fireEvent.click(submit);
    expect(send).not.toHaveBeenCalled();
    expect(submit.disabled).toBe(true);
    expect(enter({isComposing:true,keyCode:229})).toBe(true);
    type('晚饭吃什么',true);
    fireEvent.compositionEnd(field,{data:'什么'});
    release();
    expect(send).not.toHaveBeenCalled();
    expect(submit.disabled).toBe(false);
    enter();
    expect(send.mock.calls).toEqual([['晚饭吃什么']]);
  });

it('先结束组合再上屏，选人后按住同一个回车不发送，松手后可再次确认',()=>{
  const {field,send,type,enter,release}=open();
  type('晚饭前，＠');
  fireEvent.compositionStart(field);
  type('晚饭前，＠xing',true);
  fireEvent.compositionEnd(field,{data:'行'});
  type('晚饭前，＠行');
  enter({keyCode:229});
  release();
  expect(field.value).toBe('晚饭前，＠行');
  enter();
  expect(field.value).toBe('晚饭前，@行动教练 ');
  enter({repeat:true});
  enter({repeat:true});
  expect(send).not.toHaveBeenCalled();
  release();
  enter();
  release();
  expect(send.mock.calls).toEqual([['晚饭前，@行动教练 ']]);
});

it.each(['晚餐几点', '晚餐几点，＠营'])('同一轮上屏的末尾才收到普通回车，不提交或代选，松开后可确认 %s',text=>{
  const {field,send,type,enter,release}=open();
  fireEvent.compositionStart(field);
  type(text,true);
  fireEvent.compositionEnd(field,{data:text});
  enter({keyCode:13,isComposing:false});
  expect(field.value).toBe(text);
  expect(send).not.toHaveBeenCalled();
  release();
  enter();
  if (text.endsWith('营')) {
    expect(field.value).toBe('晚餐几点，@营养师 ');
    expect(send).not.toHaveBeenCalled();
  } else expect(send.mock.calls).toEqual([[text]]);
});

it('点按输入法选词没有 keyup 时，下一轮主动回车也能提交',async()=>{
  const {field,send,type,enter}=open();
  fireEvent.compositionStart(field);
  type('今晚呢',true);
  fireEvent.compositionEnd(field,{data:'呢'});
  await new Promise(resolve=>window.setTimeout(resolve,0));
  enter();
  expect(send.mock.calls).toEqual([['今晚呢']]);
});

it('迟到的上屏事件不能在失焦后重新打开候选',()=>{
  const {field,send,type}=open();
  fireEvent.compositionStart(field);
  type('请问，@ying',true);
  act(()=>field.blur());
  fireEvent.compositionEnd(field,{data:'营'});
  type('请问，@营');
  expect(field.value).toBe('请问，@营');
  expect(screen.queryByRole('listbox')).toBeNull();
  expect(send).not.toHaveBeenCalled();
});

it('系统在组字中断时只派发失焦，重新聚焦后仍可点名并确认正文',()=>{
  const {field,send,type,enter,release}=open();
  fireEvent.compositionStart(field);
  type('fan',true);
  act(()=>field.blur());
  act(()=>field.focus());
  type('饭后呢，@营');
  expect(screen.queryAllByRole('option')).toHaveLength(1);
  enter();
  release();
  expect(field.value).toBe('饭后呢，@营养师 ');
  enter();
  expect(send.mock.calls).toEqual([['饭后呢，@营养师 ']]);
});

it('选区已变化但 select 通知尚未到达时，点击旧候选不应改写原文',()=>{
  const {field,send,type}=open();
  type('先问下，@');
  const option=screen.getByRole('option',{name:/行动教练/});
  field.setSelectionRange(0,2);
  fireEvent.mouseDown(option);
  fireEvent.click(option);
  expect(field.value).toBe('先问下，@');
  expect([field.selectionStart,field.selectionEnd]).toEqual([0,2]);
  expect(screen.queryByRole('listbox')).toBeNull();
  expect(send).not.toHaveBeenCalled();
});

it('可视区稳定、输入框自身增高时也重算候选方向，收起后不继续观察',()=>{
  const {field,type}=open();
  const viewport=Object.assign(new EventTarget(),{offsetTop:40,height:600});
  vi.stubGlobal('visualViewport',viewport);
  const box=field.closest('.composer')!;
  const rect=vi.spyOn(box,'getBoundingClientRect').mockReturnValue(new DOMRect(10,205,700,110));
  vi.spyOn(HTMLElement.prototype,'offsetHeight','get').mockImplementation(function(this:HTMLElement) {
    return this.getAttribute('role')==='listbox' ? 148 : 0;
  });
  type('@');
  const menu=screen.getByRole('listbox');
  expect(menu.hasAttribute('data-below')).toBe(false);
  rect.mockReturnValue(new DOMRect(10,112,700,195));
  act(()=>resized.get(box)?.());
  expect(menu.hasAttribute('data-below')).toBe(true);
  fireEvent.keyDown(field,{key:'Escape'});
  expect(resized.has(box)).toBe(false);
});

it('宽屏软键盘仅压缩可见视口时改成一行，收起键盘后恢复原布局',()=>{
  const {field,type}=open();
  const viewport=Object.assign(new EventTarget(),{offsetTop:30,height:700});
  vi.stubGlobal('visualViewport',viewport);
  vi.spyOn(field.closest('.composer')!,'getBoundingClientRect').mockReturnValue(new DOMRect(10,118,700,195));
  type('@');
  const list=screen.getByRole('listbox');
  expect(list.hasAttribute('data-compact')).toBe(false);
  viewport.height=330;
  act(()=>{ viewport.dispatchEvent(new Event('resize')); });
  expect(list.hasAttribute('data-compact')).toBe(true);
  expect(list.hasAttribute('data-below')).toBe(false);
  expect(screen.queryAllByRole('option')).toHaveLength(3);
  viewport.height=700;
  act(()=>{ viewport.dispatchEvent(new Event('resize')); });
  expect(list.hasAttribute('data-compact')).toBe(false);
});

it('指定餐位后用输入法点名、软键盘删除、重新点名并取消引用，正文仅确认一次',()=>{
  const change=vi.fn();
  const target={kind:'expert' as const,session_id:'test-turn',artifact_id:'test-menu',version:3};
  const dinner={slot:'dinner' as const,title:'晚餐',start:'18:00',end:'18:30',pending:false};
  const {field,type,send,submit}=open({reply:{author:'营养师',status:'published',excerpt:'两天餐单',target,
    meals:[{...dinner,date:'2026-12-29'},{...dinner,date:'2026-12-30'}]},onReplyChange:change});
  type('这餐之后呢，');
  const picker=screen.getByRole('combobox',{name:'指定餐次'});
  fireEvent.pointerDown(picker,{pointerType:'touch'});
  act(()=>picker.focus());
  fireEvent.change(picker,{target:{value:'2026-12-30/dinner'}});
  expect(document.activeElement).toBe(field);
  expect(change.mock.calls[0][0].target).toEqual({...target,meal_date:'2026-12-30',meal_slot:'dinner'});
  type('这餐之后呢，＠');
  fireEvent.compositionStart(field);
  type('这餐之后呢，＠xing',true);
  type('这餐之后呢，＠行',true);
  fireEvent.compositionEnd(field,{data:'行'});
  const touch=(button:HTMLElement)=>{
    fireEvent.pointerDown(button,{pointerType:'touch'});
    fireEvent.pointerUp(button,{pointerType:'touch'});
    fireEvent.mouseDown(button);
    fireEvent.mouseUp(button);
    fireEvent.click(button);
  };
  touch(screen.getByRole('option',{name:/行动教练/}));
  expect(field.value).toBe('这餐之后呢，@行动教练 ');
  fireEvent(field,new InputEvent('beforeinput',{bubbles:true,cancelable:true,inputType:'deleteContentBackward'}));
  expect(field.value).toBe('这餐之后呢，');
  touch(screen.getByRole('button',{name:'点名专家'}));
  touch(screen.getByRole('option',{name:/营养师/}));
  expect(change).toHaveBeenCalledTimes(1);
  touch(screen.getByRole('button',{name:'取消引用'}));
  expect(change).toHaveBeenLastCalledWith(undefined);
  expect(screen.queryByRole('group',{name:'引用预览'})).toBeNull();
  expect(field.value).toBe('这餐之后呢，@营养师 ');
  expect(send).not.toHaveBeenCalled();
  touch(submit);
  expect(send.mock.calls).toEqual([['这餐之后呢，@营养师 ']]);
});
