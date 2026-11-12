import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useDirectMSEPlayer } from './useDirectMSEPlayer';

function rangesFrom(ranges: Array<{ start: number; end: number }>): TimeRanges {
  return {
    get length() { return ranges.length; },
    start: (index: number) => {
      if (!ranges[index]) throw new DOMException('Index out of range', 'IndexSizeError');
      return ranges[index].start;
    },
    end: (index: number) => {
      if (!ranges[index]) throw new DOMException('Index out of range', 'IndexSizeError');
      return ranges[index].end;
    },
  } as TimeRanges;
}

class FakeSourceBuffer extends EventTarget {
  updating = false;
  ranges: Array<{ start: number; end: number }> = [];
  removeCalls: Array<{ start: number; end: number }> = [];
  appendCalls: string[] = [];
  quotaFailures = new Set<string>();
  heldUpdate: (() => void) | null = null;
  holdAppendFor: string | null = null;

  get buffered() { return rangesFrom(this.ranges); }

  appendBuffer(data: BufferSource) {
    const label = new TextDecoder().decode(data as ArrayBuffer);
    this.appendCalls.push(label);
    if (this.quotaFailures.has(label)) {
      this.quotaFailures.delete(label);
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    }
    this.beginUpdate(() => {
      const match = /^segment-(\d+)$/.exec(label);
      if (match) this.addRange(Number(match[1]) * 4, (Number(match[1]) + 1) * 4);
    }, label === this.holdAppendFor);
  }

  remove(start: number, end: number) {
    this.removeCalls.push({ start, end });
    this.beginUpdate(() => {
      this.ranges = this.ranges.flatMap((range) => {
        if (range.end <= start || range.start >= end) return [range];
        const remaining: Array<{ start: number; end: number }> = [];
        if (range.start < start) remaining.push({ start: range.start, end: start });
        if (range.end > end) remaining.push({ start: end, end: range.end });
        return remaining;
      });
    });
  }

  abort() {
    this.updating = false;
    this.heldUpdate = null;
    this.dispatchEvent(new Event('abort'));
  }

  finishUpdate() {
    const finish = this.heldUpdate;
    if (finish) {
      this.heldUpdate = null;
      finish();
    }
  }

  private beginUpdate(apply: () => void, hold = false) {
    if (this.updating) throw new DOMException('Buffer is updating', 'InvalidStateError');
    this.updating = true;
    const finish = () => {
      apply();
      this.updating = false;
      this.dispatchEvent(new Event('updateend'));
    };
    if (hold) this.heldUpdate = finish;
    else queueMicrotask(finish);
  }

  private addRange(start: number, end: number) {
    this.ranges = [...this.ranges, { start, end }].sort((a, b) => a.start - b.start)
      .reduce<Array<{ start: number; end: number }>>((merged, range) => {
        const last = merged[merged.length - 1];
        if (last && range.start <= last.end) last.end = Math.max(last.end, range.end);
        else merged.push({ ...range });
        return merged;
      }, []);
  }
}

class FakeMediaSource extends EventTarget {
  static instances: FakeMediaSource[] = [];
  readyState = 'closed' as MediaSource['readyState'];
  sourceBuffer = new FakeSourceBuffer();

  constructor() {
    super();
    FakeMediaSource.instances.push(this);
  }

  addSourceBuffer() { return this.sourceBuffer as unknown as SourceBuffer; }

  open() {
    this.readyState = 'open';
    this.dispatchEvent(new Event('sourceopen'));
  }

  endOfStream() { this.readyState = 'ended'; }
}

function response(label: string) {
  const data = new TextEncoder().encode(label).buffer;
  return { ok: true, arrayBuffer: async () => data };
}

