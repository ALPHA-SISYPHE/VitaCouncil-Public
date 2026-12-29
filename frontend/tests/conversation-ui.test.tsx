// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import VitaCouncilApp from '../src/App';
import type { ExpertResult, HistoryRecord, SessionEvent, SessionSnapshot } from '../src/types';

vi.hoisted(() => {
  if (!('Notification' in window)) Object.defineProperty(window, 'Notification', { value: class {} });
});

const getStyle = window.getComputedStyle;
const expertPath = '/api/experts/risk_auditor/turn';
const timeout = { timeout: 5000 };
const posts: { path: string; body: Record<string, unknown>; signal?: AbortSignal | null }[] = [];
const unmatched: string[] = [];

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  posts.length = unmatched.length = 0;
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal('matchMedia', (media: string) => ({
    media, matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(),
  }));
  // jsdom has neither pseudo-element layout nor a complete set of textarea metrics.
  vi.stubGlobal('getComputedStyle', (node: Element) => {
    const style = getStyle.call(window, node);
    if (node instanceof HTMLTextAreaElement) {
      for (const key of ['padding-top', 'padding-bottom', 'border-top-width', 'border-bottom-width']) {
        if (!Number.isFinite(parseFloat(style.getPropertyValue(key)))) style.setProperty(key, '0px');
      }
    }
    return style;
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  expect(unmatched).toEqual([]);
});

function offline(route: (path: string, init: RequestInit) => Response | Promise<Response> | undefined) {
  vi.stubGlobal('fetch', vi.fn(async (path: string, init: RequestInit = {}) => {
    if (init.method === 'POST') posts.push({ path, body: JSON.parse(String(init.body)), signal: init.signal });
    if (path === '/api/workspace') return Response.json({ model: '离线测试服务', mode: 'custom' });
    if (/^\/api\/experts\/risk_auditor\/turns\/[\w-]+\/progress$/.test(path)) {
      return Response.json({ phase: 'model', model_calls: 0, tool: null });
    }
    const result = route(path, init);
    if (result) return result;
    unmatched.push(path);
    return Response.json({ detail: '测试未提供此接口' }, { status: 500 });
  }));
}

function pendingResponse() {
  let finish!: (response: Response) => void;
  const promise = new Promise<Response>(resolve => { finish = resolve; });
  return { promise, finish: (response: Response) => act(async () => { finish(response); }) };
}

function result(text: string, version = 1): ExpertResult {
  return {
    expert_id: 'risk_auditor', artifact_id: 'risk-' + version, artifact_version: version, chat_message: text,
    structured_artifact: { redlines: [] }, judgments: [], evidences: [], conflicts: [], uncertainties: [],
  };
}

function reply(text: string, version = 1) {
  return Response.json({ thread_id: 'offline-thread', result: result(text, version) });
}

const input = () => screen.getByRole('textbox') as HTMLTextAreaElement;
const type = (value: string) => fireEvent.change(input(), { target: { value } });
const enter = (options: KeyboardEventInit = {}) => {
  const textarea = input();
  act(() => textarea.focus());
  const key = { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, ...options };
  const allowed = fireEvent.keyDown(textarea, key);
  fireEvent.keyUp(textarea, key);
  return allowed;
};
const click = (name: string) => fireEvent.click(
  screen.queryByLabelText(name, { selector: 'button' }) ?? screen.getByRole('button', { name }),
);
const sidebar = () => within(screen.getByLabelText('工作台导航', { selector: 'aside' }));
const chat = () => within(screen.getByRole('main'));
const send = (text: string) => { type(text); click('发送'); };
const ready = () => chat().findByText(/· 可继续追问$/, {}, timeout);

async function openApp(expert = false) {
  const view = render(<ConfigProvider theme={{ token: { motion: false } }}>
    <AntdApp><VitaCouncilApp/></AntdApp>
  </ConfigProvider>);
  await screen.findByText('离线测试服务', {}, timeout);
  if (expert) fireEvent.click(sidebar().getByLabelText('风控专家', { selector: 'button' }));
  return view;
}

describe('健康专家团入口与插话回执',()=>{
  it('主页点名只准备问题，保留原文、群聊和输入焦点，不代发也不切专家',async()=>{
    offline(()=>undefined);
    await openApp();
    const tap=(name:string)=>click('在群里点名'+name);
    tap('营养师');
    expect(input().value).toBe('@营养师 ');
    await waitFor(()=>expect(document.activeElement).toBe(input()));
    enter();
    expect(posts).toHaveLength(0);
    tap('行动教练');
    expect(input().value).toBe('@行动教练 ');
    type('晚餐能提前吗？');
    tap('营养师');
    tap('营养师');
    expect(input().value).toBe('@营养师 晚餐能提前吗？');
    expect(screen.getByLabelText('切换专家，当前健康专家团')).toBeTruthy();
    type('吃饭的安排也想核一核。 @行');
    tap('行动教练');
    expect(input().value).toBe('吃饭的安排也想核一核。 @行动教练 ');
    type('体检报告（已核对）\n保留原文');
    tap('风控专家');
    expect(input().value).toBe('@风控专家 \n体检报告（已核对）\n保留原文');
    expect(posts).toHaveLength(0);
    fireEvent.click(sidebar().getByLabelText('风控专家', { selector: 'button' }));
    expect(screen.queryByLabelText('在群里点名营养师')).toBeNull();
  });

  it.each([0,503,409])('插话未确认只读取状态，不盲重发，区分拒绝和丢回执（%s）',async status=>{
    const sid='unclear-ack';
    const first=[event(sid,1,'等待补充的第一版')];
    offline(path=>{
      if(path==='/api/chat/start') return Response.json({session_id:sid,status:'running'});
      if(path==='/api/chat/'+sid+'/stream?after_event_id=0') return sse(first,vi.fn());
      if(path==='/api/chat/'+sid+'/stream?after_event_id=1') return sse([],vi.fn());
      if(path==='/api/chat/'+sid+'/snapshot') return snapshot(first);
      if(path==='/api/chat/'+sid+'/progress') return Response.json(null);
      if(path==='/api/chat/'+sid+'/condition')
        return status ? Response.json({detail:'拒绝或暂不可达'},{status}) : Promise.reject(new TypeError('lost ACK'));
    });
    await openApp();
    send('离线会诊');
    await chat().findByText('等待补充的第一版',{},timeout);
    send('晚饭提前半小时');
    await screen.findByText(status===409 ? /这次补充未被接受/ : /还不能确认是否收到这次补充/,{},timeout);
    await waitFor(()=>expect(vi.mocked(fetch).mock.calls.some(([p])=>String(p).endsWith('/stream?after_event_id=1'))).toBe(true));
    expect(input().value).toBe('晚饭提前半小时');
    expect(screen.queryByText(/新条件没有提交成功|新条件已提交/)).toBeNull();
    expect(posts.map(r=>r.path)).toEqual(['/api/chat/start','/api/chat/'+sid+'/condition']);
  });
});

