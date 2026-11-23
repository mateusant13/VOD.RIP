import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { getLanguage, setLanguage } from '../i18n';
import CaptionsParkedNotice from './CaptionsParkedNotice';

// The backend's plain reason after the 2026-11-23 owner decision: age gates
// are skipped, never "fixed" with the user's cookies.
const PARK_REASON =
  'Age-restricted video — skipped so your account/cookies are not used. ' +
  'VOD.RIP does not use stored cookies for age-restricted videos.';

const saved = getLanguage();
afterEach(() => {
  setLanguage(saved);
});


describe('CaptionsParkedNotice', () => {
  it("renders the backend's reason verbatim", () => {
    render(<CaptionsParkedNotice reason={PARK_REASON} />);
    // Scoped: the verbatim reason and the localized sentence share phrases.
    expect(document.querySelector('[data-captions-park-reason]')?.textContent).toBe(PARK_REASON);
  });


  it('says the video was skipped, with no sign-in procedure', () => {
    render(<CaptionsParkedNotice reason={PARK_REASON} />);
    const body = document.querySelector('[data-captions-park-body]')?.textContent ?? '';
    expect(body).toMatch(/skipped so your account\/cookies are not used/i);
    expect(body).not.toMatch(/sign in/i);
    expect(body).not.toMatch(/retry/i);
  });

  it('keeps the settings navigation when the host can navigate', () => {
    const onOpen = vi.fn();
    render(<CaptionsParkedNotice reason={PARK_REASON} onOpenCookieBridge={onOpen} />);
    screen.getByRole('button', { name: /open cookie bridge/i }).click();
    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  it('renders without the button when the host cannot navigate', () => {
    render(<CaptionsParkedNotice reason={PARK_REASON} />);
    expect(screen.queryByRole('button')).toBeNull();
    // The plain backend reason is still shown verbatim.
    expect(document.querySelector('[data-captions-park-reason]')?.textContent).toBe(PARK_REASON);
  });

  it('falls back to the plain sentence for wording it does not recognise', () => {
    render(<CaptionsParkedNotice reason="A brand new reason a future backend might send" />);
    expect(document.querySelector('[data-captions-park-body]')?.textContent).toMatch(
      /skipped so your account\/cookies are not used/i,
    );
  });

  it('is translated in pt-BR and es (not an English fallback)', () => {
    setLanguage('pt-BR');
    const { unmount } = render(
      <CaptionsParkedNotice reason={PARK_REASON} onOpenCookieBridge={() => {}} />,
    );
    expect(screen.getByText('Legendas pausadas')).toBeTruthy();
    expect(document.querySelector('[data-captions-park-body]')?.textContent).toMatch(
      /ignorado para que seus cookies e sua conta não sejam usados/i,
    );
    expect(screen.getByRole('button', { name: 'Abrir Cookie Bridge' })).toBeTruthy();
    unmount();

    setLanguage('es');
    render(<CaptionsParkedNotice reason={PARK_REASON} onOpenCookieBridge={() => {}} />);
    expect(screen.getByText('Subtítulos pausados')).toBeTruthy();
    expect(document.querySelector('[data-captions-park-body]')?.textContent).toMatch(
      /omitido para no usar tus cookies ni tu cuenta/i,
    );
    expect(screen.getByRole('button', { name: 'Abrir Cookie Bridge' })).toBeTruthy();
  });

  it('keeps the no-cookies statement in every locale', () => {
    for (const [lang, needle] of [
      ['pt-BR', /não usa cookies em vídeos com restrição de idade/i],
      ['es', /no usa cookies en vídeos con restricción de edad/i],
    ] as const) {
      setLanguage(lang);
      const { unmount } = render(<CaptionsParkedNotice reason={PARK_REASON} />);
      expect(document.querySelector('[data-captions-park-reversible]')?.textContent).toMatch(needle);
      unmount();
    }
  });
});
