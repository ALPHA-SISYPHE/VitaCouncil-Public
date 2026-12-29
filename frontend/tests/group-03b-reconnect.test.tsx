// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import VitaCouncilApp from '../src/App';
import { WORKSPACE_KEY } from '../src/localHistory';
import type { ExpertResult, GroupReference, HistoryRecord, SessionEvent, SessionSnapshot } from '../src/types';

// Only the HTTP boundary is replaced. The real App parses SSE, reads the local history
// endpoint and restores the group thread. Neither accepting nor replaying a frame makes a POST.
vi.hoisted(()=>{
  if (!('Notification' in window)) Object.defineProperty(window,'Notification',{value:class {}});
});
const styleOf=window.getComputedStyle;
const timeout={timeout:5000};
const history='/api/local/history';
const root='/api/chat/';
const meal={date:'2099-01-05',slot:'dinner' as const,start:'17:00',end:'17:30',pending:false};
const target={kind:'expert' as const,session_id:'a-menu',artifact_id:'menu',version:2,
  meal_date:meal.date,meal_slot:meal.slot};
const ref:GroupReference={...target,author:'nutritionist',source:'expert',state:'published',meal};
const text='@行动教练 这顿饭后去开会来得及吗？';
const answer='吃完再去开会，路上时间够用。';
const timestamp='2026-12-27T07:01:11.000Z';
const live=root+'a-live';
const stream=live+'/stream?after_event_id=7';
type RequestRow={url:string;method:string;init:RequestInit;headers:Headers};
let requests:RequestRow[], unexpected:string[];
let turns:Record<string,SessionSnapshot[]>;
const posts=()=>requests.filter(row=>row.method==='POST');
const reads=(url:string)=>requests.filter(row=>row.url===url && row.method==='GET');
const event=(session_id:string,event_id:number,type:SessionEvent['type'],payload:unknown={}):SessionEvent=>
  ({session_id,event_id,type,payload,timestamp});

function turn(session_id:string,raw_text:string,summary?:string):SessionSnapshot {
  return {session_id,status:summary ? 'completed':'running',mode:'dynamic',profile:{raw_text},
    pending_clarification:null,artifacts:[],evidences:[],judgments:[],conflicts:[],dispatch_logs:[],
    condition_changes:[],events:[event(session_id,7,'session_started')],group_thread:{cards:{}},
    final_plan:summary ? {reply_source:'team_model',summary_markdown:summary,risk_redlines:[],
      adopted_judgment_ids:[],uncertainty_clinic_list:[],quarantine_notes:[],meal_plan:null,
      exercise_and_schedule:null,unresolved_conflicts:[]} : null};
}
// Same text, date, artifact ID and version in both groups. Only the owning turn differs.
function menu(id:string) {
  const food:ExpertResult={expert_id:'nutritionist',artifact_id:'menu',artifact_version:2,
    chat_message:'这顿晚餐留了半小时。',structured_artifact:{},conflicts:[],evidences:[],judgments:[],uncertainties:[]};
  const t=turn(id+'-menu','帮我安排晚饭。',food.chat_message);
  t.final_plan!.reply_source='expert';
  t.artifacts=[food];
  t.events=[event(t.session_id,1,'expert_message',food),event(t.session_id,2,'session_completed')];
  t.group_thread={cards:{menu:{role:'nutritionist',source:'expert',version:2,status:'published',links:[],meals:[meal]}}};
  return t;
}
function accepted() {
  const t=turn('a-live','帮我核对日程。',answer);
  const change={new_condition_text:text};
  t.condition_changes=[change];
  t.events.push(event(t.session_id,8,'condition_invalidated',change),event(t.session_id,9,'session_completed'));
  t.group_thread={cards:{},received:{'0':timestamp},change_replies:{'0':ref},addressed:['fitness_schedule']};
  return t;
}
function record(id:string):HistoryRecord {
  const current=turns[id].at(-1)!;
  return {id,title:id==='a' ? '合成甲群':'合成乙群',mode:'team',chatMode:'dynamic',expertId:'risk_auditor',
    archived:true,messages:[],sessionId:current.session_id,status:current.status,createdAt:1000,updatedAt:2000};
}

beforeEach(()=>{
  localStorage.clear();
  sessionStorage.clear();
  requests=[];unexpected=[];
  turns={a:[menu('a'),turn('a-live','帮我核对日程。')],b:[menu('b')]};
  vi.stubGlobal('ResizeObserver',class {observe(){} unobserve(){} disconnect(){}});
  vi.stubGlobal('matchMedia',(media:string)=>({media,matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),
    addListener:vi.fn(),removeListener:vi.fn()}));
  vi.stubGlobal('getComputedStyle',(node:Element)=>{
    const style=styleOf.call(window,node);
    if (node instanceof HTMLTextAreaElement) for (const key of ['padding-top','padding-bottom','border-top-width','border-bottom-width'])
      if (!Number.isFinite(parseFloat(style.getPropertyValue(key)))) style.setProperty(key,'0px');
    return style;
  });
});
afterEach(()=>{
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  expect(unexpected).toEqual([]);
  expect(Object.keys(localStorage)).toEqual([WORKSPACE_KEY]);
  expect(sessionStorage.length).toBe(0);
});