describe('单专家对话', () => {
  it('安全停止时突出当轮提醒，不诱导继续聊天，并保留用户自主补充的输入框', async () => {
    const warning = { ...result('离线安全提醒'), structured_artifact: {
      redlines:['离线安全提醒'], assessment_metadata:{mode:'safety_check', reason:'red_flag'},
    }};
    offline(path => path === expertPath ? Response.json({thread_id:'offline-thread',result:warning}) : undefined);
    await openApp(true);
    send('安全中断测试');
    await chat().findByText('请先处理安全提醒', {}, timeout);
    expect(chat().queryByText(/可继续追问/)).toBeNull();
    expect(chat().queryByRole('button', {name:'就医时需要说明哪些情况？'})).toBeNull();
    expect(input().disabled).toBe(false);
    expect(input().placeholder).toContain('安全提醒');
    expect(posts).toHaveLength(1);
  }, 15000);
  it('首页中文输入法确认和 Shift+Enter 不发送，普通回车明确提交一次', async () => {
    offline(path => path === expertPath ? reply('键盘提交的答复') : undefined);
    await openApp(true);
    type('准备通过键盘发送');
    fireEvent.compositionStart(input());
    enter({ isComposing: true });
    fireEvent.compositionEnd(input());
    expect(enter({ shiftKey: true })).toBe(true);
    expect(posts).toHaveLength(0);
    expect(input().value).toBe('准备通过键盘发送');
    enter();
    expect(posts).toHaveLength(1);
    await ready();
    expect(posts).toHaveLength(1);
    expect(posts[0].body.profile).toEqual({ raw_text: '准备通过键盘发送' });
    expect(chat().getAllByText('键盘提交的答复')).toHaveLength(1);
  }, 15000);

  it('等待时可写下一条，回车不会抢发，收到回复后只按用户的操作续问一次', async () => {
    const first = pendingResponse();
    offline(path => path === expertPath ? (posts.length === 1 ? first.promise : reply('第二轮答复', 2)) : undefined);
    await openApp(true);
    send('首轮问题');
    await screen.findByRole('button', { name: '停止等待' }, timeout);
    expect(input().disabled).toBe(false);
    type('准备好的下一条问题');
    enter();
    expect(posts).toHaveLength(1);
    expect(input().value).toBe('准备好的下一条问题');
    await first.finish(reply('首轮答复'));
    await ready();
    expect(input().value).toBe('准备好的下一条问题');
    expect(posts).toHaveLength(1);
    expect((screen.getByRole('button', { name: '发送' }) as HTMLButtonElement).disabled).toBe(false);
    enter();
    expect(posts).toHaveLength(2);
    enter();
    await chat().findByText('第二轮答复', {}, timeout);
    expect(posts.map(post => post.path)).toEqual([expertPath, expertPath]);
    expect(posts[1].body).toEqual({
      profile: { raw_text: '准备好的下一条问题' }, thread_id: 'offline-thread', turn_id: expect.any(String),
    });
    expect(posts[1].body.turn_id).not.toBe(posts[0].body.turn_id);
    expect(chat().getAllByText('准备好的下一条问题')).toHaveLength(1);
    expect(chat().getAllByText('首轮答复')).toHaveLength(1);
  }, 15000);

  it('停止后只恢复草稿，明确重试才复用本轮标识，迟到的旧响应不会覆盖新回复', async () => {
    const first = pendingResponse();
    offline(path => path === expertPath ? (posts.length === 1 ? first.promise : reply('找回的答复')) : undefined);
    await openApp(true);
    send('等一等再问');
    fireEvent.click(await screen.findByRole('button', { name: '停止等待' }, timeout));
    await screen.findByText(/已停止本机等待/, {}, timeout);
    expect(posts[0].signal?.aborted).toBe(true);
    expect(input().value).toBe('等一等再问');
    expect(posts).toHaveLength(1);
    click('发送');
    await ready();
    expect(posts[0].body.turn_id).toEqual(expect.any(String));
    expect(posts[1].body).toEqual(posts[0].body);
    await first.finish(reply('旧请求的迟到回复'));
    expect(posts).toHaveLength(2);
    expect(chat().queryByText('旧请求的迟到回复')).toBeNull();
    expect(chat().getAllByText('找回的答复')).toHaveLength(1);
  }, 15000);

  it('等待时已在编辑下一条，停止和旧回复到达均不会替换或发送这份草稿', async () => {
    const first = pendingResponse();
    offline(path => path === expertPath ? first.promise : undefined);
    await openApp(true);
    send('需要停止等待的首问');
    await screen.findByRole('button', { name: '停止等待' }, timeout);
    type('这是我还没写完的下一条问题');
    click('停止等待');
    expect(posts[0].signal?.aborted).toBe(true);
    expect(input().value).toBe('这是我还没写完的下一条问题');
    await first.finish(reply('停止等待后才返回的答复'));
    expect(input().value).toBe('这是我还没写完的下一条问题');
    expect(chat().queryByText('停止等待后才返回的答复')).toBeNull();
    expect(posts).toHaveLength(1);
  }, 15000);

  it('停止后换问题，先取回后台已完成的版本，下一问保留草稿并由用户另行确认', async () => {
    const stopped = pendingResponse();
    offline(path => {
      if (path === expertPath+'s/receipt') return reply('已经在后台处理的答复', 2);
      if (path === expertPath) return posts.length === 1 ? reply('最初答复') :
        posts.length === 2 ? stopped.promise : reply('新的解释',3);
    });
    await openApp(true);
    send('最初的问题');
    await ready();
    send('上一条提交');
    click('停止等待');
    send('请再解释一下');
    await chat().findByText(/已找回刚才在后台完成的答复/, {}, timeout);
    await ready();
    expect(input().value).toBe('请再解释一下');
    expect(posts).toHaveLength(3);
    expect(posts[2].body).toEqual({thread_id:'offline-thread',turn_id:posts[1].body.turn_id});
    expect(chat().getAllByText('上一条提交')).toHaveLength(1);
    expect(chat().getAllByText('已经在后台处理的答复')).toHaveLength(1);
    await stopped.finish(reply('已经在后台处理的答复',2));
    click('发送');
    await chat().findByText('新的解释', {}, timeout);
    expect(posts[3].body.profile).toEqual({raw_text:'请再解释一下'});
    expect(chat().getAllByText('已经在后台处理的答复')).toHaveLength(1);
  },20000);

  it('未提交的失败续问没有回执，允许发送新的问题，不能再执行上一条', async () => {
    offline(path => {
      if (path === expertPath+'s/receipt') return Response.json(null);
      if (path === expertPath) return posts.length === 1 ? reply('最初答复') :
        posts.length === 2 ? Response.json({detail:'提交失败'}, {status:502}) : reply('新答复',2);
    });
    await openApp(true);
    send('最初问题');
    await ready();
    send('上一条提交');
    await chat().findByText('提交失败',{},timeout);
    send('换个问题');
    await chat().findByText('新答复',{},timeout);
    expect(posts.map(post => post.path)).toEqual([expertPath,expertPath,expertPath+'s/receipt',expertPath]);
    expect(posts[3].body.profile).toEqual({raw_text:'换个问题'});
    expect(input().value).toBe('');
  },20000);

  it('等待中刷新并重开历史不会补发，手动重试保留原问题和原请求标识', async () => {
    const first = pendingResponse();
    offline(path => path === expertPath ? (posts.length === 1 ? first.promise : reply('已恢复答复')) : undefined);
    const view = await openApp(true);
    send('刷新前的问题');
    await screen.findByRole('button', { name: '停止等待' }, timeout);
    view.unmount();
    expect(posts[0].signal?.aborted).toBe(true);
    await openApp();
    fireEvent.click(sidebar().getByText('刷新前的问题'));
    await screen.findByText(/离开页面时回复尚未送达/, {}, timeout);
    await first.finish(reply('已离开的对话回复'));
    expect(input().value).toBe('刷新前的问题');
    expect(posts).toHaveLength(1);
    click('发送');
    await ready();
    expect(posts).toHaveLength(2);
    expect(posts[1].body).toEqual(posts[0].body);
    expect(chat().getAllByText('已恢复答复')).toHaveLength(1);
    expect(chat().queryByText('已离开的对话回复')).toBeNull();
  }, 15000);

  it('续问失效后带上问题新建只填入原问题，主动发送时不携带过期会话标识', async () => {
    offline(path => {
      if (path !== expertPath) return;
      if (posts.length === 2) return Response.json({ detail: '会话已失效' }, { status: 404 });
      return reply(posts.length === 1 ? '第一段答复' : '新对话的答复');
    });
    await openApp(true);
    send('第一段咨询');
    await ready();
    send('过期前刚发的续问');
    const restore = await screen.findByRole('button', { name: '带上问题新建' }, timeout);
    expect(posts[1].body.thread_id).toBe('offline-thread');
    expect(chat().getAllByText('第一段答复')).toHaveLength(1);
    fireEvent.click(restore);
    expect(input().value).toBe('过期前刚发的续问');
    expect(posts).toHaveLength(2);
    click('发送');
    await ready();
    expect(posts).toHaveLength(3);
    expect(posts[2].path).toBe(expertPath);
    expect(posts[2].body).toEqual({ profile: { raw_text: '过期前刚发的续问' }, turn_id: expect.any(String) });
    expect(posts[2].body.turn_id).not.toBe(posts[1].body.turn_id);
    expect(chat().getAllByText('新对话的答复')).toHaveLength(1);
    expect(chat().queryByText('第一段答复')).toBeNull();
  }, 15000);
});

