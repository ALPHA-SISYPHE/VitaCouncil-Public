// @vitest-environment jsdom
import { type ComponentProps } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import { ChatView } from '../src/components/ChatView';
import Answer from '../src/components/Answer';
import { Notes } from '../src/components/ReviewPanels';
import { delivery } from '../src/delivery';
import { calculationPreview, calculationReading, retryCalculationDraft, distinctOpinion, draftFor, laterState, originKey, referenceCard, shortText } from '../src/group';
import { groupMessages, unpackHistory } from '../src/localHistory';
import { emptyProfileDraft } from '../src/utils';
import type { ChatMessage, DispatchEvent, GroupCard, GroupReference, GroupThread, SessionSnapshot } from '../src/types';

vi.hoisted(()=>{
  if (!('Notification' in window)) Object.defineProperty(window,'Notification',{value:class {}});
});
const styleOf=window.getComputedStyle;
const resize=new Map<Element,()=>void>();
const intoView=vi.fn();
beforeEach(()=>{
  vi.stubGlobal('ResizeObserver',class {
    constructor(readonly notify:()=>void) {}
    observe(node:Element) {if (node.matches('.thread,.chat-scroll')) resize.set(node,this.notify);}
    unobserve(node:Element) {resize.delete(node);}
    disconnect() {for (const [node,notify] of resize) if (notify===this.notify) resize.delete(node);}
  });
  vi.stubGlobal('matchMedia',(media:string)=>({
    media,matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),addListener:vi.fn(),removeListener:vi.fn(),
  }));
  vi.stubGlobal('getComputedStyle',(node:Element)=>{
    const style=styleOf.call(window,node);
    if (node instanceof HTMLTextAreaElement) {
      for (const k of ['padding-top','padding-bottom','border-top-width','border-bottom-width'])
        if (!Number.isFinite(parseFloat(style.getPropertyValue(k)))) style.setProperty(k,'0px');
    }
    return style;
  });
  vi.stubGlobal('fetch',vi.fn(async()=>Response.json({phase:'done'})));
  Object.defineProperty(HTMLElement.prototype,'scrollIntoView',{configurable:true,value:intoView});
});
afterEach(()=>{
  cleanup(); resize.clear(); intoView.mockReset(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  Reflect.deleteProperty(HTMLElement.prototype,'scrollIntoView');
});

const ref:GroupReference={session_id:'demo',kind:'expert',artifact_id:'menu',version:1,
  state:'draft',author:'nutritionist',source:'expert'};
const meal={date:'2099-01-05',slot:'dinner' as const,start:'18:40',end:'19:10',pending:false};
const card:GroupCard={role:'nutritionist',version:1,status:'draft',source:'expert',links:[],
  meals:[meal,{...meal,date:'2099-01-06'}]};
const question:ChatMessage={id:'q',role:'user',createdAt:1,content:'帮我安排接下来两天。'};
const answer:ChatMessage={id:'a',role:'expert',expertId:'nutritionist',version:1,artifactId:'menu',createdAt:2,
  content:'**第一版草稿**\n\n- 早餐\n- 午餐\n- 晚餐\n\n原版安排仅供核对。'};
const change:ChatMessage={id:'c',role:'condition',createdAt:3,changeIndex:0,content:'晚上临时要开会。'};
const plan:NonNullable<SessionSnapshot['final_plan']>={summary_markdown:'最终答复。',reply_source:'team_model',adopted_judgment_ids:[],
  risk_redlines:[],uncertainty_clinic_list:[],quarantine_notes:[],meal_plan:null,exercise_and_schedule:null,
  unresolved_conflicts:[]};
const decision:DispatchEvent={step_index:4,action:'SYNTHESIZE_AND_STOP',timestamp:'',reason:'',
  coordination:{adoption:'cancelled',disposition:'cancel',change:1}};
type Props=ComponentProps<typeof ChatView>;
function view(overrides:Partial<Props>={}) {
  const props:Props={
    title:'离线阅读测试',messages:[question,answer],dispatchLogs:[],status:'running',draft:'',sessionId:'demo',
    pendingClarification:null,workMode:'team',chatMode:'dynamic',selectedExpert:'nutritionist',
    profileDraft:emptyProfileDraft(),starting:false,drawerOpen:false,hasArtifacts:true,showingPrevious:false,
    connectionIssue:null,expired:false,retryAttached:false,onReplyChange:vi.fn(),onRetrySync:vi.fn(),onPauseSync:vi.fn(),
    onSubmit:vi.fn(),onDraftChange:vi.fn(),onOpenProfile:vi.fn(),onClearTag:vi.fn(),onClearProfile:vi.fn(),
    onChatModeChange:vi.fn(),onSkipClarify:vi.fn(),onNew:vi.fn(),onToggleDrawer:vi.fn(),
    onDetachRetry:vi.fn(),onStop:vi.fn(),onSuggestion:vi.fn(),onOpenDrawer:vi.fn(),
    delivery:{...delivery(null,null),thread:{cards:{menu:card}}},...overrides,
  };
  return <ConfigProvider theme={{token:{motion:false}}}><AntdApp><ChatView {...props}/></AntdApp></ConfigProvider>;
}
const done=(thread:GroupThread={cards:{menu:{...card,status:'replaced'}},change_replies:{0:ref}}):Partial<Props>=>({
  status:'completed',messages:[question,answer,change],delivery:{...delivery(null,null),
    plan:structuredClone(plan),thread},
});
const jump=()=>screen.queryByRole('button',{name:'返回最新消息'});
const back=()=>screen.getByRole('button',{name:'返回刚才的位置'});

it('群聊里已经问过的内容只显示一次，回答、自己说、仅咨询与稍后再说分开处理',async()=>{
  const next={question:'午饭通常在哪里吃？',why:'这决定了备菜方式。',options:['带便当','去食堂'],blocking:false,spoken:true};
  const onSubmit=vi.fn(),onSuggestion=vi.fn(),onSkipClarify=vi.fn();
  const props:Partial<Props>={status:'completed',onSubmit,onSuggestion,onSkipClarify,
    messages:[question,{...answer,content:next.question}],
    delivery:{...delivery(null,null),plan:{...plan,next_question:next},thread:{cards:{menu:{...card,status:'opinion'}}}}};
  const {rerender}=render(view(props));
  const click=(name:string)=>fireEvent.click(screen.getByRole('button',{name}));
  expect(screen.getAllByText(next.question)).toHaveLength(1);
  expect(screen.queryByText(next.why)).toBeNull();
  click('我自己说');
  await waitFor(()=>expect(document.activeElement).toBe(screen.getByRole('textbox')));
  expect(onSubmit).not.toHaveBeenCalled();
  click('带便当');
  click('按一般情况参考（不改计划）');
  expect(onSubmit.mock.calls).toEqual([['带便当'],['请先按一般情况给我安全参考，仅作咨询，不要制定、修改或执行计划。']]);
  rerender(view({...props,draft:'周五不一样'}));
  click('去食堂');
  expect(onSuggestion).toHaveBeenCalledWith('去食堂');
  click('稍后再说');
  expect(screen.queryByRole('group',{name:next.question})).toBeNull();
  expect(onSubmit).toHaveBeenCalledTimes(2);
  expect(onSkipClarify).not.toHaveBeenCalled();
});

it('排餐选期与普通追问互斥，急停或旧快照不显示快捷选项，收起不授权排餐',()=>{
  const next={question:'希望安排多久？',why:'先核实天数。',options:['五天'],blocking:false,spoken:true};
  const result={...delivery(null,null),plan:{...plan,next_question:next},choosePeriod:true};
  const onSubmit=vi.fn();
  const show=(overrides:Partial<Props['delivery']>)=>view({status:'completed',onSubmit,delivery:{...result,...overrides}});
  const {rerender}=render(show({safetyFirst:true}));
  const picker=()=>screen.queryByRole('group',{name:'选择排餐周期'});
  expect(picker()).toBeNull();
  rerender(show({choosePeriod:false,snapshotId:'old'}));
  expect(screen.queryByText('五天')).toBeNull();
  const required={...next,blocking:true,spoken:false};
  rerender(show({choosePeriod:false,plan:{...plan,next_question:required}}));
  expect(screen.getByText(next.question)).toBeTruthy();
  expect(screen.getByText(next.why)).toBeTruthy();
  expect(screen.queryByText(/按一般情况参考/)).toBeNull();
  rerender(show({}));
  expect(picker()).toBeTruthy();
  expect(screen.queryByText('五天')).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:'稍后再说'}));
  expect(picker()).toBeNull();
  expect(onSubmit).not.toHaveBeenCalled();
});

function geometry(root:HTMLElement) {
  const box=root.querySelector<HTMLElement>('.chat-scroll')!;
  const thread=box.querySelector<HTMLElement>('.thread')!;
  const layout={height:530,viewport:500,answer:0};
  Object.defineProperties(box,{scrollHeight:{get:()=>layout.height},clientHeight:{get:()=>layout.viewport}});
  const pos=HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype,'getBoundingClientRect').mockImplementation(function(this:HTMLElement){
    return this.matches('.entry-summary') ? {top:layout.answer-box.scrollTop} as DOMRect : pos.call(this);
  });
  return {box,thread,layout,notify:(node:HTMLElement)=>act(()=>resize.get(node)!())};
}

it.each(['~~照原安排执行。~~ 已取消。','~照原安排执行。~ 请等新通知。','今天先~~跑步~~休息。',
  '临时建议 ~执行原计划\n再跑一圈~ 已取消。'])(
  '删除线不能在预览和已发送引用里变成肯定建议 %s',content=>{
    const target={kind:'expert' as const,session_id:'demo',artifact_id:'menu',version:1};
    const opinion:GroupCard={...card,status:'opinion',meals:undefined};
    expect(draftFor({...answer,content},target,opinion).excerpt).toBe('查看原消息');
    const thread={cards:{menu:opinion},change_replies:{0:{...ref,state:'opinion' as const,excerpt:content}}};
    const {container}=render(view({...done(thread),messages:[question,{...answer,content},change]}));
    expect(container.querySelector('.own-quote')?.textContent).toBe('营养师：查看原消息');
    expect(container.querySelector('.group-prose del')).toBeTruthy();
  });

it.each([
  '20~30 分钟，5~10 次。',
  '每次 1.5~2 小时，费用 15 ~ 20 元。',
  '步行 １５~２０ 分钟，在 17:00~17:30 吃晚饭。',
  '第一个区间 10~15 分钟。\n第二个区间 20~25 分钟。',
])('多个数字范围在专家正文、预览与已发引用中保留原字，不误加删除线 %s',content=>{
  const opinion:GroupCard={...card,status:'opinion',meals:undefined};
  const target={kind:'expert' as const,session_id:'demo',artifact_id:'menu',version:1};
  const thread={cards:{menu:opinion},change_replies:{0:{...ref,state:'opinion' as const,excerpt:content}}};
  const {container}=render(view({...done(thread),messages:[question,{...answer,content},change]}));
  const prose=container.querySelector('.group-prose')!;
  expect(prose.querySelector('del')).toBeNull();
  expect(prose.textContent).toBe(content);
  const first=content.split('\n')[0];
  expect(draftFor({...answer,content},target,opinion).excerpt).toBe(first);
  expect(container.querySelector('.own-quote')?.textContent).toBe('营养师：'+first);
});

it('数值范围与真实删除线共存时，正文只划掉作废部分，引用仍回退到原件',()=>{
  const content='~~原来 15~20 分钟~~ 已取消，改为 5~10 分钟，每周 2~3 次。';
  const {container}=render(<Answer content={content}/>);
  expect(Array.from(container.querySelectorAll('del'),d=>d.textContent)).toEqual(['原来 15~20 分钟']);
  expect(shortText(content)).toBe('查看原消息');
});

it.each([
  ['~原安排~ 已撤回。每天 1~2 份，每份 5~10 元。','原安排'],
  ['~建议每天 5~10 次，分 2~3 组。~ 此项取消。','建议每天 5~10 次，分 2~3 组。'],
  ['📝 **2~3 次**，12~17 分钟，~不必休息~这句不再适用。','不必休息'],
])('混合单波浪线、粗体和多个数值范围时，作废内容不能转为有效文字 %s',(content,retired)=>{
  const {container}=render(<Answer content={content}/>);
  expect(Array.from(container.querySelectorAll('del'),d=>d.textContent)).toEqual([retired]);
  expect(shortText(content)).toBe('查看原消息');
});

it('单波浪线标明的旧数字和代码段保持原义',()=>{
  const content='~20 分钟~ 已撤回，示例 `2~3`，`4~5`。';
  const {container}=render(<Answer content={content}/>);
  expect(container.querySelector('del')?.textContent).toBe('20 分钟');
  expect(Array.from(container.querySelectorAll('code'),d=>d.textContent)).toEqual(['2~3','4~5']);
  expect(shortText(content)).toBe('查看原消息');
});

it('引用保留标题里的限定，压为单行的历史表格不带出表头，纯表格原件仍可定位',()=>{
  expect(shortText('### 暂时不要做的动作\n- 跑步')).toBe('暂时不要做的动作');
  expect(shortText('> ## 仅供比较，不是执行计划\n> 周五晚餐提前')).toBe('仅供比较，不是执行计划');
  expect(shortText('这一餐照旧。 | 时间 | 内容 | |---|---| |中午|面条|')).toBe('这一餐照旧。');
  expect(shortText('| 项目 | 内容 |\n|---|---|\n| 备选 | 改期 |')).toBe('查看原消息');
  expect(shortText('晚饭后等 20~30 分钟。')).toBe('晚饭后等 20~30 分钟。');
  expect(shortText('这不是最后的安排。\n\n> **餐单核对记录**\n>\n> - 核算内容')).toBe('这不是最后的安排。');
});

