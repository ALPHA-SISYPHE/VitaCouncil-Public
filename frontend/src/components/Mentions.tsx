import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type FormEvent } from 'react';
import { AtSign } from 'lucide-react';
import { getExpertMeta } from '../constants';
import type { ExpertId } from '../types';
import { hasQuestion, insertMention, mentionNames, mentionSearch, removeMention, suggestionName, type MentionSearch } from '../mentions';
import './Mentions.css';

export function useMentions(enabled:boolean, disabled:boolean, value:string, onChange:(value:string)=>void) {
  const root = useRef<HTMLDivElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  const field = () => root.current?.querySelector<HTMLTextAreaElement>('.vc-sender textarea');
  const listId = useId();
  const [search, setSearch] = useState<(MentionSearch & {selectionEnd:number}) | null>(null);
  const [active, setActive] = useState(0);
  const composing = useRef(false);
  const endOfComposition = useRef<number | undefined>(undefined);
  const [preediting,setPreediting] = useState(false);
  const pendingCaret = useRef<number | null>(null);
  const current = enabled && !disabled && search?.text === value ? search : null;
  const selected = current?.options[active];
  const dismiss = () => setSearch(null);

  function clearEnd() {
    if (endOfComposition.current === undefined) return;
    window.clearTimeout(endOfComposition.current);
    endOfComposition.current = undefined;
  }

  useLayoutEffect(()=>clearEnd,[]);

  function composition(inProgress:boolean) {
    // 原生 beforeinput 需要即时读取，发送按钮也要随组字状态更新。
    clearEnd();
    composing.current = inProgress;
    setPreediting(inProgress);
  }

  function suggest(input:HTMLTextAreaElement, byButton=false) {
    // Sender 的 onChange 可能传入克隆的输入框。焦点以页面中的真实元素为准。
    if (!enabled || disabled || composing.current || field() !== document.activeElement) return;
    const next = input.selectionStart === input.selectionEnd || byButton
      ? mentionSearch(input.value, input.selectionStart, byButton) : null;
    setSearch(next && {...next,selectionEnd:input.selectionEnd});
    setActive(0);
  }

  function replace(next:{text:string; caret:number}) {
    pendingCaret.current = next.caret;
    dismiss();
    onChange(next.text);
    field()?.focus();
  }

  function matches(input:HTMLTextAreaElement) {
    return current && input.value === current.text && input.selectionStart === current.end &&
      input.selectionEnd === current.selectionEnd;
  }

  function choose(expert:ExpertId) {
    const input = field();
    // 光标可能已经移动，而浏览器尚未派发 select。
    if (!current || composing.current || !input || !matches(input)) return dismiss();
    replace(insertMention(current, expert));
  }

  useLayoutEffect(() => {
    const anchor = root.current;
    const menu = popup.current;
    if (!anchor || !menu) return;
    // 首页可滚动，手机软键盘还会改变可见视口。候选始终跟着输入框移动。
    const view = window.visualViewport;
    const home = anchor.closest('.welcome');
    const position = () => {
      const rect = anchor.getBoundingClientRect();
      const top = view?.offsetTop ?? 0;
      const height = view?.height ?? window.innerHeight;
      const bounds = home?.getBoundingClientRect();
      const above = rect.top - Math.max(top, bounds?.top ?? top);
      const below = Math.min(top + height, bounds?.bottom ?? Infinity) - rect.bottom;
      // 软键盘可只改变 visualViewport，媒体查询仍然命中桌面布局。先切到一行，再测实际高度。
      menu.toggleAttribute('data-compact',height <= 540 || (view?.width ?? window.innerWidth) <= 600);
      menu.toggleAttribute('data-below',above < menu.offsetHeight + 6 && below > above);
    };
    position();
    const size = new ResizeObserver(position);
    size.observe(anchor);
    const events = new AbortController();
    for (const node of [view,home,window]) {
      node?.addEventListener('scroll',position,{passive:true,signal:events.signal});
      node?.addEventListener('resize',position,{signal:events.signal});
    }
    return () => { size.disconnect(); events.abort(); };
  },[current?.options.length]);

  useLayoutEffect(() => {
    const input = field();
    if (!input) return;
    // 等受控输入框完成更新再恢复光标，保留点名右侧的原文。
    if (pendingCaret.current != null) {
      input.setSelectionRange(pendingCaret.current,pendingCaret.current);
      pendingCaret.current = null;
    }
    if (search && !current) dismiss();
    // Sender 会把 aria 属性同时传给外层容器，仅在真实输入框上关联候选列表。
    if (!selected) return;
    input.setAttribute('aria-controls',listId);
    input.setAttribute('aria-activedescendant',listId+'-'+selected);
    input.setAttribute('aria-autocomplete','list');
    return () => {
      for (const attr of ['aria-controls','aria-activedescendant','aria-autocomplete']) input.removeAttribute(attr);
    };
  },[search,current,selected,listId,value]);

  useLayoutEffect(() => {
    const input = field();
    if (!enabled || disabled || !input) return;
    // 部分软键盘只发 beforeinput。只拦截可取消的单步删除，组合输入完全交给系统。
    const beforeInput = (event:InputEvent) => {
      if (!event.cancelable || composing.current || event.isComposing || input.selectionStart !== input.selectionEnd) return;
      const key = event.inputType === 'deleteContentBackward' ? 'Backspace'
        : event.inputType === 'deleteContentForward' ? 'Delete' : null;
      const next = key && removeMention(input.value,input.selectionStart,key);
      if (next) {
        event.preventDefault();
        replace(next);
      }
    };
    input.addEventListener('beforeinput',beforeInput);
    return () => input.removeEventListener('beforeinput',beforeInput);
  },[enabled,disabled,onChange]);

  function keyDown(event:KeyboardEvent, submit:(text:string)=>void):false | void {
    const ending = endOfComposition.current !== undefined;
    clearEnd();
    if (event.defaultPrevented || composing.current || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return false;
    const input = event.target;
    if (!(input instanceof HTMLTextAreaElement) || disabled) return false;
    if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    const key = event.key;
    if (key === 'Enter') {
      // 组字期间失焦不一定有 compositionend。由这里统一判断，避免 Sender 残留的组字标记吞掉下一次确认。
      event.preventDefault();
      if (!ending && !event.repeat && input.value === value) {
        if (selected) choose(selected);
        else submit(value);
      }
      return false;
    }
    if (!enabled) return;
    if (current && selected && ['ArrowDown','ArrowUp','Escape'].includes(key)) {
      event.preventDefault();
      if (key === 'Escape') dismiss();
      else {
        const count = current.options.length;
        setActive((active + (key === 'ArrowDown' ? 1 : -1) + count) % count);
      }
      return false;
    }
    if ((key === 'Backspace' || key === 'Delete') && input.selectionStart === input.selectionEnd) {
      const next = removeMention(input.value,input.selectionStart,key);
      if (next) {
        event.preventDefault();
        replace(next);
        return false;
      }
    }
  }

  const toggle = () => {
    const input = field();
    if (!input || composing.current) return;
    input.focus();
    if (current) dismiss();
    else suggest(input,true);
  };

  function select(event:FormEvent) {
    const input = event.target;
    if (current && input instanceof HTMLTextAreaElement && !matches(input)) dismiss();
  }

  return {
    canSend: !preediting && (!enabled ? !!value.trim() : hasQuestion(value) && !current),
    keyDown,
    root: {
      ref:root,
      onSelect:select,
      onCompositionStart: (event:FormEvent) => {
        if (event.target !== field()) return;
        composition(true);
        dismiss();
      },
      onCompositionEnd: (event:FormEvent) => {
        if (event.target !== field() || !(event.target instanceof HTMLTextAreaElement)) return;
        if (!composing.current) return;
        composition(false);
        // 部分输入法把普通回车排在 compositionend 后。只保护同一轮事件，松键即可继续确认。
        endOfComposition.current = window.setTimeout(clearEnd,0);
        suggest(event.target);
      },
    },
    sender: {
      onKeyUp:clearEnd,
      onChange:(text:string, event?:{target:EventTarget}) => {
        onChange(text);
        if (event?.target instanceof HTMLTextAreaElement) suggest(event.target);
      },
      onBlur:() => { composition(false); dismiss(); },
    },
    button: enabled && <button type="button" className="mention-trigger" aria-label="点名专家"
      title="点名专家" disabled={disabled} onMouseDown={e=>e.preventDefault()} onClick={toggle}
      aria-haspopup="listbox" aria-expanded={!!current} aria-controls={current ? listId : undefined}>
      <AtSign size={17} aria-hidden/><span>点名</span>
    </button>,
    menu: current && <div role="listbox" id={listId} ref={popup} aria-label="群内点名" className="mention-options"
      onMouseDown={e=>e.preventDefault()}>
      {current.options.map(id=>{
        const expert = getExpertMeta(id);
        const name = suggestionName(current,id);
        return <button type="button" role="option" key={id} id={listId+'-'+id} tabIndex={-1}
            aria-selected={selected===id} onClick={()=>choose(id)}>
          <i style={{color:expert.color,background:expert.softColor}}><expert.Icon size={17}/></i>
          <span>{name}</span><small>{name===mentionNames[id] ? expert.role : mentionNames[id]}</small>
        </button>;
      })}
    </div>,
  };
}
