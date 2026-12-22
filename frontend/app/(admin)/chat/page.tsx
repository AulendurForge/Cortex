/**
 * Chat Playground: talk to a running model with streaming replies, live metrics and
 * server-side (per-user) conversation history.
 */

'use client';

import { useState, useEffect, useCallback, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { PageHeader, Card, InfoBox, Button } from '@/components/UI';
import { ChatInput, ChatSidebar, MessageList, ModelSelector, PerformanceMetrics } from '@/components/chat';
import { chatCapable } from '@/components/chat/ModelSelector';
import { useChat, isPersistable } from '@/hooks/useChat';
import { fetchModelConstraints, fetchRunningModels, estimateContextUsage } from '@/lib/chat-client';
import { listChatSessions, createChatSession, getChatSession, addChatMessage, apiMessageToHookMessage } from '@/lib/chat-api';
import { useToast } from '@/providers/ToastProvider';
import { errMsg, isApiError } from '@/lib/errors';


export default function ChatPage() {
  const { addToast } = useToast();
  const queryClient = useQueryClient();

  const [currentChatId, setCurrentChatId] = useState<string | null>(null);
  const [selectedModel, setSelectedModel] = useState<string>('');
  // ids of messages already persisted for the current session
  const savedIdsRef = useRef<Set<string>>(new Set());
  // saves run one after another and are never cancelled: switching chats must not drop a finished turn
  const saveQueueRef = useRef<Promise<void>>(Promise.resolve());
  const submittingRef = useRef(false);
  // bumped by every action that decides what is on screen; a slower, older response checks it and gives up
  const navSeqRef = useRef(0);
  const [isStarting, setIsStarting] = useState(false);

  const sessionsQuery = useQuery({ queryKey: ['chat-sessions'], queryFn: listChatSessions, staleTime: 5_000 });
  // Always stale: a model started on the Models page must show up on arrival and on returning to the tab.
  const runningQuery = useQuery({ queryKey: ['running-models'], queryFn: fetchRunningModels, staleTime: 0, refetchInterval: 10_000, refetchOnWindowFocus: true });
  const modelsKnown = runningQuery.data !== undefined;
  const modelIsRunning = !!selectedModel && chatCapable(runningQuery.data).some((m) => m.served_model_name === selectedModel);
  // The API answers 404 for a stopped model, so ask only while it runs (and again once it is back).
  const constraintsQuery = useQuery({
    queryKey: ['model-constraints', selectedModel],
    queryFn: () => fetchModelConstraints(selectedModel),
    enabled: modelIsRunning,
    staleTime: 5_000,
    retry: false,
    refetchInterval: (query) => (query.state.status === 'error' ? 10_000 : false),
  });
  const constraints = constraintsQuery.data ?? null;

  const chat = useChat({
    model: selectedModel,
    maxTokens: constraints?.max_tokens_default ?? 512,
  });
  const { messages, isStreaming, error, currentMetrics, sendMessage, retryLast, stopStreaming, clearChat, clearError, setMessages } = chat;
  const isModelLocked = messages.length > 0;
  const busy = isStreaming || isStarting;

  // Persist finished turns once, in order; a failed save is reported and retried on the next change.
  useEffect(() => {
    if (!currentChatId || isStreaming) return;
    const savedIds = savedIdsRef.current;
    const pending = messages.filter((m) => isPersistable(m) && !savedIds.has(m.id));
    if (pending.length === 0) return;
    // claimed up front so a re-render during a save cannot store a turn twice; released on failure
    pending.forEach((m) => savedIds.add(m.id));
    saveQueueRef.current = saveQueueRef.current.then(async () => {
      for (const [i, msg] of pending.entries()) {
        try {
          await addChatMessage(currentChatId, msg.role, msg.content, msg.metrics as Record<string, unknown> | undefined);
        } catch (e) {
          pending.slice(i).forEach((m) => savedIds.delete(m.id));
          addToast({ title: 'Could not save this conversation', description: errMsg(e), kind: 'error' });
          return;
        }
      }
      queryClient.invalidateQueries({ queryKey: ['chat-sessions'] });
    });
  }, [messages, currentChatId, isStreaming, queryClient, addToast]);

  const resetTo = useCallback((chatId: string | null, model: string) => {
    stopStreaming();
    clearChat();
    setCurrentChatId(chatId);
    setSelectedModel(model);
    savedIdsRef.current = new Set();
  }, [clearChat, stopStreaming]);

  const handleNewChat = useCallback(() => {
    navSeqRef.current += 1;
    resetTo(null, '');
  }, [resetTo]);

  const handleSelectChat = useCallback(async (chatId: string) => {
    if (busy) return;
    const seq = ++navSeqRef.current;
    if (chatId === currentChatId) return; // already open; this only cancels a pending switch
    try {
      await saveQueueRef.current; // a chat reopened right after its last reply must include that reply
      const session = await getChatSession(chatId);
      if (seq !== navSeqRef.current) return;
      resetTo(chatId, session.model_name);
      const hookMessages = session.messages.map((m, i) => apiMessageToHookMessage(m, i));
      setMessages(hookMessages);
      savedIdsRef.current = new Set(hookMessages.map((m) => m.id));
    } catch (e) {
      if (seq !== navSeqRef.current) return;
      addToast({ title: 'Could not open this chat', description: errMsg(e), kind: 'error' });
      queryClient.invalidateQueries({ queryKey: ['chat-sessions'] });
    }
  }, [busy, currentChatId, resetTo, setMessages, addToast, queryClient]);

  const handleModelChange = useCallback((modelName: string) => {
    if (isModelLocked || busy) return;
    navSeqRef.current += 1;
    clearError();
    setSelectedModel(modelName);
  }, [isModelLocked, busy, clearError]);

  // The session row is created on the first message (never on mere model selection).
  // Model and chat switching stay disabled meanwhile, or the reply could land in another conversation.
  const handleSendMessage = useCallback(async (content: string): Promise<boolean> => {
    if (!selectedModel || submittingRef.current || isStreaming) return false;
    submittingRef.current = true;
    navSeqRef.current += 1;
    try {
      if (!currentChatId) {
        setIsStarting(true);
        const s = await createChatSession(selectedModel, constraints?.engine_type, constraints);
        setCurrentChatId(s.id);
        savedIdsRef.current = new Set();
        queryClient.invalidateQueries({ queryKey: ['chat-sessions'] });
      }
    } catch (e) {
      addToast({ title: 'Could not start the conversation', description: errMsg(e), kind: 'error' });
      return false;
    } finally {
      submittingRef.current = false;
      setIsStarting(false);
    }
    await sendMessage(content);
    return true;
  }, [selectedModel, currentChatId, constraints, sendMessage, addToast, queryClient, isStreaming]);

  const handleRetry = useCallback(() => {
    navSeqRef.current += 1;
    void retryLast();
  }, [retryLast]);

  const handleRefreshSessions = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: ['chat-sessions'] });
    if (currentChatId) {
      const seq = navSeqRef.current;
      try {
        await getChatSession(currentChatId);
      } catch (e) {
        // only a deleted chat is closed; a network hiccup must not wipe the open conversation
        if (seq === navSeqRef.current && isApiError(e) && e.code === 404) handleNewChat();
      }
    }
  }, [currentChatId, handleNewChat, queryClient]);

  const contextUsed = estimateContextUsage(messages.filter(isPersistable).map((m) => ({ role: m.role, content: m.content })));
  const contextLimit = constraints?.context_size || constraints?.max_model_len || undefined;
  const sessions = (sessionsQuery.data ?? []).map((s) => ({
    id: s.id, title: s.title, modelName: s.model_name, engineType: s.engine_type, messageCount: s.message_count, createdAt: s.created_at, updatedAt: s.updated_at,
  }));
  const inputDisabled = !selectedModel || !modelIsRunning;

  return (
    <div className="space-y-4">
      <PageHeader title="Chat Playground" subtitle="Talk to a running model. Sampling settings come from the model's request defaults." />

      <Card className="p-0 overflow-hidden">
        <div className="flex h-[calc(100vh-220px)] min-h-[500px]">
          <ChatSidebar
            sessions={sessions}
            currentChatId={currentChatId}
            onSelectChat={handleSelectChat}
            onNewChat={handleNewChat}
            onRefresh={handleRefreshSessions}
            busy={busy}
            loadError={sessionsQuery.isError ? errMsg(sessionsQuery.error) : null}
          />

          <div className="flex-1 flex flex-col min-w-0">
            <div className="flex items-center justify-between gap-3 p-4 border-b border-white/5 bg-black/10">
              <ModelSelector value={selectedModel} onChange={handleModelChange} disabled={busy} locked={isModelLocked} models={runningQuery.data} error={runningQuery.isError ? errMsg(runningQuery.error) : null} />
              {messages.length > 0 && (
                <Button size="sm" onClick={handleNewChat} disabled={busy} title={busy ? 'Wait for the current reply to finish' : undefined} aria-label="Start a new chat">New chat</Button>
              )}
            </div>

            <PerformanceMetrics metrics={currentMetrics} isStreaming={isStreaming} />

            {error && (
              <div className="mx-4 mt-4">
                <InfoBox variant="error" role="alert">
                  <div className="flex items-center justify-between gap-3">
                    <span>{error}</span>
                    <div className="flex gap-2 shrink-0">
                      <Button size="sm" onClick={handleRetry} disabled={isStreaming}>Retry</Button>
                      <Button size="sm" onClick={clearError}>Dismiss</Button>
                    </div>
                  </div>
                </InfoBox>
              </div>
            )}
            {selectedModel && !modelIsRunning && modelsKnown && (
              <div className="mx-4 mt-4">
                <InfoBox variant="warning" className="text-xs" role="status">
                  <strong>{selectedModel}</strong> is not running. Start it on the Models page to continue this conversation, or start a new chat with a running model.
                </InfoBox>
              </div>
            )}
            {constraintsQuery.isError && modelIsRunning && (
              <div className="mx-4 mt-4"><InfoBox variant="warning" className="text-xs">Context limits for this model are unavailable ({errMsg(constraintsQuery.error)}); the context meter is hidden.</InfoBox></div>
            )}
            {isModelLocked && (
              <div className="mx-4 mt-4">
                <InfoBox variant="blue" className="text-xs">This conversation is bound to <strong>{selectedModel}</strong>. Start a new chat to use a different model.</InfoBox>
              </div>
            )}

            <MessageList messages={messages} isStreaming={isStreaming} onRetry={handleRetry} />

            <ChatInput
              onSend={handleSendMessage}
              onStop={stopStreaming}
              disabled={inputDisabled}
              isStreaming={isStreaming}
              placeholder={!selectedModel ? 'Select a model to start chatting' : !modelsKnown ? 'Checking whether this model is running…' : !modelIsRunning ? 'This model is not running' : 'Type a message…'}
              contextUsed={contextUsed}
              contextLimit={contextLimit}
            />
          </div>
        </div>
      </Card>
    </div>
  );
}