it('同轮意见在重复开场后摘完整专业段，风险、修订、数字限制及真正的否定不得截掉',()=>{
  const shared='下班后先和同事吃晚餐，尽量给大家留出一段从容的相处时间。';
  const advice='这一餐可以怎么搭：\n- 选自己喜欢的两种蔬菜，加一道豆腐。\n- 用一份正餐替代零食，口味以自己喜欢的为准。';
  const text=[shared,'安排是否合适，还要看日常作息，以及能不能长期坚持。',advice,
    '可以根据大家下班的时间商量合适的办法。与同事一起分享喜欢的食物也有助于保持心情舒畅，可以把这次当作起点，跟同事吃完饭再决定下次的安排。'].join('\n\n');
  const food:GroupCard={...card,meals:undefined,status:'opinion'};
  const other:ChatMessage={...answer,id:'other',expertId:'fitness_schedule',artifactId:'other',content:shared};
  const thread={cards:{menu:food,other:{...food,role:'fitness_schedule' as const}}};
  const project=(p:string,change:Partial<ChatMessage>={})=>distinctOpinion({...answer,content:p,...change},food,[question,other],thread,shared);
  expect(project(text)).toBe(advice);
  expect(project(text.replace('搭：\n','搭：\n\n'))).toBe(advice.replace('搭：\n','搭：\n\n'));
  expect(project(text,{revised:true})).toBeUndefined();
  expect(project(text+'\n\n只能在 18:30 后进餐。')).toContain('18:30');
  for(const extra of ['不能继续。','可能有过敏风险。','如有不适，停止运动。','此项待确认。'])
    expect(project(text+'\n\n'+extra)).toBeUndefined();
  for(const extra of ['目前先别跑步。','此时不适合继续。','尚需核实营业时间。','~~照旧执行。~~','到那天再决定，切记别跳过正餐。']){
    const original=text+'\n\n'+extra;
    expect(project(original) ?? original).toContain(extra);
  }
  expect(distinctOpinion({...answer,content:text},food,[question,{...other,version:2}],thread,shared)).toBeUndefined();
});

it('读者停在早先位置，终答和展开增加高度时不需要再次滚动才有最新入口',()=>{
  const {container,rerender}=render(view());
  const {box,thread,layout,notify}=geometry(container);
  // Short statements now keep the complete list in the transcript.
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.querySelector('.group-prose strong')?.textContent).toBe('第一版草稿');
  expect(container.querySelectorAll('.group-prose li')).toHaveLength(3);
  expect(container.querySelector('.group-prose')?.textContent).not.toContain('**');
  expect(jump()).toBeNull();
  layout.height=1400;layout.answer=900;box.scrollTop=15;
  rerender(view(done()));
  expect(jump()).toBeTruthy();
  expect(box.scrollTop).toBe(15);
  layout.height=530;notify(thread);
  expect(jump()).toBeNull();
  layout.viewport=300;notify(box);
  expect(jump()).toBeTruthy();
  expect(box.scrollTop).toBe(15);
  fireEvent.click(jump()!);
  expect(jump()).toBeNull();
  expect(box.scrollTop).toBe(layout.height);
});

it('未手动移动时自动呈现长终答开头，版面变动后仍跟随，用户上滚后停止',()=>{
  const {container,rerender}=render(view());
  const {box,thread,layout,notify}=geometry(container);
  layout.height=2000;layout.answer=730;
  rerender(view(done()));
  expect(box.scrollTop).toBe(714);
  expect(jump()).toBeTruthy();
  layout.answer=795;notify(thread);
  expect(box.scrollTop).toBe(779);
  fireEvent.wheel(box,{deltaY:-150});
  box.scrollTop=620;fireEvent.scroll(box);
  layout.answer=900;notify(thread);
  expect(box.scrollTop).toBe(620);
  fireEvent.wheel(box,{deltaY:900});
  box.scrollTop=1500;fireEvent.scroll(box);
  expect(jump()).toBeNull();
  layout.height=2200;layout.answer=1660;notify(thread);
  expect(box.scrollTop).toBe(1644);
});

it('群聊末尾自动对齐同轮专家的署名或完整风险段落，不挤掉最后的结论',()=>{
  const {container}=render(view({...done({cards:{risk:{role:'risk_auditor',source:'expert',version:1,status:'opinion',links:[]}}}),
    messages:[question,{...answer,expertId:'risk_auditor',artifactId:'risk',content:'请先暂停运动，及时就医。'}]}));
  const {box,layout,thread,notify}=geometry(container);
  layout.height=1200;layout.answer=880;
  const speaker=container.querySelector('.group-statement')!;
  const pos=(top:number,height:number)=>()=>({top:top-box.scrollTop,bottom:top+height-box.scrollTop,height});
  Object.defineProperty(speaker,'getBoundingClientRect',{configurable:true,value:pos(670,180)});
  const body=container.querySelector('.entry-summary .markdown')!;
  Object.defineProperty(body,'getBoundingClientRect',{configurable:true,value:pos(900,210)});
  notify(thread);
  expect(box.scrollTop).toBe(664);
  Object.defineProperty(speaker,'getBoundingClientRect',{value:pos(540,310)});
  Object.defineProperty(speaker.querySelector('.group-prose p')!,'getBoundingClientRect',{value:pos(684,52)});
  notify(thread);
  expect(box.scrollTop).toBe(678);
  Object.defineProperty(body,'getBoundingClientRect',{value:pos(900,280)});
  notify(thread);
  expect(box.scrollTop).toBe(700);
});

it('同一引用能看见发送时与当前状态，不展示旧时间。返回在旧标签收起后按原引用位置复位',async()=>{
  const pointer={...ref,meal_date:meal.date,meal_slot:meal.slot,meal,excerpt:'不应作为现行建议'};
  const {container}=render(view(done({cards:{menu:{...card,status:'replaced'}},change_replies:{0:pointer}})));
  const quote=container.querySelector<HTMLButtonElement>('.own-quote')!;
  expect(quote.textContent).toContain('发送时待核对 · 现已有新版');
  expect(quote.textContent).not.toMatch(/18:40|不应作为现行建议/);
  const {box}=geometry(container);
  let shifted=false;
  // Give this button its own box. Mocking its inherited spy would move the
  // viewport as well and cancel out the measured displacement.
  Object.defineProperty(quote,'getBoundingClientRect',{value:()=>({
    top:!shifted ? 90 : box.querySelector('[data-meal][data-highlight]') ? 330 : 306,
  })});
  fireEvent.click(quote);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  expect(document.activeElement?.getAttribute('data-meal')).toBe(meal.date+'/dinner');
  expect(container.querySelector('.group-prose strong')?.textContent).toBe('第一版草稿');
  expect(container.querySelector('details[data-version]')?.hasAttribute('open')).toBe(true);
  shifted=true;
  box.scrollTop=200;
  fireEvent.click(back());
  expect(document.activeElement).toBe(quote);
  expect(box.scrollTop).toBe(416);
  expect(quote.dataset.highlight).toBe('true');
  expect(pointer.state).toBe('draft');
});

it('点击后立即返回，不执行排队中的跳转',async()=>{
  const {container}=render(view(done()));
  const quote=container.querySelector<HTMLButtonElement>('.own-quote')!;
  fireEvent.click(quote);
  fireEvent.click(back());
  await act(async()=>{await new Promise<void>(resolve=>requestAnimationFrame(()=>resolve()));});
  expect(intoView).not.toHaveBeenCalled();
  expect(document.activeElement).toBe(quote);
});

it('插话引用整份未定餐单时只显示对象与最新状态，不能推断用户选中某一餐',async()=>{
  const {container,rerender}=render(view(done()));
  const button=()=>container.querySelector<HTMLButtonElement>('.own-quote')!;
  expect(button().textContent).toBe('营养师：原餐单（2 餐） · 已调整');
  expect(button().textContent).not.toMatch(/第1版|18:40|晚餐|第一版草稿/);
  expect(button().title).toContain('发送时待核对 · 现已有新版');
  fireEvent.click(button());
  await waitFor(()=>expect(document.activeElement?.getAttribute('data-message')).toBe('a'));
  expect(container.querySelector('[data-meal][data-highlight]')).toBeNull();
  for(const invalid of [{blocked:true},{version:2},{status:'held' as const},{meals:[meal,meal]}]) {
    rerender(view(done({cards:{menu:{...card,...invalid}},change_replies:{0:ref}})));
    expect(button().textContent).not.toMatch(/原餐单|2 餐|18:40/);
  }
});

it('日程冲突回引只取实际有重叠的原句，冲突全文、完整餐次和附录仍可查',async()=>{
  const conflict='2099-01-05 的晚餐 18:40–19:10 与固定日程 18:50–19:30 重叠 20 分钟。';
  const receipt='> - 2099-01-05 第 1 餐从 18:40–19:10 调整为 17:30–18:00，费用不变。原餐食保留。';
  const food={...meal,index:0,start:'17:30',end:'18:00',changed:true};
  const clock:ChatMessage={...answer,id:'c1',expertId:'fitness_schedule',artifactId:'clock',content:conflict};
  const revised:ChatMessage={...answer,id:'a2',version:2,artifactId:'updated',revised:true,
    content:'把晚餐提前了。\n\n> **餐单核对记录**\n>\n'+receipt};
  const thread:GroupThread={cards:{
    menu:{...card,status:'replaced'},
    clock:{role:'fitness_schedule',version:1,status:'replaced',source:'tool',links:[{relation:'conflict',artifact:'menu',meal}]},
    updated:{...card,version:2,status:'published',meals:[food],links:[{relation:'response',artifact:'clock',resolved:true},
      {relation:'revision',artifact:'menu'}]},
  }};
  const props={...done(thread),messages:[question,answer,change,clock,revised]};
  const {container,rerender}=render(view(props));
  const reply=()=>container.querySelector<HTMLButtonElement>('[data-relation=response]')!;
  const article=()=>container.querySelector('[data-message=a2]')!;
  expect(reply().textContent).toBe('日程核算：…与固定日程 18:50–19:30 重叠 20 分钟。');
  expect(container.querySelector('[data-message=c1] .group-prose')!.textContent).toBe(conflict);
  expect(article().querySelector('details[data-version] .calculation-receipt')).toBeTruthy();
  expect(article().querySelector('.meal-changes')!.textContent).toContain('18:40–19:10 → 17:30–18:00');
  const handoff=screen.getByRole('button',{name:'营养师调整了晚餐时间'});
  fireEvent.click(handoff);
  await waitFor(()=>expect(document.activeElement?.getAttribute('data-message')).toBe('a2'));
  fireEvent.click(back());
  expect(document.activeElement).toBe(handoff);
  fireEvent.click(reply());
  await waitFor(()=>expect(document.activeElement?.getAttribute('data-message')).toBe('c1'));
  fireEvent.click(back());
  expect(document.activeElement).toBe(reply());
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(reply().textContent).toContain(conflict);
  expect(article().querySelector('details[data-version] .calculation-receipt')).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:'收起完整讨论'}));
  rerender(view({...props,messages:[question,answer,change,{...clock,content:'没有时间冲突，但取餐时间不足。'},
    {...revised,content:revised.content+'\n> - 实际金额未知。'}]}));
  expect(reply().textContent).toContain('没有时间冲突，但取餐时间不足。');
  expect(article().querySelector('details[data-version] .calculation-receipt')).toBeNull();
  expect(article().querySelector('.calculation-receipt')?.textContent).toContain('实际金额未知。');
  thread.cards.clock.links[0].meal={...meal,slot:'lunch'};
  rerender(view(props));
  expect(screen.queryByRole('button',{name:'营养师调整了晚餐时间'})).toBeNull();
});

it('从长对话的末尾展开完整讨论能看到新增的上文，支持返回原控件',async()=>{
  const {container}=render(view(done()));
  const {box,layout}=geometry(container);
  layout.height=1800;
  box.scrollTop=980;
  const first=box.querySelector<HTMLElement>('.entry-expert')!;
  const toggle=screen.getByRole('button',{name:'展开完整讨论'});
  Object.defineProperty(first,'getBoundingClientRect',{value:()=>({top:-510})});
  let y=392;
  Object.defineProperty(toggle,'getBoundingClientRect',{value:()=>({top:y,height:28})});
  fireEvent.click(toggle);
  y+=118;
  await waitFor(()=>expect(document.activeElement).toBe(first));
  fireEvent.click(back());
  expect(document.activeElement).toBe(toggle);
  expect(box.scrollTop).toBe(1098);
  expect(toggle.getAttribute('aria-expanded')).toBe('true');
  fireEvent.click(toggle);
  expect(toggle.getAttribute('aria-expanded')).toBe('false');
});

it.each(['expert','tool'] as const)('停练后旧的 %s 可定位追问，但不再显示旧指引、摘要、预览或复制操作',async source=>{
  const schedule:GroupReference={...ref,author:'fitness_schedule',artifact_id:'walk',source,state:'published',
    excerpt:'旧引文：原散步没问题。'};
  const walk:ChatMessage={...answer,id:'walk-row',expertId:'fitness_schedule',artifactId:'walk',
    content:'步行去教室，下午继续散步。'};
  const header:ChatMessage={...question,turnSessionId:'demo',summary:'照常走到教室，再训练。',activityContext:'suggested',
    replySource:'team_model',thread:{cards:{menu:{...card,status:'published'},
      walk:{role:'fitness_schedule',source,version:1,status:'published',links:[],
        actions:[{date:'2099-01-05',start:'14:00',end:'14:20',title:'不应显示的行动'}]}}}};
  const prior:ChatMessage={...question,id:'recall',turnSessionId:'middle',thread:{cards:{},reply:schedule}};
  const latest:ChatMessage={...question,id:'new',turnSessionId:'latest',content:'请先停下。'};
  const send=vi.fn();
  const base={...done(),sessionId:'latest',messages:[header,{...answer,content:'取餐后照常步行。'},walk,prior,latest],
    onReplyChange:send};
  const {container,rerender}=render(view({...base,delivery:{...done().delivery!,activityContext:'stopped'}}));
  const quote=container.querySelector<HTMLButtonElement>('.own-quote')!;
  expect(quote.textContent).toContain('现已暂停');
  expect(container.textContent).not.toMatch(/旧引文|照常|不应显示的行动|步行去教室/);
  expect(container.querySelector('.turn-block')?.querySelector('[aria-label^="复制"]')).toBeNull();
  expect(container.querySelector('.turn-block details[data-version]')?.textContent).toContain('餐单');
  fireEvent.click(quote);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  expect(document.activeElement?.textContent).toContain('已暂停');
  fireEvent.click(screen.getByRole('button',{name:source==='expert' ? /追问已暂停的行动教练/ : /追问已暂停的日程核算/}));
  expect(send).toHaveBeenCalledWith(expect.objectContaining({excerpt:'',status:'held',
    target:{session_id:'demo',kind:'expert',artifact_id:'walk',version:1}}));
  const stopMarker={...question,id:'marker',turnSessionId:'stop',activityContext:'stopped' as const};
  rerender(view({...base,messages:[...base.messages.slice(0,-1),stopMarker,latest]}));
  expect(container.textContent).not.toMatch(/旧引文|照常|不应显示的行动/);
  rerender(view(base));
  expect(container.textContent).toContain('旧引文');
  expect(screen.queryByRole('button',{name:/追问已暂停的/})).toBeNull();
  rerender(view({...base,status:'running',messages:[header,walk,latest]}));
  expect(container.textContent).toContain('上轮安排仅供回看，请先别照旧运动');
  expect(container.textContent).toContain('上轮运动待核对');
  expect(container.textContent).not.toContain('运动已暂停');
  expect(container.querySelector('.turn-block')?.querySelector('[aria-label^="复制"]')).toBeNull();
});

