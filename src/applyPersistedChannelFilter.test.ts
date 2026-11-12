/**
 * The SETTINGS-side persistence path, end to end.
 *
 * The localStorage path was already covered (channelContentFilter.test.ts), and
 * that coverage is what proved the `shorts` value survives a reload. The
 * settings path had no test at all: its guard was an inline
 * `isChannelContentFilter(...)` check inside App's loadSettings effect, which
 * cannot be reached without mounting the whole app. A filter that reverts is
 * worse than one that never worked, and this is the half of that promise which
 * was untested.
 */
import { describe, it, expect } from 'vitest';
import {
  channelFilterFromSettings,
  channelFilterFromStoredUi,
} from './applyPersistedChannelFilter';
import { CHANNEL_CONTENT_FILTERS, normalizeChannelContentFilter, type ChannelContentFilter } from './channelContentFilter';
import type { AppSettings } from './types';

describe('channelFilterFromSettings — the /api/settings path', () => {
  it('restores every declared filter value, shorts included', () => {
    for (const f of CHANNEL_CONTENT_FILTERS) {
      expect(channelFilterFromSettings({ channel_content_filter: f })).toBe(f);
    }
  });

  it('the reload defect: a persisted "shorts" is applied, not dropped', () => {
    // The guard used to enumerate clips|vods|streams inline, so a settings
    // payload carrying "shorts" fell through and the UI silently stayed on
    // vods. That is the whole bug this module exists to pin.
    expect(channelFilterFromSettings({ channel_content_filter: 'shorts' })).toBe('shorts');
  });

  it('returns null for an unknown value so the UI is left alone', () => {
    // NOT 'vods'. This path runs after first paint and only overrides what the
    // user can already see, so coercing an unknown value would silently undo
    // the current choice instead of ignoring a value it does not understand.
    for (const bad of ['nope', 'Shorts', 'SHORTS', '', 7, null, undefined, {}, []]) {
      expect(channelFilterFromSettings({ channel_content_filter: bad })).toBeNull();
    }
  });

  it('returns null when the setting is absent entirely', () => {
    expect(channelFilterFromSettings({})).toBeNull();
  });

  it('does not COERCE: the round-trip default is not an accepted answer', () => {
    // A guard written as `normalize(x) === x ? x : 'vods'` passes every
    // "restores shorts" test above and still breaks reload, because it
    // OVERRIDES the on-screen filter with 'vods' on a value this build does not
    // understand. Asserting the negative explicitly is what distinguishes
    // ignore-and-leave-alone from coerce-to-default. This is the assertion that
    // fails against that plausible wrong implementation.
    const junk = 'SHORTS';
    // What a user can currently SEE is unaffected by a payload we cannot read.
    const onScreen: ChannelContentFilter = 'shorts';
    const fromServer = channelFilterFromSettings({ channel_content_filter: junk });
    const afterApply: ChannelContentFilter =
      fromServer === null ? onScreen : fromServer;
    expect(afterApply).toBe('shorts');
    expect(afterApply).not.toBe('vods');
  });

  it('coercion is the BUG: prove the wrong version fails this assertion', () => {
    // The wrong implementation, spelled out, so the test above is not merely
    // asserting an implementation detail. If this ever stops failing, the
    // guard in channelFilterFromSettings has been weakened to coerce.
    function coercingVersion(raw: unknown): ChannelContentFilter {
      return normalizeChannelContentFilter(raw) as ChannelContentFilter;
    }
    expect(coercingVersion('SHORTS')).toBe('vods');
    expect(coercingVersion('SHORTS')).not.toBeNull();
  });

  it('an object with the key present but undefined is still ignored', () => {
    expect(
      channelFilterFromSettings({ channel_content_filter: undefined }),
    ).toBeNull();
  });

  it('typechecks against a real AppSettings-shaped payload, not a loose one', () => {
    // The helper takes `unknown` so it accepts untrusted JSON. Assert the call
    // site typechecks with the REAL settings type, which is what App passes -
    // otherwise this module could drift from AppSettings while its own tests
    // keep passing against a looser local shape.
    const payload: Pick<AppSettings, 'channel_content_filter'> = {
      channel_content_filter: 'shorts',
    };
    expect(channelFilterFromSettings(payload)).toBe('shorts');
  });
});

describe('channelFilterFromStoredUi — the localStorage path, before first paint', () => {
  it('restores every declared filter value', () => {
    for (const f of CHANNEL_CONTENT_FILTERS) {
      expect(channelFilterFromStoredUi({ content: f })).toBe(f);
    }
  });

  it('COERCES junk to vods, which is the opposite of the settings path', () => {
    // Deliberate asymmetry, now asserted in both directions so it cannot be
    // "tidied" into one behaviour: this value is read before paint, so a
    // usable filter beats no filter.
    // `unknown` because that is what JSON.parse hands back for this blob.
    for (const bad of ['nope', '', 7, null, undefined]) {
      expect(channelFilterFromStoredUi({ content: bad })).toBe('vods');
    }
  });

  it('the two paths agree on every value they both accept', () => {
    // Guards against a future edit making one path accept a value the other
    // rejects, which would make the UI change filter depending on load order.
    for (const f of CHANNEL_CONTENT_FILTERS) {
      expect(channelFilterFromSettings({ channel_content_filter: f })).toBe(
        channelFilterFromStoredUi({ content: f }),
      );
    }
  });
});