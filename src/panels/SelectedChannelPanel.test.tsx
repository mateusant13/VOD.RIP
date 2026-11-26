import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import SelectedChannelPanel from './SelectedChannelPanel';
import type { AvatarPlatform } from '../channelAvatars';
import type { ChannelContentFilter } from '../channelContentFilter';
import type { PlatformStyleKey } from '../platformStyles';
import type { SavedChannel } from '../types';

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

function makeProps(): Props {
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
    selectedPlatform: 'twitch',
    onSelectPlatform: vi.fn(),
    youtubePlatformOnly: false,
    youtubeVisible: false,
    channelContentFilter: 'vods' as ChannelContentFilter,
    setChannelContentFilter: vi.fn(),
    clipRangeDays: 1,
    setClipRangeDays: vi.fn(),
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
  } as unknown as Props;
}

function chip(platform: AvatarPlatform): Element {
  const el = document.querySelector(`[data-platform-chip="${platform}"]`);
  if (!el) throw new Error(`missing ${platform} chip`);
  return el;
}

beforeEach(() => { avatarProps.length = 0; });

describe('SelectedChannelPanel platform switcher', () => {
  it('a plain chip click switches platform; the big photo is not a control', () => {
    const props = makeProps();
    render(<SelectedChannelPanel {...props} />);

    // First avatar is the displayed channel photo; it reads the focus and has
    // no click handler of its own.
    expect(avatarProps[0]).toMatchObject({ channel: 'twitchkick', platform: 'twitch' });
    const photo = screen.getAllByTestId('channel-avatar')[0];
    expect(photo.closest('[role="button"]')).toBeNull();

    fireEvent.click(chip('kick'));
    expect(props.onSelectPlatform).toHaveBeenCalledTimes(1);
    expect(props.onSelectPlatform).toHaveBeenCalledWith('kick');
    expect(props.setKickEnabled).not.toHaveBeenCalled();

    // App's callback focuses Kick; the next render swaps the photo to Kick's
    // own ref and passes that platform to ChannelAvatar.
    avatarProps.length = 0;
    render(<SelectedChannelPanel {...props} selectedPlatform="kick" />);
    expect(avatarProps[0]).toMatchObject({ channel: 'kickname', platform: 'kick' });
  });

  it('keeps the checkbox toggle on a modifier click', () => {
    const props = makeProps();
    render(<SelectedChannelPanel {...props} />);

    fireEvent.click(chip('twitch'), { altKey: true });
    expect(props.onSelectPlatform).not.toHaveBeenCalled();
    const updater = vi.mocked(props.setTwitchEnabled).mock.calls[0][0] as (v: boolean) => boolean;
    expect(updater(true)).toBe(false);
  });

  it('keeps the hover edit affordance reachable without switching', () => {
    const props = makeProps();
    render(<SelectedChannelPanel {...props} />);

    fireEvent.click(screen.getByTitle('Edit Kick name'));
    expect(props.startEditPlatformSlug).toHaveBeenCalledWith('ch1', 'Kick');
    expect(props.onSelectPlatform).not.toHaveBeenCalled();
  });
});
