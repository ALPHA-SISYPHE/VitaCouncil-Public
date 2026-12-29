// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import VitaCouncilApp from '../src/App';
import { groupMessages, syncGroupRows, unpackHistory, WORKSPACE_KEY } from '../src/localHistory';
import { originKey, relatedRows, reviewedOrigins, shortText, timeChanges } from '../src/group';
import { delivery } from '../src/delivery';
import type { ExpertResult, HistoryRecord, SessionSnapshot } from '../src/types';

vi.hoisted(() => {
  if (!('Notification' in window)) Object.defineProperty(window, 'Notification', {value:class {}});
});

const styleOf = window.getComputedStyle;
const history = '/api/local/history';
const turn = '/api/experts/nutritionist/turn';
const start = '/api/chat/start';
const workspaceHeader = 'X-Vita-Workspace';
const conversationHeader = 'X-Vita-Conversation';
const timeout = {timeout:5000};
const single:HistoryRecord = {
  id:'history-one',title:'存档甲',mode:'expert',expertId:'nutritionist',chatMode:'dynamic',archived:true,
  threadId:'thread-one',messages:[],status:'completed',createdAt:1000,updatedAt:2000,
};
const team:HistoryRecord = {...single,id:'history-team',title:'存档乙',mode:'team',expertId:'risk_auditor',
  threadId:undefined,sessionId:'team-two',updatedAt:3000};

function reply(chat_message:string):ExpertResult {
  return {expert_id:'nutritionist',artifact_id:'meal-1',artifact_version:1,chat_message,structured_artifact:{},
    conflicts:[],evidences:[],judgments:[],uncertainties:[]};
}

function snapshot(session_id:string,raw_text:string,summary_markdown:string):SessionSnapshot {
  return {session_id,status:'completed',mode:'dynamic',profile:{raw_text},pending_clarification:null,
    artifacts:[],evidences:[],judgments:[],conflicts:[],dispatch_logs:[],condition_changes:[],
    events:[{type:'session_completed',event_id:1,session_id,timestamp:'2026-01-01T00:00:00Z',payload:{}}],
    final_plan:{risk_redlines:[],adopted_judgment_ids:[],uncertainty_clinic_list:[],quarantine_notes:[],
      meal_plan:null,exercise_and_schedule:null,unresolved_conflicts:[],summary_markdown}};
}

const singleDetail = {record:single,singleResult:reply('单人第二答'),transcript:[
  {role:'user',content:'单人第一问'},{role:'assistant',content:'单人第一答'},
  {role:'user',content:'单人第二问'},{role:'assistant',content:'单人第二答'},
]};
const teamDetail = {record:team,turns:[
  snapshot('team-one','群聊第一问','群聊首轮摘要'),
  snapshot('team-two','群聊第二问','群聊最新摘要'),
]};

type Call = {url:string;method:string;headers:Headers;init:RequestInit};
let calls:Call[];
let unexpected:string[];
const requests = (method:string) => calls.filter(c => c.method === method);
function request(url:string,method='GET') {
  const call = calls.find(c => c.url === url && c.method === method);
  expect(call,method+' '+url).toBeDefined();
  return call!;
}
const body = (c:Call) => JSON.parse(String(c.init.body));
const owner = () => localStorage.getItem(WORKSPACE_KEY);
const json = (value:unknown) => Response.json(value);
function stream(s:SessionSnapshot) {
  return new Response('data: '+JSON.stringify(s.events[0])+'\n\n',{headers:{'Content-Type':'text/event-stream'}});
}

// Return the original promise even after abort, as a late HTTP response can still reach a caller.
function deferred() {
  let resolve!:(value:Response)=>void;
  const pending = new Promise<Response>(done => {resolve=done;});
  return {pending,release:async (value:unknown) => {
    await act(async () => {resolve(json(value)); await pending;});
  }};
}

function service(records:HistoryRecord[],handle:(c:Call)=>Response|Promise<Response>|undefined = () => undefined) {
  vi.stubGlobal('fetch',vi.fn(async (url:string,init:RequestInit={}) => {
    const call = {url,method:init.method ?? 'GET',headers:new Headers(init.headers),init};
    calls.push(call);
    const response = handle(call);
    if (response) return response;
    if (url === '/api/workspace') return json({model:'离线本机测试',mode:'custom',history:'local'});
    if (call.method === 'GET') {
      if (url === history) return json(records);
      if (url === history+'/'+single.id) return json(singleDetail);
      if (url === history+'/'+team.id) return json(teamDetail);
      if (url.endsWith('/progress')) return json(null);
    }
    unexpected.push(call.method+' '+url);
    return Response.json({detail:'没有预设此请求'},{status:503});
  }));
}

