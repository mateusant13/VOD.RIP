/** The app-modal z law: every app-level overlay uses MODAL_Z.

This exists because the audit of 2026-10-12 found three overlays that each
answered the question differently, and the three answers were mutually
contradictory:

- DownloadConfirmDialog and ExtensionWaitOverlay used `zIndex: MODAL_Z`.
- CookieInstallOffer used the bare Tailwind class `z-[21000]`.
- FirstRunWizard used `z-[9999]` - which is EXPLORE_POPUP_Z, the base every
  floating player stacks on, so a player opened afterwards painted over a
  wizard the user still has to answer.

A magic literal is worse than a wrong constant: 21000 outranks the whole
ladder for no reason a reader can see, and the next modal written against the
ladder would land underneath it. The assertions here fail if any of those
files stops using MODAL_Z.
*/
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { EXPLORE_POPUP_Z, MODAL_Z } from '../layoutUtils';

/**
 * Every component that renders a full-screen overlay, discovered by SWEEPING the
 * directory instead of naming four files. MEASURED 2026-11-27: the hand-written
 * list left `DiskWarningPopup.tsx:100 z-[10000]`, `BotGateBanner.tsx:96
 * z-[20000]` and `ContextJoinPopup.tsx:257 z-[120]` unpoliced, so this law was
 * green while three app-level overlays used bare literals -- and `z-[120]` sat
 * BELOW the entire popup ladder (EXPLORE_POPUP_Z is 9999). A law that scans a
 * list it also maintains cannot catch the file someone forgets to add.
 */
const OVERLAY_MARKER = /fixed inset-[0x]/;
/** Comments mention `fixed inset-0` while explaining another component's
 *  container; prose is not an overlay. Strip them before the sweep judges. */
function codeOnly(text: string): string {
  return text
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/^\s*\/\/.*$/gm, '');
}
function overlayFiles(): string[] {
  return readdirSync(__dirname)
    .filter((f) => f.endsWith('.tsx') && !f.endsWith('.test.tsx'))
    .filter((f) => OVERLAY_MARKER.test(codeOnly(src(f))))
    .sort();
}
const MODAL_FILES = overlayFiles();

function src(name: string): string {
  return readFileSync(join(__dirname, name), 'utf8');
}

describe('app modals share ONE z base', () => {
  it('MODAL_Z is above the whole floating-popup ladder', () => {
    // The property that makes a modal a modal: nothing a user can leave
    // floating may outrank it.
    expect(MODAL_Z).toBeGreaterThan(EXPLORE_POPUP_Z);
  });

  it.each(MODAL_FILES)('%s uses MODAL_Z and no bare z literal', (f) => {
    const code = src(f);
    // A literal is the defect: it cannot be compared against the ladder.
    expect(code).not.toMatch(/z-\[\d+\]/);
    expect(code).not.toMatch(/zIndex:\s*\d{3,}/);
    expect(code).toMatch(/zIndex:\s*MODAL_Z/);
  });

  it('the sweep covers every overlay, so a new one cannot escape the law', () => {
    // The discovery must not be empty: an empty sweep would make every arm
    // above vacuously true. These are overlays that must be in it.
    for (const must of [
      'DownloadConfirmDialog.tsx',
      'ExtensionWaitOverlay.tsx',
      'CookieInstallOffer.tsx',
      'FirstRunWizard.tsx',
      'DiskWarningPopup.tsx',
      'ContextJoinPopup.tsx',
    ]) {
      expect(MODAL_FILES).toContain(must);
    }
  });
});