it.each(['user','condition'] as const)('发出新的 %s 清理旧跳转，原消息生效、专家回复与终态保留阅读位置',async role=>{
  const {container,rerender}=render(view({...done(),status:'running'}));
  fireEvent.click(container.querySelector<HTMLButtonElement>('.own-quote')!);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  expect(container.querySelector('[data-highlight]')).not.toBeNull();
  const sent={...change,changeIndex:undefined};
  rerender(view({...done(),messages:[question,answer,sent]}));
  expect(back()).toBeTruthy();
  const another={...answer,id:'more',artifactId:'other'};
  rerender(view({...done(),messages:[question,answer,change,another]}));
  expect(back()).toBeTruthy();
  const next={...(role==='condition' ? {...change,submittedHere:true} : question),id:'new-message',content:'再看一下。'};
  rerender(view({...done(),status:'running',messages:[question,answer,change,another,next]}));
  expect(screen.queryByRole('button',{name:'返回刚才的位置'})).toBeNull();
  expect(container.querySelector('[data-highlight]')).toBeNull();
});

it('插话的回执只跟随一次，之后读者再跳回原稿不会被相同回执和最终快照带走',async()=>{
  const sent={...change,submittedHere:true,changeIndex:undefined,citation:ref};
  const {container,rerender}=render(view({...done(),status:'running',messages:[question,answer,sent]}));
  fireEvent.click(container.querySelector<HTMLButtonElement>('.own-quote')!);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  rerender(view({...done(),messages:[question,answer,{...sent,changeIndex:0}]}));
  expect(back()).toBeTruthy();
  expect(container.querySelector('[data-highlight]')).not.toBeNull();
});

it('进行中和完成后使用同一风控名称，后台有核验依据也不等于全面放行',()=>{
  const step:DispatchEvent={...decision,action:'INVOKE_EXPERT',target_expert:'risk_auditor',
    assignment:'先核对安全条件',review_only:true};
  const risk:ChatMessage={...answer,expertId:'risk_auditor',artifactId:'health',content:'本轮只查看相关情况。'};
  const {container,rerender}=render(view({dispatchLogs:[step]}));
  expect(container.querySelector('.live-progress')?.textContent).toContain('后台复核 · 风控专家');
  rerender(view({dispatchLogs:[{...step,outcome:'已返回'}]}));
  expect(container.querySelector('.live-progress')?.textContent).toContain('上一步 · 风控专家');
  const thread:GroupThread={cards:{health:{role:'risk_auditor',source:'expert',status:'opinion',links:[],
    version:1,background:true,risk_basis:true}}};
  rerender(view({...done(thread),messages:[question,risk]}));
  fireEvent.click(screen.getByRole('button',{name:'已核对所引依据'}));
  expect(container.textContent).toContain('不代表所有活动都安全');
  expect(container.textContent).not.toContain('已复核安全条件');
});

it('日程工具回执单独交付时保留完整转场和结论，不套用专家头像',()=>{
  const receipt:ChatMessage={...answer,expertId:'fitness_schedule',artifactId:'act',
    content:'这段已核对。\n'+('转场另计。'.repeat(26))+'\n扣除步行后最多还剩五分钟。'};
  const thread:GroupThread={cards:{act:{role:'fitness_schedule',source:'tool',status:'published',links:[],version:1}}};
  const {container,rerender}=render(view({...done(thread),messages:[question,receipt]}));
  expect(container.querySelector('.group-prose')?.textContent).toContain('扣除步行后最多还剩五分钟。');
  rerender(view({...done(thread),messages:[question,{...receipt,content:receipt.content.repeat(3)}]}));
  expect(container.querySelector('.group-result .group-prose')?.textContent).toContain(receipt.content.repeat(3));
  expect(container.querySelector('.group-result .expert-avatar')).toBeNull();
});

it('终态同步期间引用按钮重新挂载，返回只认原消息和原指针',async()=>{
  const {container,rerender}=render(view(done()));
  const button=container.querySelector<HTMLButtonElement>('.own-quote')!;
  fireEvent.click(button);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  rerender(view(done({cards:{menu:{...card,status:'replaced'}}})));
  expect(button.isConnected).toBe(false);
  rerender(view(done()));
  const replacement=container.querySelector<HTMLButtonElement>('.own-quote')!;
  expect(replacement).not.toBe(button);
  fireEvent.click(back());
  expect(document.activeElement).toBe(replacement);
});

it.each(['replaced','held','withdrawn'] as const)('同一原件才能显示后续 %s，错轮、错作者或错版本不猜',status=>{
  const thread={cards:{menu:{...card,status}}};
  const resolve=(item:GroupReference)=>laterState(item,referenceCard(item,'demo',thread));
  expect(resolve(ref)).toBe(status);
  expect(resolve({...ref,session_id:'other'})).toBeUndefined();
  expect(resolve({...ref,version:2})).toBeUndefined();
  expect(resolve({...ref,artifact_id:'other'})).toBeUndefined();
  expect(resolve({...ref,author:'fitness_schedule'})).toBeUndefined();
  expect(resolve({...ref,source:'review'})).toBeUndefined();
  expect(resolve({...ref,state:'held'})).toBeUndefined();
});

it('进行中的整稿可提供日程条件，单餐和过期稿只能追问，状态变化不改提交指针',()=>{
  const reply=draftFor(answer,{kind:'expert',session_id:'demo',artifact_id:'menu',version:1},card);
  const original=structuredClone(reply);
  const {container,rerender}=render(view({reply}));
  const text=()=>container.querySelector('.reply-detail')?.textContent;
  expect(text()).toContain('可补充日程');
  expect(text()).not.toContain('仅供追问');
  rerender(view({reply:{...reply,target:{...reply.target,meal_date:meal.date,meal_slot:'dinner'}}}));
  expect(text()).toContain('仅供追问');
  expect(text()).not.toMatch(/18:40|可补充日程/);
  rerender(view({reply:{...reply,target:{...reply.target,session_id:'other'}}}));
  expect(text()).toContain('仅供追问');
  rerender(view({...done(),reply}));
  expect(text()).toContain('已有新版');
  expect(text()).toContain('仅供追问');
  expect(reply).toEqual(original);
});

function stopped(logs:DispatchEvent[]):SessionSnapshot {
  return {session_id:'stopped',mode:'dynamic',status:'failed',profile:{raw_text:'原要求'},
    pending_clarification:null,artifacts:[],evidences:[],judgments:[],conflicts:[],final_plan:null,
    dispatch_logs:logs,condition_changes:[{new_condition_text:'撤回这次修改'}],
    events:[{event_id:2,session_id:'stopped',timestamp:'2026-01-02T03:04:05Z',type:'error',
      payload:{message:'已停止这一轮。可以接着补充要求，或重新安排。'}}]};
}

it('口头撤回由本轮停止回执和末次调度共同证明。重开与继续追问都能辨认',()=>{
  const snapshot=stopped([decision]);
  const {container,rerender}=render(view({sessionId:snapshot.session_id,status:'failed',dispatchLogs:[decision],
    messages:groupMessages(snapshot,false,0),delivery:delivery(snapshot,null)}));
  expect(container.textContent).toContain('本轮请求已撤回');
  expect(container.textContent).toContain('已按你的补充撤回本轮请求。没有发布新方案。');
  rerender(view({...done(),messages:[...groupMessages(snapshot,true,0),question,answer]}));
  expect(container.textContent).toContain('已按你的补充撤回本轮请求。没有发布新方案。');
  expect(container.textContent).not.toContain('你已停止这一轮');
});

it.each([
  {scenario:'没有记录',steps:[]},
  {scenario:'早先的撤回已被覆盖',steps:[decision,{...decision,coordination:{adoption:'stop'}}]},
  {scenario:'变更编号不符',steps:[{...decision,coordination:{...decision.coordination,change:2}}]},
  {scenario:'本机占位',steps:[{...decision,_local:true}]},
  {scenario:'变更类型不符',steps:[{...decision,coordination:{adoption:'cancelled',disposition:'adjust',change:1}}]},
])('$scenario 时不从用户文字猜撤销',({steps})=>{
    const snapshot=stopped(steps);
    const {container}=render(view({...done(),messages:[...groupMessages(snapshot,true,0),question,answer]}));
    expect(container.textContent).toContain('你已停止这一轮。没有发布新方案。');
    expect(container.textContent).not.toContain('已按你的补充撤回');
  });

const receiptText='午餐结束。'+'\n'+'到散步开始相隔 130 分钟，间隔不等于休息时间。';

it('计划仍缺日期时不会把一次风控回应当成安排已完成，风险状态优先',()=>{
  const snapshot={status:'completed',group_thread:{cards:{},pending_plan:['开始日期']},
    dispatch_logs:[{step_index:1,action:'INVOKE_EXPERT',target_expert:'risk_auditor',reason:'',timestamp:''}],
    profile:{raw_text:'需要日期'},artifacts:[],events:[],condition_changes:[],conflicts:[],judgments:[],evidences:[],
    final_plan:structuredClone(plan),session_id:'demo',mode:'dynamic'} as unknown as SessionSnapshot;
  const checked=delivery(snapshot,null);
  expect(checked.caption).toBe('计划条件待确认');
  expect(checked.issues).toContain('安排尚未发布，请确认开始日期');
  expect(delivery({...snapshot,immediate_alerts:['立即处理']},null).caption).toBe('先关注安全提示');
});

it.each(['replaced','opinion','withdrawn'] as const)(
  '同轮收到停练条件后，%s 引用只保留指针和提醒，下一轮也不会再次展示旧判断',async status=>{
    const risk:GroupCard={role:'risk_auditor',version:1,status,source:'expert',links:[]};
    const acted:GroupCard={...risk,status:'opinion',version:2,links:[
      {relation:'revision',artifact:'r1'},{relation:'change',change_index:0},
      {relation:'uses',artifact:'menu'},
    ]};
    const thread:GroupThread={cards:{r1:risk,r2:acted,menu:{...card,status:'published'}},
      change_replies:{0:{kind:'expert',session_id:'demo',artifact_id:'r1',version:1,
        author:'risk_auditor',state:'opinion',excerpt:'过时预览不应出现。'}}};
    const first:ChatMessage={...answer,id:'r-first',artifactId:'r1',expertId:'risk_auditor',content:'过时运动判断。'};
    const last:ChatMessage={...first,id:'r-next',artifactId:'r2',version:2,revised:true,content:'请先停练，保留核准的餐次。'};
    const rows=[question,first,{...answer,content:'已核算餐食，混合了旧出行提示。'},
      {...change,content:'刚才崴脚，运动先停。'},last];
    const state={...done(thread).delivery!,safetyFirst:true,activityContext:'stopped' as const};
    const {container,rerender}=render(view({...done(thread),delivery:state,messages:rows}));
    const verify=()=>{
      expect(container.textContent).not.toMatch(/过时运动判断|过时预览|旧出行提示/);
      expect(container.textContent).toContain('请先停练，保留核准的餐次。');
      if(container.querySelector('.group-provenance')) {
        expect(container.querySelector('[data-relation="revision"]')?.textContent).toContain('请勿沿用');
        expect(container.querySelector('[data-relation="uses"]')?.textContent).toContain('请勿沿用');
      }
      expect(container.querySelector('[data-relation="change"]')?.textContent).toContain('刚才崴脚');
      expect(container.querySelector('.own-quote')?.textContent).not.toContain('过时');
      if (status==='replaced' && container.querySelector('.group-provenance'))
        expect(container.querySelector('[data-relation="revision"]')?.textContent).toContain('旧判断已修订');
    };
    verify();
    expect(container.querySelector('[data-relation="revision"]')).toBeNull();
    fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
    verify();
    fireEvent.click(container.querySelector('[data-relation="revision"]')!);
    await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
    expect(document.activeElement?.textContent).toContain('请勿沿用');
    fireEvent.click(back());
    const history:ChatMessage={...question,turnSessionId:'demo',thread,activityContext:'stopped',
      summary:'本轮运动已停止。',replySource:'team_model'};
    const request:ChatMessage={...question,turnSessionId:'later',id:'later',content:'还能查以前那一天吗？'};
    const latest:ChatMessage={...first,id:'current',content:'这是另一轮原文。'};
    rerender(view({...done({cards:{r1:{...risk,status:'opinion'}}}),sessionId:'later',
      messages:[history,...rows.slice(1),request,latest]}));
    verify();
    expect(container.textContent).toContain('这是另一轮原文。');
    expect(container.textContent).toContain('仅回看当时餐次');
    expect(container.querySelector('.turn-block details[data-version]')?.textContent).toContain('餐单');
    fireEvent.click(screen.getAllByRole('button',{name:'收起完整讨论'})[0]);
    verify();
});

it('正常饮食和活动修订仍呈现可复核的原文，单独替换的风控观点不在引用内重述',()=>{
  const old:GroupCard={role:'risk_auditor',version:1,status:'replaced',source:'expert',links:[]};
  const risk:ChatMessage={...answer,artifactId:'prior',id:'former',expertId:'risk_auditor',content:'当时的判断内容。'};
  const next:ChatMessage={...risk,id:'active',artifactId:'current',version:2,revised:true,content:'修订后的意见。'};
  const props=done({cards:{menu:{...card,meals:undefined,status:'opinion'},prior:old,current:{...old,
    version:2,status:'opinion',links:[{relation:'revision',artifact:'prior'},{relation:'uses',artifact:'menu'}]}}});
  const {container}=render(view({...props,messages:[question,risk,answer,next]}));
  expect(container.querySelector('[data-relation="revision"]')).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.querySelector('[data-relation="revision"]')?.textContent).toContain('旧判断已修订，请勿沿用');
  expect(container.querySelector('[data-relation="revision"]')?.textContent).not.toContain('当时的判断内容');
  expect(container.querySelector('[data-relation="uses"]')?.textContent).toContain('第一版草稿');
  expect(container.textContent).toContain('修订后的意见。');
});

