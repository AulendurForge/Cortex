import { afterEach, expect, it, vi } from 'vitest';
import { streamChat } from './chat-client';

vi.mock('./api-clients', () => ({
  default: vi.fn(),
  getGatewayBaseUrl: () => 'http://gateway',
  safeUuid: () => 'request',
}));

afterEach(() => vi.unstubAllGlobals());

async function read(wire: string) {
  // Split every UTF-8 character, SSE delimiter and JSON token at the byte boundary.
  const body = new ReadableStream({
    start(controller) {
      for (const byte of new TextEncoder().encode(wire)) controller.enqueue(Uint8Array.of(byte));
      controller.close();
    },
  });
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body)));
  const events = [];
  for await (const event of streamChat('local', [{ role: 'user', content: 'Hello' }])) events.push(event);
  return events;
}

const delta = 'data: {"choices":[{"delta":{"content":"café ☀"}}]}\r\n\r\n';

it('handles a split stream and a final marker without a trailing newline', async () => {
  expect(await read(': ping\r\n' + delta + 'data: [DONE]')).toEqual([
    { type: 'content', content: 'café ☀' }, { type: 'done' },
  ]);
});

it('keeps final usage after the finish reason even when the server closes without a marker', async () => {
  const events = await read(delta + 'data: {"choices":[{"finish_reason":"stop"}]}\n\n' +
    'data: {"choices":[],"usage":{"completion_tokens":3}}');
  expect(events[1]).toMatchObject({ type: 'usage', usage: { completion_tokens: 3 } });
  expect(events.at(-1)).toEqual({ type: 'done' });
});

it.each([
  [delta, 'ended early'],
  ['data: [DONE]\n', 'no text'],
  [delta + 'data: {broken}\n\ndata: [DONE]\n', 'Malformed'],
  [delta + 'data: {"error":{"message":"model unloaded"}}\n', 'model unloaded'],
])('rejects incomplete or failed replies (%#)', async (wire, reason) => {
  await expect(read(wire)).rejects.toThrow(reason);
});
