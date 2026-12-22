import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import ChatPage from './page';
import { ToastProvider } from '@/providers/ToastProvider';
import { fetchModelConstraints, fetchRunningModels, streamChat, type ModelConstraints, type RunningModel } from '@/lib/chat-client';
import { addChatMessage, createChatSession, getChatSession, listChatSessions, type ChatSessionDetail } from '@/lib/chat-api';

vi.mock('@/lib/chat-client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/chat-client')>()),
  fetchRunningModels: vi.fn(),
  fetchModelConstraints: vi.fn(),
  streamChat: vi.fn(),
}));
vi.mock('@/lib/chat-api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/chat-api')>()),
  listChatSessions: vi.fn(),
  createChatSession: vi.fn(),
  getChatSession: vi.fn(),
  addChatMessage: vi.fn(),
}));
// markdown and image rendering are irrelevant here
vi.mock('@/components/chat/MessageContent', () => ({ MessageContent: () => null }));
vi.mock('@/components/chat/MessageList', () => ({
  MessageList: ({ messages }: { messages: Array<{ id: string; content: string }> }) => <div data-testid="messages">{messages.map((m) => <p key={m.id}>{m.content}</p>)}</div>,
}));

const model = (name: string, task = 'generate'): RunningModel => ({ served_model_name: name, task, engine_type: 'vllm', state: 'running' });
const session = (id: string, modelName: string, text?: string): ChatSessionDetail => ({
  id, title: `Chat ${id}`, model_name: modelName, engine_type: 'vllm', constraints: null, created_at: 0, updated_at: 0,
  messages: text ? [{ id: 1, role: 'user', content: text, timestamp: 0 }] : [],
});
const constraints: ModelConstraints = {
  served_model_name: 'alpha', engine_type: 'vllm', task: 'generate', context_size: null, max_model_len: 4096, max_tokens_default: 512,
  request_defaults: null, supports_streaming: true, supports_system_prompt: true,
};
function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function renderPage(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  const view = render(<QueryClientProvider client={client}><ToastProvider><ChatPage /></ToastProvider></QueryClientProvider>);
  return { client, ...view };
}
const refreshModels = (client: QueryClient) => act(async () => { await client.refetchQueries({ queryKey: ['running-models'] }); });
const pick = async (name: string) => {
  await screen.findByRole('option', { name });
  fireEvent.change(screen.getByLabelText('Model'), { target: { value: name } });
};
const send = (text: string) => {
  fireEvent.change(screen.getByLabelText('Message'), { target: { value: text } });
  fireEvent.click(screen.getByLabelText('Send message'));
};