function offline(handle:(request:RequestRow)=>Response|Promise<Response>|undefined) {
  vi.stubGlobal('fetch',vi.fn(async (url:string,init:RequestInit={})=>{
    const row={url,method:init.method ?? 'GET',headers:new Headers(init.headers),init};
    requests.push(row);
    const response=handle(row);
    if (response) return response;
    if (row.method==='GET') {
      if (url==='/api/workspace') return Response.json({model:'群聊断线替身',mode:'custom',history:'local'});
      if (url===history) return Response.json(Object.keys(turns).map(record));
      for (const [id,items] of Object.entries(turns)) {
        if (url===history+'/'+id) return Response.json({record:record(id),turns:items});
        const current=items.at(-1)!;
        if (url===root+current.session_id+'/snapshot') return Response.json(current);
        if (url===root+current.session_id+'/progress') return Response.json(null);
      }
    }
    unexpected.push(row.method+' '+url);
    return Response.json({detail:'未登记的请求'},{status:503});
  }));
}
function deferred() {
  let resolve!:(value:Response)=>void;
  const pending=new Promise<Response>(done=>{resolve=done;});
  return {pending,release:(value:Response)=>act(async()=>{resolve(value);await pending;})};
}
function channel() {
  let queue!:ReadableStreamDefaultController<Uint8Array>;
  const body=new ReadableStream<Uint8Array>({start(controller){queue=controller;}});
  return {response:new Response(body,{headers:{'Content-Type':'text/event-stream'}}),
    disconnect:()=>act(async()=>{queue.error(new TypeError('connection reset'));}),
    emit:(...rows:SessionEvent[])=>act(async()=>{
      queue.enqueue(new TextEncoder().encode(rows.map(row=>'data: '+JSON.stringify(row)+'\n\n').join('')));
    })};
}
const main=()=>within(screen.getByRole('main'));
const input=()=>main().getByRole('textbox') as HTMLTextAreaElement;
const click=(name:string)=>fireEvent.click(main().getByRole('button',{name}));
const select=(id:string)=>fireEvent.click(within(screen.getByLabelText('工作台导航')).getByText(record(id).title));
async function open() {
  const page=render(<ConfigProvider theme={{token:{motion:false}}}><AntdApp><VitaCouncilApp/></AntdApp></ConfigProvider>);
  await within(screen.getByLabelText('工作台导航')).findByText('合成甲群',{},timeout);
  select('a');
  // 首次打开才会按需加载整个对话组件。
  await main().findByText('这顿晚餐留了半小时。',{},{timeout:24000});
  return page;
}
async function askCoach() {
  click('回复营养师第2版');
  fireEvent.change(input(),{target:{value:text}});
  click('发送');
  await waitFor(()=>expect(posts()).toHaveLength(1),timeout);
}
function checkRequests(url:string,body:unknown) {
  expect(posts().map(r=>r.url)).toEqual([url]);
  expect(JSON.parse(String(posts()[0].init.body))).toEqual(body);
  for (const {url,headers,init,method} of requests.filter(r=>r.url.startsWith(root))) {
    expect(headers.get('X-Vita-Workspace')).toBe(localStorage.getItem(WORKSPACE_KEY));
    expect(headers.get('X-Vita-Conversation')).toBe('a');
    if (method==='GET') expect(init.cache).toBe('no-store');
    if (url.includes('/stream?')) expect(headers.get('Last-Event-ID')).toBe(url.split('after_event_id=')[1]);
  }
}
const condition={new_condition_text:text,structured_patch:null,reply_to:target};
function checkMessage(role:'condition'|'user') {
  const mentions=screen.getByRole('main').querySelectorAll('.entry-'+role+' .group-mention');
  expect(mentions).toHaveLength(1);
  const row=mentions[0].closest('.entry')!;
  expect(mentions[0].parentElement?.textContent).toBe(text);
  const quote=row.querySelector('.own-quote')!;
  expect(quote.textContent).toContain('营养师：');
  expect(quote.getAttribute('data-target')).toContain(target.session_id);
  expect(quote.textContent).toContain('17:00–17:30');
}

it('终态先于插话回执送达，同一条已受理补充只显示一次',async()=>{
  const events=channel(),ack=deferred();
  offline(({url})=>{
    if (url===stream) return events.response;
    if (url===live+'/condition') return ack.pending;
  });
  await open();
  await waitFor(()=>expect(reads(stream)).toHaveLength(1),timeout);
  await askCoach();
  const final=accepted();
  turns.a[1]=final;
  await events.emit(...final.events.slice(1));
  await main().findByText(answer,{},timeout);
  checkMessage('condition');
  await ack.release(Response.json({session_id:'a-live',status:'running'}));
  checkMessage('condition');
  expect(input().value).toBe('');
  expect(main().queryByRole('group',{name:'引用预览'})).toBeNull();
  checkRequests(live+'/condition',condition);
},40000);