function event(session: string, id: number, text?: string): SessionEvent {
  return {
    session_id: session, event_id: id, timestamp: '2026-12-24T12:00:00Z',
    type: text ? 'expert_message' : 'session_completed', payload: text ? result(text, id) : {},
  };
}

function snapshot(events: SessionEvent[]) {
  const value: SessionSnapshot = {
    session_id: events[0].session_id, status: events.at(-1)?.type === 'session_completed' ? 'completed' : 'running',
    profile: { raw_text: '离线会诊' }, mode: 'dynamic', pending_clarification: null, final_plan: null,
    artifacts: events.filter(row => row.type === 'expert_message').map(row => row.payload),
    evidences: [], judgments: [], conflicts: [], dispatch_logs: [], condition_changes: [], events,
  };
  return Response.json(value);
}

function sse(events: SessionEvent[], cancel?: () => void) {
  const bytes = new TextEncoder().encode(events.map(row => 'data: ' + JSON.stringify(row) + '\n\n').join(''));
  return new Response(new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(bytes);
      if (!cancel) controller.close();
    },
    cancel,
  }), { headers: { 'Content-Type': 'text/event-stream' } });
}

describe('后台会话失效后在这里继续', () => {
  function localHistory() {
    const records = JSON.parse(sessionStorage.getItem('vitacouncil.next.v1.history') ?? '[]') as HistoryRecord[];
    expect(records).toHaveLength(1);
    expect(sidebar().getAllByText(records[0].title)).toHaveLength(1);
    return records[0];
  }

  async function editAfterExpiry(question: string, edited: string) {
    send(question);
    const resume = await chat().findByRole('button', { name: '在这里继续' }, timeout);
    expect(chat().getByRole('button', { name: '带上问题新建' })).toBeDefined();
    expect(posts).toHaveLength(2);
    const before = vi.mocked(fetch).mock.calls.length;
    fireEvent.click(resume);
    await chat().findByText(/旧消息、计划和档案不会自动发送/, {}, timeout);
    expect(input().disabled).toBe(false);
    expect(input().value).toBe(question);
    type(edited);
    expect(input().value).toBe(edited);
    expect(fetch).toHaveBeenCalledTimes(before);
    expect(sessionStorage.getItem('vitacouncil.next.v1.history')).not.toContain(edited);
  }

  function expectSameHistory(id: string, transcript: string[]) {
    expect(localHistory().id).toBe(id);
    expect(chat().getAllByText(/从这里重新开始，前面的内容仅供回看/)).toHaveLength(1);
    for (const text of transcript) {
      // The first question can also be the heading. Count only actual conversation messages.
      expect(chat().getAllByText(text).filter(node => node.closest('[data-message]'))).toHaveLength(1);
    }
  }

  it('单专家保留原卡片，重新提交不带旧档案或线程，后续只使用新线程', async () => {
    offline(path => {
      if (path !== expertPath) return;
      if (posts.length === 1) return reply('此前专家的答复');
      if (posts.length === 2) return Response.json({ detail: '会话已失效' }, { status: 404 });
      const text = posts.length === 3 ? '重新开始后的答复' : '新线程的第二次答复';
      return Response.json({ thread_id: 'renewed-thread', result: result(text, posts.length - 2) });
    });
    await openApp(true);
    fireEvent.click(sidebar().getByLabelText('健康档案', { selector: 'button' }));
    const profile = within(await screen.findByRole('dialog', {}, timeout));
    fireEvent.change(profile.getByLabelText('年龄'), { target: { value: '43' } });
    fireEvent.click(profile.getByRole('button', { name: '保存健康档案' }));
    await chat().findByText('本次不附档案', {}, timeout);
    send('第一段专家咨询');
    await ready();
    expect(posts[0].body.profile).toMatchObject({ age: 43 });
    const original = localHistory();
    await editAfterExpiry('原来想问的问题', '编辑后只发送这句话');
    expect(posts[1].body.thread_id).toBe('offline-thread');
    click('发送');
    await chat().findByText('重新开始后的答复', {}, timeout);
    await ready();
    expect(posts[2].body).toEqual({ profile: { raw_text: '编辑后只发送这句话' }, turn_id: expect.any(String) });
    expect(posts[2].body.turn_id).not.toBe(posts[1].body.turn_id);
    send('再解释一次');
    await chat().findByText('新线程的第二次答复', {}, timeout);
    await ready();
    expect(posts.map(post => post.path)).toEqual(Array(4).fill(expertPath));
    expect(posts[3].body).toEqual({
      thread_id: 'renewed-thread', turn_id: expect.any(String), profile: { raw_text: '再解释一次' },
    });
    expectSameHistory(original.id, [
      '第一段专家咨询', '此前专家的答复', '编辑后只发送这句话', '重新开始后的答复', '再解释一次', '新线程的第二次答复',
    ]);
  }, 30000);

  it('专家团过期后先新建后台会诊，再以新会诊编号续问，本地旧消息仍在', async () => {
    const batches = [
      [event('expired-team', 1, '原会诊的答复'), event('expired-team', 2)],
      [event('fresh-team', 1, '新会诊的答复'), event('fresh-team', 2)],
      [event('fresh-next', 1, '新会诊追问的答复'), event('fresh-next', 2)],
    ];
    offline(path => {
      if (path === '/api/chat/expired-team/follow-up') return Response.json({ detail: '会话不存在' }, { status: 404 });
      if (path === '/api/chat/start') {
        return Response.json({ session_id: posts.length === 1 ? 'expired-team' : 'fresh-team', status: 'running' });
      }
      if (path === '/api/chat/fresh-team/follow-up') return Response.json({ session_id: 'fresh-next', status: 'running' });
      for (const batch of batches) {
        const base = '/api/chat/' + batch[0].session_id;
        if (path === base + '/stream?after_event_id=0') return sse(batch);
        if (path === base + '/snapshot') return snapshot(batch);
      }
    });
    await openApp();
    send('此前的团队问题');
    await ready();
    const original = localHistory();
    await editAfterExpiry('会诊失效前的追问', '只按这次的条件安排');
    click('发送');
    await chat().findByText('新会诊的答复', {}, timeout);
    await ready();
    expect(posts[2].body).toEqual({ profile: { raw_text: '只按这次的条件安排' }, mode: 'dynamic', use_memory: false });
    send('继续核对新安排');
    await chat().findByText('新会诊追问的答复', {}, timeout);
    await ready();
    expect(posts.map(post => post.path)).toEqual([
      '/api/chat/start', '/api/chat/expired-team/follow-up', '/api/chat/start', '/api/chat/fresh-team/follow-up',
    ]);
    expect(posts[3].body).toEqual({ text: '继续核对新安排' });
    expectSameHistory(original.id, [
      '此前的团队问题', '原会诊的答复', '只按这次的条件安排', '新会诊的答复', '继续核对新安排', '新会诊追问的答复',
    ]);
  }, 30000);
});

