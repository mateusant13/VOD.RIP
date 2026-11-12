/**
 * The preview player's own quality ceiling must stay the app's, not hls.js's.
 *
 * hls.js `capLevelToPlayerSize` caps by the player's CLIENT height, so a 353 px
 * panel forbids the 360p rung (360 > 353) and the cheapest allowed rung is 160p.
 * Measured 2026-10-29 (tmp/probe-cap.mjs, real Chrome): the master lists five
 * twitch renditions (1080/720/480/360/160) and the player's box was 636x353 while
 * the panel height had been snapped to 360 — a 7 px disagreement that decides
 * whether a quarter-resolution rung is even selectable.
 *
 * These run the real `createPreviewHlsPlayer` against a stubbed hls.js class, so
 * they assert what the player is CONFIGURED with and which rung it pins — not
 * where that text happens to live.
 */
import { describe, expect, it, vi } from 'vitest';

type LevelStub = { height?: number; bitrate?: number };

interface HlsStub {
  config: Record<string, unknown>;
  levels: LevelStub[];
  loadLevel: number;
  autoLevelCapping: number;
  calls: string[];
  destroyed: boolean;
  emit: (event: string, data: unknown) => void;
}

const instances = vi.hoisted(() => [] as unknown[]);

vi.mock('hls.js', () => {
  class FakeHls {
    static Events = {
      MANIFEST_PARSED: 'manifestParsed',
      LEVELS_UPDATED: 'levelsUpdated',
      ERROR: 'error',
    };

    static ErrorTypes = {
      NETWORK_ERROR: 'networkError',
      MEDIA_ERROR: 'mediaError',
      OTHER_ERROR: 'otherError',
    };

    static isSupported = () => true;

    config: Record<string, unknown>;
    levels: LevelStub[] = [];
    loadLevel = -1;
    autoLevelCapping = -1;
    calls: string[] = [];
    destroyed = false;
    private handlers = new Map<string, Array<(event: string, data: unknown) => void>>();

    constructor(config: Record<string, unknown> = {}) {
      this.config = config;
      instances.push(this);
    }

    on(event: string, cb: (event: string, data: unknown) => void): void {
      const list = this.handlers.get(event) ?? [];
      list.push(cb);
      this.handlers.set(event, list);
    }

    emit(event: string, data: unknown): void {
      for (const cb of this.handlers.get(event) ?? []) cb(event, data);
    }

    attachMedia(): void { this.calls.push('attachMedia'); }
    loadSource(): void { this.calls.push('loadSource'); }
    startLoad(): void { this.calls.push('startLoad'); }
    stopLoad(): void { this.calls.push('stopLoad'); }
    detachMedia(): void { this.calls.push('detachMedia'); }
    recoverMediaError(): void { this.calls.push('recoverMediaError'); }
    destroy(): void { this.calls.push('destroy'); this.destroyed = true; }
  }
  return { default: FakeHls };
});

import { createPreviewHlsPlayer, PREVIEW_HLS_BASE_CONFIG } from './hooks/previewHls';
import type { PreviewLevelOption } from './previewPlayerUtils';

function makePlayer(opts: {
  initialHeight?: number;
  levels?: LevelStub[];
  config?: Record<string, unknown>;
  levelFlags?: Record<string, unknown>;
  firstFrameSeen?: () => boolean;
} = {}) {
  const seen: PreviewLevelOption[][] = [];
  const pinned: Array<{ mapped: PreviewLevelOption[]; index: number }> = [];
  const player = createPreviewHlsPlayer({
    video: {} as HTMLVideoElement,
    url: '/api/preview/hls/s1/master.m3u8',
    config: opts.config,
    levels: {
      initialHeight: opts.initialHeight ?? 360,
      onLevels: (mapped) => { seen.push(mapped); },
      onPinned: (mapped, index) => { pinned.push({ mapped, index }); },
      ...opts.levelFlags,
    },
  });
  const hls = instances[instances.length - 1] as HlsStub;
  hls.levels = opts.levels ?? [{ height: 160 }, { height: 360 }, { height: 720 }];
  return { player, hls, seen, pinned };
}

describe('preview hls level ceiling', () => {
  it('never lets hls.js cap levels by player size by default', () => {
    const { hls } = makePlayer();
    expect(PREVIEW_HLS_BASE_CONFIG.capLevelToPlayerSize).toBe(false);
    expect(hls.config.capLevelToPlayerSize).toBe(false);
  });

  it('keeps a caller override (the explore popup asks for the YouTube variant)', () => {
    const { hls } = makePlayer({ config: { capLevelToPlayerSize: true } });
    expect(hls.config.capLevelToPlayerSize).toBe(true);
  });
});

