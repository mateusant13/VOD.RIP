/**
 * Gallery UI contract (local://gallery-contract.md §4), exercised through the
 * REAL fetch envelope from GET /api/gallery, GET /api/gallery/{id},
 * POST /api/gallery/stitch and GET /api/gallery/{id}/status.
 *
 * Four independent arms: selection swaps chapters (including the thumbnail),
 * the explicit video/text opt-in changes the POST payload, the empty list has
 * its own honest state, and a failed request is a typed GalleryApiError that
 * renders its status code instead of a blank right pane.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import GalleryView, { GalleryApiError, galleryJoinEntryId, toGalleryApiError } from './GalleryView';

type FetchCall = { url: string; init?: RequestInit };

type Stub = {
  entries?: unknown[];
  listStatus?: number;
  listDetail?: string;
  detail?: (id: string) => unknown;
  detailStatus?: (id: string) => number;
  postResult?: unknown;
  postStatus?: number;
  postDetail?: string;
  hourTitlesPostResult?: unknown;
  hourTitlesPostStatus?: number;
  hourTitlesPostDetail?: string;
  statusResult?: (id: string) => unknown;
  cutResult?: unknown;
  cutStatus?: number;
  cutDetail?: string;
  cutReply?: () => Promise<Response>;
};

const entry = (id: string, title: string, chapter_count = 2) => ({
  id,
  title,
  duration_sec: 7200,
  chapter_count,
  thumbnail: null,
  video_url: null,
});

const chapter = (hour: number, title: string, thumbnail: string) => ({
  hour,
  start_sec: hour * 3600,
  end_sec: (hour + 1) * 3600,
  title,
  thumbnail,
  events: [],
});

const detail = (id: string, title: string, chapters: unknown[]) => ({
  id,
  title,
  duration_sec: 7200,
  has_video: true,
  chapters,
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function stubFetch(stub: Stub): FetchCall[] {
  const calls: FetchCall[] = [];
  const impl = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = String(input);
    calls.push({ url, init });
    if (url === '/api/gallery') {
      const status = stub.listStatus ?? 200;
      return status === 200
        ? json({ entries: stub.entries ?? [] })
        : json({ detail: stub.listDetail ?? 'gallery unavailable' }, status);
    }
    if (url === '/api/gallery/stitch' && (init?.method ?? 'GET') === 'POST') {
      const status = stub.postStatus ?? 202;
      return status < 400
        ? json(stub.postResult ?? { id: 'job-1', status: 'queued', status_url: '/api/gallery/job-1/status' })
        : json({ detail: stub.postDetail ?? 'request refused' }, status);
    }
    if (url === '/api/gallery/hour-titles' && init?.method === 'POST') {
      const status = stub.hourTitlesPostStatus ?? 202;
      return status < 400
        ? json(stub.hourTitlesPostResult ?? { id: 'titles-1', status: 'queued', status_url: '/api/gallery/titles-1/status' }, status)
        : json({ detail: stub.hourTitlesPostDetail ?? 'hour-title request refused' }, status);
    }
    const cutMatch = url.match(/^\/api\/gallery\/([^/]+)\/cut$/);
    if (cutMatch && init?.method === 'POST') {
      if (stub.cutReply) return stub.cutReply();
      const status = stub.cutStatus ?? 200;
      return status < 400
        ? json(stub.cutResult ?? { download_url: `/api/gallery/${cutMatch[1]}/cut/${'a'.repeat(32)}` }, status)
        : json({ detail: stub.cutDetail ?? 'cut refused' }, status);
    }
    const detailMatch = url.match(/^\/api\/gallery\/([^/]+)$/);
    if (detailMatch) {
      const id = decodeURIComponent(detailMatch[1]);
      return json(
        stub.detail?.(id) ?? detail(id, id, []),
        stub.detailStatus?.(id) ?? 200,
      );
    }
    const statusMatch = url.match(/^\/api\/gallery\/([^/]+)\/status$/);
    if (statusMatch) {
      return json(
        stub.statusResult?.(decodeURIComponent(statusMatch[1])) ?? {
          id: decodeURIComponent(statusMatch[1]),
          status: 'queued',
        },
      );
    }
    return json({});
  };
  vi.stubGlobal('fetch', vi.fn(impl));
  return calls;
}

function postBody(calls: FetchCall[]): Record<string, unknown> {
  const post = calls.find((c) => c.url === '/api/gallery/stitch' && c.init?.method === 'POST');
  expect(post).toBeTruthy();
  return JSON.parse(String(post?.init?.body)) as Record<string, unknown>;
}

beforeEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('GalleryView', () => {
  it('refreshes and opens the exact completed context join even when it is beyond the list page', async () => {
    const downloadId = 'join-download-42';
    const testDigest = Uint8Array.from({ length: 32 }, (_, index) => index);
    vi.stubGlobal('crypto', {
      subtle: { digest: vi.fn().mockResolvedValue(testDigest.buffer) },
    });
    const joinId = await galleryJoinEntryId(downloadId);
    expect(joinId).toBe('context-join-000102030405060708090a0b0c0d0e0f');
    const calls = stubFetch({
      entries: [entry('older-entry', 'Older entry')],
      detail: (id) => id === joinId
        ? { ...detail(joinId, 'Joined story from search', []), kind: 'context_join', join_segments: [] }
        : detail(id, id, []),
    });
    const onFocusJoinHandled = vi.fn();

    render(<GalleryView
      focusJoinDownloadId={downloadId}
      onFocusJoinHandled={onFocusJoinHandled}
    />);

    expect(await screen.findByRole('heading', { name: 'Joined story from search' })).toBeTruthy();
    expect(calls.some((call) => call.url === '/api/gallery')).toBe(true);
    expect(calls.some((call) => call.url === `/api/gallery/${joinId}`)).toBe(true);
    expect(onFocusJoinHandled).toHaveBeenCalledWith(downloadId);
  });

  it('swaps the chapter list and thumbnail when another stitched video is selected', async () => {
    const alpha = detail('v-a', 'Alpha night', [
      chapter(0, 'Alpha opening', '/thumbs/a0.jpg'),
      chapter(1, 'Alpha finale', '/thumbs/a1.jpg'),
    ]);
    const beta = detail('v-b', 'Beta night', [chapter(2, 'Beta comeback', '/thumbs/b2.jpg')]);
    const calls = stubFetch({
      entries: [entry('v-a', 'Alpha night'), entry('v-b', 'Beta night')],
      detail: (id) => (id === 'v-a' ? alpha : beta),
    });

    render(<GalleryView />);

    const list = screen.getByRole('region', { name: /stitched videos/i });
    const chapters = screen.getByRole('region', { name: /chapters/i });
    expect(await within(list).findByRole('button', { name: /Alpha night/i })).toBeTruthy();
    expect(await within(chapters).findByText('Alpha opening')).toBeTruthy();
    expect(within(chapters).getByAltText('Thumbnail for hour 0').getAttribute('src')).toContain('a0.jpg');

    fireEvent.click(within(list).getByRole('button', { name: /Beta night/i }));

    expect(await within(chapters).findByText('Beta comeback')).toBeTruthy();
    expect(within(chapters).queryByText('Alpha finale')).toBeNull();
    expect(within(chapters).getByAltText('Thumbnail for hour 2').getAttribute('src')).toContain('b2.jpg');
    expect(calls.some((c) => c.url === '/api/gallery/v-b')).toBe(true);
  });

  it('renders the selected entry as a real video using the API video endpoint', async () => {
    stubFetch({
      entries: [{
        ...entry('v-vid', 'Video night'),
        video_url: '/api/gallery/v-vid/video',
      }],
    });
    render(<GalleryView />);

    const chapters = screen.getByRole('region', { name: /chapters/i });
    const video = await within(chapters).findByTestId('gallery-video');
    expect(video.tagName).toBe('VIDEO');
    expect(video.getAttribute('src')).toBe('/api/gallery/v-vid/video');
    expect(video.hasAttribute('controls')).toBe(true);
    expect(video.getAttribute('preload')).toBe('metadata');
  });

  it('shows narrative provenance, expands evidence, and seeks the existing montage video', async () => {
    const calls = stubFetch({
      entries: [{ ...entry('v-narrative', 'Narrative cut'), video_url: '/api/gallery/v-narrative/video' }],
      detail: () => ({
        ...detail('v-narrative', 'Narrative cut', [chapter(0, 'Legacy chapter', '/thumbs/legacy.jpg')]),
        narrative: [{
          platform: 'twitch',
          video_id: 'source-abc-9',
          source_hour: 2,
          start_sec: 1234,
          title: 'The reveal',
          events: [{ source: 'chat', snippet: 'The hidden room opens', start_sec: 4312 }],
        }],
      }),
    });
    render(<GalleryView />);
    const video = await screen.findByTestId('gallery-video') as HTMLVideoElement;
    let currentTime = 0;
    Object.defineProperty(video, 'currentTime', {
      configurable: true,
      get: () => currentTime,
      set: (value: number) => { currentTime = value; },
    });

    const chapters = screen.getByRole('region', { name: /chapters/i });
    const narrative = within(chapters).getByRole('region', { name: 'Narrative moments' });
    expect(within(chapters).getByText('Legacy chapter')).toBeTruthy();
    expect(within(narrative).getByText('twitch · VOD source-abc-9 · original hour 3')).toBeTruthy();
    expect(within(narrative).getByText('Montage 00:20:34')).toBeTruthy();
    const evidence = within(narrative).getByText('Evidence (1)');
    const disclosure = evidence.closest('details');
    expect(disclosure?.open).toBe(false);
    fireEvent.click(evidence);
    expect(disclosure?.open).toBe(true);
    expect(within(narrative).getByText('The hidden room opens')).toBeTruthy();
    fireEvent.click(within(narrative).getByRole('button', { name: 'Seek to The reveal in the stitched video' }));
    expect(currentTime).toBe(1234);
    expect(within(chapters).getByText('Playhead 00:20:34')).toBeTruthy();
    expect(calls.some((call) => call.url === '/api/gallery/v-narrative')).toBe(true);
  });

  it('keeps joined source provenance visible while handing planned file offsets to the cut editor', async () => {
    const calls = stubFetch({
      entries: [{
        ...entry('context-join-42', 'Joined story', 1),
        kind: 'context_join',
        video_url: '/api/gallery/context-join-42/video',
      }],
      detail: () => ({
        ...detail('context-join-42', 'Joined story', []),
        kind: 'context_join',
        join_segments: [{
          platform: 'twitch',
          video_id: 'source-vod-42',
          channel: 'example_channel',
          source_title: 'The reveal',
          source_start_sec: 600,
          source_end_sec: 615,
          planned_output_start_sec: 90,
          planned_output_end_sec: 105,
        }],
      }),
      cutResult: { download_url: `/api/gallery/context-join-42/cut/${'c'.repeat(32)}` },
    });
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    render(<GalleryView />);

    const moments = await screen.findByRole('region', { name: 'Joined moments' });
    expect(within(moments).getByText('twitch · VOD source-vod-42 · example_channel')).toBeTruthy();
    expect(within(moments).getByText('Source 00:10:00 – 00:10:15')).toBeTruthy();
    expect(within(moments).getByText('Planned video 00:01:30 – 00:01:45')).toBeTruthy();

    const editor = screen.getByRole('region', { name: 'Cut editor' });
    fireEvent.click(within(moments).getByRole('button', { name: 'Add joined moment 1 to cuts' }));
    expect(within(editor).getByText(/00:01:30 – 00:01:45/)).toBeTruthy();
    fireEvent.click(within(editor).getByRole('button', { name: 'Export 1 cut' }));

    await waitFor(() => expect(calls.some((call) => (
      call.url === '/api/gallery/context-join-42/cut' && call.init?.method === 'POST'
    ))).toBe(true));
    const post = calls.find((call) => call.url === '/api/gallery/context-join-42/cut' && call.init?.method === 'POST');
    expect(JSON.parse(String(post?.init?.body))).toEqual({
      ranges: [{ start_sec: 90, end_sec: 105 }],
    });
  });

  it('selects multiple playhead ranges in order and posts them for a native download', async () => {
    const calls = stubFetch({
      entries: [{ ...entry('v-cut', 'Cut night'), video_url: '/api/gallery/v-cut/video' }],
      detail: () => detail('v-cut', 'Cut night', []),
      cutResult: { download_url: `/api/gallery/v-cut/cut/${'a'.repeat(32)}` },
    });
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    render(<GalleryView />);

    const video = await screen.findByTestId('gallery-video');
    const editor = screen.getByRole('region', { name: 'Cut editor' });
    const markStart = within(editor).getByRole('button', { name: 'Use playhead for start' });
    const markEnd = within(editor).getByRole('button', { name: 'Use playhead for end' });
    const seek = (seconds: number) => {
      Object.defineProperty(video, 'currentTime', { configurable: true, value: seconds });
      fireEvent.timeUpdate(video);
      return seconds;
    };

    seek(10);
    fireEvent.click(markStart);
    seek(20);
    fireEvent.click(markEnd);
    fireEvent.click(within(editor).getByRole('button', { name: /add range/i }));
    expect(within(editor).getByText(/00:00:10 – 00:00:20/)).toBeTruthy();

    seek(40);
    fireEvent.click(markStart);
    seek(55);
    fireEvent.click(markEnd);
    fireEvent.click(within(editor).getByRole('button', { name: /add range/i }));
    expect(within(editor).getByText(/00:00:40 – 00:00:55/)).toBeTruthy();

    fireEvent.click(within(editor).getByRole('button', { name: 'Export 2 cuts' }));
    await waitFor(() => expect(calls.some((call) => call.url === '/api/gallery/v-cut/cut' && call.init?.method === 'POST')).toBe(true));
    const post = calls.find((call) => call.url === '/api/gallery/v-cut/cut' && call.init?.method === 'POST');
    expect(JSON.parse(String(post?.init?.body))).toEqual({
      ranges: [
        { start_sec: 10, end_sec: 20 },
        { start_sec: 40, end_sec: 55 },
      ],
    });
    expect(HTMLAnchorElement.prototype.click).toHaveBeenCalled();
    expect(await within(editor).findByRole('status')).toHaveTextContent('2 cuts ready; download started.');
  });

  it('rejects reversed ranges before adding them', async () => {
    stubFetch({ entries: [{ ...entry('v-cut', 'Cut night'), video_url: '/api/gallery/v-cut/video' }] });
    render(<GalleryView />);
    const video = await screen.findByTestId('gallery-video');
    const editor = screen.getByRole('region', { name: 'Cut editor' });
    const markStart = within(editor).getByRole('button', { name: 'Use playhead for start' });
    const markEnd = within(editor).getByRole('button', { name: 'Use playhead for end' });
    Object.defineProperty(video, 'currentTime', { configurable: true, value: 30 });
    fireEvent.click(markStart);
    Object.defineProperty(video, 'currentTime', { configurable: true, value: 20 });
    fireEvent.click(markEnd);
    fireEvent.click(within(editor).getByRole('button', { name: /add range/i }));
    expect(await within(editor).findByRole('alert')).toHaveTextContent('Cut range must have an end after its start');
    expect(within(editor).getByText('No ranges selected yet.')).toBeTruthy();
  });

  it('keeps the original entry download but does not show its result on a newly selected entry', async () => {
    let resolveCut!: (response: Response) => void;
    const pendingCut = new Promise<Response>((resolve) => { resolveCut = resolve; });
    const clickedHrefs: string[] = [];
    const calls = stubFetch({
      entries: [
        { ...entry('v-a', 'Alpha video'), video_url: '/api/gallery/v-a/video' },
        { ...entry('v-b', 'Beta video'), video_url: '/api/gallery/v-b/video' },
      ],
      detail: (id) => detail(id, id, []),
      cutReply: () => pendingCut,
    });
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      clickedHrefs.push(this.href);
    });
    render(<GalleryView />);
    const video = await screen.findByTestId('gallery-video');
    const editor = screen.getByRole('region', { name: 'Cut editor' });
    Object.defineProperty(video, 'currentTime', { configurable: true, value: 2 });
    fireEvent.click(within(editor).getByRole('button', { name: 'Use playhead for start' }));
    Object.defineProperty(video, 'currentTime', { configurable: true, value: 8 });
    fireEvent.click(within(editor).getByRole('button', { name: 'Use playhead for end' }));
    fireEvent.click(within(editor).getByRole('button', { name: /add range/i }));
    fireEvent.click(within(editor).getByRole('button', { name: 'Export 1 cut' }));
    await waitFor(() => expect(calls.some((call) => call.url === '/api/gallery/v-a/cut')).toBe(true));

    fireEvent.click(within(screen.getByRole('region', { name: /stitched videos/i })).getByRole('button', { name: /Beta video/i }));
    await waitFor(() => expect(screen.getByTestId('gallery-video').getAttribute('src')).toBe('/api/gallery/v-b/video'));
    resolveCut(json({ download_url: `/api/gallery/v-a/cut/${'b'.repeat(32)}` }));

    await waitFor(() => expect(clickedHrefs).toHaveLength(1));
    expect(new URL(clickedHrefs[0]).pathname).toBe(`/api/gallery/v-a/cut/${'b'.repeat(32)}`);
    expect(within(screen.getByRole('region', { name: 'Cut editor' })).queryByRole('status')).toBeNull();
  });

  it('rejects a cut link whose token is not a single opaque id', async () => {
    const calls = stubFetch({
      entries: [{ ...entry('v-cut', 'Cut night'), video_url: '/api/gallery/v-cut/video' }],
      cutResult: { download_url: '/api/gallery/v-cut/cut/../video' },
    });
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    render(<GalleryView />);
    const video = await screen.findByTestId('gallery-video');
    const editor = screen.getByRole('region', { name: 'Cut editor' });
    Object.defineProperty(video, 'currentTime', { configurable: true, value: 1 });
    fireEvent.click(within(editor).getByRole('button', { name: 'Use playhead for start' }));
    Object.defineProperty(video, 'currentTime', { configurable: true, value: 2 });
    fireEvent.click(within(editor).getByRole('button', { name: 'Use playhead for end' }));
    fireEvent.click(within(editor).getByRole('button', { name: /add range/i }));
    fireEvent.click(within(editor).getByRole('button', { name: 'Export 1 cut' }));

    expect(await within(editor).findByRole('alert')).toHaveTextContent('invalid cut download link');
    expect(HTMLAnchorElement.prototype.click).not.toHaveBeenCalled();
    expect(calls.some((call) => call.url === '/api/gallery/v-cut/cut')).toBe(true);
  });

  it('keeps a text-only entry text-only, with no video element', async () => {
    stubFetch({ entries: [entry('v-text', 'Text night')] });
    render(<GalleryView />);

    const chapters = screen.getByRole('region', { name: /chapters/i });
    expect(await within(chapters).findByText('Text night')).toBeTruthy();
    expect(chapters.querySelector('video')).toBeNull();
  });

  it('sends the explicit video/text opt-in and platform selection in the POST payload', async () => {
    const calls = stubFetch({ entries: [] });
    render(<GalleryView />);

    fireEvent.change(screen.getByLabelText('Query'), { target: { value: 'speedrun charity' } });
    fireEvent.click(screen.getByLabelText('Só texto'));
    fireEvent.click(screen.getByRole('button', { name: /start/i }));

    await waitFor(() => expect(postBody(calls)).toBeTruthy());
    expect(postBody(calls)).toEqual({
      query: 'speedrun charity',
      days: 7,
      platforms: ['youtube', 'twitch', 'kick'],
      titles: false,
      stitch: false,
    });

    fireEvent.click(screen.getByLabelText('Costurar vídeo'));
    fireEvent.change(screen.getByLabelText('Days'), { target: { value: '3' } });
    fireEvent.click(screen.getByLabelText('YouTube'));
    fireEvent.click(screen.getByLabelText('Twitch'));
    fireEvent.click(screen.getByLabelText('Generate chapter titles'));
    fireEvent.click(screen.getByRole('button', { name: /start/i }));

    await waitFor(() => expect(calls.filter((c) => c.url === '/api/gallery/stitch' && c.init?.method === 'POST')).toHaveLength(2));
    expect(postBody(calls.filter((c) => c.url === '/api/gallery/stitch' && c.init?.method === 'POST').slice(1))).toEqual({
      query: 'speedrun charity',
      days: 3,
      platforms: ['kick'],
      titles: true,
      stitch: true,
    });
  });

  it('sends days null for the explicit entire-archive scope', async () => {
    const calls = stubFetch({ entries: [] });
    render(<GalleryView />);
    fireEvent.change(screen.getByLabelText('Query'), { target: { value: 'long-running story' } });
    fireEvent.click(screen.getByLabelText('Entire archive'));
    expect(screen.getByLabelText('Days')).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /start/i }));

    await waitFor(() => expect(postBody(calls).days).toBeNull());
    expect(postBody(calls)).toMatchObject({
      query: 'long-running story',
      days: null,
      platforms: ['youtube', 'twitch', 'kick'],
      stitch: true,
    });
  });

  it('shows an honest empty state when no stitched video exists', async () => {
    stubFetch({ entries: [] });
    render(<GalleryView />);
    expect(await screen.findByText(/no stitched videos yet/i)).toBeTruthy();
    expect(screen.getByRole('region', { name: /chapters/i }).textContent).toMatch(/select a video/i);
  });

  it('renders a typed API error with its status code instead of an empty pane', async () => {
    stubFetch({ listStatus: 503, listDetail: 'gallery unavailable' });
    render(<GalleryView />);

    const alert = await screen.findByRole('alert');
    expect(alert.getAttribute('data-error-code')).toBe('503');
    expect(alert.textContent).toContain('gallery unavailable');

    const typed = await toGalleryApiError(
      json({ detail: 'query must be non-empty' }, 422),
      '/api/gallery/stitch',
    );
    expect(typed).toBeInstanceOf(GalleryApiError);
    expect(typed.status).toBe(422);
    expect(typed.detail).toBe('query must be non-empty');
  });

  it('shows text-only research results without claiming a video was stitched', async () => {
    stubFetch({
      entries: [],
      postResult: { id: 'job-1', status: 'queued', status_url: '/api/gallery/job-1/status' },
      statusResult: () => ({
        id: 'job-1',
        status: 'done',
        text_only: true,
        event_count: 1,
        events: [
          {
            platform: 'twitch',
            video_id: 'v1',
            start_sec: 10,
            end_sec: 40,
            source: 'chat',
            snippet: 'the final boss appears',
          },
        ],
      }),
    });
    render(<GalleryView />);

    fireEvent.change(screen.getByLabelText('Query'), { target: { value: 'final boss' } });
    fireEvent.click(screen.getByLabelText('Só texto'));
    fireEvent.click(screen.getByRole('button', { name: /start/i }));

    expect(await screen.findByText(/the final boss appears/i, {}, { timeout: 5000 })).toBeTruthy();
    expect(screen.getByRole('region', { name: /chapters/i }).textContent).toMatch(/select a video/i);
  });

  it('generates an hourly narrative from unique research VODs and renders source provenance', async () => {
    const calls = stubFetch({
      entries: [],
      postResult: { id: 'search-1', status: 'queued', status_url: '/api/gallery/search-1/status' },
      statusResult: (id) => id === 'search-1' ? {
        id,
        status: 'done',
        text_only: true,
        events: [
          { platform: 'twitch', video_id: '111', start_sec: 20, source: 'chat', snippet: 'the knife whispers' },
          { platform: 'Twitch', video_id: '111', start_sec: 60, source: 'transcript', snippet: 'same source VOD' },
        ],
      } : {
        id,
        status: 'done',
        result: {
          status: 'complete',
          oracle_status: 'not_run',
          total_hours: 1,
          videos: [{
            platform: 'twitch',
            video_id: '111',
            channel: 'cellbit',
            title: 'Night of the cursed knife',
            started_at: '2026-11-18T19:00:00Z',
            hours: [{
              source_hour: 1,
              wall_start_at: '2026-11-18T19:00:00Z',
              timestamp_provenance: 'videos.started_at + source offset',
              status: 'generated',
              title: 'The curse moves to the chest',
              title_source: 'lfm2.5',
              evidence: [{
                kind: 'chat',
                platform: 'twitch',
                video_id: 'chat-222',
                requested_platform: 'twitch',
                requested_video_id: '111',
                excerpt: 'the knife is back in the chest',
              }],
            }],
          }],
        },
      },
    });
    render(<GalleryView />);

    fireEvent.change(screen.getByLabelText('Query'), { target: { value: 'cursed knife' } });
    fireEvent.click(screen.getByLabelText('Só texto'));
    fireEvent.click(screen.getByRole('button', { name: /start/i }));
    expect(await screen.findByText('the knife whispers', {}, { timeout: 5000 })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Generate hourly narrative' }));

    await waitFor(() => expect(calls.some((call) => call.url === '/api/gallery/hour-titles' && call.init?.method === 'POST')).toBe(true));
    const titlePost = calls.find((call) => call.url === '/api/gallery/hour-titles' && call.init?.method === 'POST');
    expect(JSON.parse(String(titlePost?.init?.body))).toEqual({ videos: [{ platform: 'twitch', video_id: '111' }] });
    expect(await screen.findByText('The curse moves to the chest', {}, { timeout: 5000 })).toBeTruthy();
    expect(screen.getByText(/Requested source: twitch · VOD 111 · cellbit/)).toBeTruthy();
    expect(screen.getByText(/Broadcast 2026-11-18 19:00:00 UTC/)).toBeTruthy();
    expect(screen.getByText(/requested twitch VOD 111 · source twitch VOD chat-222/)).toBeTruthy();
    expect(screen.getByText(/oracle not_run/)).toBeTruthy();
  });

  it('shows a typed failure when hourly narrative generation is refused', async () => {
    const calls = stubFetch({
      entries: [],
      postResult: { id: 'search-1', status: 'queued', status_url: '/api/gallery/search-1/status' },
      hourTitlesPostStatus: 503,
      hourTitlesPostDetail: 'local model unavailable',
      statusResult: (id) => ({
        id,
        status: 'done',
        text_only: true,
        events: [{ platform: 'twitch', video_id: '111', start_sec: 20, source: 'chat', snippet: 'the knife whispers' }],
      }),
    });
    render(<GalleryView />);
    fireEvent.change(screen.getByLabelText('Query'), { target: { value: 'cursed knife' } });
    fireEvent.click(screen.getByLabelText('Só texto'));
    fireEvent.click(screen.getByRole('button', { name: /start/i }));
    expect(await screen.findByText('the knife whispers', {}, { timeout: 5000 })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Generate hourly narrative' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('503: local model unavailable');
    expect(calls.some((call) => call.url === '/api/gallery/hour-titles' && call.init?.method === 'POST')).toBe(true);
  });
});