it('只有待定排期和风控原话的旧轮，在停练后也不会通过原文、引用、复制和整轮答复传递旧许可',()=>{
  const risk:GroupCard={role:'risk_auditor',version:1,status:'opinion',source:'expert',links:[]};
  const prior:ChatMessage={...question,turnSessionId:'earlier',thread:{cards:{risk},pending_plan:['开始日期']},
    summary:'旧总答：暂未发现额外限制。',replySource:'team_model'};
  const opinion:ChatMessage={...answer,expertId:'risk_auditor',artifactId:'risk',content:'旧风险判断未见异常。'};
  const ask:ChatMessage={...question,id:'next',turnSessionId:'now',content:'运动全停。'};
  const thread:GroupThread={cards:{},reply:{...ref,artifact_id:'risk',session_id:'earlier',state:'opinion',
    author:'risk_auditor',excerpt:'旧风险引文。'}};
  const props={...done(thread),sessionId:'now',messages:[prior,opinion,ask]};
  const stop={...props.delivery!,activityContext:'stopped' as const};
  const {container,rerender}=render(view({...props,delivery:stop}));
  expect(container.textContent).not.toMatch(/旧风险|旧总答/);
  expect(container.textContent).toContain('当时排期还在确认');
  expect(container.querySelector('.turn-block')!.querySelector('[aria-label^="复制"]')).toBeNull();
  expect(container.querySelectorAll('.turn-block')[1].querySelector('[aria-label="复制回复"]')).toBeTruthy();
  fireEvent.click(screen.getByRole('button',{name:/展开完整讨论/}));
  expect(container.textContent).not.toMatch(/旧风险|旧总答/);
  rerender(view(props));
  expect(container.textContent).toContain('旧风险判断');
  expect(container.textContent).toContain('旧总答');
  // 没有待定排期的其他咨询和已经切换过对象的旧档不能因同名角色被屏蔽。
  rerender(view({...props,delivery:stop,messages:[{...prior,thread:{cards:{risk}}},opinion,ask]}));
  expect(container.textContent).toContain('旧风险判断');
  rerender(view({...props,delivery:stop,messages:[prior,opinion,
    {id:'context-changed',role:'system',createdAt:3,content:'切换讨论对象。'},ask]}));
  expect(container.textContent).toContain('旧风险判断');
});

const calculation='午饭到散步相隔 80 分钟。\n考虑到你要步行去上课，预留的出发时间属于通勤，不是休息，也不算作单独训练的时长。';
function calculationProps() {
  const review:GroupCard={...card,source:'review',status:'published',background:true,
    reviewed_from:{kind:'expert',session_id:'parent',artifact_id:'real',version:1}};
  const movement:GroupCard={role:'fitness_schedule',version:1,status:'published',source:'tool',
    actions:[{date:meal.date,start:'14:00',end:'14:20',title:'平地散步'}],links:[{relation:'uses',artifact:'menu'}]};
  const thread:GroupThread={cards:{menu:review,clock:movement},reply:{...ref,session_id:'parent',
    state:'published',artifact_id:'real'}};
  const clock:ChatMessage={...answer,id:'calculation',expertId:'fitness_schedule',artifactId:'clock',content:calculation};
  const props={...done(thread),messages:[question,answer,clock]};
  props.delivery!.plan={...props.delivery!.plan!,summary_markdown:'相隔 80 分钟，要去上课，不能当作休息时间。'};
  return {props,thread,clock,movement,review};
}

it('核算入口按阅读顺序获得焦点，回复与复制保持在同一组',()=>{
  const {props,clock}=calculationProps();
  clock.content+='原安排没改。';
  const {container}=render(view(props));
  const actions=container.querySelector('.entry-summary .response-actions')!;
  const copy=screen.getByRole('button',{name:'复制回复'});
  const tools=actions.querySelector('.response-utilities')!;
  expect(tools.contains(copy)).toBe(true);
  expect(tools.querySelector('.group-reply')).toBeTruthy();
  const buttons=Array.from(actions.querySelectorAll('button'));
  expect(buttons[0]).toBe(screen.getByRole('button',{name:'查看计算依据'}));
  expect(buttons[1]).toBe(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(buttons.at(-1)).toBe(copy);
});

it('只收纳已交付的日程核算，展开完整原件后能追问并返回之前的阅读位置',async()=>{
  const {props,clock}=calculationProps();
  clock.content+='原安排没改。';
  const {container}=render(view(props));
  const original=()=>container.querySelector('[data-message="calculation"] .group-result .group-prose');
  expect(container.querySelector('.group-statement')).toBeNull();
  expect(container.textContent?.match(/相隔 80 分钟/g)).toHaveLength(1);
  expect(container.textContent).not.toContain('出发时间属于通勤');
  const link=screen.getByRole('button',{name:'查看计算依据'});
  fireEvent.click(link);
  await waitFor(()=>expect(document.activeElement?.getAttribute('data-message')).toBe(clock.id));
  expect(original()?.textContent).toBe(clock.content);
  expect(container.querySelector('[data-relation="uses"]')).toBeTruthy();
  expect(screen.getByRole('button',{name:/回复日程核算/})).toBeTruthy();
  fireEvent.click(back());
  expect(document.activeElement).toBe(link);
  fireEvent.click(screen.getByRole('button',{name:'收起完整讨论'}));
  expect(original()?.textContent).not.toBe(clock.content);
  expect(container.textContent).not.toContain('出发时间属于通勤');
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(original()?.textContent).toBe(clock.content);
});

it('窄屏自动定位把紧邻答复的核时限制完整留在上方，其他发言隔开时只跟随答复',()=>{
  const {props,thread,clock}=calculationProps();
  clock.content+='原安排没改。';
  thread.cards.risk={role:'risk_auditor',status:'opinion',version:1,source:'review',links:[],background:true};
  const risk:ChatMessage={...answer,id:'safety-review',artifactId:'risk',expertId:'risk_auditor',content:'需要另外核对。'};
  const {container}=render(view({...props,messages:[question,answer,risk,clock]}));
  const {box,thread:body,layout,notify}=geometry(container);
  layout.answer=900;layout.height=1600;
  const limit=screen.getByRole('button',{name:/仅核对时间.*不能据此判断运动安全/});
  let gap=12;
  Object.defineProperty(limit,'getBoundingClientRect',{value:()=>({
    top:layout.answer-box.scrollTop-gap-48,bottom:layout.answer-box.scrollTop-gap,height:48,
  })});
  notify(body);
  expect(box.scrollTop).toBe(824);
  gap=260;
  notify(body);
  expect(box.scrollTop).toBe(884);
});

it('多段程序核算逐段保留，专家、冲突、缺源、标题、数字未交付、否定和未完成状态不收纳',()=>{
  const {thread,clock,movement,review}=calculationProps();
  const long={...clock,content:calculation+'\n原安排没改。'};
  const summary='步行去上课不算休息。午饭后 80 分钟散步。';
  expect(calculationPreview(long,movement,thread,summary)).toBe(long.content);
  for (const changed of [
    {source:'expert'}, {blocked:true}, {actions:[]}, {status:'draft'}, {links:[{relation:'conflict',artifact:'menu'}]},
  ] as Partial<GroupCard>[]) expect(calculationPreview(long,{...movement,...changed},thread,summary)).toBeUndefined();
  expect(calculationPreview(long,movement,thread,'午饭后 180 分钟散步。')).toBeUndefined();
  for(const content of ['尚未核实。','不能这样做。','暂时不要训练，出现不适请就医。','实际时间仍待核对。'])
    expect(calculationPreview({...long,content:content+long.content},movement,thread,summary)).toBeUndefined();
  expect(calculationPreview({...long,revised:true},movement,thread,summary)).toBeUndefined();
  expect(calculationPreview({...long,content:long.content.slice(0,-1)},movement,thread,summary)).toBeUndefined();
  expect(calculationPreview({...long,content:'# '+long.content},movement,thread,summary)).toBeUndefined();
  expect(calculationPreview(long,movement,{...thread,reply:undefined},summary)).toBeUndefined();
  expect(calculationPreview(long,movement,{...thread,cards:{menu:{...review,reviewed_from:undefined}}},summary)).toBeUndefined();
  expect(calculationPreview(long,movement,{...thread,cards:{}},summary)).toBeUndefined();
});
it.each(['running','waiting','alert','safety','conflict'] as const)('%s 时保留完整推算原文或安全提示',kind=>{
  const {props}=calculationProps();
  if (kind==='running') props.status='running';
  if (kind==='waiting') props.status='waiting_clarification';
  if (kind==='alert') props.delivery!.unvoicedAlerts=['另有提醒'];
  if (kind==='safety') props.delivery!.safetyFirst=true;
  if (kind==='conflict') props.delivery!.issues=['存在待核对项'];
  const {container}=render(view(props));
  expect(container.textContent).not.toContain('展开核算过程');
  if (kind==='safety') {
    expect(container.textContent).toContain('请先处理安全提醒');
    expect(container.textContent).not.toContain('出发时间属于通勤');
  } else expect(container.textContent).toContain('出发时间属于通勤');
});

it('未核实的后台风控被引用时，消息仍能定位，不在引文里重现未核实原话',()=>{
  const pointer:GroupReference={...ref,author:'risk_auditor',artifact_id:'risk',state:'opinion',
    unverified_risk:true,excerpt:'不应在引文中显示的原始意见'};
  const {container}=render(view(done({cards:{menu:card},change_replies:{0:pointer}})));
  expect(screen.getByRole('button',{name:/风控专家.*待核实 · 不能作为运动许可/})).toBeTruthy();
  expect(container.textContent).not.toContain('不应在引文中显示的原始意见');
});
const receiptSummary='**日程工具核对结果**\n\n'+receiptText.replace('\n','\n\n')+
  '\n\n原有餐次均保留。\n\n这次没能完成综合整理。';

const margins='晚餐是 18:40–19:10。\n散步 17:20–17:40，结束后 60 分钟开饭。运动后转场按计划预留 7 分钟，扣除后最多剩 53 分钟。'+
  '餐前准备按计划预留 12 分钟，扣除后最多剩 41 分钟。\n排练 19:25–20:25，晚餐结束 15 分钟后开始。'+
  '餐后转场按你给的时间预留 12 分钟，扣除后最多剩 3 分钟。\n饭后的间隔更紧。实际能歇多久、能否赶到还要看路程和准备时间。原安排没改。';
const marginSummary='**日程工具核对结果**\n\n'+margins.replaceAll('\n','\n\n')+
  '\n\n原有 6 个餐位均保留。\n\n餐费估计共 **62.53 元**，每天均在 35 元以内。\n\n2 个训练动作的时间和内容都保留了。';

it('汇总失败时突出扣完后的余量。保留逐项来源、预算异常和限制，不替未知文本减字',()=>{
  const row={...answer,content:margins};
  const warning='个别日期超出预算。运动前的限制没有解除。';
  const text=calculationReading(row,marginSummary+'\n\n'+warning);
  expect(text?.startsWith('**饭后的间隔更紧。**')).toBe(true);
  expect(text).toContain('**扣除后最多剩 41 分钟。**');
  expect(text).toContain('餐前准备按计划估计预留 12 分钟');
  expect(text).toContain('餐后转场按你给的时间预留 12 分钟，**扣除后最多剩 3 分钟。**');
  expect(text).toContain('实际能歇多久、能否赶到还要看路程和准备时间。原安排没改。');
  expect(text).toContain(warning);
  expect(text).not.toMatch(/53 分钟|62\.53|餐位均保留|训练动作/);
  const expanded=calculationReading(row,marginSummary+'\n\n'+warning,true);
  expect(expanded).toContain(warning);
  expect(expanded).toContain('62.53');
  expect(expanded).not.toContain('53 分钟');
  expect(calculationReading(row,marginSummary.replace('53 分钟','54 分钟'),true)).toBeUndefined();
  expect(calculationReading(row,marginSummary.replace('53 分钟','54 分钟'))).toBeUndefined();
  expect(calculationReading({...row,content:margins.replace('53 分钟','54 分钟')},
    marginSummary.replace('53 分钟','54 分钟'))).toContain('54 分钟');
});

it('只读核算重编时恢复原餐位和点名，不自动发送。原件缺失、歧义或暂停时不猜测',async()=>{
  const {thread,props,clock}=calculationProps();
  const oldCard:GroupCard={...card,status:'published'};
  const first:ChatMessage={...question,id:'prev',turnSessionId:'parent',thread:{cards:{real:oldCard}}};
  const earlier={...answer,id:'a-prev',artifactId:'real'};
  const questionText='@行动教练 我能歇多久？';
  const turns=[[first,earlier],[{...question,content:questionText},answer,clock]];
  clock.content=margins;
  const link=thread.reply={...thread.reply!,meal_date:meal.date,meal_slot:meal.slot,meal,reviewed_unchanged:true};
  const reviewed=new Set([originKey(link)]);
  expect(retryCalculationDraft(turns,thread,new Set(),new Map())).toBeUndefined();
  expect(retryCalculationDraft(turns,thread,reviewed,new Map([[originKey(link),'held']]))).toBeUndefined();
  expect(retryCalculationDraft([[first,earlier,earlier],turns[1]],thread,reviewed,new Map())).toBeUndefined();
  expect(retryCalculationDraft(turns,{...thread,reply:{...link,version:2}},reviewed,new Map())).toBeUndefined();
  expect(retryCalculationDraft(turns,{...thread,reply:{...link,meal:{...meal,start:'16:00'}}},reviewed,new Map())).toBeUndefined();
  const onReplyChange=vi.fn(), onSubmit=vi.fn(), onSuggestion=vi.fn();
  props.delivery!.plan={...props.delivery!.plan!,reply_source:'checked_summary',
    summary_markdown:marginSummary+'\n\n这次没能完成综合整理。上面保留了可以核对的内容。'};
  const {container}=render(view({...props,messages:turns.flat(),onReplyChange,onSubmit,onSuggestion}));
  const result=container.querySelector('.team-result')!;
  expect(result.textContent).toContain('团队汇总未完成');
  expect(result.textContent).not.toMatch(/53 分钟|62\.53/);
  fireEvent.click(screen.getByRole('button',{name:'重新编辑问题'}));
  expect(onReplyChange).toHaveBeenCalledWith(expect.objectContaining({reviewed:true,target:{
    kind:'expert',session_id:'parent',artifact_id:'real',version:1,meal_date:meal.date,meal_slot:meal.slot}}));
  expect(onSuggestion).toHaveBeenCalledWith(questionText);
  expect(onSubmit).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'查看计算依据'}));
  await waitFor(()=>expect(container.textContent).toContain('53 分钟'));
  expect(container.textContent).toContain('62.53');
  expect(screen.getByRole('button',{name:'本轮依据'})).toBeTruthy();
});
function withTool(text=receiptSummary,source:GroupCard['source']='tool',author:'checked_summary'|'team_model'='checked_summary') {
  const props=done({cards:{clock:{role:'fitness_schedule',status:'published',source,links:[],version:1}}});
  props.delivery!.plan={...props.delivery!.plan!,summary_markdown:text,reply_source:author};
  props.messages=[question,{...answer,expertId:'fitness_schedule',artifactId:'clock',content:receiptText}];
  return view(props);
}

