import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import VodHeatmap, { type HeatmapPayload } from './VodHeatmap';

/**
 * An empty heatmap must not claim the broadcast has no chat.
 *
 * MEASURED 2026-11-23 (owner's own VOD twitch/2935500902): the map rendered
 * "No chat recorded for this broadcast yet" while /api/preview/panel answered
 * `backfill: "running"` in the same second — 30 minutes of chat was queued
 * behind a starved chat lane. The route now carries the backfill status, so
 * the two sentences below must differ.
 */
const empty = (extra: Partial<HeatmapPayload> = {}): HeatmapPayload => ({
  platform: 'twitch',
  video_id: 'v1',
  bucket_sec: 10,
  total_rows: 0,
  duration_sec: 1813,
  baseline_per_min: 0,
  buckets: [],
  curve: [],
  moments: [],
  ...extra,
});

function stubFetch(payload: HeatmapPayload) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: true, json: async () => payload }) as unknown as Response),
  );
}

describe('VodHeatmap empty-state honesty', () => {
  beforeEach(() => {
    vi.useRealTimers();
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('says chat is being fetched when a backfill is running', async () => {
    stubFetch(empty({ backfill: 'running', backfill_progress: 0 }));
    render(<VodHeatmap platform="twitch" videoId="v1" durationSec={1813} videoRef={undefined} onSeek={() => {}} />);
    expect(await screen.findByText(/Fetching this broadcast's chat/)).toBeTruthy();
    expect(screen.queryByText(/No chat recorded for this broadcast yet/)).toBeNull();
  });

  it('says the platform has no chat only when a backfill proved it', async () => {
    stubFetch(empty({ backfill: 'done' }));
    render(<VodHeatmap platform="twitch" videoId="v1" durationSec={1813} videoRef={undefined} onSeek={() => {}} />);
    expect(await screen.findByText(/no chat on the platform/)).toBeTruthy();
  });
});
