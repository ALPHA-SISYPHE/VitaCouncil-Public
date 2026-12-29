// @vitest-environment jsdom
// 纯合成档案，fetch 替身只处理测试发出的同源路径，不读取任何浏览器真实资料。
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { localHistory, WORKSPACE_KEY } from '../src/localHistory';
import { createWorkspaceStore, emptyProfileDraft } from '../src/utils';
import { MemoryChoice, MemoryPanel } from '../src/components/MemoryPanel';
import { MemoryNotice, useMemory, type MemoryNote } from '../src/memory';

const base = '/api/local/memory';
const original = window.getComputedStyle;
const today = '2026-12-27';
const ownerA = 'fec5db0a-2c6b-492d-bce0-62476d97472d';
const ownerB = 'a68078e3-da65-4ed9-8681-d3a50af31fb0';
const entry:MemoryNote = {
  id:'4'.repeat(32),quote:'平时住处没有冰箱',subject:'self',kind:'scene',scope:'usual',state:'active',
  source:'fitness_schedule',conversation:'a',origin:'关于训练后的晚课',certainty:'confirmed',
  recorded_at:'2026-12-16T15:30:00+08:00',recorded_on:'2026-12-16',changed:'new',
};

let archive:ReturnType<typeof localHistory>;
let page:{today:string;enabled:boolean;revision:string;entries:MemoryNote[]};
let commands:any[];
let requests:RequestInit[];
let failure:number|null;
let draft:string;
let source:string;