it('总答按本轮实际来源跳转，区分程序核对与专家发言，返回键不压住正文',async()=>{
  const {props}=calculationProps();
  const {container}=render(view(props));
  expect(container.querySelector('.summary-links')).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  const actions=container.querySelector('.summary-links')!;
  expect(actions.textContent).toContain('餐单程序复核');
  expect(actions.textContent).toContain('日程工具核对');
  expect(actions.textContent).not.toMatch(/风控专家|营养师|行动教练/);
  const button=screen.getByRole('button',{name:/^查看本轮日程工具核对/});
  fireEvent.click(button);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  expect(document.activeElement?.getAttribute('data-message')).toBe('calculation');
  expect(container.querySelector('.chat-topbar')?.contains(back())).toBe(true);
  expect(container.querySelector('.chat-scroll')?.contains(back())).toBe(false);
  fireEvent.click(back());
  expect(document.activeElement).toBe(button);
});

it('后台核验不算专家发言，终答只连回对应的两位作者，隐藏无凭据、含安全暂停或来源不唯一的快捷入口',()=>{
  const {props,thread,movement,review,clock}=calculationProps();
  review.source='expert'; review.background=false;
  movement.source='expert';
  thread.cards.risk={role:'risk_auditor',version:1,status:'opinion',source:'expert',background:true,links:[]};
  const rows=[...props.messages!,{...clock,expertId:'risk_auditor' as const,id:'risk',artifactId:'risk'}];
  const {container,rerender}=render(view({...props,messages:rows}));
  const links=()=>container.querySelector('.summary-links');
  expect(links()).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(links()?.textContent).toContain('营养师');
  expect(links()?.textContent).toContain('行动教练');
  expect(links()?.textContent).not.toContain('风控专家');
  rerender(view({...props,messages:[...rows,{...clock,id:'duplicate'}]}));
  expect(links()).toBeNull();
  for(const update of [{blocked:true},{status:'draft'},{status:'held'},{version:4},{role:'nutritionist'}] as Partial<GroupCard>[]) {
    thread.cards.clock={...movement,...update};
    rerender(view({...props,messages:rows}));
    expect(links()).toBeNull();
  }
  thread.cards.clock=movement;
  rerender(view({...props,delivery:{...props.delivery!,activityPaused:true}}));
  expect(links()).toBeNull();
  rerender(view({...props,delivery:{...props.delivery!,safetyFirst:true}}));
  expect(links()).toBeNull();
});

it('跨轮同名引用同时标原轮与版本，首轮与最新轮都能精确返回',async()=>{
  const {props,thread}=calculationProps();
  const first={...question,id:'q-earlier',turnSessionId:'parent',thread:{cards:{real:{...card,status:'published' as const}}}};
  const earlier={...answer,id:'a-earlier',artifactId:'real'};
  const {container}=render(view({...props,messages:[first,earlier,...props.messages!]}));
  const quote=container.querySelector<HTMLButtonElement>('.own-quote')!;
  expect(quote.textContent).toMatch(/^营养师：/);
  expect(quote.textContent).not.toMatch(/第1[轮版]/);
  expect(quote.title).toContain('第1轮 · 营养师 · 第1版');
  expect(container.querySelector('[data-relation=review]')).toBeNull();
  fireEvent.click(screen.getAllByRole('button',{name:'展开完整讨论'}).at(-1)!);
  expect(container.querySelector('[data-relation=review]')?.textContent).toContain('第1轮餐单 · 第1版');
  fireEvent.click(quote);
  await waitFor(()=>expect(document.activeElement?.getAttribute('data-message')).toBe('a-earlier'));
  fireEvent.click(back());
  expect(document.activeElement).toBe(quote);
  expect(thread.reply?.artifact_id).toBe('real');
});

it('同一张卡有两个同日同名餐位时只打开对应消息，不猜第一行',async()=>{
  const pointer={...ref,meal_date:meal.date,meal_slot:meal.slot};
  const {container}=render(view(done({cards:{menu:{...card,meals:[meal,{...meal}]}},change_replies:{0:pointer}})));
  fireEvent.click(container.querySelector('.own-quote')!);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  expect(document.activeElement?.getAttribute('data-message')).toBe(answer.id);
  expect(document.querySelector('[data-meal][data-highlight]')).toBeNull();
  expect(await screen.findByText(/未能定位到唯一餐次/)).toBeTruthy();
});

it('展开已确认失败的核算不复述同一份计算，回位时保留失败提示和追加的限制',async()=>{
  const original='**日程工具核对结果**\n\n'+receiptText.replace('\n','\n\n')+'\n\n需另行确认是否供餐。'+
    '\n\n这次没能完成综合整理。上面保留了可以核对的内容。';
  const {container}=render(withTool(original));
  const {box}=geometry(container);
  const link=screen.getByRole('button',{name:'查看计算依据'});
  const heading=container.querySelector('.team-result > strong')!;
  let y=120;
  Object.defineProperty(link,'getBoundingClientRect',{value:()=>({top:y,height:37})});
  Object.defineProperty(heading,'getBoundingClientRect',{value:()=>({top:y-196,height:24})});
  fireEvent.click(link);
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  expect(container.textContent?.match(/相隔 130 分钟/g)).toHaveLength(1);
  expect(container.querySelector('.group-result')?.textContent).toContain('相隔 130 分钟');
  expect(container.querySelector('.team-result')?.textContent).toContain('需另行确认是否供餐');
  expect(heading.textContent).toContain('团队汇总未完成');
  y=444;box.scrollTop=500;
  fireEvent.click(back());
  expect(document.activeElement).toBe(link);
  expect(box.scrollTop).toBe(740);
  fireEvent.click(screen.getByRole('button',{name:'收起完整讨论'}));
  expect(container.querySelector('.team-result')?.textContent).toContain('相隔 130 分钟');
  expect(container.textContent?.match(/相隔 130 分钟/g)).toHaveLength(1);
});

it('核算原件和降级结果默认只交付一次，失败说明不冒充发言人，仍可定位原件与追问',async()=>{
  const {container}=render(withTool());
  const count=()=>container.textContent?.match(/相隔 130 分钟/g)?.length;
  expect(count()).toBe(1);
  expect(container.querySelector('.team-result .expert-avatar,.team-result .answer-brand')).toBeNull();
  expect(container.textContent).not.toMatch(/本轮核对记录|程序复核|程序回执/);
  expect(container.textContent).toMatch(/这次没能完成综合整理|团队汇总未完成/);
  fireEvent.click(screen.getByRole('button',{name:'查看计算依据'}));
  await waitFor(()=>expect(intoView).toHaveBeenCalledOnce());
  expect(screen.getByRole('button',{name:/回复日程核算/})).toBeTruthy();
  expect(count()).toBe(2);
  fireEvent.click(screen.getByRole('button',{name:'收起完整讨论'}));
  expect(count()).toBe(1);
  fireEvent.click(screen.getByRole('button',{name:/展开完整讨论/}));
  expect(count()).toBe(2);
});
it.each([
  ['遗漏结尾',receiptSummary.replace('，间隔不等于休息时间',''),'tool','checked_summary'],
  ['数量不同',receiptSummary.replace('130','135'),'tool','checked_summary'],
  ['专家发言',receiptSummary,'expert','checked_summary'],
  ['总控综合',receiptSummary,'tool','team_model'],
  ['无回执标记',receiptSummary.slice(receiptSummary.indexOf('\n')+2),'tool','checked_summary'],
] as const)('%s 不收起原件',(_,text,source,author)=>{
  const {container}=render(withTool(text,source,author));
  expect(container.querySelector(source==='expert'?'.group-statement':'.group-result')?.textContent)
    .toContain('相隔 130 分钟，间隔不等于休息时间。');
  expect(screen.queryByRole('button',{name:/结果见下方核对记录/})).toBeNull();
});

const reviewNote='本轮只核对时间，原安排未改。核算结果还在确认。';
const interval='散步结束后 70 分钟开饭。运动后转场预留 5 分钟，最多剩 65 分钟。\n还要看路程和准备时间。原安排没改。';
function checkingTime():SessionSnapshot {
  const {movement}=calculationProps();
  const cards:GroupThread['cards']={
    risk:{role:'risk_auditor',source:'expert',status:'draft',version:1,background:true,risk_basis:false,links:[]},
    menu:{...card,meals:[meal],source:'review',background:true},
    clock:{...movement,status:'draft',actions:[{date:meal.date,start:'17:10',end:'17:30',title:'平地散步'}],
      links:[{relation:'uses',artifact:'risk'},{relation:'uses',artifact:'menu'}]},
  };
  const review={scope:'published_menu_recheck',turn_outcome:'answer_only',validation_status:'passed',
    delivery_verified:true,recheck_only:true,changed_meals:[],changed_dates:[],
    based_on:{session_id:'prior',artifact_id:'original',artifact_version:1}};
  const menu={planning_audit:review,daily_plans:{[meal.date]:{date:meal.date,meals:[{
    meal_slot:meal.slot,meal_kind:'catalog',start_time:meal.start,end_time:meal.end,foods:['米饭'],meal_kcal:650,cost_rmb:12,
  }]}}};
  const artifacts=Object.entries(cards).map(([id,c])=>({
    expert_id:c.role,artifact_id:id,artifact_version:1,message_source:c.source,
    chat_message:id==='clock' ? interval : id==='menu' ? '已按当前条件复算上轮餐单，餐次未改动。' : '现有资料不足以确认。',
    meal_answer_check:id==='clock' ? 'unverified_intervals_or_claims' : undefined,
    structured_artifact:id==='menu' ? menu : id==='risk' ? {assessment_metadata:{mode:'model_tool_loop'}} :
      {planning_audit:{mode:'model_tool_loop',turn_outcome:'retained',changed_dates:[]},
        exercise_sessions:[{date:meal.date,start_time:'17:10',end_time:'17:30',label:'平地散步'}]},
    evidences:[],judgments:[],conflicts:[],uncertainties:id==='clock' ? ['实际可用时间取决于路程。'] : [],
  }));
  return {session_id:'demo',mode:'dynamic',status:'running',profile:{raw_text:'@行动教练 这两段之间呢？'},
    artifacts,available_menu:menu,writing:true,group_thread:{cards,addressed:['fitness_schedule'],
      reply:{...ref,session_id:'prior',artifact_id:'original',state:'published',meal,meal_date:meal.date,meal_slot:meal.slot}},
    dispatch_logs:artifacts.map((r,i)=>({step_index:i,action:'INVOKE_EXPERT',target_expert:r.expert_id,
      result_artifact_id:r.artifact_id,review_only:r.expert_id!=='fitness_schedule',coordination:{access:'consult',change:0}})),
    events:artifacts.map((payload,i)=>({event_id:i,session_id:'demo',type:'expert_message',payload})),
    conflicts:[],condition_changes:[],judgments:[],evidences:[],pending_clarification:null,final_plan:null,
  } as unknown as SessionSnapshot;
}
function reviewing(turn:SessionSnapshot,overrides:Partial<Props>={}) {
  return view({messages:[{...question,id:'old',turnSessionId:'prior',activityContext:'suggested'},
      ...groupMessages(turn,false,Date.now())],
    dispatchLogs:turn.dispatch_logs,local:true,delivery:delivery(turn,null),...overrides});
}

function injuryReview() {
  const turn=checkingTime();
  const thread=turn.group_thread!;
  delete thread.reply;
  delete thread.addressed;
  thread.cards.menu={...card};
  const [risk,menu,clock]=turn.artifacts;
  menu.message_source='expert';
  menu.chat_message='照旧步行回家吃午饭。';
  const injury={...change,content:'下楼时脚扭了，先别运动。'};
  turn.condition_changes=[{new_condition_text:injury.content,target_experts:['risk_auditor','fitness_schedule']}];
  clock.chat_message='请暂停运动并尽快就医。';
  clock.structured_artifact={exercise_sessions:[],daily_totals:{},planning_audit:{reason:'red_flag',
    red_flag_check:{tool:'check_exercise_red_flags',must_stop_exercise:true,status:'red_flag',level:'urgent'}}};
  delete thread.cards.clock.actions;
  const line:ChatMessage={...answer,id:'clock',expertId:'fitness_schedule',artifactId:'clock',content:clock.chat_message};
  const rows=[question,{...answer,content:menu.chat_message},injury,
    {...answer,id:'risk',artifactId:'risk',expertId:risk.expert_id,content:risk.chat_message},line];
  return {turn,menu,clock,rows,thread};
}

function checkedTime() {
  const turn=checkingTime();
  const thread=turn.group_thread!;
  delete thread.addressed;
  thread.reply={...ref,session_id:'then',artifact_id:'earlier',author:'fitness_schedule',state:'published'};
  thread.cards.menu.status='published';
  thread.cards.menu.reviewed_from={kind:'expert',session_id:'then',artifact_id:'meal',version:1};
  thread.cards.risk.status='opinion';
  thread.cards.clock.status='published';
  turn.status='completed';
  turn.writing=false;
  turn.final_plan={...plan,summary_markdown:'从午餐到散步还有 80 分钟，原计划不变。',meal_plan:turn.available_menu,
    exercise_and_schedule:turn.artifacts[2].structured_artifact} as unknown as SessionSnapshot['final_plan'];
  return turn;
}

it('未点名且引用原行动时，按实际复核标明原计划，核算时间不代表确认运动安全',()=>{
  const turn=checkedTime();
  const {container}=render(reviewing(turn,{status:'completed'}));
  expect(delivery(turn,null).retainedTime).toBe(true);
  expect(screen.getByRole('button',{name:/安全条件待核实.*不能据此判断运动安全/})).toBeTruthy();
  expect(screen.getByRole('button',{name:/查看原计划/})).toBeTruthy();
  expect(container.querySelector('.follow-prompts')).toBeNull();
  for(const change of [
    (t:SessionSnapshot)=>{t.group_thread!.reply!.state='withdrawn';}, t=>{t.group_thread!.reply!.unverified_risk=true;},
    t=>{t.group_thread!.cards.menu.reviewed_from=undefined;}, t=>{t.group_thread!.cards.menu.blocked=true;},
    t=>{t.group_thread!.cards.clock.links=[];}, t=>{t.artifacts[2].revised_from='revised';},
    t=>{t.artifacts[2].structured_artifact.planning_audit={turn_outcome:'retained',changed_dates:[meal.date]};},
    t=>{t.dispatch_logs[1].coordination!.change=1;}, t=>{t.condition_changes=[{}];},
    t=>{t.group_thread!.cards.menu.meals![0]={...meal,changed:true};},
    t=>{t.final_plan!.exercise_stop='暂停运动';}, t=>{t.pending_changes=['新补充'];},
  ] as Array<(turn:SessionSnapshot)=>void>) {
    const changed=checkedTime();
    change(changed);
    expect(delivery(changed,null).retainedTime,String(change)).toBe(false);
  }
});

