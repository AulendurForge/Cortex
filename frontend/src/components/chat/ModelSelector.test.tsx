import { describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { ModelSelector } from './ModelSelector';
import type { RunningModel } from '../../lib/chat-client';

const chat: RunningModel = { served_model_name: 'chat', task: 'generate', engine_type: 'vllm', state: 'running' };
const embed: RunningModel = { served_model_name: 'emb', task: 'embed', engine_type: 'llamacpp', state: 'running' };

describe('ModelSelector', () => {
  it('says it is loading, not that nothing runs, until the first answer', () => {
    render(<ModelSelector value="" onChange={vi.fn()} />);
    expect(screen.getByRole('status')).toHaveTextContent('Loading models');
    expect(screen.queryByText(/No running chat models/)).not.toBeInTheDocument();
  });

  it('keeps the known models selectable when a refresh fails', () => {
    render(<ModelSelector value="chat" onChange={vi.fn()} models={[chat]} error="HTTP 502" />);
    expect(screen.getByLabelText('Model')).toHaveValue('chat');
    expect(screen.getByLabelText('Model')).toBeEnabled();
    expect(screen.getByRole('status')).toHaveTextContent('HTTP 502');
  });

  it('shows only the error when nothing is known', () => {
    render(<ModelSelector value="" onChange={vi.fn()} error="HTTP 502" />);
    expect(screen.getByRole('alert')).toHaveTextContent('Could not load models: HTTP 502');
  });

  it('does not call a selected model stopped while its status is unknown', () => {
    const { rerender } = render(<ModelSelector value="chat" onChange={vi.fn()} error="HTTP 502" />);
    expect(screen.getByRole('option', { name: 'chat (status unknown)' })).toBeInTheDocument();
    rerender(<ModelSelector value="chat" onChange={vi.fn()} models={[]} />);
    expect(screen.getByRole('option', { name: 'chat (not running)' })).toBeInTheDocument();
    rerender(<ModelSelector value="chat" onChange={vi.fn()} models={[chat]} />);
    expect(screen.getByRole('option', { name: 'chat' })).toBeInTheDocument();
  });

  it('does not offer embedding models', () => {
    const { rerender } = render(<ModelSelector value="" onChange={vi.fn()} models={[chat, embed]} />);
    expect(screen.queryByRole('option', { name: 'emb' })).not.toBeInTheDocument();
    rerender(<ModelSelector value="" onChange={vi.fn()} models={[embed]} />);
    expect(screen.getByRole('status')).toHaveTextContent('Only embedding models are running');
  });
});