beforeEach(() => {
  calls = [];
  unexpected = [];
  localStorage.clear();
  sessionStorage.clear();
  vi.stubGlobal('ResizeObserver',class {observe(){} unobserve(){} disconnect(){}});
  vi.stubGlobal('matchMedia',(media:string) => ({
    media,matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),addListener:vi.fn(),removeListener:vi.fn(),
  }));
  // jsdom omits pseudo-element styles and the measured padding used by Ant Design.
  vi.stubGlobal('getComputedStyle',(node:Element) => {
    const style = styleOf.call(window,node);
    if (node instanceof HTMLTextAreaElement) {
      for (const key of ['padding-top','padding-bottom','border-top-width','border-bottom-width']) {
        if (!Number.isFinite(parseFloat(style.getPropertyValue(key)))) style.setProperty(key,'0px');
      }
    }
    return style;
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  expect(unexpected).toEqual([]);
});

const sidebar = () => within(screen.getByLabelText('工作台导航'));
const button = (name:string|RegExp) => screen.queryByLabelText(name,{selector:'button'}) ?? screen.getByRole('button',{name});
const input = () => within(screen.getByRole('main')).getByRole('textbox') as HTMLTextAreaElement;
const type = (value:string) => fireEvent.change(input(),{target:{value}});
const send = (value:string) => { type(value); fireEvent.click(button('发送')); };
const select = (record:HistoryRecord) => fireEvent.click(sidebar().getByText(record.title));
const shown = (text:string|RegExp) => within(screen.getByRole('main')).findByText(text,{},timeout);
function unsignedResult(content:HTMLElement,role='note') {
  const result=content.closest<HTMLElement>('.entry-summary [role="'+role+'"]');
  expect(result).toBeTruthy();
  expect(result!.querySelector('.answer-heading, .answer-brand, .expert-avatar')).toBeNull();
  expect(result!.textContent).not.toMatch(/VitaCouncil|综合答复|第\d+版/);
  return result!;
}
async function openApp() {
  const view = render(<ConfigProvider theme={{token:{motion:false}}}><AntdApp><VitaCouncilApp/></AntdApp></ConfigProvider>);
  await screen.findByText('离线本机测试',{},timeout);
  return view;
}
function onlyWorkspace() {
  expect({...localStorage}).toEqual({[WORKSPACE_KEY]:owner()});
  expect(sessionStorage.length).toBe(0);
}
function checkHeaders(c:Call,id:string|null) {
  expect(c.headers.get(workspaceHeader),c.url).toBe(id ? owner() : null);
  expect(c.headers.get(conversationHeader),c.url).toBe(id);
}

describe('03-E 的用户决定和工作台',()=>{
  const offer={id:'offer-one',expert_id:'nutritionist',question:'需要我帮你安排几顿晚餐吗？',
    options:['帮我排未来三天晚餐','只排明天的晚餐'],decline:'这次只听建议'};
  it.each(['接受','改口','拒绝','过期'])('主动建议 · %s 不冒充另一种决定',async choice=>{
    service([single],c=>{
      if (c.url===history+'/'+single.id) return json({...singleDetail,service_offer:offer});
      if (c.url===turn) return choice==='过期' ? Response.json({detail:'提议已失效'},{status:409})
        : json({thread_id:single.threadId,result:reply('听到了你的新选择。')});
    });
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    await shown(offer.question);
    expect(requests('POST')).toHaveLength(0);
    const value = choice==='改口' ? '下周四和周五就够了' : choice==='拒绝' ? offer.decline : offer.options[0];
    if (choice==='改口') send(value);
    else fireEvent.click(button(value));
    if (choice==='过期') {
      await screen.findByText(/这个提议已失效/,{},timeout);
      expect(input().value).toBe('');
    } else await shown('听到了你的新选择。');
    expect(requests('POST')).toHaveLength(1);
    const payload=body(request(turn,'POST'));
    expect(payload.profile.raw_text).toEqual(value);
    expect(payload.offer_id).toEqual(choice==='改口' ? undefined : offer.id);
    expect(screen.queryByRole('group',{name:offer.question})).toBeNull();
  },16000);
  it('群聊快捷提议以对应的最新会话发起，普通回复不会携带按钮凭据',async()=>{
    const last=teamDetail.turns[1];
    const path='/api/chat/'+team.sessionId+'/follow-up';
    service([team],c=>{
      if(c.url===history+'/'+team.id) return json({...teamDetail,turns:[teamDetail.turns[0],
        {...last,final_plan:{...last.final_plan,service_offer:offer}}]});
      if(c.url===path) return Response.json({detail:'已失效'},{status:409});
    });
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    select(team);
    await shown(offer.question);
    fireEvent.click(button(offer.options[1]));
    await screen.findByText(/这个提议已失效/,{},timeout);
    expect(requests('POST').map(body)).toEqual([{offer_id:offer.id,text:offer.options[1]}]);
    expect(input().value).toBe('');
    expect(screen.queryByRole('group',{name:offer.question})).toBeNull();
  },16000);
  it('普通对话工作台采用最新版本，改期只发一次，旧版本被拒绝时保留新决定',async()=>{
    const path='/api/local/agenda';
    const item={id:'first',kind:'fixed',local:true,label:'书法课',date:'2099-04-11',start_time:'12:00',end_time:'13:00'};
    let version=1;
    service([team],c=>{
      if (c.url===history) return Response.json([team],{headers:{'X-Vita-Agenda':'supported'}});
      if (c.url===path && c.method==='GET') return json({enabled:true,revision:version,entries:[
        {...item,start_time:version===1?'12:00':'11:55'}, {...item,id:'next',date:'2099-04-18'}]});
      if (c.url===path+'/fixed') { version++; return Response.json({detail:'版本变化'},{status:409}); }
    });
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    select(team);
    await shown('群聊最新摘要');
    fireEvent.click(sidebar().getByRole('button',{name:'安排工作台'}));
    await screen.findAllByText('书法课',{},timeout);
    checkHeaders(request(path),team.id);
    expect(request(path).headers.get('X-Vita-Memory')).toBeNull();
    fireEvent.click(screen.getAllByRole('button',{name:'改期'})[0]);
    fireEvent.change(screen.getByLabelText('开始'),{target:{value:'12:15'}});
    fireEvent.click(button('保存这次改期'));
    await screen.findByText('11:55–13:00',{},timeout);
    expect(screen.getByText('12:00–13:00')).toBeTruthy();
    expect(requests('POST').map(body)).toEqual([{revision:1,changes:[
      {action:'move',id:item.id,date:item.date,label:item.label,start_time:'12:15',end_time:item.end_time}]}]);
    expect(screen.queryByRole('switch',{name:'在本机普通对话间共享安排'})).toBeNull();
    expect(screen.getByText(/本机普通对话共用这些安排/)).toBeTruthy();
    expect(requests('PUT')).toHaveLength(0);
    onlyWorkspace();
  },18000);
  it('日程冲突给出同日空档，先预览再保存，保留已有安排和时长',async()=>{
    const path='/api/local/agenda';
    const fixed={id:'a',kind:'fixed',local:true,label:'排练',date:'2099-04-11',start_time:'18:30',end_time:'19:10'};
    const eating={...fixed,id:'b',kind:'meal',local:false,label:'晚餐',start_time:'19:10',end_time:'19:35'};
    const late={...fixed,id:'c',label:'访谈',start_time:'19:50',end_time:'20:00'};
    const entries=[fixed,eating,late];
    service([],c=>{
      if (c.url===history) return Response.json([],{headers:{'X-Vita-Agenda':'supported'}});
      if (c.url===path) return json({enabled:true,revision:1,entries});
      if (c.url===path+'/fixed') return json({enabled:true,revision:2,entries:[
        ...entries,{...fixed,id:'d',...body(c).changes[0]}]});
    });
    await openApp();
    fireEvent.click(await sidebar().findByRole('button',{name:'安排工作台'},timeout));
    fireEvent.click(await screen.findByRole('button',{name:'添加固定事项'},timeout));
    const fill=(key:string,value:string)=>fireEvent.change(screen.getByLabelText(key),{target:{value}});
    fill('事项名称','走台准备'); fill('日期',fixed.date); fill('开始','18:50'); fill('结束','19:15');
    expect(screen.getByRole('alert').textContent).toContain('排练');
    expect(screen.getByRole('alert').textContent).toContain('晚餐');
    expect((button('添加到工作台') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(button('20:00–20:25'));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
    expect((screen.getByLabelText('事项名称') as HTMLInputElement).value).toBe('走台准备');
    fireEvent.click(button('添加到工作台'));
    await screen.findByText('走台准备',{},timeout);
    for (const {label} of entries) expect(screen.getByText(label)).toBeTruthy();
    expect(requests('POST').map(body)).toEqual([{revision:1,changes:[
      {action:'add',date:fixed.date,label:'走台准备',start_time:'20:00',end_time:'20:25'}]}]);
    onlyWorkspace();
  },18000);
  it('临时对话不打开也不请求共享工作台',async()=>{
    service([],c=>c.url===history ? Response.json([],{headers:{'X-Vita-Agenda':'supported'}}):undefined);
    await openApp();
    await sidebar().findByRole('button',{name:'安排工作台'},timeout);
    fireEvent.click(button('临时对话'));
    expect(sidebar().queryByRole('button',{name:'安排工作台'})).toBeNull();
    fireEvent.click(button('数据与隐私设置'));
    expect(screen.queryByText('查看当前安排')).toBeNull();
    expect(calls.filter(c=>c.url.startsWith('/api/local/agenda'))).toEqual([]);
  },15000);
});

describe('本机模式的浏览器存储与请求边界',() => {
  it('机器人只打开指南，不切换专家、提交问题或清空当前草稿',async () => {
    service([]);
    await openApp();
    fireEvent.click(sidebar().getByRole('button',{name:'营养师'}));
    type('保留尚未发送的问题');
    fireEvent.click(button('使用指南'));
    const guide = await screen.findByRole('dialog',{name:'如何使用 VitaCouncil'},timeout);
    for (const action of ['体检报告','更正','工作台','依据','临时对话','资料与就医']) {
      expect(guide.textContent).toContain(action);
    }
    fireEvent.click(within(guide).getByRole('button',{name:'知道了'}));
    expect(button('切换专家，当前营养师')).toBeDefined();
    expect(input().value).toBe('保留尚未发送的问题');
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  });

  it('风控单聊重开后，查看依据直接选中依据页，不落入空的提醒页',async () => {
    const record = {...single,expertId:'risk_auditor' as const};
    const singleResult = {...reply('这次已按原报告重新核对。'),expert_id:'risk_auditor',
      structured_artifact:{redlines:[],assessment_metadata:{}},evidences:[{
        evidence_id:'v1.report',source_type:'USER_INPUT',source_ref:'report',content:'本轮报告读数',
        created_by:'risk_auditor',verification_status:'VERIFIED',
      }]};
    service([record],c=>c.url===history+'/'+record.id ?
      json({...singleDetail,record,singleResult}) : undefined);
    await openApp();
    select(record);
    const card=await screen.findByRole('button',{name:/查看依据与适用范围/},timeout);
    fireEvent.click(card);
    const tab=await screen.findByRole('radio',{name:'依据'},timeout) as HTMLInputElement;
    expect(tab.checked).toBe(true);
    expect(requests('POST')).toHaveLength(0);
  },15000);

  it('初始化仅保存随机工作区键，重载后从本机恢复单人来回和群聊各轮摘要，草稿不落盘',async () => {
    const writes = vi.spyOn(Storage.prototype,'setItem');
    service([single,team]);
    const app = await openApp();
    await sidebar().findByText(single.title,{},timeout);
    const key = owner();
    expect(key).toMatch(/^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/);
    expect(request(history).headers.get(workspaceHeader)).toBe(key);
    expect(request(history).headers.has(conversationHeader)).toBe(false);
    expect(request(history).init.cache).toBe('no-store');
    select(single);
    await shown('单人第二答');
    type('刷新即丢的草稿');
    app.unmount();
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    expect(calls.filter(c => c.url === history).map(c => c.headers.get(workspaceHeader))).toEqual([key,key]);
    select(single);
    await shown('单人第二答');
    expect(screen.getByText('单人第一答')).toBeDefined();
    expect(screen.getByText('单人第一问')).toBeDefined();
    expect(screen.getByText('单人第二问')).toBeDefined();
    expect(input().value).toBe('');
    select(team);
    const latest=unsignedResult(await shown('群聊最新摘要'));
    const first=unsignedResult(screen.getByText('群聊首轮摘要'));
    expect(first.closest('.turn-block')!.textContent).toContain('群聊第一问');
    expect(latest.closest('.turn-block')!.textContent).toContain('群聊第二问');
    expect(first.compareDocumentPosition(latest) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByRole('main').querySelectorAll('.entry-summary')).toHaveLength(2);
    expect(screen.queryByText('单人第二答')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
    for (const c of calls.filter(c => c.url.startsWith(history+'/'))) {
      expect(c.headers.get(workspaceHeader)).toBe(key);
      expect(c.init.cache).toBe('no-store');
    }
    expect(writes.mock.calls).toEqual([[WORKSPACE_KEY,key]]);
    onlyWorkspace();
  },18000);

  it('自愿保留健康档案时仍不保存提问、回复和回执，关闭开关后移除档案',async () => {
    const writes = vi.spyOn(Storage.prototype,'setItem');
    service([],c => c.url === turn ? json({thread_id:'private-thread',result:reply('私密回执内容')}) : undefined);
    await openApp();
    fireEvent.click(button('营养师'));
    fireEvent.click(sidebar().getByRole('button',{name:'健康档案'}));
    const age = await screen.findByPlaceholderText('例如 35',{},timeout);
    fireEvent.change(age,{target:{value:'43'}});
    fireEvent.click(button('保存健康档案'));
    await screen.findByText('已附上档案，发送前可以移除',{},timeout);
    onlyWorkspace();
    fireEvent.click(button('数据与隐私设置'));
    fireEvent.click(await screen.findByRole('switch',{name:'在此浏览器保留健康档案'},timeout));
    const profile = 'vitacouncil.next.v1.profile';
    expect(JSON.parse(localStorage.getItem(profile)!)).toMatchObject({age:'43'});
    fireEvent.click(button('知道了'));
    send('个人合成问题');
    await shown('私密回执内容');
    const post = request(turn,'POST');
    const id = post.headers.get(conversationHeader);
    expect(id).toBeTruthy();
    checkHeaders(post,id);
    expect(body(post).profile).toMatchObject({raw_text:'个人合成问题',age:43});
    expect(Object.keys(localStorage).sort()).toEqual([WORKSPACE_KEY,profile,'vitacouncil.next.v1.optIn'].sort());
    expect(sessionStorage.length).toBe(0);
    fireEvent.click(button('数据与隐私设置'));
    fireEvent.click(await screen.findByRole('switch',{name:'在此浏览器保留健康档案'},timeout));
    onlyWorkspace();
    expect(JSON.stringify(writes.mock.calls)).not.toMatch(/个人合成问题|私密回执内容|private-thread|turn_id|\.history/);
  },18000);

  it.each([false,true])('临时开关为 %s 时，群聊发起、SSE 和快照的请求头保持一致',async temporary => {
    const writes = vi.spyOn(Storage.prototype,'setItem');
    const s = snapshot('team-3','离线测试群聊输入','本轮综合结果');
    service([],c => {
      if (c.url === start) return json({session_id:s.session_id,status:'running'});
      if (c.url.includes('/stream?')) return stream(s);
      if (c.url.endsWith('/snapshot')) return json(s);
    });
    await openApp();
    if (temporary) fireEvent.click(button('临时对话'));
    send(s.profile.raw_text);
    await shown('本轮综合结果');
    const post = request(start,'POST');
    const id = post.headers.get(conversationHeader);
    if (temporary) expect(id).toBeNull();
    else expect(id).toBeTruthy();
    expect(body(post).profile).toEqual(s.profile);
    const sse = request('/api/chat/team-3/stream?after_event_id=0');
    expect(sse.headers.get('Accept')).toBe('text/event-stream');
    expect(sse.init.cache).toBe('no-store');
    expect(request('/api/chat/team-3/snapshot').init.cache).toBe('no-store');
    for (const c of calls.filter(c => c.url.startsWith('/api/chat/'))) checkHeaders(c,id);
    expect(Boolean(sidebar().queryByText(s.profile.raw_text))).toBe(!temporary);
    fireEvent.click(button('新对话'));
    expect(button('临时对话').getAttribute('aria-pressed')).toBe('false');
    expect(writes.mock.calls).toEqual([[WORKSPACE_KEY,owner()]]);
    onlyWorkspace();
  },18000);
});

async function menu(record:HistoryRecord,action:string) {
  const row = sidebar().getByText(record.title).closest('li')!;
  fireEvent.click(within(row).getByLabelText('ellipsis'));
  fireEvent.click(await screen.findByRole('menuitem',{name:action},timeout));
}
async function erase(record:HistoryRecord) {
  await menu(record,'删除记录');
  const dialog = (await screen.findByText('删除这段对话？',{selector:'span'},timeout)).closest<HTMLElement>('[role="dialog"]')!;
  fireEvent.click(within(dialog).getByRole('button',{name:/删\s*除/}));
  await waitFor(() => expect(sidebar().queryByText(record.title)).toBeNull(),timeout);
}

describe('本机历史选择、备注和删除',() => {
  const visibleTitles = () => Array.from(screen.getByLabelText('工作台导航').querySelectorAll('.record-content>span'),row=>row.textContent);
  const currentTitles = () => Array.from(screen.getByLabelText('工作台导航').querySelectorAll('.record-content[aria-current=true]>span'),row=>row.textContent);

  it('回看置顶对话、展开紧凑工作台再关闭，原日期、同刻顺序和选中项保持不变',async () => {
    const row={...team,pinned:true,updatedAt:Date.UTC(2025,1,10)};
    const newer={...row,id:'newer',title:'置顶的新计划',updatedAt:Date.UTC(2025,1,13)};
    const tied={...row,id:'tie',title:'同一时刻的计划'};
    const sequence=[newer.title,tied.title,row.title,single.title];
    const matchMedia=window.matchMedia;
    vi.stubGlobal('matchMedia',(media:string)=>({...matchMedia(media),matches:media==='(min-width: 992px) and (max-width: 1199px)'}));
    service([newer,tied,row,single],c=>c.url===history+'/'+row.id ? json({...teamDetail,record:row}) : undefined);
    const revealed:string[]=[];
    const prototype=HTMLLIElement.prototype;
    const original=Object.getOwnPropertyDescriptor(prototype,'scrollIntoView');
    Object.defineProperty(prototype,'scrollIntoView',{configurable:true,value(this:HTMLLIElement,options:ScrollIntoViewOptions){
      if (options.block==='nearest') revealed.push(this.querySelector('.record-content>span')?.textContent ?? '');
    }});
    try {
      await openApp();
      await sidebar().findByText(row.title,{},timeout);
      expect(visibleTitles()).toEqual(sequence);
      select(row);
      await shown('群聊最新摘要');
      expect(visibleTitles()).toEqual(sequence);
      expect(currentTitles()).toEqual([row.title]);
      type('保留这份草稿');
      fireEvent.click(button('工作台'));
      await screen.findByLabelText('本轮工作台',{},timeout);
      expect(button('展开侧栏')).toBeTruthy();
      revealed.length=0;
      fireEvent.click(button('关闭工作台'));
      await sidebar().findByText(row.title,{},timeout);
      expect(visibleTitles()).toEqual(sequence);
      expect(currentTitles()).toEqual([row.title]);
      expect(revealed).toContain(row.title);
      fireEvent.click(button('搜索对话'));
      const dialog=await screen.findByRole('dialog',{name:'搜索对话'},timeout);
      const selected=within(dialog).getByText(row.title).closest('button')!;
      expect(selected.textContent).toContain(new Date(row.updatedAt).toLocaleDateString());
      fireEvent.click(selected);
      expect(requests('GET').filter(c=>c.url===history+'/'+row.id)).toHaveLength(1);
      expect(visibleTitles()).toEqual(sequence);
      expect(input().value).toBe('保留这份草稿');
      expect(requests('POST')).toHaveLength(0);
      expect(requests('PATCH')).toHaveLength(0);
      onlyWorkspace();
    } finally {
      if (original) Object.defineProperty(prototype,'scrollIntoView',original);
      else Reflect.deleteProperty(prototype,'scrollIntoView');
    }
  },22000);

  it('只读切换普通会话不重排，真正发送新消息才移到置顶组下方',async () => {
    const pinned={...single,id:'pinned',title:'原置顶记录',pinned:true,updatedAt:1};
    const sequence=[pinned.title,team.title,single.title];
    service([pinned,team,single],c=>c.url===turn ? json({thread_id:single.threadId,result:reply('已回复新问题')}) : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    await shown('单人第二答');
    expect(visibleTitles()).toEqual(sequence);
    expect(currentTitles()).toEqual([single.title]);
    select(team);
    await shown('群聊最新摘要');
    expect(visibleTitles()).toEqual(sequence);
    expect(currentTitles()).toEqual([team.title]);
    select(single);
    await shown('单人第二答');
    expect(visibleTitles()).toEqual(sequence);
    send('真正的新消息');
    await shown('已回复新问题');
    expect(visibleTitles()).toEqual([pinned.title,single.title,team.title]);
    expect(currentTitles()).toEqual([single.title]);
    expect(requests('POST').map(c=>c.url)).toEqual([turn]);
    expect(requests('PATCH')).toHaveLength(0);
    onlyWorkspace();
  },20000);

  it('服务端拒绝删除正在处理的记录时，侧栏、对话和未发送草稿保持不变',async () => {
    service([single],c => c.method === 'DELETE'
      ? Response.json({detail:'进行中'},{status:409}) : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    await shown('单人第二答');
    type('未发的追问');
    await menu(single,'删除记录');
    const dialog = (await screen.findByText('删除这段对话？',{selector:'span'},timeout)).closest<HTMLElement>('[role="dialog"]')!;
    fireEvent.click(within(dialog).getByRole('button',{name:/删\s*除/}));
    await screen.findByText(/这段对话还在处理/,{},timeout);
    expect(sidebar().getByText(single.title)).toBeDefined();
    expect(await shown('单人第二答')).toBeDefined();
    expect(input().value).toBe('未发的追问');
    expect(requests('POST')).toEqual([]);
  },18000);

  it('历史答复可回看当时工作台，保留当前草稿，不自动发出任务',async () => {
    service([team]);
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    select(team);
    await shown('群聊最新摘要');
    type('第三问草稿');
    fireEvent.click(button('回看这轮工作台'));
    await screen.findByText('历史结果未按新条件复核，请勿直接沿用。',{},timeout);
    expect(screen.queryByLabelText('下载计划')).toBeNull();
    expect(requests('GET').some(c=>c.url.endsWith('/snapshot'))).toBe(false);
    fireEvent.click(button('关闭工作台'));
    expect(input().value).toBe('第三问草稿');
    expect(requests('POST')).toEqual([]);
  },20000);

  it('旧轮只读查询使用当前对话标识并在切换后忽略迟到的结果', async () => {
    const late = deferred();
    const older = snapshot('earlier','更早的提问','更早的答复');
    const url = '/api/chat/earlier/snapshot';
    service([team,single],c => {
      if (c.url === history+'/'+team.id) return json({...teamDetail,turns:[older,...teamDetail.turns]});
      if (c.url === url) return late.pending;
    });
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    select(team);
    await shown('群聊最新摘要');
    fireEvent.click(screen.getAllByRole('button',{name:'回看这轮工作台'})[0]);
    checkHeaders(request(url),team.id);
    select(single);
    await shown('单人第二答');
    await late.release(older);
    expect(request(url).init.signal?.aborted).toBe(true);
    expect(screen.queryByText('仅供回看')).toBeNull();
    expect(screen.queryByText('更早的答复')).toBeNull();
    expect(requests('POST')).toEqual([]);
  },18000);

  it('多页分支按真实父轮对照，显式空值不回退到另一页，旧记录仍用相邻轮',() => {
    const [root,current] = teamDetail.turns;
    const sibling = snapshot('team-sibling','另一页提问','另一页摘要');
    const detail = {record:team,turns:[root,sibling,{...current,parent_session_id:root.session_id}]};
    const opened = unpackHistory({...detail,previousSnapshot:root});
    expect(opened.snapshot?.session_id).toBe(current.session_id);
    expect(opened.previousSnapshot?.session_id).toBe(root.session_id);
    expect(opened.messages.map(row => row.content)).toEqual(['群聊第一问','另一页提问','群聊第二问']);
    expect(unpackHistory({...detail,previousSnapshot:null}).previousSnapshot).toBeNull();
    expect(unpackHistory(teamDetail).previousSnapshot?.session_id).toBe(root.session_id);
  });

  it('读取甲时改选乙，迟到的甲不会覆盖乙，切换不自动提交',async () => {
    const late = deferred();
    service([single,team],c => c.url === history+'/'+single.id ? late.pending : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    select(team);
    await shown('群聊最新摘要');
    await late.release(singleDetail);
    expect(request(history+'/'+single.id).init.signal?.aborted).toBe(true);
    expect(screen.queryByText('单人第二答')).toBeNull();
    expect(screen.getByText('群聊最新摘要')).toBeDefined();
    expect(requests('POST')).toEqual([]);
  },18000);

  it('已在甲，乙加载途中改回甲，最终仍应显示甲及未发送草稿',async () => {
    const late = deferred();
    service([single,team],c => c.url === history+'/'+team.id ? late.pending : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    await shown('单人第二答');
    type('甲的未发内容');
    select(team);
    expect(request(history+'/'+team.id)).toBeDefined();
    select(single);
    await late.release(teamDetail);
    expect(screen.queryByText('群聊最新摘要')).toBeNull();
    expect(screen.getByText('单人第二答')).toBeDefined();
    expect(input().value).toBe('甲的未发内容');
    expect(requests('POST')).toEqual([]);
  },18000);

  it('重命名、置顶和删除只作用于对应的本机记录',async () => {
    const writes = vi.spyOn(Storage.prototype,'setItem');
    service([single,team],c => ['PATCH','DELETE'].includes(c.method) ? json(null) : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    await menu(single,'重命名');
    const title = '合成私密备注';
    const field = await screen.findByLabelText('对话标题',{},timeout);
    fireEvent.change(field,{target:{value:title}});
    fireEvent.click(button(/保\s*存$/));
    await sidebar().findByText(title,{},timeout);
    const renamed = {...single,title};
    await menu(renamed,'置顶');
    await waitFor(() => expect(requests('PATCH')).toHaveLength(2),timeout);
    expect(requests('PATCH').map(c => [c.url,body(c)])).toEqual([
      [history+'/'+single.id,{title}],[history+'/'+single.id,{pinned:true}],
    ]);
    await erase(renamed);
    expect(requests('DELETE').map(c => c.url)).toEqual([history+'/'+single.id]);
    expect(sidebar().getByText(team.title)).toBeDefined();
    await erase(team);
    expect(requests('DELETE').map(c => c.url)).toEqual([history+'/'+single.id,history+'/'+team.id]);
    for (const c of [...requests('PATCH'),...requests('DELETE')]) {
      expect(c.headers.get(workspaceHeader)).toBe(owner());
      expect(c.headers.has(conversationHeader)).toBe(false);
    }
    expect(requests('POST')).toEqual([]);
    expect(writes.mock.calls).toEqual([[WORKSPACE_KEY,owner()]]);
    onlyWorkspace();
  },25000);

  it('读取途中删除，迟到的旧详情不能复活已删除会话',async () => {
    const late = deferred();
    service([single,team],c => {
      if (c.method === 'GET' && c.url === history+'/'+single.id) return late.pending;
      if (c.method === 'DELETE') return json(null);
    });
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    expect(request(history+'/'+single.id)).toBeDefined();
    await erase(single);
    expect(request(history+'/'+single.id,'DELETE')).toBeDefined();
    await late.release(singleDetail);
    expect(screen.queryByText('单人第二答')).toBeNull();
    expect(sidebar().queryByText(single.title)).toBeNull();
    expect(sidebar().getByText(team.title)).toBeDefined();
    expect(requests('POST')).toEqual([]);
  },18000);
});

describe('停止、继续和切换',() => {
  it.each([false,true])('单人临时开关为 %s 时，停止、重发和进度查询保持原有边界，迟到回复不能覆盖',async temporary => {
    const late = deferred();
    const writes = vi.spyOn(Storage.prototype,'setItem');
    service([],c => {
      if (c.url === turn) return requests('POST').length === 1 ? late.pending
        : json({thread_id:'new-thread',result:reply('重发后的新结果')});
      if (c.url.endsWith('/cancel')) return json(null);
    });
    await openApp();
    fireEvent.click(button('营养师'));
    if (temporary) fireEvent.click(button('临时对话'));
    send('只问一次再取消');
    const post = request(turn,'POST');
    const id = post.headers.get(conversationHeader);
    if (temporary) expect(id).toBeNull();
    else expect(id).toBeTruthy();
    const path = turn+'s/'+body(post).turn_id;
    await waitFor(() => expect(calls.some(c => c.url === path+'/progress')).toBe(true),timeout);
    fireEvent.click(button('停止本轮'));
    await shown(/已停止这一轮，未改动上次结果/);
    expect(post.init.signal?.aborted).toBe(true);
    expect(requests('POST').map(c => c.url)).toEqual([turn,path+'/cancel']);
    expect(input().value).toBe('');
    send('确认后的新要求');
    await shown('重发后的新结果');
    await late.release({thread_id:'late-thread',result:reply('失效的迟到结果')});
    expect(screen.getByText('重发后的新结果')).toBeDefined();
    expect(screen.queryByText('失效的迟到结果')).toBeNull();
    expect(requests('POST')).toHaveLength(3);
    const renewed = requests('POST')[2];
    expect(body(renewed).turn_id).not.toBe(body(post).turn_id);
    expect(body(renewed).profile).toEqual({raw_text:'确认后的新要求'});
    for (const c of calls.filter(c => c.url.startsWith('/api/experts/'))) checkHeaders(c,id);
    expect(Boolean(sidebar().queryByText('只问一次再取消'))).toBe(!temporary);
    expect(writes.mock.calls).toEqual([[WORKSPACE_KEY,owner()]]);
    onlyWorkspace();
  },18000);

  it('取消时若本机已完成则保留回执，原请求迟到不能重复展示或触发重发',async () => {
    const late = deferred();
    const receipt = {thread_id:single.threadId,result:reply('已经完成的最新答复')};
    service([single],c => {
      if (c.url === turn) return late.pending;
      if (c.url.endsWith('/cancel')) return json(receipt);
    });
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    await shown('单人第二答');
    send('存档继续问');
    const post = request(turn,'POST');
    expect(body(post).thread_id).toBe(single.threadId);
    checkHeaders(post,single.id);
    fireEvent.click(await screen.findByRole('button',{name:'停止本轮'},timeout));
    await shown(receipt.result.chat_message);
    checkHeaders(request(turn+'s/'+body(post).turn_id+'/cancel','POST'),single.id);
    await late.release(receipt);
    expect(screen.getAllByText(receipt.result.chat_message)).toHaveLength(1);
    expect(screen.getByText('单人第二答')).toBeDefined();
    expect(requests('POST')).toHaveLength(2);
    onlyWorkspace();
  },18000);

  it('停止请求发出后即使先收到 error 事件，也先等终态快照，不闪现重试或检查输入',async () => {
    const s=snapshot('stopping','准备周末安排','');
    const cancelled:SessionSnapshot={...s,status:'failed',final_plan:null,events:[
      {...s.events[0],type:'error',payload:{message:'已停止这一轮。可以接着补充要求，或重新安排。'}},
    ]};
    const path='/api/chat/'+s.session_id;
    const cancel=deferred();
    const confirm=deferred();
    let feed!:ReadableStreamDefaultController<Uint8Array>;
    const events=new ReadableStream<Uint8Array>({start(controller){feed=controller;}});
    service([],c=>{
      if (c.url===start) return json({session_id:s.session_id,status:'running'});
      if (c.url.startsWith(path+'/stream?')) return new Response(events,{headers:{'Content-Type':'text/event-stream'}});
      if (c.url===path+'/cancel') return cancel.pending;
      if (c.url===path+'/snapshot') return requests('GET').filter(x=>x.url===c.url).length===1 ? confirm.pending : json(cancelled);
    });
    await openApp();
    send(s.profile.raw_text);
    fireEvent.click(await screen.findByRole('button',{name:'停止本轮'},timeout));
    await shown('正在确认停止结果…');
    await act(async ()=>{feed.enqueue(new TextEncoder().encode('data: '+JSON.stringify(cancelled.events[0])+'\n\n'));});
    await waitFor(()=>expect(requests('GET').some(c=>c.url===path+'/snapshot')).toBe(true),timeout);
    expect(screen.getByRole('main').textContent).toContain('正在停止本轮');
    expect(document.body.textContent).not.toMatch(/未完成，可重试|请检查输入|重新编辑问题|本轮已停止/);
    await confirm.release(cancelled);
    await shown(/已停止这一轮。可以继续提问/);
    await cancel.release(null);
    expect(sidebar().getByText('本轮已停止')).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/未完成，可重试|请检查输入|正在确认停止结果/);
    expect(requests('POST').map(c=>c.url)).toEqual([start,path+'/cancel']);
    onlyWorkspace();
  },18000);

  it('服务确实失败时保留重试与重新编辑，不误报主动停止',async () => {
    const s=snapshot('error','这次的问题','');
    s.status='failed';
    s.final_plan=null;
    s.events=[{...s.events[0],type:'error',payload:{message:'本轮未完成'}}];
    service([],c=>{
      if(c.url===start) return json({session_id:s.session_id,status:'running'});
      if(c.url.includes('/stream?')) return stream(s);
      if(c.url.endsWith('/snapshot')) return json(s);
    });
    await openApp();
    send(s.profile.raw_text);
    await shown(/本轮未完成，请检查输入或稍后重试/);
    expect(screen.getByRole('main').textContent).toContain('未完成，可重试');
    expect(button('重新编辑问题')).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/已停止这一轮|本轮已停止/);
  },18000);

  it('群聊从历史追问、补充、停止，始终沿用同一对话，终止后不接受迟到摘要',async () => {
    const late = deferred();
    const s = snapshot('next-team','追问合成情况','失效群聊摘要');
    const cancelled:SessionSnapshot = {...s,status:'failed',final_plan:null,events:[
      {...s.events[0],type:'error',payload:{message:'已停止这一轮。可以接着补充要求，或重新安排。'}},
    ]};
    const ack = {session_id:s.session_id,status:'running'};
    const path = '/api/chat/'+s.session_id;
    const follow = '/api/chat/'+team.sessionId+'/follow-up';
    service([team],c => {
      if (c.url === follow || c.url === path+'/condition') return json(ack);
      if (c.url.includes('/stream?')) return stream(s);
      if (c.url === path+'/cancel') return json(null);
      if (c.url === path+'/snapshot') return calls.some(x => x.url === path+'/cancel') ? json(cancelled) : late.pending;
    });
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    select(team);
    await shown('群聊最新摘要');
    send(s.profile.raw_text);
    await waitFor(() => expect(calls.some(c => c.url === path+'/snapshot')).toBe(true),timeout);
    send('补充只改中午');
    await shown('补充只改中午');
    fireEvent.click(await screen.findByRole('button',{name:'停止本轮'},timeout));
    await shown(/已停止这一轮。可以继续提问/);
    await late.release(s);
    expect(requests('POST').map(c => c.url)).toEqual([follow,path+'/condition',path+'/cancel']);
    expect(body(request(follow,'POST'))).toEqual({text:s.profile.raw_text});
    expect(body(request(path+'/condition','POST')).new_condition_text).toBe('补充只改中午');
    expect(request(path+'/stream?after_event_id=0').init.signal?.aborted).toBe(true);
    for (const c of calls.filter(c => c.url.startsWith('/api/chat/'))) checkHeaders(c,team.id);
    expect(screen.queryByText('失效群聊摘要')).toBeNull();
    expect(screen.getByText('群聊最新摘要')).toBeDefined();
    expect(screen.getByText('群聊首轮摘要')).toBeDefined();
    onlyWorkspace();
  },18000);

  it('单人仍在等待时打开群聊，旧回复不污染当前对话，也不自动重发或取消',async () => {
    const late = deferred();
    service([team],c => c.url === turn ? late.pending : undefined);
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    fireEvent.click(button('营养师'));
    send('尚未完成的问题');
    select(team);
    await shown('群聊最新摘要');
    expect(request(turn,'POST').init.signal?.aborted).toBe(true);
    await late.release({thread_id:'expired-thread',result:reply('旧专家回复')});
    expect(screen.getByText('群聊最新摘要')).toBeDefined();
    expect(screen.queryByText('旧专家回复')).toBeNull();
    expect(requests('POST').map(c => c.url)).toEqual([turn]);
    onlyWorkspace();
  },18000);
});

describe('离开、删除和重开',() => {
  it('首页等待读取存档时主动切到临时，未发草稿和临时状态不能被旧存档接管',async () => {
    const late = deferred();
    service([single],c => c.url === history+'/'+single.id ? late.pending : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    expect(request(history+'/'+single.id)).toBeDefined();
    fireEvent.click(button('临时对话'));
    expect(button('临时对话').getAttribute('aria-pressed')).toBe('true');
    expect(request(history+'/'+single.id).init.signal?.aborted).toBe(true);
    type('临时未发的草稿');
    await late.release(singleDetail);
    expect(screen.queryByText('单人第二答')).toBeNull();
    expect(button('临时对话').getAttribute('aria-pressed')).toBe('true');
    expect(input().value).toBe('临时未发的草稿');
    expect(requests('POST')).toEqual([]);
    onlyWorkspace();
  },18000);

  it.each(['编辑草稿','改选专家'])('首页读取存档过程中主动%s，旧请求不得打断新操作',async choice => {
    const late = deferred();
    service([single],c => c.url === history+'/'+single.id ? late.pending : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    if (choice === '编辑草稿') type('试写新问题');
    else fireEvent.click(button('行动教练'));
    await late.release(singleDetail);
    expect(screen.queryByText('单人第二答')).toBeNull();
    if (choice === '编辑草稿') expect(input().value).toBe('试写新问题');
    else expect(button('切换专家，当前行动教练')).toBeDefined();
    expect(requests('POST')).toEqual([]);
    onlyWorkspace();
  },18000);

  it('在本机存档与临时聊天间切换，草稿和请求头随所属会话隔离',async () => {
    const writes = vi.spyOn(Storage.prototype,'setItem');
    service([single],c => {
      if (c.url !== turn) return;
      return c.headers.has(workspaceHeader) ? json({thread_id:single.threadId,result:reply('普通追问结果')})
        : json({thread_id:'tmp-thread',result:reply('临时回复')});
    });
    const page = await openApp();
    await sidebar().findByText(single.title,{},timeout);
    select(single);
    await shown('单人第二答');
    type('普通未发草稿');
    fireEvent.click(button('新对话'));
    fireEvent.click(button('临时对话'));
    send('临时提问内容');
    await shown('临时回复');
    type('临时未发草稿');
    select(single);
    await shown('单人第二答');
    expect(input().value).toBe('普通未发草稿');
    expect(screen.queryByText('临时回复')).toBeNull();
    expect(sidebar().queryByText('临时提问内容')).toBeNull();
    expect(requests('POST')).toHaveLength(1);
    checkHeaders(requests('POST')[0],null);
    send('本机普通追问');
    await shown('普通追问结果');
    expect(requests('POST')).toHaveLength(2);
    checkHeaders(requests('POST')[1],single.id);
    expect(body(requests('POST')[1])).toMatchObject({thread_id:single.threadId,profile:{raw_text:'本机普通追问'}});
    page.unmount();
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    expect(sidebar().queryByText('临时提问内容')).toBeNull();
    expect(input().value).toBe('');
    expect(requests('POST')).toHaveLength(2);
    expect(writes.mock.calls).toEqual([[WORKSPACE_KEY,owner()]]);
  },18000);

  it('删除当前单人存档清空自己的草稿，其他会话草稿仍可在本页找回，重开后均不恢复',async () => {
    const records = [single,team];
    service(records,c => {
      if (c.method !== 'DELETE') return;
      records.splice(0,1);
      return new Response(null,{status:204});
    });
    const page = await openApp();
    await sidebar().findByText(team.title,{},timeout);
    select(team);
    await shown('群聊最新摘要');
    type('另一段未发草稿');
    select(single);
    await shown('单人第二答');
    type('应删除的草稿');
    await erase(single);
    expect(input().value).toBe('');
    expect(screen.queryByText('单人第二答')).toBeNull();
    select(team);
    await shown('群聊最新摘要');
    expect(input().value).toBe('另一段未发草稿');
    page.unmount();
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    expect(sidebar().queryByText(single.title)).toBeNull();
    select(team);
    await shown('群聊最新摘要');
    expect(input().value).toBe('');
    expect(requests('POST')).toEqual([]);
    onlyWorkspace();
  },18000);

  it('关闭时仍在等待的请求不会自行重发，重开仅在手动选择后展示本机已完成的答复',async () => {
    const late = deferred();
    const records:HistoryRecord[] = [];
    service(records,c => c.url === turn ? late.pending : undefined);
    const page = await openApp();
    fireEvent.click(button('营养师'));
    send('等待时关闭页面');
    const post = request(turn,'POST');
    const id = post.headers.get(conversationHeader)!;
    expect(id).toBeTruthy();
    page.unmount();
    expect(post.init.signal?.aborted).toBe(true);
    const row = {...single,id};
    records.push(row);
    const receipt = {thread_id:single.threadId,result:reply('关闭后完成的答复')};
    service(records,c => c.url === history+'/'+id ? json({record:row,singleResult:receipt.result,transcript:[
      {role:'user',content:'等待时关闭页面'},{role:'assistant',content:receipt.result.chat_message},
    ]}) : undefined);
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    await late.release(receipt);
    expect(screen.queryByText(receipt.result.chat_message)).toBeNull();
    expect(input().value).toBe('');
    select(row);
    await shown(receipt.result.chat_message);
    expect(screen.getAllByText(receipt.result.chat_message)).toHaveLength(1);
    expect(requests('POST')).toEqual([post]);
    onlyWorkspace();
  },18000);

  it('浏览器拒绝工作区键时强制临时，消息不能回退到标签页历史',async () => {
    const write = Storage.prototype.setItem;
    const writes = vi.spyOn(Storage.prototype,'setItem').mockImplementation(function(this:Storage,key,value) {
      if (key === WORKSPACE_KEY) throw new DOMException('blocked','SecurityError');
      return write.call(this,key,value);
    });
    service([single],c => c.url === turn ? json({thread_id:'tmp-only',result:reply('临时答复')}) : undefined);
    await openApp();
    expect((button('临时对话') as HTMLButtonElement).disabled).toBe(true);
    expect(button('临时对话').getAttribute('aria-pressed')).toBe('true');
    fireEvent.click(button('营养师'));
    send('拒绝存储的临时问题');
    await shown('临时答复');
    checkHeaders(request(turn,'POST'),null);
    expect(calls.some(c => c.url.startsWith(history))).toBe(false);
    expect(sidebar().queryByText('拒绝存储的临时问题')).toBeNull();
    expect(writes.mock.calls.map(([key]) => key)).toEqual([WORKSPACE_KEY]);
    expect(localStorage.length+sessionStorage.length).toBe(0);
  },18000);

  it('重开处理中的群聊从旧游标恢复 SSE，不重发原问题，也不串入其他会话结果',async () => {
    const running:HistoryRecord = {...team,status:'running'};
    const done = snapshot('team-two','群聊第二问','重连后的完整答复');
    done.events[0].event_id = 9;
    const current:SessionSnapshot = {...done,status:'running',final_plan:null,
      events:[{...done.events[0],type:'session_started',event_id:8}]};
    const path = '/api/chat/team-two';
    const late = deferred();
    service([single,running],c => {
      if (c.url === history+'/'+team.id) return json({record:running,turns:[teamDetail.turns[0],current]});
      if (c.url === path+'/snapshot') {
        return calls.filter(x => x.url === c.url).length === 1 ? json(current) : late.pending;
      }
      if (c.url.startsWith(path+'/stream?')) return stream(done);
    });
    await openApp();
    await sidebar().findByText(team.title,{},timeout);
    select(team);
    await shown('群聊首轮摘要');
    await waitFor(() => expect(calls.filter(c => c.url === path+'/snapshot')).toHaveLength(2),timeout);
    const sse = request(path+'/stream?after_event_id=8');
    expect(sse.headers.get('Last-Event-ID')).toBe('8');
    for (const c of calls.filter(c => c.url.startsWith(path))) checkHeaders(c,team.id);
    select(single);
    await shown('单人第二答');
    expect(sse.init.signal?.aborted).toBe(true);
    await late.release(done);
    expect(screen.queryByText('重连后的完整答复')).toBeNull();
    expect(screen.getByText('单人第二答')).toBeDefined();
    expect(requests('POST')).toEqual([]);
    onlyWorkspace();
  },18000);

  it('列表尚未返回时执行全部清除，迟到索引不能恢复已清除的对话',async () => {
    const late = deferred();
    const records = [single,team];
    service(records,c => {
      if (c.url === history && c.method === 'GET' && calls.filter(x => x.url === history).length === 1) return late.pending;
      if (c.method === 'DELETE') return new Response(null,{status:204});
    });
    await openApp();
    expect(request(history)).toBeDefined();
    fireEvent.click(button('数据与隐私设置'));
    fireEvent.click(await screen.findByRole('button',{name:'清除本机历史和档案'},timeout));
    fireEvent.click(await screen.findByRole('button',{name:'全部清除'},timeout));
    await late.release(records);
    await waitFor(() => {
      expect(sidebar().queryByText(single.title)).toBeNull();
      expect(sidebar().queryByText(team.title)).toBeNull();
      expect(requests('DELETE').map(c => c.url).sort()).toEqual([history+'/'+single.id,history+'/'+team.id]);
      for (const c of requests('DELETE')) expect(c.headers.get(workspaceHeader)).toBe(owner());
    },timeout);
    expect(requests('POST')).toEqual([]);
    onlyWorkspace();
  },18000);
});

describe('本机历史删除的服务错误',() => {
  it('全部清除遇到部分 503，重新读取服务列表，只恢复没有删除的那段记录',async () => {
    const records = [single,team];
    service(records,c => {
      if (c.method !== 'DELETE') return;
      if (c.url === history+'/'+team.id) return Response.json({detail:'模拟服务暂不可用'},{status:503});
      records.splice(0,1);
      return new Response(null,{status:204});
    });
    await openApp();
    await sidebar().findByText(single.title,{},timeout);
    fireEvent.click(button('数据与隐私设置'));
    fireEvent.click(await screen.findByRole('button',{name:'清除本机历史和档案'},timeout));
    fireEvent.click(await screen.findByRole('button',{name:'全部清除'},timeout));
    await screen.findByText(/部分后台会话可能尚未清除/,{},timeout);
    expect(sidebar().getByText(team.title)).toBeDefined();
    expect(sidebar().queryByText(single.title)).toBeNull();
    expect(requests('DELETE').map(c => c.url).sort()).toEqual([history+'/'+single.id,history+'/'+team.id]);
    expect(requests('POST')).toEqual([]);
    onlyWorkspace();
  },18000);
});

// 3.1 uses the same HTTP, archive and user interaction fixtures as 2.0.
describe('VitaCouncil 接待、邀请与统一答复', () => {
  const main = () => within(screen.getByRole('main'));
  function direct(sid:string, question:string, text:string) {
    const turn = snapshot(sid,question,text);
    turn.final_plan!.reply_source = 'coordinator';
    turn.dispatch_logs = [{step_index:1,action:'SYNTHESIZE_AND_STOP',reason:'直接答复',timestamp:''}];
    return turn;
  }
  function noCasework(answers:number) {
    expect(main().getAllByText('VitaCouncil')).toHaveLength(answers);
    expect(main().getAllByRole('button',{name:'复制回复'})).toHaveLength(answers);
    expect(main().queryByText(/综合答复|协作记录|专业意见|处理过程|直接答复/)).toBeNull();
    expect(main().queryByRole('button',{name:/工作台|本轮依据/})).toBeNull();
    expect(main().queryByText('能解释一下依据吗？')).toBeNull();
    expect(main().queryByText('还有哪些信息需要补充？')).toBeNull();
  }
  it('直接交流经过实际入口、SSE 和续问，不显示协作步骤、空工作台或推荐追问',async () => {
    const first = direct('direct-a','能听我说说吗','我在，你慢慢说。');
    const last = direct('direct-b','有空再说','好，想说的时候随时来。');
    const follow = '/api/chat/direct-a/follow-up';
    service([],c => {
      if (c.url === start || c.url === follow)
        return json({session_id:c.url === start ? first.session_id : last.session_id,status:'running'});
      const current = c.url.startsWith('/api/chat/direct-a/') ? first : last;
      if (c.url.includes('/stream?')) return stream(current);
      if (c.url.endsWith('/snapshot')) return json(current);
    });
    await openApp();
    send(first.profile.raw_text);
    await shown(first.final_plan!.summary_markdown);
    noCasework(1);
    send(last.profile.raw_text);
    await shown(last.final_plan!.summary_markdown);
    noCasework(2);
    expect(requests('POST').map(c=>c.url)).toEqual([start,follow]);
    expect(body(request(follow,'POST'))).toEqual({text:last.profile.raw_text});
    onlyWorkspace();
  },18000);

  it('重开时短答复和压缩旧轮仍有正确身份，读历史不触发新调用',async () => {
    const first = direct('direct-a','你能帮上什么忙','我能为你协调健康问题。');
    const second = direct('direct-b','那我先想一想','好呀。');
    const last = direct(team.sessionId!,'谢啦','不用客气。');
    service([team],c => c.url===history+'/'+team.id ? json({record:team,turns:[
      {...first,final_plan:{summary_markdown:first.final_plan!.summary_markdown,reply_source:'coordinator'}},
      second,last]}) : undefined);
    await openApp();
    select(team);
    await shown('不用客气。');
    noCasework(3);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },18000);

  it('只有真实邀请才展示任务，复核请求不当作发言，用户可保留草稿等待',async () => {
    const turn = snapshot('team-live','挪一下晚饭','');
    const active = {...turn,status:'running',final_plan:null,dispatch_logs:[
      {step_index:1,action:'INVOKE_EXPERT',target_expert:'nutritionist',assignment:'核对晚饭费用和时段',timestamp:'',reason:''},
    ]};
    const decision = {...turn.events[0],type:'dispatch_decision',payload:active.dispatch_logs[0]};
    const confirm=deferred();
    service([],c=>{
      if(c.url===start) return json({session_id:turn.session_id,status:'running'});
      if(c.url.includes('/stream?')) return new Response('data: '+JSON.stringify(decision)+'\n\n');
      if(c.url.endsWith('/snapshot')) return confirm.pending;
    });
    const page=await openApp();
    send(turn.profile.raw_text);
    await shown('已邀请营养师');
    await shown('核对晚饭费用和时段');
    expect(main().queryByText('营养师 · 专业意见')).toBeNull();
    type('准备补充的话还没发');
    await confirm.release({...active,dispatch_logs:[...active.dispatch_logs,{
      step_index:2,action:'INCREMENTAL_REPLAN',target_expert:'fitness_schedule',review_only:true,
      assignment:'重新核对晚饭与训练的间隔',timestamp:'',reason:'',
    }]});
    await shown('后台复核 · 行动教练');
    await shown('重新核对晚饭与训练的间隔');
    expect(main().queryByText('已邀请行动教练')).toBeNull();
    expect(input().value).toBe('准备补充的话还没发');
    expect(requests('POST')).toHaveLength(1);
    page.unmount();
  },18000);

  it('单专家的实际发言可展开，只有后台复核的角色不占发言名单，最终答复由团队署名',async () => {
    const turn = snapshot(team.sessionId!,'能把明晚那顿挪一下么','明晚的餐时改好了，训练时间不变。');
    turn.final_plan!.reply_source='team_model';
    turn.dispatch_logs=[
      {step_index:1,action:'INVOKE_EXPERT',target_expert:'nutritionist',result_artifact_id:'meal-1',
       assignment:'调整明晚这一餐',timestamp:'',reason:''},
      {step_index:2,action:'INCREMENTAL_REPLAN',target_expert:'fitness_schedule',result_artifact_id:'exercise',
       review_only:true,assignment:'复核与原训练的间隔',timestamp:'',reason:''},
    ];
    turn.events.unshift(
      {...turn.events[0], type:'expert_message', payload:reply('费用和食材保留。')},
      {...turn.events[0], type:'expert_message',payload:{...reply('不可展示为专家发言'),
        expert_id:'fitness_schedule',artifact_id:'exercise',review_only:true}},
    );
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[turn]}) : undefined);
    await openApp();
    select(team);
    await shown(turn.final_plan!.summary_markdown);
    expect(main().getByText('VitaCouncil')).toBeTruthy();
    const roll=main().getByText('营养师 · 专业意见');
    const section=roll.closest('details')!;
    expect(section.open).toBe(false);
    expect(main().queryByText('费用和食材保留。')).toBeNull();
    expect(section.querySelectorAll('.participants .expert-avatar')).toHaveLength(1);
    fireEvent.click(roll);
    await shown('费用和食材保留。');
    expect(main().getByText('调整明晚这一餐',{selector:'.assigned-task'})).toBeTruthy();
    expect(main().getByLabelText('后台复核记录').textContent).toContain('复核与原训练的间隔');
    expect(main().queryByText('不可展示为专家发言')).toBeNull();
    fireEvent.click(roll);
    await waitFor(()=>expect(main().queryByText('费用和食材保留。')).toBeNull(),timeout);
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('同一专家两次受邀时按产物匹配任务，修订与其他专家共同保留，未返回的派单不能虚报发言',async () => {
    const turn = snapshot(team.sessionId!,'吃饭和训练会不会挤在一起','晚饭提前一会儿，训练留在原来的时间。');
    turn.final_plan!.reply_source='team_model';
    turn.dispatch_logs=[
      {step_index:1,action:'INVOKE_EXPERT',target_expert:'nutritionist',result_artifact_id:'meal-1',
       assignment:'核对饮食要求',timestamp:'',reason:''},
      {step_index:2,action:'INVOKE_EXPERT',target_expert:'fitness_schedule',result_artifact_id:'exercise',
       assignment:'核对时间冲突',timestamp:'',reason:''},
      {step_index:3,action:'REVISE_ARTIFACT',target_expert:'nutritionist',result_artifact_id:'meal-2',
       assignment:'根据训练时间修改晚饭',timestamp:'',reason:''},
      {step_index:4,action:'INVOKE_EXPERT',target_expert:'risk_auditor',outcome:'未返回',
       assignment:'判断其他限制',timestamp:'',reason:''},
    ];
    turn.events.unshift(
      {...turn.events[0],type:'expert_message',event_id:1,payload:reply('暂定在六点半。')},
      {...turn.events[0],type:'expert_message',event_id:2,payload:{...reply('需要给训练多留点时间。'),
        expert_id:'fitness_schedule',artifact_id:'exercise'}},
      {...turn.events[0],type:'expert_message',event_id:3,payload:{...reply('调整到六点。'),
        artifact_id:'meal-2',artifact_version:2,revised_from:'meal-1'}},
    );
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[turn]}) : undefined);
    await openApp();
    select(team);
    await shown(turn.final_plan!.summary_markdown);
    const label=main().getByText('营养师、行动教练 · 协作记录');
    expect(label.closest('summary')!.textContent).not.toContain('风控专家');
    fireEvent.click(label);
    await shown('调整到六点。');
    const rows=Array.from(label.closest('details')!.querySelectorAll('.entry-expert'));
    expect(rows.map(el=>el.querySelector('.assigned-task')?.textContent)).toEqual([
      '核对饮食要求','核对时间冲突','根据训练时间修改晚饭',
    ]);
    expect(rows[2].textContent).toContain('修订意见');
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it.each([false,true])('汇总失败时明示核对记录，不能伪装 VitaCouncil 已综合，使用旧提示 %s',async legacy => {
    const record=(legacy ? '综合整理未完成。':'')+'晚饭按已核对的记录查看。';
    const suffix='这次没能完成综合整理。上面保留了可以核对的内容。';
    const turn=snapshot(team.sessionId!,'帮我看看晚饭',legacy ? record : record+'\n\n'+suffix);
    turn.final_plan!.reply_source='checked_summary';
    turn.evidences=[{evidence_id:'input',source_ref:'profile.raw_text',source_type:'USER_INPUT',
      created_by:'user',verification_status:'VERIFIED',snippet:turn.profile.raw_text}];
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[turn]}) : undefined);
    await openApp();
    select(team);
    const result=unsignedResult(await shown(record));
    expect(result.textContent).toContain(legacy ? '综合整理未完成' : '团队汇总未完成，以下是已核对的结果');
    expect(result.textContent).not.toContain(suffix);
    expect(within(result).getByRole('button',{name:'本轮依据'})).toBeTruthy();
    if (!legacy) {
      fireEvent.click(main().getByRole('button',{name:'重新编辑问题'}));
      expect(input().value).toBe(turn.profile.raw_text);
    }
    expect(main().queryByText('综合答复')).toBeNull();
    expect(main().queryByText('VitaCouncil')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it.each([
    ['请优先处理紧急情况',false],['请暂停运动，优先处理紧急情况',false],
    ['请优先处理紧急情况',true],['请暂停运动，优先处理紧急情况',true],
  ] as const)('急症标题“%s”下的即时提醒只显示一次，回看历史=%s',async (heading,past) => {
    const alert='合成安全提醒，请先处理紧急情况。';
    const turn=snapshot(past ? 'earlier' : team.sessionId!,'有紧急情况','**'+heading+'**\n\n'+alert);
    turn.immediate_alerts=[alert];
    turn.safety_interrupted=true;
    turn.final_plan!.reply_source='safety';
    turn.final_plan!.risk_redlines=[alert];
    const turns=past ? [turn,direct(team.sessionId!,'下一问','已收到新问题。')] : [turn];
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns}) : undefined);
    await openApp();
    select(team);
    await shown(past ? '已收到新问题。' : alert);
    const text=screen.getByRole('main').textContent!;
    expect(text.split(alert)).toHaveLength(2);
    expect(text.split('暂停运动')).toHaveLength(heading.includes('暂停运动') ? 2 : 1);
    expect(main().queryByText(/协作记录|综合答复|专业意见/)).toBeNull();
    if (!past) expect(main().getByRole('alert').textContent).toContain(alert);
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('侧栏纯索引使用中性摘要，打开详情后才显示已确认的运动暂停',async () => {
    const stop=snapshot(team.sessionId!,'看看整理结果','保留当天餐食。');
    stop.final_plan!.exercise_stop='暂停运动';
    stop.final_plan!.independent_meals=true;
    stop.final_plan!.meal_plan={daily_plans:{'2099-01-01':{meals:[{
      meal_slot:'breakfast',scene:'canteen',start_time:'07:00',end_time:'07:30',
      meal_kcal:240,cost_rmb:8,foods:['青菜粥'],
    }],total_cost_rmb:8,total_intake_kcal:240,budget_passed:null}}};
    const row={...team,planned:true};
    service([row],c=>c.url===history+'/'+team.id ? json({record:row,turns:[stop]}) : undefined);
    await openApp();
    await sidebar().findByText('查看安排与提醒',{},timeout);
    expect(sidebar().queryByText(/^运动已暂停/)).toBeNull();
    expect(requests('GET').filter(c=>c.url.startsWith(history+'/'))).toHaveLength(0);
    select(team);
    await sidebar().findByText('运动已暂停 · 查看安排',{},timeout);
    expect(requests('GET').filter(c=>c.url.startsWith(history+'/')).map(c=>c.url)).toEqual([history+'/'+team.id]);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },18000);

  it('索引已确认运动暂停时，未选中、打开、切换和重开都保留提示，不预取正文',async () => {
    const row={...team,planned:true,exercisePaused:true};
    const stop=snapshot(team.sessionId!,'新的情况','本轮保留已核对的餐食。');
    stop.final_plan!.exercise_stop='合成暂停原因，仅供详情显示。';
    stop.final_plan!.independent_meals=true;
    stop.final_plan!.meal_plan={daily_plans:{'2099-01-01':{meals:[{
      start_time:'07:00',end_time:'07:30',meal_kcal:240,cost_rmb:8,foods:['青菜粥'],
    }],total_cost_rmb:8,total_intake_kcal:240,budget_passed:null}}};
    service([row,single],c=>c.url===history+'/'+row.id ? json({record:row,turns:[stop]}) : undefined);
    const details=()=>requests('GET').filter(c=>c.url.startsWith(history+'/')).map(c=>c.url);
    const checkPaused=async () => {
      const label=await sidebar().findByText(row.title,{},timeout);
      const entry=within(label.closest('li')!);
      await entry.findByText('运动已暂停 · 查看安排',{},timeout);
      expect(entry.queryByText(/合成暂停原因|青菜粥|本轮保留/)).toBeNull();
    };
    const page=await openApp();
    await checkPaused();
    expect(button(/运动已暂停 · 查看安排/).closest('.resume-plan')).toBeTruthy();
    expect(screen.queryByText('打开上次的计划')).toBeNull();
    expect(details()).toEqual([]);
    fireEvent.click(button('我的计划'));
    const plans=await screen.findByRole('dialog',{name:'我的计划'},timeout);
    expect(within(plans).getByText(row.title).closest('button')!.textContent).toContain('运动已暂停 · 查看安排');
    expect(details()).toEqual([]);
    fireEvent.click(within(plans).getByRole('button',{name:/Close|关\s*闭/}));
    select(row);
    await shown(stop.final_plan!.summary_markdown);
    await checkPaused();
    fireEvent.click(button('我的计划'));
    const reopened=await screen.findByRole('dialog',{name:'我的计划'},timeout);
    fireEvent.click(within(reopened).getByText(row.title));
    await screen.findByText('青菜粥',{},timeout);
    fireEvent.click(button('关闭工作台'));
    await checkPaused();
    expect(details()).toEqual([history+'/'+row.id]);
    select(single);
    await shown('单人第二答');
    await checkPaused();
    page.unmount();
    await openApp();
    await checkPaused();
    expect(button(/运动已暂停 · 查看安排/).closest('.resume-plan')).toBeTruthy();
    expect(details()).toEqual([history+'/'+row.id,history+'/'+single.id]);
    select(row);
    await shown(stop.final_plan!.summary_markdown);
    await checkPaused();
    expect(details()).toEqual([history+'/'+row.id,history+'/'+single.id,history+'/'+row.id]);
    fireEvent.click(button('新对话'));
    fireEvent.click(button(/运动已暂停 · 查看安排/));
    await screen.findByText('青菜粥',{},timeout);
    fireEvent.click(button('关闭工作台'));
    await shown(stop.final_plan!.summary_markdown);
    await checkPaused();
    expect(details()).toEqual([history+'/'+row.id,history+'/'+single.id,history+'/'+row.id,history+'/'+row.id]);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },22000);

  it.each([true,false])('没有安排的即时提醒在首页、侧栏和详情重开后不误导去查看计划（本人 %s）',async personal=>{
    const row={...team,planned:false,exercisePaused:personal,safetyNotice:true};
    const alert='只在详情显示的合成安全提醒';
    const stop=snapshot(team.sessionId!,'请判断当前情况',alert);
    stop.final_plan!.reply_source='safety';
    stop.self_immediate_alert=personal;
    stop.safety_interrupted=true;
    stop.immediate_alerts=[alert];
    service([row,single],c=>c.url===history+'/'+row.id ? json({record:row,turns:[stop]}) : undefined);
    const details=()=>requests('GET').filter(c=>c.url.startsWith(history+'/')).map(c=>c.url);
    const checkSafety=async ()=>{
      const entry=within((await sidebar().findByText(row.title,{},timeout)).closest('li')!);
      await entry.findByText(personal?'运动已暂停 · 先看安全提示':'先关注安全提示',{},timeout);
      expect(entry.queryByText(/查看安排|继续对话|只在详情显示/)).toBeNull();
      if (!personal) expect(entry.queryByText(/运动已暂停/)).toBeNull();
    };
    const page=await openApp();
    await checkSafety();
    expect(document.querySelector('.resume-plan')).toBeNull();
    expect(screen.queryByText(alert)).toBeNull();
    fireEvent.click(button('我的计划'));
    const plans=await screen.findByRole('dialog',{name:'我的计划'},timeout);
    expect(within(plans).queryByText(row.title)).toBeNull();
    expect(within(plans).getByText(/有了餐单或运动安排/)).toBeTruthy();
    fireEvent.click(within(plans).getByRole('button',{name:/Close|关\s*闭/}));
    expect(details()).toEqual([]);
    select(row);
    await shown(alert);
    await checkSafety();
    select(single);
    await shown('单人第二答');
    await checkSafety();
    page.unmount();
    await openApp();
    await checkSafety();
    expect(document.querySelector('.resume-plan')).toBeNull();
    expect(screen.queryByText(alert)).toBeNull();
    expect(details()).toEqual([history+'/'+row.id,history+'/'+single.id]);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },22000);

  it('新一轮已核对安排时，索引和重开详情均不沿用历史停练，也不从标题判断',async () => {
    const row={...team,title:'旧记录里运动暂停过',planned:true,exercisePaused:false};
    const old=snapshot('old-paused','之前的问题','当时的停练提醒。');
    old.final_plan!.exercise_stop='旧轮暂停运动';
    const latest=snapshot(team.sessionId!,'今晚组会改期','已重新核对今晚的安排。');
    latest.final_plan!.exercise_and_schedule=exercise;
    service([row],c=>c.url===history+'/'+row.id ? json({record:row,turns:[old,latest]}) : undefined);
    const page=await openApp();
    await sidebar().findByText('查看安排与提醒',{},timeout);
    expect(sidebar().queryByText(/^运动已暂停/)).toBeNull();
    select(row);
    await shown(latest.final_plan!.summary_markdown);
    expect(sidebar().queryByText(/^运动已暂停/)).toBeNull();
    page.unmount();
    await openApp();
    await sidebar().findByText('查看安排与提醒',{},timeout);
    expect(sidebar().queryByText(/^运动已暂停/)).toBeNull();
    expect(requests('GET').filter(c=>c.url.startsWith(history+'/'))).toHaveLength(1);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },18000);

  it('问候后出现紧急情况，本机提醒优先、只显示一次，不显示专家讨论',async () => {
    const earlier=direct('direct-a','晚上好','晚上好！');
    const alert='合成即时提醒：请先处理当前安全风险。';
    const turn=snapshot(team.sessionId!,'突然出现了紧急情况',alert);
    turn.final_plan!.reply_source='safety';
    turn.final_plan!.risk_redlines=[alert];
    turn.immediate_alerts=[alert];
    turn.safety_interrupted=true;
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[earlier,turn]}) : undefined);
    await openApp();
    select(team);
    await shown(alert);
    expect(main().getAllByText(alert)).toHaveLength(1);
    expect(main().getByRole('alert').textContent).toContain(alert);
    expect(main().getAllByText('VitaCouncil')).toHaveLength(1);
    expect(main().queryByText(/协作记录|综合答复|专业意见/)).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  },18000);

  const exercise = {daily_totals:{},exercise_sessions:[{
    date:'2099-01-01',day_of_week:'Thu' as const,label:'旧动作',start_time:'19:00',end_time:'19:20',
    is_fixed:false,exercise_kcal:80,
  }]};

  it.each([true,false,undefined])('历史快走建议只在后续明确为本人急症时标注，self_immediate_alert=%s',async self => {
    const old=snapshot('old','给我一个小建议','饭前快走二十分钟，晚饭照旧。');
    old.final_plan!.reply_source='team_model';
    old.events.unshift(
      {...old.events[0],event_id:2,type:'expert_message',payload:{...reply('之前的快走建议。'),expert_id:'fitness_schedule',artifact_id:'activity'}},
      {...old.events[0],event_id:3,type:'expert_message',payload:reply('之前的饮食建议。')},
    );
    const other=direct('other','还有吗','饮食情况单独记录。');
    const alert='合成即时提醒，请优先处理紧急情况。';
    const stop=snapshot(team.sessionId!,self===false ? '替家人询问' : '刚刚有变化','**请优先处理紧急情况**\n\n'+alert);
    stop.final_plan!.reply_source='safety';
    stop.final_plan!.risk_redlines=[alert];
    stop.immediate_alerts=[alert];
    stop.safety_interrupted=true;
    stop.self_immediate_alert=self;
    const turns=[old,other,stop];
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns}) : undefined);
    await openApp();
    select(team);
    await shown(alert);
    const summary=await shown(old.final_plan!.summary_markdown);
    const note=main().queryByText(/过往答复 · 后续有安全提醒/);
    expect(!!note).toBe(self===true);
    if (self) {
      expect(note!.closest('.entry-summary')).toBe(summary.closest('.entry-summary'));
      expect(note!.textContent).toContain('运动建议已暂停');
      expect(main().getAllByText(/过往答复 · 后续有安全提醒/)).toHaveLength(1);
      fireEvent.click(main().getByText('行动教练、营养师 · 协作记录'));
      await shown('之前的快走建议。');
      expect(main().getByText('以下是当时的讨论，运动建议仅供回看。')).toBeTruthy();
      expect(main().queryByText(/实际安排以本轮答复和工作台为准/)).toBeNull();
    }
    expect(main().getAllByText(alert)).toHaveLength(1);
    expect(main().getByText('饮食情况单独记录。')).toBeTruthy();
    expect(main().getByRole('button',{name:'回看这轮工作台'})).toBeTruthy();
    expect(requests('POST')).toHaveLength(0);
    expect(requests('GET').some(c=>c.url.endsWith('/snapshot'))).toBe(false);
    onlyWorkspace();
  },18000);

  it('本人停练记录只标记它之前的运动安排，保留前后原文和此后的新答复',async () => {
    const old=snapshot('earlier','第一次安排','此前安排的动作。');
    old.final_plan!.exercise_and_schedule=exercise;
    const stop=snapshot('pause','这时有新情况','合成的即时提醒。');
    stop.self_immediate_alert=true;
    stop.immediate_alerts=['合成的即时提醒。'];
    stop.final_plan!.reply_source='safety';
    const after=snapshot(team.sessionId!,'后续重新核对','这是后来重新核对的安排。');
    after.final_plan!.exercise_and_schedule=exercise;
    const turns=[old,stop,after];
    const original=JSON.stringify(turns);
    const restored=unpackHistory({record:team,turns});
    expect(JSON.stringify(turns)).toBe(original);
    expect(restored.messages.filter(row=>row.role==='user').map(row=>row.content)).toEqual(turns.map(t=>t.profile.raw_text));
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns}) : undefined);
    await openApp();
    select(team);
    const latest=await shown(after.final_plan!.summary_markdown);
    const earlier=await shown(old.final_plan!.summary_markdown);
    expect(main().getByText(/过往答复 · 后续有安全提醒/).closest('.turn-block')).toBe(earlier.closest('.turn-block'));
    expect(latest.closest('.turn-block')!.querySelector('.past-activity')).toBeNull();
    expect(main().getAllByText('合成的即时提醒。')).toHaveLength(1);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },18000);

  it('组会改期尚待核对时，即便原有运动仍只显示中性回执，原安排保持隐藏',async () => {
    const previous=snapshot(team.sessionId!,'上次安排','原先的安排已发布。');
    previous.final_plan!.exercise_and_schedule=exercise;
    const running:SessionSnapshot={...snapshot('meeting','改一下安排',''),events:[],status:'running',final_plan:null,
      activity_paused:true,pending_changes:['今晚临时加组会']};
    const streamWait=deferred();
    const checking=deferred();
    const path='/api/chat/'+running.session_id;
    const ack={session_id:running.session_id,status:'running'};
    service([team],c=>{
      if (c.url===history+'/'+team.id) return json({record:team,turns:[previous]});
      if (c.url==='/api/chat/'+team.sessionId+'/follow-up') return json(ack);
      if (c.url.startsWith(path+'/stream?')) return streamWait.pending;
      if (c.url===path+'/condition') return json({...ack,activity_paused:true});
      if (c.url===path+'/snapshot') return checking.pending;
    });
    await openApp();
    select(team);
    await shown(previous.final_plan!.summary_markdown);
    send(running.profile.raw_text);
    await screen.findByRole('button',{name:'停止本轮'},timeout);
    send(running.pending_changes![0]);
    const neutral='补充已收到，正在核对受影响的安排。';
    await shown(neutral);
    expect(main().queryByText(/原运动建议先暂停|请先处理安全提醒/)).toBeNull();
    await checking.release(running);
    expect(main().getByText(neutral).getAttribute('role')).toBe('status');
    expect(main().getByText('等待核对新条件').getAttribute('role')).toBe('status');
    expect(main().queryByText(/已纳入本轮核对/)).toBeNull();
    expect(main().queryByText(/原运动建议先暂停|请先处理安全提醒|运动建议已暂停/)).toBeNull();
    expect(main().queryByRole('button',{name:/上轮结果|回看原计划/})).toBeNull();
    expect(main().queryByText('旧动作')).toBeNull();
    expect(document.querySelector('.held-activity')).toBeNull();
    onlyWorkspace();
  },18000);

  it.each(['接待','本轮已有运动','上轮已发布运动','即时提醒'])('运行中补充条件时按实际安排显示回执 · %s',async state => {
    const previous=snapshot(team.sessionId!,'先前的运动要求','已完成上轮安排。');
    previous.final_plan!.exercise_and_schedule=exercise;
    const follow=state==='上轮已发布运动';
    const alert='合成的即时安全提醒';
    const pending=deferred();
    const change='先把目标改成规律吃饭';
    const running:SessionSnapshot={...snapshot('intake','帮我看看这周怎么安排',''),status:'running',events:[],
      activity_paused:true,final_plan:null,condition_changes:[{new_condition_text:change,
        before_profile:previous.profile,after_profile:{...previous.profile,constraints:[change]}}],
      artifacts:state==='本轮已有运动' ? [{...reply('不应显示暂停中的动作'),expert_id:'fitness_schedule',structured_artifact:exercise}] : []};
    const path='/api/chat/'+running.session_id;
    const begin=follow ? '/api/chat/'+team.sessionId+'/follow-up' : start;
    const ack={session_id:running.session_id,status:'running'};
    service(follow ? [team] : [],c=>{
      if (c.url===history+'/'+team.id) return json({record:team,turns:[previous]});
      if (c.url===begin) return json(ack);
      if (c.url.startsWith(path+'/stream?')) return pending.pending;
      if (c.url===path+'/condition') return json({...ack,activity_paused:true,
        immediate_alerts:state==='即时提醒' ? [alert] : []});
      if (c.url===path+'/snapshot') return json(running);
    });
    await openApp();
    if (follow) {
      select(team);
      await shown(previous.final_plan!.summary_markdown);
    }
    send(running.profile.raw_text);
    await screen.findByRole('button',{name:'停止本轮'},timeout);
    send(change);
    await shown(change);
    if (state==='即时提醒') {
      await shown(alert);
      expect(main().queryByText(/补充已收到/)).toBeNull();
      expect(main().queryByText(/已纳入本轮核对/)).toBeNull();
    } else if (state==='接待') {
      expect((await shown('补充已收到。')).getAttribute('role')).toBe('status');
      expect(main().queryByText(/原运动建议|重新核对后显示运动安排/)).toBeNull();
    } else {
      await shown('补充已收到，原运动建议先暂停');
      await shown('只在重新核对后显示运动安排。');
      expect(main().queryByText('补充已收到。')).toBeNull();
    }
    if (state!=='即时提醒') {
      await shown('新条件已纳入本轮核对，结果还在确认。');
      expect(main().queryByText('等待核对新条件')).toBeNull();
    }
    expect(main().queryByText(/旧动作|不应显示暂停中的动作/)).toBeNull();
    expect(main().queryByRole('button',{name:/回看原计划|上轮结果/})).toBeNull();
    expect(requests('POST').map(c=>c.url)).toEqual([begin,path+'/condition']);
    expect(body(request(path+'/condition','POST')).new_condition_text).toBe(change);
    expect(request(path+'/snapshot').init.cache).toBe('no-store');
  },18000);

  function choiceTurn() {
    const choice=snapshot(team.sessionId!,'请帮我协调这两个安排','先不做安排。想好后，随时在这里接着说。');
    const question='这段时间打算留给哪个安排？';
    const answer='先不决定，暂时都不安排';
    choice.final_plan!.reply_source='checked_summary';
    choice.final_plan!.deferred_choice=true;
    choice.condition_changes=[{new_condition_text:answer,before_profile:choice.profile,after_profile:{...choice.profile}}];
    choice.evidences=['raw_text','clarification'].map((field,index)=>({
      evidence_id:'choice-'+index,source_ref:'profile.'+field,source_type:'USER_INPUT',created_by:'user',
      verification_status:'VERIFIED',snippet:index ? answer : choice.profile.raw_text,
    }));
    choice.dispatch_logs=['REQUEST_CLARIFICATION','SYNTHESIZE_AND_STOP'].map((action,index)=>({
      step_index:index+1,action,target_expert:null,reason:'',timestamp:'',
    }));
    const done=choice.events[0];
    choice.events=[
      {...done,type:'clarification_required',payload:{questions:[question]}},
      {...done,event_id:2,type:'condition_invalidated',payload:{new_condition_text:answer}},
      {...done,event_id:3},
    ];
    return {choice,answer,question};
  }

  it('纯暂缓只保留一次回答和确认，续聊及重开压缩历史均不冒充综合答复或重复显示',async () => {
    const {choice,answer,question}=choiceTurn();
    const next=direct('after-choice','我再想想','好，等你想好了再聊。');
    const follow='/api/chat/'+choice.session_id+'/follow-up';
    const archived={...choice,artifacts:[],evidences:[],dispatch_logs:[],
      condition_changes:[{new_condition_text:answer}]};
    const row={...team,sessionId:next.session_id};
    let reopened=false;
    service([team],c=>{
      if(c.url===history) return json(reopened ? [row] : [team]);
      if(c.url===history+'/'+team.id) return json(reopened
        ? {record:row,turns:[archived,next]} : {record:team,turns:[choice]});
      if(c.url===follow) return json({session_id:next.session_id,status:'running'});
      if(c.url.includes('/stream?')) return stream(next);
      if(c.url.endsWith('/snapshot')) return json(next);
    });
    const verify=()=>{
      const clarification=main().getByText(question);
      const response=main().getByText(answer);
      expect(clarification.classList.contains('clarified-question')).toBe(true);
      expect(clarification.closest('.entry-condition')).toBe(response.closest('.entry-condition'));
      expect(clarification.compareDocumentPosition(response) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(clarification.closest('.user-bubble, .own-quote')).toBeNull();
      const receipt=main().getByText(choice.final_plan!.summary_markdown);
      expect(response.compareDocumentPosition(receipt) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      const block=within(receipt.closest<HTMLElement>('.turn-block')!);
      expect(receipt.classList.contains('choice-receipt')).toBe(true);
      expect(block.queryByText(/本轮核对记录|综合答复|VitaCouncil|协作记录/)).toBeNull();
      expect(block.queryByRole('button')).toBeNull();
      expect(main().queryByText(/查看依据与适用范围|能解释一下依据吗|还有哪些信息需要补充/)).toBeNull();
      expect(main().queryByRole('button',{name:/工作台|本轮依据/})).toBeNull();
    };
    const page=await openApp();
    select(team);
    await shown(choice.final_plan!.summary_markdown);
    verify();
    expect(requests('POST')).toHaveLength(0);
    send(next.profile.raw_text);
    await shown(next.final_plan!.summary_markdown);
    verify();
    page.unmount();
    reopened=true;
    await openApp();
    select(row);
    await shown(next.final_plan!.summary_markdown);
    verify();
    expect(requests('POST').map(c=>c.url)).toEqual([follow]);
    expect(body(request(follow,'POST'))).toEqual({text:next.profile.raw_text});
    onlyWorkspace();
  },22000);

  it('相同回执文字但无暂缓标记时仍保留核对记录和依据',async () => {
    const {choice}=choiceTurn();
    delete choice.final_plan!.deferred_choice;
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[choice]}) : undefined);
    await openApp();
    select(team);
    const result=unsignedResult(await shown(choice.final_plan!.summary_markdown));
    expect(result.closest('.turn-block')!.querySelector('.choice-receipt')).toBeNull();
    expect(result.textContent).not.toContain('团队汇总未完成');
    expect(main().getByRole('button',{name:'本轮依据'})).toBeTruthy();
    expect(main().getByRole('button',{name:'工作台'})).toBeTruthy();
    expect(main().queryByText('VitaCouncil')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('只暂缓一次澄清，服务端确认原计划可回看时仍需用户主动打开，不能恢复为本轮成果',async () => {
    const old=snapshot('published','安排动作','之前的安排已完成。');
    old.final_plan!.exercise_and_schedule=exercise;
    old.final_plan!.reply_source='team_model';
    const last=snapshot(team.sessionId!,'能不能调整一下','先不改，想好了再补充。');
    last.condition_changes=[{new_condition_text:'稍后再说'}];
    last.final_plan!.reply_source='checked_summary';
    last.final_plan!.deferred_choice=true;
    last.final_plan!.prior_plan_session_id=old.session_id;
    last.dispatch_logs=[{step_index:1,action:'REQUEST_CLARIFICATION',reason:'需要确认范围',timestamp:''}];
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[old,last]}) : undefined);
    await openApp();
    select(team);
    await shown(last.final_plan!.summary_markdown);
    expect(main().queryByRole('button',{name:'工作台'})).toBeNull();
    expect(screen.queryByText('旧动作')).toBeNull();
    expect(screen.queryByText('仅供回看')).toBeNull();
    fireEvent.click(main().getByRole('button',{name:'回看原计划'}));
    await screen.findByText('历史结果未按新条件复核，请勿直接沿用。',{},timeout);
    expect(screen.getByText('仅供回看')).toBeTruthy();
    expect(requests('GET').some(c=>c.url.endsWith('/snapshot'))).toBe(false);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },18000);

  it.each(['coordinator','checked_summary'] as const)('撤销修改后 %s 只答疑，点击回看才读取原计划，保留草稿且只读',async source => {
    const old=snapshot('published','安排明天吃饭和运动','明天已经排好。');
    old.final_plan!.reply_source='team_model';
    old.final_plan!.meal_plan={daily_plans:{'2099-01-01':{meals:[{
      meal_slot:'dinner',scene:'canteen',start_time:'18:00',end_time:'18:30',
      meal_kcal:560,cost_rmb:16,foods:['原餐单青菜'],
    }],total_cost_rmb:16,total_intake_kcal:560,budget_passed:null}}};
    old.final_plan!.exercise_and_schedule=exercise;
    old.condition_changes=[{new_condition_text:'先按一天安排'}];
    const changed=snapshot('cancelled','改成两天','');
    const cancelled:SessionSnapshot={...changed,status:'failed',final_plan:null,
      condition_changes:[{new_condition_text:'撤销这次修改'}],events:[
        {...changed.events[0],type:'error',payload:{message:'已停止这一轮。可以接着补充要求，或重新安排。'}},
      ]};
    const last=direct(team.sessionId!,'原来的晚饭几点','原来的时间是六点。');
    last.final_plan!.reply_source=source;
    last.final_plan!.prior_plan_session_id=old.session_id;
    const url='/api/chat/published/snapshot';
    service([team],c=>{
      if (c.url===history+'/'+team.id) return json({record:team,turns:[old,cancelled,last]});
      if (c.url===url) return json(old);
    });
    await openApp();
    select(team);
    await shown(last.final_plan!.summary_markdown);
    expect(main().getByText('你已停止这一轮。没有发布新方案。')).toBeTruthy();
    expect(main().queryByRole('button',{name:'工作台'})).toBeNull();
    expect(main().queryByText('原餐单青菜')).toBeNull();
    expect(requests('GET').filter(c=>c.url.endsWith('/snapshot'))).toHaveLength(0);
    const review=main().getByRole('button',{name:'回看原计划'});
    expect(review.getAttribute('aria-expanded')).toBe('false');
    type('尚未发送的新想法');
    fireEvent.click(review);
    await screen.findByText('原餐单青菜',{},timeout);
    expect(review.getAttribute('aria-expanded')).toBe('true');
    const panel=within(screen.getByLabelText('本轮工作台'));
    expect(panel.getByText('历史结果未按新条件复核，请勿直接沿用。')).toBeTruthy();
    expect(panel.queryByRole('button',{name:/编辑|调整|导出|日历|下载|替换|换一/})).toBeNull();
    expect(requests('GET').filter(c=>c.url.endsWith('/snapshot')).map(c=>c.url)).toEqual([url]);
    checkHeaders(request(url),team.id);
    fireEvent.click(button('关闭工作台'));
    expect(review.getAttribute('aria-expanded')).toBe('false');
    expect(input().value).toBe('尚未发送的新想法');
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },20000);

  it('聊完计划后连续两轮短答，只有点我的计划时才取服务端标记的旧计划，不挪用相邻轮',async () => {
    const old=snapshot('published','今晚吃什么','先按这一份试试。');
    old.final_plan!.reply_source='team_model';
    old.final_plan!.meal_plan={daily_plans:{'2099-01-01':{meals:[{
      meal_kind:'catalog',meal_slot:'dinner',scene:'canteen',start_time:'18:00',end_time:'18:30',
      meal_kcal:561,cost_rmb:16,foods:['晚餐青菜'],
    }],total_cost_rmb:16,total_intake_kcal:561,budget_passed:null}}};
    const adjacent=direct('direct-a','真的谢谢','很高兴能帮上忙。');
    const last=direct(team.sessionId!,'你刚说的啥意思呀','指的是刚才那顿晚饭。');
    last.final_plan!.prior_plan_session_id=old.session_id;
    const row={...team,planned:true};
    const url='/api/chat/published/snapshot';
    service([row],c=>{
      if (c.url===history+'/'+team.id) return json({record:row,turns:[old,adjacent,last]});
      if (c.url===url) return json(old);
    });
    await openApp();
    select(row);
    await shown(last.final_plan!.summary_markdown);
    expect(main().queryByRole('button',{name:'工作台'})).toBeNull();
    expect(main().getAllByRole('button',{name:'回看这轮工作台'})).toHaveLength(1);
    expect(requests('GET').some(c=>c.url.endsWith('/snapshot'))).toBe(false);
    type('还没发的消息');
    fireEvent.click(button('我的计划'));
    const dialog=await screen.findByRole('dialog',{name:'我的计划'},timeout);
    fireEvent.click(within(dialog).getByText(team.title));
    await screen.findByText('晚餐青菜',{},timeout);
    expect(screen.getByText('历史结果未按新条件复核，请勿直接沿用。')).toBeTruthy();
    expect(requests('GET').filter(c=>c.url.endsWith('/snapshot')).map(c=>c.url)).toEqual([url]);
    checkHeaders(request(url),team.id);
    fireEvent.click(button('关闭工作台'));
    expect(input().value).toBe('还没发的消息');
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },20000);

  it.each(['coordinator','checked_summary'] as const)('从首页打开上次的计划时，%s 只读取明确指向的祖先，不重新发送或修改',async source => {
    const old=snapshot('confirmed','早餐安排','已经留好了早餐。');
    old.final_plan!.reply_source='team_model';
    old.final_plan!.meal_plan={daily_plans:{'2099-01-01':{meals:[{
      meal_slot:'breakfast',scene:'canteen',start_time:'07:00',end_time:'07:30',
      meal_kcal:240,cost_rmb:8,foods:['玉米粥'],
    }],total_cost_rmb:8,total_intake_kcal:240,budget_passed:null}}};
    const last=direct(team.sessionId!,'那就先这样','按原安排，先不更改。');
    last.final_plan!.reply_source=source;
    last.final_plan!.prior_plan_session_id=old.session_id;
    const row={...team,planned:true};
    service([row],c=>c.url===history+'/'+team.id ? json({record:row,turns:[old,last]}) : undefined);
    await openApp();
    fireEvent.click(await screen.findByText('打开上次的计划',{},timeout));
    await screen.findByText('玉米粥',{},timeout);
    expect(screen.getByText('历史结果未按新条件复核，请勿直接沿用。')).toBeTruthy();
    expect(requests('GET').some(c=>c.url.endsWith('/snapshot'))).toBe(false);
    expect(requests('POST')).toHaveLength(0);
    fireEvent.click(button('关闭工作台'));
    await shown(last.final_plan!.summary_markdown);
    expect(main().queryByText(/综合整理未完成|协作记录/)).toBeNull();
    expect(main().queryByRole('button',{name:'工作台'})).toBeNull();
  },18000);
});