it('插话未核对时不提前保餐，停练回执在汇总前生效，断线和展开也不能恢复旧步行指引',()=>{
  const {turn,rows,menu}=injuryReview();
  const current=delivery(turn,null);
  const pending=delivery({...turn,artifacts:[menu],condition_changes:[],pending_changes:['有补充'],activity_paused:true},null);
  const {container,rerender}=render(view({messages:rows.slice(0,3),delivery:pending,dispatchLogs:turn.dispatch_logs}));
  expect(container.textContent).toContain('原餐单待按新情况核对');
  expect(container.textContent).toContain('核对期间先别运动');
  expect(container.textContent).not.toContain('运动已暂停');
  expect(container.textContent).not.toMatch(/餐食可预览|保留|照旧步行|餐单已/);
  rerender(view({messages:rows.slice(0,4),delivery:delivery({...turn,artifacts:turn.artifacts.slice(0,2)},null)}));
  expect(container.textContent).toContain('餐食可预览');
  expect(container.textContent).not.toContain(menu.chat_message);
  rerender(view({messages:rows,delivery:current}));
  for (const phase of ['writing','open','offline']) {
    if (phase==='open') fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
    if (phase==='offline') rerender(view({messages:rows,delivery:current,connectionIssue:'连接已中断'}));
    expect(container.querySelector('.team-result.safety[role="alert"]')?.textContent)
      .toContain('运动已暂停请暂停运动并尽快就医。');
    expect(container.textContent).not.toMatch(/日程核算结果|照旧步行|餐食已单独核对/);
    expect(screen.queryByRole('button',{name:/回复日程核算/})).toBeNull();
  }
});

it('停练提示只认当轮有效的红旗工具回执，过期或矛盾的信号不得冒充安全结论',()=>{
  for (const change of [
    (t:SessionSnapshot)=>{t.superseded=['clock'];},t=>{t.pending_changes=['新补充'];},
    t=>{t.status='completed';},t=>{t.mode='round_robin';},t=>{t.immediate_alerts=['紧急'];},
    t=>{t.group_thread!.cards.clock.blocked=true;},t=>{t.group_thread!.cards.clock.version=2;},
    t=>{t.group_thread!.cards.clock.source='expert';},t=>{t.artifacts[2].message_source='expert';},
    t=>{t.artifacts[2].structured_artifact=checkingTime().artifacts[2].structured_artifact;},
    t=>{t.artifacts[2].structured_artifact.planning_audit={reason:'red_flag'};},
  ] as Array<(turn:SessionSnapshot)=>void>) {
    const {turn}=injuryReview();
    change(turn);
    expect(delivery(turn,null).stopCheck,String(change)).toBeUndefined();
  }
  const {turn,rows}=injuryReview();
  const {container}=render(view({messages:rows,delivery:delivery(turn,null),sessionId:'different'}));
  expect(container.querySelector('.team-result.safety')).toBeNull();
});

it('运动条件复核期间，补充的引用及专家依赖也不能带回旧建议，仍保留核对后的安全提醒',()=>{
  const {turn,rows,thread,clock}=injuryReview();
  thread.change_replies={0:{...ref,excerpt:'照旧步行回家吃午饭。'}};
  thread.cards.risk.links=[{relation:'uses',artifact:'menu'}];
  const {container}=render(view({messages:rows,delivery:delivery(turn,null)}));
  expect(container.querySelector('.own-quote')?.textContent).not.toContain('照旧步行');
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.querySelector('[data-relation=uses]')?.textContent).toContain('请勿沿用');
  expect(container.textContent).not.toContain('照旧步行');
  expect(container.querySelector('.team-result.safety')?.textContent).toContain(clock.chat_message);
});

it('仅在餐食经独立核准后说明运动暂停、就医与追问入口，计划入口只打开用餐内容',()=>{
  const {turn,rows,thread}=injuryReview();
  turn.status='completed';
  turn.writing=false;
  thread.cards.menu.status='published';
  thread.cards.clock.status='held';
  turn.final_plan={...plan,exercise_stop:'请暂停运动并及时就医。',independent_meals:true,meal_plan:turn.available_menu,
    uncertainty_clinic_list:['如无法负重请及时就医。'],summary_markdown:'请暂停运动并及时就医。\n\n餐食照旧。'} as unknown as SessionSnapshot['final_plan'];
  const onOpenDrawer=vi.fn();
  const {container}=render(view({messages:rows,delivery:delivery(turn,null),status:turn.status,onOpenDrawer}));
  expect(container.textContent).toContain('运动已暂停 · 请及时就医');
  expect(screen.getByPlaceholderText(/可以继续追问/)).toBeTruthy();
  expect(container.textContent).not.toContain('照旧步行');
  fireEvent.click(screen.getByRole('button',{name:/餐食已单独核对，查看餐单/}));
  expect(onOpenDrawer).toHaveBeenLastCalledWith('plan');
  expect(screen.getByRole('button',{name:/查看就医提醒与依据/})).toBeTruthy();
});

it('汇总后仅展示服务端明确采纳的紧急条件，提醒页可核对来源，旧运动正文不可恢复',()=>{
  const {turn,rows,thread,clock}=injuryReview();
  turn.status='completed';
  turn.writing=false;
  const notice='特定症状应立即就医。';
  const hidden='旧活动安排不可回显。';
  thread.cards.clock.status='held';
  thread.cards.clock.urgent_notice=notice;
  clock.chat_message=hidden+notice;
  rows.at(-1)!.content=clock.chat_message;
  const reference={id:'activity-sprain',status:'catalog',title:'急性损伤参考',organization:'NHS',
    url:'https://www.nhs.uk/conditions/sprains-and-strains/'};
  clock.structured_artifact.planning_audit={reason:'red_flag',health_references:[reference]};
  turn.judgments=[{node_id:'stop',status:'ADOPTED',artifact_version:1,owner:'fitness_schedule',claim:'停练',
    topic:'运动安全红旗',evidence_ids:['verified']}];
  turn.final_plan={...plan,exercise_stop:'先暂停运动。',adopted_judgment_ids:['stop'],summary_markdown:'先暂停运动。',
    uncertainty_clinic_list:['需要及时就医。']} as unknown as SessionSnapshot['final_plan'];
  const checked=delivery(turn,null);
  const {container,rerender}=render(view({messages:rows,delivery:checked,status:turn.status}));
  expect(container.querySelector('.urgent-signs[role=alert]')?.textContent).toBe(notice);
  expect(container.textContent).not.toMatch(/旧活动安排不可回显|日程核算/);
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.textContent).not.toContain(hidden);
  rerender(<Notes result={checked}/>);
  expect(screen.getByText('就医提醒')).toBeTruthy();
  expect(screen.getByText(notice)).toBeTruthy();
  expect(screen.queryByText('还需确认')).toBeNull();
  expect(screen.getByRole('link',{name:/急性损伤参考/}).getAttribute('href')).toBe(reference.url);
  for(const change of [
    (t:SessionSnapshot)=>{t.group_thread!.cards.clock.blocked=true;},
    t=>{delete t.group_thread!.cards.clock.urgent_notice;},t=>{t.artifacts[2].chat_message='不相符';},
    t=>{t.group_thread!.cards.clock.version=3;}, t=>{t.judgments[0].status='STALE';},
    t=>{t.final_plan!.adopted_judgment_ids=[];}, t=>{t.pending_changes=['新情况'];},
    t=>{t.immediate_alerts=['另一条紧急提醒'];},t=>{t.superseded=['clock'];},
  ] as Array<(turn:SessionSnapshot)=>void>) {
    const changed=structuredClone(turn);
    change(changed);
    expect(delivery(changed,null).stopDetail,String(change)).toBeUndefined();
  }
});

it('未完成的日程核算注明待确认，预览只强调最终余量，完整记录仍能逐项复算',()=>{
  const turn=checkingTime();
  turn.artifacts[2].chat_message=margins;
  const {container}=render(reviewing(turn));
  const preview=container.querySelector('.group-result')!;
  expect(preview.textContent).toContain('日程核算 · 待确认');
  expect(preview.textContent).toContain('餐前准备按计划估计预留');
  expect(preview.querySelector('strong')?.textContent).toBe('饭后的间隔更紧。');
  expect(preview.textContent).not.toContain('53 分钟');
  expect(preview.textContent).toContain('最多剩 41 分钟');
  expect(screen.getByRole('button',{name:/安全条件待核实.*不能据此判断运动安全/})).toBeTruthy();
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.textContent).toContain('53 分钟');
  expect(container.textContent).toContain('原安排没改。');
});

it('核对时间时合并重复状态，保留路程限制、安全边界、停止和回复，展开仍见原始草稿',()=>{
  const turn=checkingTime();
  const {container}=render(reviewing(turn));
  expect(screen.getAllByText(reviewNote)).toHaveLength(1);
  expect(container.textContent).not.toMatch(/尚未发布|原安排没改|先看已核算的餐食|请先别照旧运动|照常运动/);
  expect(container.querySelector('.group-result .group-prose')?.textContent).toBe(interval.replace('原安排没改。',''));
  for (const name of [/安全条件待核实/,/暂停接收/,/停止本轮/,/回复日程核算/])
    expect(screen.getByRole('button',{name})).toBeTruthy();
  fireEvent.click(screen.getByRole('button',{name:/安全条件待核实/}));
  expect(container.textContent).toContain('不能作为运动许可');
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.textContent).toContain('行动安排 · 1 项尚未发布');
  expect(container.textContent).toContain('路程和准备时间。原安排没改。');
  expect(container.textContent).toContain('平地散步');
});

it('跨轮餐次须有复核指针，核验后的专家原话不删尾句，也不改署名',()=>{
  const turn=checkingTime(), pointer=turn.group_thread!.reply!;
  pointer.session_id='earlier';
  expect(delivery(turn,null).timeReview).toBeUndefined();
  pointer.reviewed_unchanged=true;
  turn.group_thread!.cards.clock.source='expert';
  turn.artifacts[2].message_source='expert';
  turn.artifacts[2].meal_answer_check='verified';
  const {container}=render(reviewing(turn));
  expect(screen.getByText(reviewNote)).toBeTruthy();
  expect(container.querySelector('.group-statement .group-prose')?.textContent).toBe(interval);
  expect(screen.getByRole('button',{name:/回复行动教练/})).toBeTruthy();
});

it('时间复核仅接受完整的本轮只读证据，改排、错餐、风险、冲突、故障或插话均保留原状态',()=>{
  const reject:((t:SessionSnapshot)=>void)[]=[
    t=>{t.status='completed';},t=>{t.status='failed';},t=>{t.profile.health_flags=['待核实'];},
    t=>{t.group_thread!.cards.menu.meals=[meal,meal];},t=>{t.group_thread!.cards.menu.meals=[{...meal,start:'16:00'}];},
    t=>{t.group_thread!.reply!.state='held';},t=>{t.group_thread!.cards.menu.meals=[{...meal,changed:true}];},
    t=>{t.group_thread!.cards.clock.blocked=true;},t=>{t.group_thread!.cards.clock.links.push({relation:'conflict'});},
    t=>{t.artifacts[0].structured_artifact.redlines=['暂停'];},t=>{t.artifacts[1].revised_from='old';},
    t=>{t.artifacts[2].structured_artifact.planning_audit={mode:'model_tool_loop',turn_outcome:'retained',changed_dates:[meal.date]};},
    t=>{t.artifacts[2].meal_answer_check='no_model_answer';},t=>{t.artifacts[2].delivery_review_required=true;},
    t=>{t.dispatch_logs[1].coordination!.access='professional';},t=>{t.dispatch_logs[1].result_artifact_id='other';},
    t=>{t.dispatch_logs[2].action='INCREMENTAL_REPLAN';},t=>{t.events[2].type='error';},
    t=>{t.pending_changes=['更新'];},t=>{t.condition_changes=[{}];},t=>{t.group_thread!.waiting=[{}];},
    t=>{t.activity_paused=true;},t=>{t.safety_interrupted=true;},t=>{t.immediate_alerts=['暂停运动'];},
  ];
  for (const change of reject) {
    const turn=checkingTime();
    change(turn);
    expect(delivery(turn,null).timeReview,String(change)).toBeUndefined();
  }
});

it('消息比快照更新、临时停练、断线或停止时不沿用时间复核的简化状态',()=>{
  const turn=checkingTime(), current=delivery(turn,null);
  const {container,rerender}=render(reviewing(turn));
  expect(container.textContent).toContain(reviewNote);
  for (const override of [{connectionIssue:'连接已中断'},{stopping:true},{sessionId:'different'},
      {dispatchLogs:[...turn.dispatch_logs,decision]}, {messages:[...groupMessages(turn,false,1),change]}]) {
    rerender(reviewing(turn,override));
    expect(container.textContent).not.toContain(reviewNote);
    expect(container.textContent).toContain('具体餐时等会诊完成后再确认');
  }
  rerender(reviewing(turn,{delivery:{...current,activityPaused:true,preview:false}}));
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.textContent).not.toContain(reviewNote);
  expect(container.textContent).not.toContain('最多剩 65 分钟');
  expect(container.textContent).toContain('相关建议已暂停');
  rerender(reviewing(turn,{delivery:delivery(turn,null,['请暂时停止运动'])}));
  expect(screen.queryByRole('button',{name:/完整讨论/})).toBeNull();
  expect(container.textContent).toContain('请暂时停止运动');
  expect(container.textContent).not.toContain('最多剩 65 分钟');
  expect(container.textContent).not.toContain(reviewNote);
});

// 仅用合成回执模拟协议边界。原始事件与获准公开的内容刻意不同，以便发现任意回流。
const publicCard=(role:GroupCard['role'],public_text:string,fields:Partial<GroupCard>={}):GroupCard=>({
  role,source:'expert',status:'opinion',verification:'opinion',version:1,discussion:true,links:[],public_text,...fields,
});
const discussionRows=(thread:GroupThread):ChatMessage[]=>[question,...Object.entries(thread.cards).map(([id,c])=>({
  ...answer,id,artifactId:id,expertId:c.role,version:c.version,revised:c.version>1,content:'未公开事件 '+id,
}))];

