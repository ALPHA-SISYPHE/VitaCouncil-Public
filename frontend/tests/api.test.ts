import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, apiRequest, postJson, streamSessionEvents } from '../src/api';

// 以原生 Response 和字节流模拟传输，测试过程不与服务端建立连接。
function respond(response: Response) {
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(response);
  vi.stubGlobal('fetch', fetcher);
  return fetcher;
}

function events(text: string, options: { bytewise?: boolean; keepOpen?: boolean } = {}) {
  const bytes = new TextEncoder().encode(text);
  const cancel = vi.fn();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      if (options.bytewise) {
        for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
      } else {
        controller.enqueue(bytes);
      }
      if (!options.keepOpen) controller.close();
    },
    cancel,
  });
  const fetcher = respond(new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }));
  return { body, cancel, fetcher };
}

afterEach(() => vi.unstubAllGlobals());

describe('普通请求', () => {
  it('保留本轮和会话标识，按 JSON 提交并传下取消信号', async () => {
    const payload = { thread_id: 'demo', turn_id: 'turn-2', profile: { raw_text: '仅询问，不修改。' } };
    const reply = { thread_id: 'demo', result: { chat_message: '已答复' } };
    const fetcher = respond(Response.json(reply));
    const { signal } = new AbortController();
    const path = '/api/experts/nutritionist/turn';
    await expect(postJson(path, payload, signal)).resolves.toEqual(reply);
    expect(fetcher).toHaveBeenCalledExactlyOnceWith(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload), signal,
    });
  });

  it('删除会话后接受 204 空响应', async () => {
    respond(new Response(null, { status: 204 }));
    await expect(apiRequest('/api/experts/nutritionist/threads/demo', { method: 'DELETE' })).resolves.toBeNull();
  });

  it.each([
    [409, JSON.stringify({ detail: '上一轮仍在处理' }), '上一轮仍在处理'],
    [422, JSON.stringify({ detail: [
      { loc: ['body', 'profile', 'age'], msg: '请填写整数' },
      { loc: ['body', 'profile', 'height_cm'], msg: '身高必须大于零' },
    ] }), 'body.profile.age: 请填写整数；body.profile.height_cm: 身高必须大于零'],
    [503, '', '请求失败（503）'],
  ] as const)('HTTP %i 保留异常类型、状态和校验路径', async (status, body, message) => {
    respond(new Response(body, { status }));
    const request = apiRequest('/api/example');
    await expect(request).rejects.toBeInstanceOf(ApiError);
    await expect(request).rejects.toMatchObject({ name: 'ApiError', status, message });
  });
});

describe('会诊事件流', () => {
  it('逐字节传输支持中文、混合换行与多行数据，忽略心跳并在末尾提交没有空行的完整事件', async () => {
    const { fetcher, body } = events(
      ': heartbeat\r\n\r\nid: 42\r\nevent: message\r\ndata: {"id":42,\r\ndata: "text":"开始会诊"}\r\n\r\n' +
      'retry: 1000\n\ndata:{"id":43,"text":"已完成"}', { bytewise: true });
    const received: unknown[] = [];
    const { signal } = new AbortController();
    await streamSessionEvents('会话/a?b#c', 41, event => { received.push(event); }, signal);
    expect(received).toEqual([{ id: 42, text: '开始会诊' }, { id: 43, text: '已完成' }]);
    expect(fetcher).toHaveBeenCalledExactlyOnceWith(
      '/api/chat/' + encodeURIComponent('会话/a?b#c') + '/stream?after_event_id=41',
      { method: 'GET', cache: 'no-store', signal, headers: { Accept: 'text/event-stream', 'Last-Event-ID': '41' } },
    );
    expect(body.locked).toBe(false);
  });

  it('初次连接不发送重放头。同一包里的下一条事件等待上一条异步处理结束', async () => {
    const { fetcher } = events('data: {"id":1}\n\ndata: {"id":2}\n\n');
    const steps: string[] = [];
    await streamSessionEvents('demo', 0, async event => {
      steps.push('收到' + event.id);
      await Promise.resolve();
      steps.push('完成' + event.id);
    }, new AbortController().signal);
    const [url, init] = fetcher.mock.calls[0];
    expect(url).toBe('/api/chat/demo/stream?after_event_id=0');
    expect(init?.headers).toEqual({ Accept: 'text/event-stream' });
    expect(steps).toEqual(['收到1', '完成1', '收到2', '完成2']);
  });

  it('处理首条时切换会话，同包后续及末尾事件均不再进入页面', async () => {
    const { body, cancel } = events('data: 1\n\ndata: 2\n\ndata: 3', { keepOpen: true });
    const controller = new AbortController();
    const onEvent = vi.fn(() => controller.abort());
    await streamSessionEvents('demo', 0, onEvent, controller.signal);
    expect(onEvent).toHaveBeenCalledExactlyOnceWith(1);
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(body.locked).toBe(false);
  });

  it('等待服务器首条消息期间取消，无需等下一次心跳就能释放连接', async () => {
    const controller = new AbortController();
    const cancel = vi.fn();
    const onEvent = vi.fn();
    let started!: () => void;
    const reading = new Promise<void>(resolve => { started = resolve; });
    const body = new ReadableStream<Uint8Array>({ pull: () => started(), cancel }, { highWaterMark: 0 });
    respond(new Response(body));
    const pending = streamSessionEvents('demo', 0, onEvent, controller.signal);
    await reading;
    expect(body.locked).toBe(true);
    controller.abort();
    await pending;
    expect(cancel).toHaveBeenCalledTimes(1);
    expect(body.locked).toBe(false);
    expect(onEvent).not.toHaveBeenCalled();
  });

  it.each([
    [404, JSON.stringify({ detail: '会话已过期' }), '会话已过期'],
    [503, '<html>Unavailable</html>', '实时流连接失败（503）'],
    [204, null, '实时流连接失败（204）'],
  ] as const)('HTTP %i 或缺失响应体时不调用处理器', async (status, text, message) => {
    respond(new Response(text, { status }));
    const onEvent = vi.fn();
    await expect(streamSessionEvents('demo', 0, onEvent, new AbortController().signal))
      .rejects.toMatchObject({ name: 'ApiError', status, message });
    expect(onEvent).not.toHaveBeenCalled();
  });

  it('数据损坏时中止推送，保留解析原因并释放流', async () => {
    const { body, cancel } = events('data: {broken}\n\ndata: 2\n\n', { keepOpen: true });
    const onEvent = vi.fn();
    await expect(streamSessionEvents('demo', 0, onEvent, new AbortController().signal))
      .rejects.toMatchObject({ message: '无法同步会诊事件', cause: expect.any(SyntaxError) });
    expect(onEvent).not.toHaveBeenCalled();
    expect(body.locked).toBe(false);
    expect(cancel).toHaveBeenCalledTimes(1);
  });

  it('页面异步处理失败时仍能中止读取并释放锁', async () => {
    const { body, cancel } = events('data: 1\n\ndata: 2\n\n', { keepOpen: true });
    const cause = new Error('页面已关闭');
    const onEvent = vi.fn().mockRejectedValue(cause);
    await expect(streamSessionEvents('demo', 0, onEvent, new AbortController().signal))
      .rejects.toMatchObject({ message: '无法同步会诊事件', cause });
    expect(onEvent).toHaveBeenCalledExactlyOnceWith(1);
    expect(body.locked).toBe(false);
    expect(cancel).toHaveBeenCalledTimes(1);
  });
});
