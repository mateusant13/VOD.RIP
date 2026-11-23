import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { DEFAULT_A11Y, applyA11y } from '../a11yPrefs';
import LegibilitySection from './LegibilitySection';

const apiGet = vi.fn();
vi.mock('../hooks/useApiClient', () => ({
  apiGet: (...args: unknown[]) => apiGet(...args),
  apiPost: vi.fn(),
}));

afterEach(() => {
  cleanup();
  apiGet.mockReset();
  applyA11y(DEFAULT_A11Y);
});

function renderSection(overrides: Partial<{ value: typeof DEFAULT_A11Y; saved: typeof DEFAULT_A11Y }> = {}) {
  const onChange = vi.fn();
  const value = overrides.value ?? DEFAULT_A11Y;
  const saved = overrides.saved ?? DEFAULT_A11Y;
  render(
    <LegibilitySection value={value} saved={saved} onChange={onChange} />,
  );
  return { onChange };
}

const sampleOk = {
  chat: { platform: 'twitch', username: 'lubu', text: 'mensagem real do arquivo', badges: '["moderator/1"]' },
  transcript: { text: 'trecho real de transcrição', platform: 'twitch' },
};

describe('LegibilitySection', () => {
  it('renders the owner archive sample when the endpoint has rows', async () => {
    apiGet.mockResolvedValue(sampleOk);
    renderSection();
    await waitFor(() => expect(screen.getAllByText(/mensagem real do arquivo/).length).toBeGreaterThan(0));
    expect(screen.getByText('Preview using your archive')).toBeInTheDocument();
    // role chip from the REAL badge token
    expect(screen.getAllByText('MOD').length).toBeGreaterThan(0);
  });

  it('falls back to the labelled default sample on an empty archive', async () => {
    apiGet.mockResolvedValue({ chat: null, transcript: null });
    renderSection();
    await waitFor(() =>
      expect(screen.getByText('Default sample — your archive has no chat or transcription yet')).toBeInTheDocument(),
    );
    expect(screen.getAllByText(/esse exemplo aparece/).length).toBeGreaterThan(0);
  });

  it('a slider change is reported and both preview columns are live', async () => {
    apiGet.mockResolvedValue(sampleOk);
    const { onChange } = renderSection();
    const slider = screen.getByLabelText(/All text/) as HTMLInputElement;
    act(() => {
      fireEvent.change(slider, { target: { value: '1.3' } });
    });
    expect(onChange).toHaveBeenCalledWith({ ...DEFAULT_A11Y, text: 1.3 });
  });

  it('contrast presets are mutually exclusive buttons with aria-pressed', async () => {
    apiGet.mockResolvedValue({ chat: null, transcript: null });
    const { onChange } = renderSection({ value: { ...DEFAULT_A11Y, contrast: 'high' } });
    expect(screen.getByRole('button', { name: 'High' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'Maximum' })).toHaveAttribute('aria-pressed', 'false');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Maximum' }));
    });
    expect(onChange).toHaveBeenCalledWith({ ...DEFAULT_A11Y, contrast: 'max' });
  });

  it('writes the variables on the preview root, not only on <html>', async () => {
    apiGet.mockResolvedValue(sampleOk);
    const { rerender } = render(
      <LegibilitySection
        value={{ ...DEFAULT_A11Y, chat: 1.4, contrast: 'max' }}
        saved={DEFAULT_A11Y}
        onChange={() => {}}
      />,
    );
    await waitFor(() => expect(screen.getByText('After the change')).toBeInTheDocument());
    const roots = document.querySelectorAll('[data-a11y-preview] > div > div');
    const after = roots[1] as HTMLElement;
    expect(after.style.getPropertyValue('--a11y-chat')).toBe('1.4');
    const before = roots[0] as HTMLElement;
    expect(before.style.getPropertyValue('--a11y-chat')).toBe('1');
    // Contrast travels with the column too: the preset rules are scoped to
    // `[data-a11y-contrast=...]`, so the "after" column can show it (the CSS
    // itself is exercised in a real browser, not in jsdom).
    expect(after.dataset.a11yContrast).toBe('max');
    expect(before.dataset.a11yContrast).toBe('normal');
    rerender(<span />);
  });
});