it('从同版发言显示专家点名和回复，撤回后隐藏点名',()=>{
  const thread:GroupThread={protocol:2,cards:{
    a:publicCard('nutritionist','能核一下转场时间吗？',{mention:'fitness_schedule'}),
    b:publicCard('fitness_schedule','中间还需要留出步行时间。',{reference_only:true,links:[{relation:'response',artifact:'a'}]}),
  }};
  const show=()=>view({...done(thread),messages:discussionRows(thread)});
  const {container,rerender}=render(show());
  expect(container.querySelector('.peer-mention')?.textContent).toBe('@行动教练');
  expect(container.textContent).toContain('一般参考 · 未发布计划');
  expect(container.querySelector('.group-quote')?.textContent).toContain('营养师');
  thread.cards.a.blocked=true;
  rerender(show());
  expect(container.querySelector('.peer-mention')).toBeNull();
});

it('修订后能从引用读出冲突与处理结果，旧稿未获准的餐时和正文不能从预览回流',()=>{
  const thread:GroupThread={protocol:2,cards:{
    old:publicCard('nutritionist','已失效的旧方案。',{status:'replaced',verification:'withheld',meals:[meal]}),
    check:publicCard('fitness_schedule','去上课的路程还没算进去。',{status:'replaced',verification:'draft',
      links:[{relation:'conflict',artifact:'old',meal}]}),
    new:publicCard('nutritionist','已留出转场时间。',{status:'published',verification:'verified',version:2,
      meals:[{...meal,start:'17:00',end:'17:30'}],links:[{relation:'response',artifact:'check',resolved:true},
        {relation:'revision',artifact:'old'}]}),
  }};
  const show=()=>view({...done(thread),messages:discussionRows(thread)});
  const {container,rerender}=render(show());
  const quote=(relation:string)=>container.querySelector('.group-quote[data-relation="'+relation+'"]')?.textContent;
  expect(quote('conflict')).toContain('晚餐的时间冲突');
  expect(quote('response')).toContain('已解决当时的冲突');
  expect(container.textContent).toContain('第1版已被修订');
  expect(container.textContent).not.toMatch(/已失效的旧方案|未公开事件|18:40|相关建议已暂停/);
  thread.cards.new.links[0].resolved=false;
  rerender(show());
  expect(quote('response')).not.toContain('已解决');
  thread.cards.check.blocked=true;
  rerender(show());
  expect(quote('response')).toBeUndefined();
  expect(container.textContent).not.toContain('去上课的路程');
});

it('三位专家和再次回应均按事件完整显示，只把逐字相同的总答合并到对应发言',async()=>{
  const first='我先给晚饭留半小时，想请教练核对结束时间。';
  const feedback='晚自习在另一栋楼，转场时间还没算进去。';
  const changed='你说得对，我把晚餐往前调，食材保留。';
  const publication:GroupThread={protocol:2,cards:{
    risk:publicCard('risk_auditor','体温还没有实测数值。',{pending_check:true}),
    before:publicCard('nutritionist',first,{status:'replaced',verification:'draft',meals:[meal]}),
    coach:publicCard('fitness_schedule',feedback,{links:[{relation:'response',artifact:'before'}]}),
    after:publicCard('nutritionist',changed,{version:2,links:[{relation:'response',artifact:'coach'},
      {relation:'revision',artifact:'before'}]}),
  }};
  const onReplyChange=vi.fn(),clipboard=vi.fn(async()=>{});
  Object.defineProperty(navigator,'clipboard',{value:{writeText:clipboard},configurable:true});
  try {
    const state=done(publication).delivery!;
    const {container}=render(view({status:'completed',messages:discussionRows(publication),onReplyChange,
      delivery:{...state,plan:{...state.plan!,summary_markdown:changed}}}));
    const check=()=>{
      expect(Array.from(container.querySelectorAll('.group-statement .group-prose'),n=>n.textContent)).toEqual([
        publication.cards.risk.public_text,first,feedback,changed,
      ]);
      expect(container.textContent).not.toContain('未公开事件');
      expect(container.textContent).toContain('原建议已调整，请勿沿用');
      expect(container.textContent).toContain('部分信息待核实');
      expect(container.querySelector('.entry-summary')).toBeNull();
      expect(container.querySelector('[data-message="before"] [aria-label^="复制"]')).toBeNull();
      expect(container.querySelector('[data-message="risk"] [aria-label^="复制"]')).toBeNull();
      expect(container.querySelector('[data-message="coach"] .group-quote')?.textContent).not.toContain(first);
      expect(container.querySelector('[data-message="after"] .group-quote')?.textContent).toContain(feedback);
    };
    check();
    fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
    check();
    fireEvent.click(screen.getByRole('button',{name:'回复营养师第2版'}));
    expect(onReplyChange).toHaveBeenLastCalledWith(expect.objectContaining({excerpt:changed,
      target:{kind:'expert',session_id:'demo',artifact_id:'after',version:2}}));
    fireEvent.click(screen.getByRole('button',{name:'复制营养师回复'}));
    await waitFor(()=>expect(clipboard).toHaveBeenCalledWith(changed));
  } finally {Reflect.deleteProperty(navigator,'clipboard');}
});

it('缺卡、缺字段、错身份、空白、撤回或核验配对不符，不能从摘要、发送引用和完整讨论读到事件原文',()=>{
  const source=publicCard('nutritionist','不应公开');
  const rows=[question,{...answer,content:'未公开的原文'},change];
  const subject=(candidate?:GroupCard)=>{
    const thread:GroupThread={protocol:2,cards:candidate ? {menu:candidate}:{},
      change_replies:{0:{...ref,source:'expert',state:'opinion',excerpt:'不应公开的旧引文'}}};
    const state=done(thread).delivery!;
    return view({status:'completed',messages:rows,
      delivery:{...state,plan:{...state.plan!,reply_source:'expert',summary_markdown:rows[1].content}}});
  };
  const {container,rerender}=render(subject());
  for (const fields of [undefined, {role:'fitness_schedule'},{version:2},{verification:undefined},
    {public_text:undefined},{public_text:' '},{blocked:true},{verification:'withheld'},
    {status:'published'},{status:'held'},{status:'withdrawn'},{status:'replaced'}] as Array<Partial<GroupCard>|undefined>) {
    rerender(subject(fields && {...source,...fields}));
    const button=screen.queryByRole('button',{name:'展开完整讨论'});
    if (button) fireEvent.click(button);
    expect(container.textContent).not.toMatch(/未公开|不应公开/);
    expect(container.querySelector('[aria-label^="复制"]')).toBeNull();
    expect(container.querySelector('.own-quote')?.textContent).toContain('查看原消息');
  }
});

it('局部待核实可见，不通过预览、引用和跨轮依赖冒充已确认的建议',()=>{
  const thread:GroupThread={protocol:2,cards:{
    menu:publicCard('nutritionist','豆腐也可以，但请先确认。',{pending_check:true}),
    coach:publicCard('fitness_schedule','我等你确认后再看训练日期。',{links:[{relation:'uses',artifact:'menu'}]}),
  }};
  const prior:ChatMessage={...question,turnSessionId:'demo',thread};
  const reply={...ref,state:'opinion' as const,excerpt:'不应公开的旧引文'};
  const next={...question,id:'next',content:'＠健康顾问 怎么看？'};
  const {container}=render(view({...done({protocol:2,cards:{},reply}),sessionId:'next',
    messages:[prior,...discussionRows(thread).slice(1),next],
    reply:{target:reply,status:'opinion',author:'营养师',origin:'nutritionist',source:'expert',excerpt:'不应公开的预览'}}));
  expect(container.textContent).not.toMatch(/未公开事件|不应公开/);
  expect(container.querySelector('.group-prose')?.textContent).toContain('豆腐也可以');
  for(const name of ['.group-quote[data-relation="uses"]','.own-quote','.reply-detail']) {
    expect(container.querySelector(name)?.textContent).toContain('待核实');
    expect(container.querySelector(name)?.textContent).not.toContain('豆腐也可以');
  }
  expect(container.querySelector('.group-mention')?.textContent).toBe('＠健康顾问');
});

it('停练时仅保留同轮获准的非行动咨询，不展示候选日程、旧指引和混合草案',()=>{
  const thread:GroupThread={protocol:2,cards:{
    risk:publicCard('risk_auditor','相关活动需要暂停。',{pending_check:true}),
    food:publicCard('nutritionist','餐食可以另行核对。'),
    activity:publicCard('fitness_schedule','不应显示的行动建议。'),
    draft:publicCard('nutritionist','不应显示的草稿。',{status:'draft',verification:'draft',version:2}),
  }};
  const state=done(thread).delivery!;
  const {container}=render(view({status:'completed',messages:discussionRows(thread),
    delivery:{...state,activityContext:'stopped',safetyFirst:true,plan:{...state.plan!,exercise_stop:'运动已暂停'}}}));
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  expect(container.textContent).toContain('相关活动需要暂停');
  expect(container.textContent).toContain('餐食可以另行核对');
  expect(container.textContent).toContain('运动已暂停');
  expect(container.textContent).not.toMatch(/未公开事件|不应显示/);
});

function pausedConsultation():SessionSnapshot {
  const thread:GroupThread={protocol:2,cards:{
    risk:publicCard('risk_auditor','体温还需要确认。',{pending_check:true}),
    menu:publicCard('nutritionist','先核对饮食条件。',{pending_check:true}),
    coach:publicCard('fitness_schedule','先停下训练，等情况明确后再评估。',{pending_check:true,
      links:[{relation:'response',artifact:'risk'}]}),
  }};
  const artifacts=Object.entries(thread.cards).map(([id,c])=>({
    expert_id:c.role,artifact_id:id,artifact_version:1,message_source:'expert',chat_message:'不能从事件恢复的原稿',
    evidences:[],judgments:[],conflicts:[],uncertainties:[],
    structured_artifact:id==='coach' ? {exercise_sessions:[],weekly_schedule_slots:[],daily_totals:{},
      planning_audit:{mode:'model_tool_loop',reason:'consultation',scope:'no_plan'}} : {},
  }));
  return {session_id:'demo',mode:'dynamic',status:'completed',profile:{raw_text:'今天三餐和运动怎么办？'},
    artifacts,group_thread:thread,pending_clarification:null,condition_changes:[],conflicts:[],evidences:[],judgments:[],
    events:artifacts.map((payload,i)=>({event_id:i,session_id:'demo',type:'expert_message',timestamp:'',payload})),
    dispatch_logs:artifacts.map((r,i)=>({step_index:i,action:'INVOKE_EXPERT',target_expert:r.expert_id,reason:'',timestamp:'',
      result_artifact_id:r.artifact_id,review_only:false,coordination:{access:'consult'}})),
    final_plan:{...plan,uncertainty_clinic_list:['需要核实'],quarantine_notes:['无关资料已隔离']}};
}

function openPausedConsultation(turn:SessionSnapshot, notice=false) {
  return unpackHistory({turns:[turn],record:{mode:'team',chatMode:'dynamic',status:'completed',expertId:'nutritionist',
    title:'历史咨询',createdAt:1,updatedAt:2,messages:[],id:'local',sessionId:turn.session_id,archived:true,
    exercisePaused:true,safetyNotice:notice}});
}

it('历史停练索引不吞掉同轮只读意见，默认和完整讨论保持公开正文，旧行动及引用仍受限',()=>{
  const turn=pausedConsultation(), saved=openPausedConsultation(turn);
  const result=delivery(saved.snapshot!,null);
  expect(result.activityContext).toBe('stopped');
  expect(result.sessions).toEqual([]);
  expect(result.fitness).toBeNull();
  const prior:GroupThread={protocol:2,cards:{coach:publicCard('fitness_schedule','早先的行动不能恢复。',
    {status:'published',verification:'verified',actions:[{title:'旧动作',start:'07:00',end:'07:30'}]})}};
  const rows=discussionRows(prior);
  rows[0]={...rows[0],turnSessionId:'older',thread:prior,activityContext:'suggested'};
  const props:Partial<Props>={status:'completed',messages:[...rows,...saved.messages],delivery:result,
    reply:{target:{kind:'expert',session_id:'demo',artifact_id:'coach',version:1},author:'行动教练',
      origin:'fitness_schedule',status:'opinion',source:'expert',excerpt:'不应恢复的预览'}};
  const {container,rerender}=render(view({...props,delivery:delivery(turn,null),messages:groupMessages(turn,false,1)}));
  const published=()=>Array.from(container.querySelectorAll('.group-statement .group-prose'),n=>n.textContent);
  const expected=Object.values(turn.group_thread!.cards).map(c=>c.public_text);
  expect(published()).toEqual(expected);
  rerender(view(props));
  const check=()=>{
    expect(published()).toEqual(expected);
    expect(container.textContent).not.toMatch(/早先的行动|旧动作|不应恢复的预览|不能从事件恢复|相关建议已暂停/);
    expect(container.querySelector('.reply-preview')?.textContent).not.toContain('先停下训练');
    expect(container.querySelector('.reply-preview')?.textContent).toContain('已暂停');
    expect(screen.queryByRole('button',{name:'复制行动教练回复'})).toBeNull();
    expect(screen.queryByRole('button',{name:'回复行动教练第1版'})).toBeNull();
    expect(container.querySelectorAll('.group-heading em')?.length).toBeGreaterThan(0);
    expect(screen.getAllByText('部分信息待核实')).toHaveLength(1);
  };
  check();
  fireEvent.click(screen.getAllByRole('button',{name:'展开完整讨论'}).at(-1)!);
  check();
});

it('暂缓期的插话与召回按新版本逐条展示，实时、重开和继续追问一致',()=>{
  const turn=pausedConsultation(), thread=turn.group_thread!;
  thread.activity_hold=true;
  const old=thread.cards.coach;
  thread.cards.coach={...old,public_text:'已经作废的旧安排。',status:'replaced',verification:'draft'};
  thread.cards.update=publicCard('fitness_schedule','那就请搭档搬箱子，你负责对账。',{
    version:2,links:[{relation:'revision',artifact:'coach'}]});
  thread.cards.food=publicCard('nutritionist','我赞成分工，这样也能留出吃饭的空档。',{
    version:2,links:[{relation:'response',artifact:'update'}]});
  turn.condition_changes=[{new_condition_text:'我手腕不太舒服。'}];
  turn.final_plan!.reply_source='checked_summary';
  const rows=discussionRows(thread);
  rows.splice(4,0,{id:'changed',role:'condition',createdAt:2,changeIndex:0,content:'我手腕不太舒服。'});
  const result=delivery(turn,null);
  expect(result.activityContext).toBe('stopped');
  const {container,rerender}=render(view({status:'completed',messages:rows,delivery:result}));
  const check=()=>{
    expect(container.textContent).toContain(thread.cards.update.public_text!);
    expect(container.textContent).toContain(thread.cards.food.public_text!);
    expect(container.textContent).not.toMatch(/已经作废的旧安排|未公开事件/);
  };
  check();
  rerender(view({status:'running',messages:rows,showingPrevious:true,
    delivery:delivery({...turn,status:'running',final_plan:null},null)}));
  check();
  rerender(view({status:'completed',messages:rows,delivery:delivery(openPausedConsultation(turn).snapshot!,null)}));
  check();
  rows[0]={...rows[0],turnSessionId:'demo',thread,activityContext:'stopped'};
  rerender(view({...done({protocol:2,cards:{}}),sessionId:'next',messages:[...rows,{...question,id:'next'}]}));
  check();
});