it('插话已入库但 HTTP 回应丢失，恢复只读快照，所引餐次和点名都只出现一次',async()=>{
  const events=channel();
  offline(({url})=>{
    if (url===stream) return events.response;
    if (url===live+'/condition') {
      turns.a[1]=accepted();
      return Promise.reject(new TypeError('response lost after commit'));
    }
  });
  await open();
  await waitFor(()=>expect(reads(stream)).toHaveLength(1),timeout);
  await askCoach();
  await main().findByText(answer,{},timeout);
  checkMessage('condition');
  expect(reads(stream)).toHaveLength(1);
  expect(reads(stream)[0].init.signal?.aborted).toBe(true);
  expect(reads(live+'/snapshot')).toHaveLength(2);
  checkRequests(live+'/condition',condition);
  expect(input().value).toBe('');
  expect(main().queryByRole('group',{name:'引用预览'})).toBeNull();
},18000);

it.each(['只有之前的同文补充','相同文字但引用的是别处','核对期间用户另写了草稿'])('插话回执丢失时不能误删输入，%s',async scenario=>{
  const final=accepted(),proof=deferred();
  if (scenario==='只有之前的同文补充') {
    const old=structuredClone(final);
    old.status='running';old.final_plan=null;old.events.pop();
    turns.a[1]=old;
  }
  if (scenario==='相同文字但引用的是别处') {
    final.group_thread!.change_replies={'0':{kind:'question',session_id:'a-live',author:'user',state:'context'}};
  }
  const events=channel();
  offline(({url})=>{
    if (url.startsWith(live+'/stream?')) return events.response;
    if (url===live+'/condition') return Promise.reject(new TypeError('no acknowledgement'));
    if (url===live+'/snapshot' && posts().length) return proof.pending;
  });
  await open();
  const cursor=turns.a[1].events.at(-1)!.event_id;
  await waitFor(()=>expect(reads(live+'/stream?after_event_id='+cursor)).toHaveLength(1),timeout);
  await askCoach();
  await waitFor(()=>expect(reads(live+'/snapshot')).toHaveLength(2),timeout);
  const changed=scenario==='核对期间用户另写了草稿';
  const newText='我还有一个不同的问题，先别发。';
  if (changed) {
    click('取消引用');
    fireEvent.change(input(),{target:{value:newText}});
  }
  turns.a[1]=final;
  await proof.release(Response.json(final));
  await main().findByText(answer,{},timeout);
  expect(input().value).toBe(changed ? newText:text);
  const draft=main().queryByRole('group',{name:'引用预览'});
  if (changed) expect(draft).toBeNull();
  else expect(draft?.textContent).toContain('营养师');
  checkRequests(live+'/condition',condition);
},18000);

it('丢回执后先恢复排队中的引用，正式纳入并重复推送时仍然只有一份',async()=>{
  const first=channel(),next=channel();
  offline(({url})=>{
    if (url===stream) return reads(stream).length===1 ? first.response:next.response;
    if (url===live+'/condition') {
      turns.a[1].pending_changes=[text];
      turns.a[1].activity_paused=true;
      turns.a[1].group_thread!.waiting=[{received:timestamp,reply:ref}];
      return Promise.reject(new TypeError('accepted into queue'));
    }
  });
  await open();
  await waitFor(()=>expect(reads(stream)).toHaveLength(1),timeout);
  await askCoach();
  await main().findByText('等待核对新条件',{},timeout);
  expect(input().value).toBe('');
  expect(main().queryByRole('group',{name:'引用预览'})).toBeNull();
  expect(screen.getByRole('main').querySelectorAll('.entry-condition .own-quote')).toHaveLength(1);
  const final=accepted();
  turns.a[1]=final;
  await next.emit(final.events[1],final.events[1],final.events[2]);
  await main().findByText(answer,{},timeout);
  checkMessage('condition');
  checkRequests(live+'/condition',condition);
},18000);

it('用户明确再次发送同文、同餐次，按两次接收位置保留两条，迟到确认不再加第三条',async()=>{
  const final=accepted(),prior=structuredClone(final);
  prior.status='running';prior.final_plan=null;prior.events.pop();
  turns.a[1]=prior;
  final.condition_changes.push({new_condition_text:text});
  final.group_thread!.received!['1']='2026-12-27T07:01:26.000Z';
  final.group_thread!.change_replies!['1']=ref;
  final.events=[...prior.events,event('a-live',9,'condition_invalidated',{new_condition_text:text}),
    event('a-live',10,'session_completed')];
  const events=channel(),ack=deferred();
  offline(({url})=>{
    if (url===live+'/stream?after_event_id=8') return events.response;
    if (url===live+'/condition') return ack.pending;
  });
  await open();
  checkMessage('condition');
  await askCoach();
  turns.a[1]=final;
  await events.emit(...final.events.slice(-2));
  await main().findByText(answer,{},timeout);
  await ack.release(Response.json({session_id:'a-live',status:'running'}));
  const entries=screen.getByRole('main').querySelectorAll('.entry-condition');
  expect(entries).toHaveLength(2);
  expect(entries[0].getAttribute('data-origin')).not.toBe(entries[1].getAttribute('data-origin'));
  for (const entry of entries) expect(entry.querySelector('.own-quote')?.textContent).toContain('17:00–17:30');
  checkRequests(live+'/condition',condition);
},18000);

