import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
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

  it('is a button only with two or more real URLs', () => {
    const one = render(<ChannelAvatar channel="srdogg" avatars={{ twitch: TW }} />);
    expect(screen.queryByRole('button')).toBeNull();
    one.rerender(<ChannelAvatar channel="srdogg" avatars={{ kick: KICK, twitch: TW }} />);
    expect(screen.getByRole('button')).toBeTruthy();
  });

  it('cycles twitch -> kick -> youtube and names the next platform', () => {
    render(<ChannelAvatar channel="srdogg" avatars={{ youtube: YT, kick: KICK, twitch: TW }} />);
    const button = screen.getByRole('button');
    expect(button.getAttribute('title')).toBe('Switch to Kick photo');
    expect(button.getAttribute('aria-label')).toContain('Kick');
    expect(screen.getByRole('img').getAttribute('src')).toBe(TW);

    fireEvent.click(button);
    expect(screen.getByRole('img').getAttribute('src')).toBe(KICK);
    expect(button.getAttribute('title')).toBe('Switch to YouTube photo');

    fireEvent.click(button);
    expect(screen.getByRole('img').getAttribute('src')).toBe(YT);
    expect(button.getAttribute('title')).toBe('Switch to Twitch photo');

    fireEvent.click(button);
    expect(screen.getByRole('img').getAttribute('src')).toBe(TW);
  });

  it('keeps initials for a channel with no captured URL', () => {
    render(<ChannelAvatar channel="srdogg" />);
    expect(screen.getByText('SR')).toBeTruthy();
    expect(screen.queryByRole('img')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });
});
