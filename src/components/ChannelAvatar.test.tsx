import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getChannelAvatarState, invalidateChannelAvatars, resetChannelAvatarStore } from '../channelAvatars';
import { ChannelAvatar } from './ChannelAvatar';

const TW = 'https://static-cdn.jtvnw.net/jtv_user_pictures/xqc-profile_image-abc-300x300.jpeg';
const KICK = 'https://files.kick.com/images/user/676/profile_image/conversion/abc-fullsize.webp';
const YT = 'https://yt3.ggpht.com/abc=s88-c-k-c0x00ffffff-no-rj-mo';

describe('ChannelAvatar with real URLs', () => {
  it('renders a lazy square image of the preferred platform when one URL exists', () => {
    render(<ChannelAvatar channel="srdogg" size={24} avatars={{ twitch: TW }} />);
    const img = screen.getByRole('img', { name: 'srdogg' });
    expect(img.getAttribute('src')).toBe(TW);
    expect(img.getAttribute('loading')).toBe('lazy');
    expect(img.getAttribute('width')).toBe('24');
    expect(img.getAttribute('height')).toBe('24');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('falls back to initials when the image fails', () => {
    render(<ChannelAvatar channel="srdogg" avatars={{ twitch: TW }} />);
    fireEvent.error(screen.getByRole('img'));
    expect(screen.getByText('SR')).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('renders one plain image even with several URLs, preferring Twitch', () => {
    render(<ChannelAvatar channel="srdogg" avatars={{ youtube: YT, kick: KICK, twitch: TW }} />);
    expect(screen.getByRole('img').getAttribute('src')).toBe(TW);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('cycles available photos and skips the platform whose image fails', () => {
    render(<ChannelAvatar channel="gaveta" cycleLabel="Switch profile photo" avatars={{ youtube: YT, kick: KICK, twitch: TW }} />);
    const button = screen.getByRole('button', { name: 'Switch profile photo' });
    fireEvent.click(button);
    expect(screen.getByRole('img').getAttribute('src')).toBe(KICK);
    fireEvent.error(screen.getByRole('img'));
    expect(screen.getByRole('img').getAttribute('src')).toBe(TW);
    fireEvent.click(button);
    expect(screen.getByRole('img').getAttribute('src')).toBe(YT);
  });

  it('starts on the YouTube photo when Twitch returns its default picture', () => {
    const placeholder = 'https://static-cdn.jtvnw.net/user-default-pictures-uv/default-profile_image-300x300.png';
    render(<ChannelAvatar channel="gaveta" cycleLabel="Switch profile photo" avatars={{ twitch: placeholder, youtube: YT }} />);
    expect(screen.getByRole('img').getAttribute('src')).toBe(YT);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('honors an explicit platform without adding a control', () => {
    render(<ChannelAvatar channel="srdogg" platform="kick" avatars={{ youtube: YT, kick: KICK, twitch: TW }} />);
    expect(screen.getByRole('img').getAttribute('src')).toBe(KICK);
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('keeps initials for a confirmed miss (explicitly empty payload)', () => {
    render(<ChannelAvatar channel="srdogg" avatars={{}} />);
    expect(screen.getByText('SR')).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });
});

describe('ChannelAvatar shared store', () => {
  beforeEach(() => resetChannelAvatarStore());
  afterEach(() => vi.unstubAllGlobals());

  it('one batched request for N mounts, empty slot in flight, photos after settle', async () => {
    let settle!: (value: unknown) => void;
    const fetchMock = vi.fn((_input: unknown) => new Promise((resolve) => { settle = resolve; }));
    vi.stubGlobal('fetch', fetchMock);
    render(
      <>
        <ChannelAvatar channel="cellbit" size={20} />
        <ChannelAvatar channel="gaules" size={20} />
        <ChannelAvatar channel="ironmouse" size={20} />
        <ChannelAvatar channel="@CellbitLives" size={20} />
      </>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(String(fetchMock.mock.calls[0][0])).toContain('cellbit%2Cgaules%2Cironmouse%2Ccellbitlives');
    expect(screen.queryByText('CE')).toBeNull();
    expect(document.querySelectorAll('[data-channel-avatar-pending]').length).toBe(4);
    settle({
      ok: true,
      json: async () => ({
        items: [
          { channel: 'cellbit', avatars: { twitch: TW } },
          { channel: 'gaules', avatars: { twitch: TW } },
          { channel: 'ironmouse', avatars: { twitch: TW } },
        ],
      }),
    });
    await waitFor(() => expect(screen.getByRole('img', { name: 'cellbit' })).toBeTruthy());
    expect(screen.getByRole('img', { name: 'gaules' }).getAttribute('src')).toBe(TW);
    expect(screen.getByRole('img', { name: 'ironmouse' }).getAttribute('src')).toBe(TW);
    expect(screen.getByText('CE')).toBeTruthy(); // @cellbitlives is a confirmed miss in this payload
    expect(document.querySelectorAll('[data-channel-avatar-pending]').length).toBe(0);
  });

  it('shows initials once a fetch settles with no URL', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, json: async () => ({ items: [] }),
    })));
    render(<ChannelAvatar channel="nobody" />);
    await waitFor(() => expect(screen.getByText('NO')).toBeTruthy());
    expect(document.querySelector('[data-channel-avatar-pending]')).toBeNull();
  });

  it('a slug edit swaps to the new platform photo and confirms the old key as a miss', async () => {
    const OLD_TW = 'https://static-cdn.jtvnw.net/old-necrosow-300x300.jpeg';
    const NEW_TW = 'https://static-cdn.jtvnw.net/necros-300x300.jpeg';
    let batch = 0;
    vi.stubGlobal('fetch', vi.fn(async () => {
      batch += 1;
      return {
        ok: true,
        json: async () => ({
          items: batch === 1
            ? [{ channel: 'necrosow', avatars: { twitch: OLD_TW, youtube: YT } }]
            : [{ channel: 'necros', avatars: { twitch: NEW_TW } }],
        }),
      } as unknown as Response;
    }));

    const { rerender } = render(<ChannelAvatar channel="necrosow" platform="twitch" size={20} />);
    await waitFor(() => expect(screen.getByRole('img').getAttribute('src')).toBe(OLD_TW));

    invalidateChannelAvatars(['necrosow', 'necros']);
    await waitFor(() => expect(getChannelAvatarState('necrosow')?.status).toBe('settled'));
    // The old key is a CONFIRMED miss: the replaced URL is never served again.
    expect(getChannelAvatarState('necrosow')?.avatars).toBeNull();

    rerender(<ChannelAvatar channel="necros" platform="twitch" size={20} />);
    await waitFor(() => expect(screen.getByRole('img').getAttribute('src')).toBe(NEW_TW));
    expect(screen.getByRole('img').getAttribute('data-channel-avatar-platform')).toBe('twitch');
  });
});