beforeEach(async ()=>{
  localStorage.clear();
  sessionStorage.clear();
  vi.stubGlobal('ResizeObserver',class {observe(){} unobserve(){} disconnect(){}});
  vi.stubGlobal('matchMedia',(media:string)=>({
    media,matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),addListener:vi.fn(),removeListener:vi.fn(),
  }));
  vi.stubGlobal('getComputedStyle',(node:Element)=>original.call(window,node));
  commands=[];
  requests=[];
  failure=null;
  draft='';
  source='';
  page={today,enabled:false,revision:'',entries:[]};
  localStorage.setItem(WORKSPACE_KEY,ownerA);
  vi.stubGlobal('fetch',vi.fn(async(url:string,init:RequestInit={})=>{
    if(url==='/api/local/history') return Response.json([],{headers:{'X-Vita-Memory':'supported'}});
    if(url!==base) throw new Error('未允许的请求');
    requests.push(init);
    if(init.method==='PATCH'){
      const action=JSON.parse(String(init.body));
      commands.push(action);
      if(failure || action.revision!==page.revision) return Response.json({detail:'请核对档案'}, {status:failure ?? 409});
      page={...page,revision:String(Number(page.revision)+1)};
      if(action.op==='consent') page.enabled=action.enabled;
      else if(action.op==='save') page.entries=[{...entry,...action.note,source:'manual',changed:action.key?'correction':'new'}];
      else if(action.op==='delete') page.entries=[];
      else if(action.op==='dismiss') page.entries=page.entries.map(row=>row.id===action.key?{...row,remind_on:undefined}:row);
      else if(action.op==='shown') page.entries[0]={...page.entries[0],reminded_on:today};
      else if(action.op==='later') page.entries[0]={...page.entries[0],reminded_on:undefined,remind_on:'2026-12-29'};
    }
    if(init.method==='DELETE') {
      page={today,enabled:false,revision:'',entries:[]};
      return new Response(null,{status:204});
    }
    return Response.json(page);
  }));
  archive=localHistory();
  expect(archive.connect()).toBe(true);
  await archive.list();
  archive.activate('a');
});
afterEach(()=>{
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function Demo({temporary=false,conversation=null,status='idle'}:{
  temporary?:boolean;conversation?:string|null;status?:string;
}) {
  const memory = useMemory(archive,true,temporary,status,conversation,true);
  return <ConfigProvider theme={{token:{motion:false}}}>
    <MemoryNotice memory={memory} welcome={!conversation} onReview={()=>{}} onDraft={next=>{draft=next;}}/>
    {memory && <>
      <MemoryChoice memory={memory}/>
      <MemoryPanel memory={memory} onOpenSource={id=>{source=id;}}/>
      <button onClick={()=>void memory.clear()}>清空</button>
    </>}
  </ConfigProvider>;
}
const button = (name:string|RegExp)=>screen.getByRole('button',{name});
const consent=()=>screen.getByRole('switch',{name:'开启长期档案'});
const ready=async()=>{await screen.findByRole('region',{name:'我的长期记录'});};

describe('工作区和手填表单隔离',()=>{
  it('不同本机身份不读取、改写或清掉另一份手填资料',()=>{
    const a=createWorkspaceStore();
    expect(a.migrate([],{...emptyProfileDraft(),age:'42'},true)).toBe('ok');
    localStorage.setItem(WORKSPACE_KEY,ownerB);
    expect(archive.headers()).toEqual({});
    const b=createWorkspaceStore();
    expect(b.initial.profile.age).toBe('');
    expect(b.initial.persist).toBe(false);
    expect(b.migrate([],{...emptyProfileDraft(),age:'36'},true)).toBe('ok');
    expect(createWorkspaceStore().initial.profile.age).toBe('36');
    expect(a.clear()).toBe('stale');
    expect(createWorkspaceStore().initial.profile.age).toBe('36');
    localStorage.setItem(WORKSPACE_KEY,ownerA);
    expect(createWorkspaceStore().initial.profile.age).toBe('42');
    localStorage.setItem(WORKSPACE_KEY,ownerB);
    expect(b.clear()).toBe('ok');
    localStorage.setItem(WORKSPACE_KEY,ownerA);
    expect(createWorkspaceStore().initial.profile.age).toBe('42');
    localStorage.removeItem(WORKSPACE_KEY);
    expect(createWorkspaceStore().initial.profile.age).toBe('');
  });

  it('同一页面更换工作区后，旧标签页草稿也不会串入新身份',()=>{
    const prior=createWorkspaceStore();
    expect(prior.save([],{...emptyProfileDraft(),age:'48'},false)).toBe('ok');
    localStorage.setItem(WORKSPACE_KEY,ownerB);
    expect(createWorkspaceStore().initial.profile.age).toBe('');
    expect(prior.reload().profile.age).toBe('');
    expect(prior.save([],{...emptyProfileDraft(),age:'52'},false)).toBe('stale');
    localStorage.setItem(WORKSPACE_KEY,ownerA);
    expect(createWorkspaceStore().initial.profile.age).toBe('48');
  });

  it('临时对话无工作区请求头，授权及内容不写入浏览器',async()=>{
    const root=render(<Demo/>);
    await ready();
    expect(archive.headers()['X-Vita-Memory']).toBeUndefined();
    fireEvent.click(consent());
    await waitFor(()=>expect(archive.headers()['X-Vita-Memory']).toBe('1'));
    expect(commands).toEqual([{op:'consent',enabled:true,revision:''}]);
    archive.activate('a',true);
    root.rerender(<Demo temporary/>);
    expect(archive.headers()).toEqual({});
    await screen.findByText(/本次是临时对话/);
    expect({...localStorage}).toEqual({[WORKSPACE_KEY]:ownerA});
    expect(sessionStorage.length).toBe(0);
    expect(requests.every(init=>new Headers(init.headers).get('X-Vita-Workspace')===ownerA && init.cache==='no-store')).toBe(true);
  });

  it('可关停，不会把旧授权写到下个请求',async()=>{
    page.enabled=true;
    page.entries=[entry];
    render(<Demo/>);
    await ready();
    fireEvent.click(consent());
    await screen.findByText(/已暂停使用/);
    expect(archive.headers()['X-Vita-Memory']).toBeUndefined();
    expect(screen.queryByText('补充情况')).toBeNull();
    fireEvent.click(button('清空'));
    await waitFor(()=>expect(screen.queryByText(entry.quote)).toBeNull());
    expect(page.entries).toEqual([]);
    expect(requests.at(-1)?.method).toBe('DELETE');
  });
});

describe('查改删和独立记录',()=>{
  it('档案内更正报告保留同一条的单位与参考区间，测量日期和报告行同步', async()=>{
    const quote='· 项目 检测甲｜日期 2026-12-19｜结果 3.1｜单位 U/L｜参考区间 1-5';
    page.enabled=true;
    page.entries=[{...entry,quote,source:'report',kind:'measurement',scope:'measurement',observed_on:'2026-12-19'}];
    render(<Demo/>);
    await ready();
    fireEvent.click(button(/更\s*正/));
    fireEvent.change(screen.getByLabelText('检查日期'),{target:{value:'2026-12-20'}});
    fireEvent.change(screen.getByLabelText('结果'),{target:{value:'3.6'}});
    fireEvent.click(button('保存更正'));
    await waitFor(()=>expect(commands).toHaveLength(1));
    expect(commands[0].note).toMatchObject({
      quote:quote.replace('12-19','12-20').replace('3.1','3.6'),observed_on:'2026-12-20',
    });
  });
  it('编辑途中另一页已改同一条时，不能用旧草稿覆盖',async()=>{
    page.enabled=true;
    page.entries=[entry];
    render(<Demo/>);
    await ready();
    fireEvent.click(button(/更\s*正/));
    fireEvent.change(screen.getByLabelText('用自己的话说'),{target:{value:'旧草稿'}});
    page={...page,revision:'3',entries:[{...entry,quote:'另一页已经改好'}]};
    fireEvent.focus(window);
    await screen.findByText(/这条记录已在其他页面更新/);
    expect((button('保存更正') as HTMLButtonElement).disabled).toBe(true);
    expect(commands).toHaveLength(0);
  });
  it('展示本人记录来源并支持更正、逐条删除',async()=>{
    page.enabled=true;
    page.entries=[entry];
    render(<Demo/>);
    await ready();
    expect(screen.getByText(entry.quote)).toBeDefined();
    fireEvent.click(button(/查看对话/));
    expect(source).toBe('a');
    fireEvent.click(button(/更\s*正/));
    const field = screen.getByRole('textbox',{name:'用自己的话说'});
    fireEvent.change(field,{target:{value:'工作日晚上可以回家做饭'}});
    fireEvent.click(button('保存更正'));
    await screen.findByText('工作日晚上可以回家做饭');
    expect(commands[0]).toMatchObject({op:'save',key:entry.id,note:{kind:'scene',quote:'工作日晚上可以回家做饭'}});
    expect(JSON.stringify(commands[0])).not.toContain(entry.quote);
    fireEvent.click(button(/删\s*除/));
    expect(page.entries).toHaveLength(1);
    fireEvent.click(button('确认删除'));
    await screen.findByText('先聊聊，随时再补充');
    expect(page.entries).toHaveLength(0);
    expect(JSON.stringify({...localStorage})).not.toContain('工作日');
  },15000);

  it('手动测量必须有结果与原始单位，日期可留空',async()=>{
    page.enabled=true;
    render(<Demo/>);
    await ready();
    fireEvent.click(button('记一次测量'));
    fireEvent.change(screen.getByLabelText('测量项目'),{target:{value:'血压'}});
    fireEvent.change(screen.getByLabelText('结果'),{target:{value:'126/78'}});
    expect((button('加入长期档案') as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByLabelText('单位'),{target:{value:'mmHg'}});
    fireEvent.change(screen.getByLabelText(/测量日期/),{target:{value:''}});
    fireEvent.click(button('加入长期档案'));
    await screen.findByText('血压 126/78 mmHg');
    expect(commands[0].note.observed_on).toBeUndefined();
    expect(commands[0].note).toMatchObject({kind:'measurement',scope:'measurement',quote:'血压 126/78 mmHg'});
  },15000);

  it('冲突时不误报已保存，重新读取后显示另一页更正',async()=>{
    page.enabled=true;
    page.entries=[entry];
    render(<Demo/>);
    await ready();
    page={...page,revision:'2',entries:[{...entry,quote:'新的情况'}]};
    fireEvent.click(button(/删\s*除/));
    fireEvent.click(button('确认删除'));
    await screen.findByText('新的情况');
    expect(screen.getByRole('alert').textContent).toContain('其他页面');
    expect(commands).toHaveLength(1);
  });

  it('普通对话结束后提示本轮确实新增的条目',async()=>{
    page.enabled=true;
    const root=render(<Demo conversation="a" status="running"/>);
    await ready();
    page={...page,revision:'2',entries:[entry]};
    root.rerender(<Demo conversation="a" status="completed"/>);
    await screen.findByText(/已整理 1 条长期记录/);
    fireEvent.click(button('收起档案提示'));
    expect(screen.queryByText(/已整理 1 条/)).toBeNull();
  });
});

describe('只在产品打开时提醒一次',()=>{
  it('未到期也可关掉提醒，原始记录仍可查看',async()=>{
    page.enabled=true;
    page.entries=[{...entry,remind_on:'2026-12-31'}];
    render(<Demo/>);
    await ready();
    fireEvent.click(button('取消提醒'));
    await waitFor(()=>expect(screen.queryByText('取消提醒')).toBeNull());
    expect(commands.map(c=>c.op)).toEqual(['dismiss']);
    expect(screen.getByText(entry.quote)).toBeDefined();
  });

  it('撤销约定以后用服务端最新记录提示，不把新一轮消息误算为已保存',async()=>{
    page.enabled=true;
    page.entries=[{...entry,remind_on:'2026-12-31'}];
    const root=render(<Demo conversation="a" status="running"/>);
    await ready();
    page={...page,revision:'2',entries:[entry]};
    root.rerender(<Demo conversation="a" status="completed"/>);
    await screen.findByText(/原提醒已取消/);
    expect(screen.queryByText(/已整理 1 条/)).toBeNull();
    root.rerender(<Demo conversation="a" status="running"/>);
    expect(screen.queryByText(/原提醒已取消/)).toBeNull();
  });
  it('约定到期可推迟两天，刷新不会反复提醒',async()=>{
    page.enabled=true;
    page.entries=[{...entry,remind_on:today}];
    const root=render(<Demo/>);
    fireEvent.click(await screen.findByText('两天后再说'));
    await waitFor(()=>expect(page.entries[0].remind_on).toBe('2026-12-29'));
    root.unmount();
    render(<Demo/>);
    await ready();
    expect(screen.queryByText('两天后再说')).toBeNull();
    expect(commands.map(c=>c.op)).toEqual(['shown','later']);
  });

  it('点补充只填草稿，重开不再提示',async()=>{
    page.enabled=true;
    page.entries=[{...entry,remind_on:today}];
    const root=render(<Demo/>);
    fireEvent.click(await screen.findByText('现在补充'));
    expect(draft).toContain('就餐条件');
    root.unmount();
    render(<Demo/>);
    await ready();
    expect(screen.queryByText('现在补充')).toBeNull();
    expect(commands.map(c=>c.op)).toEqual(['shown']);
  });

  it('处于临时对话时不认领到期提醒', async()=>{
    page.enabled=true;
    page.entries=[{...entry,remind_on:today}];
    render(<Demo temporary/>);
    await ready();
    await act(async()=>{});
    expect(commands).toEqual([]);
    expect(screen.queryByText('现在补充')).toBeNull();
  });
});
