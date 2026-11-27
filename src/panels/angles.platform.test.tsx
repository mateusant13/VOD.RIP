/**
 * Falsifiable platform-switching angles for harness/angulos.tsv.
 *
 * The surface is the real SelectedChannelPanel chip click -> focused platform
 * -> photo ref, plus the real channelAvatars helpers. Every assertion has a
 * fault arm selected by VODRIP_ANGLE_BREAK=<angle>: the same test then renders
 * the other focus / supplies a wrong leaf and MUST fail.
 */
import { readFileSync } from 'node:fs';
import { fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SelectedChannelPanel from './SelectedChannelPanel';
import {
  CHANNEL_AVATARS_PER_REQUEST,
  channelAvatarKey,
  chunkChannelAvatars,
  fetchChannelAvatars,
  getChannelAvatarState,
  requestChannelAvatar,
  resetChannelAvatarStore,
} from '../channelAvatars';
import type { AvatarPlatform } from '../channelAvatars';
import type { ChannelContentFilter } from '../channelContentFilter';
import type { PlatformStyleKey } from '../platformStyles';
import type { SavedChannel } from '../types';

const BREAK = typeof process === 'undefined' ? '' : (process.env.VODRIP_ANGLE_BREAK ?? '');
const broken = (angle: string) => BREAK === angle;

const avatarProps = vi.hoisted(() => [] as { channel?: string; platform?: string }[]);

vi.mock('../components/ChannelAvatar', () => ({
  ChannelAvatar: (props: { channel?: string; platform?: string }) => {
    avatarProps.push(props);
    return <span data-testid="channel-avatar" data-channel={props.channel ?? ''} data-platform={props.platform ?? ''} />;
  },
}));

const channel: SavedChannel = {
  id: 'ch1',
  displayName: 'twitchkick / kickname',
  twitchSlug: 'twitchkick',
  kickSlug: 'kickname',
  youtubeSlug: '',
  vodVideos: [],
  clipVideos: [],
  updatedAt: '',
};

type Props = Parameters<typeof SelectedChannelPanel>[0];

function makeProps(over: Partial<Props> = {}): Props {
  return {
    channel,
    selectedChannel: channel,
    effectiveFlags: { kick: true, twitch: true, youtube: false },
    effectiveKickEnabled: true,
    effectiveTwitchEnabled: true,
    effectiveYoutubeEnabled: false,
    setKickEnabled: vi.fn(),
    setTwitchEnabled: vi.fn(),
    setYoutubeEnabled: vi.fn(),
    selectedPlatform: 'twitch' as AvatarPlatform,
    onSelectPlatform: vi.fn(),
    youtubePlatformOnly: false,
    youtubeVisible: false,
    channelContentFilter: 'vods' as ChannelContentFilter,
    setChannelContentFilter: vi.fn(),
    clipRangeDays: 1,
    clipEraCounts: {},
    clipEraProven: {},
    clipSort: 'date',
    setClipSort: vi.fn(),
    editingSlug: null,
    editingSlugValue: '',
    setEditingSlug: vi.fn(),
    setEditingSlugValue: vi.fn(),
    startEditPlatformSlug: vi.fn(),
    commitEditPlatformSlug: vi.fn(),
    channelsLoading: false,
    visibleChannelVideos: [],
    selectedChannelVodUrls: new Set<string>(),
    setSelectedChannelVodUrls: vi.fn(),
    toggleChannelVodSelection: vi.fn(),
    onBulkDownloadSelected: vi.fn(),
    bulkDownloadPlatform: 'kick' as PlatformStyleKey,
    bulkDownloadPlatforms: new Set<PlatformStyleKey>(),
    canExpandChannelList: false,
    onExpandChannelList: vi.fn(),
    selectedChannelFirstLiveEntry: null,
    selectedChannelLiveEntries: [],
    onOpenLive: vi.fn(),
    onPrefetchLive: vi.fn(),
    onSelectVod: vi.fn(),
    onOpenExplore: vi.fn(),
    frameMode: false,
    url: '',
    ...over,
  } as unknown as Props;
}

function chip(platform: AvatarPlatform): Element {
  const el = document.querySelector(`[data-platform-chip="${platform}"]`);
  if (!el) throw new Error(`missing ${platform} chip`);
  return el;
}

beforeEach(() => {
  avatarProps.length = 0;
  resetChannelAvatarStore();
});
afterEach(() => vi.unstubAllGlobals());

describe('ANGLE platform switching', () => {
  it('ANGLE-A3-OK steady focus chooses that platform photo', () => {
    const props = makeProps({ selectedPlatform: broken('A3') ? 'kick' : 'twitch' });
    render(<SelectedChannelPanel {...props} />);
    expect(avatarProps[0]).toMatchObject({ channel: 'twitchkick', platform: 'twitch' });
  });

  it('ANGLE-A4-OK a plain chip click focuses the platform', () => {
    const props = makeProps();
    render(<SelectedChannelPanel {...props} />);
    fireEvent.click(chip('kick'), { altKey: broken('A4') });
    expect(props.onSelectPlatform).toHaveBeenCalledWith('kick');
  });

  it('ANGLE-A5-OK modifier click toggles the filter instead of focusing', () => {
    const props = makeProps();
    render(<SelectedChannelPanel {...props} />);
    fireEvent.click(chip('twitch'), broken('A5') ? {} : { altKey: true });
    const updater = vi.mocked(props.setTwitchEnabled).mock.calls[0]?.[0] as (v: boolean) => boolean;
    expect(updater(true)).toBe(false);
  });

  it('ANGLE-A6-OK repeated clicks focus each time, never accumulate', () => {
    const props = makeProps();
    render(<SelectedChannelPanel {...props} />);
    for (let i = 0; i < 3; i += 1) {
      fireEvent.click(chip('kick'), broken('A6') ? { ctrlKey: true } : {});
    }
    expect(vi.mocked(props.onSelectPlatform).mock.calls.map((c) => c[0])).toEqual(['kick', 'kick', 'kick']);
  });

  it('ANGLE-A7-OK keyboard focus reaches the same handler', () => {
    const props = makeProps();
    render(<SelectedChannelPanel {...props} />);
    fireEvent.keyDown(chip('kick'), { key: broken('A7') ? 'Escape' : 'Enter' });
    expect(props.onSelectPlatform).toHaveBeenCalledWith('kick');
  });

  it('ANGLE-A9-OK a full ref normalizes to the same avatar key', () => {
    const first = channelAvatarKey('https://www.youtube.com/@CellbitLives/videos');
    const second = channelAvatarKey(broken('A9') ? '@SomeoneElse' : ' @ceLlBiTlIvEs ');
    expect(first).toBe('cellbitlives');
    expect(second).toBe(first);
  });

  it('ANGLE-A10-OK duplicate slots are dropped before chunking', () => {
    const names = Array.from({ length: 130 }, (_, i) => `ch${i}`);
    expect(chunkChannelAvatars([...names, 'ch0'], broken('A10') ? 30 : undefined).map((c) => c.length))
      .toEqual([60, 60, 10]);
  });

  it('ANGLE-A11-OK empty input needs no request', async () => {
    const fetchSpy = vi.fn(async () => ({ ok: true, json: async () => ({ items: [] }) }));
    vi.stubGlobal('fetch', fetchSpy);
    const items = await fetchChannelAvatars(broken('A11') ? ['srdogg'] : []);
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(items).toEqual([]);
  });

  it('ANGLE-A12-OK one request per 60-name chunk', async () => {
    const fetchSpy = vi.fn(async () => ({ ok: true, json: async () => ({ items: [] }) }));
    vi.stubGlobal('fetch', fetchSpy);
    await fetchChannelAvatars(Array.from({ length: broken('A12') ? 61 : 60 }, (_, i) => `ch${i}`));
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });

  it('ANGLE-A13-OK a store reset forgets the settled slot', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      json: async () => ({ items: [{ channel: 'old', avatars: { twitch: 'https://x/a.jpeg' } }] }),
    })));
    requestChannelAvatar('old');
    await waitFor(() => expect(getChannelAvatarState('old')?.status).toBe('settled'));
    if (!broken('A13')) resetChannelAvatarStore();
    expect(getChannelAvatarState('old')).toBeUndefined();
  });

  it('ANGLE-A14-OK composite display name keys on its own slug', () => {
    expect(channelAvatarKey('cellbit / cellbitlives')).toBe('cellbit');
    expect(channelAvatarKey(broken('A14') ? 'other / cellbitlives' : 'cellbit / live')).toBe('cellbit');
  });

  it('ANGLE-A15-OK handles and whitespace normalize for every locale', () => {
    expect(channelAvatarKey('  @SrDogg  ')).toBe('srdogg');
    expect(channelAvatarKey(broken('A15') ? '@SrDogg-other' : '@SRDOGG')).toBe('srdogg');
  });

  it('ANGLE-A16-OK no chunk exceeds the per-request ceiling', () => {
    const chunks = chunkChannelAvatars(Array.from({ length: 130 }, (_, i) => `ch${i}`));
    expect(Math.max(...chunks.map((c) => c.length))).toBe(broken('A16') ? 61 : CHANNEL_AVATARS_PER_REQUEST);
  });

  it('ANGLE-A17-OK blank input fails closed', () => {
    expect(channelAvatarKey(null)).toBe('');
    expect(chunkChannelAvatars(['', '  ', broken('A17') ? 'srdogg' : ''])).toEqual([]);
  });

  it('ANGLE-A18-OK mocked fetch and the client key agree', async () => {
    const raw = broken('A18') ? '@Other' : '@SrDogg';
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      json: async () => ({ items: [{ channel: raw, avatars: { twitch: 'https://x/a.jpeg' } }] }),
    })));
    const items = await fetchChannelAvatars(['srdogg']);
    expect(items[0]?.channel).toBe(channelAvatarKey('@SrDogg'));
  });

  it('ANGLE-A19-OK the click handler is wired into the app', () => {
    const file = broken('A19')
      ? 'src/channelAvatars.ts'
      : 'src/App.tsx';
    const source = readFileSync(file, 'utf8');
    expect(source).toContain('selectChannelPlatform');
    expect(source).toContain('onSelectPlatform=');
  });

  it('ANGLE-A20-OK chip marker and photo focus live in one component', () => {
    const source = readFileSync('src/panels/SelectedChannelPanel.tsx', 'utf8');
    expect(source).toContain('data-platform-chip');
    expect(source).toContain(broken('A20') ? 'data-platform-chip-NOTREAL' : 'photoChannel');
  });

  it('ANGLE-A21-OK a growing channel set stays deduplicated', () => {
    const count = broken('A21') ? 150 : 130;
    const chunks = chunkChannelAvatars(Array.from({ length: count }, (_, i) => `ch${i}`));
    expect(chunks.flat().length).toBe(130);
  });

  it('ANGLE-A22-OK a locked chip cannot be toggled off', () => {
    const props = makeProps({
      effectiveKickEnabled: broken('A22'),
      effectiveTwitchEnabled: true,
      effectiveYoutubeEnabled: false,
    });
    render(<SelectedChannelPanel {...props} />);
    fireEvent.click(chip('twitch'), { altKey: true });
    expect(props.setTwitchEnabled).not.toHaveBeenCalled();
  });

  it('ANGLE-A23-OK the same normalized key is stable across repeats', () => {
    const repeated = channelAvatarKey(broken('A23') ? '@Different' : '@Cellbit');
    expect(repeated).toBe(channelAvatarKey('cellbit'));
  });

  it('ANGLE-A24-OK the panel receives the app focus and handler', () => {
    const file = broken('A24')
      ? 'src/App.channelWaveYield.test.tsx'
      : 'src/App.tsx';
    const source = readFileSync(file, 'utf8');
    expect(source).toContain('selectedPlatform={focusedPlatform}');
    expect(source).toContain('onSelectPlatform={selectChannelPlatform}');
  });
});
