import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useDownloadStreams } from './useDownloadStreams';

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closed = false;

  constructor(readonly url: string) {
    FakeEventSource.instances.push(this);
  }

  close() {
    this.closed = true;
  }

  emitError() {
    this.onerror?.(new Event('error'));
  }

  emit(type: string, data: unknown) {
    this.onmessage?.({ data: JSON.stringify({ type, data }) } as MessageEvent);
  }
}

function Harness({ ids, onEvent = vi.fn(), onTerminal = vi.fn() }: {
  ids: string[];
  onEvent?: (id: string, event: { type: string; data: unknown }) => void;
  onTerminal?: (id: string) => void;
}) {
  useDownloadStreams(ids, onEvent, onTerminal);
  return null;
}

describe('useDownloadStreams reconnect cleanup', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeEventSource.instances = [];
    vi.stubGlobal('EventSource', FakeEventSource);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('does not reconnect an id removed before its retry timer fires', () => {
    const view = render(<Harness ids={['download-a']} />);
    const source = FakeEventSource.instances[0];
    act(() => source.emitError());

    view.rerender(<Harness ids={['download-b']} />);
    expect(FakeEventSource.instances).toHaveLength(2);
    act(() => { vi.advanceTimersByTime(2000); });

    expect(FakeEventSource.instances).toHaveLength(2);
    expect(FakeEventSource.instances[1].url).toContain('download-b');
  });

  it('reconnects an active id once and ignores callbacks from its stale source', () => {
    const onEvent = vi.fn();
    const view = render(<Harness ids={['download-a']} onEvent={onEvent} />);
    const staleSource = FakeEventSource.instances[0];

    act(() => staleSource.emitError());
    act(() => { vi.advanceTimersByTime(2000); });
    expect(FakeEventSource.instances).toHaveLength(2);

    // Same-id renders must not create another connection or revive the old timer.
    view.rerender(<Harness ids={['download-a']} onEvent={onEvent} />);
    expect(FakeEventSource.instances).toHaveLength(2);

    act(() => {
      staleSource.emitError();
      staleSource.emit('progress', 10);
      vi.advanceTimersByTime(2000);
    });
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(onEvent).not.toHaveBeenCalled();

    // The current source can fail and reconnect exactly once as well.
    act(() => FakeEventSource.instances[1].emitError());
    act(() => { vi.advanceTimersByTime(2000); });
    expect(FakeEventSource.instances).toHaveLength(3);
  });

  it('does not reconnect after unmount, and remounting the same id opens one fresh source', () => {
    const onEvent = vi.fn();
    const view = render(<Harness ids={['download-a']} />);
    const staleSource = FakeEventSource.instances[0];
    act(() => staleSource.emitError());

    view.unmount();
    act(() => { vi.advanceTimersByTime(2000); });
    expect(FakeEventSource.instances).toHaveLength(1);

    render(<Harness ids={['download-a']} onEvent={onEvent} />);
    expect(FakeEventSource.instances).toHaveLength(2);
    act(() => {
      staleSource.emitError();
      staleSource.emit('progress', 10);
      vi.advanceTimersByTime(2000);
    });
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(onEvent).not.toHaveBeenCalled();
  });

  it('keeps terminal streams closed without scheduling a reconnect', () => {
    const onTerminal = vi.fn();
    render(<Harness ids={['download-a']} onTerminal={onTerminal} />);
    const source = FakeEventSource.instances[0];

    act(() => source.emit('complete', null));
    act(() => { vi.advanceTimersByTime(2000); });

    expect(source.closed).toBe(true);
    expect(onTerminal).toHaveBeenCalledOnce();
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it('closes terminal streams and calls onTerminal even when onEvent throws', () => {
    const callbackError = new Error('state update failed');
    const onEvent = vi.fn(() => { throw callbackError; });
    const onTerminal = vi.fn();
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    render(<Harness ids={['download-a']} onEvent={onEvent} onTerminal={onTerminal} />);
    const source = FakeEventSource.instances[0];

    act(() => source.emit('complete', null));
    act(() => { vi.advanceTimersByTime(2000); });

    expect(source.closed).toBe(true);
    expect(onEvent).toHaveBeenCalledOnce();
    expect(onTerminal).toHaveBeenCalledOnce();
    expect(consoleError).toHaveBeenCalledWith('Download SSE event callback failed', callbackError);
    expect(FakeEventSource.instances).toHaveLength(1);
    consoleError.mockRestore();
  });
});
