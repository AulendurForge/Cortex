import { afterEach, describe, expect, it, vi } from 'vitest';
import { safeUuid } from './api-clients';

describe('request IDs', () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it('prefers native UUID generation', () => {
    vi.stubGlobal('crypto', { randomUUID: () => 'native' });
    expect(safeUuid()).toBe('native');
  });

  it('sets the UUID version and variant when only getRandomValues exists', () => {
    vi.stubGlobal('crypto', { getRandomValues: (bytes: Uint8Array) => bytes.fill(255) });
    expect(safeUuid()).toBe('ffffffff-ffff-4fff-bfff-ffffffffffff');
  });

  it('keeps correlation IDs distinct when Web Crypto is unavailable', () => {
    vi.stubGlobal('crypto', undefined);
    const first = safeUuid();
    expect(first).toMatch(/^local-/);
    expect(safeUuid()).not.toBe(first);
  });
});