describe('专家称呼、复核和中断记录', () => {
  const main = () => within(screen.getByRole('main'));
  it('导航保留正式名称，群聊称呼也能搜到对应的单聊', async () => {
    const risk:HistoryRecord = {...single,expertId:'risk_auditor',title:'复查准备'};
    const move:HistoryRecord = {...single,id:'solo-move',expertId:'fitness_schedule',title:'楼下活动'};
    service([risk,move,team]);
    await openApp();
    await sidebar().findByText(risk.title,{},timeout);
    const riskEntry = sidebar().getByRole('button',{name:'风控专家'});
    expect(within(riskEntry).getByText('健康顾问')).toBeTruthy();
    expect(riskEntry.getAttribute('aria-description')).toContain('健康顾问');
    const coach = sidebar().getByRole('button',{name:'行动教练'});
    expect(coach.textContent).toBe('行动教练');
    const lookups = [['健康顾问',risk],['行动教练',move],['行动专家',move]] as const;
    fireEvent.click(button('搜索对话'));
    const dialog = within(await screen.findByRole('dialog',{name:'搜索对话'},timeout));
    for (const [alias,row] of lookups) {
      fireEvent.change(dialog.getByRole('textbox'),{target:{value:alias}});
      expect(dialog.getByText(row.title)).toBeTruthy();
      expect(dialog.queryByText(team.title)).toBeNull();
      expect(dialog.queryByText(row === risk ? move.title : risk.title)).toBeNull();
    }
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('窄屏从首页菜单认出群聊别名，选中后仍是同一个单聊对象', async () => {
    const media = window.matchMedia;
    vi.stubGlobal('matchMedia',(query:string)=>({...media(query),matches:query==='(max-width: 760px)'}));
    service([]);
    await openApp();
    expect(button('打开侧栏')).toBeTruthy();
    fireEvent.click(button('切换专家，当前健康专家团'));
    const list = within(await screen.findByRole('menu',{},timeout));
    expect(list.getByText('（健康顾问）').closest('strong')?.textContent).toContain('风控专家');
    const move = list.getByText('行动教练');
    expect(move.closest('strong')?.textContent).not.toContain('行动专家');
    fireEvent.click(move);
    expect(button('切换专家，当前行动教练')).toBeTruthy();
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('展开旧轮时显示确实完成复核的专家，未返回的请求和复核内容不伪装成发言', async () => {
    const past = snapshot('older','挪晚饭','已核对晚饭时段。');
    past.final_plan!.reply_source='team_model';
    past.dispatch_logs=[
      {step_index:1,action:'INVOKE_EXPERT',target_expert:'nutritionist',result_artifact_id:'meal-1',
        assignment:'核对晚餐',timestamp:'',reason:''},
      {step_index:2,action:'INCREMENTAL_REPLAN',target_expert:'risk_auditor',result_artifact_id:'risk-check',
        review_only:true,assignment:'核对现有限制',timestamp:'',reason:''},
      {step_index:3,action:'INCREMENTAL_REPLAN',target_expert:'fitness_schedule',
        review_only:true,assignment:'核对其他时段',timestamp:'',reason:'',outcome:'未返回'},
    ];
    past.events.unshift(
      {...past.events[0], type:'expert_message', payload:reply('晚饭可以提前。')},
      {...past.events[0], type:'expert_message',payload:{...reply('复核内部记录'),
        expert_id:'risk_auditor',artifact_id:'risk-check',review_only:true}},
    );
    const last = snapshot(team.sessionId!,'好','需要时再来。');
    last.final_plan!.reply_source='coordinator';
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[past,last]}) : undefined);
    await openApp();
    select(team);
    const tag=await shown('另有后台复核');
    const summary=tag.closest('summary')!;
    expect(summary.textContent).toContain('营养师 · 专业意见');
    expect(summary.textContent).not.toContain('健康顾问');
    fireEvent.click(tag);
    await shown('晚饭可以提前。');
    const review=main().getByLabelText('后台复核记录');
    expect(review.textContent).toContain('健康顾问');
    expect(review.textContent).toContain('核对现有限制');
    expect(review.textContent).not.toContain('行动教练');
    expect(main().queryByText('复核内部记录')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it.each([true,false])('中断轮的草案收起且明确未生效，当前轮为 %s', async current => {
    const failed = snapshot('stopped','调整安排','尚未确认的迟到摘要');
    failed.status='failed';
    if (current) failed.final_plan=null;
    failed.events=[
      {...failed.events[0],type:'expert_message',payload:reply('未发布的晚饭草案。')},
      {...failed.events[0],type:'error',event_id:2,payload:{message:'未完成'}},
    ];
    const next = snapshot(team.sessionId!,'先不改了','好。');
    next.final_plan!.reply_source='coordinator';
    const row = {...team,sessionId:current ? failed.session_id : next.session_id,status:current ? failed.status : next.status};
    service([row],c=>c.url===history+'/'+team.id ? json({record:row,turns:current ? [failed] : [failed,next]}) : undefined);
    await openApp();
    select(row);
    await shown(current ? /本轮未完成，请检查输入/ : /这一轮中断了/);
    const label=main().getByText('营养师 · 专业意见');
    expect(label.closest('details')?.open).toBe(false);
    expect(main().queryByText('未发布的晚饭草案。')).toBeNull();
    expect(main().queryByText('尚未确认的迟到摘要')).toBeNull();
    expect(main().queryByRole('button',{name:'回看这轮工作台'})).toBeNull();
    fireEvent.click(label);
    await shown('未发布的晚饭草案。');
    expect(main().getByText(/以下意见仅供回看，请勿照此执行/)).toBeTruthy();
    expect(main().queryByRole('button',{name:'本轮依据'})).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('复核运动时不在编辑草稿中复制混合消息里的报告或长期档案授权', async () => {
    const turn = snapshot(team.sessionId!,'调整运动\n这是我本人的报告，同意将以下已核对项目加入长期档案。\n体检报告（已核对）\n合成记录','暂未更新。');
    turn.final_plan!.reply_source='checked_summary';
    turn.artifacts=[{...reply('需要再核对'),expert_id:'fitness_schedule',
      structured_artifact:{planning_audit:{reason:'follow_up_unconfirmed'}}}];
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[turn]}) : undefined);
    await openApp();
    select(team);
    await shown(turn.final_plan!.summary_markdown);
    expect(main().queryByRole('button',{name:'重新编辑这次要求'})).toBeNull();
    fireEvent.click(button(/只重新核对上次没完成的运动调整/));
    expect(input().value).not.toMatch(/报告|合成记录|长期档案/);
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },18000);

  it('重开未核对成功的运动调整，只填回本轮要求及补充，原问题和其他轮的内容不混用', async () => {
    const prior = snapshot('past','原先的一周安排','之前已完成。');
    prior.final_plan!.reply_source='team_model';
    const attempt = snapshot(team.sessionId!,'只改周四下午的项目','这次运动调整没有生效。');
    attempt.final_plan!.reply_source='team_model';
    const change='缩短到十五分钟，餐单不动。';
    attempt.condition_changes=[{new_condition_text:change}];
    attempt.artifacts=[{...reply('未完成复核'),expert_id:'fitness_schedule',
      structured_artifact:{planning_audit:{reason:'follow_up_unconfirmed'}}}];
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[prior,attempt]}) : undefined);
    await openApp();
    select(team);
    await shown(attempt.final_plan!.summary_markdown);
    expect(main().queryByText(/请接着安排运动/)).toBeNull();
    type('我另有补充');
    fireEvent.click(button('重新编辑这次要求'));
    expect(input().value).toBe(['我另有补充',attempt.profile.raw_text,change].join('\n'));
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  },18000);
});