it('当前停练咨询的安全复核显示原有核对状态，不把工作台仍显示上轮误作当前发言失效',()=>{
  const turn=pausedConsultation(), thread=turn.group_thread!;
  thread.activity_hold=true;
  Object.assign(thread.cards.risk,{background:true,risk_basis:false});
  const {container}=render(view({status:'running',messages:discussionRows(thread),showingPrevious:true,
    delivery:delivery({...turn,status:'running',final_plan:null},null)}));
  expect(container.textContent).toContain('安全条件待核实');
  expect(container.textContent).toContain(thread.cards.coach.public_text!);
  expect(container.textContent).not.toMatch(/未公开事件|相关建议已暂停/);
});

it('历史停练只读意见须有本轮同版公开授权，实际停练、变更、缺证、候选行动或撤回均不恢复',()=>{
  const blocked:((t:SessionSnapshot)=>void)[]=[
    t=>{t.final_plan!.exercise_stop='暂停';},t=>{t.final_plan!.reply_source='safety';},
    t=>{t.activity_paused=true;},t=>{t.immediate_alerts=['暂停运动'];},t=>{t.condition_changes=[{}];},
    t=>{t.pending_changes=['新情况'];},t=>{t.superseded=['coach'];},t=>{t.group_thread!.waiting=[{}];},
    t=>{t.group_thread!.cards.coach.verification='withheld';},t=>{t.group_thread!.cards.coach.status='held';},
    t=>{t.group_thread!.cards.coach.background=true;},t=>{t.group_thread!.cards.coach.blocked=true;},
    t=>{t.group_thread!.cards.coach.actions=[{title:'旧动作',start:'07:00',end:'07:30'}];},
    t=>{t.artifacts[2].structured_artifact.exercise_sessions=[{}];},
    t=>{t.artifacts[2].structured_artifact.planning_audit={scope:'period',reason:'consultation'};},
    t=>{t.dispatch_logs[2].coordination!.access='professional';},t=>{t.dispatch_logs[2].result_artifact_id='other';},
    t=>{t.events[2].session_id='other';},t=>{t.events.push(t.events[2]);},t=>{t.events[2].payload.artifact_version=2;},
  ];
  for (const change of blocked) {
    const turn=pausedConsultation();
    change(turn);
    expect(delivery(openPausedConsultation(turn).snapshot!,null).archivedOpinion,String(change)).toBeUndefined();
  }
  expect(delivery(openPausedConsultation(pausedConsultation(),true).snapshot!,null).archivedOpinion).toBeUndefined();
});

it('同轮多条待核实只在可见专家中提示一次，优先健康顾问，展开和回复保持同一署名',()=>{
  const thread:GroupThread={protocol:2,cards:{
    menu:publicCard('nutritionist','餐食先保留。',{pending_check:true}),
    risk:publicCard('risk_auditor','还缺一项资料。',{pending_check:true}),
    coach:publicCard('fitness_schedule','等你确认后再看日期。',{pending_check:true,
      links:[{relation:'response',artifact:'risk'}]}),
  }};
  const onReplyChange=vi.fn();
  const doneView=()=>view({...done(thread),messages:discussionRows(thread),onReplyChange});
  const {container,rerender}=render(doneView());
  const check=(name:string)=>{
    const headings=Array.from(container.querySelectorAll('.group-heading')).filter(el=>el.textContent?.includes('部分信息待核实'));
    expect(headings).toHaveLength(1);
    expect(headings[0].querySelector('b')?.textContent).toBe(name);
    expect(container.querySelector('.group-statement [aria-label^="复制"]')).toBeNull();
  };
  check('健康顾问');
  expect(container.querySelector('.group-members')?.getAttribute('title')).toContain('健康顾问');
  expect(container.querySelector('.group-quote')?.textContent).toContain('健康顾问：待核实');
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  check('健康顾问');
  fireEvent.click(screen.getByRole('button',{name:'回复健康顾问第1版'}));
  expect(onReplyChange).toHaveBeenLastCalledWith(expect.objectContaining({author:'健康顾问',origin:'risk_auditor'}));
  thread.cards.risk={...thread.cards.risk,status:'withdrawn',verification:'withheld',public_text:''};
  rerender(doneView());
  check('营养师');
});

it('健康顾问在新协议进度、原件和跨轮已发送引用中保持同名，旧点名原文不变',()=>{
  const step:DispatchEvent={...decision,action:'INVOKE_EXPERT',target_expert:'risk_auditor',
    assignment:'先核对安全条件',review_only:true};
  const thread:GroupThread={protocol:2,cards:{risk:publicCard('risk_auditor','先等你确认。')}};
  const {container,rerender}=render(view({delivery:{...delivery(null,null),thread},dispatchLogs:[step]}));
  expect(container.querySelector('.live-progress')?.textContent).toContain('后台复核 · 健康顾问');
  rerender(view({delivery:{...delivery(null,null),thread},dispatchLogs:[{...step,outcome:'已返回'}]}));
  expect(container.querySelector('.live-progress')?.textContent).toContain('上一步 · 健康顾问');
  const reply={...ref,author:'risk_auditor' as const,artifact_id:'risk',state:'opinion' as const,excerpt:'旧预览'};
  rerender(view({...done({protocol:2,cards:{},reply}),sessionId:'next',
    messages:[{...question,turnSessionId:'demo',thread},...discussionRows(thread).slice(1),
      {...question,id:'next',content:'@风控专家 再说说？'}]}));
  expect(container.querySelector('.group-heading b')?.textContent).toBe('健康顾问');
  expect(container.querySelector('.own-quote')?.textContent).toBe('健康顾问：先等你确认。');
  expect(container.querySelector('.group-mention')?.textContent).toBe('@风控专家');
});

it('原件撤回后，缓存里的旧餐时、菜名和摘录不能从草稿或已发送引用回流',()=>{
  const thread:GroupThread={protocol:2,cards:{
    menu:publicCard('nutritionist','已核对的晚餐。',{status:'published',verification:'verified',
      meals:[{...meal,title:'新餐名'}]}),
  }};
  const cached={...meal,start:'16:00',end:'16:30',title:'旧餐名'};
  const reply={...ref,state:'published' as const,meal_date:meal.date,meal_slot:meal.slot,meal:cached,excerpt:'旧引文'};
  const show=()=>view({...done({protocol:2,cards:{},reply}),sessionId:'next',
    messages:[{...question,turnSessionId:'demo',thread},...discussionRows(thread).slice(1),{...question,id:'next'}],
    reply:{target:reply,meals:[cached],status:'published',author:'营养师',origin:'nutritionist',source:'expert',excerpt:'旧引文'}});
  const {container,rerender}=render(show());
  expect(container.querySelector('.reply-detail')?.textContent).toContain('新餐名');
  expect(container.textContent).not.toMatch(/16:00|旧餐名|旧引文/);
  thread.cards.menu={...thread.cards.menu,status:'withdrawn',verification:'withheld',public_text:''};
  rerender(show());
  expect(container.querySelector('.reply-detail')?.textContent).toContain('餐次已失效');
  expect(container.textContent).not.toMatch(/16:00|18:40|旧餐名|新餐名|旧引文/);
});

it('缺失专家直答时给出单独的系统说明，不用未发布的摘要代答',()=>{
  const state=done({protocol:2,cards:{}}).delivery!;
  const {container}=render(view({status:'completed',messages:[question,answer],
    delivery:{...state,plan:{...state.plan!,reply_source:'expert',summary_markdown:'未核准的内容'}}}));
  expect(container.querySelector('.history-note')?.textContent).toContain('没有可核对的公开原答');
  expect(container.textContent).not.toMatch(/未核准|第一版草稿/);
  expect(container.querySelector('.group-statement,.entry-summary,[aria-label^="复制"]')).toBeNull();
});

it('停练工具回执采用同轮唯一公开原件，缺失、撤回或重复事件不再替代等待提示',()=>{
  const {turn,rows,thread}=injuryReview();
  thread.protocol=2;
  const advice='这轮运动已暂停，请先核对情况。';
  thread.cards.clock={...thread.cards.clock,verification:'draft',public_text:advice};
  const current=delivery(turn,null);
  expect(current.stopCheck?.advice).toBe(advice);
  const {container,rerender}=render(view({messages:rows,delivery:current}));
  expect(container.querySelector('.team-result.safety')?.textContent).toContain(advice);
  expect(container.textContent).not.toContain('请暂停运动并尽快就医。');
  rerender(view({messages:rows.slice(0,-1),delivery:current}));
  expect(container.textContent).toContain('核对期间先别运动');
  expect(delivery({...turn,events:[...turn.events,turn.events[2]]},null).stopCheck).toBeUndefined();
  thread.cards.clock.public_text='';
  thread.cards.clock.verification='withheld';
  expect(delivery(turn,null).stopCheck).toBeUndefined();
  rerender(view({messages:rows,delivery:delivery(turn,null)}));
  expect(container.textContent).toContain('核对期间先别运动');
  expect(container.textContent).not.toContain('请暂停运动并尽快就医。');
});

it('部分餐时待定时原话带警示，整卡不复制，不把候选时刻摘到引用或回复中，其他餐位照常可用',()=>{
  const pending={...meal,start:'16:00',end:'16:30',pending:true};
  const checked={...meal,date:'2099-01-06',title:'已核对的晚餐'};
  const text='原先选的是 16:00–16:30，具体时间还要协调。';
  const notice='餐食已核对，部分餐时待定';
  const menu=publicCard('nutritionist',text,{status:'published',verification:'partial',meals:[pending,checked]});
  const thread:GroupThread={protocol:2,cards:{menu,
    coach:publicCard('fitness_schedule','要等餐时确认。',{links:[{relation:'response',artifact:'menu'}]})}};
  const onReplyChange=vi.fn();
  const show=(reply?:Props['reply'])=>view({...done(thread),messages:discussionRows(thread),onReplyChange,reply});
  const {container,rerender}=render(show());
  const original=()=>container.querySelector('[data-message="menu"]')!;
  const check=()=>{
    expect(original().querySelector('[role="note"] strong')?.textContent).toBe(notice);
    expect(original().querySelector('.group-prose')?.textContent).toContain(text);
    expect(original().textContent).not.toContain('已核对发布');
    expect(original().querySelector('[aria-label^="复制"]')).toBeNull();
    expect(original().querySelector('.group-version')?.textContent).not.toContain('16:00');
    expect(original().querySelector('.group-version')?.textContent).toContain('餐时待定');
    expect(original().querySelector('.group-version')?.textContent).toContain('18:40–19:10');
    expect(container.querySelector('.group-quote')?.textContent).toContain(notice);
  };
  check();
  fireEvent.click(screen.getByRole('button',{name:'展开完整讨论'}));
  check();
  fireEvent.click(screen.getByRole('button',{name:'回复营养师第1版'}));
  const draft=onReplyChange.mock.calls[0][0];
  expect(draft.excerpt).toBe(notice);
  expect(JSON.stringify(draft)).not.toContain('16:00');
  rerender(show(draft));
  expect(container.querySelector('.reply-detail')?.textContent).toContain(notice);
  for (const selected of [pending,checked]) {
    fireEvent.click(original().querySelector<HTMLButtonElement>('[data-meal="'+selected.date+'/dinner"] button')!);
    const choice=onReplyChange.mock.calls.at(-1)![0];
    expect(choice.target).toMatchObject({meal_date:selected.date,meal_slot:'dinner'});
    rerender(show(choice));
    const preview=container.querySelector('.reply-preview')!;
    expect(preview.textContent).not.toContain('16:00');
    expect(preview.querySelector('.reply-detail')?.textContent).toContain(selected.pending ? '时间待定，仅供追问' : '18:40–19:10');
  }
  const prior={...question,turnSessionId:'demo',thread};
  const pointer={date:pending.date,slot:pending.slot,pending:true as const};
  for (const selected of [undefined,pending,pointer,checked]) {
    const reply:GroupReference={...ref,state:'published',meal:selected,meal_date:selected?.date,
      meal_slot:selected?.slot,excerpt:selected===pointer ? undefined : text};
    rerender(view({...done({protocol:2,cards:{},reply}),sessionId:'next',
      messages:[prior,...discussionRows(thread).slice(1),{...question,id:'next'}]}));
    const citation=container.querySelector('.own-quote')!;
    expect(citation.textContent).not.toContain('16:00');
    expect(citation.textContent).toContain(!selected ? notice : selected.pending ? '餐时待定' : '18:40–19:10');
  }
});

it('部分核对只允许已发布且含待定餐位的营养师卡，无效组合不展示原文和候选时间',()=>{
  const pending={...meal,pending:true};
  const menu=publicCard('nutritionist','候选时间不可见',{status:'published',verification:'partial',meals:[pending]});
  const show=(fields:Partial<GroupCard>)=>{
    const thread:GroupThread={protocol:2,cards:{menu:{...menu,...fields}}};
    return view({...done(thread),messages:discussionRows(thread)});
  };
  const {container,rerender}=render(show({meals:undefined}));
  for (const fields of [{meals:undefined},{meals:[]},{meals:[meal]},{role:'fitness_schedule'},{role:'risk_auditor'},
    {status:'opinion'},{status:'draft'},{status:'held'},{blocked:true},{verification:'verified'},
    {actions:[{title:'混杂安排',start:'17:00',end:'17:30'}]}] as Partial<GroupCard>[]) {
    rerender(show(fields));
    expect(container.textContent).not.toMatch(/未公开事件|候选时间不可见|已核对发布|18:40|混杂安排/);
    expect(container.querySelector('.group-version,.group-statement')).toBeNull();
  }
  rerender(show({source:'review',background:true}));
  expect(container.querySelector('.group-result [role="note"] strong')?.textContent).toBe('餐食已核对，部分餐时待定');
  expect(container.querySelector('.group-result .group-version')?.textContent).toContain('餐时待定');
  expect(container.querySelector('.group-statement')).toBeNull();
});