it('追问已受理但回执丢失，换到同名餐单的另一个群再重开，只读取原群的引用和点名',async()=>{
  turns.a=[menu('a')];
  const follow=root+'a-menu/follow-up';
  offline(({url})=>{
    if (url===follow) {
      const child=turn('a-live',text,answer);
      child.parent_session_id='a-menu';
      child.group_thread={cards:{},reply:ref,addressed:['fitness_schedule']};
      child.events.push(event(child.session_id,8,'session_completed'));
      turns.a.push(child);
      return Promise.reject(new TypeError('accepted but no HTTP response'));
    }
  });
  const page=await open();
  await askCoach();
  await main().findByText(/尚未确认后台是否收到/,{},timeout);
  expect(input().value).toBe(text);
  select('b');
  await waitFor(()=>expect(reads(history+'/b')).toHaveLength(1),timeout);
  await waitFor(()=>expect(input().value).toBe(''),timeout);
  expect(main().queryByRole('group',{name:'引用预览'})).toBeNull();
  expect(screen.getByRole('main').querySelector('.group-mention, .own-quote')).toBeNull();
  expect(main().queryByText(answer)).toBeNull();
  select('a');
  await main().findByText(answer,{},timeout);
  checkMessage('user');
  checkRequests(follow,{text,reply_to:target});
  expect(input().value).toBe('');
  expect(main().queryByRole('group',{name:'引用预览'})).toBeNull();
  page.unmount();
  await open();
  await main().findByText(answer,{},timeout);
  checkMessage('user');
  expect(input().value).toBe('');
  expect(main().queryByRole('group',{name:'引用预览'})).toBeNull();
  checkRequests(follow,{text,reply_to:target});
},20000);

it.each(['确认原提交','另一个父轮','已主动取消引用'])('丢回执后点选当前会话只读核查，%s',async scenario=>{
  turns.a=[menu('a')];
  const follow=root+'a-menu/follow-up';
  offline(({url})=>{
    if (url===follow) {
      const child=turn('a-live',text,answer);
      child.parent_session_id=scenario==='另一个父轮' ? 'a-other':'a-menu';
      child.group_thread={cards:{},reply:ref};
      child.events.push(event('a-live',8,'session_completed'));
      turns.a.push(child);
      return Promise.reject(new TypeError('no HTTP response'));
    }
  });
  await open();
  await askCoach();
  await main().findByText(/尚未确认后台是否收到/,{},timeout);
  if (scenario==='已主动取消引用') click('取消引用');
  select('a');
  await main().findByText(answer,{},timeout);
  expect(input().value).toBe(scenario==='确认原提交' ? '' : text);
  expect(!!main().queryByRole('group',{name:'引用预览'})).toBe(scenario==='另一个父轮');
  checkRequests(follow,{text,reply_to:target});
},18000);

it('未收到确认先新建，迟到回执不能开错群或换掉新草稿，原群查无新增记录时仍可找回原话',async()=>{
  turns.a=[menu('a')];
  const follow=root+'a-menu/follow-up',late=deferred();
  offline(({url})=>url===follow ? late.pending:undefined);
  await open();
  await askCoach();
  fireEvent.click(screen.getByRole('button',{name:'新对话'}));
  expect(input().value).toBe('');
  expect(main().queryByRole('group',{name:'引用预览'})).toBeNull();
  fireEvent.change(input(),{target:{value:'另一个未提交的问题'}});
  await late.release(Response.json({session_id:'a-live',status:'running'}));
  expect(input().value).toBe('另一个未提交的问题');
  expect(requests.some(row=>row.url.includes('/stream?'))).toBe(false);
  select('a');
  await main().findByText('这顿晚餐留了半小时。',{},timeout);
  expect(input().value).toBe(text);
  expect(main().getByRole('group',{name:'引用预览'}).textContent).toContain('营养师');
  checkRequests(follow,{text,reply_to:target});
},18000);

it('事件流反复中断后手动恢复，沿最后游标只读续接，重复帧不会重复提交或失去引用草稿',async()=>{
  const active=channel();
  const note=event('a-live',8,'quarantine_alert',{quarantine_note:'原稿和补充信息有待核实。'});
  const resume=live+'/stream?after_event_id=8';
  let connected=false;
  offline(({url})=>{
    if (url===stream) return active.response;
    if (url===resume) {
      if (!connected) return Promise.reject(new TypeError('offline'));
      const final=turn('a-live','帮我核对日程。',answer);
      final.events.push(note,event('a-live',9,'session_completed'));
      turns.a[1]=final;
      const frames=[note,note,event('b-menu',9,'quarantine_alert',{quarantine_note:'其他群的迟到内容。'}),final.events[2]];
      return new Response(frames.map(row=>'data: '+JSON.stringify(row)+'\r\n\r\n').join(''),
        {headers:{'Content-Type':'text/event-stream'}});
    }
  });
  await open();
  await waitFor(()=>expect(reads(stream)).toHaveLength(1),timeout);
  click('回复营养师第2版');
  fireEvent.change(input(),{target:{value:text}});
  await active.emit(note);
  await main().findByText('原稿和补充信息有待核实。',{},timeout);
  await active.disconnect();
  await main().findByText(/暂时无法同步会诊/,{},{timeout:12000});
  expect(reads(resume)).toHaveLength(3);
  expect(input().disabled).toBe(true);
  expect(posts()).toEqual([]);
  connected=true;
  click('重新连接');
  await main().findByText(answer,{},timeout);
  expect(reads(resume)).toHaveLength(4);
  for (const row of reads(resume)) expect(row.headers.get('Last-Event-ID')).toBe('8');
  expect(main().getAllByText('原稿和补充信息有待核实。')).toHaveLength(1);
  expect(main().queryByText('其他群的迟到内容。')).toBeNull();
  expect(input().value).toBe(text);
  expect(main().getByRole('group',{name:'引用预览'}).textContent).toContain('营养师');
  expect(posts()).toEqual([]);
},26000);

