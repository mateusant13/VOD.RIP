/**
 * The preview player's own quality ceiling must stay the app's, not hls.js's.
 *
 * hls.js `capLevelToPlayerSize` caps by the player's CLIENT height, so a 353 px
 * panel forbids the 360p rung (360 > 353) and the cheapest allowed rung is 160p.
 * Measured 2026-10-29 (tmp/probe-cap.mjs, real Chrome): the master lists five
 * twitch renditions (1080/720/480/360/160) and the player's box was 636x353 while
 * the panel height had been snapped to 360 — a 7 px disagreement that decides
 * whether a quarter-resolution rung is even selectable.
 *
 * These are source assertions on purpose: the behavior lives inside an hls.js
 * instance created in App.tsx, and a DOM test of that instance would test a stub.
 */
import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

// Vitest runs from the project root; `import.meta.url` is not a file: URL here.
const app = readFileSync('src/App.tsx', 'utf8');

describe('preview hls level ceiling', () => {
  it('does not let hls.js cap levels by player size', () => {
    expect(app).not.toMatch(/capLevelToPlayerSize:\s*!youtubePreview/);
    expect(app).toMatch(/capLevelToPlayerSize:\s*false/);
  });

  it('pushes the measured ceiling into autoLevelCapping next to loadLevel', () => {
    const block = app.slice(app.indexOf('hls.loadLevel = hlsIndex'), app.indexOf('syncPreviewHlsLevels(mapped, defaultIndex)'));
    expect(block).toContain('hls.loadLevel = hlsIndex');
    expect(block).toContain('hls.autoLevelCapping = hlsIndex');
  });
});
