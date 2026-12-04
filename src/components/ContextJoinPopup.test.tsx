import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, cleanup } from '@testing-library/react';
import ContextJoinPopup, { JOIN_STATUS_POLL_MS } from './ContextJoinPopup';
import { apiGet, apiPost } from '../hooks/useApiClient';
import { createPreviewSessionWithRetry } from '../previewPlayerUtils';
import type { ContextJoinPlan } from '../archiveSearchUtils';

vi.mock('../hooks/useApiClient', () => ({
  apiDelete: vi.fn().mockResolvedValue(undefined),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}));
vi.mock('../previewPlayerUtils', () => ({
  createPreviewSessionWithRetry: vi.fn().mockResolvedValue({ session_id: 'preview-1' }),
  resolvePreviewPlayback: vi.fn().mockReturnValue({ url: 'blob:preview', kind: 'progressive' }),
  waitForPreviewSessionReady: vi.fn(),
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('ContextJoinPopup mini-editor', () => {
  it('sends edited IN and OUT points when downloading the joined cut', async () => {
    vi.mocked(apiPost).mockImplementation(async () => ({
      download_id: 'download-1', segments: 1, total_sec: 17,
    }) as never);
    const plan: ContextJoinPlan = {
      query: 'test', mode: 'semantic', mode_requested: 'semantic', source: 'transcription',
      hits: 1, window_sec: 30, max_sec: 30, total_sec: 30, truncated: false,
      skipped_unplayable: 0,
      chronology: 'unknown',
      skipped_no_moment: 2,
      remote_hits_excluded: 3,
      segments: [{
        platform: 'twitch', video_id: 'v1', channel: 'streamer', title: 'VOD A',
        url: 'https://www.twitch.tv/videos/v1', start_sec: 10, end_sec: 40,
        duration_sec: 30, hits: 1, texts: [], text: 'moment', score: 1,
      }],
    };

    render(<ContextJoinPopup plan={plan} onClose={vi.fn()} />);
    expect(screen.getByTestId('context-join-chronology')).toHaveTextContent(/Chronology unknown/i);
    expect(screen.getByText(/2 local result\(s\).*left out/i)).toBeTruthy();
    expect(screen.getByText(/3 remote title result\(s\).*left out/i)).toBeTruthy();
    fireEvent.change(screen.getByRole('slider', { name: 'Cut in point' }), { target: { value: '15' } });
    fireEvent.change(screen.getByRole('slider', { name: 'Cut out point' }), { target: { value: '32' } });
    const preview = await screen.findByTestId('context-join-preview') as HTMLVideoElement;
    Object.defineProperty(preview, 'readyState', { configurable: true, value: 1 });
    Object.defineProperty(preview, 'currentTime', { configurable: true, writable: true, value: 12 });
    await waitFor(() => expect(preview.currentTime).toBe(15));
    expect(createPreviewSessionWithRetry).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Download joined cut' }));

    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/api/download/join', expect.objectContaining({
      segments: [expect.objectContaining({
        platform: 'twitch', video_id: 'v1', start_sec: 15, end_sec: 32,
      })],
    })));
  });

  it('advances when the source ends before the edited OUT point', async () => {
    const plan: ContextJoinPlan = {
      query: 'test', mode: 'semantic', mode_requested: 'semantic', source: 'transcription',
      hits: 2, window_sec: 30, max_sec: 60, total_sec: 50, truncated: false,
      skipped_unplayable: 0,
      chronology: 'unknown',
      skipped_no_moment: 0,
      remote_hits_excluded: 0,
      segments: [
        {
          platform: 'twitch', video_id: 'v1', channel: 'streamer', title: 'VOD A',
          url: 'https://www.twitch.tv/videos/v1', start_sec: 10, end_sec: 40,
          duration_sec: 30, hits: 1, texts: [], text: 'first moment', score: 1,
        },
        {
          platform: 'twitch', video_id: 'v2', channel: 'streamer', title: 'VOD B',
          url: 'https://www.twitch.tv/videos/v2', start_sec: 50, end_sec: 70,
          duration_sec: 20, hits: 1, texts: [], text: 'second moment', score: 1,
        },
      ],
    };
    render(<ContextJoinPopup plan={plan} onClose={vi.fn()} />);
    await waitFor(() => expect(createPreviewSessionWithRetry).toHaveBeenCalledTimes(1));

    const preview = screen.getByTestId('context-join-preview') as HTMLVideoElement;
    Object.defineProperty(preview, 'currentTime', { configurable: true, writable: true, value: 13 });
    await waitFor(() => expect(preview.src).toContain('blob:preview'));
    await act(async () => {
      fireEvent.ended(preview);
    });

    await waitFor(() => expect(createPreviewSessionWithRetry).toHaveBeenCalledTimes(2));
    expect(screen.getByText(/Window 2\/2/)).toBeTruthy();
  });

  it('offers Gallery review only after the download status reports Completed', async () => {
    vi.useFakeTimers();
    vi.mocked(apiPost).mockResolvedValue({
      download_id: 'join-download-1', segments: 1, total_sec: 30,
    } as never);
    vi.mocked(apiGet)
      .mockResolvedValueOnce({ download_id: 'join-download-1', status: 'Queued', progress: 0 } as never)
      .mockResolvedValueOnce({ download_id: 'join-download-1', status: 'Completed', progress: 100 } as never);
    const onReviewInGallery = vi.fn();
    const onClose = vi.fn();
    const plan: ContextJoinPlan = {
      query: 'test', mode: 'broad', mode_requested: 'broad', source: 'transcription',
      hits: 1, window_sec: 30, max_sec: 30, total_sec: 30, truncated: false,
      skipped_unplayable: 0, chronology: 'unknown', skipped_no_moment: 0,
      remote_hits_excluded: 0,
      segments: [{
        platform: 'twitch', video_id: 'v1', channel: 'streamer', title: 'VOD A',
        url: 'https://www.twitch.tv/videos/v1', start_sec: 10, end_sec: 40,
        duration_sec: 30, hits: 1, texts: [], text: 'moment', score: 1,
      }],
    };

    render(<ContextJoinPopup
      plan={plan}
      onClose={onClose}
      onReviewInGallery={onReviewInGallery}
    />);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Download joined cut' }));
    });
    await act(async () => { await Promise.resolve(); });

    expect(apiGet).toHaveBeenCalledTimes(1);
    expect(apiGet).toHaveBeenCalledWith('/api/download/join-download-1', {
      signal: expect.any(AbortSignal),
    });
    expect(screen.queryByRole('button', { name: 'Review in Gallery' })).toBeNull();
    expect(screen.getByRole('status')).toHaveTextContent('Queued');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(JOIN_STATUS_POLL_MS);
    });
    expect(screen.getByRole('status')).toHaveTextContent('Joined cut ready');
    fireEvent.click(screen.getByRole('button', { name: 'Review in Gallery' }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onReviewInGallery).toHaveBeenCalledWith('join-download-1');
  });
});