describe('实际餐时修订的聊天记录', () => {
  const main = () => within(screen.getByRole('main'));
  function adjusted() {
    const turn=snapshot(team.sessionId!,'饭点要避开课程','周四午餐已提前。');
    const date='2099-01-08';
    const before={start_time:'12:00',end_time:'12:30',foods:['主食'],meal_kcal:450,cost_rmb:8,meal_slot:'lunch'};
    const after={...before,start_time:'11:15',end_time:'11:45'};
    const menu=(row:typeof before)=>({daily_plans:{[date]:{meals:[{...row}],total_intake_kcal:450,total_cost_rmb:8,budget_passed:true}}});
    const receipt={date,meal_index:0,conflict_ids:['timing'],observed_artifact_id:'meal-1',before,after};
    const food={...reply('受保护的旧餐单'),structured_artifact:menu(before)};
    const changed={...reply('只调整了午饭。'),artifact_id:'meal-2',artifact_version:2,revised_from:'meal-1',
      structured_artifact:{...menu(after),planning_audit:{collaboration_revision_log:[receipt]}}};
    const movement={exercise_sessions:[],daily_totals:{}};
    const old:ExpertResult={...reply('失效的行动建议'),expert_id:'fitness_schedule',artifact_id:'move-1',structured_artifact:movement};
    const review:ExpertResult={...old,artifact_version:2,artifact_id:'move-2',revised_from:'move-1',token_usage:{llm_calls:0},
      chat_message:'不公开的后台复核内容',judgments:[{node_id:'review',owner:'fitness_schedule',topic:'排程',claim:'不公开的判断',
        status:'ADOPTED',artifact_version:2,evidence_ids:[],depends_on_constraints:['fixed_schedule','nutritionist.daily_plans']}]};
    turn.artifacts=[food,old,changed,review];
    turn.superseded=['meal-1','move-1'];
    turn.final_plan={...turn.final_plan!,reply_source:'team_model',meal_plan:menu(after),exercise_and_schedule:movement};
    turn.conflicts=[{conflict_id:'timing',code:'SCHEDULE_COLLISION',status:'RESOLVED',severity:'MEDIUM',
      raised_by:'fitness_schedule',target_artifact_id:'meal-1',resolution_artifact_id:'meal-2',
      description:'内部冲突详情',suggested_resolution:'过期候选'}];
    turn.dispatch_logs=[
      {step_index:1,action:'INVOKE_EXPERT',target_expert:'nutritionist',result_artifact_id:'meal-1',timestamp:'',reason:''},
      {step_index:2,action:'INVOKE_EXPERT',target_expert:'fitness_schedule',result_artifact_id:'move-1',timestamp:'',reason:''},
      {step_index:3,action:'REVISE_ARTIFACT',target_expert:'nutritionist',result_artifact_id:'meal-2',timestamp:'',reason:'',
        triggered_by_conflicts:['timing'],assignment:'调整午餐时间'},
      {step_index:4,action:'INCREMENTAL_REPLAN',target_expert:'fitness_schedule',result_artifact_id:'move-2',timestamp:'',reason:'',
        review_only:false,coordination:{versions:{nutritionist:2}},assignment:'核对活动安排'},
    ];
    turn.events=turn.artifacts.map((item,i)=>({...turn.events[0],event_id:i+1,type:'expert_message',
      payload:{...item,review_only:item===review}}));
    return turn;
  }

  it.each([true,false])('只保留真实冲突、餐时和程序复核，不恢复失效发言和头像，当前轮为 %s', async current => {
    const turn=adjusted();
    const next=snapshot('next','谢谢','随时再聊。');
    next.final_plan!.reply_source='coordinator';
    const row={...team,sessionId:current ? turn.session_id : next.session_id};
    service([row],c=>c.url===history+'/'+team.id ? json({record:row,turns:current ? [turn] : [turn,next]}) : undefined);
    await openApp();
    select(row);
    const label=await shown('营养师、行动教练 · 协作记录');
    const section=label.closest('details')!;
    expect(section.open).toBe(false);
    expect(section.querySelectorAll('.participants .expert-avatar')).toHaveLength(1);
    expect(main().queryByLabelText('餐时调整记录')).toBeNull();
    fireEvent.click(label);
    await shown('只调整了午饭。');
    const changes=main().getByLabelText('餐时调整记录').textContent;
    expect(changes).toContain('1月8日（周四）午餐');
    expect(changes).toContain('行动教练发现原餐时与日程冲突');
    expect(changes).toContain('营养师将餐时从 12:00–12:30 调整到 11:15–11:45');
    expect(changes).toContain('行动教练随后按新餐单复核了活动安排（程序复核）');
    expect(section.querySelectorAll('.entry-expert')).toHaveLength(1);
    expect(section.textContent).not.toMatch(/失效的行动建议|旧餐单|过期候选|内部冲突详情|不公开|meal-1|move-2/);
    expect(main().queryByLabelText('后台复核记录')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('已返回的后台检查未用新版餐单，不把它当作改餐后的专项复核', async () => {
    const turn=adjusted();
    turn.dispatch_logs[3].coordination={versions:{nutritionist:1}};
    service([team],c=>c.url===history+'/'+team.id ? json({record:team,turns:[turn]}) : undefined);
    await openApp();
    select(team);
    fireEvent.click(await shown('营养师、行动教练 · 协作记录'));
    await shown('只调整了午饭。');
    expect(main().getByLabelText('餐时调整记录').textContent).not.toMatch(/复核/);
    expect(main().getByLabelText('后台复核记录').textContent).toContain('行动教练');
    expect(requests('POST')).toHaveLength(0);
  },18000);

  it('未返回、过期、缺依赖或仅派单都不能证明改餐后复核，调用数未知不能宣称程序复核', () => {
    for (const change of [
      (turn:SessionSnapshot)=>{turn.events.pop();},
      (turn:SessionSnapshot)=>{turn.events[3].payload.review_only=false;turn.dispatch_logs[3].review_only=true;},
      (turn:SessionSnapshot)=>{turn.superseded!.push('move-2');},
      (turn:SessionSnapshot)=>{turn.dispatch_logs[3].step_index=2;},
      (turn:SessionSnapshot)=>{turn.artifacts[3].judgments[0].depends_on_constraints=['fixed_schedule'];},
      (turn:SessionSnapshot)=>{turn.dispatch_logs[3].coordination=undefined;},
      (turn:SessionSnapshot)=>{turn.events[3].session_id='another';},
    ]) {
      const turn=adjusted();
      change(turn);
      const rows=delivery(turn,null).coordination;
      expect(rows).toHaveLength(1);
      expect(rows[0].review).toBeUndefined();
    }
    for (const usage of [undefined,{llm_calls:1}]) {
      const turn=adjusted();
      turn.artifacts[3].token_usage=usage;
      expect(delivery(turn,null).coordination[0].review?.automated).toBe(false);
    }
  });

  it('未经核对的时段、暂停、冲突未解和无完整材料的压缩旧轮均不声称完成调整', () => {
    for (const change of [
      (turn:SessionSnapshot)=>{turn.final_plan!.meal_plan!.daily_plans['2099-01-08'].meals[0].start_time='11:20';},
      (turn:SessionSnapshot)=>{turn.final_plan!.meal_plan!.daily_plans['2099-01-08'].meals[0].pending_time='待核对';},
      (turn:SessionSnapshot)=>{turn.activity_paused=true;},
      (turn:SessionSnapshot)=>{turn.pending_changes=['还有一处变化'];},
      (turn:SessionSnapshot)=>{turn.immediate_alerts=['安全提醒'];},
      (turn:SessionSnapshot)=>{turn.safety_interrupted=true;},
      (turn:SessionSnapshot)=>{turn.final_plan!.reply_source='safety';},
      (turn:SessionSnapshot)=>{turn.conflicts[0].status='UNRESOLVED';},
      (turn:SessionSnapshot)=>{turn.conflicts[0].target_artifact_id='other';},
      (turn:SessionSnapshot)=>{turn.superseded!.push('meal-2');},
      (turn:SessionSnapshot)=>{turn.artifacts=[];},
    ]) {
      const turn=adjusted();
      change(turn);
      expect(delivery(turn,null).coordination).toEqual([]);
      const next=snapshot('new','继续','你好。');
      const record=unpackHistory({record:{...team,sessionId:'new'},turns:[turn,next]});
      expect(record.messages[0].mealAdjustments).toBeUndefined();
    }
  });
});

describe('群聊引用与点名在同一份本机记录中持续可用',()=>{
  const date='2028-01-04';
  function observeScroll() {
    const prototype=HTMLElement.prototype,original=Object.getOwnPropertyDescriptor(prototype,'scrollIntoView');
    const scroll=vi.fn();
    Object.defineProperty(prototype,'scrollIntoView',{configurable:true,value:scroll});
    onTestFinished(()=>{
      if (original) Object.defineProperty(prototype,'scrollIntoView',original);
      else Reflect.deleteProperty(prototype,'scrollIntoView');
    });
    return scroll;
  }

  // jsdom 的 textContent 包括折叠的原件；阅读区只显示折叠标题。
  function readingText(root:Element) {
    const copy=root.cloneNode(true) as Element;
    for (const panel of copy.querySelectorAll('details:not([open])'))
      panel.replaceChildren(panel.querySelector('summary')?.textContent ?? '');
    return copy.textContent;
  }

  function group(){
    const t=snapshot(team.sessionId!,'想安排几餐。','这次采用提前后的晚饭安排。');
    const rows = [
      {...reply('这是第一版的晚餐。'),artifact_id:'meal-1'},
      {...reply('组会和原先的晚餐重叠。'),artifact_id:'conflict',expert_id:'fitness_schedule' as const},
      {...reply('改好晚餐，保留其余餐次。'),artifact_id:'meal-2',artifact_version:2,revised_from:'meal-1'},
      {...reply('复核保留了有依据的原行动。'),artifact_id:'review',expert_id:'fitness_schedule' as const,artifact_version:2,review_only:true},
    ];
    const meal={date,slot:'dinner' as const,start:'18:00',end:'18:30',pending:false};
    const update={new_condition_text:'还有组会。'};
    t.condition_changes=[update,update];
    t.artifacts=rows;
    t.events=[rows[0],update,update,...rows.slice(1)].map((payload,i)=>({...t.events[0],payload,event_id:i+1,
      type:'new_condition_text' in payload ? 'condition_invalidated':'expert_message'}));
    t.group_thread={cards:{
      'meal-1':{role:'nutritionist',version:1,status:'replaced',source:'expert',links:[],meals:[meal]},
      conflict:{role:'fitness_schedule',version:1,status:'replaced',source:'tool',
        links:[{relation:'conflict',artifact:'meal-1',meal},{relation:'change',change_index:1}]},
      'meal-2':{role:'nutritionist',version:2,status:'published',source:'expert',
        links:[{relation:'response',artifact:'conflict',resolved:true},{relation:'revision',artifact:'meal-1'}],
        meals:[{...meal,slot:'lunch',start:'11:30',end:'12:00'},{...meal,changed:true,start:'17:00',end:'17:30'}]},
      review:{role:'fitness_schedule',version:2,status:'opinion',source:'review',links:[{relation:'uses',artifact:'meal-2'}]},
    }};
    t.final_plan!.reply_source='team_model';
    return {...t,group_thread:t.group_thread};
  }

  async function openGroup(t:SessionSnapshot,route:(c:Call)=>Response|Promise<Response>|undefined=()=>undefined,earlier:SessionSnapshot[]=[]) {
    service([team,single],c=>c.url===history+'/'+team.id ? json({record:team,turns:[...earlier,t]}) : route(c));
    const view=await openApp();
    select(team);
    await shown(t.final_plan!.summary_markdown);
    return view;
  }

  it('保留餐单原件的相邻复核链，断链或出现新版时立刻失效',()=>{
    const root=group(), mid=group(), latest=group();
    const target = {session_id:'root',kind:'expert' as const,artifact_id:'meal-2',version:2};
    const reviewed = {...target,session_id:'mid'};
    Object.assign(mid.group_thread!.cards['meal-2'],{source:'review',reviewed_from:target});
    Object.assign(latest.group_thread!.cards['meal-2'],{source:'review',reviewed_from:reviewed});
    const entries=[root,mid,latest].map((t,i)=>[{
      id:'m'+i,content:'同样问题',createdAt:i,role:'user' as const,turnSessionId:['root','mid','latest'][i],thread:t.group_thread}]);
    expect(reviewedOrigins(entries,latest.group_thread)).toEqual(new Set([originKey(reviewed),originKey(target)]));
    mid.group_thread!.cards['meal-2'].source='expert';
    expect(reviewedOrigins(entries,latest.group_thread)).toEqual(new Set([originKey(reviewed)]));
    mid.group_thread!.cards['meal-2'].version++;
    expect(reviewedOrigins(entries,latest.group_thread).size).toBe(0);
  });

  it.each([true,false])('停练后保留安全边界，只对单独核验的餐单开放查看入口，核验标志 %s',async verified=>{
    const t=group();
    t.artifacts=t.artifacts.slice(0,2);t.events=t.events.slice(0,4);
    t.group_thread!.cards['meal-1'].status='published';
    t.group_thread!.cards.conflict.status='held';
    const plan=t.final_plan!;
    plan.exercise_stop='先暂停运动。';
    plan.independent_meals=verified;
    plan.summary_markdown='请先处理新的身体状况。';
    plan.meal_plan={daily_plans:{[date]:{meals:[{
      meal_slot:'dinner',scene:'canteen',start_time:'18:00',end_time:'18:30',
      meal_kcal:240,cost_rmb:8,foods:['青菜粥'],
    }],total_cost_rmb:8,total_intake_kcal:240,budget_passed:null}}};
    const {container}=await openGroup(t);
    expect(screen.queryByText('这是第一版的晚餐。')).toBeNull();
    expect(screen.queryByText('组会和原先的晚餐重叠。')).toBeNull();
    const entries=container.querySelectorAll('.entry-expert');
    expect(entries).toHaveLength(2);
    for (const row of entries) {
      expect(row.querySelector('.expert-avatar, .group-reply, .group-quote, [data-version]')).toBeNull();
      expect(row.textContent).not.toMatch(/第\d+版/);
    }
    expect(entries[1].textContent).toContain('日程核算 · 运动已暂停');
    const entry=screen.queryByRole('button',{name:'餐食已单独核对，查看餐单'});
    expect(!!entry).toBe(verified);
    if (entry) {
      expect(entry.closest('.entry-expert')).toBe(entries[0]);
      fireEvent.click(entry);
      await screen.findByText(/餐单已单独核对，未安排运动/,{},timeout);
      expect(screen.queryByRole('button',{name:/调整晚餐/})).toBeNull();
    } else expect(entries[0].querySelector('button')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  });

  it('主答专家核过旧计划可直接交付，后台复核可展开且不占用主答位置',async()=>{
    const t=group();
    const risk={...reply('这句仅用于安全复核。'),artifact_id:'check-a',expert_id:'risk_auditor' as const};
    const answer={...reply('两段分别留出半小时和一刻钟。'),artifact_id:'coach-a',expert_id:'fitness_schedule' as const};
    t.artifacts=[risk,answer];t.condition_changes=[];
    t.events=t.artifacts.map((payload,i)=>({...t.events[0],payload,event_id:i+1,type:'expert_message' as const}));
    t.group_thread={cards:{
      'check-a':{role:'risk_auditor',version:1,status:'opinion',source:'expert',background:true,links:[]},
      'coach-a':{role:'fitness_schedule',version:1,status:'published',source:'expert',links:[
        {relation:'uses',artifact:'check-a'}]},
    }};
    t.final_plan!.summary_markdown=answer.chat_message;
    t.final_plan!.reply_source='expert';
    const {container}=await openGroup(t);
    expect(screen.getAllByText(answer.chat_message)).toHaveLength(1);
    expect(screen.queryByText(risk.chat_message)).toBeNull();
    expect(container.querySelector('.entry-summary')).toBeNull();
    expect(container.textContent).not.toContain('已复核安全条件');
    expect(container.querySelector('[data-relation="uses"]')).toBeNull();
    const check=button('安全条件待核实');
    expect(container.querySelectorAll('.group-turn .expert-avatar')).toHaveLength(1);
    expect(check.closest('.entry-expert')!.querySelector('.expert-avatar')).toBeNull();
    fireEvent.click(check);
    await shown(risk.chat_message);
    expect(container.textContent).toContain('未形成可独立核实的新结论');
    expect(screen.queryByLabelText('复制风控专家回复')).toBeNull();
    fireEvent.click(button('收起原文'));
    expect(screen.queryByText(risk.chat_message)).toBeNull();
    fireEvent.click(button('展开完整讨论'));
    const reference=container.querySelector('[data-relation="uses"]')!;
    expect(reference.textContent).toContain('安全条件待核实');
    expect(reference.textContent).not.toContain(risk.chat_message);
    expect(reference.closest('.group-provenance')).toBeTruthy();
    expect(screen.getByText(risk.chat_message).closest('.group-unverified')?.textContent).toContain('不能作为运动许可');
    expect(screen.getAllByText(answer.chat_message)).toHaveLength(1);
    expect(requests('POST')).toHaveLength(0);
  });

  it('终答不会隐藏关键讨论，同文插话按原顺序定位，跳转会展开对应版本并可返回',async()=>{
    const target=observeScroll();
    const {container}=await openGroup(group());
    const turn=container.querySelector('.group-turn')!;
    const entries=turn.querySelectorAll('.entry');
    expect([...entries].map(e=>e.getAttribute('class'))).toEqual(['entry entry-user','entry entry-expert',
      'entry entry-condition','entry entry-condition','entry entry-expert','entry entry-expert','entry entry-expert','entry entry-summary']);
    expect(readingText(turn)).not.toMatch(/第\d+版|修订自|已有依赖|后台复核|工具计算/);
    expect(turn.querySelector('.group-provenance, .summary-links, [data-relation="change"], [data-relation="revision"]')).toBeNull();
    expect(readingText(entries[1])).toContain('原建议已调整，请勿沿用');
    expect(readingText(entries[1])).not.toMatch(/第一版的晚餐|18:00/);
    expect(entries[1].querySelector('details')?.open).toBe(false);
    expect(entries[4].querySelector('.result-title')?.textContent).toBe('日程核算发现冲突');
    expect(entries[4].textContent).toContain('组会和原先的晚餐重叠');
    expect(entries[5].textContent).toContain('改好晚餐');
    expect(entries[6].querySelector('.result-title')?.textContent).toContain('日程核算');
    for (const i of [4,6]) expect(entries[i].querySelector('.group-heading, .expert-avatar')).toBeNull();
    expect(entries[7].querySelector('.answer-heading')?.textContent).toBe('VitaCouncil');
    const conflict=entries[4].querySelector<HTMLButtonElement>('[data-relation="conflict"]')!;
    const response=entries[5].querySelector<HTMLButtonElement>('[data-relation="response"]')!;
    expect(conflict.textContent).toContain('营养师：1月4日 周二晚餐 18:00–18:30');
    expect(conflict.title).toContain('第1版');
    expect(response.textContent).toContain('日程核算：组会和原先的晚餐重叠');
    expect(response.title).not.toContain('行动教练');
    for (const quote of [conflict,response]) {
      const prose=quote.closest('.entry')!.querySelector('.group-prose')!;
      expect(prose.compareDocumentPosition(quote) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    }
    fireEvent.click(conflict);
    await waitFor(()=>expect(target).toHaveBeenCalledWith({block:'center',behavior:'instant'}));
    expect(document.activeElement).toBe(entries[1].querySelector('[data-meal="'+date+'/dinner"]'));
    expect(entries[1].querySelector('details')?.open).toBe(true);
    expect(entries[1].querySelector('.group-prose')?.textContent).toContain('这是第一版的晚餐。');
    expect(entries[1].querySelector('[data-highlight]')?.textContent).toContain('18:00');
    expect(entries[1].querySelector('[data-highlight] .meal-origin')?.textContent).toBe('旧餐单 · 已有新版');
    fireEvent.click(button('返回刚才的位置'));
    expect(document.activeElement).toBe(conflict);
    fireEvent.click(button('展开完整讨论'));
    expect(button('收起完整讨论').getAttribute('aria-expanded')).toBe('true');
    const refs=turn.querySelectorAll<HTMLButtonElement>('button[data-relation]');
    expect([...refs].map(r=>r.dataset.relation).sort()).toEqual(['change','conflict','response','revision','uses']);
    expect(entries[4].querySelector('.group-provenance')?.textContent).toContain('日程核算 · 第1版 · 工具计算');
    expect(entries[6].querySelector('.group-provenance')?.textContent).toContain('日程核算 · 第2版 · 后台复核');
    const change=entries[4].querySelector<HTMLButtonElement>('[data-relation="change"]')!;
    expect(change.textContent).toContain('还有组会。');
    fireEvent.click(change);
    await waitFor(()=>expect(entries[3].getAttribute('data-highlight')).toBe('true'));
    expect(document.activeElement).toBe(entries[3]);
    expect(entries[2].getAttribute('data-highlight')).toBeNull();
    fireEvent.click(button('返回刚才的位置'));
    expect(document.activeElement).toBe(change);
    expect(requests('POST')).toHaveLength(0);
  });

  it('选餐再点名教练只发送引用指针，过期失败后保留问题和当前对话，可取消引用',async()=>{
    await openGroup(group(),c=>c.method==='POST' ? Response.json({detail:'失效'},{status:422}):undefined);
    fireEvent.click(button('回复营养师第2版'));
    expect(screen.getByRole('group',{name:'引用预览'}).textContent).toContain('17:00');
    const text='@行动教练 这样安排合适吗？';
    send(text);
    await waitFor(()=>expect(requests('POST')).toHaveLength(1));
    const call=requests('POST')[0];
    expect(body(call)).toEqual({text,reply_to:{session_id:team.sessionId,kind:'expert',artifact_id:'meal-2',
      version:2,meal_date:date,meal_slot:'dinner'}});
    expect(call.url).toBe('/api/chat/team-two/follow-up');
    checkHeaders(call,team.id);
    await waitFor(()=>expect(input().value).toBe(text));
    fireEvent.click(button('取消引用'));
    expect(input().value).toBe(text);
    expect(screen.queryByRole('group',{name:'引用预览'})).toBeNull();
    expect(requests('POST')).toHaveLength(1);
    onlyWorkspace();
  });

  it('刚按发送、还没有新会话编号时也能看到引用，避免气泡先消失后跳回',async()=>{
    const waiting=deferred();
    const {container}=await openGroup(group(),c=>c.method==='POST' ? waiting.pending:undefined);
    fireEvent.click(button('回复营养师第2版'));
    const text='@行动教练 看一下明晚的运动。';
    send(text);
    await waitFor(()=>expect(requests('POST')).toHaveLength(1));
    const bubble=container.querySelector<HTMLButtonElement>('.entry-user .own-quote')!;
    const prose=bubble.closest('.entry-user')!.querySelector('.user-bubble')!;
    expect(prose.textContent).toBe(text);
    expect(prose.compareDocumentPosition(bubble) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(bubble.textContent).toBe('营养师：1月4日 周二晚餐 17:00–17:30');
    expect(bubble.title).toContain('营养师 · 第2版');
    expect(body(requests('POST')[0])).toEqual({text,reply_to:{kind:'expert',session_id:team.sessionId,
      artifact_id:'meal-2',version:2,meal_date:date,meal_slot:'dinner'}});
    expect(container.querySelector('.meal-changes')?.textContent).toContain('18:00–18:30 → 17:00–17:30');
    onlyWorkspace();
  });

  it.each([[true,false],[false,false],[true,true]])('复核卡按原件定位，回复只发送本轮已复核的餐次，保留上轮原件 %s，例行复算 %s',async (present,routine)=>{
    const scroll=observeScroll();
    const t=group();
    const menu=t.group_thread!.cards['meal-2'];
    const ref={kind:'expert' as const,session_id:'team-one',artifact_id:'original',version:5};
    const message=routine ? '已按当前条件复算上轮餐单，餐次未改动。':'已核对午餐和晚餐的时间。';
    const checked={...reply(message),artifact_id:'meal-2',artifact_version:2,review_only:true};
    t.artifacts=[checked];t.condition_changes=[];
    t.events=[{...t.events[0],type:'expert_message',payload:checked}];
    t.final_plan!.summary_markdown='本轮餐次保持不变。';
    Object.assign(menu,{source:'review',reviewed_from:ref,links:[]});
    menu.meals=menu.meals!.map(meal=>({...meal,changed:false}));
    t.group_thread={cards:{'meal-2':menu},
      reply:{...ref,author:'nutritionist',state:'published',source:'expert',meal:menu.meals[0]}};
    const prior=snapshot(ref.session_id,'先定一顿午餐。','午餐时段已记下。');
    const original={...reply('上轮的午餐原件。'),artifact_id:ref.artifact_id,artifact_version:ref.version};
    prior.artifacts=[original];
    prior.events=[{...prior.events[0],type:'expert_message',payload:original}];
    prior.group_thread={cards:{original:{role:'nutritionist',version:5,status:'published',source:'expert',
      links:[],meals:structuredClone(menu.meals)}}};
    prior.final_plan!.reply_source='team_model';
    const {container}=await openGroup(t,c=>c.method==='POST' ? deferred().pending:undefined,present ? [prior]:[]);
    const latest=screen.getByText(t.final_plan!.summary_markdown).closest<HTMLElement>('.group-turn')!;
    const review=latest.querySelector<HTMLElement>('.entry-expert')!;
    expect(review.querySelector('.expert-avatar, .group-heading, [data-relation="review"]')).toBeNull();
    if (routine) {
      expect(within(latest).queryByText(message)).toBeNull();
      expect(within(latest).queryByRole('button',{name:'回复餐单第2版'})).toBeNull();
    } else expect(review.querySelector('.result-title')?.textContent).toContain('餐单核对');
    expect(readingText(review)).not.toMatch(/营养师|第\d+版/);
    fireEvent.click(within(latest).getByRole('button',{name:'展开完整讨论'}));
    expect(within(review).getByText(message)).toBeTruthy();
    expect(review.querySelector('.expert-avatar, .group-heading')).toBeNull();
    const link=within(review).getByRole('button',{name:/复核自/});
    expect(link.textContent).toContain(present ? '第1轮餐单 · 第5版' : '上轮餐单 · 第5版');
    expect(link.textContent).toContain('周二午餐 11:30–12:00');
    expect(review.querySelector('.group-provenance')?.textContent).toContain('餐单 · 第2版 · 后台复核');
    scroll.mockClear();
    fireEvent.click(link);
    if (present) {
      const originalRow=screen.getByText(original.chat_message).closest('.entry-expert')!;
      const lunch=originalRow.querySelector('[data-meal="'+date+'/lunch"]')!;
      await waitFor(()=>expect(document.activeElement).toBe(lunch));
      expect(lunch.getAttribute('data-highlight')).toBe('true');
      expect(lunch.closest('details')?.open).toBe(true);
      expect(lunch.textContent).toContain('原餐单 · 后续已复核');
      fireEvent.click(button('返回刚才的位置'));
      expect(document.activeElement).toBe(link);
    } else {
      await screen.findByText('原消息暂时无法打开，已保留引用位置。',{},timeout);
      expect(scroll).not.toHaveBeenCalledWith({block:'center',behavior:'instant'});
      expect(container.querySelector('[data-highlight]')).toBeNull();
    }
    expect(requests('POST')).toHaveLength(0);
    fireEvent.click(within(review).getByRole('button',{name:'回复餐单第2版'}));
    expect(container.querySelector('.reply-author')?.textContent).toBe('回复 餐单');
    expect(container.querySelector('.reply-author')?.getAttribute('title')).toContain('第2版');
    expect(container.querySelector('.reply-detail')?.textContent).toContain('11:30–12:00');
    expect(container.querySelector('.reply-detail')?.textContent).not.toContain('17:00');
    send('@营养师 这餐提前一点。');
    await waitFor(()=>expect(requests('POST')).toHaveLength(1));
    expect(body(requests('POST')[0])).toEqual({text:'@营养师 这餐提前一点。',reply_to:{kind:'expert',session_id:team.sessionId,
      artifact_id:'meal-2',version:2,meal_date:date,meal_slot:'lunch'}});
  },18000);

  it('同文在队列中和纳入之后都按顺序保留原始时间、引用及位置',()=>{
    const t=group();
    const thread=t.group_thread!;
    const first='2027-01-03T11:24:01.000Z', second='2027-01-03T11:24:16.000Z';
    const ref={kind:'question' as const,session_id:team.sessionId!,author:'user' as const,state:'context' as const};
    thread.received={'0':first};
    thread.waiting=[{received:second,reply:ref}];
    t.condition_changes.pop();
    t.events.splice(2,1);
    t.pending_changes=['还有组会。'];
    const old=groupMessages(t,false,0);
    const changes=old.filter(m=>m.role==='condition');
    expect(changes.map(m=>m.createdAt)).toEqual([Date.parse(first),Date.parse(second)]);
    expect(changes.map(m=>m.citation)).toEqual([undefined,ref]);
    const done=group();
    done.group_thread!.received={'0':first,'1':second};
    done.group_thread!.change_replies={'1':ref};
    const results=syncGroupRows(old,done).filter(m=>m.role==='condition');
    expect(results.map(m=>[m.createdAt,m.changeIndex])).toEqual([[Date.parse(first),0],[Date.parse(second),1]]);
    expect(results[1].id).toBe(changes[1].id);
    expect(groupMessages(group(),false,0).filter(m=>m.role==='condition').every(m=>m.receiptTimeUnknown)).toBe(true);
    t.profile.raw_text='还有组会。';
    expect(groupMessages(t,false,0).filter(m=>m.role==='condition')).toHaveLength(2);
  });

  it('预览去掉表头和格式符号，未找到修订或不同版本不展示猜测的时段',()=>{
    expect(shortText('**只动了晚餐。**\n### 周二时间表\n| 时段 | 内容 |\n|---|---|')).toBe('只动了晚餐。');
    expect(shortText('上午不变。晚饭提前一点，有空再过来。',11)).toBe('上午不变。');
    expect(shortText('体检报告（未核实）…')).toBe('体检报告 · 打开原消息查看');
    const t=group(),thread=t.group_thread!,card=thread.cards['meal-2'];
    expect(timeChanges(card,thread)).toHaveLength(1);
    const linked=relatedRows(thread.cards.review,groupMessages(t,false,0),thread,t.session_id);
    expect(linked[0].target.meal_slot).toBe('dinner');
    expect(linked[0].hint).toContain('17:00');
    expect(timeChanges({...card,version:4},thread)).toEqual([]);
    expect(timeChanges({...card,links:[]},thread)).toEqual([]);
    thread.cards['meal-1'].blocked=true;
    expect(timeChanges(card,thread)).toEqual([]);
  });

  it('切换单聊不带入群聊回复，切回原群恢复本页草稿，旧版只提供定位',async()=>{
    await openGroup(group());
    type('我的未发送草稿');
    fireEvent.click(button('回复营养师第1版'));
    expect(screen.getByRole('group',{name:'引用预览'}).textContent).not.toContain('18:00');
    select(single);
    await shown('单人第二答');
    expect(screen.queryByRole('group',{name:'引用预览'})).toBeNull();
    select(team);
    await shown('这次采用提前后的晚饭安排。');
    expect(screen.getByRole('group',{name:'引用预览'}).textContent).toContain('已有新版');
    expect(input().value).toBe('我的未发送草稿');
    expect(requests('POST')).toHaveLength(0);
    onlyWorkspace();
  });

  it('紧急安全回执不重复标成已暂停的风控建议，不能用引用恢复',async()=>{
    const t=group();
    const risk={...reply('程序检查的旧正文'),artifact_id:'risk-stop',expert_id:'risk_auditor' as const};
    t.artifacts=[risk];t.condition_changes=[];
    t.events=[{...t.events[0],payload:risk,event_id:1,type:'expert_message' as const}];
    t.group_thread={cards:{'risk-stop':{role:'risk_auditor',version:1,status:'held',source:'review',links:[]}}};
    t.final_plan!.summary_markdown='请立即优先处理这次紧急情况。';
    t.final_plan!.reply_source='safety';
    const {container}=await openGroup(t);
    expect(screen.getAllByText(t.final_plan!.summary_markdown)).toHaveLength(1);
    const alert=unsignedResult(screen.getByText(t.final_plan!.summary_markdown),'alert');
    expect(alert.textContent).toContain('安全提醒');
    expect(alert.querySelector('.group-reply, .group-quote')).toBeNull();
    expect(container.querySelector('.group-turn .entry-expert')).toBeNull();
    expect(container.textContent).not.toContain('相关建议已暂停');
    expect(container.textContent).not.toContain(risk.chat_message);
    expect(screen.queryByLabelText('回复风控专家第1版')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  });

  it('完整讨论不恢复被撤回或程序拒绝的意见，也不提供回复操作',async()=>{
    const t=group();
    t.group_thread!.cards['meal-1'].blocked=true;
    t.group_thread!.cards['meal-1'].status='held';
    t.group_thread!.cards.conflict.status='withdrawn';
    const {container}=await openGroup(t);
    fireEvent.click(button(/展开完整讨论/));
    expect(container.textContent).not.toContain('这是第一版的晚餐。');
    expect(container.textContent).not.toContain('组会和原先的晚餐重叠。');
    expect(screen.queryByLabelText('回复营养师第1版')).toBeNull();
    expect(screen.queryByLabelText('回复行动教练第1版')).toBeNull();
    expect(screen.queryByLabelText('回复日程核算第1版')).toBeNull();
    const held=container.querySelectorAll('.group-turn .entry-expert');
    expect(held[0].textContent).toContain('原答复未通过核对，不予展示');
    expect(held[1].textContent).toContain('日程核算 · 已撤回，请勿沿用');
    for (const row of [held[0],held[1]]) expect(row.querySelector('button, .expert-avatar, [data-version]')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  });

  it('专业原答只显示一份，保留专业身份，点名文本渲染且不切换侧栏',async()=>{
    const t=group();
    t.profile.raw_text='@营养师 一句话就好。';
    t.artifacts=t.artifacts.slice(0,1); t.events=t.events.slice(0,1);t.condition_changes=[];
    t.group_thread={cards:{'meal-1':{role:'nutritionist',version:1,status:'opinion',source:'expert',links:[]}}};
    t.final_plan!.summary_markdown=t.artifacts[0].chat_message;
    t.final_plan!.reply_source='expert';
    const {container}=await openGroup(t);
    expect(screen.getAllByText('这是第一版的晚餐。')).toHaveLength(1);
    expect(container.querySelector('.group-mention')?.textContent).toBe('@营养师');
    expect(container.querySelector('.group-heading')?.textContent).toContain('营养师');
    expect(container.querySelector('.entry-summary')).toBeNull();
    expect(requests('POST')).toHaveLength(0);
  });
});