describe('页面内的对话草稿', () => {
  const prefix = 'vitacouncil.next.v1.';
  const visit = (title: string) => fireEvent.click(sidebar().getByText(title));
  const choose = (name: string) => fireEvent.click(sidebar().getByLabelText(name, { selector: 'button' }));

  it('专家与团队草稿分开，切换咨询对象和新建后可继续编辑，主动发送才移除对应草稿', async () => {
    sessionStorage.setItem(prefix + 'profile', JSON.stringify({ age: '41' }));
    const writes = vi.spyOn(Storage.prototype, 'setItem');
    const team = [event('team-draft', 1, '团队已答复'), event('team-draft', 2)];
    offline(path => {
      if (path === expertPath) return reply('专家已答复', posts.length);
      if (path === '/api/chat/start') return Response.json({ session_id: 'team-draft', status: 'running' });
      if (path === '/api/chat/team-draft/stream?after_event_id=0') return sse(team);
      if (path === '/api/chat/team-draft/snapshot') return snapshot(team);
    });
    await openApp(true);
    send('单人讨论');
    await ready();
    type('  专家私有草稿\n第二行  ');
    choose('健康专家团');
    expect(input().value).toBe('');
    type('首页手写问题');
    choose('风控专家');
    expect(input().value).toBe('首页手写问题');
    choose('健康专家团');
    expect(input().value).toBe('首页手写问题');
    send('团队讨论');
    await ready();
    type('团队私有草稿');
    visit('单人讨论');
    expect(input().value).toBe('  专家私有草稿\n第二行  ');
    visit('团队讨论');
    expect(input().value).toBe('团队私有草稿');
    choose('新对话');
    expect(input().value).toBe('');
    visit('单人讨论');
    expect(input().value).toBe('  专家私有草稿\n第二行  ');
    expect(posts).toHaveLength(2);
    expect(writes.mock.calls.some(([, value]) => /私有草稿|首页手写问题/.test(value))).toBe(false);
    click('发送');
    await ready();
    expect(posts).toHaveLength(3);
    expect(posts[2].body).toEqual({
      thread_id: 'offline-thread', turn_id: expect.any(String), profile: { raw_text: '专家私有草稿\n第二行' },
    });
    visit('团队讨论');
    expect(input().value).toBe('团队私有草稿');
    visit('单人讨论');
    expect(input().value).toBe('');
    expect(writes.mock.calls.some(([, value]) => value.includes('团队私有草稿'))).toBe(false);
  }, 60000);

  it.each(['离开对话', '停止等待'])('%s 时保留下一条草稿，重新挂载只恢复已提交的问题', async action => {
    const persistent = action === '停止等待';
    if (persistent) localStorage.setItem(prefix + 'optIn', 'yes');
    const writes = vi.spyOn(Storage.prototype, 'setItem');
    const pending = pendingResponse();
    offline(path => path === expertPath ? pending.promise : undefined);
    const view = await openApp(true);
    send('已提交的问题');
    await screen.findByLabelText('停止等待', { selector: 'button' }, timeout);
    type('还在编辑的私密追问');
    if (persistent) click('停止等待');
    choose('新对话');
    expect(posts[0].signal?.aborted).toBe(true);
    expect(input().value).toBe('');
    visit('已提交的问题');
    await pending.finish(reply('已离开页面的回复'));
    expect(input().value).toBe('还在编辑的私密追问');
    expect(chat().queryByText('已离开页面的回复')).toBeNull();
    type('');
    choose('新对话');
    visit('已提交的问题');
    expect(input().value).toBe('');
    type('还在编辑的私密追问二');
    view.unmount();
    const stored = (persistent ? localStorage : sessionStorage).getItem(prefix + 'history');
    expect(stored).toContain('已提交的问题');
    expect(writes.mock.calls.some(([, value]) => value.includes('私密追问'))).toBe(false);
    await openApp();
    visit('已提交的问题');
    expect(input().value).toBe('已提交的问题');
    expect(posts).toHaveLength(1);
  }, 45000);

  it('跨标签清除后即使同一历史标识重新出现也无法找回旧草稿', async () => {
    localStorage.setItem(prefix + 'optIn', 'yes');
    offline(path => path === expertPath ? reply('已收到问题') : undefined);
    await openApp(true);
    send('曾共享的对话');
    await ready();
    type('只在当前页面可见的文字');
    const key = prefix + 'history';
    const oldValue = localStorage.getItem(key)!;
    expect(oldValue).not.toContain('只在当前页面可见的文字');
    localStorage.removeItem(key);
    fireEvent(window, new StorageEvent('storage', { key, oldValue, storageArea: localStorage }));
    expect(sidebar().queryByText('曾共享的对话')).toBeNull();
    expect(input().value).toBe('');
    localStorage.setItem(key, oldValue);
    fireEvent(window, new StorageEvent('storage', { key, newValue: oldValue, storageArea: localStorage }));
    visit('曾共享的对话');
    expect(input().value).toBe('');
    expect(posts).toHaveLength(1);
  }, 30000);

  it('清除本机历史会关闭当前对话，输入框和浏览器存储都不保留草稿', async () => {
    offline((path, init) => {
      if (path === expertPath) return reply('已收到问题');
      if (path === '/api/experts/risk_auditor/threads/offline-thread' && init.method === 'DELETE') {
        return new Response(null, { status: 204 });
      }
    });
    await openApp(true);
    send('准备清除的对话');
    await ready();
    type('不能带到下一段对话');
    choose('数据与隐私设置');
    fireEvent.click(await screen.findByRole('button', { name: '清除本机历史和档案' }, timeout));
    fireEvent.click(await screen.findByRole('button', { name: '全部清除' }, timeout));
    await screen.findByText('开始第一次对话', {}, timeout);
    expect(input().value).toBe('');
    expect(sessionStorage.getItem(prefix + 'history')).toBeNull();
    expect(localStorage.getItem(prefix + 'history')).toBeNull();
    expect(posts).toHaveLength(1);
  }, 30000);

  it('新增第十九段对话时淘汰未置顶的旧记录，旧草稿不能进入新对话', async () => {
    const key = prefix + 'history';
    const records = Array.from({ length: 18 }, (_, index) => ({
      id: 'previous-' + index, title: index ? '置顶记录' + index : '即将淘汰的记录',
      mode: 'expert', expertId: 'risk_auditor', chatMode: 'dynamic', status: 'completed', messages: [],
      pinned: index > 0, createdAt: index, updatedAt: index,
    }));
    sessionStorage.setItem(key, JSON.stringify(records));
    offline(path => path === expertPath ? reply('新对话的回应') : undefined);
    await openApp();
    visit('即将淘汰的记录');
    await ready();
    type('旧记录还未发送的追问');
    choose('新对话');
    expect(input().value).toBe('');
    send('新增记录');
    await ready();
    expect(sidebar().queryByText('即将淘汰的记录')).toBeNull();
    expect(posts).toHaveLength(1);
    expect(posts[0].body.profile).toEqual({ raw_text: '新增记录' });
    const stored = sessionStorage.getItem(key)!;
    expect(JSON.parse(stored)).toHaveLength(18);
    expect(stored).not.toContain('即将淘汰的记录');
    expect(stored).not.toContain('旧记录还未发送的追问');
    visit('置顶记录1');
    expect(input().value).toBe('');
  }, 30000);
});