describe('useDirectMSEPlayer', () => {
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;
  let createObjectURL: ReturnType<typeof vi.fn>;
  let revokeObjectURL: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    FakeMediaSource.instances = [];
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});
    vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
    vi.stubGlobal('MediaSource', FakeMediaSource);
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      const resource = new URL(url, 'http://localhost').searchParams.get('id') ?? '';
      const label = resource === 'window-init' ? 'init' : `segment-${resource.slice('window-seg-'.length)}`;
      return response(label);
    }));
    createObjectURL = vi.fn(() => `blob:mse-${FakeMediaSource.instances.length}`);
    revokeObjectURL = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: createObjectURL });
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: revokeObjectURL });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    if (originalCreateObjectURL) {
      Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: originalCreateObjectURL });
    } else {
      delete (URL as unknown as { createObjectURL?: unknown }).createObjectURL;
    }
    if (originalRevokeObjectURL) {
      Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: originalRevokeObjectURL });
    } else {
      delete (URL as unknown as { revokeObjectURL?: unknown }).revokeObjectURL;
    }
  });

  function setup() {
    const video = document.createElement('video');
    const videoRef: { current: HTMLVideoElement | null } = { current: video };
    const hook = renderHook(() => useDirectMSEPlayer(videoRef));
    return { ...hook, videoRef, video };
  }

  async function openSource() {
    await act(async () => {
      FakeMediaSource.instances[0].open();
      await Promise.resolve();
    });
  }

  it('bails once when quota is exceeded and no segment can be evicted', async () => {
    const hook = setup();
    const attach = hook.result.current.attach('session-a');
    const outcome = attach.then(() => null, (error: unknown) => error);
    const sb = FakeMediaSource.instances[0].sourceBuffer;
    sb.quotaFailures.add('segment-000');
    await openSource();

    const error = await outcome;
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toContain('no old segment can be evicted');
    expect(sb.appendCalls.filter((entry) => entry === 'segment-000')).toHaveLength(1);
    expect(sb.removeCalls).toHaveLength(0);
    expect(hook.result.current.error).toContain('no old segment can be evicted');
  });

  it('evicts old media at the real playhead and retries quota only once', async () => {
    const hook = setup();
    Object.defineProperty(hook.video, 'currentTime', { configurable: true, value: 30 });
    const attach = hook.result.current.attach('session-a');
    const outcome = attach.then(() => null, (error: unknown) => error);
    const sb = FakeMediaSource.instances[0].sourceBuffer;
    sb.quotaFailures.add('segment-001');
    await openSource();

    expect(await outcome).toBeNull();
    expect(sb.removeCalls).toContainEqual({ start: 0, end: 4 });
    expect(sb.appendCalls.filter((entry) => entry === 'segment-001')).toHaveLength(2);
  });

  it('waits for an active append before seek removes ranges and appends the target', async () => {
    const hook = setup();
    const attach = hook.result.current.attach('session-a');
    const sb = FakeMediaSource.instances[0].sourceBuffer;
    sb.holdAppendFor = 'segment-000';
    await openSource();
    await vi.waitFor(() => expect(sb.heldUpdate).not.toBeNull());

    let seekDone = false;
    const seek = hook.result.current.seek(40).then(() => { seekDone = true; });
    await Promise.resolve();
    expect(sb.removeCalls).toHaveLength(0);
    expect(seekDone).toBe(false);

    await act(async () => {
      sb.finishUpdate();
      await seek;
    });
    await attach;
    expect(seekDone).toBe(true);
    expect(sb.appendCalls).toContain('segment-010');
  });

  it('aborts old seek fetches and discards a response that arrives after a newer seek', async () => {
    const hook = setup();
    const attach = hook.result.current.attach('session-a');
    await openSource();
    await attach;

    const staleFetch: { resolve: (() => void) | null } = { resolve: null };
    vi.mocked(fetch).mockImplementation((input) => {
      const url = new URL(String(input), 'http://localhost');
      const resource = url.searchParams.get('id') ?? '';
      if (resource === 'window-seg-010') {
        return new Promise((resolve) => {
          staleFetch.resolve = () => resolve(response('segment-010') as Response);
        });
      }
      const label = resource === 'window-init' ? 'init' : `segment-${resource.slice('window-seg-'.length)}`;
      return Promise.resolve(response(label) as Response);
    });

    const staleSeek = hook.result.current.seek(40);
    await vi.waitFor(() => expect(staleFetch.resolve).not.toBeNull());
    const currentSeek = hook.result.current.seek(80);
    await expect(staleSeek).resolves.toBeUndefined();
    await currentSeek;
    staleFetch.resolve?.();
    await Promise.resolve();

    const sb = FakeMediaSource.instances[0].sourceBuffer;
    expect(sb.appendCalls).not.toContain('segment-010');
    expect(sb.appendCalls).toContain('segment-020');
    expect(hook.video.currentTime).toBe(80);
  });

  it('reattaches cleanly while the previous generation is appending', async () => {
    const hook = setup();
    const firstAttach = hook.result.current.attach('session-a');
    const firstSource = FakeMediaSource.instances[0];
    firstSource.sourceBuffer.holdAppendFor = 'segment-000';
    await openSource();
    await vi.waitFor(() => expect(firstSource.sourceBuffer.heldUpdate).not.toBeNull());

    act(() => hook.result.current.destroy());
    const secondAttach = hook.result.current.attach('session-b');
    const secondSource = FakeMediaSource.instances[1];
    await act(async () => {
      secondSource.open();
      await secondAttach;
    });
    await firstAttach;

    expect(hook.result.current.ready).toBe(true);
    expect(secondSource.sourceBuffer.appendCalls).toContain('segment-002');
    expect(firstSource.sourceBuffer.appendCalls).toEqual(['init', 'segment-000']);
  });

  it('settles attach and revokes its URL if destroyed before sourceopen, even after ref loss', async () => {
    const hook = setup();
    const attach = hook.result.current.attach('session-a');
    const source = FakeMediaSource.instances[0];
    const video = hook.video;
    hook.videoRef.current = null;

    act(() => hook.result.current.destroy());
    await expect(attach).resolves.toBeUndefined();

    expect(revokeObjectURL).toHaveBeenCalledWith('blob:mse-1');
    expect(video.getAttribute('src')).toBeNull();
    source.open();
    expect(source.sourceBuffer.updating).toBe(false);
  });
});