it('暂停只断开接收，连续重连后停止，本轮已中断的旧流和迟到的终态都不能改写停止状态',async()=>{
  const paused=deferred(),aborted=deferred(),updates=channel(),late=deferred();
  const stale=turn('a-live','帮我核对日程。','已取消的旧终答。');
  let waiting=false;
  offline(({url})=>{
    if (url===stream) return [paused.pending,aborted.pending,updates.response][reads(stream).length-1];
    if (url===live+'/snapshot' && waiting) return late.pending;
    if (url===live+'/cancel') {
      waiting=false;
      const t=turn('a-live','帮我核对日程。');
      t.status='failed';
      t.events.push(event('a-live',9,'error',{message:'已停止这一轮。可以接着补充要求，或重新安排。'}));
      turns.a[1]=t;
      return Response.json(null);
    }
  });
  await open();
  for (const index of [0,1]) {
    await waitFor(()=>expect(reads(stream)).toHaveLength(index+1),timeout);
    click('暂停接收');
    expect(main().getByRole('alert').textContent).toContain('仍在后台处理');
    expect(reads(stream)[index].init.signal?.aborted).toBe(true);
    expect(input().disabled).toBe(true);
    expect(posts()).toEqual([]);
    if (!index) await paused.release(new Response('data: '+JSON.stringify(event('a-live',8,'session_completed'))+'\n\n'));
    expect(reads(live+'/snapshot')).toHaveLength(index+1);
    click('重新连接');
  }
  await waitFor(()=>expect(reads(stream)).toHaveLength(3),timeout);
  waiting=true;
  await updates.emit(event('a-live',8,'plan_updated',stale.final_plan));
  await waitFor(()=>expect(reads(live+'/snapshot')).toHaveLength(4),timeout);
  click('停止本轮');
  await main().findByText(/已停止这一轮。可以继续提问/,{},timeout);
  expect(reads(stream)[2].init.signal?.aborted).toBe(true);
  await aborted.release(new Response('data: '+JSON.stringify(event('a-live',10,'session_completed'))+'\n\n'));
  await late.release(Response.json(stale));
  expect(reads(live+'/snapshot')).toHaveLength(5);
  expect(main().queryByText('已取消的旧终答。')).toBeNull();
  expect(main().getByText(/已停止这一轮。可以继续提问/)).toBeTruthy();
  expect(main().queryByRole('button',{name:'重新连接'})).toBeNull();
  checkRequests(live+'/cancel',{});
},18000);

it('群聊实时事件早于审核快照，迟到、重播及撤回时都不能短暂显示原文',async()=>{
  const updates=channel(),pending=deferred();
  const current=turns.a[1];
  current.group_thread={protocol:2,cards:{}};
  let delayed=false;
  offline(({url})=>{
    if(url===stream) return updates.response;
    if(delayed && url===live+'/snapshot') return pending.pending;
  });
  const page=await open();
  await waitFor(()=>expect(reads(stream)).toHaveLength(1),timeout);
  const content='当前只讨论晚饭的选择。';
  const raw={...menu('a').artifacts[0],chat_message:'禁止回流的未审查发言。'};
  const row=event('a-live',8,'expert_message',raw);
  const painted:string[]=[];
  const observer=new MutationObserver(changes=>{
    for (const change of changes) for (const node of change.addedNodes) painted.push(node.textContent ?? '');
  });
  observer.observe(page.container,{subtree:true,childList:true});
  try {
    delayed=true;
    await updates.emit(row);
    await waitFor(()=>expect(reads(live+'/snapshot')).toHaveLength(2),timeout);
    expect(page.container.textContent).not.toContain('禁止回流');
    expect(main().queryByText(content)).toBeNull();
    current.events.push(row);
    current.artifacts.push(raw);
    current.group_thread.cards.menu={version:2,role:'nutritionist',source:'expert',status:'opinion',links:[],
      public_text:content,verification:'opinion'};
    delayed=false;
    await pending.release(Response.json(current));
    await main().findByText(content,{},timeout);
    await updates.emit(row);
    expect(main().getAllByText(content)).toHaveLength(1);
    turns.a[1]={...current,status:'completed',final_plan:accepted().final_plan,
      group_thread:{protocol:2,cards:{menu:{...current.group_thread.cards.menu,
        status:'withdrawn',public_text:'',verification:'withheld'}}}};
    await updates.emit(event('a-live',9,'session_completed'));
    await main().findByText(answer,{},timeout);
    expect(main().queryByText(content)).toBeNull();
    expect(page.container.textContent).toContain('已撤回，请勿沿用');
    expect(painted.join('')).not.toContain('禁止回流');
    expect(posts()).toEqual([]);
  } finally {observer.disconnect();}
},30000);