describe('preview hls level pinning', () => {
  it('pins loadLevel AND autoLevelCapping to the resolved default rung', () => {
    const { hls, pinned } = makePlayer({
      initialHeight: 360,
      levelFlags: { pinLoadLevel: true, capAbrToPinnedLevel: true },
    });
    hls.emit('manifestParsed', { levels: hls.levels });
    expect(hls.loadLevel).toBe(1);
    expect(hls.autoLevelCapping).toBe(1);
    expect(pinned).toHaveLength(1);
  });

  it('pins the MANIFEST index even when the master is not sorted by height', () => {
    // hls.js sorts levels by bitrate, so this order does not happen in practice —
    // but the pin must still address the rung by its manifest index (0 = 720p),
    // not by its position in the height-sorted menu (2).
    const { hls, pinned, seen } = makePlayer({
      initialHeight: 360,
      levels: [{ height: 720 }, { height: 160 }, { height: 360 }],
      levelFlags: { pinLoadLevel: true, capAbrToPinnedLevel: true },
    });
    hls.emit('manifestParsed', { levels: hls.levels });
    expect(seen[0].map((m) => m.height)).toEqual([160, 360, 720]);
    expect(pinned[0].index).toBe(2);
    expect(hls.loadLevel).toBe(0);
    expect(hls.autoLevelCapping).toBe(0);
  });

  it('pins rung 0 without treating the index as "unset"', () => {
    const { hls } = makePlayer({
      initialHeight: 160,
      levels: [{ height: 160 }],
      levelFlags: { pinLoadLevel: true, capAbrToPinnedLevel: true },
    });
    hls.emit('manifestParsed', { levels: hls.levels });
    expect(hls.loadLevel).toBe(0);
    expect(hls.autoLevelCapping).toBe(0);
  });

  it('does not write an index the instance has no level for', () => {
    // Manifest announced a rung but the instance carries none: the bound must
    // reject it. An inverted bound would pin here and this test would fail.
    const { hls } = makePlayer({ levelFlags: { pinLoadLevel: true, capAbrToPinnedLevel: true } });
    hls.levels = [];
    hls.emit('manifestParsed', { levels: [{ height: 360 }] });
    expect(hls.loadLevel).toBe(-1);
    expect(hls.autoLevelCapping).toBe(-1);
  });

  it('leaves loadLevel alone when the rung has no known height and the caller asked for that', () => {
    const unknown: LevelStub[] = [{ bitrate: 1000 }];
    const strict = makePlayer({ levels: unknown, levelFlags: { pinLoadLevel: true, pinOnlyKnownHeight: true } });
    strict.hls.emit('manifestParsed', { levels: strict.hls.levels });
    expect(strict.hls.loadLevel).toBe(-1);

    const loose = makePlayer({ levels: unknown, levelFlags: { pinLoadLevel: true } });
    loose.hls.emit('manifestParsed', { levels: loose.hls.levels });
    expect(loose.hls.loadLevel).toBe(0);
  });

  it('pins the cheapest rung until the first frame, then the default', () => {
    let firstFrameSeen = false;
    const { hls, player } = makePlayer({
      initialHeight: 720,
      levelFlags: {
        pinLoadLevel: true,
        capAbrToPinnedLevel: true,
        cheapestUntilFirstFrame: true,
        firstFrameSeen: () => firstFrameSeen,
      },
    });
    hls.emit('manifestParsed', { levels: hls.levels });
    expect(hls.loadLevel).toBe(0);
    expect(hls.autoLevelCapping).toBe(0);

    firstFrameSeen = true;
    player.syncLevels(true);
    expect(hls.loadLevel).toBe(2);
    expect(hls.autoLevelCapping).toBe(2);
  });

  it('re-pins only when the menu grows, or when the caller asks for it', () => {
    const { hls } = makePlayer({
      initialHeight: 360,
      levelFlags: { pinLoadLevel: true },
    });
    hls.emit('manifestParsed', { levels: hls.levels });
    expect(hls.loadLevel).toBe(1);

    hls.loadLevel = 2; // pretend ABR moved on
    hls.emit('levelsUpdated', {});
    expect(hls.loadLevel).toBe(2);

    hls.levels = [{ height: 160 }, { height: 360 }, { height: 720 }, { height: 1080 }];
    hls.emit('levelsUpdated', {});
    expect(hls.loadLevel).toBe(1);

    hls.loadLevel = 3;
    hls.emit('manifestParsed', { levels: hls.levels });
    expect(hls.loadLevel).toBe(1);
  });

  it('tears the instance down exactly once', () => {
    const { player, hls } = makePlayer();
    player.destroy();
    player.destroy();
    expect(hls.calls.filter((c) => c === 'destroy')).toHaveLength(1);
    expect(hls.calls).toEqual(['attachMedia', 'loadSource', 'stopLoad', 'detachMedia', 'destroy']);
  });
});