it('紧急插话的独立提醒在两次续问后仍保留于原轮，重取终态不重复显示', async () => {
  const alert = '针对家人的情况，请优先联系当地急救服务。';
  const batches = ['first','second','third'].map((id,n) => [event(id,1,'答复'+n),event(id,2)]);
  offline(path => {
    const start = ['/api/chat/start','/api/chat/first/follow-up','/api/chat/second/follow-up'].indexOf(path);
    if (start >= 0) return Response.json({session_id:batches[start][0].session_id,status:'running'});
    for (const batch of batches) {
      const key=batch[0].session_id;
      if (path === '/api/chat/'+key+'/stream?after_event_id=0') return sse(batch);
      if (path === '/api/chat/'+key+'/snapshot') {
        if (key !== 'first') return snapshot(batch);
        return snapshot(batch).json().then(data => Response.json({...data,safety_interrupted:true,final_plan:{
          meal_plan:null,exercise_and_schedule:null,risk_redlines:[alert],adopted_judgment_ids:[],
          uncertainty_clinic_list:[],quarantine_notes:[],unresolved_conflicts:[],summary_markdown:alert,
        }}));
      }
    }
  });
  await openApp();
  send('第一问');
  await chat().findByText(alert,{},timeout);
  for (const step of [1,2]) {
    send('接着问'+step);
    await chat().findByText('答复'+step,{},timeout);
    await ready();
    expect(chat().getAllByText(alert)).toHaveLength(1);
    expect(chat().getByText(alert).compareDocumentPosition(chat().getByText('接着问1')) &
      Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  }
},20000);

it('专家团暂停只断开接收，按游标重连接续消息，完成后沿原会话续问且不重复', async () => {
  const first = [event('team-a', 1, '暂停前的答复')];
  const resumed = [...first, event('team-a', 2, '重连后的答复'), event('team-a', 3)];
  // The next session intentionally restarts both event and artifact numbering at 1.
  const next = [event('team-b', 1, '续问的答复'), event('team-b', 2)];
  const cancelled = vi.fn();
  const streams: [string, string | null][] = [];
  let reconnected = false;
  offline((path, init) => {
    if (path.includes('/stream?')) streams.push([path, new Headers(init.headers).get('Last-Event-ID')]);
    switch (path) {
      case '/api/chat/start': return Response.json({ session_id: 'team-a', status: 'running' });
      case '/api/chat/team-a/stream?after_event_id=0': return sse(first, cancelled);
      case '/api/chat/team-a/stream?after_event_id=1':
        reconnected = true;
        return sse(resumed); // Replay the boundary event as well.
      case '/api/chat/team-a/snapshot': return snapshot(reconnected ? resumed : first);
      case '/api/chat/team-a/follow-up': return Response.json({ session_id: 'team-b', status: 'running' });
      case '/api/chat/team-b/stream?after_event_id=0': return sse(next);
      case '/api/chat/team-b/snapshot': return snapshot(next);
    }
  });
  await openApp();
  send('请帮我做一份计划');
  await chat().findByText('暂停前的答复', {}, timeout);
  type('帮我调整下周安排');
  click('暂停接收');
  expect(screen.getByRole('alert').textContent).toContain('已暂停接收更新');
  expect(cancelled).toHaveBeenCalledTimes(1);
  expect(input().disabled).toBe(true);
  expect(posts).toHaveLength(1);
  click('重新连接');
  await chat().findByText('重连后的答复', {}, timeout);
  await ready();
  expect(input().value).toBe('帮我调整下周安排');
  expect(posts).toHaveLength(1);
  click('发送');
  await chat().findByText('续问的答复', {}, timeout);
  await ready();
  expect(posts.map(post => post.path)).toEqual(['/api/chat/start', '/api/chat/team-a/follow-up']);
  expect(posts[1].body).toEqual({ text: '帮我调整下周安排' });
  expect(streams).toEqual([
    ['/api/chat/team-a/stream?after_event_id=0', null],
    ['/api/chat/team-a/stream?after_event_id=1', '1'],
    ['/api/chat/team-b/stream?after_event_id=0', null],
  ]);
  for (const text of ['暂停前的答复', '重连后的答复', '帮我调整下周安排', '续问的答复']) {
    expect(chat().getAllByText(text)).toHaveLength(1);
  }
}, 20000);

describe('团队消息与终版同步', () => {
  const historyKey = 'vitacouncil.next.v1.history';
  const saved = () => JSON.parse(sessionStorage.getItem(historyKey)!) as HistoryRecord[];

  it.each(['这次接待中断了。','可以换个说法再试一次。\n\n本轮有请求失败（模型服务连接失败），未切换到其他模型。请稍后重试。'])(
    '未接到有效任务时允许编辑原话，保留用户草稿且不会自动发送 %s', async summary => {
    const sid = 'intake-failure';
    const stored = await snapshot([event(sid,1)]).json();
    stored.dispatch_logs=[{step_index:1,action:'SYNTHESIZE_AND_STOP',coordination:{adoption:'rejected'}}];
    stored.final_plan={summary_markdown:summary,reply_source:'checked_summary',
      risk_redlines:[],adopted_judgment_ids:[],uncertainty_clinic_list:[],quarantine_notes:[],unresolved_conflicts:[]};
    const record:HistoryRecord={id:'old',title:'晚餐提早',mode:'team',chatMode:'dynamic',expertId:'nutritionist',
      status:'completed',sessionId:sid,snapshot:stored,createdAt:1,updatedAt:2,messages:[
        {id:'user-1',role:'user',content:'能不能把晚餐提早半小时',createdAt:1}]};
    sessionStorage.setItem(historyKey,JSON.stringify([record]));
    offline(()=>undefined);
    await openApp();
    fireEvent.click(await sidebar().findByText(record.title));
    await chat().findByText(/本轮未完成 · 可重试$/,{},timeout);
    if(summary.includes('连接失败')){
      await chat().findByText(/重试时可以直接用原话/,{},timeout);
      expect(chat().queryByText(/换个说法/)).toBeNull();
      expect(chat().getAllByText(/模型服务连接失败/)).toHaveLength(1);
    }
    const edit = await chat().findByRole('button',{name:'重新编辑问题'},timeout);
    fireEvent.click(edit);
    expect(input().value).toBe(record.messages[0].content);
    type('我已经在写新问题');
    expect(chat().queryByRole('button',{name:'重新编辑问题'})).toBeNull();
    expect(input().value).toBe('我已经在写新问题');
    expect(posts).toHaveLength(0);
  },15000);

  it('恢复后首页可以直达上轮计划，补充前发言藏在讨论中，不能作为当前建议', async () => {
    const sid = 'interruption';
    const rows = [event(sid, 1, '饭后出门散步'), event(sid, 2, '先不要负重'), event(sid, 3)];
    rows[0].payload.expert_id = 'nutritionist';
    const stored = await snapshot(rows).json();
    stored.events = [];
    stored.final_plan = {
      summary_markdown:'晚餐仍按原安排，暂停训练。', reply_source:'team_model',
      risk_redlines:[],adopted_judgment_ids:[],uncertainty_clinic_list:[],quarantine_notes:[],
      unresolved_conflicts:[],exercise_and_schedule:null,
      meal_plan:{daily_plans:{'2099-01-01':{meals:[{
        meal_kind:'catalog',meal_slot:'dinner',scene:'canteen',start_time:'18:00',end_time:'18:30',
        meal_kcal:561,cost_rmb:16,foods:['清炒菜心'],
      }],total_cost_rmb:16,total_intake_kcal:561,budget_passed:null}}},
    };
    const record:HistoryRecord = {
      id:'prior',title:'给我排晚餐和训练',mode:'team',chatMode:'dynamic',expertId:'nutritionist',
      status:'completed',sessionId:sid,snapshot:stored,createdAt:1,updatedAt:2,messages:[
        {id:'user-1',role:'user',content:'给我排晚餐和训练',createdAt:1},
        {id:'event-interruption-risk-1-v1',role:'expert',expertId:'nutritionist',content:'饭后出门散步',createdAt:2},
        {id:'extra',role:'condition',content:'脚疼，今天先别练了',createdAt:3},
        {id:'event-interruption-risk-2-v2',role:'expert',expertId:'risk_auditor',content:'先不要负重',createdAt:4},
      ],
    };
    sessionStorage.setItem(historyKey, JSON.stringify([record]));
    offline(()=>undefined);
    await openApp();
    fireEvent.click(await screen.findByText('打开上次的计划'));
    await screen.findByText('清炒菜心',{},timeout);
    click('关闭工作台');
    await chat().findByText('晚餐仍按原安排，暂停训练。',{},timeout);
    expect(chat().queryByText('饭后出门散步')).toBeNull();
    fireEvent.click(chat().getByText(/· 协作记录/));
    await chat().findByText('先不要负重',{},timeout);
    const old = chat().getByText(/补充前的营养师意见/).closest('details')!;
    expect(old.open).toBe(false);
    expect(old.textContent).toContain('饭后出门散步');
    expect(posts).toHaveLength(0);
  }, 15000);

  it.each(['选项','自由回答','先跳过'] as const)('一问三选 · %s 接回原任务，只提交一次', async mode => {
    const sid = 'single-query';
    const title = '工作日午饭一般怎么解决？';
    const options = ['去单位食堂','带饭上班','叫外卖'];
    const detail = '周一二食堂，其他时候我自己带。';
    const request = {questions:[title],options,reason:'决定要不要备菜',default_assumptions:[]};
    const ask = {...event(sid,1),type:'clarification_required' as const,payload:request};
    const finished = [ask,event(sid,2,'继续原先的午餐安排'),event(sid,3)];
    let answered = false;
    offline((path) => {
      if (path === '/api/chat/start') return Response.json({session_id:sid,status:'running'});
      if (path.endsWith('/progress')) return Response.json(null);
      if (path.endsWith('/clarify')) {
        answered = true;
        return Response.json({session_id:sid,status:'running'});
      }
      if (path.endsWith('/stream?after_event_id=0')) return sse([ask],vi.fn());
      if (path.endsWith('/stream?after_event_id=1')) return sse(finished.slice(1));
      if (path.endsWith('/snapshot')) return answered ? snapshot(finished) : snapshot([ask]).json().then(s=>
        Response.json({...s,status:'waiting_clarification',pending_clarification:request}));
    });
    await openApp();
    send('给我挑下周的午餐');
    const group=within(await screen.findByRole('group',{name:title},timeout));
    for(const name of options) expect(group.getByRole('button',{name})).toBeTruthy();
    if (mode === '自由回答') {
      click('我自己说');
      expect(posts).toHaveLength(1);
      send(detail);
    } else click(mode==='选项' ? options[1] : '稍后再说');
    await chat().findByText('继续原先的午餐安排',{},timeout);
    expect(posts.map(({path})=>path)).toEqual(['/api/chat/start','/api/chat/single-query/clarify']);
    expect(posts[1].body).toEqual(mode==='先跳过' ? {answers:null,skip:true} :
      {answers:{[title]:mode==='选项' ? options[1] : detail},skip:false});
    expect(screen.queryByRole('group',{name:title})).toBeNull();
  }, 15000);

  it('03-E 合并提问时保留专业建议，主输入框能一次补充多人信息并带上原问题版本', async () => {
    const sid='joint-query';
    const request={questions:['想安排几天？','晚课几点结束？'],help:'今天先在去教室前留出用餐时间。',
      asked_by:'nutritionist',options:['两天','三天'],reason:'协调取餐和赶路',default_assumptions:[],clarification_id:'ask-new'};
    const ask={...event(sid,1),type:'clarification_required' as const,payload:request};
    const finished=[ask,event(sid,2,'已按新时间接续'),event(sid,3)];
    let answered=false;
    offline(path=>{
      if(path==='/api/chat/start') return Response.json({session_id:sid,status:'running'});
      if(path.endsWith('/progress')) return Response.json(null);
      if(path.endsWith('/clarify')) { answered=true; return Response.json({session_id:sid,status:'running'}); }
      if(path.endsWith('/stream?after_event_id=0')) return sse([ask],vi.fn());
      if(path.endsWith('/stream?after_event_id=1')) return sse(finished.slice(1));
      if(path.endsWith('/snapshot')) return answered ? snapshot(finished) : snapshot([ask]).json().then(s=>
        Response.json({...s,status:'waiting_clarification',pending_clarification:request}));
    });
    await openApp();
    send('帮我安排夜校时的三餐');
    await chat().findByText(request.help,{},timeout);
    expect(input().disabled).toBe(false);
    expect(chat().getByRole('button',{name:'不确定'})).toBeTruthy();
    expect(chat().queryByText('正在思考')).toBeNull();
    const text='改成三天，周二那节八点半才下课。';
    send(text);
    await chat().findByText('已按新时间接续',{},timeout);
    expect(posts.map(row=>row.path)).toEqual(['/api/chat/start','/api/chat/joint-query/clarify']);
    expect(posts.at(-1)?.body).toEqual({text,clarification_id:'ask-new',skip:false});
  },15000);

  it('重连时终态快照先到，在不等补流的情况下保留各版回复、隔离提示及已读游标', async () => {
    const sid = 'race';
    const early = [event(sid, 1, '早版答复')];
    const notice = { ...event(sid, 2), type: 'quarantine_alert' as const,
      payload: { conflict_id: 'clash', quarantine_note: '待核实内容已隔离' } };
    const final = event(sid, 3, '后续修订请优先遵循');
    final.payload.revised_from = 'risk-1';
    const complete = [...early, notice, final, event(sid, 4)];
    let finished = false;
    const stream = vi.fn();
    offline(path => {
      if (path === '/api/chat/start') return Response.json({session_id:sid,status:'running'});
      if (path === '/api/chat/race/stream?after_event_id=0') return sse(early, vi.fn());
      if (path === '/api/chat/race/stream?after_event_id=1') {
        stream();
        return pendingResponse().promise;
      }
      if (path === '/api/chat/race/snapshot') return snapshot(finished ? complete : early);
      if (path === '/api/chat/race/progress') return Response.json(null);
    });
    const view = await openApp();
    send('复核安排');
    await chat().findByText('早版答复', {}, timeout);
    click('暂停接收');
    finished = true;
    click('重新连接');
    await ready();
    expect(stream).not.toHaveBeenCalled();
    const [record] = saved();
    expect(record.lastEventId).toBe(4);
    expect(record.snapshot?.events).toEqual([]);
    expect(record.messages.map(item => item.content)).toEqual(['复核安排','早版答复','待核实内容已隔离','后续修订请优先遵循']);
    expect(record.messages.at(-1)).toMatchObject({revised:true, version:3});
    view.unmount();
    await openApp();
    fireEvent.click(sidebar().getByText('复核安排'));
    await ready();
    for (const row of record.messages.slice(1)) {
      expect(chat().getAllByText(row.content)).toHaveLength(1);
    }
    expect(posts).toHaveLength(1);
  }, 20000);

  it('已保存历史不含原始事件，从同轮产物补齐遗失的中间版本，保留用户补充与后续发言', async () => {
    const sid = 'restored';
    const rows = [event(sid, 1, '原答复'), event(sid, 2, '中间修订'), event(sid, 3, '最后答复'), event(sid, 4)];
    const stored = await snapshot(rows).json();
    stored.events = [];
    const record:HistoryRecord = {
      id:'previous',title:'历史复核',mode:'team',chatMode:'dynamic',expertId:'nutritionist',status:'completed',
      sessionId:sid, snapshot:stored, createdAt:1,updatedAt:2, messages:[
        {id:'user-1',role:'user',content:'最初问题',createdAt:1},
        {id:'event-restored-risk-1-v1',role:'expert',expertId:'risk_auditor',content:'原答复',createdAt:2},
        {id:'extra',role:'condition',content:'请换时间',createdAt:3},
        {id:'event-restored-risk-3-v3',role:'expert',expertId:'risk_auditor',content:'最后答复',createdAt:4},
      ],
    };
    sessionStorage.setItem(historyKey,JSON.stringify([record]));
    offline(() => undefined);
    await openApp();
    fireEvent.click(sidebar().getByText('历史复核'));
    await chat().findByText('中间修订',{},timeout);
    expect(saved()[0].messages.map(row => row.content)).toEqual(['最初问题','原答复','请换时间','中间修订','最后答复']);
    expect(posts).toHaveLength(0);
  }, 16000);

  it('紧急插话的回执先展示，专家仍挂起时不提示普通等待，回看与终版不重复也不跨轮', async () => {
    const alert = '针对你提到的家人或他人，请先联系急救服务。';
    const sid = 'inflight';
    const first = [event(sid, 1, '这是一条之前收到的答复')];
    const second = [event('next', 1, '这是新一轮答复'),event('next', 2)];
    const ack = {session_id:sid,status:'running'};
    let submitted = false;
    let completed = false;
    const late = pendingResponse();
    offline(path => {
      if (path === '/api/chat/start') return Response.json(ack);
      if (path === '/api/chat/inflight/stream?after_event_id=0') return sse(first, vi.fn());
      if (path === '/api/chat/inflight/condition') {
        submitted = true;
        return Response.json({...ack, immediate_alerts:[alert]});
      }
      if (path === '/api/chat/inflight/snapshot') {
        if (!submitted) return snapshot(first);
        if (!completed) return late.promise;
        return snapshot([...first,event(sid,2)]).json().then(value => Response.json({
          ...value,safety_interrupted:true,immediate_alerts:[alert],final_plan:{
            meal_plan:null,exercise_and_schedule:null,risk_redlines:[alert],adopted_judgment_ids:[],
            uncertainty_clinic_list:[],quarantine_notes:[],unresolved_conflicts:[],summary_markdown:alert,
          },
        }));
      }
      if (path === '/api/chat/inflight/stream?after_event_id=1') return sse([event(sid,2)]);
      if (path === '/api/chat/inflight/progress') return Response.json(null);
      if (path === '/api/chat/inflight/follow-up') return Response.json({session_id:'next',status:'running'});
      if (path === '/api/chat/next/stream?after_event_id=0') return sse(second);
      if (path === '/api/chat/next/snapshot') return snapshot(second);
    });
    await openApp();
    send('正在制定计划');
    await chat().findByText('这是一条之前收到的答复',{},timeout);
    send('新情况，家人突然不舒服');
    await chat().findByText(alert,{},timeout);
    expect(chat().getByText('请先处理安全提醒')).toBeTruthy();
    expect(document.querySelector('.live-progress')).toBeNull();
    expect(screen.queryByText(/新条件已提交/)).toBeNull();
    expect(sidebar().getByText('先关注安全提示')).toBeTruthy();
    expect(screen.getByText(/当前模式：专家团，状态：/).textContent).toContain('先关注安全提示');
    // Switch immediately, without waiting for browser storage to flush.
    click('新对话');
    expect(screen.queryByText(alert)).toBeNull();
    await waitFor(() => expect(saved()[0]).toMatchObject({
      status:'running',sessionId:sid,lastEventId:1,immediateAlerts:[alert],
    }));
    fireEvent.click(sidebar().getByText('正在制定计划'));
    await chat().findByText(alert,{},timeout);
    const reads = () => vi.mocked(fetch).mock.calls.map(([url]) => String(url));
    expect(reads().filter(url => url.endsWith('/snapshot'))).toHaveLength(2);
    completed = true;
    await late.finish(snapshot(first));
    await waitFor(() => expect(reads()).toContain('/api/chat/inflight/stream?after_event_id=1'));
    await waitFor(() => expect(saved()[0].status, reads().join(' ')).toBe('completed'),timeout);
    await chat().findByText('先关注安全提示',{},timeout);
    expect(chat().getAllByText(alert)).toHaveLength(1);
    send('下一问');
    await chat().findByText('这是新一轮答复',{},timeout);
    await ready();
    expect(chat().queryByText('请先处理安全提醒')).toBeNull();
    expect(chat().getAllByText(alert)).toHaveLength(1);
    expect(posts.map(p => p.path)).toEqual(['/api/chat/start','/api/chat/inflight/condition','/api/chat/inflight/follow-up']);
  }, 25000);
});