// 仅替换 HTTP。回执、SSE、只读归档和工作区切换都通过真实 App 驱动。
const urgentLine='合成即时提醒，请优先处理当前紧急情况。';
const oldWalk='原计划在操场走二十分钟。';
const newSituation='我的情况变了，需要先停下。';
const selfAck={status:'running',immediate_alerts:[urgentLine],self_immediate_alert:true};
const priorActivity=()=>{
  const t=turn('a-parent','今天怎么安排活动？',oldWalk);
  const session={date:'2099-01-01',day_of_week:'Thu' as const,label:'旧活动详情',start_time:'19:00',
    end_time:'19:20',is_fixed:false,exercise_kcal:80};
  const exercise={daily_totals:{},exercise_sessions:[session]};
  const coach:ExpertResult={expert_id:'fitness_schedule',artifact_id:'coach',artifact_version:1,
    chat_message:oldWalk,structured_artifact:exercise,conflicts:[],evidences:[],judgments:[],uncertainties:[]};
  t.artifacts=[coach];
  t.events=[event(t.session_id,1,'expert_message',coach),event(t.session_id,2,'session_completed')];
  t.group_thread={protocol:2,cards:{coach:{role:'fitness_schedule',version:1,source:'expert',status:'published',
    verification:'verified',public_text:oldWalk,links:[],actions:[{date:session.date,start:'19:00',end:'19:20',title:session.label}]}}};
  t.final_plan!.reply_source='expert';
  t.final_plan!.exercise_and_schedule=exercise;
  return t;
};
function emergency(turn:SessionSnapshot,finished=false):SessionSnapshot {
  const heading='**请暂停运动，优先处理紧急情况**';
  return {...turn,immediate_alerts:[urgentLine],self_immediate_alert:true,safety_interrupted:true,
    status:finished ? 'completed':'running',pending_clarification:null,
    final_plan:finished ? {reply_source:'safety',risk_redlines:[urgentLine],summary_markdown:heading+'\n\n'+urgentLine,
      adopted_judgment_ids:[],uncertainty_clinic_list:[],quarantine_notes:[],meal_plan:null,
      exercise_and_schedule:null,unresolved_conflicts:[]} : null,
    events:finished ? [...turn.events,event(turn.session_id,turn.events.at(-1)!.event_id+1,'session_completed')]:turn.events};
}
async function openSafetyApp(selectPrior=false) {
  const page=render(<ConfigProvider theme={{token:{motion:false}}}><AntdApp><VitaCouncilApp/></AntdApp></ConfigProvider>);
  await within(screen.getByLabelText('工作台导航')).findByText('合成甲群',{},timeout);
  if (selectPrior) {
    select('a');
    await main().findByText(oldWalk,{},{timeout:20000});
  }
  return page;
}
function sendText(value:string) {
  fireEvent.change(input(),{target:{value}});
  click('发送');
}
function alertOnlyOnce(withPrior=false) {
  const area=screen.getByRole('main');
  expect(main().getAllByText(urgentLine)).toHaveLength(1);
  expect(area.querySelector('.safety-alerts[role="alert"]')?.textContent).toContain(urgentLine);
  expect(area.querySelector('.live-progress,.live-receipt,.follow-prompts')).toBeNull();
  expect(main().getByText('请先处理安全提醒')).toBeTruthy();
  if (withPrior) {
    expect(area.textContent).not.toMatch(/原计划在操场|旧活动详情|19:00/);
    expect(area.querySelector('.paused-history')?.textContent).toContain('已暂停');
    expect(main().queryByRole('button',{name:'复制行动教练回复'})).toBeNull();
    expect(main().queryByRole('button',{name:'回复行动教练第1版'})).toBeNull();
  }
}
function checkWorkspace(conversation:string) {
  const owner=localStorage.getItem(WORKSPACE_KEY);
  expect(owner).toBeTruthy();
  for (const {url,method,headers,init} of requests.filter(row=>row.url.startsWith(root) || row.url.startsWith(history))) {
    expect(headers.get('X-Vita-Workspace'),url).toBe(owner);
    expect(headers.get('X-Vita-Conversation'),url).toBe(url.startsWith(root) ? conversation : null);
    expect(headers.has('X-Vita-Memory')).toBe(false);
    if (method==='GET') expect(init.cache,url).toBe('no-store');
    if (url.includes('/stream?')) {
      const cursor=url.split('after_event_id=')[1];
      expect(headers.get('Last-Event-ID')).toBe(cursor==='0' ? null : cursor);
    }
  }
}

