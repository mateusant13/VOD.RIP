/**
 * The notifications panel is the only surface that renders /api/archive/jobs.
 *
 * Its worst case is the EMPTY queue: with the transcribe plugin off nothing is
 * queued, so a row-level flag had nothing to attach to and the panel read "no
 * background jobs" while nothing could ever run. These arms pin the envelope
 * contract the backend now returns.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import NotificationsPanel from './NotificationsPanel';

const gate = (reason: 'plugin_off' | 'setting_off' | null) => ({
  enabled: reason === null,
  plugin_on: reason !== 'plugin_off',
  setting_on: reason !== 'setting_off',
  reason,
});

function stubJobs(jobs: unknown[], transcribe_gate = gate(null)) {
  const fetchMock = vi.fn(async (url: string) => {
    if (String(url).includes('/api/archive/jobs')) {
      return new Response(JSON.stringify({ jobs, transcribe_gate }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response('{}', { status: 200 });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

async function findBanner(reason: string) {
  return screen.findByTestId(`transcribe-gate-${reason}`);
}

describe('NotificationsPanel transcribe gate', () => {
  beforeEach(() => {
    vi.unstubAllGlobals();
  });

  it('names the plugin when it is off and the queue is empty', async () => {
    stubJobs([], gate('plugin_off'));
    render(<NotificationsPanel />);
    const banner = await findBanner('plugin_off');
    expect(banner.textContent).toMatch(/transcribe plugin is disabled/i);
  });

  it('names the setting, not the plugin, when only the setting is off', async () => {
    stubJobs([], gate('setting_off'));
    render(<NotificationsPanel />);
    const banner = await findBanner('setting_off');
    expect(banner.textContent).toMatch(/off in settings/i);
  });

  it('says nothing when transcription is on', async () => {
    stubJobs([], gate(null));
    render(<NotificationsPanel />);
    await screen.findByText(/No background jobs match these filters/i);
    expect(document.querySelector('[data-transcribe-gate]')).toBeNull();
  });
});
