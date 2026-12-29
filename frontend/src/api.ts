export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export async function apiRequest<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...(init?.headers ?? {}),
    },
  });

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }

  if (!response.ok) {
    const body = payload as { detail?: unknown } | null;
    const detail = body?.detail;
    let message = `请求失败（${response.status}）`;
    if (typeof detail === 'string') {
      message = detail;
    } else if (Array.isArray(detail)) {
      message = detail
        .map((item: any) => {
          const path = Array.isArray(item?.loc) ? item.loc.join('.') : '';
          return `${path ? `${path}: ` : ''}${item?.msg ?? JSON.stringify(item)}`;
        })
        .join('；');
    } else if (detail) {
      message = JSON.stringify(detail);
    } else if (typeof payload === 'string' && payload.trim()) {
      message = payload;
    }
    throw new ApiError(response.status, message);
  }

  return payload as T;
}

export function postJson<T>(url: string, body: unknown, signal?: AbortSignal, headers?: Record<string,string>): Promise<T> {
  return apiRequest<T>(url, { method: 'POST', body: JSON.stringify(body), signal, headers });
}

export async function streamSessionEvents(
  sessionId: string,
  afterEventId: number,
  onEvent: (event: any) => void | Promise<void>,
  signal: AbortSignal,
  headers?: Record<string,string>,
): Promise<void> {
  const query = new URLSearchParams({ after_event_id: String(afterEventId) });
  const response = await fetch(`/api/chat/${encodeURIComponent(sessionId)}/stream?${query}`, {
    method: 'GET',
    headers: {
      Accept: 'text/event-stream',
      ...headers,
      ...(afterEventId > 0 ? { 'Last-Event-ID': String(afterEventId) } : {}),
    },
    cache: 'no-store',
    signal,
  });

  if (!response.ok || !response.body) {
    let detail = `实时流连接失败（${response.status}）`;
    try {
      const payload = await response.json();
      if (typeof payload?.detail === 'string') detail = payload.detail;
    } catch { /* noop */ }
    throw new ApiError(response.status, detail);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const consumeBlock = async (block: string) => {
    const dataLines = block
      .split(/\r?\n/)
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).trimStart());
    if (!dataLines.length) return;
    try {
      const payload = JSON.parse(dataLines.join('\n'));
      await onEvent(payload);
    } catch (error) {
      throw new Error('无法同步会诊事件', { cause: error });
    }
  };

  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, {once:true});
  try {
    while (!signal.aborted) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let boundary = buffer.search(/\r?\n\r?\n/);
      while (boundary >= 0 && !signal.aborted) {
        const block = buffer.slice(0, boundary);
        const match = buffer.slice(boundary).match(/^\r?\n\r?\n/);
        buffer = buffer.slice(boundary + (match?.[0].length ?? 2));
        if (block.trim()) await consumeBlock(block);
        boundary = buffer.search(/\r?\n\r?\n/);
      }
    }

    buffer += decoder.decode();
    if (buffer.trim() && !signal.aborted) await consumeBlock(buffer);
  } finally {
    signal.removeEventListener('abort', cancel);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
