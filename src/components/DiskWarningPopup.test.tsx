import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import DiskWarningPopup from './DiskWarningPopup';

const apiGet = vi.fn();
const apiPost = vi.fn().mockResolvedValue({});
vi.mock('../hooks/useApiClient', () => ({
  apiGet: (...a: unknown[]) => apiGet(...a),
  apiPost: (...a: unknown[]) => apiPost(...a),
}));

afterEach(() => {
  cleanup();
  apiGet.mockReset();
  apiPost.mockReset();
});

const active = { active: true, drive: 'I:', busy_pct: 78.4, latency_ms: 21.2, our_write_mib_s: 6.3 };

describe('DiskWarningPopup', () => {
  it('shows the measured numbers, not a generic sentence', async () => {
    apiGet.mockResolvedValue(active);
    render(<DiskWarningPopup hidden={false} onHide={() => {}} />);
    await waitFor(() => expect(screen.getByRole('alertdialog')).toBeInTheDocument());
    const body = document.querySelector('[data-disk-warning-body]')!;
    expect(body.textContent).toContain('I:');
    expect(body.textContent).toContain('78.4');
    expect(body.textContent).toContain('21.2');
    expect(body.textContent).toContain('6.3');
    expect(apiGet).toHaveBeenCalledWith('/api/system/disk-burden');
  });

  it('stays silent when the backend says the volume keeps up', async () => {
    apiGet.mockResolvedValue({ active: false, drives: ['H:', 'I:'] });
    render(<DiskWarningPopup hidden={false} onHide={() => {}} />);
    // Let the effect's promise settle without inventing a delay.
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('retries a bounded number of times while the sampler warms up', async () => {
    vi.useFakeTimers();
    try {
      apiGet.mockResolvedValue({ active: false, warming: true });
      render(<DiskWarningPopup hidden={false} onHide={() => {}} />);
      const flush = async () => {
        await act(async () => {
          await Promise.resolve();
        });
      };
      await flush();
      expect(apiGet).toHaveBeenCalledTimes(1);
      for (let i = 0; i < 3; i += 1) {
        await act(async () => {
          vi.advanceTimersByTime(12_000);
        });
        await flush();
      }
      // 1 first read + 3 retries, then silence: no polling loop.
      expect(apiGet).toHaveBeenCalledTimes(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not even ask when the owner hid it', () => {
    render(<DiskWarningPopup hidden onHide={() => {}} />);
    expect(apiGet).not.toHaveBeenCalled();
  });

  it('"don\'t show again" persists and closes; plain close does not persist', async () => {
    apiGet.mockResolvedValue(active);
    const onHide = vi.fn();
    render(<DiskWarningPopup hidden={false} onHide={onHide} />);
    await waitFor(() => expect(screen.getByRole('alertdialog')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Got it' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(onHide).not.toHaveBeenCalled();
    expect(apiPost).not.toHaveBeenCalled();

    cleanup();
    render(<DiskWarningPopup hidden={false} onHide={onHide} />);
    await waitFor(() => expect(screen.getByRole('alertdialog')).toBeInTheDocument());
    fireEvent.click(screen.getByLabelText('never show disk warning again'));
    fireEvent.click(screen.getByRole('button', { name: 'Got it' }));
    expect(onHide).toHaveBeenCalledTimes(1);
    expect(apiPost).toHaveBeenCalledWith('/api/settings', { disk_warning_hidden: true });
  });
});