it('首次提问的紧急回执先于首帧，掉线补读、重播和终版摘要只留一条提醒',async()=>{
  const sid='first-alert',base=root+sid;
  const slow=channel(),next=channel();
  let state=turn(sid,newSituation);
  state.group_thread={protocol:2,cards:{}};
  offline(({url})=>{
    if (url===root+'start') return Response.json({session_id:sid,...selfAck});
    if (url===base+'/stream?after_event_id=0') return slow.response;
    if (url===base+'/stream?after_event_id=7') return next.response;
    if (url===base+'/snapshot') return Response.json(state);
    if (url===base+'/progress') return Response.json(null);
  });
  await openSafetyApp();
  sendText(newSituation);
  await main().findByText(urgentLine,{},{timeout:20000});
  alertOnlyOnce();
  expect(reads(base+'/snapshot')).toHaveLength(0);
  await slow.emit(state.events[0]);
  state=emergency(state);
  await slow.disconnect();
  await waitFor(()=>expect(reads(base+'/stream?after_event_id=7')).toHaveLength(1),timeout);
  alertOnlyOnce();
  state=emergency(state,true);
  await next.emit(...state.events,...state.events);
  await main().findByText('请暂停运动，优先处理紧急情况',{},timeout);
  alertOnlyOnce();
  expect(posts().map(r=>r.url)).toEqual([root+'start']);
  const id=posts()[0].headers.get('X-Vita-Conversation');
  expect(id).toBeTruthy();
  checkWorkspace(id!);
},35000);

it('本人紧急追问立即撤下旧活动和引用，过时的同轮归档、终态及重开都不恢复旧计划',async()=>{
  const follow=root+'a-parent/follow-up';
  const first=channel(),resume=channel();
  turns.a=[priorActivity()];
  const reply={kind:'expert' as const,session_id:'a-parent',artifact_id:'coach',version:1};
  offline(({url})=>{
    if (url===follow) {
      const child=turn('a-live',newSituation);
      child.parent_session_id='a-parent';
      child.group_thread={protocol:2,cards:{},reply:{...reply,source:'expert',author:'fitness_schedule',
        state:'published',excerpt:oldWalk}};
      turns.a.push(child);
      return Response.json({session_id:'a-live',...selfAck});
    }
    if (url===live+'/stream?after_event_id=0') return first.response;
    if (url===stream) return resume.response;
  });
  const page=await openSafetyApp(true);
  click('回复行动教练第1版');
  sendText(newSituation);
  await main().findByText(urgentLine,{},timeout);
  alertOnlyOnce(true);
  expect(reads(live+'/snapshot')).toHaveLength(0);
  select('b');
  await main().findByText('这顿晚餐留了半小时。',{},timeout);
  expect(main().queryByText(urgentLine)).toBeNull();
  select('a');
  await waitFor(()=>expect(reads(stream)).toHaveLength(1),timeout);
  alertOnlyOnce(true);
  turns.a[1]=emergency(turns.a[1],true);
  await resume.emit(...turns.a[1].events);
  await main().findByText('请暂停运动，优先处理紧急情况',{},timeout);
  alertOnlyOnce(true);
  page.unmount();
  await openSafetyApp();
  select('a');
  await main().findByText(urgentLine,{},timeout);
  alertOnlyOnce(true);
  expect(main().getAllByText(newSituation)).toHaveLength(1);
  expect(posts().map(r=>r.url)).toEqual([follow]);
  expect(JSON.parse(String(posts()[0].init.body))).toEqual({text:newSituation,reply_to:reply});
  checkWorkspace('a');
},35000);

it.each(['clarify','condition'] as const)('%s 的本人提醒在慢快照前撤下旧活动，回执和后续事件均不重复',async action=>{
  const current=turn('a-live','请帮我调整之前的计划。');
  current.parent_session_id='a-parent';
  current.group_thread={protocol:2,cards:{}};
  const question='有什么新情况？';
  if (action==='clarify') {
    current.status='waiting_clarification';
    current.pending_clarification={questions:[question],options:['时间变了','场地变了'],reason:'核对变化',default_assumptions:[]};
    current.events.push(event('a-live',8,'clarification_required',current.pending_clarification));
  }
  turns.a=[priorActivity(),current];
  const before=channel(),after=channel(),pending=deferred();
  const cursor=current.events.at(-1)!.event_id;
  const endpoint=live+'/stream?after_event_id='+cursor;
  offline(({url})=>{
    if (url===endpoint) return reads(endpoint).length===1 ? before.response:after.response;
    if (url===live+'/'+action) return Response.json({session_id:'a-live',...selfAck});
    if (url===live+'/snapshot' && posts().length && reads(url).length===2) return pending.pending;
  });
  await openSafetyApp(true);
  await waitFor(()=>expect(reads(endpoint)).toHaveLength(1),timeout);
  if (action==='clarify') click('我自己说');
  sendText(newSituation);
  await main().findByText(urgentLine,{},timeout);
  alertOnlyOnce(true);
  expect(main().queryByRole('group',{name:question})).toBeNull();
  const patch={new_condition_text:newSituation};
  const changed=event('a-live',cursor+1,'condition_invalidated',patch);
  turns.a[1]=emergency({...current,condition_changes:[patch],events:[...current.events,changed],
    group_thread:{protocol:2,cards:{},received:{0:timestamp}}});
  if (action==='condition') await before.emit(changed);
  await waitFor(()=>expect(reads(live+'/snapshot')).toHaveLength(2),timeout);
  await pending.release(Response.json(turns.a[1]));
  if (action==='clarify') await waitFor(()=>expect(reads(endpoint)).toHaveLength(2),timeout);
  turns.a[1]=emergency(turns.a[1],true);
  await (action==='clarify' ? after:before).emit(changed,turns.a[1].events.at(-1)!);
  await main().findByText('请暂停运动，优先处理紧急情况',{},timeout);
  alertOnlyOnce(true);
  expect(main().getAllByText(newSituation)).toHaveLength(1);
  checkRequests(live+'/'+action,action==='clarify'
    ? {answers:{[question]:newSituation},skip:false}:{new_condition_text:newSituation,structured_patch:null});
  checkWorkspace('a');
},25000);