describe('ChatPage', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.mocked(fetchRunningModels).mockResolvedValue([model('alpha'), model('beta')]);
    vi.mocked(fetchModelConstraints).mockResolvedValue(constraints);
    vi.mocked(listChatSessions).mockResolvedValue(['a', 'b'].map((id) => ({ id, title: `Chat ${id}`, model_name: 'alpha', engine_type: 'vllm', message_count: 1, created_at: 0, updated_at: 0 })));
    vi.mocked(addChatMessage).mockResolvedValue({ role: 'user', content: '' });
    vi.mocked(streamChat).mockImplementation(async function* () {
      yield { type: 'content', content: 'reply' };
      yield { type: 'done' };
    });
  });

  it('refetches the running models on remount even when the cached list is recent', async () => {
    vi.mocked(fetchRunningModels).mockResolvedValueOnce([]);
    const { client, unmount } = renderPage();
    await screen.findByText(/No running chat models/);
    unmount();
    renderPage(client);
    expect(await screen.findByRole('option', { name: 'alpha' })).toBeInTheDocument();
  });

  it('keeps the selected model usable when a refresh fails', async () => {
    const { client } = renderPage();
    await pick('alpha');
    vi.mocked(fetchRunningModels).mockRejectedValueOnce(new Error('gateway hiccup'));
    await refreshModels(client);
    expect(await screen.findByText(/Could not refresh models: gateway hiccup/)).toBeInTheDocument();
    expect(screen.getByLabelText('Model')).toHaveValue('alpha');
    expect(screen.getByLabelText('Message')).toBeEnabled();
  });

  it('follows a model that stops and comes back, and asks for limits only while it runs', async () => {
    vi.mocked(fetchRunningModels).mockResolvedValue([model('beta')]);
    vi.mocked(getChatSession).mockResolvedValue(session('a', 'alpha', 'from a'));
    const { client } = renderPage();
    fireEvent.click(await screen.findByText('Chat a'));
    expect(await screen.findByRole('option', { name: 'alpha (not running)' })).toBeInTheDocument();
    expect(screen.getByLabelText('Message')).toBeDisabled();
    expect(fetchModelConstraints).not.toHaveBeenCalled();

    vi.mocked(fetchRunningModels).mockResolvedValue([model('alpha')]);
    await refreshModels(client);
    await waitFor(() => expect(screen.getByLabelText('Message')).toBeEnabled());
    expect(await screen.findByText(/4,096 tokens/)).toBeInTheDocument();
  });

  it('does not allow chatting with an embedding model', async () => {
    vi.mocked(fetchRunningModels).mockResolvedValue([model('alpha', 'embed'), model('beta')]);
    vi.mocked(getChatSession).mockResolvedValue(session('a', 'alpha', 'from a'));
    renderPage();
    fireEvent.click(await screen.findByText('Chat a'));
    await screen.findByText('from a');
    expect(screen.getByLabelText('Message')).toBeDisabled();
  });

  it('shows the chat clicked last when responses arrive out of order', async () => {
    const a = deferred<ChatSessionDetail>();
    vi.mocked(getChatSession).mockImplementation((id) => (id === 'a' ? a.promise : Promise.resolve(session('b', 'beta', 'from b'))));
    renderPage();
    fireEvent.click(await screen.findByText('Chat a'));
    fireEvent.click(screen.getByText('Chat b'));
    await screen.findByText('from b');
    await act(async () => { a.resolve(session('a', 'alpha', 'from a')); });
    expect(screen.queryByText('from a')).not.toBeInTheDocument();
    expect(screen.getByLabelText('Model')).toHaveValue('beta');
  });

  it('locks model and chat switching while the session is being created', async () => {
    const created = deferred<ChatSessionDetail>();
    vi.mocked(createChatSession).mockReturnValue(created.promise);
    renderPage();
    await pick('alpha');
    send('hello');
    await waitFor(() => expect(screen.getByLabelText('Model')).toBeDisabled());
    expect(screen.getByRole('button', { name: /^Chat b/ })).toBeDisabled();
    await act(async () => { created.resolve(session('new', 'alpha')); });
    await screen.findByText('reply');
    expect(vi.mocked(streamChat).mock.calls[0]?.[0]).toBe('alpha');
  });

  it('gives the text back when the session cannot be created', async () => {
    vi.mocked(createChatSession).mockRejectedValue(new Error('database not ready'));
    renderPage();
    await pick('alpha');
    send('a long prompt');
    await screen.findByText('database not ready');
    await waitFor(() => expect(screen.getByLabelText('Message')).toHaveValue('a long prompt'));
    expect(streamChat).not.toHaveBeenCalled();
  });

  it('stores the whole turn once even when a new chat is started during the save', async () => {
    const firstSave = deferred<{ role: string; content: string }>();
    vi.mocked(createChatSession).mockResolvedValue(session('new', 'alpha'));
    vi.mocked(addChatMessage).mockReturnValueOnce(firstSave.promise);
    renderPage();
    await pick('alpha');
    send('hello');
    await waitFor(() => expect(addChatMessage).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByLabelText('Start a new chat'));
    await act(async () => { firstSave.resolve({ role: 'user', content: 'hello' }); });
    await waitFor(() => expect(addChatMessage).toHaveBeenCalledTimes(2));
    expect(vi.mocked(addChatMessage).mock.calls.map((c) => c.slice(0, 3))).toEqual([['new', 'user', 'hello'], ['new', 'assistant', 'reply']]);
  });
});
