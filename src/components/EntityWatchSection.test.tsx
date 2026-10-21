import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import EntityWatchSection from './EntityWatchSection';

const autoEntity = {
  id: 1,
  text: 'guiven',
  kind: 'auto',
  source_channel: 'guiven',
  aliases: ['guiven'],
  enabled: 1,
  hit_count: 1,
  unacked_count: 1,
};
const manualEntity = {
  id: 2,
  text: 'o guiven é muito ruim',
  kind: 'manual',
  source_channel: null,
  aliases: [],
  enabled: 1,
  hit_count: 1,
  unacked_count: 1,
};
const hit = {
  id: 31,
  entity_id: 2,
  entity_text: manualEntity.text,
  platform: 'youtube',
  video_id: 'LshkYHjQzXw',
  video_title: 'VOD title',
  video_channel: 'gaveta',
  offset_sec: 62,
  snippet: 'o guiven é muito ruim mesmo',
  variant: null,
  seen_count: 1,
  acked: 0,
};

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('EntityWatchSection', () => {
  let entities: typeof autoEntity[] | (typeof autoEntity | typeof manualEntity)[];
  let hits: typeof hit[];

  beforeEach(() => {
    entities = [{ ...autoEntity }, { ...manualEntity }];
    hits = [{ ...hit }];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      if (url === '/api/entities' && method === 'GET') {
        return response({ entities, cursor: 20, auto_channels: 1 });
      }
      if (url.startsWith('/api/entities/hits?') && method === 'GET') {
        if (url.includes('unacked_only=true')) return response({ hits: hits.filter((row) => !row.acked) });
        return response({ hits });
      }
      if (url === '/api/entities' && method === 'POST') {
        const body = JSON.parse(String(init?.body));
        const created = { ...manualEntity, id: 3, text: body.text, aliases: body.aliases, hit_count: 0, unacked_count: 0 };
        entities = [...entities, created];
        return response({ id: created.id, entity: created });
      }
      if (url === '/api/entities/2' && method === 'PUT') {
        const body = JSON.parse(String(init?.body));
        entities = entities.map((entity) => entity.id === 2 ? { ...entity, ...body } : entity);
        return response({ id: 2, entity: entities.find((entity) => entity.id === 2) });
      }
      if (url === '/api/entities/3' && method === 'DELETE') {
        entities = entities.filter((entity) => entity.id !== 3);
        return response({ deleted: 3 });
      }
      if (url === '/api/entities/hits/31/ack' && method === 'POST') {
        hits = hits.map((row) => row.id === 31 ? { ...row, acked: 1 } : row);
        return response({ acked: 31 });
      }
      if (url === '/api/entities/scan' && method === 'POST') {
        return response({ scanned: 7, hits: 1, cursor: 27 });
      }
      return response({ detail: `Unexpected request: ${method} ${url}` }, 404);
    }));
  });

  afterEach(() => vi.unstubAllGlobals());

  it('loads automatic channels and bounded recent hits, and links to the provider timestamp', async () => {
    const kickId = 'dedcf0c6-1c74-4767-8049-9319f77fab6c';
    hits = [
      { ...hit },
      {
        ...hit,
        id: 32,
        platform: 'kick',
        video_id: kickId,
        video_title: 'Kick VOD',
        video_channel: 'xqc',
        offset_sec: 90,
      },
    ];
    const onEnabledChange = vi.fn();
    render(<EntityWatchSection enabled onEnabledChange={onEnabledChange} />);

    expect(await screen.findByRole('list', { name: 'Watched channels' })).toHaveTextContent('guiven');
    expect(screen.getAllByText('o guiven é muito ruim mesmo', { exact: true })).toHaveLength(2);
    expect(screen.getByRole('link', { name: /VOD title · 1:02/ })).toHaveAttribute(
      'href',
      'https://www.youtube.com/watch?v=LshkYHjQzXw&t=62s',
    );
    expect(screen.getByRole('link', { name: /Kick VOD · 1:30/ })).toHaveAttribute(
      'href',
      `https://kick.com/xqc/videos/${kickId}`,
    );
    const calls = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls;
    expect(calls.some(([url]) => String(url) === '/api/entities')).toBe(true);
    expect(calls.some(([url]) => String(url) === '/api/entities/hits?limit=100')).toBe(true);
    expect(screen.queryByRole('button', { name: 'Delete guiven' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByLabelText('entity watch enabled'));
    expect(onEnabledChange).toHaveBeenCalledWith(false);
    expect(screen.getByText(/older transcripts are not checked again/)).toBeInTheDocument();
  });

  it('creates, edits, disables and deletes manual terms; acknowledges matches', async () => {
    render(<EntityWatchSection enabled onEnabledChange={() => {}} />);
    await screen.findByRole('list', { name: 'Manual terms' });

    fireEvent.change(screen.getByLabelText('Word or phrase'), { target: { value: 'srdogg' } });
    fireEvent.change(screen.getByLabelText('Pronunciation variants'), { target: { value: 'senhor dog, senior dog' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add term' }));
    await screen.findByText('srdogg');

    const calls = () => (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls;
    await waitFor(() => expect(calls().some(([url, init]) => String(url) === '/api/entities' && init?.method === 'POST')).toBe(true));
    expect(calls().some(([url, init]) => String(url) === '/api/entities' && init?.method === 'POST' &&
      JSON.stringify(JSON.parse(String(init.body))) === JSON.stringify({ text: 'srdogg', aliases: ['senhor dog', 'senior dog'] }))).toBe(true);

    fireEvent.change(screen.getByLabelText('Pronunciation variants for o guiven é muito ruim'), {
      target: { value: 'o guiven, guiven ruim' },
    });
    fireEvent.click(screen.getByLabelText('Save variants for o guiven é muito ruim'));
    await waitFor(() => expect(calls().some(([url, init]) => String(url) === '/api/entities/2' && init?.method === 'PUT' &&
      JSON.stringify(JSON.parse(String(init.body))) === JSON.stringify({ aliases: ['o guiven', 'guiven ruim'] }))).toBe(true));

    fireEvent.click(screen.getByLabelText('Enable o guiven é muito ruim'));
    await waitFor(() => expect(calls().some(([url, init]) => String(url) === '/api/entities/2' && init?.method === 'PUT' &&
      JSON.stringify(JSON.parse(String(init.body))) === JSON.stringify({ enabled: false }))).toBe(true));

    fireEvent.click(screen.getByLabelText('Mark o guiven é muito ruim match as read'));
    await waitFor(() => expect(calls().some(([url, init]) => String(url) === '/api/entities/hits/31/ack' && init?.method === 'POST')).toBe(true));

    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
    fireEvent.click(screen.getByLabelText('Delete srdogg'));
    await waitFor(() => expect(calls().some(([url, init]) => String(url) === '/api/entities/3' && init?.method === 'DELETE')).toBe(true));
    confirmSpy.mockRestore();
  });

  it('filters unread hits and manually scans only new rows', async () => {
    render(<EntityWatchSection enabled onEnabledChange={() => {}} />);
    await screen.findByText('o guiven é muito ruim mesmo', { exact: true });
    fireEvent.click(screen.getByLabelText('entity hits unread only'));
    await waitFor(() => expect((fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.some(([url]) =>
      String(url) === '/api/entities/hits?limit=100&unacked_only=true')).toBe(true));

    fireEvent.click(screen.getByRole('button', { name: 'Check new transcripts now' }));
    expect(await screen.findByText('Checked 7 transcript segments; found 1 matches.')).toBeInTheDocument();
    expect((fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.some(([url, init]) =>
      String(url) === '/api/entities/scan' && init?.method === 'POST')).toBe(true);
  });

  it('aborts its outstanding reads when unmounted', async () => {
    const signals: AbortSignal[] = [];
    vi.stubGlobal('fetch', vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.signal) signals.push(init.signal);
      return new Promise<Response>(() => {});
    }));
    const view = render(<EntityWatchSection enabled onEnabledChange={() => {}} />);
    await waitFor(() => expect(signals).toHaveLength(2));
    view.unmount();
    expect(signals.every((signal) => signal.aborted)).toBe(true);
  });

  it('cancels the sibling read on failure and can retry', async () => {
    let entityReads = 0;
    let siblingSignal: AbortSignal | undefined;
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/entities') {
        entityReads += 1;
        if (entityReads === 1) return Promise.resolve(response({ detail: 'entity list failed' }, 422));
        return Promise.resolve(response({ entities: [autoEntity], cursor: 20, auto_channels: 1 }));
      }
      if (url.startsWith('/api/entities/hits?')) {
        if (entityReads === 1) {
          siblingSignal = init?.signal as AbortSignal;
          return new Promise<Response>((_resolve, reject) => {
            siblingSignal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
          });
        }
        return Promise.resolve(response({ hits: [] }));
      }
      return Promise.resolve(response({}));
    }));
    render(<EntityWatchSection enabled onEnabledChange={() => {}} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('entity list failed');
    expect(siblingSignal?.aborted).toBe(true);
    fireEvent.click(screen.getByLabelText('Refresh matches'));
    expect(await screen.findByRole('list', { name: 'Watched channels' })).toHaveTextContent('guiven');
    expect(entityReads).toBe(2);
  });

  it('aborts an in-flight mutation and does not start a refresh after unmount', async () => {
    let mutationSignal: AbortSignal | undefined;
    vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === '/api/entities' && (init?.method ?? 'GET') === 'GET') {
        return Promise.resolve(response({ entities: [], cursor: 0, auto_channels: 0 }));
      }
      if (url.startsWith('/api/entities/hits?')) return Promise.resolve(response({ hits: [] }));
      if (url === '/api/entities' && init?.method === 'POST') {
        mutationSignal = init.signal as AbortSignal;
        return new Promise<Response>(() => {});
      }
      return Promise.resolve(response({}));
    }));
    const view = render(<EntityWatchSection enabled onEnabledChange={() => {}} />);
    await screen.findByText('No manual terms yet.');
    fireEvent.change(screen.getByLabelText('Word or phrase'), { target: { value: 'srdogg' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add term' }));
    await waitFor(() => expect(mutationSignal).toBeDefined());
    const requestsBeforeUnmount = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.length;
    view.unmount();
    expect(mutationSignal?.aborted).toBe(true);
    expect((fetch as unknown as ReturnType<typeof vi.fn>).mock.calls).toHaveLength(requestsBeforeUnmount);
  });
});