it.each(['普通追问','旧版代问提醒','只有本人标记无提醒'])('%s 不误停本人历史活动或伪造警示',async mode=>{
  turns.a=[priorActivity()];
  const first=channel();
  const follow=root+'a-parent/follow-up';
  const legacy=mode==='旧版代问提醒';
  offline(({url})=>{
    if (url===follow) return Response.json({session_id:'a-live',status:'running',
      ...(legacy ? {immediate_alerts:[urgentLine]} : mode==='普通追问' ? {} : {self_immediate_alert:true,immediate_alerts:[]})});
    if (url===live+'/stream?after_event_id=0') return first.response;
    if (url===live+'/progress') return Response.json(null);
  });
  await openSafetyApp(true);
  sendText('我想再确认一下。');
  await waitFor(()=>expect(reads(live+'/stream?after_event_id=0')).toHaveLength(1),timeout);
  expect(main().getByText(oldWalk)).toBeTruthy();
  expect(screen.getByRole('main').querySelector('.paused-history')).toBeNull();
  if (legacy) alertOnlyOnce();
  else expect(screen.getByRole('main').querySelector('.safety-alerts,.safety-status')).toBeNull();
  expect(posts().map(r=>r.url)).toEqual([follow]);
  expect(JSON.parse(String(posts()[0].init.body))).toEqual({text:'我想再确认一下。'});
  checkWorkspace('a');
},25000);

it('切换工作区对话后，上一群的迟到紧急回执不能触发新群提示、覆盖草稿或发起订阅',async()=>{
  turns.a=[priorActivity()];
  const ack=deferred();
  const follow=root+'a-parent/follow-up';
  offline(({url})=>url===follow ? ack.pending:undefined);
  await openSafetyApp(true);
  sendText(newSituation);
  await waitFor(()=>expect(posts()).toHaveLength(1),timeout);
  select('b');
  await main().findByText('这顿晚餐留了半小时。',{},timeout);
  fireEvent.change(input(),{target:{value:'留在乙群的草稿'}});
  await ack.release(Response.json({session_id:'a-live',...selfAck}));
  expect(input().value).toBe('留在乙群的草稿');
  expect(main().queryByText(urgentLine)).toBeNull();
  expect(requests.some(r=>r.url.includes('/stream?'))).toBe(false);
  expect(posts().map(r=>r.url)).toEqual([follow]);
  checkWorkspace('a');
},25000);

it('本人紧急提醒后的普通追问只在原轮保留提醒，不恢复原活动、不向新一轮转发旧提醒',async()=>{
  const incident=emergency({...turn('a-live',newSituation),parent_session_id:'a-parent',
    group_thread:{protocol:2,cards:{}}},true);
  turns.a=[priorActivity(),incident];
  const follow=live+'/follow-up',fresh=channel(),next=root+'a-next';
  const ask='请说明餐费怎么记。';
  offline(({url})=>{
    if (url===follow) {
      turns.a.push({...turn('a-next',ask),parent_session_id:'a-live'});
      return Response.json({session_id:'a-next',status:'running'});
    }
    if (url===next+'/stream?after_event_id=0') return fresh.response;
  });
  await openSafetyApp();
  select('a');
  await main().findByText(urgentLine,{},timeout);
  alertOnlyOnce(true);
  sendText(ask);
  await waitFor(()=>expect(reads(next+'/stream?after_event_id=0')).toHaveLength(1),timeout);
  const area=screen.getByRole('main');
  expect(area.querySelector('.safety-alerts,.safety-status')).toBeNull();
  expect(area.textContent?.split(urgentLine)).toHaveLength(2);
  expect(area.textContent).not.toMatch(/原计划在操场|旧活动详情|19:00/);
  expect(area.querySelector('.paused-history')).toBeTruthy();
  expect(posts().map(r=>r.url)).toEqual([follow]);
  expect(JSON.parse(String(posts()[0].init.body))).toEqual({text:ask});
  checkWorkspace('a');
},25000);
