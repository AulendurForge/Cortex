import { beforeEach, describe, it, expect, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { conversationHistory, isPersistable, computeTokensPerSec, useChat, type ChatMessage } from './useChat';
import { chatCapable } from '../components/chat/ModelSelector';
import { formatRelativeTime } from '../components/chat/ChatSidebar';
import { streamChat, type ChatStreamChunk } from '../lib/chat-client';

vi.mock('../lib/chat-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/chat-client')>()),
  streamChat: vi.fn(),
}));

/** One hand-driven stream per call; like fetch, a pending read rejects when its signal is aborted. */
function manualStreams() {
  const streams: Array<{ signal: AbortSignal; push: (c: ChatStreamChunk) => void; fail: (e: Error) => void }> = [];
  vi.mocked(streamChat).mockImplementation(async function* (_model, _messages, options = {}) {
    const signal = options.signal as AbortSignal;
    const queue: Array<ChatStreamChunk | Error> = [];
    let wake: () => void = () => {};
    streams.push({ signal, push: (c) => { queue.push(c); wake(); }, fail: (e) => { queue.push(e); wake(); } });
    signal.addEventListener('abort', () => wake());
    while (true) {
      const next = queue.shift();
      if (next instanceof Error) throw next;
      if (next) {
        yield next;
        if (next.type === 'done') return;
        continue;
      }
      // deliberately not named AbortError: some browsers reject an aborted body read with a TypeError
      if (signal.aborted) throw new TypeError('Error in input stream');
      await new Promise<void>((resolve) => { wake = resolve; });
    }
  });
  return streams;
}

const msg = (over: Partial<ChatMessage>): ChatMessage => ({ id: over.id ?? 'x', role: 'user', content: 'hi', timestamp: 0, ...over });

describe('conversationHistory', () => {
  it('drops failed, cancelled, streaming and empty turns', () => {
    const msgs = [
      msg({ id: '1', role: 'user', content: 'q1' }),
      msg({ id: '2', role: 'assistant', content: 'a1', status: 'done' }),
      msg({ id: '3', role: 'user', content: 'q2', status: 'failed' }),
      msg({ id: '4', role: 'assistant', content: 'partial', status: 'cancelled' }),
      msg({ id: '5', role: 'assistant', content: '', status: 'done' }),
      msg({ id: '6', role: 'assistant', content: 'streaming…', status: 'streaming' }),
    ];
    expect(conversationHistory(msgs)).toEqual([{ role: 'user', content: 'q1' }, { role: 'assistant', content: 'a1' }]);
    expect(msgs.filter(isPersistable).map((m) => m.id)).toEqual(['1', '2']);
  });
});

describe('computeTokensPerSec', () => {
  it('prefers the engine-reported rate, then real counts over generation time', () => {
    expect(computeTokensPerSec(10, 1000, 2000, 3, 0, 224.8)).toBe(224.8);
    expect(computeTokensPerSec(50, 1000, 3000, 7, 0)).toBe(25);     // 50 tokens in 2 s after first token
    expect(computeTokensPerSec(undefined, 1000, 3000, 7, 0)).toBe(3.5); // falls back to chunk count
  });
});

describe('useChat streaming', () => {
  beforeEach(() => { vi.mocked(streamChat).mockReset(); });

  it('keeps the partial reply as cancelled when stopped, without reporting an error', async () => {
    const streams = manualStreams();
    const { result } = renderHook(() => useChat({ model: 'chat' }));
    act(() => { void result.current.sendMessage('hello'); });
    await act(async () => { streams[0]!.push({ type: 'content', content: 'par' }); });
    await waitFor(() => expect(result.current.messages[1]?.content).toBe('par'));
    act(() => { result.current.stopStreaming(); });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    expect(result.current.messages[1]).toMatchObject({ content: 'par', status: 'cancelled' });
    expect(result.current.error).toBeNull();
  });

  it('accepts a new message right after a reset and ignores the old stream', async () => {
    const streams = manualStreams();
    const { result } = renderHook(() => useChat({ model: 'chat' }));
    act(() => { void result.current.sendMessage('old'); });
    act(() => {
      result.current.clearChat();
      void result.current.sendMessage('new');
    });
    expect(streams).toHaveLength(2);
    expect(streams[0]!.signal.aborted).toBe(true);
    await act(async () => { streams[0]!.fail(new Error('late failure')); });
    expect(result.current.error).toBeNull();
    expect(result.current.isStreaming).toBe(true);
    await act(async () => {
      streams[1]!.push({ type: 'content', content: 'reply' });
      streams[1]!.push({ type: 'done' });
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    expect(result.current.messages.map((m) => m.content)).toEqual(['new', 'reply']);
  });

  it('aborts the request on unmount', () => {
    const streams = manualStreams();
    const { result, unmount } = renderHook(() => useChat({ model: 'chat' }));
    act(() => { void result.current.sendMessage('hello'); });
    expect(streams[0]!.signal.aborted).toBe(false);
    unmount();
    expect(streams[0]!.signal.aborted).toBe(true);
  });

  it('puts a retried turn next to its reply when later turns exist', async () => {
    const streams = manualStreams();
    const { result } = renderHook(() => useChat({ model: 'chat' }));
    act(() => { void result.current.sendMessage('q1'); });
    await act(async () => { streams[0]!.fail(new Error('boom')); });
    await waitFor(() => expect(result.current.error).toBe('boom'));
    for (const [i, start] of [() => result.current.sendMessage('q2'), () => result.current.retryLast()].entries()) {
      act(() => { void start(); });
      await act(async () => {
        streams[i + 1]!.push({ type: 'content', content: `a${i}` });
        streams[i + 1]!.push({ type: 'done' });
      });
      await waitFor(() => expect(result.current.isStreaming).toBe(false));
    }
    expect(result.current.messages.map((m) => m.content)).toEqual(['q2', 'a0', 'q1', 'a1']);
  });
});

describe('chatCapable', () => {
  it('excludes embedding models', () => {
    const out = chatCapable([
      { served_model_name: 'chat', task: 'generate', engine_type: 'vllm', state: 'running' },
      { served_model_name: 'emb', task: 'embed', engine_type: 'llamacpp', state: 'running' },
    ]);
    expect(out.map((m) => m.served_model_name)).toEqual(['chat']);
  });
});

describe('formatRelativeTime', () => {
  it('formats recent times', () => {
    const now = 10_000_000;
    expect(formatRelativeTime(now - 10_000, now)).toBe('just now');
    expect(formatRelativeTime(now - 5 * 60_000, now)).toBe('5m ago');
    expect(formatRelativeTime(now - 3 * 3_600_000, now)).toBe('3h ago');
  });
});
